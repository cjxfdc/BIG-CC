# -*- coding: utf-8 -*-
"""2.7.1.0 独立核对与分歧裁决（共同摘录、盲态隔离、证据矩阵、有限一轮分歧讨论、裁决更正）。"""
import copy
import hashlib
import json
import re
import secrets
import time

from agentchat_office_evidence import infer_basis_hints, parse_number_and_unit, _MONEY_UNIT_SCALE
from agentchat_verification import read_fields, supports_amount


def _now_ms():
    return int(time.time() * 1000)


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_SCOPE_KEYWORDS = (
    "总投资", "静态投资", "动态投资", "工程费", "建筑工程费", "安装工程费", "建安费",
    "设备购置费", "设备费", "工程建设其他费用", "其他费用", "预备费", "基本预备费", "涨价预备费",
    "建设期利息", "资本金", "流动资金", "铺底流动资金", "贷款", "借款", "自筹资金",
    "合同总价", "签约合同价", "小计", "合计", "总计", "税额", "税费", "增值税",
    "运费", "单价", "利润", "净利润", "营业收入", "年均收入", "运营成本",
    "管理费", "财务费", "征地拆迁费", "勘察设计费",
)


def build_excerpt_pack(rid, version_id, sha256_hex, items, material_text):
    """71-02: 形成只读、带来源定位的共同摘录包（不暴露其他成员或外部账号历史）。"""
    header_map = {k: loc for k, (loc, _) in (items or {}).items()}
    digest = hashlib.sha256(f"{version_id}:{sha256_hex}:{material_text}".encode("utf-8")).hexdigest()[:24]
    return {
        "roomId": rid,
        "versionId": version_id,
        "sha256": sha256_hex,
        "packHash": digest,
        "readOnly": True,
        "itemCount": len(header_map),
        "headerMap": header_map,
        "externalContextVerified": False,
        "externalContextNote": "外部窗口与账号历史未核实，仅以本只读共同摘录版本为依据。",
    }


def sealed_message_ids(conn, rid):
    """返回本空间当前仍处于盲态（state='sealed'）独立核对轮次中已提交的答案消息 ID 集合。"""
    rows = conn.execute(
        "SELECT data FROM evidence_rounds WHERE room_id=? AND json_extract(data,'$.state')='sealed'",
        (rid,),
    ).fetchall()
    mids = set()
    for (raw,) in rows:
        try:
            d = json.loads(raw)
        except Exception:
            continue
        for ans in (d.get("answers") or {}).values():
            mid = ans.get("messageId")
            if mid:
                mids.add(mid)
    return mids


_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;\n\r]")
_SENTENCE_SPLIT_RE = re.compile(r"[。；;\n\r]")
_PARALLEL_MARKER_RE = re.compile(r"(?:分别|依次|各自|各)\s*(?:为|是|约(?:为)?|达(?:到)?|计(?:为)?|[:：=])")
_PARALLEL_SUBJ_SPLIT_RE = re.compile(r"[、，,]|(?:以及|和|与|及)")
_LOCAL_SUBJECT_RE = re.compile(
    r"(?:^|[，,。；;\s（(])(?:其中|含|包括|另有|另|以及|及|与|和)?\s*"
    r"([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9]{1,14}?)\s*"
    r"(?:[:：=]|为|约|达|计|共)?\s*$"
)
_LEADING_FILLERS = ("其中", "包括", "另有", "以及", "本项目", "项目", "该项", "本项", "含", "另", "及", "与", "和")
_UNIT_ONLY_TOKENS = frozenset({"元", "万元", "亿元", "千元", "美元", "人民币", "合计约", "共计", "约为", "大约", "人民币约"})


def _clean_parallel_subject_token(tok):
    s = str(tok or "").strip(" ：:()（）[]【】\"'“”")
    if not s:
        return ""
    known = _find_scopes_with_pos(s)
    if known:
        return known[-1][2]
    for pfx in _LEADING_FILLERS:
        if s.startswith(pfx) and len(s) > len(pfx) + 1:
            s = s[len(pfx):].strip()
    if len(s) < 2 or s in _UNIT_ONLY_TOKENS or s.isdigit():
        return ""
    return s


def _resolve_parallel_subject(text_s, amt_start, amt_end):
    """R02: 解析“工程费、总投资分别为 1280 万元、1320 万元”等有序并列列示；无法一一对应时标为 ambiguous 转人工。"""
    from agentchat_office_evidence import _AMOUNT_RE
    s = str(text_s or "")
    sent_start = 0
    for sep in _SENTENCE_SPLIT_RE.finditer(s, 0, amt_start):
        sent_start = sep.end()
    nxt_sep = _SENTENCE_SPLIT_RE.search(s, amt_end)
    sent_end = nxt_sep.start() if nxt_sep else len(s)
    sent = s[sent_start:sent_end]
    rel_start = amt_start - sent_start
    rel_end = amt_end - sent_start

    # 查找位于目标金额左侧最近的“分别为/依次为/各为”标记
    marker = None
    for m in _PARALLEL_MARKER_RE.finditer(sent, 0, rel_start):
        marker = m
    if marker is None:
        return None

    left_part = sent[:marker.start()].strip()
    # 若左侧前面有逗号引导的无关状语（如“经复核，工程费、总投资”），若顿号/连接词只在后半段出现则截取后半段
    if "，" in left_part and ("、" in left_part.rsplit("，", 1)[1] or any(c in left_part.rsplit("，", 1)[1] for c in ("和", "与", "及"))):
        left_part = left_part.rsplit("，", 1)[1].strip()
    raw_subjs = [_clean_parallel_subject_token(t) for t in _PARALLEL_SUBJ_SPLIT_RE.split(left_part)]
    subjects = [t for t in raw_subjs if t]

    right_part = sent[marker.end():]
    right_offset = marker.end()
    val_spans = [(m.start() + right_offset, m.end() + right_offset) for m in _AMOUNT_RE.finditer(right_part)]

    # 定位目标金额在并列值列表中的序号
    amt_idx = -1
    for i, (vs, ve) in enumerate(val_spans):
        if not (ve <= rel_start or vs >= rel_end):
            amt_idx = i
            break

    if len(subjects) >= 2 and len(subjects) == len(val_spans) and 0 <= amt_idx < len(subjects):
        return ("matched_pair", subjects[amt_idx])
    return (
        "ambiguous",
        f"并列列示「{sent.strip()[:60]}」包含 {len(subjects)} 个科目与 {len(val_spans)} 个金额，无法确认一一对应关系，须转人工裁决",
    )


def _extract_local_subject(left_text):
    """提取紧邻金额左侧的归属科目（优先已知科目词表，再兜底通用子句标签提取）。"""
    s = str(left_text or "").strip()
    if not s:
        return ""
    known = _find_scopes_with_pos(s)
    if known:
        return known[-1][2]
    m = _LOCAL_SUBJECT_RE.search(s)
    if not m:
        return ""
    cand = m.group(1).strip()
    for pfx in _LEADING_FILLERS:
        if cand.startswith(pfx) and len(cand) > len(pfx) + 1:
            cand = cand[len(pfx):].strip()
    if len(cand) < 2 or cand in _UNIT_ONLY_TOKENS or cand.isdigit():
        return ""
    return cand


def _subject_matches_target(governing, field_name, target_scope):
    """判断提取到的分句归属科目是否与目标字段一致。"""
    gov = str(governing or "").strip()
    fld = str(field_name or "").strip()
    tgt = str(target_scope or fld).strip()
    if not gov or not tgt:
        return True
    if gov == tgt or gov == fld:
        return True
    if tgt in gov and gov in fld:
        return True
    return False


def _find_scopes_with_pos(text):
    """返回文本中出现的所有科目关键词及其起止位置（优先长词，避免重叠重复命中）。"""
    s = str(text or "")
    ordered = sorted(_SCOPE_KEYWORDS, key=len, reverse=True)
    hits = []
    occupied = [False] * len(s)
    for kw in ordered:
        idx = 0
        while True:
            pos = s.find(kw, idx)
            if pos < 0:
                break
            end = pos + len(kw)
            if not any(occupied[pos:end]):
                for i in range(pos, end):
                    occupied[i] = True
                hits.append((pos, end, kw))
            idx = pos + 1
    hits.sort(key=lambda x: x[0])
    return hits


def _locate_amount_span(text, value, unit, *, window_start=0, window_end=None):
    """在 text[window_start:window_end] 中定位 (value, unit) 的精确字符区间。"""
    s = str(text or "")
    if window_end is None:
        window_end = len(s)
    val = str(value or "").strip()
    u = str(unit or "").strip()
    if not val:
        return None
    norm_val = val.replace(",", "").replace("−", "-")
    abs_val = norm_val.lstrip("+-")
    # 允许千分位逗号与可选正负号/币种/空白
    digits_pat = re.escape(abs_val)
    if "." in abs_val:
        int_p, frac_p = abs_val.split(".", 1)
        if int_p.isdigit():
            digits_pat = r"(?:" + re.escape(int_p) + r"|" + r"[\d,]+" + r")\." + re.escape(frac_p)
    elif abs_val.isdigit():
        digits_pat = r"(?:" + re.escape(abs_val) + r"|[0-9]{1,3}(?:,[0-9]{3})+)"
    pat = re.compile(r"([+\-−﹣－]?\s*" + digits_pat + r")(?:\s*" + re.escape(u) + r")" if u else r"([+\-−﹣－]?\s*" + digits_pat + r")")
    for m in pat.finditer(s, window_start, window_end):
        matched_num = re.sub(r"[\s,]", "", m.group(1)).replace("−", "-").replace("﹣", "-").replace("－", "-").lstrip("+-")
        if matched_num == abs_val:
            return m.start(), m.end()
    return None


_GENERIC_FIELD_NAMES = frozenset({"金额", "数值", "价格", "费用", "数字", "数额", "价款", "款项", "指标", "数量"})


def _check_header_match(field_name, location_key, items, quote="", value="", unit=""):
    """71-03 / R02: 核查引文范围及被引用金额所属科目/表头是否与目标字段匹配（含同行多科目及通用子句科目）。"""
    if not location_key or location_key not in (items or {}):
        return True, ""
    loc_label, raw_txt = items[location_key]
    ordered_scopes = sorted(_SCOPE_KEYWORDS, key=len, reverse=True)
    fld_str = str(field_name or "").strip()
    target_scope = next((kw for kw in ordered_scopes if kw in fld_str), "")
    if not target_scope and 2 <= len(fld_str) <= 16 and fld_str not in _GENERIC_FIELD_NAMES:
        target_scope = fld_str
    if not target_scope:
        return True, ""

    def _check_clause_governing(text_s, val_s, unit_s, win_start=0, win_end=None):
        span = _locate_amount_span(text_s, val_s, unit_s, window_start=win_start, window_end=win_end)
        if span is None:
            return None
        amt_start, amt_end = span

        # R02 优先识别“分别为/依次为/各为”并列科目有序映射；无法确认一一对应时直接转人工，不得按最近科目判相符
        par = _resolve_parallel_subject(text_s, amt_start, amt_end)
        if par is not None:
            p_kind, p_val = par
            if p_kind == "ambiguous":
                return (False, p_val)
            if not _subject_matches_target(p_val, fld_str, target_scope):
                return (False, f"并列列示中金额「{val_s}{unit_s}」对应科目为「{p_val}」，与目标字段「{fld_str}」不匹配")
            return (True, "")

        clause_start = 0
        for m in _CLAUSE_SPLIT_RE.finditer(text_s, 0, amt_start):
            clause_start = m.end()
        nxt_sep = _CLAUSE_SPLIT_RE.search(text_s, amt_end)
        clause_end = nxt_sep.start() if nxt_sep else len(text_s)

        left_in_clause = text_s[clause_start:amt_start]
        gov_left = _extract_local_subject(left_in_clause)
        if gov_left:
            if not _subject_matches_target(gov_left, fld_str, target_scope):
                return (False, f"引文金额「{val_s}{unit_s}」所属科目为「{gov_left}」，与目标字段「{fld_str}」不匹配")
            return (True, "")

        right_in_clause = text_s[amt_end:clause_end]
        right_hits = _find_scopes_with_pos(right_in_clause)
        if right_hits:
            governing = right_hits[0][2]
            if not _subject_matches_target(governing, fld_str, target_scope):
                return (False, f"引文金额「{val_s}{unit_s}」所属科目为「{governing}」，与目标字段「{fld_str}」不匹配")
            return (True, "")
        return None

    # 1) 优先核对引文(quote)本身：先按金额所在子句核对归属科目，再核对引文整句科目
    q_str = str(quote or "").strip()
    if q_str:
        q_res = _check_clause_governing(q_str, value, unit)
        if q_res is not None:
            return q_res
        q_scopes = [kw for _, _, kw in _find_scopes_with_pos(q_str)]
        if q_scopes and target_scope not in q_scopes:
            return False, f"引文「{q_str[:60]}」对应科目为「{'/'.join(dict.fromkeys(q_scopes))}」，与目标字段「{fld_str}」不匹配"

    # 2) 在原文中精确定位该金额所处的分句及其归属科目（解决同行多科目与建设期利息/资本金等任意子项）
    raw_s = str(raw_txt or "")
    q_start = raw_s.find(q_str) if q_str else -1
    if q_start >= 0:
        r_res = _check_clause_governing(raw_s, value, unit, win_start=q_start, win_end=q_start + len(q_str))
        if r_res is not None:
            return r_res
    r_res2 = _check_clause_governing(raw_s, value, unit)
    if r_res2 is not None:
        return r_res2

    # 3) 兜底：核对定位表头/行标签与整段科目
    combined = f"{loc_label} {raw_txt}"
    found_scopes = [kw for _, _, kw in _find_scopes_with_pos(combined)]
    if found_scopes and target_scope not in found_scopes:
        return False, f"定位「{loc_label}」对应科目为「{'/'.join(dict.fromkeys(found_scopes))}」，与目标字段「{fld_str}」不匹配"
    return True, ""


def build_evidence_matrix(data, items):
    """71-03: 按字段并排生成证据矩阵，区分 matched/value_conflict/basis_conflict/missing_evidence/uncomparable。

    铁律：
    - 严禁 2 比 1 多数票自动采信（majorityAutoResolved 恒为 False）。
    - 两人答案相同但均无有效引文 -> missing_evidence（仍须补证，不得判相符）。
    - 表头/科目与目标字段不匹配 -> basis_conflict（转人工判断）。
    """
    tasks = list(data.get("tasks") or [])
    fields = list(data.get("fields") or [])
    answers = data.get("answers") or {}
    matrix = []

    for field in fields:
        entries = []
        any_missing_proof = False
        any_header_mismatch = False
        header_notes = []
        norm_values = []
        bases = []
        uncomparable = False

        for tid in tasks:
            ans = answers.get(tid) or {}
            rec = (ans.get("fields") or {}).get(field) or {}
            val = str(rec.get("value") or "").strip()
            unit = str(rec.get("unit") or "").strip()
            basis = str(rec.get("basis") or "").strip()
            loc = str(rec.get("location") or "").strip()
            quote = str(rec.get("quote") or "").strip()
            supported = bool(rec.get("supported"))
            h_ok, h_note = _check_header_match(field, loc, items, quote=quote, value=val, unit=unit)
            if not h_ok:
                any_header_mismatch = True
                header_notes.append(f"{tid}: {h_note}")
            if not supported:
                any_missing_proof = True

            # Parse normalized numeric signature for conflict classification
            parsed = parse_number_and_unit(f"{val}{unit}") if val else None
            if parsed and parsed["unit"] in _MONEY_UNIT_SCALE:
                norm_num = parsed["decimal"] * _MONEY_UNIT_SCALE[parsed["unit"]]
                norm_values.append((norm_num, "元", parsed["currency"] or "CNY"))
            elif parsed:
                norm_values.append((parsed["decimal"], parsed["unit"], parsed["currency"] or ""))
            else:
                uncomparable = True

            hints = infer_basis_hints(f"{basis} {quote}")
            eff_basis = basis or hints.get("scope") or hints.get("tax") or ""
            bases.append(eff_basis)

            entries.append({
                "taskId": tid,
                "agentId": ans.get("agent", ""),
                "agentName": ans.get("name", tid),
                "model": ans.get("model") or ans.get("preference") or "",
                "mode": ans.get("mode", ""),
                "relay": bool(ans.get("relay")),
                "value": val,
                "unit": unit,
                "basis": basis,
                "location": loc,
                "quote": quote,
                "supported": supported,
                "headerMatched": h_ok,
                "headerNote": h_note,
            })

        # Classification priority: missing_evidence -> header/basis_conflict -> uncomparable -> value_conflict -> matched
        distinct_raw = {(e["value"], e["unit"], e["basis"]) for e in entries}
        distinct_nums = set(norm_values)
        distinct_units = {(u, c) for _, u, c in norm_values}
        distinct_bases = {b for b in bases if b}

        if any_missing_proof:
            status = "missing_evidence"
            status_label = "缺证"
            reason = "存在成员缺少有效原文引文或未按字段填写（即使数值相同也必须补证，禁止判通过）"
        elif any_header_mismatch:
            status = "basis_conflict"
            status_label = "口径冲突"
            reason = "引文表头/科目与目标字段不匹配：" + "；".join(header_notes)
        elif uncomparable or len(distinct_units) > 1:
            status = "uncomparable"
            status_label = "不可比较"
            reason = "单位、币种或表达形式不可直接折算，须人工裁决"
        elif len(distinct_nums) > 1:
            status = "value_conflict"
            status_label = "数值冲突"
            reason = "各成员数值存在分歧（禁止以多数票如二比一自动采信，须人工裁决或进入有限讨论）"
        elif len(distinct_bases) > 1 or len(distinct_raw) > 1:
            status = "basis_conflict"
            status_label = "口径冲突"
            reason = "数值接近但口径或原表述不同，须人工确认口径"
        else:
            status = "matched"
            status_label = "相符"
            reason = "所有成员数值、单位、口径与原文引文一致且表头匹配"

        matrix.append({
            "field": field,
            "status": status,
            "statusLabel": status_label,
            "reason": reason,
            "majorityAutoResolved": False,
            "requiresHuman": status != "matched",
            "requiresSupplement": status == "missing_evidence",
            "entries": entries,
        })
    return matrix


# ==================== 71-04 / 71-05 有限分歧讨论（默认一轮、初答只读、禁止多数票） ====================
def start_dispute_round_in_tx(collab, rid, batch_id, fields=None, max_rounds=1):
    """针对存在分歧的字段开启有限讨论（默认 1 轮，仅发送争议字段及必要证据，初答永久只读）。"""
    data = collab._round(batch_id)
    if not data or data.get("roomId") != rid or data.get("kind") != "check":
        raise LookupError("未找到对应的独立核对轮次")
    if data.get("state") == "sealed":
        raise ValueError("首次独立核对尚未交齐，禁止提前进入分歧讨论")
    if data.get("state") == "terminated_incomplete":
        raise ValueError("该独立核对轮次已因成员缺席终止")
    disputed_all = [d["field"] for d in (data.get("disputes") or [])]
    if not disputed_all:
        raise ValueError("当前无分歧字段，无需开启分歧讨论")
    chosen = [f for f in (fields or disputed_all) if f in disputed_all]
    if not chosen:
        raise ValueError("所选字段不在当前分歧清单内")
    cur_disp = data.get("disputeRound") or {}
    if cur_disp and cur_disp.get("round", 0) >= int(cur_disp.get("maxRounds", 1)):
        raise ValueError("已达到有限讨论轮次上限（默认 1 轮），请由人工裁决")

    mr = max(1, min(int(max_rounds or 1), 2))
    # 确保初答快照永久留存只读
    if not data.get("firstAnswers"):
        data["firstAnswers"] = copy.deepcopy(data.get("answers") or {})

    # 仅构造争议字段摘要作为讨论范围（不含非争议字段）
    scoped_matrix = [m for m in (data.get("matrix") or []) if m["field"] in chosen]
    data["disputeRound"] = {
        "round": int(cur_disp.get("round", 0)) + 1,
        "maxRounds": mr,
        "state": "active",
        "fields": chosen,
        "scopedMatrix": scoped_matrix,
        "opinions": {},
        "startedAt": _now_ms(),
        "endedReason": "",
    }
    collab._save_round(data)
    return {"ok": True, "batchId": batch_id, "disputeRound": data["disputeRound"]}


def submit_dispute_opinion_in_tx(collab, rid, batch_id, task_id, field, *,
                                 value="", unit="", basis="", location="", quote="",
                                 change_reason="", keep_original=False):
    """记录分歧讨论中的单人二次意见：初答只读不覆盖；改变意见必须说明原因并给新引文；绝不二比一自动采信。"""
    data = collab._round(batch_id)
    if not data or data.get("roomId") != rid or data.get("kind") != "check":
        raise LookupError("未找到对应的独立核对轮次")
    dr = data.get("disputeRound")
    if not dr or dr.get("state") != "active":
        raise ValueError("当前没有进行中的分歧讨论")
    if task_id not in (data.get("tasks") or []):
        raise ValueError("任务成员不属于本轮核对")
    if field not in (dr.get("fields") or []):
        raise ValueError("该字段不在本次有限讨论争议范围内")

    first_ans = (data.get("firstAnswers") or data.get("answers") or {}).get(task_id) or {}
    orig_field = (first_ans.get("fields") or {}).get(field) or {}
    orig_summary = f"{orig_field.get('value','')}{orig_field.get('unit','')} · {orig_field.get('basis','')}"

    items = collab._content(rid, data["versionId"])[0]
    if keep_original:
        rec = {
            "taskId": task_id, "field": field, "changed": False,
            "previousConclusion": orig_summary, "newConclusion": orig_summary,
            "changeReason": str(change_reason or "维持原结论").strip()[:300],
            "location": orig_field.get("location", ""), "quote": orig_field.get("quote", ""),
            "value": orig_field.get("value", ""), "unit": orig_field.get("unit", ""),
            "basis": orig_field.get("basis", ""), "supported": bool(orig_field.get("supported")),
            "at": _now_ms(),
        }
    else:
        cr = str(change_reason or "").strip()
        q_s = str(quote or "").strip()
        loc_s = str(location or "").strip()
        val_s = str(value or "").strip()
        unit_s = str(unit or "").strip()
        basis_s = str(basis or "").strip()
        if not cr:
            raise ValueError("改变原结论必须填写变化原因")
        if not loc_s or not q_s:
            raise ValueError("改变原结论必须提供新定位与新引文")
        src_txt = items.get(loc_s, ("", ""))[1] if loc_s in items else ""
        sup = bool(src_txt and supports_amount(src_txt, q_s, val_s, unit_s))
        if not sup:
            raise ValueError("新引文未能验证所填数值和单位，请核对定位与原文")
        rec = {
            "taskId": task_id, "field": field, "changed": True,
            "previousConclusion": orig_summary,
            "newConclusion": f"{val_s}{unit_s} · {basis_s}",
            "changeReason": cr[:300],
            "location": loc_s, "quote": q_s[:400],
            "value": val_s, "unit": unit_s, "basis": basis_s,
            "supported": True, "at": _now_ms(),
        }

    dr.setdefault("opinions", {}).setdefault(field, {})[task_id] = rec
    # 检查本轮讨论是否全部交齐：交齐后即便仍分歧也交人决定（严禁 2 比 1 多数票自动裁决）
    all_done = all(
        len(dr["opinions"].get(f, {})) >= len(data["tasks"])
        for f in dr["fields"]
    )
    if all_done:
        has_new_evidence = any(
            op.get("changed") and op.get("supported")
            for f_ops in dr["opinions"].values()
            for op in f_ops.values()
        )
        dr["state"] = "awaiting_human"
        dr["endedReason"] = (
            "本轮讨论已交齐，请由人工结合初答与新引文最终裁决（禁止多数票自动采信）"
            if has_new_evidence else "本轮讨论未产生新有效证据，已自动结束并交由人工裁决"
        )
        dr["endedAt"] = _now_ms()
    collab._save_round(data)
    return {"ok": True, "opinion": rec, "disputeRound": dr}


def stop_dispute_round_in_tx(collab, rid, batch_id, reason="人工提前终止讨论并转人工裁决"):
    data = collab._round(batch_id)
    if not data or data.get("roomId") != rid or data.get("kind") != "check":
        raise LookupError("未找到对应的独立核对轮次")
    dr = data.get("disputeRound")
    if not dr:
        raise ValueError("当前无分歧讨论")
    dr["state"] = "stopped"
    dr["endedReason"] = str(reason or "人工提前终止").strip()[:200]
    dr["endedAt"] = _now_ms()
    collab._save_round(data)
    return {"ok": True, "disputeRound": dr}


def abort_incomplete_check_in_tx(collab, rid, batch_id, reason="成员离线或超时未交齐，终止核对"):
    """71-T1: 离线缺一人时显式标记待交或终止，绝不能当作一致放行。"""
    data = collab._round(batch_id)
    if not data or data.get("roomId") != rid or data.get("kind") != "check":
        raise LookupError("未找到对应的独立核对轮次")
    if data.get("state") != "sealed":
        raise ValueError("该独立核对轮次已不处于待交齐状态")
    missing = [t for t in (data.get("tasks") or []) if t not in (data.get("answers") or {})]
    data["state"] = "terminated_incomplete"
    data["terminatedReason"] = str(reason or "未交齐终止").strip()[:200]
    data["missingTasks"] = missing
    data["terminatedAt"] = _now_ms()
    collab._save_round(data)
    # 取消未完成的核对任务，绝不释放后继！
    now = _now_ms()
    for tid in missing:
        collab.conn.execute(
            "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='check_terminated_incomplete', updated_at=? "
            "WHERE room_id=? AND job_id IN (SELECT job_id FROM collaboration_assignments WHERE batch_id=? AND item_id=?) "
            "AND status IN ('pending','active')",
            (now, rid, batch_id, tid),
        )
    return {"ok": True, "state": data["state"], "missingTasks": missing}


# ==================== 71-06 更正旧决定影响预览与溯源 ====================
def decision_revise_preview(collab, rid, decision_id, new_choice=""):
    """预览更正旧决定时的受影响后继范围，不影响其他无关任务。"""
    conn = collab.conn
    row = conn.execute(
        "SELECT id, job_id, question, options, target, answer, answer_id, answer_seq, "
        "COALESCE(version_id,''), COALESCE(actor,'我'), COALESCE(supersedes,'') "
        "FROM task_decisions WHERE room_id=? AND id=?",
        (rid, decision_id),
    ).fetchone()
    if not row:
        raise LookupError("找不到对应的拍板决定")
    did, jid, question, opts_j, target, old_ans, ans_id, ans_seq, vid, actor, sup = row
    if not old_ans:
        raise ValueError("该问题尚未拍板，无需更正，请直接提交决定")

    b_row = conn.execute(
        "SELECT batch_id, item_id FROM collaboration_assignments WHERE room_id=? AND job_id=?",
        (rid, jid),
    ).fetchone()
    affected = []
    unaffected = []
    batch_id = b_row[0] if b_row else ""
    src_item = b_row[1] if b_row else ""
    if batch_id:
        all_rows = conn.execute(
            "SELECT a.item_id, a.agent_id, a.dependencies, a.job_id, COALESCE(j.status,'waiting'), a.upstream_json "
            "FROM collaboration_assignments a LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "WHERE a.room_id=? AND a.batch_id=? ORDER BY a.rowid",
            (rid, batch_id),
        ).fetchall()
        impacted = {src_item}
        if target:
            impacted.add(target)
        changed = True
        while changed:
            changed = False
            for iid, _, deps_j, _, _, up_j in all_rows:
                deps = json.loads(deps_j or "[]")
                up_uses_dec = did in (up_j or "")
                if iid not in impacted and (any(d in impacted for d in deps) or up_uses_dec):
                    impacted.add(iid)
                    changed = True
        for iid, aid, _, ajid, st, _ in all_rows:
            if iid == src_item:
                continue
            entry = {"itemId": iid, "agentId": aid, "jobId": ajid, "status": st}
            if iid in impacted:
                affected.append(entry)
            else:
                unaffected.append(entry)

    tok_src = f"{did}:{old_ans}:{len(affected)}:{','.join(x['itemId']+':'+x['status'] for x in affected)}"
    return {
        "readOnly": True,
        "decisionId": did,
        "jobId": jid,
        "batchId": batch_id,
        "question": question,
        "oldAnswer": old_ans,
        "oldAnswerMessageId": ans_id,
        "oldActor": actor,
        "versionId": vid,
        "newChoice": str(new_choice or "").strip(),
        "affectedTasks": affected,
        "unaffectedTasks": unaffected,
        "previewToken": hashlib.sha256(tok_src.encode("utf-8")).hexdigest()[:24],
    }


def revise_decision_in_tx(collab, rid, decision_id, new_choice, preview_token, *, reason="", actor="我"):
    """更正旧决定：保留旧决定可追溯（supersedes 链接），创建新决定记录并标记受影响后继待重审/重跑。"""
    choice = str(new_choice or "").strip()
    if not 1 <= len(choice) <= 500:
        raise ValueError("新裁决结论须为 1 至 500 字")
    pv = decision_revise_preview(collab, rid, decision_id, choice)
    if str(preview_token or "").strip() != pv["previewToken"]:
        raise ValueError("受影响范围已变化，请重新生成更正预览")
    if choice == pv["oldAnswer"]:
        raise ValueError("新裁决与原决定一致，无需更正")

    conn = collab.conn
    old_row = conn.execute(
        "SELECT job_id, question, options, target, COALESCE(version_id,''), COALESCE(evidence_hash,'') "
        "FROM task_decisions WHERE room_id=? AND id=?", (rid, decision_id),
    ).fetchone()
    jid, question, opts_j, target, vid, ev_hash = old_row
    new_did = "dec_" + secrets.token_hex(10)
    now = _now_ms()
    msg = collab.store._insert_message_in_tx(
        rid, "human", "human", actor,
        f"【更正拍板】{question}\n原决定：{pv['oldAnswer']}\n新决定：{choice}" + (f"\n原因：{reason}" if reason else ""),
        reply_to=pv["oldAnswerMessageId"] or None, create_jobs=False,
    )
    rev_cnt = conn.execute(
        "SELECT COUNT(*) FROM task_decisions WHERE room_id=? AND job_id=? AND supersedes!=''",
        (rid, jid),
    ).fetchone()[0] + 1
    new_question = f"{question}（更正 #{rev_cnt}）"
    conn.execute(
        "INSERT INTO task_decisions(id,room_id,job_id,question,options,target,answer,answer_id,answer_seq,"
        "actor,version_id,evidence_hash,decided_at,supersedes,revision_reason) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (new_did, rid, jid, new_question, opts_j, target, choice, msg["id"], msg["seq"],
         actor, vid, ev_hash, now, decision_id, str(reason or "").strip()[:300]),
    )
    # 仅挂起受影响且未启动的后继，无关任务不受影响
    for t in pv["affectedTasks"]:
        if t["status"] in ("waiting", "pending"):
            conn.execute(
                "INSERT OR REPLACE INTO plan_holds(batch_id, item_id, room_id, state, reason, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (pv["batchId"], t["itemId"], rid, "awaiting_reconfirm", f"原裁决 {decision_id} 已更正为 {new_did}", now),
            )
    return {
        "ok": True,
        "newDecisionId": new_did,
        "supersedes": decision_id,
        "oldAnswer": pv["oldAnswer"],
        "newAnswer": choice,
        "messageId": msg["id"],
        "affectedTasks": pv["affectedTasks"],
        "unaffectedTasks": pv["unaffectedTasks"],
    }

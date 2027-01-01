# -*- coding: utf-8 -*-
"""2.7.2.0 整改复审与成本控制（问题清单、增强影响预览、局部执行、分项额度、防空转、原子预算与急停）。"""
import hashlib
import json
import re
import secrets
import time

from agentchat_comparison import extract
from agentchat_artifacts import revision_of


def _now_ms():
    return int(time.time() * 1000)


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clean(val, limit=2000):
    return str(val or "").strip()[:limit]


def ensure_remediation_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remediation_issues (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            batch_id TEXT NOT NULL DEFAULT '',
            issue_no TEXT NOT NULL,
            version_id TEXT NOT NULL DEFAULT '',
            location_key TEXT NOT NULL DEFAULT '',
            quote TEXT NOT NULL DEFAULT '',
            impact TEXT NOT NULL DEFAULT '',
            requirement TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            needs_relocation INTEGER NOT NULL DEFAULT 0,
            history_json TEXT NOT NULL DEFAULT '[]',
            close_evidence_json TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(room_id, batch_id, issue_no)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS room_budget_pools (
            room_id TEXT PRIMARY KEY,
            max_dispatches INTEGER NOT NULL DEFAULT 0,
            used_dispatches INTEGER NOT NULL DEFAULT 0,
            min_required INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS spin_guards (
            room_id TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            last_fingerprint TEXT NOT NULL DEFAULT '',
            no_progress_rounds INTEGER NOT NULL DEFAULT 0,
            paused INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT NOT NULL DEFAULT '',
            latest_round_seq INTEGER NOT NULL DEFAULT 1,
            history_json TEXT NOT NULL DEFAULT '[]',
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (room_id, scope_key)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remediation_operations (
            room_id TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (room_id, operation_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remediation_preview_consumptions (
            room_id TEXT NOT NULL,
            preview_token TEXT NOT NULL,
            operation_id TEXT NOT NULL DEFAULT '',
            request_hash TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (room_id, preview_token)
        )
    """)


# ==================== 72-01 问题清单（沿用 P# 编号、跨版迁移保留历史、禁整改说明代关闭证据） ====================
def create_issue_in_tx(store, rid, body):
    if not store.room(rid):
        raise LookupError("空间不存在")
    conn = store.conn
    batch_id = _clean(body.get("batchId"), 80)
    version_id = _clean(body.get("versionId"), 80)
    loc_key = _clean(body.get("locationKey"), 80)
    quote = _clean(body.get("quote"), 1000)
    impact = _clean(body.get("impact"), 500)
    requirement = _clean(body.get("requirement"), 1000)
    owner_id = _clean(body.get("ownerId"), 80)
    if len(str(body.get("requirement") or "").strip()) > 1000:
        raise ValueError("整改要求超过 1000 字，请拆分后重新提交")
    if not requirement:
        raise ValueError("整改要求不能为空")
    original = ("", "")
    if version_id:
        path = store.artifacts.file(rid, version_id)
        if loc_key and quote:
            original = extract(path)[0].get(loc_key, ("", ""))
    target = _change_target(requirement, quote, original[1], original[0])
    if owner_id and not any(m["id"] == owner_id for m in store.members(rid)):
        raise ValueError("责任人不属于当前空间成员")

    issue_no = _clean(body.get("issueNo"), 32)
    if not issue_no:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM remediation_issues WHERE room_id=? AND batch_id=?", (rid, batch_id)
        ).fetchone()[0]
        issue_no = f"P{cnt + 1}"
    now = _now_ms()
    iid = "iss_" + secrets.token_hex(8)
    hist = [{
        "at": now, "action": "created", "versionId": version_id,
        "target": _target_record(target),
        "locationKey": loc_key, "quote": quote, "revisionSeq": revision_of(conn, version_id),
    }]
    conn.execute(
        "INSERT INTO remediation_issues(id,room_id,batch_id,issue_no,version_id,location_key,quote,"
        "impact,requirement,owner_id,status,needs_relocation,history_json,close_evidence_json,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iid, rid, batch_id, issue_no, version_id, loc_key, quote, impact, requirement, owner_id,
         "open", 0, _jdump(hist), "{}", now, now),
    )
    return _read_issue(conn, rid, iid)


def _read_issue(conn, rid, iid):
    row = conn.execute(
        "SELECT id,room_id,batch_id,issue_no,version_id,location_key,quote,impact,requirement,owner_id,"
        "status,needs_relocation,history_json,close_evidence_json,created_at,updated_at "
        "FROM remediation_issues WHERE room_id=? AND id=?", (rid, iid),
    ).fetchone()
    if not row:
        raise LookupError("问题项不存在")
    return {
        "id": row[0], "roomId": row[1], "batchId": row[2], "issueNo": row[3],
        "versionId": row[4], "locationKey": row[5], "quote": row[6],
        "impact": row[7], "requirement": row[8], "ownerId": row[9],
        "status": row[10], "needsRelocation": bool(row[11]),
        "history": json.loads(row[12] or "[]"),
        "closeEvidence": json.loads(row[13] or "{}"),
        "createdAt": row[14], "updatedAt": row[15],
    }


def list_issues(store, rid, batch_id=""):
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        sql = "SELECT id FROM remediation_issues WHERE room_id=?"
        args = [rid]
        if batch_id:
            sql += " AND batch_id=?"
            args.append(batch_id)
        sql += " ORDER BY created_at ASC"
        ids = [r[0] for r in store.conn.execute(sql, args).fetchall()]
        return [_read_issue(store.conn, rid, i) for i in ids]


def migrate_issue_in_tx(store, rid, issue_id, new_version_id, *, relocated_key="", relocated_quote=""):
    """问题随新版本迁移：保留历史版本与原定位，位置不明时标记 needsRelocation=True 须人工重定位。"""
    conn = store.conn
    cur = _read_issue(conn, rid, issue_id)
    if cur["status"] not in ("open", "returned"):
        raise ValueError("已提交复核或已结项，不能迁移定位")
    new_path = store.artifacts.file(rid, new_version_id)
    items, _, _ = extract(new_path)

    target_key = _clean(relocated_key, 80) or cur["locationKey"]
    needs_reloc = False
    new_quote = cur["quote"]
    if relocated_key:
        if target_key not in items:
            raise ValueError("重定位位置不存在于新版文件")
        if relocated_quote and relocated_quote not in items[target_key][1]:
            raise ValueError("重定位原文与新版内容不匹配")
        new_quote = items[target_key][1][:1000]
        needs_reloc = False
    else:
        if not target_key or target_key not in items or (cur["quote"] and cur["quote"] not in items[target_key][1]):
            needs_reloc = True

    now = _now_ms()
    hist = list(cur["history"])
    hist.append({
        "at": now, "action": "migrated",
        "fromVersionId": cur["versionId"], "fromLocationKey": cur["locationKey"], "fromQuote": cur["quote"],
        "toVersionId": new_version_id, "toLocationKey": target_key,
        "needsRelocation": needs_reloc, "revisionSeq": revision_of(conn, new_version_id),
        "relocated": bool(relocated_key),
    })
    conn.execute(
        "UPDATE remediation_issues SET version_id=?, location_key=?, quote=?, needs_relocation=?, "
        "history_json=?, updated_at=? WHERE room_id=? AND id=?",
        (new_version_id, target_key, new_quote, 1 if needs_reloc else 0, _jdump(hist), now, rid, issue_id),
    )
    return _read_issue(conn, rid, issue_id)


def _norm_ws(s):
    return re.sub(r"\s+", " ", str(s or "").strip())


def _change_target(requirement, orig_quote, original="", label=""):
    """Parse an exact change request. A failed numerical parse is not a non-numeric task."""
    from agentchat_amount_context import amounts, normalize, numeric_key, subject, tokens, _CHANGE, _PHASE

    req = normalize(requirement)
    # A direction to retire the old value is distinct from a negated proposed change.
    req = re.sub(r"[,，;；。]\s*不得再?沿用原(?:数值|数|值|金额)\s*[。！!]?$", "", req)
    # A tracking identifier does not supply a target amount. Keep any adjacent unit and
    # every actual numeric expression available to the conservative amount parser.
    req = re.sub(r"(?<![A-Za-z0-9_])[A-Za-z]+(?:_[A-Za-z]+)+_\d+(?=$|[\s，,。；;])", "", req)
    values = list(tokens(req))
    vague = {"reason": "无法唯一确定目标数值、单位或口径，请拆分要求并人工复核"}
    if not values:
        if re.search(r"\d|[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]+(?:元|圆|%|吨|天|件)", _PHASE.sub("", req)):
            return vague
        # A change to tax basis can legitimately leave the number unchanged. It
        # still has to match the original subject, phase, unit and the new basis.
        requested = subject(req)
        if requested.tax and original and orig_quote and orig_quote in original:
            start = original.index(orig_quote)
            rows = [r for r in amounts(original, label) if not r.old and not r.reason
                    and start <= r.start < r.end <= start + len(orig_quote)
                    and (not requested.name or requested.name == r.owner.name)]
            if len(rows) != 1 or requested.tax == "?" or re.search(r"不要|不得|不应|禁止|取消|尚未|是否|[？?]", req):
                return vague
            row = rows[0]
            if row.owner.tax and requested.tax != row.owner.tax:
                from agentchat_amount_context import Subject
                wanted = Subject(row.owner.name, requested.tax, row.owner.phase, row.owner.period)
                if not wanted.name or not requested.accepts(wanted):
                    return vague
                parsed = row.parsed
                return {"raw": parsed["rawToken"], "value": parsed["value"], "unit": parsed["unit"],
                        "currency": numeric_key(parsed)[2], "subject": wanted.label(), "scope": wanted.name,
                        "tax": wanted.tax, "phase": wanted.phase, "period": wanted.period, "key": numeric_key(parsed)}
        return {}
    if (len(values) > 2 or any(t.reason for t in values)
            or re.search(r"不得|不应|并非|不要|禁止|至少|至多|上限|下限|不低于|不超过|以上|以下|左右|约为|大约|或者|[~～±]|"
                         r"否决|取消|驳回|撤销|拒绝|不采[用纳]|不建议|尚未|未获|未批|暂缓|拟议|是否|[？?]|不予|不再|无需|毋须|勿|严禁", req)):
        return vague
    target = values[-1]
    former = None
    # Only assign a previous value when the relation and direction are explicit.
    if len(values) == 2:
        former = values[0]
        gap = req[former.end:target.start]
        if (re.fullmatch(r"\s*[,，]?\s*而非\s*", gap)
                and re.search(_CHANGE + r"\s*(?:人民币)?\s*$", req[:former.start])):
            former, target = target, former
        elif not (re.search(_CHANGE + r"\s*(?:人民币)?\s*$", gap) or
                  (re.search(r"原值|原为|原金额|原数|此前|原批复", req[:former.start])
                   and re.fullmatch(r"\s*[，,;；]?\s*(?:请|应|须)?(?:按|以|采用)\s*(?:人民币)?\s*", gap)
                   and re.search(r"重列|改列|列示|填报|为准|入账", req[target.end:]))):
            return vague
    if len(values) == 1 and not re.search(_CHANGE + r"|须为|应为|应是|采用|以|按|列示|核定|订正|更改|修订|填报|统一为|目标|写为|更新|修正|改用|确认", req):
        return vague
    if re.search(r"或|至|改为|调整为|而非|有误|错误|不对|作废|否决|不正确", req[values[-1].end:]):
        return vague
    remaining = req
    for t in reversed(values):
        remaining = remaining[:t.start] + " " + remaining[t.end:]
    if re.search(r"\d", _PHASE.sub("", re.sub(r"(?:19|20)\d\d年(?:度|[01]?\d月)?", "", remaining))):
        return vague
    old = original or orig_quote
    pos = old.find(orig_quote)
    if pos < 0 or not orig_quote or old.find(orig_quote, pos+1) >= 0:
        return vague
    wanted = subject(req)
    old_rows = [r for r in amounts(old, label) if pos <= r.start and r.end <= pos+len(orig_quote) and not r.old]
    relevant = [r for r in old_rows if not r.reason and (not wanted.name or wanted.name == r.owner.name)
                and "?" not in wanted.merge(r.owner).parts()]
    if len(relevant) != 1:
        return vague
    original_row = relevant[0]
    wanted = wanted.merge(original_row.owner)
    if not wanted.name or "?" in wanted.parts():
        return vague
    if former and numeric_key(former.parsed) != numeric_key(original_row.parsed):
        return {"reason": "整改要求中的原值与问题版本不符，请人工复核"}
    parsed = target.parsed
    return {"raw": parsed["rawToken"], "value": parsed["value"], "unit": parsed["unit"],
            "currency": numeric_key(parsed)[2], "subject": wanted.label(), "scope": wanted.name,
            "tax": wanted.tax, "phase": wanted.phase, "period": wanted.period, "key": numeric_key(parsed)}


def _target_record(target):
    return {k: v for k, v in target.items() if k != "key"}


def close_issue_in_tx(store, rid, issue_id, body, *, actor="我", authorized=True):
    """72-01/72-03/R03: 关闭问题必须具备证明目标变化的新证据且由获授权者放行；原句未变、同旧版、跨文件或错科目均拒关。"""
    if not authorized:
        raise PermissionError("仅获授权审校/负责人可执行关闭放行")
    conn = store.conn
    cur = _read_issue(conn, rid, issue_id)
    if cur["status"] != "open":
        raise ValueError("问题已处理，请刷新查看已留存的决定")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback_remediation_links'").fetchone() and conn.execute(
            "SELECT 1 FROM feedback_remediation_links WHERE room_id=? AND issue_id=?", (rid, issue_id)).fetchone():
        raise ValueError("该项关联了手机意见，请在项目复核中提交并核对全部意见")
    checked = verify_issue_revision(store, rid, cur, body)
    now = _now_ms()
    close_ev = dict(checked, reviewer=actor, closedAt=now)
    hist = list(cur["history"])
    hist.append({"at": now, "action": "closed", "reviewer": actor, "verifiedVersionId": checked["verifiedVersionId"],
                 "verifiedLocationKey": checked["verifiedLocationKey"]})
    conn.execute(
        "UPDATE remediation_issues SET status='closed', close_evidence_json=?, history_json=?, updated_at=? "
        "WHERE room_id=? AND id=?",
        (_jdump(close_ev), _jdump(hist), now, rid, issue_id),
    )
    return _read_issue(conn, rid, issue_id)


def verify_issue_revision(store, rid, cur, body, *, read_location=False):
    """Validate a retained revision without changing the decision or the audit history."""
    conn = store.conn
    if cur["needsRelocation"]:
        raise ValueError("问题位置在新版中尚未人工重定位，禁止关闭")
    ev_vid = _clean(body.get("verifiedVersionId"), 80)
    ev_loc = _clean(body.get("verifiedLocationKey"), 80)
    ev_quote = _clean(body.get("verifiedQuote"), 1000)
    explanation = _clean(body.get("explanation"), 1000)
    if not ev_vid or not ev_loc or (not ev_quote and not read_location):
        raise ValueError("整改说明不能代替关闭证据，必须提供经核验的新版文件版本、定位及原文证据")
    # 校验关闭证据真实存在于对应留存快照的对应位置
    v_path = store.artifacts.file(rid, ev_vid)
    items, _, warnings = extract(v_path)
    if read_location and not ev_quote and ev_loc in items:
        ev_quote = items[ev_loc][1].strip()
        if len(ev_quote) > 4000:
            raise ValueError("原文过长，请明确选择核对位置与引文")
    if not ev_quote or ev_loc not in items or ev_quote not in items[ev_loc][1]:
        raise ValueError("所提供的关闭证据与留存版本原文不符，已拒绝关闭")

    # R03: 与问题创建时的整改前原句、原版本及所属成果文件比对
    created_rec = next((h for h in (cur.get("history") or []) if h.get("action") == "created"), None) or {}
    orig_vid = str(created_rec.get("versionId") or cur.get("versionId") or "").strip()
    orig_loc = str(created_rec.get("locationKey") or cur.get("locationKey") or "").strip()
    orig_quote = str(created_rec.get("quote") or cur.get("quote") or "").strip()
    norm_orig = _norm_ws(orig_quote)
    norm_ev = _norm_ws(ev_quote)
    norm_line = _norm_ws(items[ev_loc][1])

    # The issue may be filed after later drafts were registered. Bind it to the
    # problem revision, not the issue creation time or a deduplicated blob's mtime.
    bound_vid = cur["versionId"]
    start = created_rec.get("revisionSeq") or revision_of(conn, orig_vid)
    if not orig_vid or not bound_vid or not start or not orig_loc or not orig_quote:
        raise ValueError("缺少问题版本的修订顺序或原文定位，无法核实变化，请人工复核")
    original = store.artifacts.file(rid, orig_vid)
    before, _, before_warnings = extract(original)
    if orig_loc not in before or orig_quote not in before[orig_loc][1] or before_warnings or warnings:
        raise ValueError("问题原文不符或材料未能完整提取，请人工复核后再关闭")
    if ev_loc != cur["locationKey"]:
        raise ValueError("证据位置已变化，请先迁移问题并人工重定位")
    original_art = store.artifacts._version(rid, orig_vid)[0]
    bound_art = store.artifacts._version(rid, bound_vid)[0]
    ev_art = store.artifacts._version(rid, ev_vid)[0]
    migration = next((h for h in reversed(cur["history"]) if h["action"] == "migrated"), {})
    if ev_art != bound_art or (ev_art != original_art and not migration.get("relocated")):
        raise ValueError("请使用同一成果的后续修订。跨文件时须显式迁移并人工重定位")
    current = conn.execute(
        "SELECT version_id FROM work_current_versions WHERE artifact_id=?", (ev_art,)
    ).fetchone()
    seq = revision_of(conn, ev_vid)
    if conn.execute("SELECT 1 FROM work_artifact_revisions WHERE seq=? AND origin='baseline'", (seq,)).fetchone():
        raise ValueError("升级前仅保留快照，无法证明修订顺序。请登记实际修改后的稿件或人工复核")
    if (not current or current[0] != ev_vid or ev_vid == orig_vid or seq <= start
            or seq < migration.get("revisionSeq", 0)):
        raise ValueError("证据须为问题版本之后的当前修订，旧稿须恢复并重新登记后再核实")
    if store.artifacts.working_status(rid, ev_vid)["state"] not in ("same", "delivery"):
        raise ValueError("工作原件已变化或无法读取，请重新登记并核对最新版本")
    if norm_ev == norm_orig or norm_line == _norm_ws(before[orig_loc][1]):
        raise ValueError("原文未变化，问题仍待整改。请核实新版或另行记录人工豁免")

    from agentchat_amount_context import check_context, Subject
    target = _change_target(cur["requirement"], orig_quote, before[orig_loc][1], before[orig_loc][0])
    if target.get("reason"):
        raise ValueError(target["reason"] + "，问题保持待处理")
    if not target and re.search(r"金额|数额|投资|单价|费用|工程费|合同价|成本|利润|收入|资本金", cur["requirement"]):
        # Without an exact amount, an authorized person can still attest to a real change.
        # Never allow a moved comma, a different item or a rewording of the same amount.
        from agentchat_amount_context import amounts, numeric_key, subject
        prior_rows = [r for r in amounts(orig_quote) if not r.old and not r.reason]
        if len(prior_rows) != 1 or not prior_rows[0].owner.name:
            raise ValueError("未明确目标金额，且问题科目无法唯一定位，请人工复核")
        expected = prior_rows[0].owner.merge(subject(cur["requirement"]))
        candidates = [r for r in amounts(ev_quote) if not r.old and expected.accepts(r.owner)]
        if (len(candidates) != 1 or numeric_key(candidates[0].parsed) == numeric_key(prior_rows[0].parsed)
                or not explanation):
            raise ValueError("请补充同科目的真实改值证据和人工核实说明，或列明目标数值")
        target = dict(scope=expected.name, tax=expected.tax, phase=expected.phase, period=expected.period,
                      key=numeric_key(candidates[0].parsed), raw=candidates[0].parsed["rawToken"], humanVerified=True)
    if target:
        wanted = Subject(target["scope"], target["tax"], target["phase"], target["period"])
        label, raw = items[ev_loc]
        ok, reason = check_context(raw, label, wanted, ev_quote, key=target["key"], items=items, location=ev_loc)
        if not ok:
            raise ValueError(f"要求{wanted.label()}改为{target['raw']}。{reason}，问题保持待处理")

    return {
        "verifiedVersionId": ev_vid, "verifiedLocationKey": ev_loc,
        "verifiedQuote": ev_quote, "explanation": explanation, "target": _target_record(target),
        "revisionSeq": seq, "originalRevisionSeq": start,
    }


def waive_issue_in_tx(store, rid, issue_id, body, *, actor="我", authorized=True):
    """R03: 人工豁免另行记录（status='waived'），绝不混同为已完成整改关闭。"""
    if not authorized:
        raise PermissionError("仅获授权审校/负责人可执行人工豁免")
    reason = _clean(body.get("reason") or body.get("waiverReason"), 1000)
    if not reason:
        raise ValueError("人工豁免必须填写明确的豁免原因")
    conn = store.conn
    cur = _read_issue(conn, rid, issue_id)
    now = _now_ms()
    if cur["status"] in ("closed", "confirmed", "waived"):
        raise ValueError("该问题已有结论，无法用豁免覆盖")
    waiver_ev = {
        "waived": True,
        "reason": reason,
        "reviewer": actor,
        "waivedAt": now,
    }
    hist = list(cur["history"])
    hist.append({"at": now, "action": "waived", "reviewer": actor, "reason": reason})
    conn.execute(
        "UPDATE remediation_issues SET status='waived', close_evidence_json=?, history_json=?, updated_at=? "
        "WHERE room_id=? AND id=?",
        (_jdump(waiver_ev), _jdump(hist), now, rid, issue_id),
    )
    return _read_issue(conn, rid, issue_id)


# ==================== 72-02 / 72-03 增强影响预览与局部执行 ====================
def remediation_impact_preview(store, rid, body):
    """区分直接、间接受影响、不变可沿用、影响不明（禁止自动沿用）；允许用户扩大范围，禁止移除必要依赖。"""
    batch_id = _clean(body.get("batchId"), 80)
    changed_root = _clean(body.get("root") or body.get("changedTaskId"), 80)
    changed_vid = _clean(body.get("changedVersionId") or body.get("versionId"), 80)
    changed_fields = [str(f).strip() for f in (body.get("changedFields") or []) if str(f).strip()]
    expand_tasks = [str(t).strip() for t in (body.get("expandTasks") or []) if str(t).strip()]
    explicit_selected = body.get("selected")

    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        plan = store.collaboration._workflow_plan(rid, batch_id)
        if not plan.get("tasks"):
            raise LookupError("找不到对应的原分工批次")
        tasks = {t["id"]: t for t in plan["tasks"]}
        rows = store.conn.execute(
            "SELECT a.item_id, a.agent_id, a.dependencies, a.job_id, COALESCE(j.status,'waiting'), "
            "COALESCE(j.result_msg_id,'') FROM collaboration_assignments a "
            "LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "WHERE a.room_id=? AND a.batch_id=? ORDER BY a.rowid",
            (rid, batch_id),
        ).fetchall()
        by_id = {r[0]: {"agentId": r[1], "deps": json.loads(r[2] or "[]"), "jobId": r[3], "status": r[4], "resultMsgId": r[5]} for r in rows}

        # 确定直接受影响任务
        direct = set()
        if changed_root and changed_root in tasks:
            direct.add(changed_root)
        if changed_vid:
            for tid, t in tasks.items():
                if changed_vid in (t.get("inputVersionIds") or []) or changed_vid in (t.get("inputs") or ""):
                    direct.add(tid)
                jid = by_id.get(tid, {}).get("jobId") or ""
                if jid and store.conn.execute(
                    "SELECT 1 FROM work_submissions WHERE job_id=? AND version_id=?", (jid, changed_vid)
                ).fetchone():
                    direct.add(tid)
        if changed_fields:
            for tid, t in tasks.items():
                if any(cf in (t.get("prompt") or "") or cf in (t.get("inputs") or "") for cf in changed_fields):
                    direct.add(tid)

        # 传播间接受影响任务（严格沿 dependsOn）
        indirect = set()
        frontier = set(direct)
        while True:
            nxt = {
                tid for tid, info in by_id.items()
                if tid not in direct and tid not in indirect and any(d in frontier for d in info["deps"])
            }
            if not nxt:
                break
            indirect |= nxt
            frontier |= nxt

        required_set = direct | indirect
        # 检查每个未受影响任务的依据完整性：若版本损坏/原消息缺失/状态非完成 -> 归为 unknown（影响不明，禁止直接沿用！）
        unknown = set()
        unaffected = set()
        unknown_reasons = {}
        for tid, t in tasks.items():
            if tid in required_set:
                continue
            info = by_id.get(tid) or {}
            reasons = []
            if info.get("status") != "completed" or not info.get("resultMsgId"):
                reasons.append("原任务尚未完成或缺少交付依据")
            else:
                # 检查输入留存版本是否仍然可读完整
                for iv in (t.get("inputVersionIds") or []):
                    try:
                        store.artifacts.file(rid, iv)
                    except Exception:
                        reasons.append(f"依赖输入版本 {iv} 已失效或不可读")
                # 检查原结果消息是否仍存在（未被撤回）
                if not store.conn.execute(
                    "SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, info["resultMsgId"])
                ).fetchone():
                    reasons.append("原交付消息已不可用")
            if body.get("unknownImpactTasks") and tid in (body.get("unknownImpactTasks") or []):
                reasons.append("存在未登记的外部依赖或影响范围不明")
            if reasons:
                unknown.add(tid)
                unknown_reasons[tid] = "；".join(reasons)
            else:
                unaffected.add(tid)

    # 校验用户选择的范围：允许扩大，禁止移除必要受影响依赖或直接沿用 unknown 项
    blocks = []
    if isinstance(explicit_selected, list):
        selected = [tid for tid in tasks if tid in explicit_selected]
        missing_req = sorted(required_set - set(selected))
        if missing_req:
            blocks.append(f"移除必要受影响任务/依赖（{'、'.join(missing_req)}）将导致结果不一致，已阻断，请重新校验或保留全部必选依赖")
    else:
        selected = [tid for tid in tasks if tid in (required_set | set(expand_tasks))]

    # 影响不明的任务：如果既未选中重做、又要被作为前置沿用，则禁止直接沿用
    reused_accepted = []
    unknown_blocked = []
    for tid in tasks:
        if tid in selected:
            continue
        if tid in unknown:
            unknown_blocked.append({"itemId": tid, "reason": unknown_reasons[tid], "canReuse": False})
            blocks.append(f"任务「{tid}」影响不明（{unknown_reasons[tid]}），禁止直接沿用，请核对或纳入重做范围")
        else:
            info = by_id[tid]
            reused_accepted.append({
                "itemId": tid, "jobId": info["jobId"], "resultMsgId": info["resultMsgId"],
                "canReuse": True, "note": "未受本次变更影响，完整保留原验收结论并复用",
            })

    items_view = []
    for tid in tasks:
        cat = "direct" if tid in direct else ("indirect" if tid in indirect else ("unknown" if tid in unknown else "unaffected"))
        items_view.append({
            "itemId": tid, "impactLevel": cat, "selected": tid in selected,
            "canReuse": cat == "unaffected",
            "reason": unknown_reasons.get(tid, ""),
            "dependsOn": by_id[tid]["deps"],
        })

    min_calls = len(selected)
    max_calls = sum(int(tasks[tid].get("budget") or 1) for tid in selected)
    # 检查预算缺口
    pool = get_room_budget_pool(store, rid)
    shortfall = 0
    if pool["maxDispatches"] > 0 and min_calls > pool["remainingDispatches"]:
        shortfall = min_calls - pool["remainingDispatches"]
        blocks.append(f"空间派单预算不足：至少需要 {min_calls} 单，当前仅剩 {pool['remainingDispatches']} 单（缺口 {shortfall} 单）")

    # R04: 预览令牌绑定材料（版本与内容摘要）、字段/根任务与操作范围，确保不同材料/新版修订的第二轮整改生成可执行新令牌，
    # 而已消费的同一预览在预览阶段即明示阻断原因且执行阶段拒绝重放。
    with store.lock:
        changed_sha = ""
        if changed_vid:
            vrow = store.conn.execute("SELECT digest FROM work_versions WHERE id=?", (changed_vid,)).fetchone()
            changed_sha = str(vrow[0] or "") if vrow else ""

    tok = hashlib.sha256(_jdump({
        "batchId": batch_id,
        "root": changed_root,
        "changedVersionId": changed_vid,
        "changedSha": changed_sha,
        "changedFields": sorted(changed_fields),
        "expandTasks": sorted(expand_tasks),
        "selected": selected,
        "reused": [r["itemId"] for r in reused_accepted],
        "unknown": [u["itemId"] for u in unknown_blocked],
    }).encode("utf-8")).hexdigest()[:24]

    with store.lock:
        prior_consumed = store.conn.execute(
            "SELECT batch_id FROM remediation_preview_consumptions WHERE room_id=? AND preview_token=?",
            (rid, tok),
        ).fetchone()
    already_consumed = bool(prior_consumed)
    if already_consumed:
        blocks.append(f"该材料与范围的整改预览已执行消费（批次 {prior_consumed[0]}），请更新材料版本或调整范围后重新预览")

    return {
        "readOnly": True,
        "batchId": batch_id,
        "direct": sorted(direct),
        "indirect": sorted(indirect),
        "unaffected": sorted(unaffected),
        "unknown": unknown_blocked,
        "selected": selected,
        "reusedAccepted": reused_accepted,
        "items": items_view,
        "estimatedMinCalls": min_calls,
        "estimatedMaxCalls": max_calls,
        "budgetShortfall": shortfall,
        "blocked": blocks,
        "alreadyConsumed": already_consumed,
        "canExecute": len(blocks) == 0 and len(selected) > 0,
        "previewToken": tok,
    }


def execute_scoped_remediation_in_tx(store, rid, body, *, actor="我", authorized=True):
    """72-03 / R04: 局部执行新批次：事务内先查重（重试返回原批次、同号异参拒绝），原子扣减预算并持久化操作记录。"""
    if not authorized:
        raise PermissionError("仅获授权审校/负责人可放行局部整改执行")
    conn = store.conn
    op_id = _clean(body.get("operationId") or body.get("clientRequestId"), 120)
    req_fp = hashlib.sha256(_jdump({
        "batchId": _clean(body.get("batchId"), 80),
        "root": _clean(body.get("root") or body.get("changedTaskId"), 80),
        "changedVersionId": _clean(body.get("changedVersionId") or body.get("versionId"), 80),
        "changedFields": [str(f).strip() for f in (body.get("changedFields") or []) if str(f).strip()],
        "expandTasks": [str(t).strip() for t in (body.get("expandTasks") or []) if str(t).strip()],
        "selected": body.get("selected") if isinstance(body.get("selected"), list) else None,
        "unknownImpactTasks": body.get("unknownImpactTasks") if isinstance(body.get("unknownImpactTasks"), list) else None,
        "previewToken": _clean(body.get("previewToken"), 80),
    }).encode("utf-8")).hexdigest()

    # R04: 事务内先查重——重试返回原批次，同号异参立即 409 拒绝，并发与重启后均只占用一次额度
    if op_id:
        prior_op = conn.execute(
            "SELECT request_hash, result_json FROM remediation_operations WHERE room_id=? AND operation_id=?",
            (rid, op_id),
        ).fetchone()
        if prior_op:
            if prior_op[0] != req_fp:
                raise ValueError("operation_conflict: 同一操作编号（operationId）已用于不同参数的整改确认请求，已拒绝重复执行")
            saved_res = json.loads(prior_op[1])
            saved_res["idempotent"] = True
            return saved_res

    pv = remediation_impact_preview(store, rid, body)
    preview_tok = str(body.get("previewToken") or "").strip()
    if preview_tok != pv["previewToken"]:
        raise ValueError("影响预览已变化，请重新生成预览")

    # R04: previewToken 一次性消费校验——不同 operationId 或省略 operationId 均不得复用已消费的预览令牌创建重复批次
    consumed = conn.execute(
        "SELECT operation_id, batch_id FROM remediation_preview_consumptions WHERE room_id=? AND preview_token=?",
        (rid, preview_tok),
    ).fetchone()
    if consumed:
        raise ValueError(
            "operation_conflict: 该影响预览令牌（previewToken）已被执行消费，不得重复派单；请重新生成影响预览并携带唯一 operationId"
        )
    if not pv["canExecute"]:
        raise ValueError("；".join(pv["blocked"]) or "当前不满足局部执行条件")

    parent = pv["batchId"]
    selected = pv["selected"]
    plan = store.collaboration._workflow_plan(rid, parent)
    members = store.collaboration._members(rid)
    tasks = [dict(t) for t in plan["tasks"] if t["id"] in selected]
    # 校验成员状态
    for t in tasks:
        if t["agentId"] not in members or store.get_agent_guard(rid, t["agentId"]).get("paused"):
            raise ValueError(f"任务「{t['id']}」负责人不可用或已暂停")

    new_batch = "batch_" + secrets.token_hex(8)
    reused_map = {r["itemId"]: r for r in pv["reusedAccepted"]}
    # 创建新批次（原 parent 批次记录原样保留，绝不覆盖！）
    new_plan = dict(plan, tasks=tasks, parentBatchId=parent, reusedAccepted=pv["reusedAccepted"], authorizedBy=actor)
    conn.execute("INSERT INTO workflow_plans VALUES(?,?,?)", (new_batch, rid, _jdump(new_plan)))
    for t in tasks:
        tid = t["id"]
        # 仅保留在本新批次内的内部依赖；指向未变已验收前置的依赖转为只读上下文来源
        inner_deps = [d for d in (t.get("dependsOn") or []) if d in selected]
        reused_refs = [reused_map[d] for d in (t.get("dependsOn") or []) if d in reused_map]
        reused_note = ""
        if reused_refs:
            reused_note = "\n\n沿用未变已验收前置：" + "、".join(f"{r['itemId']}({r['resultMsgId']})" for r in reused_refs)
        old_row = conn.execute(
            "SELECT sources FROM collaboration_assignments WHERE room_id=? AND batch_id=? AND item_id=?",
            (rid, parent, tid),
        ).fetchone()
        src_json = old_row[0] if old_row else "[]"
        conn.execute(
            "INSERT INTO collaboration_assignments(batch_id,item_id,room_id,agent_id,prompt,"
            "inputs,deliverable,dependencies,sources,member_version,nodes) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (new_batch, tid, rid, t["agentId"], t["prompt"] + reused_note, t.get("inputs", ""),
             t.get("deliverable", ""), _jdump(inner_deps), src_json,
             members[t["agentId"]]["memberConfigVer"], _jdump(t.get("nodes", []))),
        )
    jobs = store.collaboration._release_ready(rid, new_batch)
    result = {
        "ok": True,
        "batchId": new_batch,
        "parentBatchId": parent,
        "selected": selected,
        "reusedAccepted": pv["reusedAccepted"],
        "jobIds": jobs,
        "originalBatchPreserved": True,
    }
    now_exec = _now_ms()
    conn.execute(
        "INSERT INTO remediation_preview_consumptions(room_id,preview_token,operation_id,request_hash,batch_id,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (rid, preview_tok, op_id, req_fp, new_batch, now_exec),
    )
    if op_id:
        conn.execute(
            "INSERT INTO remediation_operations(room_id,operation_id,request_hash,batch_id,result_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, op_id, req_fp, new_batch, _jdump(result), now_exec),
        )
    return result


# ==================== 72-04 分开说明额度（重试不虚增逻辑派单，未知成本不填零） ====================
def get_room_budget_pool(store, rid):
    with store.lock:
        row = store.conn.execute(
            "SELECT max_dispatches, used_dispatches, min_required, updated_at FROM room_budget_pools WHERE room_id=?",
            (rid,),
        ).fetchone()
    if not row:
        return {"maxDispatches": 0, "usedDispatches": 0, "remainingDispatches": None, "minRequired": 0, "updatedAt": 0}
    mx, used, mn, uat = int(row[0]), int(row[1]), int(row[2]), int(row[3])
    return {
        "maxDispatches": mx,
        "usedDispatches": used,
        "remainingDispatches": max(0, mx - used) if mx > 0 else None,
        "minRequired": mn,
        "updatedAt": uat,
    }


def configure_room_budget_in_tx(store, rid, max_dispatches, *, min_required=0, reset_used=False):
    if not store.room(rid):
        raise LookupError("空间不存在")
    mx = max(0, min(int(max_dispatches or 0), 10000))
    mn = max(0, min(int(min_required or 0), 10000))
    cur = store.conn.execute("SELECT used_dispatches FROM room_budget_pools WHERE room_id=?", (rid,)).fetchone()
    used = 0 if (reset_used or not cur) else int(cur[0])
    now = _now_ms()
    store.conn.execute(
        "INSERT OR REPLACE INTO room_budget_pools(room_id, max_dispatches, used_dispatches, min_required, updated_at) "
        "VALUES(?,?,?,?,?)",
        (rid, mx, used, mn, now),
    )
    return {
        "roomId": rid, "maxDispatches": mx, "usedDispatches": used,
        "remainingDispatches": max(0, mx - used) if mx > 0 else None,
        "minRequired": mn,
    }


def consume_budget_in_tx(conn, rid, count=1):
    """72-06: 事务内原子检查与扣减空间派单预算，确保并发竞争时绝不超扣；重启后从 SQLite 持久延续。"""
    n = max(1, int(count or 1))
    row = conn.execute(
        "SELECT max_dispatches, used_dispatches FROM room_budget_pools WHERE room_id=?", (rid,)
    ).fetchone()
    if not row:
        return {"ok": True, "limited": False}
    mx, used = int(row[0]), int(row[1])
    if mx <= 0:
        # 仅统计已用，不限制上限
        conn.execute(
            "UPDATE room_budget_pools SET used_dispatches=used_dispatches+?, updated_at=? WHERE room_id=?",
            (n, _now_ms(), rid),
        )
        return {"ok": True, "limited": False, "usedDispatches": used + n}
    cur = conn.execute(
        "UPDATE room_budget_pools SET used_dispatches=used_dispatches+?, updated_at=? "
        "WHERE room_id=? AND used_dispatches+?<=max_dispatches",
        (n, _now_ms(), rid, n),
    )
    if cur.rowcount != 1:
        rem = max(0, mx - used)
        return {
            "ok": False, "limited": True, "shortfall": n - rem,
            "maxDispatches": mx, "usedDispatches": used, "remainingDispatches": rem,
            "error": f"派单预算不足（需要 {n} 单，仅剩 {rem} 单，缺口 {n - rem} 单）",
        }
    return {
        "ok": True, "limited": True,
        "maxDispatches": mx, "usedDispatches": used + n,
        "remainingDispatches": mx - (used + n),
    }


def get_cost_quota_breakdown(store, server, rid):
    """72-04: 分项展示流程派单、尝试次数、整改轮次、成员限制、手机直派额度与真实回报用量（未知成本不填零）。"""
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        c = store.conn
        workflow_dispatches = c.execute("SELECT COUNT(*) FROM dispatch_jobs WHERE room_id=?", (rid,)).fetchone()[0]
        # A queued job with no attempts must not cancel another job's retries.
        attempt_count, retry_attempts = c.execute(
            "SELECT COUNT(*),COUNT(*)-COUNT(DISTINCT job_id) FROM dispatch_attempts WHERE room_id=?",
            (rid,)).fetchone()
        redo_rounds = c.execute(
            "SELECT COUNT(*) FROM evidence_rounds WHERE room_id=? AND json_extract(data,'$.kind')='redo'", (rid,)
        ).fetchone()[0]
        review_rounds = 0
        for (raw_r,) in c.execute("SELECT data FROM review_runs WHERE room_id=?", (rid,)).fetchall():
            try:
                review_rounds += int(json.loads(raw_r).get("round") or 0)
            except Exception:
                pass
        human_followups = c.execute(
            "SELECT COUNT(*) FROM messages WHERE room_id=? AND author_type='human' AND simulated=0", (rid,)
        ).fetchone()[0]
        members = store.members(rid)
        usage = store.room_usage_summary(rid, members)
        member_limits = []
        for m in members:
            gd = store.check_guard(rid, m["id"])
            member_limits.append({
                "agentId": m["id"], "name": m["name"], "paused": gd["paused"],
                "maxCallsHour": gd["maxCallsHour"], "callsHour": gd["callsHour"],
                "remainingCallsHour": (max(0, gd["maxCallsHour"] - gd["callsHour"]) if gd["maxCallsHour"] else None),
                "maxTokensRoom": gd["maxTokensRoom"], "tokensRoom": gd["tokensRoom"],
                "remainingTokensRoom": (max(0, gd["maxTokensRoom"] - gd["tokensRoom"]) if gd["maxTokensRoom"] else None),
                "allowed": gd["allowed"], "reason": gd["reason"],
            })
        pool = get_room_budget_pool(store, rid)

    mobile_quota = {}
    mob = getattr(server, "mobile", None)
    if mob is not None and hasattr(mob, "_remote_guard_status"):
        mobile_quota = mob._remote_guard_status()

    # 72-04: 仅显示实际回报的用量，未知真实账单费用绝不填 0！
    reported_calls = int(usage.get("roomCalls") or 0)
    reported_tokens = int(usage.get("roomTokens") or 0)
    return {
        "roomId": rid,
        "workflowDispatches": workflow_dispatches,
        "attemptCount": attempt_count,
        "retryAttempts": retry_attempts,
        "retriesInflateDispatches": False,
        "remediationRounds": redo_rounds + review_rounds,
        "humanFollowups": human_followups,
        "memberLimits": member_limits,
        "mobileDirectQuota": mobile_quota,
        "roomBudgetPool": pool,
        "usage": {
            "reportedCalls": reported_calls,
            "departedCalls": usage["departedCalls"], "blockedCount": usage["roomBlocked"],
            "estimatedTokens": reported_tokens if reported_calls > 0 else None,
            "reportedUsage": usage.get("reportedUsage"),
            "actualCostReported": False,
            "actualCostAmount": None,
            "costDisplay": "未知（当前接入未回报真实账单费用，不以 0 代替）",
        },
    }


# ==================== 72-05 制止空转（忽略回执/空回复/重复通知，连续两轮无新增暂停，旧回复不覆盖新轮） ====================
_RECEIPT_PATTERNS = re.compile(
    r"^(?:收到|已收到|好的|明白|了解|知道了|ok|ack|roger|done|已完成|重复完成|确认收到|正在处理|稍候|收到任务)[！!。.\s,，~～]*$",
    re.IGNORECASE,
)


def is_noop_or_receipt_message(text):
    s = re.sub(r"[@＠][^\s:：,，;；。.!！?？、]+", "", str(text or "")).strip()
    if not s:
        return True
    if _RECEIPT_PATTERNS.fullmatch(s):
        return True
    return False


def evaluate_spin_in_tx(store, rid, scope_key, *, text="", input_version_ids=None,
                        evidence_digest="", delivery_text="", round_seq=None):
    """72-05 / 72-T2: 检查本次轮次是否有实质新增；忽略回执/空回复；连续 2 轮无新增暂停并解释；拒绝旧轮次覆写。"""
    if not store.room(rid):
        raise LookupError("空间不存在")
    sk = _clean(scope_key or "room", 120)
    conn = store.conn
    row = conn.execute(
        "SELECT last_fingerprint, no_progress_rounds, paused, pause_reason, latest_round_seq, history_json "
        "FROM spin_guards WHERE room_id=? AND scope_key=?",
        (rid, sk),
    ).fetchone()
    last_fp = row[0] if row else ""
    no_prog = int(row[1]) if row else 0
    paused = bool(row[2]) if row else False
    pause_reason = row[3] if row else ""
    latest_seq = int(row[4]) if row else 1
    history = json.loads(row[5] or "[]") if row else []

    if round_seq is not None and int(round_seq) < latest_seq:
        raise ValueError(f"stale_round_reply: 旧轮次回复（第 {round_seq} 轮）不能覆盖当前第 {latest_seq} 轮")

    if paused:
        return {
            "scopeKey": sk, "allowed": False, "paused": True,
            "noProgressRounds": no_prog, "latestRoundSeq": latest_seq,
            "reason": pause_reason or "已因连续空转暂停，请补充新有效依据后确认继续或终止",
        }

    is_noop = is_noop_or_receipt_message(text) and is_noop_or_receipt_message(delivery_text)
    fp_payload = {
        "inputs": sorted(str(x) for x in (input_version_ids or []) if x),
        "evidence": str(evidence_digest or "").strip(),
        "delivery": re.sub(r"\s+", " ", str(delivery_text or text or "").strip())[:1000],
    }
    fp = hashlib.sha256(_jdump(fp_payload).encode("utf-8")).hexdigest()[:24]

    no_new_signal = is_noop or (bool(last_fp) and fp == last_fp)
    now = _now_ms()
    if no_new_signal:
        no_prog += 1
        note = "空回复或回执/状态通知（忽略自动接力）" if is_noop else "与上轮相比无新增输入版本、证据或实质交付变化"
        history.append({"at": now, "roundSeq": latest_seq, "progress": False, "note": note, "fp": fp})
        if no_prog >= 2:
            paused = True
            pause_reason = f"连续 {no_prog} 轮无新增输入、证据或实质交付变化（{note}），已自动暂停防空转；请补充新有效依据后确认继续，或终止本轮"
    else:
        no_prog = 0
        last_fp = fp
        history.append({"at": now, "roundSeq": latest_seq, "progress": True, "note": "检测到新增有效进展", "fp": fp})

    history = history[-20:]
    conn.execute(
        "INSERT OR REPLACE INTO spin_guards(room_id,scope_key,last_fingerprint,no_progress_rounds,"
        "paused,pause_reason,latest_round_seq,history_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (rid, sk, last_fp, no_prog, 1 if paused else 0, pause_reason, latest_seq, _jdump(history), now),
    )
    return {
        "scopeKey": sk,
        "allowed": (not paused) and (not is_noop),
        "ignoredReceipt": is_noop,
        "paused": paused,
        "noProgressRounds": no_prog,
        "latestRoundSeq": latest_seq,
        "fingerprint": fp,
        "reason": pause_reason if paused else ("已忽略回执/空回复，未触发自动接力" if is_noop else "有效进展"),
    }


def resume_spin_with_evidence_in_tx(store, rid, scope_key, *, new_evidence="", new_version_id="", note=""):
    """补充新有效依据后人工确认继续：推进 latest_round_seq，使旧轮次回复永久失效无法覆盖。"""
    if not store.room(rid):
        raise LookupError("空间不存在")
    sk = _clean(scope_key or "room", 120)
    ev_txt = _clean(new_evidence, 2000)
    vid = _clean(new_version_id, 80)
    if vid:
        store.artifacts.file(rid, vid)
    if not vid and is_noop_or_receipt_message(ev_txt):
        raise ValueError("恢复前必须提供新的有效留存版本或实质依据，不能仅提交空内容或回执")

    conn = store.conn
    row = conn.execute(
        "SELECT last_fingerprint, latest_round_seq, history_json FROM spin_guards WHERE room_id=? AND scope_key=?",
        (rid, sk),
    ).fetchone()
    old_fp = row[0] if row else ""
    next_seq = (int(row[1]) if row else 1) + 1
    history = json.loads(row[2] or "[]") if row else []

    new_fp = hashlib.sha256(_jdump({"vid": vid, "ev": ev_txt, "seq": next_seq}).encode("utf-8")).hexdigest()[:24]
    if new_fp == old_fp:
        raise ValueError("提交的材料与暂停前完全一致，请补充新增依据")
    now = _now_ms()
    history.append({"at": now, "roundSeq": next_seq, "progress": True, "note": _clean(note or "补充新依据人工确认恢复", 200), "fp": new_fp})
    conn.execute(
        "INSERT OR REPLACE INTO spin_guards(room_id,scope_key,last_fingerprint,no_progress_rounds,"
        "paused,pause_reason,latest_round_seq,history_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (rid, sk, new_fp, 0, 0, "", next_seq, _jdump(history[-20:]), now),
    )
    return {"ok": True, "scopeKey": sk, "paused": False, "latestRoundSeq": next_seq, "fingerprint": new_fp}

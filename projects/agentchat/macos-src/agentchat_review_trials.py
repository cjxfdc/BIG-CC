"""Local, blinded review of three already completed runs on one retained input.

Only the graded view may disclose the randomized assignment, filenames or costs.
The organizer attests to the shared protocol. No model calls or automatic routing.
"""
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
import secrets
from time import time
import unicodedata

from agentchat_artifacts import ArtifactError
from agentchat_evidence_review import Documents, _enabled, _hash, _text


GROUPS = {"single": "单助手", "pair": "主笔加独立复核", "parallel": "多人并行"}
LABELS = "ABC"


def schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS review_trial_events(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          trial_id TEXT NOT NULL, action TEXT NOT NULL, data TEXT NOT NULL,
          request_id TEXT NOT NULL, request_hash TEXT NOT NULL, created_at INTEGER NOT NULL,
          UNIQUE(room_id,trial_id,action), UNIQUE(room_id,request_id));
    """)


def _int(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ArtifactError(f"{name}须为 {low} 至 {high} 的整数")
    return value


def _money(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?", value):
        raise ArtifactError("费用请按人民币元填写非负数，最多六位小数。无法计量时留空")
    return value


def _snapshot(documents, version, source=False):
    meta, items, cells = documents.load(version)
    if Path(meta["file"]).suffix.lower() == ".xlsx" and not source:
        raise ArtifactError("三份答复请选择 Word、Markdown 或纯文本")
    # Omit authors, file paths, Word comments, headers, footers and properties.
    # Only literal text is shown to the reviewer. No inline HTML or active content.
    lines = []
    size = 0
    for key, (loc, text) in items.items():
        if not re.match(r"^(?:[LP]\d+$|T\d+R\d+C\d+$|S:)", key):
            continue
        if cells and (cells[key]["unverifiedReason"] or cells[key].get("hasFormula")):
            raise ArtifactError("盲评材料含公式或未核实的单元格，请另存经复算的值并脱敏")
        line = f"[{key}] {text}" if source or key.startswith("T") else text
        size += len(line) + 1
        if size > 30000:
            raise ArtifactError("单份盲评材料超过 30000 字，请拆分为独立样本后再试")
        lines.append(line)
    if not any(text.strip() for k, (_, text) in items.items() if re.match(r"^(?:[LP]\d+$|T\d+R\d+C\d+$|S:)", k)):
        raise ArtifactError("需要包含可读正文的脱敏文件")
    return dict(meta=meta, text="\n".join(lines).strip())


def _issue_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or re.search(r"[\x00-\x1f]", value):
        raise ArtifactError("问题编号或简述须为 1 至 80 字的单行文本")
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _new_trial(store, rid, body):
    _enabled(store)
    if body.get("attested") is not True:
        raise ArtifactError("请确认已脱敏并使用相同材料、任务要求、时间上限和计费口径")
    prompt = _text(body, "prompt", 500)
    limit = _int(body.get("limitMinutes"), 1, 1440, "时间上限（分钟）")
    billing = _text(body, "billing", 240)
    task_category = _text(body, "taskCategory", 40, False)
    rubric_version = _text(body, "rubricVersion", 40, False) or "v1"
    # Frozen at creation. Never copy the answer key to the reviewer packet.
    critical = body.get("critical", [])
    if not isinstance(critical, list) or len(critical) > 200:
        raise ArtifactError("关键问题清单最多 200 项")
    critical = [_issue_id(v) for v in critical]
    if len(set(critical)) != len(critical):
        raise ArtifactError("关键问题编号重复，请核对清单")
    submissions = body.get("submissions")
    if not isinstance(submissions, dict) or set(submissions) != set(GROUPS):
        raise ArtifactError("须分别提交单助手、主笔加独立复核和多人并行的三份答复")
    documents = Documents(store, rid)
    source = _snapshot(documents, _text(body, "sourceVersionId", 80), source=True)
    seen = {source["meta"]["artifactId"]}
    reports = []
    for group in GROUPS:
        data = submissions[group]
        if not isinstance(data, dict):
            raise ArtifactError("分组答复格式错误")
        cost = _money(data.get("cost"))
        unmeasured = _text(data, "unmeasured", 240, False)
        if cost is None and not unmeasured:
            raise ArtifactError("费用未知时，请记下无法计量的原因")
        out = _snapshot(documents, _text(data, "versionId", 80))
        if out["meta"]["artifactId"] in seen:
            raise ArtifactError("请选择一份共同材料和三份独立留存的答复，不能重复选同一文件")
        seen.add(out["meta"]["artifactId"])
        reports.append(dict(out, group=group, cost=cost, unmeasured=unmeasured))
    secrets.SystemRandom().shuffle(reports)
    return dict(source=source, prompt=prompt, limitMinutes=limit, billing=billing,
                taskCategory=task_category, rubricVersion=rubric_version,
                critical=critical, answers=dict(zip(LABELS, reports)))


def _packet(tid, trial):
    blind = dict(id=tid, prompt=trial["prompt"], limitMinutes=trial["limitMinutes"],
                 material=trial["source"]["text"],
                 answers=[dict(label=k, text=trial["answers"][k]["text"]) for k in LABELS])
    return dict(blind, stamp=_hash(blind))


def _score(body, packet):
    if body.get("stamp") != packet["stamp"]:
        raise ArtifactError("评分与本轮盲评材料不匹配，请核对评审表", 409)
    if body.get("reviewed") is not True:
        raise ArtifactError("请确认已逐份评分并统一相同问题的编号")
    scores = body.get("scores")
    if not isinstance(scores, dict) or set(scores) != set(LABELS):
        raise ArtifactError("必须完整提交 A、B、C 三份评分，才能揭示分组")
    graded = {}
    for label in LABELS:
        result = scores[label]
        if not isinstance(result, dict):
            raise ArtifactError("请逐份填写有效问题编号、无效意见数和人工耗时")
        ids = result.get("issues")
        if not isinstance(ids, list) or len(ids) > 200:
            raise ArtifactError("每份最多记录 200 条问题")
        normalized = [_issue_id(key) for key in ids]
        distinct = sorted(set(normalized))
        graded[label] = dict(issues=distinct, repeats=len(ids)-len(distinct),
                             invalid=_int(result.get("invalid"), 0, 10000, "无效意见数"),
                             seconds=_int(result.get("seconds"), 1, 86400, "人工复核秒数"),
                             note=_text(result, "note", 300, False))
    return graded


def _rounded(n):
    # Source prices can have six decimals. After dividing by the number
    # of additional issues, a non-zero difference must not appear free.
    scale = "0.000000000001" if 0 < abs(n) < Decimal("0.000001") else "0.000001"
    return format(n.quantize(Decimal(scale), rounding=ROUND_HALF_UP), "f").rstrip("0").rstrip(".") or "0"


def _analysis(trial, graded):
    by_group = {a["group"]: dict(label=k, file=a["meta"], cost=a["cost"], unmeasured=a["unmeasured"], **graded[k])
                for k, a in trial["answers"].items()}
    # A known line item with missing charges is not a comparable total.
    # Historical trials predate this display flag. Derive it from the sealed
    # evidence each time without rewriting the grade or its anonymous packet.
    for row in by_group.values():
        row["costComplete"] = row["cost"] is not None and not row["unmeasured"].strip()
    base = by_group["single"]
    known = set(base["issues"])
    critical = set(trial.get("critical", []))
    rows, union = [], set()
    for group, name in GROUPS.items():
        row = by_group[group]
        issues = set(row["issues"])
        union |= issues
        gain = issues - known
        if critical:
            hits = critical & issues
            newly_found = hits - known
            row.update(criticalFound=len(hits), criticalTotal=len(critical),
                       criticalRate=_rounded(Decimal(len(hits))*100/len(critical)),
                       criticalMissed=sorted(critical - issues),
                       criticalAdditional=sorted(newly_found), criticalLost=sorted((critical & known) - hits))
        delta = row["seconds"] - base["seconds"]
        fee = None
        if base["costComplete"] and row["costComplete"]:
            fee = Decimal(row["cost"]) - Decimal(base["cost"])
        if critical:
            row["costPerCritical"] = _rounded(fee/len(newly_found)) if fee is not None and newly_found else None
            row["secondsPerCritical"] = _rounded(Decimal(delta)/len(newly_found)) if newly_found else None
        rows.append(dict(row, group=group, name=name, valid=len(issues), additional=sorted(gain),
                         missed=sorted(known-issues), common=len(issues & known), net=len(issues)-len(known),
                         deltaSeconds=delta, deltaCost=_rounded(fee) if fee is not None else None,
                         secondsPerAdditional=_rounded(Decimal(delta)/len(gain)) if gain else None,
                         costPerAdditional=_rounded(fee/len(gain)) if fee is not None and gain else None))
    recommendation = ("三份答复均未检出有效问题，请核实样本与评分。"
                      if not union else "本次增加助手未检出额外有效问题，可优先考虑单助手。"
                      if union == known else "请结合新增、遗漏、无效意见和未计费用决定是否增加助手。")
    summary = {}
    if critical:
        summary.update(criticalCount=len(critical), criticalNames=list(trial.get("critical", [])),
                       allMissed=sorted(critical-union))
        if critical-union:
            recommendation = "三组均有未命中的关键问题，请核对评分编号并人工复查后再判断投入。"
        elif any(r["criticalMissed"] for r in rows):
            recommendation = "各组关键问题覆盖不同，请先核查漏项，再比较费用和人工时间。"
    return dict(**summary, groups=rows, totalDistinct=len(union), billing=trial["billing"],
                taskCategory=trial.get("taskCategory") or "",
                rubricVersion=trial.get("rubricVersion") or "v1",
                source=trial["source"]["meta"],
                recommendation=recommendation, unknownCosts=[r["name"] for r in rows if not r["costComplete"]])


def _load(conn, rid, tid):
    events = {action: (json.loads(raw), ts) for action, raw, ts in conn.execute(
        "SELECT action,data,created_at FROM review_trial_events WHERE room_id=? AND trial_id=?", (rid, tid))}
    if "create" not in events:
        raise ArtifactError("本空间没有这轮盲评", 404)
    return events


def get(store, rid, tid=""):
    with store.lock:
        if not tid:
            entries = store.conn.execute("""
                SELECT a.trial_id, json_extract(a.data,'$.prompt'),
                       COALESCE(json_extract(a.data,'$.taskCategory'),''),
                       COALESCE(json_extract(a.data,'$.rubricVersion'),'v1'),
                       a.created_at, b.created_at
                  FROM review_trial_events a LEFT JOIN review_trial_events b
                    ON a.room_id=b.room_id AND a.trial_id=b.trial_id AND b.action='grade'
                 WHERE a.room_id=? AND a.action='create' ORDER BY a.seq DESC
            """, (rid,)).fetchall()
            return {"trials": [dict(id=i, prompt=q, taskCategory=cat, rubricVersion=rv,
                                    createdAt=t, gradedAt=u) for i, q, cat, rv, t, u in entries]}
        events = _load(store.conn, rid, tid)
    trial, created = events["create"]
    response = dict(packet=_packet(tid, trial), createdAt=created, state="blind")
    if "grade" in events:
        grade, ts = events["grade"]
        response.update(state="revealed", gradedAt=ts, analysis=_analysis(trial, grade))
    return response


def apply(store, rid, body):
    action = _text(body, "action", 16)
    if action == "sheet":
        from agentchat_review_sheet import save
        item = get(store, rid, _text(body, "id", 80))
        packet = item["packet"]
        if item["state"] != "blind" or packet["stamp"] != body.get("stamp"):
            raise ArtifactError("本轮已揭示或材料不匹配，请刷新盲评", 409)
        return save(packet, body.get("targetDir"))
    request = _text(body, "requestId", 100)
    signature = _hash(body)
    with store.write_transaction() as conn:
        existing = conn.execute(
            "SELECT trial_id,request_hash FROM review_trial_events WHERE room_id=? AND request_id=?",
            (rid, request)).fetchone()
        if existing:
            if existing[1] != signature:
                raise ArtifactError("相同请求编号已用于其他操作，请刷新核实", 409)
            return dict(id=existing[0], idempotent=True)
        if action == "create":
            tid = "trial_" + secrets.token_hex(12)
            data = _new_trial(store, rid, body)
        elif action == "grade":
            tid = _text(body, "id", 80)
            events = _load(conn, rid, tid)
            if "grade" in events:
                raise ArtifactError("已收齐评分并揭示分组，既有评分不能被覆盖", 409)
            data = _score(body, _packet(tid, events["create"][0]))
        else:
            raise ArtifactError("未知的盲评操作")
        conn.execute("INSERT INTO review_trial_events(room_id,trial_id,action,data,request_id,request_hash,created_at)"
                     " VALUES(?,?,?,?,?,?,?)", (rid, tid, action, json.dumps(data, ensure_ascii=False),
                                                request, signature, int(time()*1000)))
        return dict(id=tid, idempotent=False)

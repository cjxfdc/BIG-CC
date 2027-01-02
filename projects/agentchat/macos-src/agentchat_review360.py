"""Project review table, versioned human decisions and local regression examples."""
import json
import re
from collections import Counter
from decimal import Decimal, localcontext
from time import time

from agentchat_artifacts import ArtifactError
from agentchat_evidence_review import Documents, _enabled, _hash, _text
from agentchat_suggestions import _inventory
from agentchat_amount_context import subject, amounts, numeric_key

DEFAULT = ["总投资", "工程费", "预备费"]
STATES = ("未覆盖", "缺失", "冲突", "待确认", "已核实")
STALE = "材料或决定已变化，请刷新后重新核对"


def now():
    return int(time()*1000)


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS review360_config(
      room TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE, config TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review360_events(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
      kind TEXT NOT NULL, field TEXT NOT NULL, data TEXT NOT NULL, at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS r360_events ON review360_events(room,kind,field,seq);
    CREATE TABLE IF NOT EXISTS review360_plans(
      room TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE, config TEXT NOT NULL,
      due INTEGER NOT NULL, paused INTEGER NOT NULL, baseline TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review360_runs(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
      slot INTEGER, at INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE(room,slot));
    CREATE TABLE IF NOT EXISTS review360_assignments(
      room TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, issue TEXT PRIMARY KEY,
      backup TEXT NOT NULL, due INTEGER NOT NULL, notified INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS review360_limits(
      room TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE, cap INTEGER NOT NULL, amount INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS review360_holds(
      room TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, attempt TEXT PRIMARY KEY,
      reserved INTEGER NOT NULL, manual INTEGER, note TEXT);
    """)


def save(c, rid, kind, field, data):
    return c.execute("INSERT INTO review360_events(room,kind,field,data,at) VALUES(?,?,?,?,?)",
                     (rid, kind, field, encode(data), now())).lastrowid


def events(c, rid, kind, field=None, limit=50):
    rows = c.execute("SELECT seq,field,data,at FROM review360_events WHERE room=? AND kind=? "
                     "AND (? IS NULL OR field=?) ORDER BY seq DESC LIMIT ?", (rid, kind, field, field, limit))
    return [dict(json.loads(data), seq=seq, field=f, at=at) for seq, f, data, at in rows]


def config(c, rid):
    row = c.execute("SELECT config FROM review360_config WHERE room=?", (rid,)).fetchone()
    return json.loads(row[0]) if row else None


def configure(store, rid, body):
    fields, files = body.get("fields"), body.get("files")
    if not isinstance(fields, list) or not 1 <= len(fields) <= 40 or any(
            not isinstance(f, str) or not f.strip() or len(f) > 60 for f in fields):
        raise ArtifactError("请填写 1 至 40 个核查字段，每个不超过 60 字")
    fields = list(dict.fromkeys(f.strip() for f in fields))
    available = _inventory(store, rid)
    if not isinstance(files, list) or not 1 <= len(files) <= 12:
        raise ArtifactError("请选择 1 至 12 份已登记材料")
    chosen = {}
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("id"), str) or f["id"] not in available:
            raise ArtifactError(STALE, 409)
        chosen[f["id"]] = _text(f, "author", 40, False)
    if all(chosen.values()):
        raise ArtifactError("至少保留一份原始材料，报告署名留空")
    settings = dict(fields=fields, files=chosen)
    c = store.conn
    if body.get("configStamp") != _hash(config(c, rid)):
        raise ArtifactError(STALE, 409)
    c.execute("INSERT OR REPLACE INTO review360_config VALUES(?,?)", (rid, encode(settings)))
    if settings != config_before_plan(c, rid):
        c.execute("UPDATE review360_plans SET paused=1 WHERE room=?", (rid,))
    return {"saved": True}


def config_before_plan(c, rid):
    row = c.execute("SELECT config FROM review360_plans WHERE room=?", (rid,)).fetchone()
    return json.loads(row[0])["scope"] if row else None


def _norm(text):
    return re.sub(r"\s+", "", text).strip("。；，")


def _number(n):
    if not n:
        return []
    value = Decimal(n[0])
    with localcontext() as ctx:
        ctx.prec = max(40, len(value.as_tuple().digits))
        return [str(value.normalize()) if value else "0", *n[1:]]


def _extract(docs, doc, fields, report):
    """Evaluate literal fields, including the label of a spreadsheet value, once per file."""
    vid = doc["versionId"]
    found = {f: [] for f in fields}
    gaps = {f: [] for f in fields}
    try:
        _, items, cells = docs.load(vid)
    except (ArtifactError, OSError) as exc:
        return {f: dict(hits=[], problem=str(exc) if isinstance(exc, ArtifactError) else "文件不可读取")
                for f in fields}
    for key, (label, text) in items.items():
        if not key.startswith(("P", "T", "S:", "L")):
            continue
        cell = cells.get(key, {})
        context = text + (" " + label if cell or key.startswith("T") else "")
        matches = [f for f in fields if f in context]
        if not matches:
            continue
        reason = cell.get("unverifiedReason") or ("公式须在原表复算" if cell.get("hasFormula") else "")
        if len(text) > 2000:
            reason = "原文超过 2000 字，请拆分或人工定位"
        for f in matches:
            if len(found[f]) >= 20:
                if not gaps[f]:
                    gaps[f].append("超过 20 处，请缩小字段范围")
                continue
            if reason:
                gaps[f].append(key + " " + reason)
                continue
            if not text.strip():
                continue
            try:
                p = docs.point(vid, key, f, "", scan_only=report)
            except ArtifactError as exc:
                gaps[f].append(str(exc))
                continue
            if p["problem"]:
                gaps[f].append(key + " " + p["problem"])
                continue
            if not p["numeric"] and (cell or key.startswith("T")):
                if text.strip() == f or (f not in text and f not in p["rowLabel"] and f not in p["header"]):
                    continue
                if subject(f).name and f not in text:
                    continue
            if subject(f).name and p["axis"][0] and subject(f).name != p["axis"][0]:
                continue
            if not report and not p["numeric"] and re.search(
                    r"(?:未约定|未明确|未提供|缺少|缺失|待补|暂无|未列明|未填写)", text):
                gaps[f].append(key + " 原文有缺项或待补表述，请人工复核")
                continue
            if p["numeric"] and not p["unit"] and not report:
                gaps[f].append(key + " 单位待核")
                continue
            found[f].append(dict(key=key, location=p["location"], quote=p["quote"],
                                 numeric=_number(p["numeric"]), axis=p["axis"],
                                 label=p["scope"], value=p["value"], unit=p["unit"]))
    out = {}
    for f in fields:
        hits = found[f]
        if not any(k.startswith(("P","T","S:","L")) and v[1].strip() for k,v in items.items()):
            gaps[f].append("没有可解析的文字")
        out[f] = dict(hits=hits, problem="，".join(gaps[f][:3]))
    return out


def classify(cells):
    if not cells or any(c["problem"] for c in cells):
        return "未覆盖"
    hits = [h for c in cells for h in c["hits"]]
    keys = {tuple(h["numeric"]) for h in hits if h["numeric"]}
    if len(keys) > 1 or any(len(set(filter(None, axis))) > 1 or "?" in axis
                            for axis in zip(*(h["axis"] for h in hits if h["numeric"]))):
        return "冲突"
    if any(not c["hits"] for c in cells):
        return "缺失"
    if keys and any(not h["numeric"] for h in hits):
        return "未覆盖"
    if not keys and len({_norm(h["quote"]) for h in hits}) > 1:
        return "冲突"
    return "待确认"


def _reports(cells):
    # Only exact normalized passages count as agreement. Preserve all distinct opinions.
    groups = {}
    for c in cells:
        for h in c["hits"]:
            groups.setdefault(_norm(h["quote"]), []).append(dict(author=c["author"], file=c["file"],
                                                                 versionId=c["versionId"], **h))
    authors = {c["author"] for c in cells}
    entries = []
    for evidence in groups.values():
        supporters = sorted({x["author"] for x in evidence})
        kind = "独有发现" if len(supporters) == 1 else "共识" if len(supporters) == len(authors) else "部分一致"
        entries.append(dict(kind=kind, authors=supporters, evidence=evidence))
    return entries


def table(store, rid):
    _enabled(store)
    c = store.conn
    stored = config(c, rid)
    inventory = _inventory(store, rid)
    cfg = stored or dict(fields=DEFAULT, files={a: "" for a in list(inventory)[:12]})
    fields = cfg["fields"]
    columns = []
    for aid, author in cfg["files"].items():
        doc = inventory.get(aid)
        if doc:
            values = _extract(Documents(store, rid), doc, fields, bool(author))
        else:
            doc = dict(file="已移除材料", artifactId=aid, versionId="", revision=0)
            values = {f: dict(hits=[], problem="材料已移除") for f in fields}
        columns.append((dict(doc, author=author), values))
    rows = []
    for field in fields:
        cells = [dict(meta, **values[field]) for meta, values in columns]
        materials = [x for x in cells if not x["author"]]
        reports = [x for x in cells if x["author"]]
        state = classify(materials)
        groups = _reports(reports)
        history = events(c, rid, "decision", field, 8)
        prev = history[0] if history else None
        content = _hash([[x["artifactId"], x["author"], x["hits"], x["problem"]] for x in cells])
        same = bool(prev and prev["content"] == content)
        if same and prev["verified"] and state == "待确认":
            state = "已核实"
        versions = [(x["artifactId"], x["versionId"], x["revision"]) for x in cells]
        rows.append(dict(field=field, cells=cells, reports=groups,
                         disagreement=len(groups) > 1 and len({a for g in groups for a in g["authors"]}) > 1,
                         state=state, history=history, content=content, changed=bool(prev and not same),
                         retained=bool(same and prev["versions"] != [list(v) for v in versions]),
                         stamp=_hash([rid, field, content, versions, prev and prev["seq"]])))
    return dict(rows=rows, files=list(inventory.values()), config=cfg, configured=bool(stored),
                configStamp=_hash(stored), counts=dict(Counter(r["state"] for r in rows)),
                members=[dict(id=m["id"], name=m["name"]) for m in store.members(rid)])


def _decision(store, rid, body):
    field = _text(body, "field", 60)
    row = next((r for r in table(store, rid)["rows"] if r["field"] == field), None)
    if not row or row["stamp"] != body.get("stamp"):
        raise ArtifactError(STALE, 409)
    verify = body.get("verify") is True
    if verify and (row["state"] != "待确认" or body.get("reviewed") is not True):
        raise ArtifactError("请先解决冲突、缺失及未覆盖项，并逐项核对原文", 409)
    note = _text(body, "note", 500)
    data = dict(content=row["content"], verified=verify, note=note, state=row["state"],
                versions=[[x["artifactId"], x["versionId"], x["revision"]] for x in row["cells"]],
                sources=[dict(file=x["file"], author=x["author"], keys=[h["key"] for h in x["hits"]])
                         for x in row["cells"]])
    if body["action"] == "issue":
        from agentchat_remediation import create_issue_in_tx
        from agentchat_inspections import assign
        target = next((x for x in row["cells"] if x["artifactId"] == body.get("artifactId")), None)
        if not target or not target["versionId"]:
            raise ArtifactError("请指定要整改的当前材料")
        hit = next((h for h in target["hits"] if h["key"] == body.get("key")), None)
        if target["hits"] and not hit:
            raise ArtifactError("请先选择证据位置")
        issue = create_issue_in_tx(store, rid, dict(versionId=target["versionId"],
                    locationKey=hit["key"] if hit else "", quote=hit["quote"] if hit else "",
                    impact=field, requirement=note, ownerId=_text(body, "owner", 80, False)))
        assign(store, rid, issue["id"], body)
        data.update(issue=issue["issueNo"], verified=False)
    elif body["action"] != "decide":
        raise ArtifactError("未知核对操作")
    return dict(seq=save(store.conn, rid, "decision", field, data), issue=data.get("issue"))


def _scrub(s):
    s = re.sub(r"(?i)(?:https?://|[A-Z]:[\\/]|\\\\|/home/|/Users/)\S+|[\w.+-]+@[\w.-]+\.\w+", "[已隐去]", s)
    return re.sub(r"(?i)(?:sk-|bearer\s+|(?:token|密码|密钥)\s*[=:：]\s*)\S+|(?<!\d)\d{7,}(?!\d)", "[已隐去]", s)


def replay(data):
    field = data["field"]
    cells = []
    for s in (data["left"], data["right"]):
        relevant = field in s
        values = [v for v in amounts(s) if not v.old]
        hits = [dict(quote=s, numeric=_number(numeric_key(v.parsed)), axis=v.owner.parts()) for v in values]
        cells.append(dict(problem="多值" if relevant and len(values)>1 else "",
                          hits=(hits or [dict(quote=s, numeric=[], axis=[])]) if relevant else []))
    result = classify(cells)
    return dict(**data, actual=result, passed=result == data["expected"])


def _case(c, rid, body):
    data = {k: _scrub(_text(body, k, n, k not in ("left","right")))
            for k, n in (("field", 60), ("left", 300), ("right", 300), ("expected", 10))}
    if data["expected"] not in STATES[:-1] or not (data["left"] or data["right"]):
        raise ArtifactError("请给出最小样例和正确分类")
    stamp = _hash([rid, data])
    if body["action"] == "saveCase":
        if body.get("stamp") != stamp or body.get("reviewed") is not True:
            raise ArtifactError("请检查脱敏预览，确认已去除身份、项目名及敏感信息", 409)
        save(c, rid, "case", data["field"], data)
    return dict(example=replay(data), stamp=stamp)


def get(store, rid, view):
    from agentchat_inspections import dashboard
    with store.lock:
        if view == "monitor":
            return dashboard(store, rid)
        if view == "cases":
            return dict(cases=[replay(x) for x in events(store.conn, rid, "case", limit=500)])
        if view == "word":
            _enabled(store)
            return dict(folders=store.dirs(rid), files=list(_inventory(store, rid).values()), exports=events(store.conn,rid,"word",limit=30),
                        checks=events(store.conn,rid,"wordCheck",limit=30))
        return table(store, rid)


def apply(store, rid, body):
    from agentchat_inspections import control
    from agentchat_word360 import word
    action = body.get("action")
    if not isinstance(action, str):
        raise ArtifactError("请选择操作")
    if action in ("wordPreview", "wordExport", "wordSaveAs", "wordCheck"):
        return word(store, rid, body)
    with store.write_transaction() as c:
        if action == "configure":
            return configure(store, rid, body)
        if action in ("decide", "issue"):
            return _decision(store, rid, body)
        if action in ("previewCase", "saveCase"):
            return _case(c, rid, body)
        return control(store, rid, body)


"""Room-scoped, append-only evidence links and selective re-review for retained outputs."""
import hashlib
import html
import json
from pathlib import Path
import re
import secrets
from time import time

from agentchat_amount_context import amounts, check_context, numeric_key, subject
from agentchat_artifacts import ArtifactError, revision_of
from agentchat_comparison import extract
from agentchat_office_evidence import extract_xlsx_evidence, infer_unit_from_text_or_fmt, parse_number_and_unit


def schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS evidence_review_events(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          link_id TEXT NOT NULL, action TEXT NOT NULL, data TEXT NOT NULL,
          request_id TEXT NOT NULL, request_hash TEXT NOT NULL, created_at INTEGER NOT NULL,
          UNIQUE(room_id,request_id));
        CREATE INDEX IF NOT EXISTS idx_evidence_review_latest
          ON evidence_review_events(room_id,link_id,seq);
        CREATE TABLE IF NOT EXISTS evidence_review_feedback(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          link_id TEXT NOT NULL, review_seq INTEGER NOT NULL, snapshot TEXT NOT NULL,
          note TEXT NOT NULL, created_at INTEGER NOT NULL, read_at INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_evidence_feedback_pending
          ON evidence_review_feedback(room_id,seq) WHERE read_at=0;
        CREATE INDEX IF NOT EXISTS idx_evidence_feedback_latest
          ON evidence_review_feedback(room_id,link_id,seq);
    """)


def _hash(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _text(body, key, length, required=True):
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > length or (required and not value.strip()):
        raise ArtifactError(f"请检查 {key} 的内容和长度（最多 {length} 字）")
    return value.strip()


def _enabled(store):
    from agentchat_resilience import is_feature_enabled
    if not is_feature_enabled(store, "office_evidence"):
        raise ArtifactError("Office 证据核对已停用，无法核实材料变化", 503)


def _compact(text):
    # Ignore spacing next to Han characters, but not punctuation or spaces within numbers.
    return re.sub(r"(?<=[\u3400-\u9fff])[\t \u3000]+|[\t \u3000]+(?=[\u3400-\u9fff])", "", text.strip())


def _current(store, rid, aid):
    row = store.conn.execute(
        "SELECT c.version_id FROM work_current_versions c JOIN work_artifacts a ON a.id=c.artifact_id "
        "WHERE a.room_id=? AND c.artifact_id=?", (rid, aid)).fetchone()
    if not row:
        raise ArtifactError("当前空间找不到这份材料，请重新登记", 409)
    return row[0]


class Documents:
    """Short-lived per-request extraction cache. Re-read each working digest on the next request."""

    def __init__(self, store, rid):
        self.store, self.room = store, rid
        self.docs = {}

    def load(self, vid):
        if vid in self.docs:
            return self.docs[vid]
        art = self.store.artifacts
        aid, did, rel, digest, suffix, size = art._version(self.room, vid)
        if did == "@delivery" or suffix not in (".docx", ".xlsx", ".md", ".txt"):
            raise ArtifactError("请选择已登记的 Word、Excel、Markdown 或文本文件")
        if _current(self.store, self.room, aid) != vid:
            raise ArtifactError("材料已换版，请刷新成果并选择当前留存稿", 409)
        path = art.file(self.room, vid)
        working = art.working_status(self.room, vid)
        if working["state"] != "same":
            raise ArtifactError(f"{Path(rel).name} {working['label']}", 409)
        if suffix == ".xlsx":
            workbook = extract_xlsx_evidence(path, version_id=vid)
            items, cells = workbook["items"], workbook["cells"]
            # Sheet/format errors block extraction. Check formula risks on the actual
            # value, its headings and any reference used for its unit below.
            warnings = workbook.get("extractionWarnings", workbook["warnings"])
        else:
            items, _, warnings = extract(path)
            cells = {}
        if warnings:
            raise ArtifactError("未能完整核查文件，" + str(warnings[0])[:160], 409)
        meta = dict(artifactId=aid, versionId=vid, file=Path(rel).name, sha256=digest,
                    revision=revision_of(self.store.conn, vid))
        self.docs[vid] = meta, items, cells
        return self.docs[vid]

    def point(self, vid, key, field, basis, *, scan_only=False):
        meta, items, cells = self.load(vid)
        if key not in items or not items[key][1].strip():
            raise ArtifactError(f"{meta['file']} 的 {key} 已缺失或为空，请人工重定位", 409)
        label, text = items[key]
        cell = cells.get(key, {})
        formula = cell.get("formula", "")
        if len(text) > 3000 or len(label) > 500 or len(formula) > 2000:
            raise ArtifactError("定位内容过长，无法完整留存，请拆分材料", 409)
        if cell.get("unverifiedReason"):
            raise ArtifactError("来源尚未核实，" + cell["unverifiedReason"], 409)
        # Labels in the comparison list are shortened for display. Resolve actual header
        # cells here so changes beyond the ellipsis also invalidate the review.
        header = row_label = ""
        if cell:
            col = re.match("[A-Z]+", cell["coord"])[0]
            prefix = "S:" + cell["sheet"] + "!"
            # A numbered schedule has its subject in the column after the serial
            # number. Keep the real headings, including on a sheet with a title row.
            row = cell["row"]
            heading, subject_col = 1, "A"
            extra = []
            if cell["col"] >= 2:
                for i in range(min(12, row - 1), 0, -1):
                    left, right = prefix + f"A{i}", prefix + f"B{i}"
                    first = _compact(cells.get(left, {}).get("raw", ""))
                    second = _compact(cells.get(right, {}).get("raw", ""))
                    if first in ("序号", "编号", "序", "项次", "编码", "项目编码", "行次") or (
                            not first and second in ("项目", "项目名称", "科目", "名称", "费用名称")):
                        heading, subject_col = i, "B"
                        extra.extend([left, right])
                        break
            keys = (prefix + col + str(heading), prefix + subject_col + str(row))
            unit_ref = cell.get("unitRef")
            if unit_ref:
                extra.extend([prefix + unit_ref, prefix + re.match("[A-Z]+", unit_ref)[0] + str(heading)])
            for ref in [*keys, *extra]:
                h = cells.get(ref, {})
                if h.get("unverifiedReason") or (ref != key and h.get("hasFormula")):
                    raise ArtifactError("行列标题或单位包含未核实的内容，请先复核原表", 409)
            header, row_label = (cells.get(ref, {}).get("raw", "") if ref != key else "" for ref in keys)
            if subject_col == "B" and not row_label.strip():
                raise ArtifactError("序号后的科目为空，须在原表核实", 409)
        elif key.startswith("T"):
            matched = re.fullmatch(r"(T\d+)R(\d+)C(\d+)", key)
            if matched:
                t, row, col = matched.groups()
                header = items.get(t+"R1C"+col, ("", ""))[1] if row != "1" else ""
                row_label = items.get(t+"R"+row+"C1", ("", ""))[1] if col != "1" else ""
        if len(header) > 500 or len(row_label) > 500:
            raise ArtifactError("行列标题过长，请先人工核对原表并拆分材料", 409)
        if header or row_label:
            label = " · ".join(x for x in (label.split(" · ")[0], row_label and row_label + "行",
                                           header and header + "列") if x)
        owner = subject(label if cell or key.startswith("T") else text)
        number, problem = None, ""
        if cell:
            unit, currency = infer_unit_from_text_or_fmt(cell["numFmt"], header + " " + row_label)
            number = parse_number_and_unit(cell["raw"], unit or cell["unit"], currency or cell["currency"])
            if number and number["rawToken"] != cell["raw"].strip():
                number = None
            if number and number["unit"] and number["unit"] not in text:
                text = cell["raw"] + " " + number["unit"]
            if number and unit and number["unit"] != unit:
                problem = "单元格与行列标题的单位不一致"
        else:
            rows = amounts(text, label)
            values = [r for r in rows if not r.old]
            if len(values) > 1:
                # Select only by a declared field, never by the number to be substantiated.
                declared = subject(field).merge(subject(basis))
                if declared.name:
                    values = [r for r in values if declared.accepts(r.owner)]
            if len(values) == 1:
                candidate = values[0]
                owner, number = candidate.owner, candidate.parsed
                # A scan ranks locations only. Preview and confirm always check the full passage.
                if scan_only:
                    problem = candidate.reason
                else:
                    _, problem = check_context(text, label, owner, text, spans=[(candidate.start, candidate.end)],
                                               items=items, location=key)
            elif rows:
                problem = "有多个现值或仅有历史值，请选择能唯一定位的原文"
            elif header or row_label:
                unit, currency = infer_unit_from_text_or_fmt("", header + " " + row_label)
                number = parse_number_and_unit(text, unit, currency)
                if number and number["rawToken"] != text.strip():
                    number = None
        return dict(**meta, key=key, location=label, quote=text, formula=formula,
                    unit=number["unit"] if number else "", value=number["value"] if number else "",
                    currency=number["currency"] if number else "", scope=owner.label(),
                    axis=list(owner.parts()), numeric=[str(x) for x in numeric_key(number)] if number else [],
                    header=header, rowLabel=row_label, problem=problem,
                    numFmt=cell.get("numFmt", ""))


def _changes(old, new, replaced=False):
    if (not replaced and old["artifactId"] != new["artifactId"]) or old["key"] != new["key"]:
        return ["定位变化"]
    reasons = []
    if any(old[k] != new[k] for k in ("axis", "unit", "currency", "header", "rowLabel", "location", "numFmt")):
        reasons.append("口径或表头变化")
    if old["formula"] != new["formula"]:
        reasons.append("公式变化")
    elif old["formula"] and old["sha256"] != new["sha256"]:
        reasons.append("公式所在工作簿已更新，须复算")
    if _compact(old["quote"]) != _compact(new["quote"]):
        if old["numeric"] != new["numeric"]:
            reasons.append("数值变化")
        elif not reasons:
            reasons.append("原文变化")
    return reasons


def _conflicts(source, target, field, basis):
    from decimal import Decimal
    conflicts = [label + p["problem"] for label, p in (("依据", source), ("成果", target)) if p.get("problem")]
    stated = subject(field).merge(subject(basis))
    units = set(re.findall(r"亿元|万元|千元|(?<![美欧日港澳加单])元|%|(?<![一-龥])(?:吨|件|天)(?![一-龥])", basis))
    if len(units) > 1 or (units and target["unit"] and target["unit"] not in units):
        conflicts.append("采用口径与成果单位不一致或存在多个单位")
    a, b = source["numeric"], target["numeric"]
    if a and b:
        if a[1:] != b[1:]:
            conflicts.append("两处单位或币种不一致")
        elif Decimal(a[0]) != Decimal(b[0]):
            conflicts.append("两处金额不一致")
    for label, s, t, f in zip(("科目", "税额口径", "分期", "时点"),
                              source["axis"], target["axis"], stated.parts()):
        values = set(filter(None, [s, t, f]))
        if len(values) > 1 or "?" in values:
            conflicts.append(label + "不一致或无法唯一定位")
    return conflicts


def _saved(row):
    seq, link, action, raw, when = row
    return dict(json.loads(raw), seq=seq, id=link, action=action, at=when)


def _latest(store, rid):
    rows = store.conn.execute("""
        SELECT seq,link_id,action,data,created_at FROM evidence_review_events
        WHERE room_id=? AND seq IN (
          SELECT MAX(seq) FROM evidence_review_events WHERE room_id=? GROUP BY link_id)
        ORDER BY seq DESC
    """, (rid, rid)).fetchall()
    return [_saved(row) for row in rows]


def history(store, rid, link):
    with store.lock:
        rows = store.conn.execute(
            "SELECT seq,link_id,action,data,created_at FROM evidence_review_events "
            "WHERE room_id=? AND link_id=? ORDER BY seq DESC", (rid, link)).fetchall()
        if not rows:
            raise ArtifactError("找不到本空间的回查记录", 404)
        return [_saved(r) for r in rows]


def _active(record):
    return record["action"] in ("confirm", "supplement")


def _source(record):
    # The assignment changes, never the source snapshot of the last human opinion.
    return dict(record["source"], **record.get("replacement", {}))


def _edge(record):
    source, target = _source(record), record["target"]
    return (source["artifactId"], source["key"]), (target["artifactId"], target["key"])


def _validate_graph(records):
    from graphlib import CycleError, TopologicalSorter
    graph, edges = TopologicalSorter(), set()
    for rec in records:
        if not _active(rec):
            continue
        a, b = _edge(rec)
        if a[0] == b[0]:
            raise ArtifactError("请选择不同的依据和成果文件", 409)
        if (a, b) in edges:
            raise ArtifactError("这两处原文已关联，请在原意见上复核", 409)
        graph.add(b, a)
        edges.add((a, b))
    try:
        graph.prepare()
    except CycleError:
        raise ArtifactError("不能让结论循环引用自身作为依据", 409) from None


def _evaluate(documents, previous):
    current = {}
    reasons = []
    moved = False
    for side, label in (("source", "依据"), ("target", "成果")):
        old = previous[side]
        try:
            replaced = side == "source" and bool(previous.get("replacement"))
            binding = _source(previous) if replaced else old
            vid = _current(documents.store, documents.room, binding["artifactId"])
            point = current[side] = documents.point(vid, old["key"], previous["field"], previous["basis"])
            moved |= old["versionId"] != vid or old["revision"] != point["revision"]
            reasons.extend(label + reason for reason in _changes(old, point, replaced))
        except (ArtifactError, OSError) as exc:
            reasons.append(str(exc) if isinstance(exc, ArtifactError) else label + "读取失败")
    if len(current) == 2:
        reasons.extend(_conflicts(current["source"], current["target"], previous["field"], previous["basis"]))
    status = "blocked" if len(current) < 2 else "review" if reasons else "retained" if moved else "confirmed"
    return dict(previous=previous, current=current, reasons=reasons, status=status)


def _review_order(rows):
    """Index by exact (artifact, position). Never join by amount or label.

    Each affected position fans out at most once. Keep direct reasons even
    when another pending check must be finished first. Use only scoped rows.
    """
    from collections import defaultdict, deque
    inputs, outputs = defaultdict(list), defaultdict(list)
    positions = []
    for row in rows:
        source, target = _edge(row["previous"])
        positions.append((source,target))
        outputs[target].append(row)
        inputs[source].append(row)

    stamps = {pos:sorted([r["previous"]["id"], r["previous"].get("confirmationSeq",r["previous"]["seq"])]
                         for r in linked) for pos,linked in outputs.items()}
    frontier = deque()
    for row,(source,target) in zip(rows,positions):
        if row["status"] in ("confirmed","retained") and stamps.get(source,[]) != row["previous"]["upstream"]:
            row.update(status="review",reasons=["上游复核意见已变化"])
        if row["status"] in ("review","blocked"):
            frontier.append(target)
    visited = set()
    while frontier:
        position = frontier.popleft()
        if position in visited:
            continue
        visited.add(position)
        for row in inputs.get(position,()):
            if row["status"] in ("confirmed","retained"):
                row.update(status="review",reasons=["上游依据发生变化，先复核其来源"])
                frontier.append(_edge(row["previous"])[1])

    def pending_ids(linked):
        return [r["previous"]["id"] for r in linked if r["status"] in ("review","blocked")]

    for row,(source,target) in zip(rows,positions):
        if row["status"] in ("review","blocked"):
            row["waitingOn"] = pending_ids(outputs.get(source,()))
            row["affects"] = pending_ids(inputs.get(target,()))
    # Put checks with no unresolved dependency first. Preserve registration
    # order for peers and the original order for confirmed records.
    rows.sort(key=lambda r: (r["status"] not in ("review","blocked"),bool(r.get("waitingOn"))))


def review_list(store, rid, *, destinations=None, preview_records=None, for_mobile=False):
    """An approval or an earlier opinion is immutable. Only applicability to current files changes."""
    with store.lock:
        saved = _latest(store, rid) if preview_records is None else preview_records
        active = [s for s in saved if _active(s)]
        if destinations is not None:
            # Deliver every linked position of the selected files, then follow only
            # the exact upstream positions cited. Other chapters can be confidential.
            by_target = {}
            frontier = set()
            for record in active:
                pos = record["target"]["artifactId"], record["target"]["key"]
                by_target.setdefault(pos, []).append(record)
                if pos[0] in destinations:
                    frontier.add(pos)
            needed = set()
            while frontier:
                for record in by_target.get(frontier.pop(), []):
                    if record["id"] not in needed:
                        needed.add(record["id"])
                        frontier.add(_edge(record)[0])
            active = [s for s in active if s["id"] in needed]
        if active:
            _enabled(store)
        documents = Documents(store, rid)
        rows = [_evaluate(documents, prev) for prev in active]
        _review_order(rows)
        # Feedback is advisory. Never propagate phone text into delivery files,
        # approval decisions, tasks, prompts or hypothetical swap previews.
        if active and destinations is None and preview_records is None:
            from agentchat_mobile_review import attach_feedback
            attach_feedback(store.conn, rid, rows, for_mobile=for_mobile)
        return dict(items=rows, pending=sum(r["status"] in ("review", "blocked") for r in rows),
                    archived=[r for r in saved if r["action"] == "retire"] if destinations is None else [])


def _upstream(records, source):
    return sorted([[s["id"], s.get("confirmationSeq", s["seq"])] for s in records if _active(s)
                   and s["target"]["artifactId"] == source["artifactId"] and s["target"]["key"] == source["key"]])


def _proposal(store, rid, body):
    _enabled(store)
    link = _text(body, "id", 80, False)
    records = _latest(store, rid)
    old = next((s for s in records if s["id"] == link), None)
    if link and (not old or not _active(old) or old["seq"] != body.get("previousSeq")):
        raise ArtifactError("这条意见已处理或不属于当前空间，请刷新", 409)
    docs = Documents(store, rid)
    field = _text(body, "field", 80)
    basis = _text(body, "basis", 300)
    source = docs.point(_text(body, "sourceVersionId", 80), _text(body, "sourceKey", 160), field, basis)
    target = docs.point(_text(body, "targetVersionId", 80), _text(body, "targetKey", 160), field, basis)
    if "suggestionRevisions" in body and body["suggestionRevisions"] != [source["revision"], target["revision"]]:
        raise ArtifactError("推荐所依据的材料已换版，请重新扫描", 409)
    if source["artifactId"] == target["artifactId"]:
        raise ArtifactError("请选择不同的依据和成果文件")
    if old and any(orig["artifactId"] != p["artifactId"] for orig, p in ((_source(old), source), (old["target"], target))):
        raise ArtifactError("复核仅能更新原文件的位置。请先登记补充材料再切换依据", 409)
    active = [s for s in records if _active(s) and s["id"] != link]
    if len(active) >= 200:
        raise ArtifactError("本空间已达 200 条在用关联，请先整理已不用的依据", 409)
    _validate_graph([*active, dict(action="confirm", source=source, target=target)])
    upstream = _upstream(active, source)
    problems = _conflicts(source, target, field, basis)
    if upstream:
        needed = {item[0] for item in upstream}
        if any(r["previous"]["id"] in needed and r["status"] in ("review", "blocked")
               for r in review_list(store, rid)["items"]):
            problems.append("请先复核上游依据")
    data = dict(source=source, target=target, field=field, basis=basis, upstream=upstream)
    cautions = []
    if not source["numeric"] or not target["numeric"]:
        cautions.append("未自动核实两处数值，须逐字审阅原文")
    if source["formula"] or target["formula"]:
        cautions.append("只读取公式和缓存，需到原表复算")
    return dict(data=data, conflicts=problems, cautions=cautions,
                stamp=_hash([rid, link, old["seq"] if old else 0, data, problems, cautions]))


def _replacement(store, rid, body):
    _enabled(store)
    original_id = _text(body, "sourceArtifactId", 80)
    docs = Documents(store, rid)
    meta = docs.load(_text(body, "replacementVersionId", 80))[0]
    if meta["artifactId"] == original_id:
        raise ArtifactError("同一文件换版会自动回查。另存为新文件时才需切换依据")
    records = _latest(store, rid)
    assignments = {}
    for index, rec in enumerate(records):
        if not _active(rec) or _source(rec)["artifactId"] != original_id:
            continue
        changes = {key: rec[key] for key in ("source", "target", "field", "basis", "cautions", "upstream")}
        changes.update(replacement=meta, fromFile=_source(rec)["file"],
                       confirmationSeq=rec.get("confirmationSeq", rec["seq"]),
                       confirmationAt=rec.get("confirmationAt", rec["at"]))
        assignments[rec["id"]] = changes
        records[index] = dict(rec, action="supplement", **changes)
    if not assignments:
        raise ArtifactError("原文件已无在用关联，请刷新", 409)
    _validate_graph(records)
    preview = review_list(store, rid, preview_records=records)
    rows = [r for r in preview["items"] if r["previous"]["id"] in assignments]
    stamp = _hash([rid, original_id, meta, rows])
    return dict(items=rows, replacement=meta, stamp=stamp,
                pending=sum(r["status"] in ("blocked", "review") for r in rows)), assignments


def _append(conn, rid, link, action, data, request, signature):
    cur = conn.execute(
        "INSERT INTO evidence_review_events(room_id,link_id,action,data,request_id,request_hash,created_at)"
        " VALUES(?,?,?,?,?,?,?)", (rid, link, action, json.dumps(data, ensure_ascii=False),
                                   request, signature, int(time()*1000)))
    return dict(seq=cur.lastrowid, id=link, idempotent=False)


def apply(store, rid, body):
    action = _text(body, "action", 16)
    if action in ("preview", "previewSwap"):
        with store.lock:
            if action == "previewSwap":
                return _replacement(store, rid, body)[0]
            return _proposal(store, rid, body)
    if action == "readFeedback":
        from agentchat_mobile_review import mark_read
        return mark_read(store, rid, body, int(time()*1000))
    if action not in ("confirm", "retire", "supplement"):
        raise ArtifactError("不支持该回查操作")
    request_id = _text(body, "requestId", 100)
    signature = _hash(body)
    with store.write_transaction() as conn:
        prior = conn.execute(
            "SELECT seq,link_id,request_hash FROM evidence_review_events WHERE room_id=? AND request_id=?",
            (rid, request_id)).fetchone()
        if prior:
            if prior[2] != signature:
                raise ArtifactError("同一请求已用于其他操作", 409)
            return dict(seq=prior[0], id=prior[1], idempotent=True)
        note = _text(body, "note", 500)
        if action == "supplement":
            review, assignments = _replacement(store, rid, body)
            if review["stamp"] != body.get("stamp") or body.get("reviewed") is not True:
                raise ArtifactError("请预览并确认本次补件范围。材料或关联已变化时须重新预览", 409)
            # The first row owns the idempotency key for this atomic batch.
            first = None
            batch = secrets.token_hex(12)
            for link, changes in assignments.items():
                event = _append(conn, rid, link, action, dict(changes, note=note, batch=batch),
                                request_id if first is None else secrets.token_hex(24), signature)
                first = first or event
            return first
        link = _text(body, "id", 80, False)
        if action == "retire":
            prev = history(store, rid, link)[0]
            if prev["seq"] != body.get("previousSeq") or not _active(prev):
                raise ArtifactError("意见已处理，请刷新", 409)
            data = {k: prev[k] for k in ("source", "target", "field", "basis", "replacement") if k in prev}
        else:
            proposal = _proposal(store, rid, body)
            if proposal["stamp"] != body.get("stamp"):
                raise ArtifactError("材料或口径已变动，请刷新预览再确认", 409)
            if proposal["conflicts"]:
                raise ArtifactError("，".join(proposal["conflicts"]), 409)
            if body.get("reviewed") is not True:
                raise ArtifactError("须明确确认已核对原文、数值与口径")
            data = dict(proposal["data"], cautions=proposal["cautions"])
            link = link or "link_" + secrets.token_hex(10)
        data["note"] = note
        return _append(conn, rid, link, action, data, request_id, signature)


def delivery_evidence(store, rid, files):
    ids = {f["artifactId"] for f in files}
    review = review_list(store, rid, destinations=ids)
    details = []
    for row in review["items"]:
        prior = row["previous"]
        if row["status"] in ("blocked", "review"):
            raise ArtifactError(f"「{prior['field']}」待复核，{'，'.join(row['reasons'])}。请先完成材料回查", 409)
        target = row["current"]["target"]
        if any(f["artifactId"] == target["artifactId"] and f["versionId"] != target["versionId"] for f in files):
            raise ArtifactError("正式交付的成果版本与回查版本不一致，请核对批准记录及交付清单", 409)
        details.append(dict(id=prior["id"], event=prior["seq"], field=prior["field"],
                            basis=prior["basis"], confirmedAt=prior.get("confirmationAt", prior["at"]),
                            confirmedEvent=prior.get("confirmationSeq", prior["seq"]),
                            confirmedSource=prior["source"]["versionId"], confirmedTarget=prior["target"]["versionId"],
                            source=row["current"]["source"], target=target, cautions=prior["cautions"]))
    return details


def evidence_html(details):
    """Static, offline review sheet. No executable links, local paths, chats or private review notes."""
    esc = html.escape
    def point(title, p):
        formula = f"<p>公式　<code>={esc(p['formula'])}</code>（仅缓存，未复算）</p>" if p["formula"] else ""
        selected = f"<b>核对值　{esc(p['value'])} {esc(p['unit'])}</b>" if p["value"] else ""
        return (f"<section><h3>{title} · {esc(p['file'])}</h3><p>{esc(p['location'])}　{esc(p['key'])}</p>"
                f"{selected}<blockquote>{esc(p['quote'])}</blockquote>{formula}"
                f"<p>单位　{esc(p['unit'] or '见原文')}　{esc(p['currency'])}　{esc(p['scope'])}</p>"
                f"<small>版本 {esc(p['versionId'])}<br>SHA-256 {esc(p['sha256'])}</small></section>")
    # Only local fragment links, with IDs derived from list offsets. Reference
    # the scoped export, not all records in the room or all rows of a workbook.
    def position(p):
        return p["versionId"],p["key"]

    upstream, downstream = {}, {}
    for i, item in enumerate(details,1):
        upstream.setdefault(position(item["target"]),[]).append(i)
        downstream.setdefault(position(item["source"]),[]).append(i)

    def link(i):
        item = details[i-1]
        dest = item["target"]
        return (f'<a href="#check-{i}"><b>{i:02}</b> {esc(item["field"])}'
                f'　{esc(dest["file"])} · {esc(dest["key"])}</a>')

    def related(title, indices):
        if not indices:
            return ""
        return f'<nav aria-label="{title}"><strong>{title}</strong>' + "".join(link(i) for i in indices) + '</nav>'

    rows = []
    for i,r in enumerate(details,1):
        before = related("继续追溯",upstream.get(position(r["source"])))
        after = related("用于哪些结论",downstream.get(position(r["target"])))
        rows.append(f'<article id="check-{i}" tabindex="-1"><a class="back" href="#contents">返回目录</a>'
                    f'<h2>{i:02}　{esc(r["field"])}</h2><p>采用口径　{esc(r["basis"])}</p>'
                    f"<div>{point('成果',r['target'])}{point('依据',r['source'])}</div>"
                    f"{before}{after}<p>{esc('。'.join(r['cautions']))}</p><small>确认记录 #{r['confirmedEvent']}　"
                    f"原依据 {esc(r['confirmedSource'])}　原成果 {esc(r['confirmedTarget'])}</small></article>")
    contents = related("按成果查证",range(1,len(details)+1)) if details else '<p>本次所选文件没有已关联的核查位置。</p>'
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>交付依据索引</title><style>
*{box-sizing:border-box}
body{max-width:1020px;margin:1.6rem auto;padding:0 4%;color:#192c3d;font:16px/1.6 system-ui;overflow-wrap:anywhere}
article{border-top:2px solid #147265;margin:1.6em 0;break-inside:avoid;scroll-margin-top:1em}
article:target{outline:2px solid #9bcfc3;outline-offset:8px;border-radius:4px}
a{color:#075c54;text-decoration-thickness:1px;text-underline-offset:3px}
nav{background:#eef5f3;padding:.8em 1em;border-radius:8px;display:grid;gap:6px;font-size:15px;margin:.8em 0}
nav a{display:block;padding:.25em 0}nav b{font-variant-numeric:tabular-nums;margin-right:.4em}
.back{float:right;margin-top:1.6em;font-size:.85em}
h1,h2{color:#115e56;line-height:1.3}h1{font-size:1.65em}h2{font-size:1.25em}h3{font-size:1em}
small{color:#445769}blockquote{padding:.8em 1em;background:#eef5f3;margin:.5em 0;white-space:pre-wrap}
div{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,330px),1fr));gap:1.5em}
section{min-width:0}code{white-space:pre-wrap;overflow-wrap:anywhere}
@media print{.back{display:none}body{font-size:11pt}a{color:inherit;text-decoration:none}article:target{outline:none}}
</style><h1 id="contents" tabindex="-1">交付依据索引</h1>
<p>仅列已关联并人工核实的内容。版本与摘要对应本次交付核查时的留存文件。原文摘录不能替代完整原件。</p>""" + contents + "".join(rows) + "</html>"

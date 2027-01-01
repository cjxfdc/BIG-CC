"""Bounded, room-scoped evidence cards and non-deciding review comments."""
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
import json
import re

from agentchat_artifacts import ArtifactError
from agentchat_evidence_review import _edge, _hash, _enabled, review_list
from agentchat_provider import redact

# Redact whole fields containing a local path, including quoted paths with spaces.
_HOST = re.compile(r"(?:[a-z]:[/\\]|\\\\|file:/{1,3}|/(?:Users|home|var|private|mnt|Volumes|tmp)/)",re.I)
_POINT_FIELDS = ("file", "key", "location", "versionId", "sha256", "unit", "currency",
                 "value", "scope", "header", "rowLabel", "problem", "numFmt")
_PAGE = 8


def _safe(value, limit=180):
    text = str(value if value is not None else "")
    if _HOST.search(text):
        return "含本机路径，请在电脑核对"
    clean = redact(text)
    return clean if len(clean) <= limit else clean[:limit] + "…"


def _point(p):
    if not p:
        return None
    safe = {k: _safe(p.get(k)) for k in _POINT_FIELDS}
    snippet = _safe(p["quote"], 420)
    return dict(safe, revision=p["revision"], quote=snippet, hasFormula=bool(p["formula"]),
                truncated=snippet != p["quote"])


def _snapshots(rows):
    """Bind each comment to the complete path of evidence, not just pending IDs.

    The same passage may still be pending after an upstream change. Use one
    bottom-up traversal of the position graph, including retained evidence.
    """
    targets = defaultdict(list)
    by_id = {}
    for row in rows:
        old = row["previous"]
        targets[_edge(old)[1]].append(old["id"])
        by_id[old["id"]] = row
    dependencies = {link: sorted(targets.get(_edge(row["previous"])[0], ()))
                    for link,row in by_id.items()}
    stamps = {}
    try:
        for link in TopologicalSorter(dependencies).static_order():
            row = by_id[link]
            stamps[link] = _hash([link, row["previous"]["seq"], row["status"], row["current"],
                                  row["reasons"], row.get("waitingOn", []), row.get("affects", []),
                                  [stamps[key] for key in dependencies[link]]])
    except CycleError:
        raise ArtifactError("依据关联存在循环，请在电脑核对",409) from None
    return stamps


def _feedback_stamp(row):
    return _hash([row["snapshot"], (row.get("feedback") or {}).get("seq",0)])


def attach_feedback(c, rid, rows, *, for_mobile=False):
    """PC and phone see a comment as current only against the same revision and evidence."""
    latest = c.execute("""
        SELECT seq,link_id,review_seq,snapshot,note,created_at,read_at FROM evidence_review_feedback
        WHERE room_id=? AND seq IN (SELECT MAX(seq) FROM evidence_review_feedback
                                    WHERE room_id=? GROUP BY link_id)
    """, (rid,rid)).fetchall()
    if not latest and not for_mobile:
        return
    snapshots = _snapshots(rows)
    by_id = {r["previous"]["id"]: r for r in rows}
    if for_mobile:
        for key,row in by_id.items():
            row["snapshot"] = snapshots[key]
    for seq, link, review_seq, snapshot, note, created, seen in latest:
        row = by_id.get(link)
        if row:
            row["feedback"] = dict(seq=seq, at=created, readAt=seen, note=note, reviewSeq=review_seq,
                                   current=review_seq == row["previous"]["seq"] and snapshot == snapshots[link])
    from agentchat_project_review import attach_feedback_resolutions
    attach_feedback_resolutions(c, rid, rows)


def has_links(c, rid):
    return bool(c.execute("""
        SELECT 1 FROM evidence_review_events e WHERE e.room_id=? AND e.action IN ('confirm','supplement')
        AND e.seq=(SELECT MAX(s.seq) FROM evidence_review_events s
                   WHERE s.room_id=e.room_id AND s.link_id=e.link_id) LIMIT 1
    """, (rid,)).fetchone())


def _card(row, names):
    old = row["previous"]
    feedback = row.get("feedback")
    def points(data):
        return {side: _point(data.get(side)) for side in ("source","target")}
    def adjacent(key):
        return [dict(id=link,**names[link]) for link in row.get(key, [])[:_PAGE] if link in names]
    res = (feedback or {}).get("resolution")
    safe_res = None
    if res:
        safe_res = dict(
            issueId=res["issueId"],
            issueNo=res["issueNo"],
            status=res["status"],
            statusLabel=res["statusLabel"],
            conclusion=_safe(res["conclusion"], 300),
            evidenceVersionId=res["evidenceVersionId"],
            evidenceFile=_safe(res.get("evidenceFile") or "", 120),
            evidenceLocation=_safe(res.get("evidenceLocation") or "", 120),
            waived=bool(res.get("waived")),
            waiverReason=_safe(res.get("waiverReason") or "", 240),
            updatedAt=res.get("updatedAt") or 0,
        )
    return dict(id=old["id"], field=_safe(old["field"]), basis=_safe(old["basis"],300),
                status=row["status"], reasons=[_safe(r) for r in row["reasons"][:12]],
                was=points(old), now=points(row["current"]), stamp=_feedback_stamp(row),
                upstream=adjacent("waitingOn"), affected=adjacent("affects"),
                upstreamCount=len(row.get("waitingOn",[])), affectedCount=len(row.get("affects",[])),
                resolution=safe_res,
                feedback=dict(seq=feedback["seq"], note=_safe(feedback["note"],400), at=feedback["at"],
                              readAt=feedback["readAt"], current=feedback["current"],
                              resolution=safe_res) if feedback else None)


def _listing(store, rid):
    _enabled(store)
    rows = review_list(store, rid, for_mobile=True)["items"]
    todo = [r for r in rows if r["status"] in ("review", "blocked")]
    return todo, len(rows), [_feedback_stamp(r) for r in todo]


def page(store, rid, offset, link, expected):
    todo, active, stamps = _listing(store, rid)
    # A new version must not shift cards silently between pages.
    stamp = _hash([stamps, active])
    if (expected or offset) and stamp != expected:
        raise ArtifactError("材料或复核意见已更新，请回到首页重新核对", 409)
    if link:
        offset = next((i for i,row in enumerate(todo) if row["previous"]["id"] == link), -1)
        if offset < 0:
            raise ArtifactError("该位置已处理或不属于本空间，请刷新", 409)
    start = offset // _PAGE * _PAGE
    if start < 0 or (start and start >= len(todo)):
        raise ArtifactError("清单已变化，请从首页重新核对",409)
    names = {r["previous"]["id"]:dict(field=_safe(r["previous"]["field"]),
             file=_safe(r["previous"]["target"]["file"]), key=_safe(r["previous"]["target"]["key"]))
             for r in todo}
    items = [_card(r,names) for r in todo[start:start+_PAGE]]
    return dict(items=items, pending=len(todo), active=active, stamp=stamp,
                offset=start, size=_PAGE, roomId=rid)


def add_feedback_in_tx(store, rid, link, stamp, note, now):
    """Re-read working files, bindings and dependencies before acknowledging a comment."""
    todo, active, stamps = _listing(store, rid)
    index = next((i for i,r in enumerate(todo) if r["previous"]["id"] == link), -1)
    if index < 0 or stamps[index] != stamp:
        raise ArtifactError("材料或意见已变化，未提交。请刷新后重新核对", 409)
    current = todo[index]
    row = store.conn.execute("""
        INSERT INTO evidence_review_feedback(room_id,link_id,review_seq,snapshot,note,created_at)
        VALUES(?,?,?,?,?,?)
    """, (rid, link, current["previous"]["seq"], current["snapshot"], note, now))
    # Preserve the target actually seen on the phone, even if it differs from
    # the last signed-off link or the working copy changes before triage.
    target = current["current"].get("target") or {}
    store.conn.execute("INSERT INTO feedback_review_targets(room_id,feedback_seq,target_json) VALUES(?,?,?)",
                       (rid, row.lastrowid, json.dumps(target, ensure_ascii=False)))
    # Advance a phone's own cursor only if it was showing this exact listing.
    # A concurrent material change or another review still requires a fresh read.
    old = _hash([stamps,active])
    current["feedback"] = {"seq": row.lastrowid}
    stamps[index] = _feedback_stamp(current)
    return dict(ok=True, linkId=link, feedbackSeq=row.lastrowid, receivedAt=now,
                previousStamp=old, pageStamp=_hash([stamps,active]), decisionChanged=False)


def inbox(store):
    """Cheap desktop notification only. Keep text out of global state and prompts."""
    with store.lock:
        rows = store.conn.execute("""
            SELECT f.room_id,r.name,COUNT(*),MAX(f.seq)
            FROM evidence_review_feedback f JOIN rooms r ON r.id=f.room_id
            WHERE f.read_at=0 AND COALESCE(r.archived,0)=0
            GROUP BY f.room_id ORDER BY MAX(f.seq) DESC
        """).fetchall()
    return [dict(roomId=rid, roomName=name, unread=count, lastSeq=last)
            for rid,name,count,last in rows]


def unread(store, rid):
    """Show the original link label. Whether a note still applies requires a fresh review."""
    with store.lock:
        rows = store.conn.execute("""
            SELECT f.seq,f.link_id,f.review_seq,f.note,f.created_at,e.data
            FROM evidence_review_feedback f JOIN evidence_review_events e
              ON e.room_id=f.room_id AND e.seq=f.review_seq AND e.link_id=f.link_id
            WHERE f.room_id=? AND f.read_at=0 ORDER BY f.seq DESC LIMIT 21
        """, (rid,)).fetchall()
    return dict(more=len(rows)>20, items=[dict(seq=seq, linkId=link, reviewSeq=review_seq,
                note=note, at=created, field=json.loads(data)["field"])
                for seq,link,review_seq,note,created,data in rows[:20]])


def feedback_history(store, rid, link):
    with store.lock:
        rows = store.conn.execute("""
            SELECT seq,review_seq,note,created_at,read_at FROM evidence_review_feedback
            WHERE room_id=? AND link_id=? ORDER BY seq DESC
        """, (rid,link)).fetchall()
        res_by_seq = {}
        has_frl = store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback_remediation_links'"
        ).fetchone()
        has_rem = store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remediation_issues'"
        ).fetchone()
        if has_frl and has_rem:
            for fseq, iid, ino, st, ce_json, upd in store.conn.execute("""
                SELECT f.feedback_seq, i.id, i.issue_no, i.status, i.close_evidence_json, i.updated_at
                  FROM feedback_remediation_links f
                  JOIN remediation_issues i ON i.room_id=f.room_id AND i.id=f.issue_id
                 WHERE f.room_id=? AND f.link_id=?
            """, (rid, link)).fetchall():
                ce = json.loads(ce_json or "{}")
                ce = {**ce, **ce.get("feedbackProofs", {}).get(str(fseq), {})}
                res_by_seq[fseq] = {
                    "issueId": iid,
                    "issueNo": ino,
                    "status": st,
                    "conclusion": ce.get("returnReason") or ce.get("reason") or ce.get("note") or ce.get("explanation") or st,
                    "evidenceVersionId": ce.get("versionId") or ce.get("verifiedVersionId") or "",
                    "waived": st == "waived",
                    "updatedAt": upd,
                }
    return [dict(seq=seq, reviewSeq=rev, note=note, at=created, readAt=seen,
                 resolution=res_by_seq.get(seq))
            for seq,rev,note,created,seen in rows]


def mark_read(store, rid, body, now):
    seq, link = body.get("feedbackSeq"), body.get("id")
    if type(seq) is not int or not (0 < seq < 2**63) or not isinstance(link,str):
        raise ArtifactError("请指定要标记已阅的复核意见")
    with store.write_transaction() as c:
        row = c.execute("SELECT read_at FROM evidence_review_feedback "
                        "WHERE room_id=? AND link_id=? AND seq=?", (rid,link,seq)).fetchone()
        if not row:
            raise ArtifactError("未找到本空间的这条复核意见", 404)
        if not row[0]:
            c.execute("UPDATE evidence_review_feedback SET read_at=? "
                      "WHERE room_id=? AND link_id=? AND seq=? AND read_at=0", (now,rid,link,seq))
        return dict(feedbackSeq=seq, readAt=row[0] or now, idempotent=bool(row[0]), decisionChanged=False)

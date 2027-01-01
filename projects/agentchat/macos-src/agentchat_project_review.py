"""3.1.0 / 3.2.0 Project-level review loop: aggregated inbox, feedback-to-remediation,
evidence link suggestions, 3-class impact inventory, and read-only 3-plan dispatch comparison.

Strictly enforces the three guardrails:
1. Never auto-redispatches uncertain (sent_unknown) jobs.
2. Never enables compact history by default for all long conversations.
3. Never auto-dispatches based on lowest estimated cost without human confirmation.
"""
from collections import defaultdict, deque
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from agentchat_artifacts import ArtifactError, revision_of
from agentchat_evidence_review import (
    Documents, _active, _conflicts, _edge, _enabled, _hash, _latest, _source, review_list,
)
from agentchat_recovery import diagnose_job_recovery


def ensure_project_review_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS feedback_review_targets(
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          feedback_seq INTEGER NOT NULL, target_json TEXT NOT NULL,
          PRIMARY KEY(room_id,feedback_seq));
        CREATE TABLE IF NOT EXISTS feedback_remediation_links(
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          feedback_seq INTEGER NOT NULL,
          link_id TEXT NOT NULL,
          issue_id TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          PRIMARY KEY(room_id, feedback_seq));
        CREATE INDEX IF NOT EXISTS idx_frl_issue ON feedback_remediation_links(room_id, issue_id);
        CREATE INDEX IF NOT EXISTS idx_frl_link ON feedback_remediation_links(room_id, link_id);

        CREATE TABLE IF NOT EXISTS evidence_suggestion_rejections(
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          source_aid TEXT NOT NULL,
          source_key TEXT NOT NULL,
          target_aid TEXT NOT NULL,
          target_key TEXT NOT NULL,
          reason TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          PRIMARY KEY(room_id, source_aid, source_key, target_aid, target_key));
    """)


_STATUS_LABELS = {
    "open": "整改中",
    "submitted_for_review": "待复核",
    "returned": "已退回待改",
    "confirmed": "已确认解决",
    "closed": "已确认解决",
    "waived": "已记录豁免",
}


def _now_ms():
    return int(time.time() * 1000)


# ==================== AC-20: 手机意见 -> 整改项 -> 复核/退回/豁免 -> 回传结论 ====================
def review_legacy_confirmations(conn):
    """Preserve the old decision verbatim, but do not trust an unbound confirmation."""
    rows = conn.execute("SELECT id,history_json,close_evidence_json FROM remediation_issues "
                        "WHERE status IN ('confirmed','submitted_for_review')").fetchall()
    for iid, history, evidence in rows:
        prior = json.loads(evidence or "{}")
        if prior.get("revisionSeq") and prior.get("verifiedQuote") and prior.get("originalRevisionSeq"):
            continue
        audit = json.loads(history or "[]")
        now = _now_ms()
        reason = "旧记录缺少新稿修订顺序或定位原文，请核对后重新提交复核"
        audit.append({"at": now, "action": "recheck_required", "priorEvidence": prior, "reason": reason})
        conn.execute("UPDATE remediation_issues SET status='returned',history_json=?,close_evidence_json=?,"
                     "updated_at=? WHERE id=?", (json.dumps(audit, ensure_ascii=False),
                     json.dumps({"returnReason": reason}, ensure_ascii=False), now, iid))


def _feedback_target(store, rid, seq, link_id, review_seq, snapshot):
    saved = store.conn.execute("SELECT target_json FROM feedback_review_targets WHERE room_id=? AND feedback_seq=?",
                               (rid, seq)).fetchone()
    if saved:
        target = json.loads(saved[0])
    else:
        # Older clients only retained a snapshot hash. It must still match.
        target = next((row["current"].get("target") for row in review_list(store, rid, for_mobile=True)["items"]
                       if row["previous"]["id"] == link_id and row["previous"]["seq"] == review_seq
                       and row.get("snapshot") == snapshot), None)
    if not target or not all(target.get(k) for k in ("versionId", "key", "quote", "revision")):
        raise ArtifactError("无法还原这条意见对应的文件和原文，请重新核对材料并单独登记整改", 409)
    return target


def convert_feedback_to_issue(store, rid, body):
    """Turn a mobile review comment into a remediation issue or link it to an existing issue.

    Idempotent on repeated clicks for the same feedbackSeq. Preserves independent
    feedback records and never mutates feedback read_at.
    """
    from agentchat_remediation import create_issue_in_tx, ensure_remediation_schema, _read_issue, _jdump
    fb_seq = body.get("feedbackSeq")
    if type(fb_seq) is not int or fb_seq <= 0:
        raise ArtifactError("请指定有效的复核意见编号（feedbackSeq）")
    existing_issue_id = str(body.get("issueId") or "").strip()
    owner_id = str(body.get("ownerId") or "").strip()
    batch_id = str(body.get("batchId") or "").strip()
    custom_req = str(body.get("requirement") or "").strip()

    with store.write_transaction() as conn:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        ensure_remediation_schema(conn)
        ensure_project_review_schema(conn)

        fb = conn.execute(
            "SELECT seq, link_id, review_seq, snapshot, note, created_at, read_at "
            "FROM evidence_review_feedback WHERE room_id=? AND seq=?",
            (rid, fb_seq),
        ).fetchone()
        if not fb:
            raise ArtifactError("未找到本空间的该条复核意见", 404)
        seq, link_id, review_seq, snapshot, note, created_at, read_at = fb

        # Idempotency: repeated click on the same feedback returns the existing linked issue.
        linked = conn.execute(
            "SELECT issue_id FROM feedback_remediation_links WHERE room_id=? AND feedback_seq=?",
            (rid, fb_seq),
        ).fetchone()
        if linked:
            issue = _read_issue(conn, rid, linked[0])
            fb_seqs = [
                r[0] for r in conn.execute(
                    "SELECT feedback_seq FROM feedback_remediation_links WHERE room_id=? AND issue_id=? ORDER BY feedback_seq ASC",
                    (rid, issue["id"]),
                ).fetchall()
            ]
            return {
                "ok": True,
                "idempotent": True,
                "created": False,
                "issue": issue,
                "feedbackSeq": fb_seq,
                "linkId": link_id,
                "linkedFeedbackSeqs": fb_seqs,
                "readAt": read_at,
            }

        ev_row = conn.execute(
            "SELECT data FROM evidence_review_events WHERE room_id=? AND link_id=? AND seq=?",
            (rid, link_id, review_seq),
        ).fetchone()
        if not ev_row:
            raise ArtifactError("该条意见的原始依据已缺失，请重新核对", 409)
        ev_data = json.loads(ev_row[0])
        target_pt = _feedback_target(store, rid, seq, link_id, review_seq, snapshot)
        field_name = ev_data.get("field") or link_id
        now = _now_ms()

        req_text = custom_req or f"处理「{field_name}」复核意见：{note}"
        bound = {k:target_pt.get(k) for k in ("versionId","artifactId","revision","key","quote")}
        if len(req_text) > 1000 or len(bound["quote"]) > 1000:
            raise ArtifactError("整改要求或定位原文过长，请拆分核对后再登记", 409)
        if existing_issue_id:
            try:
                issue = _read_issue(conn, rid, existing_issue_id)
            except LookupError:
                raise ArtifactError("指定的关联整改项不存在", 404) from None
            if issue["status"] not in ("open", "returned"):
                raise ArtifactError("该整改已提交或已有结论，请另建整改，避免新意见沿用旧结论", 409)
            hist = list(issue["history"])
            hist.append({
                "at": now,
                "action": "feedback_attached", "original": bound, "requirement": req_text,
                "feedbackSeq": fb_seq,
                "linkId": link_id,
                "note": note,
                "field": field_name,
            })
            conn.execute(
                "UPDATE remediation_issues SET history_json=?, updated_at=? WHERE room_id=? AND id=?",
                (_jdump(hist), now, rid, existing_issue_id),
            )
            conn.execute(
                "INSERT INTO feedback_remediation_links(room_id,feedback_seq,link_id,issue_id,created_at) "
                "VALUES(?,?,?,?,?)",
                (rid, fb_seq, link_id, existing_issue_id, now),
            )
            issue = _read_issue(conn, rid, existing_issue_id)
            created = False
        else:
            issue = create_issue_in_tx(store, rid, {
                "batchId": batch_id,
                "versionId": target_pt.get("versionId") or "",
                "locationKey": target_pt.get("key") or "",
                "quote": target_pt.get("quote") or "",
                "impact": f"手机复核意见 #{fb_seq} · {field_name}",
                "requirement": req_text[:1000],
                "ownerId": owner_id,
            })
            hist = list(issue["history"])
            hist[0]["revisionSeq"] = bound["revision"]
            hist.append({
                "at": now,
                "action": "from_mobile_feedback", "original": bound, "requirement": req_text,
                "feedbackSeq": fb_seq,
                "linkId": link_id,
                "note": note,
                "field": field_name,
            })
            conn.execute(
                "UPDATE remediation_issues SET history_json=?, updated_at=? WHERE room_id=? AND id=?",
                (_jdump(hist), now, rid, issue["id"]),
            )
            conn.execute(
                "INSERT INTO feedback_remediation_links(room_id,feedback_seq,link_id,issue_id,created_at) "
                "VALUES(?,?,?,?,?)",
                (rid, fb_seq, link_id, issue["id"], now),
            )
            issue = _read_issue(conn, rid, issue["id"])
            created = True

        fb_seqs = [
            r[0] for r in conn.execute(
                "SELECT feedback_seq FROM feedback_remediation_links WHERE room_id=? AND issue_id=? ORDER BY feedback_seq ASC",
                (rid, issue["id"]),
            ).fetchall()
        ]
        return {
            "ok": True,
            "idempotent": False,
            "created": created,
            "issue": issue,
            "feedbackSeq": fb_seq,
            "linkId": link_id,
            "linkedFeedbackSeqs": fb_seqs,
            "readAt": read_at,
        }


def _review_proof(store, rid, cur, version_id, location, note, quote):
    from agentchat_remediation import verify_issue_revision
    try:
        checked = verify_issue_revision(store, rid, cur, {
            "verifiedVersionId": version_id, "verifiedLocationKey": location or cur["locationKey"],
            "verifiedQuote": quote, "explanation": note}, read_location=True)
        aid, _, path, digest, _, _ = store.artifacts._version(rid, version_id)
        proofs = {}
        for event in cur["history"]:
            if event.get("action") not in ("feedback_attached", "from_mobile_feedback"):
                continue
            seq = str(event["feedbackSeq"])
            if event["action"] == "from_mobile_feedback":
                proofs[seq] = dict(versionId=version_id, revisionSeq=checked["revisionSeq"], file=Path(path).name,
                                   locationKey=checked["verifiedLocationKey"], sha256=digest)
                continue
            old = event.get("original")
            if not old:
                raise ValueError("旧关联意见缺少原文，请逐条人工核对后再处理")
            current = store.conn.execute("SELECT version_id FROM work_current_versions WHERE artifact_id=?",
                                         (old["artifactId"],)).fetchone()
            if not current:
                raise ValueError("关联意见缺少当前文件，请重新核对材料")
            origin = {"action":"created", "versionId":old["versionId"], "locationKey":old["key"],
                      "revisionSeq":old["revision"], "quote":old["quote"]}
            record = dict(origin, requirement=event["requirement"], history=[origin], needsRelocation=False)
            proof = verify_issue_revision(store, rid, record, {
                "verifiedVersionId":current[0], "verifiedLocationKey":old["key"], "explanation": note},
                read_location=True)
            _, _, linked_path, linked_digest, _, _ = store.artifacts._version(rid, current[0])
            proofs[seq] = dict(versionId=current[0], revisionSeq=proof["revisionSeq"], file=Path(linked_path).name,
                               locationKey=old["key"], sha256=linked_digest)
        return dict(checked, versionId=version_id, artifactId=aid, file=Path(path).name, sha256=digest,
                    locationKey=checked["verifiedLocationKey"], feedbackProofs=proofs)
    except ValueError as exc:
        raise ArtifactError(str(exc), 409) from None


def review_remediation_issue(store, rid, body):
    """AC-20 lifecycle transitions: submit_fix -> return / confirm / waive with evidence version tracking."""
    from agentchat_remediation import ensure_remediation_schema, _read_issue, _jdump
    action = str(body.get("action") or "").strip().lower()
    issue_id = str(body.get("issueId") or "").strip()
    if action not in ("submit_fix", "return", "confirm", "waive"):
        raise ArtifactError("不支持的整改复核操作，应为 submit_fix / return / confirm / waive")
    if not issue_id:
        raise ArtifactError("请指定整改项编号（issueId）")

    actor = str(body.get("actor") or "人类审核人").strip()[:80]
    note = str(body.get("note") or body.get("reason") or "").strip()[:500]
    version_id = str(body.get("versionId") or "").strip()[:80]
    location_key = str(body.get("locationKey") or "").strip()[:120]

    with store.write_transaction() as conn:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        ensure_remediation_schema(conn)
        ensure_project_review_schema(conn)
        try:
            cur = _read_issue(conn, rid, issue_id)
        except LookupError:
            raise ArtifactError("整改项不存在", 404) from None

        now = _now_ms()
        hist = list(cur["history"])
        close_ev = dict(cur.get("closeEvidence") or {})
        new_status = cur["status"]

        if body.get("authorized", True) is not True:
            raise ArtifactError("仅获授权的复核人可以处理该项", 403)
        if cur["status"] in ("confirmed", "closed", "waived"):
            raise ArtifactError("已留存处理结论，不能覆盖，请刷新后核对", 409)
        if "expectedUpdatedAt" in body and body["expectedUpdatedAt"] != cur["updatedAt"]:
            raise ArtifactError("整改项已更新，请刷新后核对", 409)
        now = max(now, cur["updatedAt"] + 1)
        if action in ("return", "confirm") and cur["status"] != "submitted_for_review":
            raise ArtifactError("请先提交新版证据，退回后须重新提交", 409)
        if action == "submit_fix":
            if cur["status"] not in ("open", "returned"):
                raise ArtifactError("已提交复核，请核对当前记录", 409)
            if not version_id:
                raise ArtifactError("提交整改必须提供新版留存文件版本")
            proof = _review_proof(store, rid, cur, version_id, location_key, note, body.get("quote"))
            if close_ev.get("returnedAt") and proof["revisionSeq"] <= close_ev.get("revisionSeq", 0):
                raise ArtifactError("不能直接重交被退回的稿件，请先登记修改稿", 409)
            new_status = "submitted_for_review"
            close_ev = dict(proof, type="submitted", submittedBy=actor, note=note, submittedAt=now)
            hist.append({"at": now, "action": "submit_fix", "actor": actor, **close_ev})
        elif action == "return":
            reason = str(body.get("reason") or note).strip()[:500]
            if not reason:
                raise ArtifactError("退回整改必须说明原因")
            if version_id and version_id != close_ev.get("versionId"):
                raise ArtifactError("待复核的稿件已变，请刷新后核对", 409)
            new_status = "returned"
            close_ev.update({"returnedAt": now, "returnedBy": actor, "returnReason": reason})
            hist.append({"at": now, "action": "returned", "actor": actor, "reason": reason,
                         "versionId": close_ev.get("versionId", "")})
        elif action == "confirm":
            vid = version_id or close_ev.get("versionId")
            if not vid or vid != close_ev.get("versionId"):
                raise ArtifactError("只能确认已提交的新版证据，请刷新后核对", 409)
            proof = _review_proof(store, rid, cur, vid, location_key or close_ev.get("locationKey"),
                                  close_ev.get("explanation") or note, close_ev.get("verifiedQuote"))
            if any(proof.get(k) != close_ev.get(k) for k in
                   ("revisionSeq","verifiedLocationKey","verifiedQuote","sha256","feedbackProofs")):
                raise ArtifactError("提交后材料版本或关联证据已变化，请退回后重新提交", 409)
            new_status = "confirmed"
            close_ev = dict(proof, type="confirmed", confirmedBy=actor, confirmedAt=now,
                            note=note or "复核人已核对新版证据并确认解决")
            hist.append({"at": now, "action": "confirmed", "actor": actor, **close_ev})
        elif action == "waive":
            if not note:
                raise ArtifactError("记录豁免必须说明理由")
            new_status = "waived"
            close_ev = dict(type="waiver", waived=True, reason=note, waivedBy=actor, waivedAt=now,
                            versionId=cur["versionId"], locationKey=cur["locationKey"])
            hist.append({"at": now, "action": "waived", "actor": actor, "reason": note})

        conn.execute(
            "UPDATE remediation_issues SET status=?, close_evidence_json=?, history_json=?, updated_at=? "
            "WHERE room_id=? AND id=?",
            (new_status, _jdump(close_ev), _jdump(hist), now, rid, issue_id),
        )
        updated = _read_issue(conn, rid, issue_id)
        linked_seqs = [
            r[0] for r in conn.execute(
                "SELECT feedback_seq FROM feedback_remediation_links WHERE room_id=? AND issue_id=? ORDER BY feedback_seq ASC",
                (rid, issue_id),
            ).fetchall()
        ]
        return {
            "ok": True,
            "issue": updated,
            "statusLabel": _STATUS_LABELS.get(new_status, new_status),
            "linkedFeedbackSeqs": linked_seqs,
        }


def attach_feedback_resolutions(conn, rid, rows):
    """Attach independent remediation conclusions to review_list rows (both desktop and mobile).

    Never alters readAt; read state and remediation state stay strictly decoupled.
    """
    has_frl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback_remediation_links'"
    ).fetchone()
    has_rem = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remediation_issues'"
    ).fetchone()
    if not (has_frl and has_rem):
        return

    by_link = defaultdict(list)
    for fb_seq, link_id, issue_id, ino, status, ver, loc, ce_json, hist_json, upd in conn.execute("""
        SELECT f.feedback_seq, f.link_id, i.id, i.issue_no, i.status, i.version_id, i.location_key,
               i.close_evidence_json, i.history_json, i.updated_at
          FROM feedback_remediation_links f
          JOIN remediation_issues i ON i.room_id=f.room_id AND i.id=f.issue_id
         WHERE f.room_id=?
         ORDER BY f.feedback_seq DESC
    """, (rid,)).fetchall():
        ce = json.loads(ce_json or "{}")
        hist = json.loads(hist_json or "[]")
        conclusion = (
            ce.get("returnReason") or ce.get("reason") or ce.get("note") or ce.get("explanation")
            or _STATUS_LABELS.get(status, status)
        )
        ce = {**ce, **ce.get("feedbackProofs", {}).get(str(fb_seq), {})}
        by_link[link_id].append({
            "feedbackSeq": fb_seq,
            "issueId": issue_id,
            "issueNo": ino,
            "status": status,
            "statusLabel": _STATUS_LABELS.get(status, status),
            "conclusion": conclusion,
            "evidenceVersionId": ce.get("versionId") or ce.get("verifiedVersionId") or ver,
            "evidenceFile": ce.get("file") or "",
            "evidenceSha256": ce.get("sha256") or "",
            "evidenceLocation": ce.get("locationKey") or loc,
            "waived": status == "waived",
            "waiverReason": ce.get("reason") if status == "waived" else "",
            "eventCount": len(hist),
            "updatedAt": upd,
        })

    for row in rows:
        lid = row["previous"]["id"]
        res_list = by_link.get(lid) or []
        if res_list:
            row["remediations"] = res_list
            if row.get("feedback"):
                fb_seq = row["feedback"].get("seq")
                matched = next((x for x in res_list if x["feedbackSeq"] == fb_seq), None)
                if matched:
                    row["resolution"] = row["feedback"]["resolution"] = matched


# ==================== AC-19: 待我处理 · 项目聚合视图 ====================
def project_inbox(store, room_id=""):
    """Aggregate material changes, mobile feedback, remediation issues, anomalous jobs and decisions by project."""
    from agentchat_remediation import ensure_remediation_schema, list_issues
    with store.lock:
        ensure_project_review_schema(store.conn)
        ensure_remediation_schema(store.conn)
        rooms = [store.room(room_id)] if room_id else [r for r in store.rooms() if not r.get("archived")]
        rooms = [r for r in rooms if r]

    projects = []
    for rm in rooms:
        rid = rm["id"]
        try:
            ev = review_list(store, rid)
            ev_items = ev.get("items") or []
        except ArtifactError:
            ev_items = []

        changes = []
        for row in ev_items:
            if row["status"] in ("review", "blocked"):
                prev = row["previous"]
                tgt = row["current"].get("target") or prev["target"]
                src = row["current"].get("source") or prev["source"]
                changes.append({
                    "sourceType": "evidence_change",
                    "linkId": prev["id"],
                    "field": prev["field"],
                    "status": row["status"],
                    "reasons": row["reasons"],
                    "waitingOn": row.get("waitingOn") or [],
                    "affects": row.get("affects") or [],
                    "targetFile": tgt.get("file", ""),
                    "targetVersionId": tgt.get("versionId", ""),
                    "targetLocationKey": tgt.get("key", ""),
                    "targetLocation": tgt.get("location", ""),
                    "targetQuote": (tgt.get("quote") or "")[:200],
                    "sourceFile": src.get("file", ""),
                    "sourceVersionId": src.get("versionId", ""),
                    "sourceLocationKey": src.get("key", ""),
                    "updatedAt": prev.get("at", 0),
                    "jump": {
                        "panel": "evidence",
                        "linkId": prev["id"],
                        "versionId": tgt.get("versionId", ""),
                        "locationKey": tgt.get("key", ""),
                    },
                })

        # Keep every distinct mobile feedback record intact (never drop independent opinions).
        with store.lock:
            c = store.conn
            fb_rows = c.execute("""
                SELECT f.seq, f.link_id, f.review_seq, f.note, f.created_at, f.read_at,
                       e.data, l.issue_id
                  FROM evidence_review_feedback f
                  LEFT JOIN evidence_review_events e
                    ON e.room_id=f.room_id AND e.link_id=f.link_id AND e.seq=f.review_seq
                  LEFT JOIN feedback_remediation_links l
                    ON l.room_id=f.room_id AND l.feedback_seq=f.seq
                 WHERE f.room_id=?
                   AND (f.read_at=0 OR EXISTS(SELECT 1 FROM remediation_issues i WHERE i.room_id=f.room_id
                        AND i.id=l.issue_id AND i.status NOT IN ('confirmed','closed','waived')))
                 ORDER BY f.seq DESC
            """, (rid,)).fetchall()
            td_rows = c.execute(
                "SELECT id, question, job_id FROM task_decisions WHERE room_id=? AND answer='' ORDER BY rowid DESC",
                (rid,),
            ).fetchall()
            members_by_id = {m["id"]: m["name"] for m in store.members(rid)}

        issues = list_issues(store, rid)
        issue_by_id = {i["id"]: i for i in issues}

        feedbacks = []
        for fseq, lid, rseq, note, cat, rat, edata, linked_iid in fb_rows:
            ed = json.loads(edata) if edata else {}
            tgt = ed.get("target") or {}
            linked_issue = issue_by_id.get(linked_iid) if linked_iid else None
            # Include unread OR linked-to-non-confirmed feedback in inbox attention
            if rat == 0 or (linked_issue and linked_issue["status"] not in ("confirmed", "closed", "waived")):
                feedbacks.append({
                    "sourceType": "mobile_feedback",
                    "feedbackSeq": fseq,
                    "linkId": lid,
                    "field": ed.get("field") or lid,
                    "note": note,
                    "createdAt": cat,
                    "readAt": rat,
                    "unread": rat == 0,
                    "linkedIssueId": linked_iid or "",
                    "linkedIssueNo": linked_issue["issueNo"] if linked_issue else "",
                    "remediationStatus": linked_issue["status"] if linked_issue else "unlinked",
                    "remediationLabel": _STATUS_LABELS.get(linked_issue["status"], "未转整改") if linked_issue else "未转整改",
                    "ownerId": linked_issue["ownerId"] if linked_issue else "",
                    "ownerName": members_by_id.get(linked_issue["ownerId"], "") if linked_issue else "",
                    "targetFile": tgt.get("file", ""),
                    "targetVersionId": tgt.get("versionId", ""),
                    "targetLocationKey": tgt.get("key", ""),
                    "jump": {
                        "panel": "evidence",
                        "linkId": lid,
                        "versionId": tgt.get("versionId", ""),
                        "locationKey": tgt.get("key", ""),
                    },
                })

        active_issues = []
        for iss in issues:
            if iss["status"] not in ("confirmed", "closed", "waived"):
                active_issues.append({
                    "sourceType": "remediation_issue",
                    "issueId": iss["id"],
                    "issueNo": iss["issueNo"],
                    "status": iss["status"],
                    "statusLabel": _STATUS_LABELS.get(iss["status"], iss["status"]),
                    "requirement": iss["requirement"],
                    "ownerId": iss["ownerId"],
                    "ownerName": members_by_id.get(iss["ownerId"], iss["ownerId"] or "未指定"),
                    "versionId": iss["versionId"],
                    "locationKey": iss["locationKey"],
                    "quote": iss["quote"][:200],
                    "updatedAt": iss["updatedAt"],
                    "jump": {
                        "panel": "remediation",
                        "issueId": iss["id"],
                        "versionId": iss["versionId"],
                        "locationKey": iss["locationKey"],
                    },
                })

        diag = diagnose_job_recovery(store, rid)
        anomalies = [
            {
                "sourceType": "job_anomaly",
                **item,
                "jump": {"panel": "jobs", "jobId": item["jobId"], "triggerSeq": item["triggerSeq"]},
            }
            for item in diag["items"]
        ]

        decisions = [
            {
                "sourceType": "pending_decision",
                "decisionId": did,
                "question": q,
                "jobId": jid,
                "createdAt": 0,
                "jump": {"panel": "decisions", "id": did},
            }
            for did, q, jid in td_rows
        ]

        total_pending = len(changes) + len(feedbacks) + len(active_issues) + len(anomalies) + len(decisions)
        if not room_id and total_pending == 0:
            continue

        blocker_reasons = []
        if changes:
            blocker_reasons.append(f"{len(changes)} 处材料依据待复核")
        if feedbacks:
            blocker_reasons.append(f"{len(feedbacks)} 条手机意见待跟进")
        if active_issues:
            blocker_reasons.append(f"{len(active_issues)} 项整改未闭环")
        if anomalies:
            unc = sum(1 for a in anomalies if a["outcomeKind"] == "uncertain")
            if unc:
                blocker_reasons.append(f"{unc} 单结果不明待核查")
            if len(anomalies) > unc:
                blocker_reasons.append(f"{len(anomalies) - unc} 单失败待处理")
        if decisions:
            blocker_reasons.append(f"{len(decisions)} 项待拍板")

        next_steps = []
        if anomalies:
            next_steps.append("先核查结果不明或失败任务，避免重复派单")
        if changes:
            next_steps.append("沿影响路径逐项复核变更依据")
        if feedbacks:
            next_steps.append("将手机意见转为整改项或关联已有问题")
        if active_issues:
            next_steps.append("提交新版证据并由复核人确认或记录豁免")

        last_ts = max(
            [0]
            + [x["updatedAt"] for x in changes]
            + [x["createdAt"] for x in feedbacks]
            + [x["updatedAt"] for x in active_issues]
            + [x["createdAt"] for x in decisions]
        )

        projects.append({
            "roomId": rid,
            "roomName": rm.get("name", ""),
            "totalPending": total_pending,
            "counts": {
                "evidenceChanges": len(changes),
                "mobileFeedback": len(feedbacks),
                "remediationIssues": len(active_issues),
                "jobAnomalies": len(anomalies),
                "pendingDecisions": len(decisions),
            },
            "blockerReasons": blocker_reasons,
            "nextActions": next_steps,
            "lastUpdatedAt": last_ts,
            "evidenceChanges": changes,
            "mobileFeedback": feedbacks,
            "remediationIssues": active_issues,
            "jobAnomalies": anomalies,
            "pendingDecisions": decisions,
        })

    projects.sort(key=lambda p: (-p["totalPending"], -p["lastUpdatedAt"]))
    return {
        "scope": "room" if room_id else "global",
        "roomId": room_id,
        "projectCount": len(projects),
        "totalPending": sum(p["totalPending"] for p in projects),
        "projects": projects,
    }


# ==================== AC-21: 推荐依据关联（永不静默绑定） ====================
def _extract_candidate_points(docs, vid, max_items=120):
    """Extract normalized amount/subject/location candidates from a registered document."""
    from agentchat_amount_context import amounts, numeric_key, subject
    from agentchat_office_evidence import infer_unit_from_text_or_fmt, parse_number_and_unit

    meta, items, cells = docs.load(vid)
    points = []
    for key, (label, text) in list(items.items())[:max_items]:
        txt = (text or "").strip()
        if not txt or len(txt) > 2000:
            continue
        cell = cells.get(key)
        header = row_label = ""
        owner = subject(label if cell or key.startswith("T") else txt)
        number = None
        if cell:
            if cell.get("unverifiedReason"):
                continue
            col = re.match("[A-Z]+", cell["coord"])[0]
            prefix = "S:" + cell["sheet"] + "!"
            row = cell["row"]
            heading, subj_col = 1, "A"
            if cell["col"] >= 2:
                for i in range(min(12, row - 1), 0, -1):
                    first = re.sub(r"\s+", "", cells.get(prefix + f"A{i}", {}).get("raw", ""))
                    if first in ("序号", "编号", "序", "项次", "编码", "项目编码", "行次"):
                        heading, subj_col = i, "B"
                        break
            header = cells.get(prefix + col + str(heading), {}).get("raw", "") if row != heading else ""
            row_label = cells.get(prefix + subj_col + str(row), {}).get("raw", "") if col != subj_col else ""
            unit, currency = infer_unit_from_text_or_fmt(cell.get("numFmt", ""), header + " " + row_label)
            number = parse_number_and_unit(cell["raw"], unit or cell.get("unit", ""), currency or cell.get("currency", ""))
            if number and number["rawToken"] != cell["raw"].strip():
                number = None
            owner = subject(" ".join(x for x in (row_label, header, label) if x))
        else:
            if key.startswith("T"):
                m = re.fullmatch(r"(T\d+)R(\d+)C(\d+)", key)
                if m:
                    t, r, col = m.groups()
                    header = items.get(t + "R1C" + col, ("", ""))[1] if r != "1" else ""
                    row_label = items.get(t + "R" + r + "C1", ("", ""))[1] if col != "1" else ""
            found = [a for a in amounts(txt, label) if not a.old]
            if len(found) == 1:
                owner = found[0].owner
                number = found[0].parsed
            elif header or row_label:
                unit, currency = infer_unit_from_text_or_fmt("", header + " " + row_label)
                number = parse_number_and_unit(txt, unit, currency)
                if number and number["rawToken"] != txt:
                    number = None
        if not number:
            continue
        nk = [str(x) for x in numeric_key(number)]
        points.append({
            "artifactId": meta["artifactId"],
            "versionId": meta["versionId"],
            "file": meta["file"],
            "revision": meta["revision"],
            "key": key,
            "location": label,
            "quote": txt[:300],
            "header": header,
            "rowLabel": row_label,
            "value": number["value"],
            "unit": number["unit"],
            "currency": number["currency"],
            "numeric": nk,
            "axis": list(owner.parts()),
            "subjectName": owner.name or "",
            "scope": owner.label(),
        })
    return points


def suggest_evidence_links(store, rid):
    """AC-21: Suggest candidate evidence links with match reasons and ambiguity/conflict flags.

    Never binds silently; requires explicit user confirmation.
    """
    with store.lock:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        _enabled(store)
        ensure_project_review_schema(store.conn)
        c = store.conn
        saved = _latest(store, rid)
        existing_edges = {_edge(s) for s in saved if _active(s)}
        rejected = {
            (r[0], r[1], r[2], r[3])
            for r in c.execute(
                "SELECT source_aid, source_key, target_aid, target_key FROM evidence_suggestion_rejections WHERE room_id=?",
                (rid,),
            ).fetchall()
        }
        cur_docs = c.execute("""
            SELECT a.id, c.version_id, a.rel_path, v.suffix
              FROM work_artifacts a
              JOIN work_current_versions c ON c.artifact_id=a.id
              JOIN work_versions v ON v.id=c.version_id
             WHERE a.room_id=? AND a.dir_id<>'@delivery'
               AND v.suffix IN ('.xlsx','.docx','.md','.txt')
             ORDER BY c.registered_at ASC
        """, (rid,)).fetchall()

        docs = Documents(store, rid)
        all_points = []
        skipped_files = []
        for aid, vid, rel_path, suffix in cur_docs:
            try:
                pts = _extract_candidate_points(docs, vid)
                all_points.extend(pts)
            except (ArtifactError, OSError) as exc:
                skipped_files.append({"artifactId": aid, "versionId": vid, "file": Path(rel_path).name, "reason": str(exc)})

    # Prefer spreadsheet / earlier registered doc as source -> document/report as target.
    def _rank(pt):
        ext = Path(pt["file"]).suffix.lower()
        return (0 if ext == ".xlsx" else 1, pt["revision"], pt["file"], pt["key"])

    by_amount = defaultdict(list)
    for pt in all_points:
        by_amount[Decimal(pt["numeric"][0])].append(pt)

    raw_candidates = []
    seen_pairs = set()
    for val, pts in by_amount.items():
        if len(pts) < 2:
            continue
        pts_sorted = sorted(pts, key=_rank)
        for i in range(len(pts_sorted)):
            for j in range(i + 1, len(pts_sorted)):
                src, tgt = pts_sorted[i], pts_sorted[j]
                if src["artifactId"] == tgt["artifactId"]:
                    continue
                edge_key = ((src["artifactId"], src["key"]), (tgt["artifactId"], tgt["key"]))
                rev_edge = ((tgt["artifactId"], tgt["key"]), (src["artifactId"], src["key"]))
                if edge_key in existing_edges or rev_edge in existing_edges:
                    continue
                rej_key = (src["artifactId"], src["key"], tgt["artifactId"], tgt["key"])
                if rej_key in rejected:
                    continue
                if edge_key in seen_pairs:
                    continue
                seen_pairs.add(edge_key)

                reasons = [f"数值一致（{src['value']} {src['unit'] or ''}）".strip()]
                conflicts = []
                score = 1
                if src["numeric"][1:] == tgt["numeric"][1:]:
                    reasons.append(f"单位与币种一致（{src['unit'] or '同口径'}）")
                    score += 2
                else:
                    conflicts.append(f"单位或币种不同（{src['unit'] or '空'} vs {tgt['unit'] or '空'}）")

                # Compare axis: (subject, tax_scope, phase, timepoint)
                axis_labels = ("科目", "税额口径", "分期", "时点")
                for idx_a, (alabel, sa, ta) in enumerate(zip(axis_labels, src["axis"], tgt["axis"])):
                    if sa and ta:
                        if sa == ta:
                            reasons.append(f"{alabel}一致（{sa}）")
                            score += 3 if idx_a == 0 else 2
                        else:
                            conflicts.append(f"{alabel}不同（{sa} vs {ta}）")
                    elif sa or ta:
                        reasons.append(f"仅单侧标明{alabel}（{sa or ta}），须人工确认口径")

                if src["header"] and tgt["header"] and src["header"] != tgt["header"]:
                    conflicts.append(f"表头不同（{src['header']} vs {tgt['header']}）")

                raw_candidates.append({
                    "id": "sug_" + _hash([src["artifactId"], src["key"], tgt["artifactId"], tgt["key"]])[:12],
                    "score": score,
                    "field": src["subjectName"] or tgt["subjectName"] or src["rowLabel"] or tgt["rowLabel"] or f"金额项 {src['value']}",
                    "source": src,
                    "target": tgt,
                    "matchReasons": reasons,
                    "conflicts": conflicts,
                    "autoBound": False,
                    "requiresConfirmation": True,
                })

    # Detect multi-candidate ambiguity (same target position matched to >1 sources, or same source to >1 targets)
    target_hits = defaultdict(int)
    source_hits = defaultdict(int)
    for c_item in raw_candidates:
        target_hits[(c_item["target"]["artifactId"], c_item["target"]["key"])] += 1
        source_hits[(c_item["source"]["artifactId"], c_item["source"]["key"])] += 1

    for c_item in raw_candidates:
        t_cnt = target_hits[(c_item["target"]["artifactId"], c_item["target"]["key"])]
        s_cnt = source_hits[(c_item["source"]["artifactId"], c_item["source"]["key"])]
        multi = t_cnt > 1 or s_cnt > 1
        c_item["multiCandidate"] = multi
        c_item["candidateCountForTarget"] = t_cnt
        c_item["ambiguous"] = bool(multi or c_item["conflicts"])
        if multi:
            c_item["matchReasons"].append(f"存在多个候选匹配（目标位置命中 {t_cnt} 处候选），须人工择一确认")
        c_item["status"] = "needs_selection" if c_item["ambiguous"] else "suggested"

    raw_candidates.sort(key=lambda x: (bool(x["conflicts"]), -x["score"], x["source"]["file"], x["source"]["key"]))
    return {
        "roomId": rid,
        "suggestions": raw_candidates[:80],
        "suggestionCount": len(raw_candidates[:80]),
        "ambiguousCount": sum(1 for s in raw_candidates[:80] if s["ambiguous"]),
        "skippedFiles": skipped_files,
        "autoBound": False,
    }


def reject_evidence_suggestion(store, rid, body):
    """Record user rejection of a suggested link; manual linking remains available anytime."""
    s_aid = str(body.get("sourceArtifactId") or "").strip()
    s_key = str(body.get("sourceKey") or "").strip()
    t_aid = str(body.get("targetArtifactId") or "").strip()
    t_key = str(body.get("targetKey") or "").strip()
    reason = str(body.get("reason") or "").strip()[:300]
    if not (s_aid and s_key and t_aid and t_key):
        raise ArtifactError("请提供完整的来源与目标位置标识")
    with store.write_transaction() as conn:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        ensure_project_review_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO evidence_suggestion_rejections"
            "(room_id,source_aid,source_key,target_aid,target_key,reason,created_at) VALUES(?,?,?,?,?,?,?)",
            (rid, s_aid, s_key, t_aid, t_key, reason, _now_ms()),
        )
    return {"ok": True, "manualLinkAllowed": True}


# ==================== AC-22: 影响清单与未覆盖提示（已关联 / 未关联 / 不可读缺来源） ====================
def impact_inventory(store, rid):
    """Classify all room materials and links into linked/affected paths, uncovered files, and unreadable/missing sources.

    Missing or unreadable sources are NEVER reported as 'no change'.
    """
    with store.lock:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        c = store.conn
        all_files = c.execute("""
            SELECT a.id, a.dir_id, a.rel_path, c.version_id, v.digest, v.suffix
              FROM work_artifacts a
              JOIN work_current_versions c ON c.artifact_id=a.id
              JOIN work_versions v ON v.id=c.version_id
             WHERE a.room_id=? AND a.dir_id<>'@delivery'
             ORDER BY c.registered_at DESC
        """, (rid,)).fetchall()

    ev = review_list(store, rid)
    rows = ev.get("items") or []

    # Build graph for full A -> B -> C impact paths
    by_id = {r["previous"]["id"]: r for r in rows}
    downstream = defaultdict(list)
    linked_aids = set()
    for r in rows:
        src_pos, tgt_pos = _edge(r["previous"])
        linked_aids.add(src_pos[0])
        linked_aids.add(tgt_pos[0])
        downstream[src_pos].append(r["previous"]["id"])

    def trace_paths(start_id):
        paths = []
        queue = deque([[start_id]])
        while queue and len(paths) < 40:
            path = queue.popleft()
            last = by_id[path[-1]]
            _, tgt_pos = _edge(last["previous"])
            next_ids = [nid for nid in downstream.get(tgt_pos, []) if nid not in path]
            if not next_ids:
                paths.append(path)
            else:
                for nid in next_ids:
                    queue.append(path + [nid])
        return paths

    linked_items = []
    unreadable_or_missing = []
    affected_paths = []

    for r in rows:
        prev = r["previous"]
        status = r["status"]
        reasons = r["reasons"]
        cur_src = r["current"].get("source")
        cur_tgt = r["current"].get("target")
        missing_source = (status == "blocked") or (cur_src is None) or (cur_tgt is None)
        entry = {
            "linkId": prev["id"],
            "field": prev["field"],
            "status": status,
            "reasons": reasons,
            "source": cur_src or prev["source"],
            "target": cur_tgt or prev["target"],
            "waitingOn": r.get("waitingOn") or [],
            "affects": r.get("affects") or [],
            "missingOrUnreadable": missing_source,
        }
        linked_items.append(entry)
        if missing_source:
            unreadable_or_missing.append({
                "kind": "missing_or_unreadable_link",
                "linkId": prev["id"],
                "field": prev["field"],
                "status": "blocked",
                "label": "来源缺失或不可读（绝不判为无变化）",
                "reasons": reasons,
                "sourceFile": prev["source"]["file"],
                "targetFile": prev["target"]["file"],
            })
        if status in ("review", "blocked") and not r.get("waitingOn"):
            for path_ids in trace_paths(prev["id"]):
                affected_paths.append({
                    "rootLinkId": prev["id"],
                    "depth": len(path_ids),
                    "hops": [
                        {
                            "linkId": lid,
                            "field": by_id[lid]["previous"]["field"],
                            "status": by_id[lid]["status"],
                            "sourceFile": by_id[lid]["previous"]["source"]["file"],
                            "sourceKey": by_id[lid]["previous"]["source"]["key"],
                            "targetFile": by_id[lid]["previous"]["target"]["file"],
                            "targetKey": by_id[lid]["previous"]["target"]["key"],
                            "reasons": by_id[lid]["reasons"],
                        }
                        for lid in path_ids
                    ],
                })

    uncovered = []
    cached_work = {}
    for aid, did, rel_path, vid, digest, suffix in all_files:
        ws = store.artifacts.working_status(rid, vid, cached=cached_work)
        if ws.get("state") == "unreadable":
            unreadable_or_missing.append({
                "kind": "unreadable_file",
                "artifactId": aid,
                "versionId": vid,
                "file": Path(rel_path).name,
                "path": rel_path,
                "status": "unreadable",
                "label": "文件不可读（绝不判为无变化）",
                "reasons": [ws.get("label") or "工作原件不可读取"],
            })
        if aid not in linked_aids:
            uncovered.append({
                "artifactId": aid,
                "versionId": vid,
                "file": Path(rel_path).name,
                "path": rel_path,
                "workingState": ws.get("state", ""),
                "status": "uncovered",
                "label": "尚未核对（未建立依据关联）",
            })

    return {
        "roomId": rid,
        "summary": {
            "totalFiles": len(all_files),
            "linkedCount": len(linked_items),
            "pendingReviewCount": sum(1 for x in linked_items if x["status"] in ("review", "blocked")),
            "uncoveredCount": len(uncovered),
            "unreadableOrMissingCount": len(unreadable_or_missing),
            "affectedPathCount": len(affected_paths),
        },
        "linked": linked_items,
        "affectedPaths": affected_paths,
        "uncovered": uncovered,
        "unreadableOrMissing": unreadable_or_missing,
    }


# ==================== AC-25: 派单前三方案对比预览（只读，绝不自动派单） ====================
_SENSITIVE_FULL_HISTORY_RE = re.compile(
    r"争议|复核|跨轮|总结|汇总|最终验收|正式交付|签收|审计|分歧|裁决|回查",
    re.I,
)


def _estimate_tokens(text):
    """Local estimate only. Do not load an encoder or download its vocabulary on preview."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return max(1, round(cjk * 1.1 + (len(text) - cjk) * 0.28))


def _plan_history(store, rid, text, selected, history_mode, body):
    """Apply the same sample boundary, correction and citation rules as a new CLI run."""
    from agentchat_bridge import _focus_history, _focus_picks, CTX_BACK
    try:
        budget = int(body.get("context") or 32000)
        if not 1024 <= budget <= 500000:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ArtifactError("输入预算应为 1024 至 500000 字") from None
    compact = history_mode == "compact"
    take = min(500, max(CTX_BACK, budget // 300)) if compact else 500
    cp = store.get_checkpoint(rid) if compact else {}
    floor = (cp.get("seq") or 0) + 1
    trigger = dict(id="@preview", seq=store.max_seq(rid)+1, authorType="human",
                   text=text, replyTo=body.get("replyTo") or "")
    if not isinstance(trigger["replyTo"], str):
        raise ArtifactError("请重新核对引用消息")
    history = [m for m in store.messages_before(rid, trigger["seq"], take) if m["seq"] >= floor]
    selected = set(selected)
    if compact:
        try:
            selected.update(_focus_picks(trigger, history, selected, floor))
        except ValueError as exc:
            raise ArtifactError(str(exc), 409) from None
    extra = []
    if selected:
        if not all(0 < i < trigger["seq"] for i in selected):
            raise ArtifactError("指定消息超出范围，请核对本空间消息序号", 409)
        ids = ",".join("?" for _ in selected)
        extra = [dict(id=m, seq=i, authorType=a, text=v, replyTo=reply, pinned=pin)
                 for m,i,a,v,reply,pin in store.conn.execute(
                     f"SELECT msg_id,seq,author_type,text,reply_to,pinned FROM messages "
                     f"WHERE room_id=? AND seq IN ({ids})", (rid, *sorted(selected)))]
        if len(extra) != len(selected):
            raise ArtifactError("指定消息未取全，请核对本空间消息序号", 409)
    pool = {m["seq"]: m for m in [*history, *extra]}
    kept = set(pool)
    if compact:
        try:
            chosen, _ = _focus_history(trigger, history, extra, selected)
        except ValueError as exc:
            raise ArtifactError(str(exc), 409) from None
        kept = {m["seq"] for m in chosen if m["id"] != trigger["id"]}
    # Aggregate older history in SQLite. Do not materialize years of chat text in Python.
    count, chars = store.conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(text)),0) FROM messages WHERE room_id=?", (rid,)).fetchone()
    texts = [pool[seq]["text"] or "" for seq in sorted(kept)]
    omitted = sorted(set(pool) - kept)
    scope = dict(includedCount=len(kept), includedSeqs=sorted(kept), omittedCount=count-len(kept),
                 omittedSeqs=omitted[:50], outsideSampleCount=count-len(pool),
                 omittedChars=chars-sum(map(len, texts)), checkpoint=cp.get("seq",0))
    scope["note"] = (f"纳入 {len(kept)} 条，省略 {scope['omittedCount']} 条"
                     f"（含取样范围外 {scope['outsideSampleCount']} 条）。"
                     if scope["omittedCount"] else f"共纳入 {len(kept)} 条历史消息。")
    return sum(map(_estimate_tokens, texts)) + _estimate_tokens(cp.get("summary")), scope


def compare_dispatch_plans(store, rid, body):
    """AC-25: Side-by-side read-only comparison of single, pair, and parallel dispatch plans.

    Never invokes any CLI or creates any dispatch_job. Never fabricates monetary totals
    when unit price is missing. Warns against compact history for dispute/cross-round/final checks.
    """
    from agentchat_trial_series import recommend_collaboration

    text = str(body.get("text") or "").strip()
    if not text:
        raise ArtifactError("请先输入待派发的任务内容")
    if len(text) > 500000:
        raise ArtifactError("指令过长，请拆分任务后再估算")
    history_mode = str(body.get("historyMode") or "full").strip().lower()
    if history_mode not in ("full", "compact"):
        raise ArtifactError("历史范围仅支持 full（全部历史）或 compact（精简旧回复）")
    selected_seqs = body.get("selectedSeqs", [])
    if (not isinstance(selected_seqs, list) or len(selected_seqs) > 50
            or any(type(s) is not int or s <= 0 for s in selected_seqs)):
        raise ArtifactError("最多补入 50 条有效的消息序号")
    selected_set = set(selected_seqs)
    task_category = str(body.get("taskCategory") or "").strip()[:40]
    rubric_version = str(body.get("rubricVersion") or "v1").strip()[:40]
    budget_override = body.get("budgetLimitTokens")
    if budget_override is not None and (type(budget_override) is not int or budget_override < 0):
        raise ArtifactError("预算词元上限须为非负整数")
    unit_price = body.get("unitPricePer1kTokens")
    if unit_price is not None:
        try:
            unit_price_dec = Decimal(str(unit_price))
            if not unit_price_dec.is_finite() or unit_price_dec < 0 or abs(unit_price_dec.adjusted()) > 12:
                raise ValueError
        except Exception:
            raise ArtifactError("单价须为非负数字") from None
    else:
        unit_price_dec = None

    with store.lock:
        rm = store.room(rid)
        if not rm:
            raise ArtifactError("空间不存在", 404)
        c = store.conn
        members = store.members(rid)
        history_tokens, omitted = _plan_history(store, rid, text, selected_set, history_mode, body)
        full_tokens = (_plan_history(store, rid, text, selected_set, "full", body)[0]
                       if history_mode == "compact" else history_tokens)
        arts = c.execute("""
            SELECT a.id, a.rel_path, c.version_id, v.size
              FROM work_artifacts a JOIN work_current_versions c ON c.artifact_id=a.id
              JOIN work_versions v ON v.id=c.version_id
             WHERE a.room_id=? AND a.dir_id<>'@delivery'
             ORDER BY c.registered_at DESC LIMIT 30
        """, (rid,)).fetchall()
        from agentchat_provider import holds
        active_holds = {h["agentId"]: h for h in holds(c, rid, _now_ms())}
        eligible, excluded = [], []
        for member in members:
            guard = store.check_guard(rid, member["id"])
            hold = active_holds.get(member["id"])
            reason = guard.get("reason") or (hold.get("title") if hold else "")
            if not reason and (member["listenMode"] == "unconfirmed" or member.get("drainingToMode")):
                reason = "接入未确认或正在切换"
            if reason:
                excluded.append({"name":member["name"], "reason":reason})
            else:
                eligible.append(member)
        lead_id = store.dispatch.default_lead_in_tx(rid) if members else ""
    prompt_tokens = _estimate_tokens(text)
    per_member_input = prompt_tokens + history_tokens

    materials = [
        {"artifactId": aid, "file": Path(rel).name, "path": rel, "versionId": vid, "size": sz}
        for aid, rel, vid, sz in arts
    ]

    ordered = sorted(eligible, key=lambda m: (m["id"] != lead_id, m.get("name", "")))

    plan_defs = [
        ("single", "单助手", ordered[:1], 1, "单名主力直接作答，耗时与词元消耗最低。"),
        ("pair", "主笔加独立复核", ordered[:2], 2, "主笔完成初稿后由独立复核员核对，兼顾准确度与开销。"),
        ("parallel", "多人并行", ordered[:6], max(3, min(len(ordered), 6)), "多名成员并行独立作答后对照分歧，适合高风险核查。"),
    ]

    sensitive_full = bool(_SENSITIVE_FULL_HISTORY_RE.search(text))
    warnings = []
    if sensitive_full and history_mode == "compact":
        warnings.append("检测到任务涉及争议复核、跨轮总结或最终验收，建议优先保留全部历史，避免精简遗漏关键依据。")
    if unit_price_dec is None:
        warnings.append("未配置模型单价，仅展示已知预计词元量，不报确定金额。")

    plans = []
    for key, title, chosen_members, ideal_count, desc in plan_defs:
        count = ideal_count
        total_input = per_member_input * count
        # Comparable first inputs only. A later review or synthesis is not yet measurable.
        est_cost = None
        if unit_price_dec is not None:
            est_cost = str(((Decimal(total_input) / Decimal(1000)) * unit_price_dec).quantize(Decimal("0.0001")))
        over_budget = bool(budget_override is not None and total_input > budget_override)
        missing_roles = max(0, ideal_count - len(chosen_members))
        plans.append({
            "plan": key,
            "name": title,
            "description": desc,
            "memberCount": count,
            "availableMemberCount": len(chosen_members),
            "missingMemberCount": missing_roles,
            "members": [{"id": m["id"], "name": m["name"], "mode": m.get("listenMode", "")} for m in chosen_members],
            "historyMode": history_mode,
            "perMemberEstimatedInputTokens": per_member_input,
            "fullHistoryEstimatedInputTokens": (full_tokens + prompt_tokens) * count,
            "estimatedInputSaved": (full_tokens-history_tokens) * count,
            "totalEstimatedInputTokens": total_input,
            "estimatedCost": est_cost,
            "costNote": (f"按 ¥{unit_price_dec}/千词元估算（仅输入，不含输出与重试）" if est_cost is not None else "缺少单价，仅报预计词元量"),
            "budgetLimitTokens": budget_override,
            "withinBudget": not over_budget,
            "materials": materials,
            "omittedRange": omitted,
            "requiresConfirmation": True,
        })

    recommendation = recommend_collaboration(store, rid, task_category, rubric_version=rubric_version)
    return {
        "roomId": rid,
        "readOnly": True,
        "autoDispatched": False,
        "historyMode": history_mode,
        "recommendFullHistory": sensitive_full,
        "excludedMembers": excluded,
        "estimateScope": "只估算指令和历史正文。材料清单供核对，不代表会发送全文。实际用量还受角色、输入预算、工具、后续复核与重试影响。",
        "warnings": warnings,
        "plans": plans,
        "recommendation": recommendation,
    }

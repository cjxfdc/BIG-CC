# -*- coding: utf-8 -*-
"""2.9.0.0 多项目调度与手机决策（全局工作台、多空间并发公平调度、物理文件编辑租约、决策卡、通知去重与防误跳验证）。"""
import hashlib
import json
from pathlib import Path
import secrets
import time


def _now_ms():
    return int(time.time() * 1000)


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clean(val, limit=1000):
    return str(val or "").strip()[:limit]


def ensure_scheduler_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scheduler_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            global_max_concurrency INTEGER NOT NULL DEFAULT 0,
            room_max_concurrency INTEGER NOT NULL DEFAULT 0,
            room_priorities_json TEXT NOT NULL DEFAULT '{}',
            rr_cursor INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS file_edit_leases (
            file_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL DEFAULT '',
            room_id TEXT NOT NULL,
            owner_agent_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            copy_path TEXT NOT NULL DEFAULT '',
            expires_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_notifications (
            dedup_key TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            item_type TEXT NOT NULL,
            item_id TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            urgency TEXT NOT NULL DEFAULT 'normal',
            title TEXT NOT NULL,
            body_masked TEXT NOT NULL DEFAULT '',
            body_full TEXT NOT NULL DEFAULT '',
            hit_count INTEGER NOT NULL DEFAULT 1,
            read_flag INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mnotif_room ON mobile_notifications(room_id, updated_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_prefs (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            quiet_start_hour INTEGER NOT NULL DEFAULT -1,
            quiet_end_hour INTEGER NOT NULL DEFAULT -1,
            important_only INTEGER NOT NULL DEFAULT 0,
            lock_screen_hide_body INTEGER NOT NULL DEFAULT 1,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)


# ==================== 90-01 全局工作台（严格先按授权空间过滤再计数） ====================
def build_global_workbench(store, *, allowed_rooms=None, owner="", urgency="", since_ms=0):
    """按空间聚合待拍板、待补材料、异常、待验收与正常执行；手机端传入 allowed_rooms 先过滤再计数。"""
    with store.lock:
        all_rooms = store.rooms()
        if allowed_rooms is not None:
            allowed_set = set(allowed_rooms)
            rooms = [r for r in all_rooms if r["id"] in allowed_set]
        else:
            rooms = [r for r in all_rooms if not r.get("archived")]

        c = store.conn
        spaces_out = []
        totals = {"pendingDecisions": 0, "awaitingMaterials": 0, "anomalies": 0, "pendingAcceptance": 0, "running": 0}

        for r in rooms:
            rid = r["id"]
            if since_ms and int(r.get("updatedAt") or 0) < int(since_ms):
                pass  # still check job updated_at below
            members_map = {m["id"]: m["name"] for m in store.members(rid)}

            # 待拍板
            dec_rows = c.execute(
                "SELECT d.id, d.job_id, d.question, j.agent_id, j.updated_at FROM task_decisions d "
                "JOIN dispatch_jobs j ON j.job_id=d.job_id WHERE d.room_id=? AND d.answer=''",
                (rid,),
            ).fetchall()
            # 派单状态聚合
            job_rows = c.execute(
                "SELECT job_id, agent_id, status, COALESCE(cancel_reason,''), updated_at FROM dispatch_jobs "
                "WHERE room_id=? AND status IN ('pending','active','sent_unknown','failed')",
                (rid,),
            ).fetchall()
            # 待验收 review_runs
            acc_rows = c.execute(
                "SELECT root, state, data FROM review_runs WHERE room_id=? AND state IN ('accept','paused')",
                (rid,),
            ).fetchall()

            def _match_owner(aid):
                if not owner:
                    return True
                return owner == aid or owner.lower() in (members_map.get(aid, "").lower())

            p_dec = [d for d in dec_rows if _match_owner(d[3]) and (not since_ms or int(d[4] or 0) >= since_ms)]
            awaiting_mat = [j for j in job_rows if j[2] == "sent_unknown" and _match_owner(j[1]) and (not since_ms or int(j[4] or 0) >= since_ms)]
            anoms = [j for j in job_rows if j[2] == "failed" and _match_owner(j[1]) and (not since_ms or int(j[4] or 0) >= since_ms)]
            running_j = [j for j in job_rows if j[2] in ("pending", "active") and _match_owner(j[1]) and (not since_ms or int(j[4] or 0) >= since_ms)]
            p_acc = [a for a in acc_rows if a[1] == "accept"]

            space_urg = "high" if (p_dec or anoms or awaiting_mat) else ("medium" if p_acc else "normal")
            if urgency and space_urg != urgency:
                continue

            counts = {
                "pendingDecisions": len(p_dec),
                "awaitingMaterials": len(awaiting_mat),
                "anomalies": len(anoms),
                "pendingAcceptance": len(p_acc),
                "running": len(running_j),
            }
            for k, v in counts.items():
                totals[k] += v
            spaces_out.append({
                "roomId": rid,
                "roomName": r["name"],
                "paused": bool(r.get("paused")),
                "urgency": space_urg,
                "counts": counts,
                "latestUpdatedAt": max([int(j[4] or 0) for j in job_rows] + [int(d[4] or 0) for d in dec_rows] + [0]),
            })

    spaces_out.sort(key=lambda s: ({"high": 0, "medium": 1, "normal": 2}[s["urgency"]], -s["latestUpdatedAt"], s["roomName"]))
    return {
        "totals": totals,
        "spaceCount": len(spaces_out),
        "spaces": spaces_out,
        "asOf": _now_ms(),
    }


# ==================== 90-02 多空间公平并发调度（全局/单空间上限 + 优先级 + 防饿死轮转） ====================
def get_scheduler_config(store):
    with store.lock:
        row = store.conn.execute(
            "SELECT global_max_concurrency, room_max_concurrency, room_priorities_json, rr_cursor, updated_at "
            "FROM scheduler_config WHERE id=1"
        ).fetchone()
    if not row:
        return {"globalMaxConcurrency": 0, "roomMaxConcurrency": 0, "roomPriorities": {}, "rrCursor": 0, "updatedAt": 0}
    return {
        "globalMaxConcurrency": int(row[0]),
        "roomMaxConcurrency": int(row[1]),
        "roomPriorities": json.loads(row[2] or "{}"),
        "rrCursor": int(row[3]),
        "updatedAt": int(row[4]),
    }


def save_scheduler_config_in_tx(store, body):
    cur = get_scheduler_config(store)
    gmax = max(0, min(int(body.get("globalMaxConcurrency", cur["globalMaxConcurrency"]) or 0), 64))
    rmax = max(0, min(int(body.get("roomMaxConcurrency", cur["roomMaxConcurrency"]) or 0), 32))
    prios = dict(cur["roomPriorities"])
    if isinstance(body.get("roomPriorities"), dict):
        for k, v in body["roomPriorities"].items():
            try:
                prios[str(k)] = max(1, min(int(v), 10))
            except (TypeError, ValueError):
                pass
    now = _now_ms()
    store.conn.execute(
        "INSERT OR REPLACE INTO scheduler_config(id,global_max_concurrency,room_max_concurrency,"
        "room_priorities_json,rr_cursor,updated_at) VALUES(1,?,?,?,?,?)",
        (gmax, rmax, _jdump(prios), cur["rrCursor"], now),
    )
    return {"globalMaxConcurrency": gmax, "roomMaxConcurrency": rmax, "roomPriorities": prios, "rrCursor": cur["rrCursor"]}


def schedule_next_batch_in_tx(store, *, aging_ms=60000):
    """90-02 / 90-T1: 在全局并发与每空间并发上限内公平挑选下一批可领取/激活的任务。

    遵守铁律：
    - 绝不超过 globalMaxConcurrency 与 roomMaxConcurrency；
    - 绝不绕开暂停空间、全局暂停、暂停成员与同成员串行（同一 agent 已有 active 尝试时跳过）；
    - 按优先级 + 等待时长防饿死轮转，使所有可运行空间均获得公平执行机会；暂停一处不拖停其他空间。
    """
    if store.global_paused():
        return {"selected": [], "activeGlobal": 0, "globalMaxConcurrency": 0, "reason": "global_paused"}

    c = store.conn
    cfg = get_scheduler_config(store)
    gmax = cfg["globalMaxConcurrency"]
    rmax = cfg["roomMaxConcurrency"]
    prios = cfg["roomPriorities"]
    cursor = cfg["rrCursor"]

    # 统计当前全局及各空间正在运行(active)的任务，以及当前忙碌的 (room, agent) 对（同成员串行）
    active_rows = c.execute(
        "SELECT job_id, room_id, agent_id FROM dispatch_jobs WHERE status='active'"
    ).fetchall()
    active_global = len(active_rows)
    active_by_room = {}
    busy_agents = set()
    for _, rid, aid in active_rows:
        active_by_room[rid] = active_by_room.get(rid, 0) + 1
        busy_agents.add((rid, aid))

    available_slots = (gmax - active_global) if gmax > 0 else 100
    if available_slots <= 0:
        return {"selected": [], "activeGlobal": active_global, "globalMaxConcurrency": gmax, "reason": "global_cap_reached"}

    # 加载全部未暂停、未结束空间中的 pending 任务
    rooms_meta = {r["id"]: r for r in store.rooms() if not r.get("archived")}
    pending_rows = c.execute(
        "SELECT job_id, room_id, agent_id, created_at FROM dispatch_jobs "
        "WHERE status='pending' ORDER BY created_at ASC, rowid ASC"
    ).fetchall()

    now = _now_ms()
    # 按空间分桶并过滤暂停空间/暂停成员/同成员串行冲突
    buckets = {}
    for jid, rid, aid, cat in pending_rows:
        rm = rooms_meta.get(rid)
        if not rm or rm.get("paused") or rm.get("status") == "ended":
            continue
        if store.get_agent_guard(rid, aid).get("paused"):
            continue
        if (rid, aid) in busy_agents:
            continue
        buckets.setdefault(rid, []).append({"jobId": jid, "roomId": rid, "agentId": aid, "createdAt": int(cat or 0)})

    if not buckets:
        return {"selected": [], "activeGlobal": active_global, "globalMaxConcurrency": gmax, "reason": "no_runnable_jobs"}

    # 公平轮转 + 优先级与等待时长加权：每个可运行空间依次获得槽位，避免单空间垄断
    def _room_score(rid):
        base_p = int(prios.get(rid, 5))
        oldest_wait = max(0, now - buckets[rid][0]["createdAt"])
        aging_boost = oldest_wait // max(1, int(aging_ms))
        return -(base_p + aging_boost)

    ordered_rids = sorted(buckets.keys(), key=lambda r: (_room_score(r), r))
    if ordered_rids:
        shift = cursor % len(ordered_rids)
        ordered_rids = ordered_rids[shift:] + ordered_rids[:shift]

    selected = []
    # 多轮轮转分配，直到填满 available_slots 或无可选任务
    made_progress = True
    while available_slots > 0 and made_progress:
        made_progress = False
        for rid in ordered_rids:
            if available_slots <= 0:
                break
            if rmax > 0 and active_by_room.get(rid, 0) >= rmax:
                continue
            q = buckets.get(rid) or []
            picked_idx = -1
            for idx, item in enumerate(q):
                if (rid, item["agentId"]) not in busy_agents:
                    picked_idx = idx
                    break
            if picked_idx >= 0:
                chosen = q.pop(picked_idx)
                selected.append(chosen)
                busy_agents.add((rid, chosen["agentId"]))
                active_by_room[rid] = active_by_room.get(rid, 0) + 1
                active_global += 1
                available_slots -= 1
                made_progress = True

    # 推进轮转游标
    new_cursor = (cursor + max(1, len(selected))) % max(1, len(ordered_rids))
    c.execute(
        "INSERT OR REPLACE INTO scheduler_config(id,global_max_concurrency,room_max_concurrency,"
        "room_priorities_json,rr_cursor,updated_at) VALUES(1,?,?,?,?,?)",
        (gmax, rmax, _jdump(prios), new_cursor, now),
    )
    return {
        "selected": selected,
        "activeGlobal": active_global,
        "globalMaxConcurrency": gmax,
        "roomMaxConcurrency": rmax,
        "peakConcurrency": active_global,
    }


# ==================== 90-03 跨空间物理工作文件编辑租约与冲突处理 ====================
def _canonical_file_key(path_str):
    p = Path(str(path_str or "").strip()).resolve(strict=False)
    return str(p).casefold(), p.name


def reconcile_stale_leases_in_tx(store):
    """进程异常或租约过期后先对账清理失效租约。"""
    now = _now_ms()
    c = store.conn
    rows = c.execute("SELECT file_key, room_id, attempt_id, expires_at FROM file_edit_leases").fetchall()
    released = []
    for fkey, rid, att_id, exp in rows:
        stale = (int(exp) <= now)
        if not stale and att_id:
            arow = c.execute("SELECT status FROM dispatch_attempts WHERE attempt_id=?", (att_id,)).fetchone()
            if arow and arow[0] not in ("claimed", "started"):
                stale = True
        if stale:
            c.execute("DELETE FROM file_edit_leases WHERE file_key=?", (fkey,))
            released.append(fkey)
    return released


def acquire_file_lease_in_tx(store, rid, file_path, agent_id, attempt_id, *, ttl_ms=120000):
    """90-03: 跨空间托管编辑同一物理文件时先检查租约；冲突时优先建议使用独立副本或等待。"""
    reconcile_stale_leases_in_tx(store)
    fkey, fname = _canonical_file_key(file_path)
    now = _now_ms()
    c = store.conn
    existing = c.execute(
        "SELECT room_id, owner_agent_id, attempt_id, expires_at FROM file_edit_leases WHERE file_key=?",
        (fkey,),
    ).fetchone()
    if existing and (existing[0] != rid or existing[1] != agent_id or existing[2] != attempt_id):
        p_obj = Path(file_path)
        copy_name = f"{p_obj.stem}.copy-{rid[-4:]}-{secrets.token_hex(2)}{p_obj.suffix}"
        return {
            "acquired": False,
            "conflict": True,
            "holder": {"roomId": existing[0], "agentId": existing[1], "attemptId": existing[2], "expiresAt": int(existing[3])},
            "recommendedAction": "use_independent_copy",
            "suggestedCopyName": copy_name,
            "externalWriteBoundaryNotice": "外部工具自行写入本文件不在托管租约覆盖范围内，落盘前将二次核对 SHA-256。",
        }
    exp = now + max(10000, min(int(ttl_ms or 120000), 600000))
    c.execute(
        "INSERT OR REPLACE INTO file_edit_leases(file_key,display_name,room_id,owner_agent_id,attempt_id,copy_path,expires_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (fkey, fname, rid, _clean(agent_id, 80), _clean(attempt_id, 80), "", exp, now),
    )
    return {
        "acquired": True, "conflict": False, "fileName": fname, "expiresAt": exp,
        "externalWriteBoundaryNotice": "仅托管编辑受租约保护；外部软件自行写入将通过安全副本防覆盖机制保护。",
    }


def release_file_lease_in_tx(store, rid, file_path, attempt_id=""):
    fkey, _ = _canonical_file_key(file_path)
    if attempt_id:
        cur = store.conn.execute(
            "DELETE FROM file_edit_leases WHERE file_key=? AND room_id=? AND attempt_id=?", (fkey, rid, attempt_id)
        )
    else:
        cur = store.conn.execute("DELETE FROM file_edit_leases WHERE file_key=? AND room_id=?", (fkey, rid))
    return {"released": cur.rowcount > 0}


# ==================== 90-04 决策卡 & 90-05 通知去重/锁屏/静默 ====================
def decision_evidence(verification, decision_id):
    """Only expose the disputed field after independent submissions have been unsealed."""
    v = verification or {}
    if v.get("kind") != "check" or v.get("state") in ("sealed", "terminated_incomplete"):
        return None
    field = next((d["field"] for d in v.get("disputes", []) if d["id"] == decision_id), None)
    m = next((r for r in v.get("matrix", []) if r["field"] == field), None)
    if not m:
        return None
    return dict(versionId=v["versionId"], packHash=(v.get("excerptPack") or {}).get("packHash", ""),
                field=field, reason=m["reason"], status=m["statusLabel"],
                entries=[{k: e.get(k) for k in ("agentName", "value", "unit", "basis", "location", "quote",
                                                "original", "originalTruncated", "headerNote")}
                         for e in m["entries"]])


def build_decision_cards(store, rid, *, version_map=None):
    """90-04: 紧凑决策卡——仅含问题、影响、必要证据、可选项、退回入口与版本。"""
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        c = store.conn
        rows = c.execute(
            "SELECT d.id, d.job_id, d.question, d.options, d.target, d.answer, d.answer_id, "
            "COALESCE(d.version_id,''), j.agent_id, j.status, j.updated_at "
            "FROM task_decisions d JOIN dispatch_jobs j ON j.job_id=d.job_id "
            "WHERE d.room_id=? ORDER BY (d.answer='') DESC, j.updated_at DESC LIMIT 40",
            (rid,),
        ).fetchall()
    from agentchat_resilience import is_feature_enabled
    cards, by_job = [], {}
    with store.lock:
        show_evidence = is_feature_enabled(store, "task_cards")
    for did, jid, q, opts_j, tgt, ans, ans_id, vid, aid, jst, uat in rows:
        opts = json.loads(opts_j or "[]")
        if show_evidence and jid not in by_job:
            with store.lock:
                by_job[jid] = store.collaboration.verification_detail(jid)
        proof = decision_evidence(by_job.get(jid), did)
        if proof:
            vid = proof["versionId"]
        cards.append({
            "decisionId": did,
            "jobId": jid,
            "roomId": rid,
            "question": q,
            "impact": f"影响后继任务：{tgt}" if tgt else "影响本轮核对/流程放行",
            "necessaryEvidence": {"versionId": vid, "jobId": jid, **(proof or {})},
            "options": opts,
            "returnEntry": {"action": "return_or_supplement", "jobId": jid},
            "versionId": vid,
            "revision": int(uat or 1),
            "answered": bool(ans),
            "answer": ans,
            "answerMessageId": ans_id,
            "deliveryState": (
                "decision_received" if ans else ("still_blocked" if jst in ("failed", "sent_unknown") else "awaiting_decision")
            ),
        })
    return cards


def get_notification_prefs(store):
    with store.lock:
        row = store.conn.execute(
            "SELECT quiet_start_hour, quiet_end_hour, important_only, lock_screen_hide_body FROM notification_prefs WHERE id=1"
        ).fetchone()
    if not row:
        return {"quietStartHour": -1, "quietEndHour": -1, "importantOnly": False, "lockScreenHideBody": True, "fallbackMode": "in_app_todo"}
    return {
        "quietStartHour": int(row[0]), "quietEndHour": int(row[1]),
        "importantOnly": bool(row[2]), "lockScreenHideBody": bool(row[3]),
        "fallbackMode": "in_app_todo",
    }


def save_notification_prefs_in_tx(store, body):
    cur = get_notification_prefs(store)
    qs = int(body.get("quietStartHour", cur["quietStartHour"]))
    qe = int(body.get("quietEndHour", cur["quietEndHour"]))
    imp = bool(body.get("importantOnly", cur["importantOnly"]))
    lock_hide = bool(body.get("lockScreenHideBody", cur["lockScreenHideBody"]))
    store.conn.execute(
        "INSERT OR REPLACE INTO notification_prefs(id,quiet_start_hour,quiet_end_hour,important_only,lock_screen_hide_body,updated_at) "
        "VALUES(1,?,?,?,?,?)",
        (qs, qe, 1 if imp else 0, 1 if lock_hide else 0, _now_ms()),
    )
    return {"quietStartHour": qs, "quietEndHour": qe, "importantOnly": imp, "lockScreenHideBody": lock_hide, "fallbackMode": "in_app_todo"}


def enqueue_notification_in_tx(store, rid, *, item_type, item_id, revision, urgency="normal", title="", body_text=""):
    """90-05 / 90-T3: 同一问题同一修订合并为唯一待办提醒；锁屏默认隐藏正文。"""
    dedup_key = f"{rid}:{item_type}:{item_id}:{int(revision or 1)}"
    now = _now_ms()
    c = store.conn
    masked = "您有一条待处理协作事项（锁屏已隐藏正文，解锁后查看）"
    existing = c.execute("SELECT hit_count FROM mobile_notifications WHERE dedup_key=?", (dedup_key,)).fetchone()
    if existing:
        new_cnt = int(existing[0]) + 1
        c.execute(
            "UPDATE mobile_notifications SET hit_count=?, updated_at=? WHERE dedup_key=?",
            (new_cnt, now, dedup_key),
        )
        return {"dedupKey": dedup_key, "merged": True, "hitCount": new_cnt}
    c.execute(
        "INSERT INTO mobile_notifications(dedup_key,room_id,item_type,item_id,revision,urgency,title,"
        "body_masked,body_full,hit_count,read_flag,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,1,0,?,?)",
        (dedup_key, rid, _clean(item_type, 40), _clean(item_id, 120), int(revision or 1),
         _clean(urgency, 20), _clean(title, 160), masked, _clean(body_text, 600), now, now),
    )
    return {"dedupKey": dedup_key, "merged": False, "hitCount": 1}


def list_notifications(store, *, allowed_rooms=None, lock_screen=False, current_hour=None):
    """按授权空间过滤通知；支持静默时段、仅重要提醒与锁屏隐藏正文。"""
    prefs = get_notification_prefs(store)
    hour = int(time.localtime().tm_hour) if current_hour is None else int(current_hour)
    in_quiet = False
    qs, qe = prefs["quietStartHour"], prefs["quietEndHour"]
    if 0 <= qs <= 23 and 0 <= qe <= 23:
        in_quiet = (qs <= hour < qe) if qs < qe else (hour >= qs or hour < qe)

    with store.lock:
        rows = store.conn.execute(
            "SELECT dedup_key,room_id,item_type,item_id,revision,urgency,title,body_masked,body_full,hit_count,read_flag,updated_at "
            "FROM mobile_notifications ORDER BY updated_at DESC LIMIT 100"
        ).fetchall()
    allowed_set = set(allowed_rooms) if allowed_rooms is not None else None
    out = []
    for dk, rid, itype, iid, rev, urg, title, b_mask, b_full, hits, rd, uat in rows:
        if allowed_set is not None and rid not in allowed_set:
            continue
        if prefs["importantOnly"] and urg != "high":
            continue
        hide_body = bool(lock_screen or prefs["lockScreenHideBody"])
        out.append({
            "dedupKey": dk, "roomId": rid, "itemType": itype, "itemId": iid,
            "revision": int(rev), "urgency": urg,
            "title": "待处理提醒" if lock_screen else title,
            "body": b_mask if hide_body else b_full,
            "bodyHidden": hide_body,
            "hitCount": int(hits), "read": bool(rd), "updatedAt": int(uat),
            "suppressedByQuietHours": bool(in_quiet and urg != "high"),
            "fallbackMode": "in_app_todo",
        })
    return {"notifications": out, "inQuietHours": in_quiet, "prefs": prefs, "lastSyncedAt": _now_ms()}

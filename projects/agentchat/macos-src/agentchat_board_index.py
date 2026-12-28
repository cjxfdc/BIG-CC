"""Index just the visible workboard window. No text, credentials or full replies are cached."""
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import json

VISIBLE = "collaboration_kind NOT IN ('discussion','plan')"
CLOSED = "status IN ('completed','failed','cancelled')"
OPEN = "status NOT IN ('completed','failed','cancelled')"


def schema(c):
    c.executescript(f"""
        CREATE TABLE IF NOT EXISTS board_rev34(room_id TEXT PRIMARY KEY, rev INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS board_open34 ON dispatch_jobs(room_id,agent_id,job_id)
            WHERE {VISIBLE} AND {OPEN};
        CREATE INDEX IF NOT EXISTS matrix_hot34 ON dispatch_jobs(room_id,job_id)
            WHERE {VISIBLE} AND status!='completed';
        CREATE INDEX IF NOT EXISTS board_recent34 ON dispatch_jobs(room_id,updated_at DESC,job_id,agent_id,status)
            WHERE {VISIBLE} AND {CLOSED};
        CREATE INDEX IF NOT EXISTS board_global34 ON dispatch_jobs(updated_at DESC,job_id,room_id,agent_id,status)
            WHERE {VISIBLE} AND {CLOSED};
        CREATE INDEX IF NOT EXISTS board_attempt34 ON dispatch_attempts(job_id,created_at);
        CREATE INDEX IF NOT EXISTS board_push341 ON dispatch_jobs(room_id,created_at)
            WHERE mode='window_push' AND status IN ('pending','active','sent_unknown');
        CREATE INDEX IF NOT EXISTS board_copied341 ON dispatch_attempts(job_id)
            WHERE sub_state='copy_failed';
        CREATE TABLE IF NOT EXISTS board_steps341(room_id TEXT PRIMARY KEY, rev INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS board341_step AFTER UPDATE OF last_new_step_at ON dispatch_attempts
        WHEN NEW.last_new_step_at IS NOT OLD.last_new_step_at
        BEGIN
            INSERT INTO board_steps341(room_id,rev) VALUES(NEW.room_id,1)
                ON CONFLICT(room_id) DO UPDATE SET rev=rev+1;
        END;
        CREATE INDEX IF NOT EXISTS board_wake341 ON dispatch_jobs(room_id,agent_id,round_id)
            WHERE mode='headless_cli' AND status='pending';
        CREATE INDEX IF NOT EXISTS board_watch34 ON dispatch_jobs(status,updated_at)
            WHERE status IN ('active','sent_unknown');
        CREATE INDEX IF NOT EXISTS board_activity34 ON dispatch_jobs(status,room_id)
            WHERE status IN ('pending','active','sent_unknown','failed');
        CREATE INDEX IF NOT EXISTS board_receipt34 ON dispatch_jobs(room_id,trigger_msg_id);
        CREATE INDEX IF NOT EXISTS board_pinned34 ON messages(room_id,seq) WHERE pinned=1;
        CREATE INDEX IF NOT EXISTS board_mentions34 ON messages(room_id,seq,ts) WHERE mentions NOT IN ('','[]');
        CREATE INDEX IF NOT EXISTS board_reply34 ON dispatch_attempts(room_id,agent_id,mode,member_config_ver,completed_at)
            WHERE status='completed' AND result_msg_id!='' AND outcome_type!='human_confirmed';
        CREATE INDEX IF NOT EXISTS board_relay34 ON dispatch_attempts(room_id,agent_id,mode,member_config_ver,completed_at)
            WHERE status='completed' AND result_msg_id!='' AND outcome_type='human_confirmed';
        CREATE INDEX IF NOT EXISTS board_success34 ON dispatch_attempts(room_id,agent_id,mode,member_config_ver,completed_at)
            WHERE status='completed' AND result_msg_id!='' AND outcome_type!='human_confirmed' AND runtime_model!='';
        CREATE INDEX IF NOT EXISTS board_report34 ON dispatch_attempts(room_id,agent_id,mode,member_config_ver,created_at)
            WHERE runtime_model!='';
        CREATE INDEX IF NOT EXISTS board_discuss34 ON dispatch_jobs(room_id,agent_id,collaboration_epoch,trigger_seq)
            WHERE collaboration_kind IN ('discussion','plan');
        CREATE INDEX IF NOT EXISTS board_decision34 ON task_decisions(job_id) WHERE answer='';
    """)
    # A cursor may span HTTP workers and independent SQLite connections. Track the
    # fields influencing membership, classification, names and ordering in SQLite,
    # in the same transaction as the change. Pulse timestamps and live steps are
    # always read on the displayed page and do not invalidate traversal.
    tables = {
        "dispatch_jobs": "job_id room_id agent_id trigger_msg_id trigger_seq status mode requires_body "
                         "result_msg_id cancel_reason created_at updated_at dispatch_gen collaboration_kind",
        "dispatch_attempts": "job_id room_id attempt_id created_at status sub_state started_at execution_seen_at "
                             "runtime_model outcome_type invalidation_reason error_code correction_required",
        "agent_guards": "room_id agent_id paused",
        "room_members": "room_id agent_id display_name model client_type member_config_ver",
        "agents": "id name",
        "rooms": "id name paused status final_delivery_seq archived",
    }
    for table, names in tables.items():
        col = "id" if table == "rooms" else "room_id"
        for op in ("INSERT","DELETE","UPDATE"):
            columns = ""
            guard = ""
            if op == "UPDATE":
                columns = " OF " + ",".join(names.split())
                guard = " WHEN " + " OR ".join(f"OLD.{k} IS NOT NEW.{k}" for k in names.split())
            def bump(which):
                expr = "''" if table=="agents" else f"{which}.{col}"
                return f"""INSERT INTO board_rev34(room_id,rev) VALUES({expr},1)
                    ON CONFLICT(room_id) DO UPDATE SET rev=rev+1;"""
            changes = bump("OLD" if op=="DELETE" else "NEW")
            if op == "UPDATE" and table != "agents":
                changes += f"""INSERT INTO board_rev34(room_id,rev) SELECT OLD.{col},1 WHERE OLD.{col} IS NOT NEW.{col}
                    ON CONFLICT(room_id) DO UPDATE SET rev=rev+1;"""
            c.execute(f"""CREATE TRIGGER IF NOT EXISTS board34_{table}_{op} AFTER {op}{columns} ON {table}
                      {guard} BEGIN {changes} END""")


@contextmanager
def snapshot(store):
    with store.lock:
        c = store.conn
        owner = not c.in_transaction
        if owner:
            c.execute("BEGIN")
        try:
            yield c, owner
        finally:
            if owner:
                c.rollback()  # finish the read snapshot without notifying writers


def _live_rows(c, index, filt, params, paused, group_of, at):
    """Use the same grouping as the full workbench, without titles, people or prompt data."""
    query = f"""
        SELECT j.job_id,j.mode,j.status,j.created_at,j.updated_at,
               (r.paused OR r.status='ended' OR r.final_delivery_seq OR g.paused),
               x.status,x.sub_state,x.correction_required,x.last_new_step_at,x.execution_seen_at,x.started_at
        FROM dispatch_jobs j INDEXED BY {index} JOIN rooms r ON r.id=j.room_id
        LEFT JOIN agent_guards g ON g.room_id=j.room_id AND g.agent_id=j.agent_id
        LEFT JOIN dispatch_attempts x ON x.rowid=(SELECT z.rowid FROM dispatch_attempts z
            WHERE z.job_id=j.job_id ORDER BY z.created_at DESC,z.rowid DESC LIMIT 1)
        WHERE j.collaboration_kind NOT IN ('discussion','plan') AND {filt}
        ORDER BY j.updated_at DESC,j.job_id"""
    for jid, mode, status, created, updated, blocked, attempt, sub, correction, last, executed, started in c.execute(query,params):
        row = dict(jobId=jid, mode=mode, status=status, updatedAt=updated, blocked=paused or blocked,
                   attemptStatus=attempt, subState=sub, executionAt=executed, leaseUntil=0,
                   correctionRequired=bool(correction and status in ("active","sent_unknown")),
                   lastStep=last or executed or started or created, outcome="")
        row["group"],row["label"] = group_of(row,at)
        yield row


def matrix_page(store, c, can_cache, room, todo, stages, waits, tag, offset, size,
                at, quiet_ms, group_of, tags_of, categories):
    """Page over urgent jobs, virtual waits, and ordinary history in that order.

    Cache IDs only. A time boundary, a real progress step or a changed set of
    questions invalidates rankings independently of ordinary workboard cursors.
    Live details, labels, text and dependencies always come from this request.
    """
    scopes = tuple(c.execute(
        "SELECT id,COALESCE(v.rev,0),COALESCE(s.rev,0) FROM rooms "
        "LEFT JOIN board_rev34 v ON v.room_id=id LEFT JOIN board_steps341 s ON s.room_id=id "
        "WHERE COALESCE(archived,0)=0 AND (?='' OR id=?) ORDER BY id",(room,room)))
    ids = [r[0] for r in scopes]
    if not ids:
        return [], slice(0,0), dict.fromkeys(("all",*categories),0)
    if len(ids)==1:
        match,params = "room_id=?", [ids[0]]
    else:
        match,params = "room_id IN (SELECT value FROM json_each(?))", [json.dumps(ids)]
    hist = f" WHERE {VISIBLE} AND {match} AND {CLOSED} AND status='completed'"
    held = {j:s[2] for j,s in stages.items() if s[2] in ("paused","stopped")}
    paused = store.global_paused()
    signature = (scopes, paused, frozenset(todo), frozenset(held.items()))
    cache = getattr(store,"_matrix_pages",None)
    if cache is None:
        cache = store._matrix_pages = OrderedDict()
    slot = cache.get(room) if can_cache else None
    if not slot or slot[0]!=signature or not slot[1]<=at<slot[2]:
        # The inbox, a paused review or a failed B copy can outrank a completion.
        failed_copies = {r[0] for r in c.execute("""
            SELECT x.job_id FROM dispatch_attempts x INDEXED BY board_copied341
            WHERE x.sub_state='copy_failed' AND x.rowid=(SELECT z.rowid FROM dispatch_attempts z
                WHERE z.job_id=x.job_id ORDER BY z.created_at DESC,z.rowid DESC LIMIT 1)""")}
        important = set(todo) | set(held) | failed_copies
        completed = c.execute("SELECT count(*) FROM dispatch_jobs INDEXED BY board_recent34"+hist,params).fetchone()[0]
        exceptional = []
        ranks = []
        before, after = 0, float("inf")
        group_order = {"attention":0, "ongoing":1, "recent":2}

        def include(row):
            nonlocal before, after
            jid = row["jobId"]
            tags = tags_of(row,jid in todo,held.get(jid),at)
            if "running" in tags:
                change = row["lastStep"]+quiet_ms
                if at<change:
                    after = min(after,change)
                else:
                    before = max(before,change)
            priority = next((i for i,t in enumerate(categories) if t in tags),-1)
            ranks.append((priority,group_order[row["group"]],-row["updatedAt"],jid,tags))

        for row in _live_rows(c,"matrix_hot34","j."+match+" AND j.status!='completed'",params,paused,group_of,at):
            include(row)
        if important:
            for jid, updated in c.execute("SELECT j.job_id,j.updated_at FROM json_each(?) keys "
                    "CROSS JOIN dispatch_jobs j ON j.job_id=keys.value"+hist,
                    [json.dumps(sorted(important)),*params]):
                exceptional.append(jid)
                include(dict(jobId=jid,updatedAt=updated,status="completed",group="recent",
                             correctionRequired=False,subState="copy_failed" if jid in failed_copies else ""))
        ranks.sort()
        slots = {t:[] for t in ("all",*categories)}
        for _,_,_,jid,tags in ranks:
            slots["all"].append(jid)
            for t in set(tags):
                slots[t].append(jid)
        normal = completed-len(exceptional)
        if can_cache and len(ranks)<=50000 and len(important)<=50000:
            cache[room]=(signature,before,after,slots,normal,exceptional)
            cache.move_to_end(room)
            while len(cache)>8 or sum(len(x[3]["all"]) for x in cache.values())>75000:
                cache.popitem(last=False)
    else:
        _,_,_,slots,normal,exceptional=slot

    counts = {key:len(values) for key,values in slots.items()}
    counts["all"] += waits+normal
    counts["waiting"] += waits
    counts["done"] += normal
    hot = slots[tag]
    selected = hot[offset:offset+size]
    first = max(0,offset-len(hot))
    last = max(0,offset+size-len(hot))
    show_waits = waits if tag in ("all","waiting") else 0
    wait_range = slice(min(first,show_waits),min(last,show_waits))
    start, end = max(0,first-show_waits), max(0,last-show_waits)
    if tag in ("all","done") and end>start and start<normal:
        if exceptional:
            hist += " AND job_id NOT IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(exceptional))
        idx = "board_recent34" if len(ids)==1 else "board_global34"
        query = f"SELECT job_id FROM dispatch_jobs INDEXED BY {idx}" + hist
        selected.extend(j for j, in c.execute(query + " ORDER BY updated_at DESC,job_id LIMIT ? OFFSET ?",
                                               [*params,end-start,start]))
    return selected, wait_range, counts


def window(store, c, can_cache, sql, args, classify, paused, room, agent, archived,
           permitted, offset, limit, expected):
    where = (" WHERE id=?" if room else " WHERE 1=1")
    if not archived:
        where += " AND COALESCE(archived,0)=0"
    scope = tuple((rid, rev) for rid, rev in c.execute(
        "SELECT id,COALESCE(v.rev,0) FROM rooms LEFT JOIN board_rev34 v ON v.room_id=rooms.id"
        + where + " ORDER BY id", (room,) if room else ())
        if permitted is None or rid in permitted)
    labels = c.execute("SELECT rev FROM board_rev34 WHERE room_id=''").fetchone()
    stamp = (scope, agent, paused, labels)
    revision = hashlib.blake2s(json.dumps(stamp,ensure_ascii=False).encode()).hexdigest()
    if expected and expected != revision:
        return None
    ids = tuple(rid for rid, rev in scope)
    key = (ids, agent)
    # Only store IDs of open items plus the counts. Re-read every displayed job,
    # including the current lease and the latest attempt, on each refresh.
    cache = getattr(store, "_board_windows", None)
    if cache is None:
        cache = store._board_windows = OrderedDict()
    slot = cache.get(key) if can_cache else None
    if len(ids)==1:
        filt, params = "room_id=?", [ids[0]]
    else:
        filt, params = "room_id IN (SELECT value FROM json_each(?))", [json.dumps(ids)]
    if agent:
        filt += " AND agent_id=?"
        params.append(agent)
    history = f" WHERE {VISIBLE} AND {CLOSED} AND {filt}"
    if not slot or slot[0]!=revision:
        count = c.execute("SELECT COUNT(*) FROM dispatch_jobs INDEXED BY board_recent34" + history, params).fetchone()[0]
        groups = {"attention": [], "ongoing": []}
        executing = 0
        live = "j." + filt.replace(" AND agent_id", " AND j.agent_id") + " AND j." + OPEN
        for row in _live_rows(c, "board_open34", live, params, paused, classify, 0):
            groups[row["group"]].append(row["jobId"])
            executing += int(row["label"] in ("执行中", "CLI 已启动"))
        counts = dict(attention=len(groups["attention"]), ongoing=len(groups["ongoing"]),
                      recent=count, executing=executing)
        opened = groups["attention"] + groups["ongoing"]
        if can_cache and len(opened)<=50000:
            cache[key] = (revision, opened, counts)
            cache.move_to_end(key)
            while len(cache)>8 or sum(len(x[1]) for x in cache.values())>75000:
                cache.popitem(last=False)
    else:
        _, opened, counts = slot
    picked = opened[offset:offset+limit]
    if len(picked)<limit and counts["recent"]:
        idx = "board_recent34" if len(ids)==1 else "board_global34"
        query = f"SELECT job_id FROM dispatch_jobs INDEXED BY {idx}" + history
        picked.extend(row[0] for row in c.execute(query + " ORDER BY updated_at DESC,job_id LIMIT ? OFFSET ?",
                          [*params, limit-len(picked), max(0,offset-len(opened))]))
    selected = []
    if picked:
        lookup = sql.replace("FROM dispatch_jobs j JOIN rooms",
                             "FROM json_each(?) page CROSS JOIN dispatch_jobs j ON j.job_id=page.value JOIN rooms")
        selected = c.execute(lookup, [json.dumps(picked), *args]).fetchall()
    return selected, dict(counts), len(opened)+counts["recent"], revision


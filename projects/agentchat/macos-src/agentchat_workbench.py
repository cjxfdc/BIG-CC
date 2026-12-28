"""桌面工作总览：派单事实按一次 SQLite 读取投影。"""
import agentchat_board_index as board_index
import json
import time

C_QUIET_MS = 180_000


def _group(row, as_of):
    phase, status = row["subState"], row["status"]
    if status in ("completed", "failed", "cancelled"):
        labels = {"completed": "已结单", "failed": "已失败", "cancelled": "已取消"}
        outcomes = {"reply": "已回帖", "pass": "PASS", "human_confirmed": "人工确认"}
        return ("recent", outcomes.get(row["outcome"], labels[status])
                if status == "completed" else labels[status])
    if phase == "awaiting_human_body":
        return "attention", "拍板内容待更正" if row["correctionRequired"] else "待补交正文"
    if status == "sent_unknown":
        return "attention", "结果待核实"
    if row["blocked"]:
        return "ongoing", row["blocked"]
    if row["mode"] == "window_push":
        if phase == "user_marked_sent":
            return "ongoing", "等待人工回传"
        if phase == "copied_waiting_human":
            return "attention", "待人工发送"
        if phase == "copy_failed":
            return "attention", "复制失败"
        return "attention", "待复制"
    if status == "active" and row["attemptStatus"] == "started":
        if row["executionAt"]:
            return "ongoing", "CLI 已启动" if row["mode"] == "headless_cli" else "执行中"
        return "ongoing", "已开始"
    if status == "active" and row["attemptStatus"] == "claimed":
        return "ongoing", ("领取超时" if 0 < row["leaseUntil"] <= as_of else "已领取")
    return "ongoing", "排队"


def read_jobs(server, room="", agent="", archived=False, cursor=None, limit=50, detail="", matrix=False,
              *, permitted=None, roster=True, matrix_keys=None, snapshot_at=None):
    store = server.store
    options = [room, agent, archived, detail]
    as_of = int(time.time() * 1000) if snapshot_at is None else snapshot_at
    offset, expected = 0, ""
    if cursor:
        try:
            saved, as_of, offset, expected = json.loads(cursor)
            if saved != options or type(as_of) is not int or type(offset) is not int or not expected:
                raise ValueError()
            if offset < 1 or not 0 <= int(time.time() * 1000) - as_of <= 600_000:
                raise ValueError()
        except (ValueError, TypeError):
            return 409, {"error": "workboard_snapshot_stale"}

    columns = (
        "jobId roomId agentId triggerMsgId triggerSeq status mode requiresBody resultMsgId reason "
        "createdAt updatedAt generation roomName agentName model clientType memberConfigVer "
        "attemptId attemptStatus subState startedAt leaseUntil executionAt lastNewStepAt runtimeModel outcome invalidation "
        "roomPaused roomStatus terminal memberPaused correctionRequired"
    ).split()
    sql = (
        "SELECT j.job_id,j.room_id,j.agent_id,j.trigger_msg_id,j.trigger_seq,j.status,j.mode,"
        "j.requires_body,j.result_msg_id,j.cancel_reason,j.created_at,j.updated_at,j.dispatch_gen,"
        "r.name,COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id),COALESCE(m.model,''),COALESCE(m.client_type,''),"
        "COALESCE(m.member_config_ver,1),COALESCE(x.attempt_id,''),COALESCE(x.status,''),"
        "COALESCE(x.sub_state,''),COALESCE(x.started_at,0),COALESCE(x.lease_expires_at,0),"
        "COALESCE(x.execution_seen_at,0),COALESCE(x.last_new_step_at,0),"
        "COALESCE(x.runtime_model,''),COALESCE(x.outcome_type,''),"
        "CASE WHEN x.sub_state='awaiting_human_body' AND x.error_code!='' THEN x.error_code "
        "ELSE COALESCE(x.invalidation_reason,'') END,"
        "COALESCE(r.paused,0),COALESCE(r.status,''),COALESCE(r.final_delivery_seq,0),"
        "COALESCE(g.paused,0),COALESCE(x.correction_required,0) "
        + (",COALESCE(substr(src.text,1,125),'来源已撤回') " if matrix else "")
        + "FROM dispatch_jobs j JOIN rooms r ON r.id=j.room_id "
        + ("LEFT JOIN messages src ON src.msg_id=j.trigger_msg_id AND src.room_id=j.room_id " if matrix else "")
        + "LEFT JOIN agents a ON a.id=j.agent_id "
        "LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
        "LEFT JOIN agent_guards g ON g.room_id=j.room_id AND g.agent_id=j.agent_id "
        "LEFT JOIN dispatch_attempts x ON x.rowid=(SELECT z.rowid FROM dispatch_attempts z "
        "WHERE z.job_id=j.job_id ORDER BY z.created_at DESC,z.rowid DESC LIMIT 1) "
        + ("WHERE 1=1" if detail else "WHERE j.collaboration_kind NOT IN ('discussion','plan')")
    )
    if matrix:
        # Only read titles for the displayed jobs, in the same snapshot as the
        # execution state. No extra pass through job IDs or archived messages.
        columns.append("matrixTitle")
    args = []
    for field, value in (("j.room_id", room), ("j.agent_id", agent), ("j.job_id", detail)):
        if value:
            sql += f" AND {field}=?"
            args.append(value)
    if not archived and not detail:
        sql += " AND COALESCE(r.archived,0)=0"
    quiet_after = {}
    def classify(values):
        row = dict(zip(columns, values))
        row["correctionRequired"] = bool(row["correctionRequired"] and row["status"] in ("active", "sent_unknown"))
        room_paused, member_paused = row.pop("roomPaused"), row.pop("memberPaused")
        paused = globally_paused or room_paused or member_paused
        ended = row.pop("roomStatus") == "ended"
        terminal = row.pop("terminal")
        row["blocked"] = "已暂停" if paused else "本轮已结束" if ended else "终稿已锁定" if terminal else ""
        reason = row.pop("invalidation")
        if reason and row["subState"] == "awaiting_human_body":
            row["reason"] = reason
        else:
            row["reason"] = row["reason"] or reason
        runtime = row.pop("runtimeModel")
        if row["mode"] != "headless_cli":
            row["model"] = ""
        row["modelSource"] = "runtime" if runtime else "configured" if row["model"] else ""
        row["model"] = runtime or row["model"]
        last_step = row.pop("lastNewStepAt")
        if matrix:
            row["lastStep"] = last_step or row["executionAt"] or row["startedAt"] or row["createdAt"]
        if (row["mode"] == "long_poll" and row["status"] == "active" and row["attemptStatus"] == "started"
                and row["startedAt"] and not row["blocked"] and row["subState"] != "awaiting_human_body"):
            quiet_after[row["jobId"]] = (last_step or row["executionAt"] or row["startedAt"]) + C_QUIET_MS
        group, label = _group(row, as_of)
        row.update(group=group, label=label)
        return row

    # Keep all reads for one page in the same snapshot, including the cursor.
    with board_index.snapshot(store) as (c, owner):
        globally_paused = store.global_paused()
        if matrix or detail:
            if matrix and matrix_keys is not None:
                sql = sql.replace("FROM dispatch_jobs j JOIN rooms",
                    "FROM json_each(?) page CROSS JOIN dispatch_jobs j ON j.job_id=page.value JOIN rooms")
                args.insert(0,json.dumps(matrix_keys))
            rows = c.execute(sql, args).fetchall()
            total = len(rows)
            counts = None
            revision = ""
        else:
            page = board_index.window(store, c, owner, sql, args, _group, globally_paused,
                                      room, agent, archived, permitted, offset, limit, expected)
            if page is None:
                return 409, {"error": "workboard_snapshot_stale"}
            rows, counts, total, revision = page
        members = c.execute(
            "SELECT m.room_id,a.id,a.name FROM room_members m JOIN agents a ON a.id=m.agent_id "
            "ORDER BY a.name,a.id").fetchall() if roster and not detail and not matrix else []

    items = [classify(row) for row in rows]
    order = {"attention": 0, "ongoing": 1, "recent": 2}
    items.sort(key=lambda row: (order[row["group"]], -row["updatedAt"], row["jobId"]))
    if matrix:
        return 200, {"items": items, "asOf": as_of}
    if counts is None:
        counts = {"attention": 0, "ongoing": 0, "recent": 0, "executing": 0}
        for row in items:
            counts[row["group"]] += 1
            counts["executing"] += int(row["label"] in ("执行中", "CLI 已启动"))
        items = items[offset:offset+limit]
    if not matrix:
        _apply_progress(server,items)
    for row in items:
        no_new_step_at = quiet_after.get(row["jobId"], 0)
        if no_new_step_at:
            row["noNewStepAt"] = no_new_step_at
            row["noNewSteps"] = as_of >= no_new_step_at
        if detail:
            with store.lock:
                from agentchat_delivery import explain
                explain(store,row)
                row["review"] = store.collaboration.review_for(row["jobId"])
                if row["review"] and row["review"]["state"]=="accept":
                    row["review"]["checks"] = store.collaboration._associated_checks(row["review"])
                    for point in row["review"].get("annotations", []):
                        if point.get("file") and point.get("drift"):
                            point["eligibleVersions"] = store.collaboration._annotation_versions(row["review"], point)
                row["verification"] = store.collaboration.verification_detail(row["jobId"])
                row["batchId"], row["itemId"] = store.collaboration._round_item(row["jobId"])
                row["decisions"] = store.collaboration.decisions(row["jobId"])
                row["dependencyInput"] = store.collaboration.dependency_input(row["jobId"])
                row["attempts"] = [dict(zip(
                    ("id", "status", "createdAt", "startedAt", "endedAt", "outcome", "reason"), attempt))
                    for attempt in store.conn.execute(
                        "SELECT attempt_id,status,created_at,started_at,completed_at,outcome_type,"
                        "COALESCE(NULLIF(error_code,''),invalidation_reason,'') FROM dispatch_attempts "
                        "WHERE job_id=? ORDER BY created_at DESC,rowid DESC LIMIT 30", (row["jobId"],))]
                for field in ("trigger", "result"):
                    mid = row[field + "MsgId"]
                    msg = store.conn.execute(
                        "SELECT msg_id,seq,author_name,text,ts,human_origin FROM messages WHERE room_id=? AND msg_id=?",
                        (row["roomId"], mid)).fetchone()
                    if msg:
                        row[field] = dict(zip(("id", "seq", "author", "text", "at", "humanOrigin"), msg))
    if detail and not items:
        return 404, {"error": "job_not_found"}
    end = offset + len(items)
    next_cursor = json.dumps([options, as_of, end, revision], ensure_ascii=False) if revision and end < total else ""
    roster = [{"roomId": rid, "id": aid, "name": name} for rid, aid, name in members]
    return 200, {"items": items, "counts": counts, "cursor": next_cursor, "asOf": as_of, "roster": roster}


def _apply_progress(server, items):
    # Never call a live runner while holding the SQLite snapshot.
    progress = {}
    current = [row for row in items if row["status"]=="active" and row["attemptStatus"]=="started"
               and not row["correctionRequired"]]
    for rid in {row["roomId"] for row in current}:
        for step in server.room_live_progress(rid):
            progress[(rid, step["agentId"], step["jobId"], step["attemptId"])] = step
    for row in current:
        step = progress.get((row["roomId"], row["agentId"], row["jobId"], row["attemptId"]))
        if step:
            row.update(step=step["step"], progressAt=step["updatedAt"])
            if row["label"] == "CLI 已启动" and not step["step"].startswith("CLI 已启动"):
                row["label"] = "执行中"


MATRIX_TAGS = ("mine", "error", "quiet", "running", "waiting", "done")


def _matrix_tags(job, in_inbox, stage, at):
    if stage in ("paused", "stopped"):
        return ["error"] + (["mine"] if stage=="paused" else [])
    status = job["status"]
    tags = []
    if in_inbox or job["group"]=="attention":
        tags.append("mine")
    if status in ("failed", "cancelled", "sent_unknown") or job["correctionRequired"] or job["subState"]=="copy_failed":
        tags.append("error")
    if status=="completed" and not tags:
        tags.append("done")
    if status in ("pending","active") and "mine" not in tags:
        if job["blocked"]:
            tags.append("error")
        else:
            tags.append("running")
            if at-job["lastStep"]>=C_QUIET_MS:
                tags.append("quiet")
    return tags


def matrix_snapshot(server, room="", tag="all", offset=0, size=0):
    """Full response for old clients, or a ranked window with exact filter counts."""
    store = server.store
    with board_index.snapshot(store) as (c, owner):
        todo = {}
        for item in store.collaboration.inbox():
            todo.setdefault(item["jobId"], []).append(item["action"] + " " + item.get("question", ""))
        stages = {job: (stage, n, state, reason, item) for job, stage, n, state, reason, item in c.execute("""
            SELECT j.job_id,k.collaboration_kind,json_extract(r.data,'$.round'),
                CASE WHEN json_extract(r.data,'$.current')=j.job_id THEN r.state ELSE '' END,
                json_extract(r.data,'$.reason'),json_extract(r.data,'$.item')
            FROM review_runs r JOIN review_jobs j ON r.root=j.root JOIN dispatch_jobs k ON k.job_id=j.job_id""")}
        waiting = c.execute("""
            SELECT a.room_id,a.agent_id,a.item_id,a.deliverable,a.dependencies,a.batch_id
            FROM collaboration_assignments a JOIN rooms r ON r.id=a.room_id
            WHERE a.job_id='' AND coalesce(r.archived,0)=0""").fetchall()
        serial = c.execute("""
            SELECT p.room_id,s.agent_id,s.step_order,p.total_steps,substr(p.prompt,1,90),
              (SELECT t.job_id FROM pipeline_steps t WHERE t.pipeline_id=p.pipeline_id AND t.job_id!=''
                 ORDER BY t.step_order DESC LIMIT 1)
            FROM pipeline_steps s JOIN room_pipelines p ON p.pipeline_id=s.pipeline_id
            JOIN rooms r ON r.id=p.room_id
            WHERE p.status='running' AND coalesce(r.archived,0)=0 AND coalesce(s.job_id,'')=''""").fetchall()
        roster = {(r, a): dict(roomId=r, agentId=a, roomName=name, agentName=member, mode=mode)
                  for r, a, name, member, mode in c.execute("""
            SELECT r.id,a.id,r.name,coalesce(nullif(m.display_name,''),a.name),m.listen_mode
            FROM room_members m JOIN agents a ON a.id=m.agent_id JOIN rooms r ON r.id=m.room_id
            WHERE coalesce(r.archived,0)=0""") if not room or r==room} if waiting or serial else {}
        at = int(time.time()*1000)
        selected = None
        if size:
            waiting = [a for a in waiting if (a[0],a[1]) in roster]
            serial = [a for a in serial if (a[0],a[1]) in roster]
            selected, span, counts = board_index.matrix_page(
                store,c,owner,room,todo,stages,len(waiting)+len(serial),tag,offset,size,
                at,C_QUIET_MS,_group,_matrix_tags,MATRIX_TAGS)
            serial = serial[max(0,span.start-len(waiting)):max(0,span.stop-len(waiting))]
            waiting = waiting[span]
        _, board = read_jobs(server, room=room, limit=2**31, matrix=True, matrix_keys=selected, snapshot_at=at)
        refs, holds = {}, {}
        if waiting:
            batches = json.dumps(sorted({a[5] for a in waiting}))
            refs = {(b, i): (j, status, stage, current, questions)
                    for b, i, j, status, stage, current, questions in c.execute("""
                SELECT a.batch_id,a.item_id,a.job_id,j.status,r.state,json_extract(r.data,'$.current'),
                  (SELECT json_group_array(target) FROM task_decisions WHERE job_id=a.job_id AND answer='')
                FROM collaboration_assignments a LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id
                LEFT JOIN review_runs r ON r.root=a.job_id
                WHERE a.batch_id IN (SELECT value FROM json_each(?))""", (batches,))}
            holds = {batch:(root,job,state,reason) for batch,root,job,state,reason in c.execute("""
                SELECT batch_id,json_extract(data,'$.root'),json_extract(data,'$.jobId'),json_extract(data,'$.state'),
                       json_extract(data,'$.reason') FROM evidence_rounds
                WHERE batch_id IN (SELECT value FROM json_each(?))
                  AND json_extract(data,'$.state') IN ('review','paused')""",(batches,))}
    _apply_progress(server, board["items"])
    rows = []
    for job in board["items"]:
        jid = job["jobId"]
        stage = stages[jid][2] if jid in stages else None
        tags = _matrix_tags(job,jid in todo,stage,board["asOf"])
        reason = job["reason"] or ""
        if jid in todo or job["group"]=="attention":
            reason = " · ".join(todo.get(jid, [])) or reason
        elif job["status"] in ("pending","active") and job["blocked"]:
            reason = job["blocked"]
        title = job["matrixTitle"]
        if jid in stages:
            kind, n, stage, why, item = stages[jid]
            kind = {"assignment": "执行", "revision": "整改", "review": "审计"}.get(kind, kind or "执行")
            title = f"{item} · {kind} · 流程已整改 {n} 轮"
            if stage:
                reason = why or reason
        info = {k: job[k] for k in ("roomId", "agentId", "roomName", "agentName", "mode", "label", "jobId", "updatedAt")}
        rows.append(dict(info, tags=tags, title=title, progress=job.get("step", ""), reason=reason))
    def add_wait(rid, aid, title, reason, target):
        if (rid, aid) in roster:
            rows.append(dict(roster[rid, aid], tags=["waiting"], label="等待前置",
                             title=title, reason=reason, jobId=target, progress=""))
    for rid, aid, item, name, deps, batch in waiting:
        reasons, target, decision_target = [], "", ""
        for dep in json.loads(deps):
            if batch in holds and holds[batch][0]==dep:
                _, target, state, reason = holds[batch]
                reasons.append(dep+" 等待补证复审" if state=="review" else reason)
                continue
            ref_row = refs.get((batch, dep))
            if not ref_row:
                reasons.append(dep + " 前置记录缺失")
                continue
            job, status, stage, current, questions = ref_row
            if status != "completed":
                reasons.append(dep + " 未交付")
            elif any(not x or x == item for x in json.loads(questions)):
                reasons.append(dep + " 待拍板")
                decision_target = decision_target or job
            elif stage and stage != "archived":
                reasons.append(dep + (" 审计已终止" if stage == "stopped" else " 等待审计与验收"))
            else:
                continue
            target = target or current or job
        add_wait(rid, aid, item + " " + name, " · ".join(reasons) or "请检查成员配置或前置原文", decision_target or target)
    for rid, aid, step, total, prompt, prev in serial:
        add_wait(rid, aid, f"串行 {step}/{total} · {prompt}", "上一棒尚未放行", prev)
    if not size:
        return {"items": rows, "asOf": board["asOf"]}
    items=rows
    items.sort(key=lambda i:next((k for k,t in enumerate(MATRIX_TAGS) if t in i["tags"]),-1))
    return dict(items=items,asOf=board["asOf"],counts=counts,offset=offset,room=room,
                tag=tag,more=offset+len(items)<counts[tag],pageSize=size)

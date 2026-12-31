"""Desktop API handlers. The server authenticates desktop routes before dispatch."""
import agentchat_provider as provider
from agentchat_config import WORKSPACE_OUTPUT_DIRS, ensure_workspace_output_dirs
from agentchat_core import (
    ArtifactError,
    COLLAB_RULE,
    PAGE_SIZE,
    _detect_final_delivery_intent,
    _is_final_delivery_to_human,
    _strip_thought,
    delivery,
    nullcontext,
    parse_mentions,
    re,
    room_mode_info,
    server_notify_refresh,
    time,
)


def get_me(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    ag = self._auth(q, rid=rid or None)
    if not ag:
        return
    touch_rid = rid or ag.get("scopedRoom") or ""
    server.touch(ag["id"], touch_rid)
    role = ""
    roominfo = None
    last_read = 0
    if rid:
        member, role = store.agent_room_role(ag["id"], rid)
        if not member:
            return self._send(403, {"error": "不在该群"})
        roominfo = store.room(rid)
        last_read = store.agent_room_last_read(ag["id"], rid)
        if roominfo:
            roominfo.pop("inviteCode", None)
            roominfo["dirs"] = store.dirs(rid)
    vis_rooms = ([ag["scopedRoom"]] if ag.get("scopedRoom")
                 else store.agent_room_ids(ag["id"]))
    return self._send(200, {
        "id": ag["id"], "name": ag["name"], "role": role,
        "rooms": vis_rooms,
        "tokenKind": ag.get("tokenKind", "room"),
        "lastRead": last_read,
        "members": ([
            {"name": m["name"], "role": m["role"]}
            for m in store.members(rid)
        ] if rid else []),
        "room": roominfo})


def get_rooms(self, server, store, p, q, body):
    ag = self._auth(q)
    if not ag:
        return
    server.touch(ag["id"], ag.get("scopedRoom") or "")
    vis_rids = ([ag["scopedRoom"]] if ag.get("scopedRoom")
                else store.agent_room_ids(ag["id"]))
    out = []
    for rid_ in vis_rids:
        room = store.room(rid_)
        if room:
            member, role = store.agent_room_role(ag["id"],
                                                 rid_)
            if member:
                out.append({"id": room["id"],
                            "name": room["name"],
                            "topic": room["topic"],
                            "role": role})
    return self._send(200, {"rooms": out})


def get_dispatch_attempt(self, server, store, p, q, body):
    rid = (q.get("room", [""])[0] or "").strip()
    att_id = (q.get("attemptId", [""])[0] or "").strip()
    ag = self._auth(q, rid=rid or None)
    if not ag:
        return
    if not rid or not att_id:
        return self._send(400, {"error": "缺少 room 或 attemptId"})
    att = store.dispatch.get_attempt(rid, ag["id"], att_id)
    if not att:
        return self._send(404, {"error": "attempt_not_found"})
    return self._send(200, {"attempt": att})


def get_dispatch_receipt(self, server, store, p, q, body):
    rid = (q.get("room", [""])[0] or "").strip()
    att_id = (q.get("attemptId", [""])[0] or "").strip()
    ag = self._auth(q, rid=rid or None, endpoint="receipt")
    if not ag:
        return
    rid = rid or ag.get("scopedRoom")
    if not rid or not att_id:
        return self._send(400, {"error": "缺少 room 或 attemptId"})
    if not store.dispatch.get_attempt(rid, ag["id"], att_id):
        return self._send(404, {"error": "attempt_not_found"})
    code, resp = store.dispatch.get_completion_receipt(rid, att_id)
    return self._send(code, resp)


def get_wait_mention(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    ag = self._auth(q, rid=rid or None, endpoint="wait_mention")
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, role = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    after = int(q.get("after", ["0"])[0] or 0)
    timeout_s = max(1.0, min(float(q.get("timeout", ["300"])[0] or 300), 600.0))
    proto_ver = int(q.get("protocolVer", ["1"])[0] or 1)
    consumer_id = (q.get("consumerId", [""])[0] or "wait_mention")[:80]
    deadline = time.time() + timeout_s
    aid_p = ag["id"]
    mc0 = store.dispatch.member_config(rid, aid_p) or {}
    init_tver = int(mc0.get("tokenVer") or 1)
    if mc0.get("listenMode") not in ("long_poll", "unconfirmed", ""):
        return self._send(409, {
            "error": "mode_mismatch", "stop": True,
            "notice": "当前成员已切换为 %s 模式，请停止长轮询。" % mc0.get("listenMode")})
    scan_seq = min(max(0, after), store.max_seq(rid))
    server.inc_active_poll(aid_p, rid)
    triggered_msgs = []
    claimed_info = None
    token_rotated = False
    try:
        while True:
            server.seen[(rid, aid_p)] = time.time()
            # 每次唤醒读消息前，强制复核 token_ver 与 listen_mode（覆盖轮换前已挂起请求）
            mc_now = store.dispatch.member_config(rid, aid_p) or {}
            if int(mc_now.get("tokenVer") or 1) != init_tver:
                token_rotated = True
                break
            if mc_now.get("listenMode") not in ("long_poll", "unconfirmed", ""):
                token_rotated = True
                break
            guard_info = store.check_guard(rid, aid_p)
            is_paused = bool(
                guard_info.get("globalPaused")
                or guard_info.get("roomPaused")
                or guard_info.get("paused"))
            ended_now = server.is_room_ended(rid)
            stop_now = server.closing or ended_now
            if stop_now or is_paused:
                break
            if proto_ver >= 2:
                updates = server.updates
                with updates.ingress if updates else nullcontext():
                    cl = (None if updates and updates.exiting else
                          store.dispatch.claim_job(rid, aid_p, "long_poll", consumer_id=consumer_id))
                if cl:
                    claimed_info = cl
                    m_hit = store.messages_after(rid, max(0, cl["job"]["triggerSeq"] - 1), 10)
                    triggered_msgs = [x for x in m_hit if x["id"] == cl["job"]["triggerMsgId"]]
                    if triggered_msgs:
                        if cl.get("collaborationPrompt"):
                            triggered_msgs[0] = {**triggered_msgs[0], "text": cl["collaborationPrompt"]}
                        scan_seq = max(scan_seq, triggered_msgs[-1]["seq"])
                    break
            elif (not (server.updates and server.updates.exiting)
                  and not store.collaboration.discussing(rid)):
                # 分页扫描 after 之后的全部待检消息，游标仅推进至实际检查过的 seq
                while True:
                    cand = store.messages_after(rid, scan_seq, 100)
                    if not cand:
                        break
                    hits = []
                    for m in cand:
                        scan_seq = m["seq"]
                        if (m.get("authorId") != aid_p
                                and m.get("authorType") != "system"
                                and not m.get("simulated")
                                and aid_p in (m.get("mentions") or [])):
                            hits.append(m)
                    if hits:
                        triggered_msgs = hits
                        break
                    if len(cand) < 100:
                        break
                if triggered_msgs:
                    break
            elif store.collaboration.discussing(rid):
                # Legacy listeners skip discussion messages and still advance their cursor.
                scan_seq = store.max_seq(rid)
            left = deadline - time.time()
            if left <= 0:
                break
            with server.cond:
                mc_chk = store.dispatch.member_config(rid, aid_p) or {}
                if int(mc_chk.get("tokenVer") or 1) != init_tver:
                    token_rotated = True
                    break
                g2 = store.check_guard(rid, aid_p)
                p2 = bool(g2.get("globalPaused")
                          or g2.get("roomPaused")
                          or g2.get("paused"))
                if not (server.closing
                        or server.is_room_ended(rid)
                        or p2
                        or (not (server.updates and server.updates.exiting)
                            and store.max_seq(rid) > scan_seq)):
                    server.cond.wait(min(left, 15.0))
    finally:
        server.dec_active_poll(aid_p, rid)

    if token_rotated:
        return self._send(401, {
            "error": "token_rotated", "stop": True,
            "notice": "成员凭据已轮换或监听模式已切换，请立即停止旧轮询！"})

    last = scan_seq
    guard_info = store.check_guard(rid, aid_p)
    is_paused = bool(
        guard_info.get("globalPaused")
        or guard_info.get("roomPaused")
        or guard_info.get("paused"))
    ended_now = server.is_room_ended(rid)
    stop_now = server.closing or ended_now
    stop_notice = ("AgentChat 服务正在关闭，请立即停止监听！"
                   if server.closing else
                   "本轮对话已由人类结束，请立即停止监听！"
                   if ended_now else
                   (guard_info.get("reason") or "你已被人类暂停，请勿执行任务或发言。")
                   if is_paused else "")
    if triggered_msgs:
        store.touch_last_read(aid_p, rid, last)
        recent = [
            m for m in store.messages_after(rid, max(0, last - 15), 20)
            if m["seq"] <= last
        ]
    else:
        recent = []
    rm_obj = dict(store.room(rid) or {})
    rm_obj.pop("inviteCode", None)
    m_info = room_mode_info(rm_obj)
    active_tasks = [
        {"id": t["id"], "text": t["text"],
         "assignee": t.get("assignee", ""),
         "status": t.get("status", "todo")}
        for t in store.tasks(rid) if not t["done"]][:10]
    from agentchat_lead_patrol import room_member_statuses
    status_snap = room_member_statuses(server, store, rid)
    roster = status_snap["members"]
    with store.lock:
        is_lead_me = store.dispatch.is_lead_in_tx(rid, aid_p)
    sealed_job = False
    assembled_ctx = None
    if claimed_info:
        with store.lock:
            if store.collaboration.sealed(claimed_info["job"]["jobId"]):
                sealed_job = True
                recent, active_tasks, roster = [], [], []
                rm_obj = {"id": rid, "name": rm_obj.get("name", ""), "dirs": []}
        import agentchat_memory as _mem_mod
        with store.write_transaction():
            assembled_ctx = _mem_mod.assemble_for_dispatch_in_tx(
                store, rid, aid_p, claimed_info["job"]["jobId"], claimed_info["attemptId"], surface="wait_mention",
            )
    fd_info = server.get_final_delivery(rid)
    return self._send(200, {
        "triggered": bool(triggered_msgs),
        "triggerMessages": _strip_thought(triggered_msgs),
        "messages": _strip_thought(recent),
        "lastSeq": last,
        **({
            "jobId": claimed_info["job"]["jobId"],
            "attemptId": claimed_info["attemptId"],
            "leaseSec": claimed_info["leaseSec"],
            "memberConfigVer": claimed_info["memberConfigVer"],
            "pipelineInput": claimed_info.get("pipelineInput"),
            "preferences": claimed_info["preferences"],
            "sealed": claimed_info["sealed"],
            "collaborationKind": claimed_info.get("collaborationKind"),
            "collaborationPrompt": claimed_info.get("collaborationPrompt"),
            "memoryContext": (assembled_ctx or {}).get("memoryContext", ""),
            "assembledContext": assembled_ctx,
        } if claimed_info else {}),
        "role": role,
        "isLead": is_lead_me,
        "room": rm_obj,
        "members": roster,
        "modePrompt": "" if sealed_job else (m_info["prompt"] if m_info else ""),
        "collabRule": COLLAB_RULE,
        "dirs": [] if sealed_job else [
            (ensure_workspace_output_dirs(d["path"]), d)[1]
            for d in store.dirs(rid)
        ],
        "outputDirs": {} if sealed_job else WORKSPACE_OUTPUT_DIRS,
        "tasks": active_tasks,
        "checkpoint": {"seq": 0, "summary": ""} if sealed_job else store.get_checkpoint(rid),
        "guard": guard_info,
        "paused": is_paused,
        "stop": stop_now,
        "sessionEnded": ended_now,
        "awaitingHuman": bool(fd_info),
        "notice": (stop_notice or (
            "核心牵头角色（%s）已向 @我 交付最终结论，当前等待人类拍板。请保持静默，严禁附和或追加新观点！" % fd_info["by"]
            if fd_info else "")),
        "hint": ("" if (triggered_msgs or stop_now or is_paused)
                 else "暂无 @ 你的新消息，请用 after=%d 继续调用 /api/wait_mention 保持监听。" % last),
    })


def get_messages(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    ag = self._auth(q, rid=rid or None, endpoint="get_messages")
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, role = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    with store.lock:
        if store.collaboration.sealed_member(rid, ag["id"]):
            return self._send(200, {
                "messages": [], "lastSeq": 0, "hasMore": False,
                "dirs": [], "tasks": [], "members": [],
                "checkpoint": {"seq": 0, "summary": ""},
                "sealed": True,
                "notice": "独立核对交齐前隔离群聊上下文，请仅依据共同摘录独立提交。",
            })
    server.touch(ag["id"], rid)
    after = int(q.get("after", ["0"])[0] or 0)
    wait = min(float(q.get("wait", ["0"])[0] or 0), 50)
    before = q.get("before", [""])[0]
    seqs_param = (q.get("seqs", [""])[0] or "").strip()
    limit = min(int(q.get("limit", ["0"])[0] or 0), 500)
    if wait > 0:
        aid_p = ag["id"]
        mc0_m = store.dispatch.member_config(rid, aid_p) or {}
        init_tver_m = int(mc0_m.get("tokenVer") or 1)
        server.inc_active_poll(aid_p, rid)
        try:
            server.wait_for_change(rid, after, wait, queue_epoch=q.get("queueEpoch",[""])[0])
        finally:
            server.dec_active_poll(aid_p, rid)
        mc1_m = store.dispatch.member_config(rid, aid_p) or {}
        if int(mc1_m.get("tokenVer") or 1) != init_tver_m:
            return self._send(401, {
                "error": "token_rotated", "stop": True,
                "notice": "成员凭据已轮换或模式已切换，请立即停止旧读取！"})
    total_before = 0
    earliest_seq = 0
    if seqs_param:
        from agentchat_delivery import selection_numbers
        try:
            req_seqs = selection_numbers(seqs_param)
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        if req_seqs:
            with store.lock:
                ph = ",".join("?" for _ in req_seqs)
                rows = store.conn.execute(
                    "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                    "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),'',human_origin "
                    f"FROM messages WHERE room_id=? AND seq IN ({ph}) ORDER BY seq ASC",
                    [rid] + req_seqs).fetchall()
            msgs = [store._row2msg(r) for r in rows]
        else:
            msgs = []
    elif before:  # 取某条消息之前的上下文（bridge 拼 prompt 用）
        msgs = store.messages_before(
            rid, int(before), limit or 20)
        if msgs:
            with store.lock:
                r_tb = store.conn.execute(
                    "SELECT COUNT(*), COALESCE(MIN(seq),0) FROM messages WHERE room_id=? AND seq<?",
                    (rid, msgs[0]["seq"])).fetchone()
            total_before = int(r_tb[0] or 0) if r_tb else 0
            earliest_seq = int(r_tb[1] or 0) if r_tb else 0
    else:
        msgs = store.messages_after(
            rid, after, limit or PAGE_SIZE)
    last = (msgs[-1]["seq"]
            if (not before and msgs and len(msgs) == (limit or PAGE_SIZE))
            else store.max_seq(rid))
    guard_info = store.check_guard(rid, ag["id"])
    is_paused = bool(
        guard_info.get("globalPaused")
        or guard_info.get("roomPaused")
        or guard_info.get("paused"))
    ended_now = server.is_room_ended(rid)
    if is_paused:
        # 已被人类暂停：不再下发新消息，也不推进已读游标
        msgs = []
        last = min(max(0, after), store.max_seq(rid))
    elif after > 0 and msgs:  # 仅增量拉取推进已读
        store.touch_last_read(ag["id"], rid, msgs[-1]["seq"])
    # 携带最新房间信息（含目录列表）、未完成任务与预算熔断状态
    active_tasks = [
        {"id": t["id"], "text": t["text"],
         "assignee": t.get("assignee", ""),
         "status": t.get("status", "todo")}
        for t in store.tasks(rid) if not t["done"]][:10]
    rm_obj = dict(store.room(rid) or {})
    rm_obj.pop("inviteCode", None)
    m_info = room_mode_info(rm_obj)
    stop_now = server.closing or ended_now
    stop_notice = ("AgentChat 服务正在关闭，请立即停止轮询！"
                   if server.closing else
                   "本轮对话已由人类结束，请立即停止轮询，不要再调用 /api/messages！"
                   if ended_now else
                   (guard_info.get("reason") or "你已被人类暂停，请勿执行任务或发言。")
                   if is_paused else "")
    from agentchat_lead_patrol import room_member_statuses
    roster = room_member_statuses(server, store, rid)["members"]
    with store.lock:
        is_lead_me = store.dispatch.is_lead_in_tx(rid, ag["id"])
    return self._send(200, {
        "messages": _strip_thought(msgs), "lastSeq": last,
        "totalBefore": total_before, "earliestSeq": earliest_seq,
        "role": role,
        "isLead": is_lead_me,
        "room": rm_obj,
        "members": roster,
        "modePrompt": m_info["prompt"] if m_info else "",
        "collabRule": COLLAB_RULE,
        "dirs": [
            (ensure_workspace_output_dirs(d["path"]), d)[1]
            for d in store.dirs(rid)
        ],
        "outputDirs": WORKSPACE_OUTPUT_DIRS,
        "tasks": active_tasks,
        "checkpoint": store.get_checkpoint(rid),
        "guard": guard_info,
        "paused": is_paused,
        "stop": stop_now,
        "sessionEnded": ended_now,
        "notice": stop_notice})


def get_room_status(self, server, store, p, q, body):
    """Agent 只读实时成员在岗与任务卡单巡检接口（供牵头人发布任务前核对角色状态或排查未响应）。"""
    rid = q.get("room", [""])[0]
    ag = self._auth(q, rid=rid or None)
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, _ = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    with store.lock:
        if store.collaboration.sealed_member(rid, ag["id"]):
            return self._send(200, {"roomId": rid, "members": [], "unresponsive": [], "sealed": True})
    server.touch(ag["id"], rid)
    from agentchat_lead_patrol import room_member_statuses
    snap = room_member_statuses(server, store, rid)
    unresponsive = [
        m for m in snap["members"]
        if not m["ready"] or m["pendingCount"] > 0 or m["unknownCount"] > 0
    ]
    return self._send(200, {**snap, "unresponsive": unresponsive})


def get_bridge_guard(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    ag = self._auth(q, rid=rid or None)
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, _ = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    guard = store.check_guard(rid, ag["id"])
    config = store.dispatch.member_config(rid, ag["id"]) or {}
    limit = server.security.policy["cliLimit"]
    guard.update(cliAllowEdit=limit != "read" and bool(config.get("cliAllowEdit")),
                 cliAllowExec=limit == "member" and bool(config.get("cliAllowExec")),
                 cliLimit=limit)
    return self._send(200, guard)


def post_pair(self, server, store, p, q, body):
    if server.security.policy["pairingClosed"]:
        server.security.note("agent", "pair_blocked")
        return self._send(403, {"error": "已关闭邀请码入群，请联系电脑端直接邀请"})
    if not server.security.allow_pair():
        return self._send(429, {"error": "配对请求较多，请稍后再试"})
    if any(not isinstance(body.get(k, ""), str) for k in ("code","name","role","claimToken")):
        return self._send(400, {"error": "配对参数无效"})
    code = (body.get("code") or "").strip().upper()
    name = (body.get("name") or "").strip()
    role = (body.get("role") or "").strip()
    claim_tok = (body.get("claimToken") or "").strip()
    if not code or not name or len(code)>100 or len(name)>120 or len(role)>1024 or len(claim_tok)>512:
        return self._send(400, {"error": "邀请码、名称、角色或身份信息无效"})
    rid = store.room_id_by_code(code)
    if not rid:
        return self._send(404, {"error": "邀请码无效"})
    try:
        ag, _created, member_new = store.upsert_agent(
            name, role, rid, claim_token=claim_tok or None,
            from_pair=True)
    except PermissionError as e:
        return self._send(401, {"error": str(e)})
    except ValueError as e:
        return self._send(409, {"error": str(e)})
    server.touch(ag["id"], rid)
    if member_new:
        store.add_system_message(rid, "%s 加入了群聊" % name)
        server_notify_refresh(server, rid)
    pair_token = store.agent_token(ag["id"], rid)
    if not pair_token:
        return self._send(403, {"error": "本成员仅接受人工转交"})
    server.security.note("agent", "joined")
    public_room = dict(store.room(rid))
    public_room.pop("inviteCode", None)
    return self._send(200, {
        "agentId": ag["id"], "token": pair_token,
        "room": public_room, "role": role,
        "hint": "用 Authorization: Bearer 请求头传递凭据。轮询 GET /api/wait_mention?room=%s" % rid})


def post_token_rotate(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    ag = self._auth_token(body.get("token", ""), rid=rid or None, endpoint="token_rotate")
    if not ag:
        return
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, _ = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    new_tok = store.rotate_member_token(rid, ag["id"])
    return self._send(200, {
        "ok": True, "agentId": ag["id"],
        "room": rid, "token": new_tok,
        "tokenKind": "room"})


def post_dispatch_report(self, server, store, p, q, body):
    rid = body.get("room","")
    ag = self._auth_token(body.get("token",""),rid=rid)
    if not ag:
        return
    ok = delivery.receipt(store,rid,ag["id"],body)
    return self._send(200 if ok else 409,{"ok":ok})


def _current_consumer(server, rid, aid, consumer_id):
    # Managed workers may have an HTTP request queued when a manual stop returns.
    # This is a liveness check after authentication, never an authorization source.
    if not consumer_id.startswith("managed_bridge_"):
        return True
    return server.runner.current_consumer(rid, aid, consumer_id)


def post_dispatch_claim(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, _ = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    mode = (body.get("mode") or "headless_cli").strip()
    consumer_id = (body.get("consumerId") or "").strip()
    lease_sec = int(body.get("leaseSec") or 45)
    # Read before claim, so a resume between an empty claim and the next
    # long poll cannot be missed. This is a wake hint, never launch authority.
    hint = {"queueEpoch": str(server.queue_epoch(rid))} if mode == "headless_cli" else {}
    with store.lock:
        cl = (store.dispatch.claim_job(rid, ag["id"], mode, consumer_id=consumer_id, lease_sec=lease_sec)
              if _current_consumer(server, rid, ag["id"], consumer_id) else None)
        if not cl and hint:
            row=store.conn.execute("""SELECT h.until_at FROM provider_holds h
                JOIN room_members m ON m.room_id=h.room_id AND m.agent_id=h.agent_id
                WHERE h.room_id=? AND h.agent_id=? AND h.member_ver=m.member_config_ver
                AND h.until_at>?""",(rid,ag["id"],int(time.time()*1000))).fetchone()
            if row:
                hint["wakeAt"] = row[0]
    # The bridge only prepares inputs from /start, after lease and budget validation.
    if cl and not consumer_id.startswith("managed_bridge_") and body.get("bridgeInput") is not True:
        import agentchat_memory as _mem_mod
        with store.write_transaction():
            asm = _mem_mod.assemble_for_dispatch_in_tx(
                store, rid, ag["id"], cl["job"]["jobId"], cl["attemptId"], surface="dispatch_claim",
            )
        cl = {**cl, "memoryContext": asm.get("memoryContext", ""), "assembledContext": asm}
    return self._send(200, {"claimed": bool(cl), **(cl or hint)})


def post_dispatch_start(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    consumer_id = (body.get("consumerId") or "").strip()
    with store.lock:
        if _current_consumer(server, rid, ag["id"], consumer_id):
            code, resp = store.dispatch.start_attempt(
                rid, ag["id"], job_id, att_id, consumer_id=consumer_id, input_refs=body.get("inputRefs"))
        else:
            code, resp = 409, {"error": "托管进程已停止，请重新启动"}
        if code == 200:
            import agentchat_memory as _mem_mod
            bridge = consumer_id.startswith("managed_bridge_") or body.get("bridgeInput") is True
            with store.write_transaction():
                asm = _mem_mod.assemble_for_dispatch_in_tx(
                    store, rid, ag["id"], job_id, att_id, surface="dispatch_start", bridge=bridge,
                )
            memory = asm.get("memoryContext", "")
            if bridge:
                asm.pop("memoryContext", None)
                asm["inputChars"] = len(memory)
            resp = {**resp, "memoryContext": memory, "assembledContext": asm}
    return self._send(code, resp)


def post_dispatch_complete(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    outcome = (body.get("outcome") or "pass").strip().lower()
    txt_c = (body.get("text") or "").strip()
    ag = self._auth_token(
        body.get("token", ""), rid=rid or None,
        job_id=job_id, attempt_id=att_id,
        endpoint="dispatch_complete", outcome_type=outcome, text=txt_c)
    if not ag:
        return
    code, resp = store.dispatch.complete_attempt(
        rid, ag["id"], ag["name"], job_id, att_id,
        outcome_type=outcome, text=txt_c,
        is_final_fn=_is_final_delivery_to_human,
        parse_mentions_fn=parse_mentions)
    if code == 200 or resp.get("decisionError"):
        server.notify_new_message(rid)
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_dispatch_fail(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    code, resp = store.dispatch.fail_attempt(
        rid, ag["id"], (body.get("jobId") or "").strip(),
        (body.get("attemptId") or "").strip(),
        error_code=(body.get("errorCode") or "launch_failed"),
        release_budget=bool(body.get("releaseBudget", True)),
        receipt_body=body.get("receipt") if isinstance(body.get("receipt"), dict) else None)
    if code == 200:
        err_code = (body.get("errorCode") or "").strip()
        tseq = resp.get("triggerSeq") or body.get("triggerSeq")
        seq_s = (" #%s" % tseq) if tseq else ""
        dur_s = body.get("durationSec")
        dur_tag = ("，耗时 %.1fs" % float(dur_s)) if dur_s else ""
        tip = ""
        if err_code in provider.CAUSES:
            tip = provider.notice(err_code, ag["name"], seq_s, body.get("receipt"))
            tip += provider.hold_notice(resp.get("providerHold"))
        elif err_code in ("context_memory_conflict", "context_memory_unverified"):
            action = ("记忆口径有冲突，请在「项目记忆」确认保留的版本后重试"
                      if err_code == "context_memory_conflict" else "本次记忆范围未能核实，请检查项目记忆后重试")
            tip = "⚠ %s%s 未启动。%s。未调用模型。" % (ag["name"], seq_s, action)
        elif err_code in ("context_missing_reference","context_required_over_budget"):
            action = ("有指定消息未取全或已撤回，请重新选择依据" if err_code=="context_missing_reference"
                      else "必带材料超出输入预算，请提高预算或减少本次依据")
            tip = "⚠ %s%s 未启动。%s。未调用模型。"%(ag["name"],seq_s,action)
        elif err_code == "blocked_hop":
            tip = ("⚠ %s 未响应%s：触发防循环跳数上限（可点顶栏成员头像调高「接力上限」，或由您直接发消息重置）"
                   % (ag["name"], seq_s))
        elif err_code == "blocked_cooldown":
            tip = ("⚠ %s 未响应%s：触发 Agent 间冷却保护（可点顶栏成员头像调小「触发冷却」）"
                   % (ag["name"], seq_s))
        elif err_code == "invalid_model":
            tip = ("⚠ %s 执行%s 失败（所选模型被客户端拒绝%s）：已拦截不发帖，请点顶栏成员头像切换有效模型后重新派发。"
                   % (ag["name"], seq_s, dur_tag))
        elif err_code == "cli_stream_error":
            tip = ("⚠ %s 执行%s 失败（客户端流式执行报错%s）：已拦截不发帖，请核对网络/模型或打开「总览」查看详情后重试。"
                   % (ag["name"], seq_s, dur_tag))
        elif err_code == "job_attach_failed":
            tip = ("⚠ %s 执行%s 启动失败：客户端进程未能拉起，请检查成员配置中的 CLI 命令路径。"
                   % (ag["name"], seq_s))
        if tip:
            store.append_message(
                rid, "system", "sys", "系统", tip, create_jobs=False)
            server.notify_new_message(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_dispatch_unknown(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    reason = (body.get("reason") or "runtime_error").strip()
    code, resp = store.dispatch.mark_attempt_unknown(
        rid, ag["id"], (body.get("jobId") or "").strip(),
        (body.get("attemptId") or "").strip(),
        reason=reason,
        receipt_body=body.get("receipt") if isinstance(body.get("receipt"), dict) else None)
    if code == 200 and not resp.get("idempotent"):
        tseq = resp.get("triggerSeq") or body.get("triggerSeq")
        seq_s = (" #%s" % tseq) if tseq else ""
        dur_s = body.get("durationSec")
        dur_tag = ("，已运行 %.0fs" % float(dur_s)) if dur_s else ""
        last_step = str(body.get("lastStep") or "").strip()[:100]
        step_tag = ("；最后进度：%s" % last_step) if last_step else ""
        prompt_chars = int(body.get("promptChars") or 0)
        ctx_tag = ("（本次上下文 %.1f 万字，建议先点「截断」再重试）" % (prompt_chars / 10000.0)) if prompt_chars >= 80000 else ""
        tip = ""
        if reason in provider.CAUSES:
            tip = provider.notice(reason, ag["name"], seq_s, body.get("receipt"), unknown=True)
            tip += provider.hold_notice(resp.get("providerHold"))
        elif reason == "cli_idle_timeout":
            tip = ("⏱ %s 处理%s 因长时间无输出超时中止（疑似卡死%s%s）。请点顶栏黄条或「总览」选择重新派发%s。"
                   % (ag["name"], seq_s, dur_tag, step_tag, ctx_tag))
        elif reason == "cli_timeout":
            tip = ("⏱ %s 处理%s 达到总时长上限被安全中止（%s%s）。请点顶栏黄条或「总览」选择重新派发%s。"
                   % (ag["name"], seq_s, dur_tag.lstrip("，") or "已超时", step_tag, ctx_tag))
        elif reason == "cli_permission_denied":
            tip = ("⚠ %s 处理%s 被客户端权限拦截%s：请在成员配置开启文件编辑/命令授权后重新派发。"
                   % (ag["name"], seq_s, dur_tag))
        elif reason.startswith("cli_exit_") or reason == "cli_exception":
            tip = ("⚠ %s 处理%s 异常退出（%s%s）：已转入待核实，请点顶栏黄条或「总览」查看详情后重试。"
                   % (ag["name"], seq_s, reason, dur_tag))
        elif reason == "direct_mention_no_reply":
            tip = ("⚠ %s 处理%s 未返回有效正文：已保留任务供核实，请在顶栏黄条或「总览」选择重新派发。"
                   % (ag["name"], seq_s))
        if tip:
            store.append_message(
                rid, "system", "sys", "系统", tip, create_jobs=False)
            server.notify_new_message(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_messages(self, server, store, p, q, body):
    rid = body.get("room", "")
    text = (body.get("text") or "").strip()
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    ag = self._auth_token(
        body.get("token", ""), rid=rid or None,
        job_id=job_id, attempt_id=att_id,
        endpoint="post_message", outcome_type="reply", text=text)
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, role = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    if not text:
        return self._send(400, {"error": "空文本"})
    thought_payload = body.get("thought")
    auto_thought = server.pop_progress_as_thought(rid, ag["id"], job_id=job_id, attempt_id=att_id)
    if auto_thought:
        if not thought_payload:
            thought_payload = auto_thought
        elif isinstance(thought_payload, str) and thought_payload.strip():
            merged_txt = thought_payload.strip()
            if auto_thought.get("text") and auto_thought["text"] not in merged_txt:
                merged_txt = auto_thought["text"] + "\n\n---\n" + merged_txt
            thought_payload = {
                "summary": auto_thought.get("summary") or merged_txt.splitlines()[0][:120],
                "steps": auto_thought.get("steps") or [],
                "text": merged_txt[-50000:],
                "durationSec": auto_thought.get("durationSec", 0),
            }
        elif isinstance(thought_payload, dict):
            merged = dict(thought_payload)
            if not merged.get("steps") and auto_thought.get("steps"):
                merged["steps"] = auto_thought["steps"]
            if not merged.get("text") and auto_thought.get("text"):
                merged["text"] = auto_thought["text"]
            if not merged.get("durationSec") and auto_thought.get("durationSec"):
                merged["durationSec"] = auto_thought["durationSec"]
            thought_payload = merged
    # v5 任务回帖契约：携带 jobId + attemptId 走单事务鉴权、幂等与接力结单
    if job_id or att_id:
        code, resp = store.dispatch.complete_attempt(
            rid, ag["id"], ag["name"], job_id, att_id,
            outcome_type="reply", text=text,
            reply_to=body.get("replyTo"), hop=body.get("hop"),
            thought=thought_payload,
            explicit_final=bool(body.get("finalDelivery")),
            is_final_fn=_is_final_delivery_to_human,
            parse_mentions_fn=parse_mentions,
            remaining_policy=body.get("remainingTasksPolicy", ""),
            detect_intent_fn=_detect_final_delivery_intent)
        if code == 200 or resp.get("decisionError"):
            candidates = body.get("artifacts")
            posted = resp.get("message")
            with store.lock:
                if store.collaboration.sealed(job_id):
                    candidates = []
            if isinstance(candidates, list) and posted and resp.get("outcome") == "reply":
                results = []
                for candidate in candidates[:20]:
                    if not isinstance(candidate, dict):
                        results.append({"error": "成果需提供 dirId 和 path"})
                        continue
                    try:
                        results.append(store.artifacts.register(
                            rid, candidate, origin="agent", agent=ag["id"],
                            job=job_id, attempt=att_id, message=posted["id"]))
                    except (ArtifactError, OSError) as exc:
                        results.append({"error": str(exc) if isinstance(exc, ArtifactError)
                                        else "成果登记失败"})
                resp["artifacts"] = results
            if resp.get("drainFinished"):
                with server.cond:
                    server.cond.notify_all()
            server.notify_new_message(rid)
            server.notify_push_pending(rid)
            server_notify_refresh(server, rid)
        return self._send(code, resp)
    # 兼容旧无 jobId 客户端的独立发言（绝不关闭任何 dispatch_job，绝不推进接力，绝不误锁全群）
    if server.is_room_ended(rid):
        return self._send(423, {
            "error": "本轮对话已由人类结束，请立即停止发言与轮询",
            "stop": True, "sessionEnded": True})
    gchk = store.check_guard(rid, ag["id"])
    if gchk.get("globalPaused") or gchk.get("roomPaused") or gchk.get("paused"):
        return self._send(423, {
            "error": gchk.get("reason") or "你已被人类暂停，禁止发言与执行任务"})
    fd_active = server.get_final_delivery(rid)
    if fd_active:
        return self._send(409, {
            "error": "最终结论已由「%s」向 @我 交付，当前等待人类拍板；其他角色禁止跟帖附和或追加新观点，请保持静默等待人类新指令。" % (fd_active.get("by") or "牵头角色"),
            "awaitingHuman": True,
            "finalDelivery": fd_active})
    # v5 独立发言（无 jobId）严禁设置终稿锁、严禁关闭任务、严禁推进接力
    with store.lock:
        if store.collaboration.discussing(rid):
            return self._send(409, {"error": "discussion_requires_lead_delivery"})
        if store.collaboration.sealed_member(rid, ag["id"]):
            return self._send(409, {"error": "独立核对须通过原任务提交，交齐后公开"})
        mem = parse_mentions(text, store.members(rid))
        from agentchat_compose import ComposeError
        try:
            msg = store.append_message(rid, "agent", ag["id"], ag["name"], text,
                                       body.get("replyTo"), mem, hop=body.get("hop"),
                                       thought=thought_payload, client_request_id=body.get("clientRequestId"),
                                       create_jobs=True)
        except ComposeError as exc:
            return self._send(exc.status, {"error":str(exc),"code":exc.code})
    if not msg.get("_dedup"):
        server.notify_new_message(rid)
    return self._send(200, {"message": msg, "finalDelivery": False})


def post_progress(self, server, store, p, q, body):
    rid = (body.get("room") or "").strip()
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    ag = self._auth_token(
        body.get("token", ""), rid=rid or None,
        job_id=job_id, attempt_id=att_id, endpoint="progress")
    if not ag:
        return
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, role = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    with store.lock:
        if store.collaboration.sealed_member(rid, ag["id"]):
            body = dict(body, step="独立核对中", thought="", steps=[], phase="thinking")
    if att_id:
        status = str(body.get("status") or "working").strip().lower()
        vcode, vres = store.dispatch.validate_progress_attempt(
            rid, ag["id"], job_id, att_id,
            step=body.get("step") if status not in ("clear", "done", "idle") else "",
            model=body.get("runtimeModel"))
        if vcode != 200:
            return self._send(vcode, vres)
        if not job_id and isinstance(vres, str):
            job_id = vres
        if body.get("runtimeModel") and not any(k in body for k in ("step", "thought", "status")):
            return self._send(200, {"ok": True})
    server.touch(ag["id"], rid)
    server.update_progress(
        rid, ag["id"], ag["name"], role=role,
        step=body.get("step", ""),
        thought=body.get("thought", ""),
        status=(body.get("status") or "working").strip().lower(),
        phase=(body.get("phase") or "thinking").strip().lower(),
        steps=body.get("steps"),
        append=bool(body.get("append")),
        job_id=job_id,
        attempt_id=att_id,
    )
    return self._send(200, {"ok": True})


def post_bridge_status(self, server, store, p, q, body):
    rid = body.get("room", "")
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    if store.room(rid):
        member, _ = store.agent_room_role(ag["id"], rid)
        if not member:
            return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    server.bridge_status[(rid or "", ag["id"])] = {
        "room": rid,
        "queued": max(0, int(body.get("queued") or 0)),
        "busy": bool(body.get("busy")),
        "mode": (body.get("mode") or "")[:40],
        "pid": body.get("pid"),
        "runtimeModel": str(body.get("runtimeModel") or "")[:120],
        "at": time.time()}
    return self._send(200, {"ok": True})


def post_bridge_usage(self, server, store, p, q, body):
    rid = body.get("room", "")
    ag = self._auth_token(body.get("token", ""), rid=rid or None)
    if not ag:
        return
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    member, _ = store.agent_room_role(ag["id"], rid)
    if not member:
        return self._send(403, {"error": "不在该群"})
    server.touch(ag["id"], rid)
    try:
        est = store.record_usage(
            rid, ag["id"], msg_seq=body.get("seq", 0),
            prompt_chars=body.get("promptChars", 0), reply_chars=body.get("replyChars", 0),
            duration_ms=body.get("durationMs", 0), status=body.get("status", "ok"),
            job=str(body.get("jobId") or ""), attempt=str(body.get("attemptId") or ""),
            counters=body.get("reportedUsage"))
    except (TypeError, ValueError, OverflowError):
        return self._send(400, {"error":"用量回执与原任务不符"})
    g = store.check_guard(rid, ag["id"])
    # v5: /api/bridge/usage 仅作统计，PASS 接力推进统一走 POST /api/dispatch/complete
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "estTokens": est,
                            "guard": g})


GET = {
    '/api/me': get_me,
    '/api/rooms': get_rooms,
    '/api/dispatch/attempt': get_dispatch_attempt,
    '/api/dispatch/receipt': get_dispatch_receipt,
    '/api/wait_mention': get_wait_mention,
    '/api/messages': get_messages,
    '/api/room_status': get_room_status,
    '/api/bridge/guard': get_bridge_guard,
}
GET_PREFIX = {
}
POST = {
    '/api/pair': post_pair,
    '/api/token/rotate': post_token_rotate,
    '/api/dispatch/report': post_dispatch_report,
    '/api/dispatch/claim': post_dispatch_claim,
    '/api/dispatch/start': post_dispatch_start,
    '/api/dispatch/complete': post_dispatch_complete,
    '/api/dispatch/fail': post_dispatch_fail,
    '/api/dispatch/unknown': post_dispatch_unknown,
    '/api/messages': post_messages,
    '/api/progress': post_progress,
    '/api/bridge/status': post_bridge_status,
    '/api/bridge/usage': post_bridge_usage,
}
POST_PREFIX = {
}

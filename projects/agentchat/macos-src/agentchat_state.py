"""Desktop API handlers. The server authenticates desktop routes before dispatch."""
import time
from agentchat_core import (
    ORG_TEMPLATES,
    PAGE_SIZE,
    ROLE_CATEGORIES,
    ROOM_MODES,
    delivery,
    now_ms,
    pending_mentions,
)


def get_bootstrap(self, server, store, p, q, body):
    return self._send(200, dict(roleCategories=ROLE_CATEGORIES, orgTemplates=ORG_TEMPLATES,
                                bridgePresets=getattr(server, 'presets', []), roomModes=ROOM_MODES))


def _runtime_fast_key(server, store, rid):
    """Build a cheap, exact invalidation key for idle /api/human/delta fast-path."""
    with store.lock:
        data_ver = store.conn.execute("PRAGMA data_version").fetchone()[0]
    with server.cond:
        polls = tuple(sorted(server.active_polls.items()))
        prog = tuple(sorted(
            (k, v.get("updatedAt"), len(v.get("steps") or ()), v.get("phase"))
            for k, v in server.live_progress.items() if k[0] == rid
        ))
        fd = server.final_deliveries.get(rid)
        fd_sig = (fd.get("seq"), fd.get("by")) if fd else None
    bridge_sig = tuple(sorted(
        (k, v.get("at"), v.get("busy"), v.get("queued"), v.get("pid"), v.get("runtimeModel"))
        for k, v in list(server.bridge_status.items()) if k[0] == rid
    ))
    runner_sig = None
    if server.runner is not None:
        procs = getattr(server.runner, "procs", None)
        if isinstance(procs, dict):
            runner_sig = tuple(sorted(
                (k, bool(v.get("proc") and v["proc"].poll() is None), v.get("pid"), v.get("stopping"))
                for k, v in list(procs.items())
            ))
    has_live_timers = bool(prog or polls or bridge_sig or any(k[0] == rid for k in list(server.seen.keys())))
    time_bucket = int(time.time() // 2) if has_live_timers else int(time.time() // 30)
    return (
        store.write_rev,
        data_ver,
        server.probes.version,
        bool(server.closing),
        len(server.ended_rooms),
        rid in server.ended_rooms,
        len(server.model_checks),
        polls,
        prog,
        fd_sig,
        bridge_sig,
        runner_sig,
        time_bucket,
    )


def get_state(self, server, store, p, q, body):
    compact = p == "/api/human/delta"
    rid = q.get("room", [""])[0]
    before = q.get("before", [""])[0]
    cursor = q.get("cursor", [""])[0] if (compact and not before) else ""
    fast_key = None
    if compact:
        local_agents, monitor = server.probes.request()
        if not before:
            fast_key = _runtime_fast_key(server, store, rid)
            if cursor:
                hit = server.snapshots.unchanged((rid, before), cursor, fast_key)
                if hit is not None:
                    return self._send(200, hit)
    rooms = store.rooms()
    agents = store.agents()
    msgs, last = [], 0
    members = []
    if rid and store.room(rid):
        last = store.max_seq(rid)
        if before:
            msgs = store.messages_before(
                rid, int(before), PAGE_SIZE)
        else:
            msgs = store.messages_after(
                rid, max(0, last - PAGE_SIZE), PAGE_SIZE)
        if msgs:
            rmap = delivery.get_message_routing_map(store, rid, [m["id"] for m in msgs])
            for m in msgs:
                if m["id"] in rmap:
                    m["routing"] = rmap[m["id"]]
        from agentchat_integrations import probe_agent_liveness
        members = store.members(rid)
        for m in members:
            m["bridge"] = server.bridge_stat(m["id"], rid)
            m["pollActive"] = bool(server.get_active_polls(m["id"], rid))
            m["lastSeenSec"] = server.last_seen_sec(m["id"], rid)
            lv = server.probes.lookup(rid, m) if compact else probe_agent_liveness(
                m["id"], rid, server, store, m.get("clientType", ""))
            m["liveness"] = lv
            m["online"] = lv["state"] in ("online", "working")
    pending = pending_mentions(store, rid, members, now_ms()-120000)
    roominfo = store.room(rid) if rid and store.room(rid) \
        else None
    dirs_map = store.rooms_with_dirs()
    msg_cnt, task_tot, task_undone, mem_ids = store.room_stats_map()
    gp = store.global_paused()
    inbox = store.collaboration.inbox()
    activity = delivery.activity(server,inbox)
    for r in rooms:
        rid_i = r["id"]
        r["dirs"] = dirs_map.get(rid_i, [])
        r["statusInfo"] = server.compute_room_status(
            r, gp, msg_cnt.get(rid_i, 0),
            task_tot.get(rid_i, 0), task_undone.get(rid_i, 0),
            mem_ids.get(rid_i, []))
        info=r["statusInfo"]
        info.update(activity.get(rid_i,{}))
        if info["code"] in ("paused","ended","done","archived") or r.get("archived"):
            info["executing"]=[]
        elif info.get("executing"):
            info.update(code="running",label="执行中 "+str(len(info["executing"])),cls="st-run")
        elif info.get("queued"):
            info.update(code="queued",label="排队 "+str(info["queued"]),cls="st-idle")
        elif info["code"]=="running":
            info.update(code="idle",label="在线待命",cls="st-idle")
    if roominfo:
        roominfo["dirs"] = dirs_map.get(roominfo["id"], [])
        rm_match = next((x for x in rooms if x["id"] == roominfo["id"]), None)
        if rm_match:
            roominfo["statusInfo"] = rm_match["statusInfo"]
    tasks = store.tasks(rid) if rid and store.room(rid) \
        else []
    usage = (store.room_usage_summary(rid, members)
             if rid and store.room(rid)
             else {"roomTokens": 0, "roomCalls": 0,
                   "roomPass": 0, "roomBlocked": 0,
                   "byAgent": {}, "alerts": []})
    from agentchat_integrations import (
        discover_local_agents, read_token_monitor)
    from agentchat_winjob import cli_model, cli_tool, configured_cli_model, split_cli_command
    cfgs = store.get_bridge_cfgs(rid or None)
    if not compact or not local_agents:
        local_agents = discover_local_agents()
    if not compact:
        monitor = read_token_monitor()
    local_models = {a["id"]: a["currentModel"] for a in local_agents}
    from agentchat_winjob import resolve_cli_executable
    for m in members:
        m["access"] = server.access_evidence(rid, m)
        if m["listenMode"] == "window_push":
            binding = store.dispatch.member_config(rid, m["id"]) or {}
            m["access"]["boundClient"] = (binding.get("targetProcess") or "已绑定窗口") if binding.get("targetHwnd") else ""
            m["access"]["terminal"] = store.dispatch._has_terminal(m["clientType"],m["pushHandoff"])
        if m["listenMode"] != "headless_cli":
            continue
        cmd = (cfgs.get(m["id"]) or {}).get("cmd")
        if not cmd and not m["access"].get("checkedAt"):
            m["access"].update(server.model_checks.get((rid, m["clientType"], "", 0), {}))
        tool = m.get("clientType") or ""
        requested_model = ""
        exe = next((a["cli"].split()[0] for a in local_agents
                    if a["id"] == tool and a.get("cli")), "")
        if cmd:
            exe = ""
            try:
                exe, *opts = split_cli_command(cmd)
                tool = cli_tool(exe)
                requested_model = cli_model(tool, opts)
            except (ValueError, OSError):
                tool = ""
        tool = {"workbuddy": "codebuddy", "codexpp": "codex"}.get(tool, tool)
        m["access"]["cliFound"] = bool(exe and resolve_cli_executable(exe))
        runtime = m["bridge"].get("runtimeModel")
        configured = requested_model or configured_cli_model(tool, m["model"])
        detected = local_models.get(
            {"codebuddy": "workbuddy", "dsh": "deepseek"}.get(tool, tool))
        m["cliModel"] = runtime or configured or detected or ""
        m["cliModelSource"] = ("runtime" if runtime else "configured" if configured
                               else "local" if detected else "")
    with store.lock:
        profiles = {k:delivery.options(store.conn,rid,k) for k in ["room"]+[m["id"] for m in members]}
    result = {
        "rooms": rooms, "agents": agents,
        "room": roominfo, "members": members,
        "messages": msgs, "lastSeq": last,
        "presetRoles": store.preset_roles(),
        "roleCategories": ROLE_CATEGORIES,
        "orgTemplates": ORG_TEMPLATES,
        "tasks": tasks,
        "bridgePresets": getattr(server, "presets", []),
        "bridgeCfgs": cfgs,
        "globalPaused": store.global_paused(),
        "roomPaused": (store.is_room_paused(rid) if rid and store.room(rid) else False),
        "usage": usage,
        "tokenMonitor": monitor,
        "localAgents": local_agents,
        "checkpoint": (store.get_checkpoint(rid) if rid and store.room(rid) else {"seq": 0, "summary": ""}),
        "pipeline": (store.dispatch.active_pipeline(rid) if rid else None),
        "inbox": inbox,
        "runOptions": profiles,
        "unknownJobs": (store.dispatch.list_jobs(rid, status_filter="sent_unknown", include_discussion=True)
                        if rid and store.room(rid) else []),
        "collaboration": store.collaboration.state(rid) if roominfo else None,
        "finalDelivery": (server.get_final_delivery(rid) if rid else None),
        "pinned": (store.pinned_messages(rid) if rid and store.room(rid) else []),
        "liveProgress": (server.room_live_progress(rid) if rid and store.room(rid) else []),
        "sessionEnded": bool(rid and server.is_room_ended(rid)),
        "roomModes": ROOM_MODES,
        "prefs": store.get_prefs(),
        "pendingMentions": pending}
    if compact:
        for key in ("roleCategories", "orgTemplates", "bridgePresets", "roomModes"):
            del result[key]
        result = server.snapshots.encode((rid, before), cursor, result, fast_key=fast_key)
    return self._send(200, result)


GET = {
    '/api/human/bootstrap': get_bootstrap,
    '/api/human/state': get_state,
    '/api/human/delta': get_state,
}
GET_PREFIX = {
}

"""Desktop API handlers. The server authenticates desktop routes before dispatch."""
import secrets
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
from agentchat_refresh import _digest

_STATE_EPOCH = secrets.token_hex(8)


def get_bootstrap(self, server, store, p, q, body):
    from agentchat_onboarding import HELP_GUIDE, ONBOARDING_SCENARIOS
    return self._send(200, dict(
        roleCategories=ROLE_CATEGORIES, orgTemplates=ORG_TEMPLATES,
        bridgePresets=getattr(server, 'presets', []), roomModes=ROOM_MODES,
        onboardingScenarios=ONBOARDING_SCENARIOS, helpGuide=HELP_GUIDE,
    ))


def _runtime_fast_key(server, store, rid, *, write_rev=None, data_ver=None):
    """Build a cheap, exact invalidation key for idle /api/human/delta fast-path."""
    if data_ver is None or write_rev is None:
        with store.lock:
            data_ver = store.conn.execute("PRAGMA data_version").fetchone()[0]
            write_rev = store.write_rev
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
                (k, bool(v.get("p") and v["p"].poll() is None), (v["p"].pid if v.get("p") else None),
                 k in getattr(server.runner, "stopping", {}))
                for k, v in list(procs.items())
            ))
    has_live_timers = bool(prog or polls or bridge_sig or any(k[0] == rid for k in list(server.seen.keys())))
    time_bucket = int(time.time() // 2) if has_live_timers else int(time.time() // 30)
    mc_sig = tuple(sorted(
        (k, v.get("checkedAt"))
        for k, v in list(server.model_checks.items()) if k[0] == rid
    ))
    return (
        write_rev,
        data_ver,
        server.probes.version,
        bool(server.closing),
        len(server.ended_rooms),
        rid in server.ended_rooms,
        len(server.model_checks),
        mc_sig,
        polls,
        prog,
        fd_sig,
        bridge_sig,
        runner_sig,
        time_bucket,
    )


def _load_db_bundle(server, store, rid, before):
    from agentchat_compose import badges
    rooms_base = store.rooms()
    agents = store.agents()
    room_base = next((dict(r) for r in rooms_base if r["id"] == rid), None) if rid else None
    msgs, last = [], 0
    members_base = []
    if room_base:
        last = store.max_seq(rid)
        if before:
            msgs = store.messages_before(rid, int(before), PAGE_SIZE)
        else:
            msgs = store.messages_after(rid, max(0, last - PAGE_SIZE), PAGE_SIZE)
        if msgs:
            rmap = delivery.get_message_routing_map(store, rid, [m["id"] for m in msgs])
            for m in msgs:
                if m["id"] in rmap:
                    m["routing"] = rmap[m["id"]]
        members_base = store.members(rid)
    from agentchat_workbench import build_message_task_cards
    import agentchat_resilience as _res_sw
    task_cards_on = _res_sw.is_feature_enabled(store, "task_cards")
    task_cards = (
        build_message_task_cards(server, store, rid, [m["id"] for m in msgs], surface="desktop")
        if (task_cards_on and room_base and msgs) else {}
    )
    feature_switches = {k: bool(v.get("enabled", True)) for k, v in _res_sw.get_feature_switches(store).items()}
    pending = pending_mentions(store, rid, members_base, now_ms() - 120000)
    round_id = store.dispatch.room_round_info(rid)["roundId"] if room_base else None
    dirs_map = store.rooms_with_dirs()
    msg_cnt, task_tot, task_undone, mem_ids = store.room_stats_map(exact_messages=False)
    gp = store.global_paused()
    room_paused = bool(room_base and room_base.get("paused"))
    inbox = store.collaboration.inbox()
    from agentchat_mobile_review import inbox as review_inbox
    feedback = review_inbox(store)
    unseen, drafts = badges(store)
    tasks = store.tasks(rid) if room_base else []
    usage = (store.room_usage_summary(rid, members_base)
             if room_base
             else {"roomTokens": 0, "roomCalls": 0,
                   "roomPass": 0, "roomBlocked": 0,
                   "byAgent": {}, "alerts": []})
    cfgs = store.get_bridge_cfgs(rid or None)
    member_access_base = {}
    for m in members_base:
        acc = server.access_evidence(rid, m)
        if m["listenMode"] == "window_push":
            binding = store.dispatch.member_config(rid, m["id"]) or {}
            acc["boundClient"] = (binding.get("targetProcess") or "已绑定窗口") if binding.get("targetHwnd") else ""
            acc["terminal"] = store.dispatch._has_terminal(m["clientType"], m["pushHandoff"])
        member_access_base[m["id"]] = acc
    with store.lock:
        profiles = {k: delivery.options(store.conn, rid, k) for k in ["room"] + [m["id"] for m in members_base]}
    preset_roles = store.preset_roles()
    checkpoint = store.get_checkpoint(rid) if room_base else {"seq": 0, "summary": ""}
    pipeline = store.dispatch.active_pipeline(rid) if rid else None
    unknown_jobs = (store.dispatch.list_jobs(rid, status_filter="sent_unknown", include_discussion=True)
                    if room_base else [])
    from agentchat_recovery import model_rejections
    with store.lock:
        rejected_ids = [a for _, _, a in model_rejections(store, rid)] if room_base else []
    collab_state = store.collaboration.state(rid) if room_base else None
    final_delivery = server.get_final_delivery(rid) if rid else None
    pinned = store.pinned_messages(rid) if room_base else []
    prefs = store.get_prefs()

    static_fields = {
        "agents": agents,
        "lastSeq": last,
        "presetRoles": preset_roles,
        "tasks": tasks,
        "bridgeCfgs": cfgs,
        "globalPaused": gp,
        "roomPaused": room_paused,
        "usage": usage,
        "checkpoint": checkpoint,
        "pipeline": pipeline,
        "inbox": inbox,
        "reviewInbox": feedback,
        "runOptions": profiles,
        "unknownJobs": unknown_jobs,
        "invalidModelCount": len(rejected_ids),
        "invalidModelAttempts": rejected_ids,
        "collaboration": collab_state,
        "finalDelivery": final_delivery,
        "pinned": pinned,
        "prefs": prefs,
        "pendingMentions": pending,
        "taskCards": task_cards,
        "featureSwitches": feature_switches,
    }
    return {
        "rooms_base": rooms_base,
        "room_base": room_base,
        "round_id": round_id,
        "msgs": msgs,
        "members_base": members_base,
        "member_access_base": member_access_base,
        "dirs_map": dirs_map,
        "stats": (msg_cnt, task_tot, task_undone, mem_ids),
        "unseen": unseen,
        "drafts": drafts,
        "static_fields": static_fields,
        "pre_digests": {k: _digest(v) for k, v in static_fields.items()},
        "pre_msg_ids": [(m["id"], _digest(m)) for m in msgs],
    }


def get_state(self, server, store, p, q, body):
    compact = p == "/api/human/delta"
    rid = q.get("room", [""])[0]
    before = q.get("before", [""])[0]
    cursor = q.get("cursor", [""])[0] if (compact and not before) else ""
    fast_key = None
    local_agents, monitor = [], {}
    db_bundle = None
    if compact:
        local_agents, monitor = server.probes.request()
        with store.lock:
            data_ver = store.conn.execute("PRAGMA data_version").fetchone()[0]
            write_rev = store.write_rev
        if not before:
            fast_key = _runtime_fast_key(server, store, rid, write_rev=write_rev, data_ver=data_ver)
            if cursor:
                hit = server.snapshots.unchanged((rid, before), cursor, fast_key)
                if hit is not None:
                    return self._send(200, hit)
            mc_sig = tuple(sorted(
                (k, v.get("checkedAt"))
                for k, v in list(server.model_checks.items()) if k[0] == rid
            ))
            db_stamp = (write_rev, data_ver, int(time.time() // 30), mc_sig)
            db_bundle = server.snapshots.get_db_bundle((rid, before), db_stamp)
            if db_bundle is None:
                db_bundle = _load_db_bundle(server, store, rid, before)
                server.snapshots.put_db_bundle((rid, before), db_stamp, db_bundle)

    if db_bundle is None:
        db_bundle = _load_db_bundle(server, store, rid, before)

    from agentchat_integrations import (
        discover_local_agents, probe_agent_liveness, read_token_monitor)
    from agentchat_winjob import cli_model, cli_tool, configured_cli_model, resolve_cli_executable, split_cli_command

    if not compact or not local_agents:
        local_agents = discover_local_agents()
    if not compact:
        monitor = read_token_monitor()

    rooms = [dict(r) for r in db_bundle["rooms_base"]]
    roominfo = dict(db_bundle["room_base"]) if db_bundle["room_base"] else None
    if roominfo:
        roominfo["roundId"] = db_bundle["round_id"]

    members = [dict(m) for m in db_bundle["members_base"]]
    for m in members:
        m["bridge"] = server.bridge_stat(m["id"], rid)
        m["pollActive"] = bool(server.get_active_polls(m["id"], rid))
        m["lastSeenSec"] = server.last_seen_sec(m["id"], rid)
        lv = server.probes.lookup(rid, m) if compact else probe_agent_liveness(
            m["id"], rid, server, store, m.get("clientType", ""))
        m["liveness"] = lv
        m["online"] = lv["state"] in ("online", "working")

    dirs_map = db_bundle["dirs_map"]
    msg_cnt, task_tot, task_undone, mem_ids = db_bundle["stats"]
    static = db_bundle["static_fields"]
    gp = static["globalPaused"]
    inbox = static["inbox"]
    unseen = db_bundle["unseen"]
    drafts = db_bundle["drafts"]
    activity = delivery.activity(server, inbox)

    for r in rooms:
        rid_i = r["id"]
        r["dirs"] = dirs_map.get(rid_i, [])
        r["statusInfo"] = server.compute_room_status(
            r, gp, msg_cnt.get(rid_i, 0),
            task_tot.get(rid_i, 0), task_undone.get(rid_i, 0),
            mem_ids.get(rid_i, []))
        info = r["statusInfo"]
        info.update(activity.get(rid_i, {}))
        if not r.get("archived"):
            info.update(newResults=unseen.get(rid_i, 0), hasHandoff=rid_i in drafts)
        if info["code"] in ("paused", "ended", "done", "archived") or r.get("archived"):
            info["executing"] = []
        elif info.get("executing"):
            info.update(code="running", label="执行中 " + str(len(info["executing"])), cls="st-run")
        elif info.get("queued"):
            info.update(code="queued", label="排队 " + str(info["queued"]), cls="st-idle")
        elif info["code"] == "running":
            info.update(code="idle", label="在线待命", cls="st-idle")
    if roominfo:
        roominfo["dirs"] = dirs_map.get(roominfo["id"], [])
        rm_match = next((x for x in rooms if x["id"] == roominfo["id"]), None)
        if rm_match:
            roominfo["statusInfo"] = rm_match["statusInfo"]

    cfgs = static["bridgeCfgs"]
    local_models = {a["id"]: a["currentModel"] for a in local_agents}
    member_access_base = db_bundle["member_access_base"]
    for m in members:
        m["access"] = dict(member_access_base.get(m["id"]) or {})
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

    session_ended = bool(rid and (rid in server.ended_rooms or (roominfo and roominfo.get("status") == "ended")))
    live_prog_list = server.room_live_progress(rid) if roominfo else []
    cards_out = static["taskCards"]
    if live_prog_list and cards_out:
        prog_by_job = {lp.get("jobId"): lp for lp in live_prog_list if lp.get("jobId")}
        if prog_by_job:
            merged_cards = {}
            for mid_c, card in cards_out.items():
                changed_c = False
                new_tasks = []
                for t in card.get("tasks") or []:
                    lp = prog_by_job.get(t.get("jobId"))
                    if lp and lp.get("step") and lp.get("step") != (t.get("execution") or {}).get("step"):
                        changed_c = True
                        nt = dict(t)
                        nt["execution"] = {**(t.get("execution") or {}), "step": lp["step"], "progressAt": lp.get("updatedAt", 0)}
                        new_tasks.append(nt)
                    else:
                        new_tasks.append(t)
                merged_cards[mid_c] = {**card, "tasks": new_tasks} if changed_c else card
            cards_out = merged_cards
    from agentchat_provider import holds
    with store.lock:
        provider_holds = holds(store.conn,rid,now_ms()) if roominfo else []
        if provider_holds:
            from agentchat_provider import queue_stamp
            for held in provider_holds:
                held["queueStamp"] = queue_stamp(store.conn, rid, held["agentId"], held["attemptId"])
    result = {
        "providerHolds": provider_holds,
        "rooms": rooms,
        "room": roominfo,
        "members": members,
        "messages": db_bundle["msgs"],
        "roleCategories": ROLE_CATEGORIES,
        "orgTemplates": ORG_TEMPLATES,
        "bridgePresets": getattr(server, "presets", []),
        "tokenMonitor": monitor,
        "localAgents": local_agents,
        "liveProgress": live_prog_list,
        "sessionEnded": session_ended,
        "roomModes": ROOM_MODES,
        "stateEpoch": _STATE_EPOCH,
        "stateRevision": int(getattr(store, "write_rev", 0) or 0),
        **static,
        "taskCards": cards_out,
    }
    if compact:
        for key in ("roleCategories", "orgTemplates", "bridgePresets", "roomModes"):
            del result[key]
        result = server.snapshots.encode(
            (rid, before), cursor, result,
            fast_key=fast_key,
            pre_digests=db_bundle["pre_digests"],
            pre_msg_ids=db_bundle["pre_msg_ids"],
        )
    return self._send(200, result)


GET = {
    '/api/human/bootstrap': get_bootstrap,
    '/api/human/state': get_state,
    '/api/human/delta': get_state,
}
GET_PREFIX = {
}

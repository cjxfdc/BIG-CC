"""Desktop API handlers. The server authenticates desktop routes before dispatch."""
import agentchat_log as _diagnostics
import agentchat_compose as compose
import agentchat_tasks as tasks
from agentchat_config import ensure_workspace_output_dirs, workspace_output_rule
from agentchat_core import (
    ArtifactError,
    CLI_CLIENT_PRESETS,
    CollaborationError,
    HUMAN_ID,
    MobileError,
    build_markdown,
    custom_mode_from_body,
    delivery,
    files,
    hashlib,
    json,
    now_ms,
    os,
    parse_mentions,
    parse_mentions_detailed,
    re,
    read_jobs,
    server_notify_refresh,
    time,
)


def get_attachment(self, server, store, p, q, body):
    return files.attachment(self,store,q.get("room",[""])[0],q.get("path",[""])[0])


def get_windows(self, server, store, p, q, body):
    import agentchat_winpush as winpush
    return self._send(200, {"windows": winpush.enum_visible_windows()})


def get_jobs(self, server, store, p, q, body):
    rid = (q.get("room", [""])[0] or "").strip()
    st_f = (q.get("status", [""])[0] or "").strip() or None
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    return self._send(200, {"jobs": store.dispatch.list_jobs(
        rid, status_filter=st_f, job_id=q.get("jobId", [""])[0] or None)})


def get_compose(self, server, store, p, q, body):
    try:
        rid = q.get("room", [""])[0]
        if p.endswith("/returns"):
            with store.lock:
                rooms = {r["id"]: (r["name"], True) for r in store.rooms() if not r["archived"]}
                value = compose.returns(store, rooms, q.get("before", [""])[0],
                                        q.get("new", [""])[0] == "1", rid)
        else:
            value = compose.read(store, rid)
    except compose.ComposeError as exc:
        return self._send(exc.status, {"error": str(exc), "code": exc.code})
    return self._send(200, value)


def post_compose(self, server, store, p, q, body):
    rid = body.get("room")
    try:
        if p.endswith("/preview"):
            return self._send(200, compose.preview(store, rid, body))
        with store.write_transaction():
            result = compose.change_in_tx(store, rid, body, "desktop")
    except compose.ComposeError as exc:
        return self._send(exc.status, {"error": str(exc), "code": exc.code})
    server_notify_refresh(server, rid)
    return self._send(200, result)


def get_matrix(self, server, store, p, q, body):
    if p.endswith("workflows"):
        return self._send(200, store.collaboration.templates(q.get("room", [""])[0]))
    from agentchat_workbench import matrix_snapshot, MATRIX_TAGS
    if "pageSize" not in q:
        return self._send(200, matrix_snapshot(server))
    size, offset = q["pageSize"][0], q.get("offset",["0"])[0]
    tag = q.get("filter",["all"])[0]
    if (not re.fullmatch(r"[0-9]{1,3}",size) or not 1<=int(size)<=120 or
            not re.fullmatch(r"[0-9]{1,8}",offset) or tag not in ("all", *MATRIX_TAGS)):
        return self._send(400, {"error": "请检查协作中心的分页和筛选条件"})
    return self._send(200, matrix_snapshot(server,q.get("room",[""])[0],tag,int(offset),int(size)))


def get_workboard(self, server, store, p, q, body):
    status, result = read_jobs(
        server, room=q.get("room", [""])[0], agent=q.get("agent", [""])[0],
        archived=q.get("archived", ["0"])[0] == "1",
        cursor=q.get("cursor", [""])[0], detail=q.get("jobId", [""])[0])
    return self._send(status, result)


def get_source_message(self, server, store, p, q, body):
    with store.lock:
        row = store.conn.execute(
            "SELECT seq FROM messages WHERE room_id=? AND msg_id=?",
            (q.get("room", [""])[0], q.get("id", [""])[0])).fetchone()
    return self._send(200, {"seq": row[0]}) if row else self._send(404, {"error": "来源消息已不可用"})


def get_artifacts(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    if not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/review-trials/stratified"):
            from agentchat_trial_series import stratified_summary
            return self._send(200, stratified_summary(store, rid, all_rooms=q.get("all", [""])[0] == "1"))
        if p.endswith("/review-trials/recommend"):
            from agentchat_trial_series import recommend_collaboration, list_overrides
            cat = q.get("taskCategory", [""])[0]
            rub = q.get("rubricVersion", [""])[0]
            all_r = q.get("all", [""])[0] == "1"
            res = recommend_collaboration(store, rid, cat, rubric_version=rub, all_rooms=all_r)
            res["overrides"] = list_overrides(store, rid)
            return self._send(200, res)
        if p.endswith("/review-trials"):
            from agentchat_review_trials import get
            if q.get("comparison") == ["1"]:
                from agentchat_trial_series import compare
                return self._send(200, compare(store, rid, q.get("id", [""])[0]))
            return self._send(200, get(store, rid, q.get("id", [""])[0]))
        if p.endswith("/preflight"):
            vids = [v.strip() for v in (q.get("versionIds", [""])[0] or "").split(",") if v.strip()]
            return self._send(200, store.artifacts.delivery_preflight(
                rid, version_ids=vids or None, include_evidence=q.get("includeEvidence", [""])[0] == "1"))
        if p.endswith("/review-links"):
            from agentchat_evidence_review import review_list, history
            from agentchat_mobile_review import unread, feedback_history
            if q.get("feedback") == ["unread"]:
                return self._send(200, unread(store, rid))
            link = q.get("id", [""])[0]
            if link:
                return self._send(200, {"events": history(store, rid, link),
                                        "feedback": feedback_history(store, rid, link)})
            return self._send(200, review_list(store, rid))
        if p.endswith("/checklist"):
            return self._send(200, store.artifacts.list_delivery_items(rid, job_id=q.get("jobId", [""])[0]))
        if p.endswith("/outputs"):
            from agentchat_outputs import list_outputs
            return self._send(200, list_outputs(store, rid, include_shared=q.get("shared", [""])[0] == "1"))
        if p.endswith("/inspect"):
            did = q.get("dirId", [""])[0]
            rel_p = q.get("path", [""])[0]
            return self._send(200, store.artifacts.inspect(rid, did, rel_p))
        if p.endswith("/content"):
            from agentchat_comparison import extract
            version = q.get("versionId", [""])[0]
            items, _, warnings = extract(store.artifacts.file(rid, version))
            return self._send(200, {"items": items, "warnings": warnings,
                                    "working": store.artifacts.working_status(rid, version)})
        if p.endswith("/compare"):
            return self._send(200, store.artifacts.compare(
                rid, q.get("first", [""])[0], q.get("second", [""])[0]))
        if p.endswith("/evidence"):
            vid = q.get("versionId", [""])[0]
            sheet = q.get("sheet", [""])[0] or None
            cell_range = q.get("range", [""])[0] or None
            hrow = q.get("headerRow", ["1"])[0]
            hrow_i = int(hrow) if str(hrow).isdigit() else 1
            kfs = [x.strip() for x in (q.get("keyFields", [""])[0] or "").split(",") if x.strip()]
            return self._send(200, store.artifacts.extract_evidence(
                rid, vid, sheet=sheet, cell_range=cell_range, header_row=hrow_i, key_fields=kfs or None,
            ))
        if p.endswith("/preview"):
            path = store.artifacts.file(rid, q.get("versionId", [""])[0])
            if path.suffix != ".pdf":
                return self._send(400, {"error": "只支持 PDF 只读预览"})
            with path.open("rb") as preview:
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(os.fstat(preview.fileno()).st_size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    import shutil
                    shutil.copyfileobj(preview, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        return self._send(200, delivery.catalog(store,rid))
    except ArtifactError as exc:
        return self._send(exc.status, {"error": str(exc)})
    except OSError:
        return self._send(409, {"error": "无法读取成果文件"})


def get_final_delivery_preview(self, server, store, p, q, body):
    rid = (q.get("room", [""])[0] or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    if p.endswith("/preview"):
        code, resp = store.dispatch.preview_final_delivery(rid, (q.get("msgId", [""])[0] or "").strip())
    else:
        code, resp = store.dispatch.list_final_delivery_audit(rid)
    return self._send(code, resp)


def get_mobile(self, server, store, p, q, body):
    return self._send(200, server.mobile.admin_state())


def get_mobile_diagnostics(self, server, store, p, q, body):
    return self._send(200, server.mobile.admin_action("diagnostics", {}))


def get_stream(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    return server.events.serve(self,rid)


def get_agentdock_prompts(self, server, store, p, q, body):
    from agentchat_integrations import load_agentdock_prompts
    prefs = store.get_prefs()
    return self._send(200, load_agentdock_prompts(
        usage_counts=prefs.get("promptUsage") or {},
        custom_tpls=prefs.get("customTpls") or []))


def get_search(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    kw = q.get("q", [""])[0]
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    return self._send(200, {
        "results": store.search_messages(rid, kw, 80)})


def get_export(self, server, store, p, q, body):
    rid = q.get("room", [""])[0]
    room = store.room(rid)
    if not room:
        return self._send(404, {"error": "群不存在"})
    md = build_markdown(store, rid)
    body = md.encode("utf-8")
    name = "%s-%s.md" % (
        re.sub(r"[\\/:*?\"<>|]+", "_", room["name"]),
        time.strftime("%Y%m%d-%H%M"))
    from urllib.parse import quote
    self.send_response(200)
    self.send_header("Content-Type",
                     "text/markdown; charset=utf-8")
    self.send_header(
        "Content-Disposition",
        "attachment; filename=\"transcript.md\"; "
        "filename*=UTF-8''%s" % quote(name))
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)
    return


def post_update(self, server, store, p, q, body):
    updates = server.updates
    if not updates:
        return self._send(404, {"error": "更新模块不可用"})
    from agentchat_update_trust import UpdateError
    action = p.rsplit("/", 1)[-1]
    try:
        if action == "check":
            updates.check()
        elif action == "install-now":
            updates.install_now()
        elif action == "preference" and type(body.get("automatic")) is bool:
            updates.set_automatic(body["automatic"])
        elif action == "test-exit" and server.update_test_exit:
            updates.request_exit(server.update_test_exit, lambda _message: None)
        elif action != "status":
            return self._send(404, {"error": "未知更新操作"})
    except UpdateError as exc:
        return self._send(409, {"error": str(exc)})
    return self._send(200, updates.status())


def get_planner_brief(self, server, store, p, q, body):
    from agentchat_planner import get_brief
    rid = (q.get("room", [""])[0] or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    return self._send(200, {"brief": get_brief(store, rid)})


def post_planner(self, server, store, p, q, body):
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "planner"):
        return self._send(503, {"error": "规划功能开关已停用，已回退至原有手工派单与只读历史", "code": "feature_disabled"})
    import agentchat_planner as planner
    rid = str(body.get("roomId") or body.get("room") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    action = p.rsplit("/", 1)[-1]
    try:
        if action == "brief":
            with store.write_transaction():
                res = planner.save_brief_in_tx(store, rid, body)
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "recommend":
            return self._send(200, planner.recommend_team(store, rid, body))
        if action == "preview":
            return self._send(200, planner.preview_plan(store, rid, body.get("draft")))
        if action == "change-preview":
            return self._send(200, planner.plan_change_preview(store, rid, body))
        if action == "change-apply":
            with store.write_transaction():
                res = planner.apply_plan_change_in_tx(store, rid, body)
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "reconfirm":
            with store.write_transaction():
                res = planner.reconfirm_held_in_tx(
                    store, rid, str(body.get("batchId") or ""),
                    body.get("itemIds") if isinstance(body.get("itemIds"), list) else None,
                )
            server.notify_new_message(rid)
            server.notify_push_pending(rid)
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "revoke":
            res = planner.revoke_plan(store, rid, body)
            if not res.get("dryRun"):
                server_notify_refresh(server, rid)
            return self._send(200, res)
        return self._send(404, {"error": "未知计划操作"})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except ValueError as exc:
        return self._send(409, {"error": str(exc)})


def post_adjudication(self, server, store, p, q, body):
    import agentchat_adjudication as adj
    rid = str(body.get("roomId") or body.get("room") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    action = p.rsplit("/", 1)[-1]
    try:
        if action == "dispute-start":
            with store.write_transaction():
                res = adj.start_dispute_round_in_tx(
                    store.collaboration, rid, str(body.get("batchId") or ""),
                    fields=body.get("fields") if isinstance(body.get("fields"), list) else None,
                    max_rounds=body.get("maxRounds", 1),
                )
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "dispute-submit":
            with store.write_transaction():
                res = adj.submit_dispute_opinion_in_tx(
                    store.collaboration, rid, str(body.get("batchId") or ""),
                    str(body.get("taskId") or ""), str(body.get("field") or ""),
                    value=str(body.get("value") or ""), unit=str(body.get("unit") or ""),
                    basis=str(body.get("basis") or ""), location=str(body.get("location") or ""),
                    quote=str(body.get("quote") or ""), change_reason=str(body.get("changeReason") or ""),
                    keep_original=bool(body.get("keepOriginal")),
                )
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "dispute-stop":
            with store.write_transaction():
                res = adj.stop_dispute_round_in_tx(
                    store.collaboration, rid, str(body.get("batchId") or ""),
                    reason=str(body.get("reason") or ""),
                )
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "abort-check":
            with store.write_transaction():
                res = adj.abort_incomplete_check_in_tx(
                    store.collaboration, rid, str(body.get("batchId") or ""),
                    reason=str(body.get("reason") or ""),
                )
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if action == "decision-revise-preview":
            with store.lock:
                res = adj.decision_revise_preview(
                    store.collaboration, rid, str(body.get("decisionId") or ""),
                    new_choice=str(body.get("choice") or ""),
                )
            return self._send(200, res)
        if action == "decision-revise":
            with store.write_transaction():
                res = adj.revise_decision_in_tx(
                    store.collaboration, rid, str(body.get("decisionId") or ""),
                    str(body.get("choice") or ""), str(body.get("previewToken") or ""),
                    reason=str(body.get("reason") or ""), actor=str(body.get("actor") or "我"),
                )
            server.notify_new_message(rid)
            server_notify_refresh(server, rid)
            return self._send(200, res)
        return self._send(404, {"error": "未知裁决操作"})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except (ValueError, CollaborationError) as exc:
        code = exc.status if isinstance(exc, CollaborationError) else 400
        return self._send(code, {"error": str(exc)})


def get_remediation(self, server, store, p, q, body):
    import agentchat_remediation as rem
    rid = (q.get("room", [""])[0] or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/quota"):
            return self._send(200, rem.get_cost_quota_breakdown(store, server, rid))
        return self._send(200, {"issues": rem.list_issues(store, rid, batch_id=q.get("batchId", [""])[0])})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})


def post_remediation(self, server, store, p, q, body):
    import agentchat_remediation as rem
    rid = str(body.get("roomId") or body.get("room") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/issues"):
            with store.write_transaction():
                res = rem.create_issue_in_tx(store, rid, body)
            server_notify_refresh(server, rid)
            return self._send(200, {"ok": True, "issue": res})
        if p.endswith("/issues/migrate"):
            with store.write_transaction():
                res = rem.migrate_issue_in_tx(
                    store, rid, str(body.get("issueId") or ""), str(body.get("newVersionId") or ""),
                    relocated_key=str(body.get("relocatedKey") or ""),
                    relocated_quote=str(body.get("relocatedQuote") or ""),
                )
            server_notify_refresh(server, rid)
            return self._send(200, {"ok": True, "issue": res})
        if p.endswith("/issues/close"):
            with store.write_transaction():
                res = rem.close_issue_in_tx(
                    store, rid, str(body.get("issueId") or ""), body,
                    actor=str(body.get("actor") or "我"),
                    authorized=bool(body.get("authorized", True)),
                )
            server_notify_refresh(server, rid)
            return self._send(200, {"ok": True, "issue": res})
        if p.endswith("/issues/waive"):
            with store.write_transaction():
                res = rem.waive_issue_in_tx(
                    store, rid, str(body.get("issueId") or ""), body,
                    actor=str(body.get("actor") or "我"),
                    authorized=bool(body.get("authorized", True)),
                )
            server_notify_refresh(server, rid)
            return self._send(200, {"ok": True, "issue": res})
        if p.endswith("/impact"):
            return self._send(200, rem.remediation_impact_preview(store, rid, body))
        if p.endswith("/execute"):
            with store.write_transaction():
                res = rem.execute_scoped_remediation_in_tx(
                    store, rid, body,
                    actor=str(body.get("actor") or "我"),
                    authorized=bool(body.get("authorized", True)),
                )
            if not res.get("idempotent"):
                server.notify_new_message(rid)
                server.notify_push_pending(rid)
                server_notify_refresh(server, rid)
            return self._send(200, res)
        if p.endswith("/budget"):
            with store.write_transaction():
                res = rem.configure_room_budget_in_tx(
                    store, rid, body.get("maxDispatches", 0),
                    min_required=body.get("minRequired", 0),
                    reset_used=bool(body.get("resetUsed", False)),
                )
            server_notify_refresh(server, rid)
            return self._send(200, {"ok": True, **res})
        if p.endswith("/budget/consume"):
            with store.write_transaction():
                res = rem.consume_budget_in_tx(store.conn, rid, body.get("count", 1))
            return self._send(200 if res.get("ok") else 409, res)
        if p.endswith("/spin/check"):
            with store.write_transaction():
                res = rem.evaluate_spin_in_tx(
                    store, rid, str(body.get("scopeKey") or "room"),
                    text=str(body.get("text") or ""),
                    input_version_ids=body.get("inputVersionIds") if isinstance(body.get("inputVersionIds"), list) else None,
                    evidence_digest=str(body.get("evidenceDigest") or ""),
                    delivery_text=str(body.get("deliveryText") or ""),
                    round_seq=body.get("roundSeq"),
                )
            return self._send(200, res)
        if p.endswith("/spin/resume"):
            with store.write_transaction():
                res = rem.resume_spin_with_evidence_in_tx(
                    store, rid, str(body.get("scopeKey") or "room"),
                    new_evidence=str(body.get("newEvidence") or ""),
                    new_version_id=str(body.get("newVersionId") or ""),
                    note=str(body.get("note") or ""),
                )
            server_notify_refresh(server, rid)
            return self._send(200, res)
        return self._send(404, {"error": "未知整改/预算操作"})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except PermissionError as exc:
        return self._send(403, {"error": str(exc)})
    except (ValueError, ArtifactError, CollaborationError) as exc:
        msg_s = str(exc)
        code = exc.status if isinstance(exc, (ArtifactError, CollaborationError)) else (
            409 if any(k in msg_s for k in ("stale_round_reply", "operation_conflict", "budget_shortfall")) else 400
        )
        return self._send(code, {"error": msg_s})


def get_memory(self, server, store, p, q, body):
    import agentchat_memory as mem
    rid = (q.get("room", [""])[0] or "").strip()
    if rid and not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    if p.endswith("/impact"):
        if not rid:
            return self._send(400, {"error": "请指定空间"})
        return self._send(200, mem.impact_by_source(store, rid, q.get("sourceId", [""])[0]))
    return self._send(200, {
        "entries": mem.list_memories(
            store, rid,
            scope=q.get("scope", [""])[0],
            include_inactive=q.get("all", [""])[0] == "1",
            query=q.get("q", [""])[0],
        )
    })


def post_memory(self, server, store, p, q, body):
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "memory"):
        return self._send(503, {"error": "分层记忆开关已停用，已回退至原有上下文模式（只读历史保留）", "code": "feature_disabled"})
    import agentchat_memory as mem
    rid = str(body.get("roomId") or body.get("room") or "").strip()
    if rid and not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/update"):
            with store.write_transaction():
                res = mem.update_memory_in_tx(store, rid, str(body.get("id") or ""), body)
            if rid:
                server_notify_refresh(server, rid)
            return self._send(200, res)
        if p.endswith("/assemble-preview"):
            return self._send(200, mem.assemble_context_preview(store, rid, body))
        if p.endswith("/assemble-commit"):
            with store.write_transaction():
                res = mem.commit_assembly_in_tx(store, rid, body)
            return self._send(200, res)
        with store.write_transaction():
            entry = mem.create_memory_in_tx(store, rid, body)
        if rid:
            server_notify_refresh(server, rid)
        return self._send(200, {"ok": True, "entry": entry})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except RuntimeError as exc:
        return self._send(409, {"error": str(exc)})
    except ValueError as exc:
        return self._send(400, {"error": str(exc)})


def get_templates_v2(self, server, store, p, q, body):
    import agentchat_templates as tpl
    rid = (q.get("room", [""])[0] or "").strip()
    try:
        if p.endswith("/handoff"):
            if not rid or not store.room(rid):
                return self._send(404, {"error": "空间不存在"})
            return self._send(200, tpl.build_project_handoff(
                store, server, rid, incoming_agent_id=q.get("agentId", [""])[0],
            ))
        if p.endswith("/resume-check"):
            if not rid or not store.room(rid):
                return self._send(404, {"error": "空间不存在"})
            return self._send(200, tpl.resume_project_check(
                store, rid, batch_id=q.get("batchId", [""])[0],
            ))
        return self._send(200, {"templates": tpl.list_templates(store, include_disabled=q.get("all", [""])[0] == "1")})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})


def post_templates_v2(self, server, store, p, q, body):
    import agentchat_templates as tpl
    try:
        if p.endswith("/scan"):
            return self._send(200, tpl.scan_and_sanitize_template(body))
        if p.endswith("/upgrade"):
            with store.write_transaction():
                res = tpl.upgrade_template_idempotent_in_tx(store, str(body.get("templateId") or ""))
            return self._send(200, res)
        if p.endswith("/disable"):
            with store.write_transaction():
                res = tpl.disable_or_mark_source_deleted_in_tx(
                    store, str(body.get("templateId") or ""),
                    disable=body.get("disabled"),
                    source_deleted=bool(body.get("sourceDeleted")),
                )
            return self._send(200, res)
        if p.endswith("/extract-acceptance"):
            rid = str(body.get("roomId") or body.get("room") or "").strip()
            with store.write_transaction():
                res = tpl.extract_acceptance_template_in_tx(store, rid, body)
            return self._send(200, res)
        if p.endswith("/apply"):
            rid = str(body.get("roomId") or body.get("room") or "").strip()
            with store.write_transaction():
                res = tpl.apply_template_to_room_in_tx(store, rid, body)
            return self._send(200, res)
        with store.write_transaction():
            res = tpl.save_template_in_tx(store, body)
        return self._send(200, res)
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except ValueError as exc:
        return self._send(400, {"error": str(exc)})


def get_scheduler(self, server, store, p, q, body):
    import agentchat_scheduler as sched
    if p.endswith("/workbench"):
        since = q.get("sinceMs", ["0"])[0]
        return self._send(200, sched.build_global_workbench(
            store,
            owner=q.get("owner", [""])[0],
            urgency=q.get("urgency", [""])[0],
            since_ms=int(since) if str(since).isdigit() else 0,
        ))
    if p.endswith("/config"):
        return self._send(200, sched.get_scheduler_config(store))
    if p.endswith("/decision-cards"):
        rid = (q.get("room", [""])[0] or "").strip()
        if not rid or not store.room(rid):
            return self._send(404, {"error": "空间不存在"})
        return self._send(200, {"cards": sched.build_decision_cards(store, rid)})
    if p.endswith("/notifications"):
        return self._send(200, sched.list_notifications(
            store, lock_screen=q.get("lockScreen", [""])[0] == "1",
        ))
    return self._send(404, {"error": "未知调度查询"})


def post_scheduler(self, server, store, p, q, body):
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "scheduler"):
        return self._send(503, {"error": "多项目调度开关已停用，已回退至单空间直接派单", "code": "feature_disabled"})
    import agentchat_scheduler as sched
    try:
        if p.endswith("/config"):
            with store.write_transaction():
                res = sched.save_scheduler_config_in_tx(store, body)
            return self._send(200, {"ok": True, **res})
        if p.endswith("/tick"):
            with store.write_transaction():
                res = sched.schedule_next_batch_in_tx(store, aging_ms=int(body.get("agingMs") or 60000))
            return self._send(200, res)
        if p.endswith("/lease/acquire"):
            rid = str(body.get("roomId") or "").strip()
            if not rid or not store.room(rid):
                return self._send(404, {"error": "空间不存在"})
            with store.write_transaction():
                res = sched.acquire_file_lease_in_tx(
                    store, rid, str(body.get("filePath") or ""),
                    str(body.get("agentId") or ""), str(body.get("attemptId") or ""),
                    ttl_ms=int(body.get("ttlMs") or 120000),
                )
            return self._send(200 if res["acquired"] else 409, res)
        if p.endswith("/lease/release"):
            with store.write_transaction():
                res = sched.release_file_lease_in_tx(
                    store, str(body.get("roomId") or ""), str(body.get("filePath") or ""),
                    attempt_id=str(body.get("attemptId") or ""),
                )
            return self._send(200, res)
        if p.endswith("/notifications/enqueue"):
            rid = str(body.get("roomId") or "").strip()
            if not rid or not store.room(rid):
                return self._send(404, {"error": "空间不存在"})
            with store.write_transaction():
                res = sched.enqueue_notification_in_tx(
                    store, rid,
                    item_type=str(body.get("itemType") or "decision"),
                    item_id=str(body.get("itemId") or ""),
                    revision=int(body.get("revision") or 1),
                    urgency=str(body.get("urgency") or "high"),
                    title=str(body.get("title") or ""),
                    body_text=str(body.get("body") or ""),
                )
            return self._send(200, res)
        if p.endswith("/notifications/prefs"):
            with store.write_transaction():
                res = sched.save_notification_prefs_in_tx(store, body)
            return self._send(200, {"ok": True, **res})
        return self._send(404, {"error": "未知调度操作"})
    except LookupError as exc:
        return self._send(404, {"error": str(exc)})
    except ValueError as exc:
        return self._send(400, {"error": str(exc)})


def get_resilience(self, server, store, p, q, body):
    import agentchat_resilience as res
    if p.endswith("/switches"):
        return self._send(200, {"switches": res.get_feature_switches(store)})
    if p.endswith("/diagnostics"):
        return self._send(200, res.build_sanitized_diagnostics(store))
    if p.endswith("/compat"):
        caps = [c for c in (q.get("caps", [""])[0] or "").split(",") if c.strip()]
        return self._send(200, res.evaluate_client_capabilities(
            q.get("hostVersion", ["3.6.0.0"])[0],
            q.get("clientKind", ["mobile"])[0],
            q.get("clientVersion", [""])[0],
            declared_caps=caps,
        ))
    return self._send(404, {"error": "未知演练查询"})


def post_resilience(self, server, store, p, q, body):
    import agentchat_resilience as res
    try:
        if p.endswith("/switches"):
            with store.write_transaction():
                out = res.set_feature_switch_in_tx(store, str(body.get("featureKey") or ""), bool(body.get("enabled", True)))
            server_notify_refresh(server, "")
            return self._send(200, out)
        return self._send(404, {"error": "未知演练操作"})
    except ValueError as exc:
        return self._send(400, {"error": str(exc)})


def post_rooms_start(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    operation = p.rsplit("/", 1)[-1]
    if operation == "start":
        operation = "direct"
        body = dict(body)
        if not body.get("operationId"):
            legacy_key = json.dumps(body, sort_keys=True, ensure_ascii=False)
            body["operationId"] = "legacy_" + hashlib.sha256(legacy_key.encode()).hexdigest()
    try:
        result = store.collaboration.operate(rid, operation, body)
    except CollaborationError as e:
        return self._send(e.status, {"error": str(e)})
    if operation in ("begin", "direct", "exit-discussion") and not result.get("idempotent"):
        server.resume_room_session(rid)
    server.notify_new_message(rid)
    server.notify_push_pending(rid)
    server_notify_refresh(server, rid)
    return self._send(200, result)


def post_local_agents_refresh(self, server, store, p, q, body):
    from agentchat_integrations import discover_local_agents
    agents = discover_local_agents(force=True)
    probes = getattr(server, "probes", None)
    if probes is not None:
        with probes.lock:
            probes.local = agents
            probes.version += 1
        try:
            probes.wake.set()
        except Exception:
            pass
    return self._send(200, {"ok": True, "localAgents": agents, "checkedAt": now_ms()})


def post_models_probe(self, server, store, p, q, body):
    from agentchat_integrations import probe_local_models
    rid, aid = body.get("roomId", ""), body.get("agentId", "")
    client = body.get("clientId")
    member = next((m for m in store.members(rid)
                   if m["id"] == aid and m["clientType"] == client), None) if aid else None
    bridge = server.bridge_stat(aid, rid) if member else {}
    runtime = bridge.get("runtimeModel") if bridge.get("running") else ""
    result = probe_local_models(client, store.dirs(rid), runtime_model=runtime)
    from agentchat_winjob import resolve_cli_executable, split_cli_command
    from agentchat_integrations import LOCAL_AGENT_CATALOG
    cmd = (store.get_bridge_cfgs(rid).get(aid) or {}).get("cmd") if member else ""
    cmd = cmd or next((x.get("cli") for x in LOCAL_AGENT_CATALOG if x["id"]==client), "")
    try:
        result["cliFound"] = bool(cmd and resolve_cli_executable(split_cli_command(cmd)[0]))
    except (ValueError,OSError):
        result["cliFound"] = False
    from agentchat_integrations import check_cli_start
    result["cliStatus"] = check_cli_start(client, cmd, result["cliFound"])
    result["checkedAt"] = now_ms()
    if member:
        result["lastSuccess"] = server.access_evidence(rid, member)["successModel"]
    if isinstance(client, str) and isinstance(rid, str):
        key = (rid,client,aid if member else "",member["memberConfigVer"] if member else 0)
        sources = list(dict.fromkeys(m["source"] for m in result["models"]))
        server.model_checks[key] = dict(checkedAt=result["checkedAt"],cliStatus=result["cliStatus"],
                                        listSource="、".join(sources) or "无列表")
    return self._send(200, result)


def post_members_edit(self, server, store, p, q, body):
    rid, aid = body.get("roomId", ""), body.get("agentId", "")
    try:
        member = store.edit_wizard_member(rid, aid, body)
    except CollaborationError as e:
        return self._send(e.status, {"error": str(e)})
    if server.runner is not None:
        server.runner.stop_async(agent_id=aid, room_id=rid)
    server.notify_new_message(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "member": member})


def post_prefs(self, server, store, p, q, body):
    saved = store.save_prefs(body if isinstance(body, dict) else {})
    return self._send(200, {"ok": True, "prefs": saved})


def post_upload(self, server, store, p, q, body):
    try:
        result=files.upload(store,body.get("roomId"),body.get("filename") or "file.bin",body.get("dataBase64"))
        return self._send(200,result)
    except (OSError,ValueError,TypeError):
        return self._send(400,{"error":"请核对当前空间、目录及附件内容，最大 24 MiB"})


def post_open_file(self, server, store, p, q, body):
    rid = body.get("roomId")
    did = body.get("dirId")
    if did:
        try:
            target, _ = store.artifacts._workspace_file(rid, did, body.get("path"))
            resolved = str(target)
        except ArtifactError as exc:
            return self._send(exc.status, {"error": str(exc)})
        except OSError:
            return self._send(409, {"error": "当前工作原件已不可用"})
    else:
        resolved=files.resolve(body.get("path"),files.roots(store,rid))
    if not resolved:
        return self._send(404,{"error":"未找到文件或不在本空间授权目录内"})
    try:
        files.open_path(resolved,bool(body.get("reveal")))
        return self._send(200,{"ok":True,"path":resolved,"isDir":os.path.isdir(resolved)})
    except ValueError as exc:
        return self._send(403,{"error":str(exc)})
    except OSError:
        return self._send(409,{"error":"无法打开此文件"})


def post_run_options(self, server, store, p, q, body):
    rid=body.get("roomId","")
    if not store.room(rid):
        return self._send(404,{"error":"空间不存在"})
    try:
        with store.lock,store.conn:
            scope=body.get("scope","room")
            if p.endswith("/history"):
                delivery.history_copy(store,rid,body.get("jobId"))
            else:
                members_r = store.members(rid)
                target_m = next((m for m in members_r if m["id"] == scope), None)
                if scope != "room" and not target_m:
                    if not store.conn.execute("SELECT 1 FROM dispatch_jobs WHERE job_id=? AND room_id=? AND status='pending'", (scope, rid)).fetchone() or delivery.options(store.conn, rid, "fixed:" + scope):
                        return self._send(409, {"error": "仅可修改尚未领取的本空间任务"})
                prefs_v = delivery.validate(body.get("preferences", {}))
                if "evidenceRefs" in prefs_v and (scope == "room" or target_m):
                    raise ValueError("本次依据只作用于单次发送，不能设为默认")
                norm_note = ""
                if prefs_v.get("model") and target_m:
                    from agentchat_integrations import probe_local_models
                    from agentchat_winjob import configured_cli_model, cli_tool, split_cli_command
                    ct = (target_m.get("clientType") or "").strip().lower()
                    cfg_m = (store.get_bridge_cfgs(rid) or {}).get(target_m["id"]) or {}
                    tool = ""
                    try:
                        if cfg_m.get("cmd"):
                            tool = cli_tool(split_cli_command(cfg_m["cmd"])[0])
                    except Exception:
                        tool = ""
                    tool = {"workbuddy": "codebuddy", "codexpp": "codex"}.get(tool or ct, tool or ct)
                    known = []
                    if ct:
                        try:
                            pinfo = probe_local_models(ct) or {}
                            for it in (pinfo.get("models") or []):
                                mid_s = str(it.get("id") or it.get("name") or "").strip()
                                if mid_s:
                                    known.append(mid_s)
                        except Exception:
                            _diagnostics.failure()
                    raw_m = prefs_v["model"]
                    canon = configured_cli_model(tool, raw_m, known_models=known)
                    if canon and canon != raw_m:
                        prefs_v["model"] = canon
                        norm_note = f"已按本机探测清单自动规范化大小写：{raw_m} → {canon}"
                delivery.save(store.conn, rid, scope, prefs_v)
                return self._send(200, {"ok": True, "preferences": prefs_v, **({"note": norm_note} if norm_note else {})})
        return self._send(200, {"ok": True})
    except (ValueError,ArtifactError) as exc:
        return self._send(400,{"error":str(exc)})


def post_artifacts_register(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/register"):
            result = store.artifacts.register(
                rid, body, origin="human_relay" if body.get("relay") else "human",
                job=str(body.get("jobId") or ""),
                message=str(body.get("messageId") or ""))
        elif p.endswith("/decide"):
            result = store.artifacts.decide(
                rid, str(body.get("versionId") or ""), str(body.get("messageId") or ""),
                str(body.get("text") or ""), str(body.get("supersedes") or ""), body.get("acknowledgment"),
                decision_kind=body.get("decisionKind"),
                expected_sha256=str(body.get("expectedSha256") or ""),
            )
        elif p.endswith("/checklist"):
            if body.get("itemId"):
                result = store.artifacts.update_delivery_item(
                    rid,
                    str(body.get("itemId") or ""),
                    version_id=body.get("versionId") if "versionId" in body else None,
                    required=body.get("required") if "required" in body else None,
                    title=body.get("title") if "title" in body else None,
                )
            else:
                result = store.artifacts.create_delivery_item(
                    rid, str(body.get("title") or ""),
                    required=bool(body.get("required", True)),
                    job_id=str(body.get("jobId") or ""),
                    version_id=str(body.get("versionId") or ""),
                )
        elif p.endswith("/review-trials/override"):
            from agentchat_trial_series import record_override
            result = record_override(store, rid, body)
        elif p.endswith("/review-trials"):
            from agentchat_review_trials import apply
            result = apply(store, rid, body)
            if body.get("action") != "sheet" and not result.get("idempotent"):
                server_notify_refresh(server, rid)
        elif p.endswith("/review-links"):
            from agentchat_evidence_review import apply
            result = apply(store, rid, body)
            if body.get("action") not in ("preview", "previewSwap") and not result.get("idempotent"):
                server_notify_refresh(server, rid)
        elif p.endswith("/export"):
            if "versionIds" in body and (not isinstance(body["versionIds"], list) or not body["versionIds"]
                    or not all(isinstance(v, str) and v.strip() for v in body["versionIds"])):
                raise ArtifactError("请明确选择至少一个有效的已批准文件版本")
            result = store.artifacts.export_accepted(
                rid, str(body.get("targetDir") or ""),
                version_ids=body.get("versionIds") if isinstance(body.get("versionIds"), list) else None,
                include_evidence=body.get("includeEvidence") is True,
                preflight_stamp=str(body.get("preflightStamp") or "").strip(),
            )
        elif p.endswith("/cross-compare"):
            import agentchat_resilience as _res_sw
            if not _res_sw.is_feature_enabled(store, "office_evidence"):
                return self._send(503, {"error": "Word / Excel 只读证据核对开关已停用，已停止新建跨文件对照（历史留存快照仍可只读查看）", "code": "feature_disabled"})
            result = store.artifacts.cross_compare(
                rid,
                str(body.get("firstVersionId") or ""),
                str(body.get("secondVersionId") or ""),
                body.get("mappings") if isinstance(body.get("mappings"), list) else [],
            )
        elif p.endswith("/safe-write"):
            from pathlib import Path
            did = str(body.get("dirId") or "")
            rel = str(body.get("path") or "")
            directory = next((d for d in store.dirs(rid) if d["id"] == did), None)
            if not directory:
                return self._send(404, {"error": "映射目录不存在"})
            wd = store.artifacts._relative_path(rel)
            root = Path(directory["path"]).resolve(strict=True)
            target_p = root.joinpath(*wd.parts)
            if not target_p.resolve(strict=False).is_relative_to(root):
                return self._send(403, {"error": "目标文件超出空间目录"})
            # R10: 自动校验物理文件跨空间编辑租约；若被其他空间/尝试占用则强制生成独立安全副本，原文件绝不动！
            allow_rep = bool(body.get("allowReplace", False))
            lease_conflict = None
            import agentchat_resilience as _res_sw
            if _res_sw.is_feature_enabled(store, "scheduler"):
                import agentchat_scheduler as _sched
                with store.write_transaction():
                    lease_res = _sched.acquire_file_lease_in_tx(
                        store, rid, str(target_p),
                        str(body.get("agentId") or "human"), str(body.get("attemptId") or ""),
                        ttl_ms=15000,
                    )
                    if not lease_res.get("acquired"):
                        allow_rep = False
                        lease_conflict = lease_res
                    else:
                        _sched.release_file_lease_in_tx(store, rid, str(target_p), attempt_id=str(body.get("attemptId") or ""))
            result = files.safe_write_copy(
                target_p, str(body.get("content") or ""),
                base_sha256=str(body.get("baseSha256") or ""),
                allow_replace=allow_rep,
                copy_tag=str(body.get("copyTag") or ("冲突副本" if lease_conflict else "新稿")),
            )
            if lease_conflict:
                result["leaseConflict"] = lease_conflict
        else:
            which = body.get("which")
            if which not in ("working", "snapshot"):
                return self._send(400, {"error": "请选择工作原件或已留存版本"})
            version = str(body.get("versionId") or "")
            check = store.artifacts.working_status(rid, version)
            if which == "working" and check["state"] != "same" and body.get("acknowledgment") != check:
                return self._send(409, {"error": check["label"] + "，请刷新成果"})
            path = (store.artifacts.file(rid, version, working=True)
                    if which == "working" else store.artifacts.review_copy(rid, version))
            try:
                files.open_path(path)
            except ValueError as exc:
                return self._send(403,{"error":str(exc)})
            result = {"working": check}
        return self._send(200, {"ok": True, **result})
    except ArtifactError as exc:
        return self._send(exc.status, {"error": str(exc)})
    except OSError:
        return self._send(409, {"error": "无法访问成果文件"})


def post_prompts_hit(self, server, store, p, q, body):
    pid = (body.get("id") or "").strip()
    if pid:
        prefs = store.get_prefs()
        pu = dict(prefs.get("promptUsage") or {})
        pu[pid] = int(pu.get(pid) or 0) + 1
        store.save_prefs({"promptUsage": pu})
        return self._send(200, {"ok": True, "count": pu[pid]})
    return self._send(200, {"ok": False})


import threading

_ROOM_OP_LOCK = threading.Lock()


def _default_auto_workspace_dir(room_name, store, *, create=True):
    from pathlib import Path
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (room_name or "协作空间").strip()).strip(". _")[:48] or "协作空间"
    stamp = time.strftime("%Y%m%d")
    # Reserve a brand-new directory. Reusing a previous project by date/name
    # would also expose its files to new members and paired devices.
    import secrets
    folder_name = f"{stamp}_{safe}_{secrets.token_hex(4)}" if create else f"{stamp}_{safe}"
    docs_base = Path.home() / "Documents" / "AgentChatSpaces"
    fallback_base = Path(store.db_path).resolve().parent / "workspaces"
    if not create:
        base = docs_base if docs_base.parent.is_dir() else fallback_base
        return str(base / folder_name)
    target = None
    for base in (docs_base, fallback_base):
        try:
            cand = base / folder_name
            cand.mkdir(parents=True, exist_ok=False)
            if not ensure_workspace_output_dirs(str(cand)):
                continue
            target = cand
            break
        except OSError:
            continue
    if target is None:
        raise OSError("无法自动创建工作目录")
    return str(target)


def _create_room_idempotent(server, store, body):
    name = (body.get("name") or "").strip()
    if not name:
        return 400, {"error": "名称必填"}
    try:
        custom_mode = custom_mode_from_body(body)
    except CollaborationError as e:
        return e.status, {"error": str(e)}
    op_id = str(body.get("operationId") or "").strip()
    if op_id and not re.fullmatch(r"[-A-Za-z0-9_]{8,100}", op_id):
        return 400, {"error": "操作编号无效"}
    fp = hashlib.sha256(json.dumps({
        "name": name, "topic": body.get("topic", ""), "dir": (body.get("dir") or "").strip(),
        "autoDir": bool(body.get("autoDir")), "mode": body.get("mode", ""),
        "groupName": body.get("groupName", ""), "mobilePrivate": bool(body.get("mobilePrivate", False)),
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with _ROOM_OP_LOCK:
        if op_id:
            with store.lock:
                rec = store.conn.execute("SELECT value FROM meta WHERE key=?", ("room_op:" + op_id,)).fetchone()
            if rec:
                saved = json.loads(rec[0])
                if saved.get("fp") != fp:
                    return 409, {"error": "同一操作编号已用于其他空间配置"}
                existing = store.room(saved.get("roomId", ""))
                if existing:
                    return 200, {"room": existing, "replayed": True}
        dir_val = (body.get("dir") or "").strip()
        if not dir_val and body.get("autoDir"):
            try:
                dir_val = _default_auto_workspace_dir(name, store, create=True)
            except OSError as exc:
                return 409, {"error": str(exc)}
        room = store.create_room(
            name, body.get("topic", ""),
            dir_val,
            mode=body.get("mode", ""),
            group_name=body.get("groupName", ""),
            draft_prompt=body.get("draftPrompt", ""), custom_mode=custom_mode,
            mobile_private=bool(body.get("mobilePrivate", False)))
        if op_id:
            with store.write_transaction():
                store.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                    ("room_op:" + op_id, json.dumps({"fp": fp, "roomId": room["id"]}, ensure_ascii=False)),
                )
    if custom_mode and body.get("saveModePreset"):
        presets = dict(store.get_prefs().get("customRoomModes") or {})
        presets[custom_mode["name"]] = custom_mode["instructions"]
        store.save_prefs({"customRoomModes": presets})
    server_notify_refresh(server, room["id"])
    if getattr(server, "mobile", None) and not room.get("mobilePrivate"):
        server.mobile.publish_event("catalog_changed", room_id="", force=True)
    return 200, {"room": room}


def post_rooms(self, server, store, p, q, body):
    code, resp = _create_room_idempotent(server, store, body)
    return self._send(code, resp)


def post_rooms_auto_dir(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if body.get("previewOnly") or not rid:
        try:
            path = _default_auto_workspace_dir(
                body.get("name") or "新协作项目", store, create=True
            )
        except OSError as exc:
            return self._send(409, {"error": str(exc)})
        return self._send(200, {"ok": True, "path": path})
    try:
        with store.write_transaction():
            room = store.room(rid)
            if not room or room.get("archived"):
                return self._send(404, {"error": "空间已归档或不存在"})
            existing = store.dirs(rid)
            if existing:
                path = existing[0]["path"]
            else:
                path = _default_auto_workspace_dir(room["name"], store)
                store.add_dir(rid, path, "主目录", commit=False)
    except OSError as exc:
        return self._send(409, {"error": str(exc)})
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "path": path, "dirs": store.dirs(rid)})


def _quick_team_in_tx(store, rid, body, pool):
    from agentchat_core import SYSTEM_ID
    room = compose._room(store, rid)
    allow_edit = body.get("allowEdit") is True
    preset_name = body.get("preset") or "standard"
    roles = {
        "single": ["主笔"],
        "duo": ["主笔", "挑刺者"],
        "standard": ["主笔", "核对员", "挑刺者"],
        "verify": ["核对员甲", "核对员乙"],
    }.get(preset_name)
    if roles is None:
        raise compose.ComposeError("团队类型无效")
    op_id = str(body.get("operationId") or "").strip()
    if op_id:
        op_id = compose._request(op_id)
        fp = compose._fingerprint({
            "rid": rid, "preset": preset_name, "allowEdit": allow_edit,
            "autoDir": bool(body.get("autoDir", True)),
        })
        prev = compose._receipt(store.conn, rid, "desktop-quick-team", op_id, fp)
        if prev:
            return {**prev, "replayed": True}
    dirs = store.dirs(rid)
    if not dirs and body.get("autoDir", True):
        directory = _default_auto_workspace_dir(room["name"], store)
        store.add_dir(rid, directory, "主目录", commit=False)
        dirs = store.dirs(rid)
    existing = store.members(rid)
    names = {m["name"].casefold() for m in existing}
    saved = store.conn.execute("SELECT lead_id FROM room_collaboration WHERE room_id=?", (rid,)).fetchone()
    current = (saved[0] if saved else "") or ""
    lead = current or next((m["id"] for m in existing if m.get("isLead")), "")
    added, upgraded, setup = [], [], []
    used_clients = {m.get("clientType") for m in existing if m.get("clientType") and m.get("listenMode") != "unconfirmed"}
    for idx, role in enumerate(roles):
        same = next((m for m in existing if (m.get("role") or "").strip() == role), None)
        if same:
            if role in ("主笔", "核对员甲") and not lead:
                lead = same["id"]
            if same.get("listenMode") == "unconfirmed":
                # 37-04: 首次探测失败后重试，复用已有空位并补齐刚发现的可用客户端
                cand_local = next((c for c in pool if c["id"] not in used_clients), None) or (pool[idx % len(pool)] if pool else None)
                if cand_local and preset_name != "verify" or (cand_local and preset_name == "verify" and cand_local["id"] not in used_clients):
                    client = cand_local["id"]
                    used_clients.add(client)
                    store.set_member_client(rid, same["id"], client, f"{role}-{room['name']}", "", commit=False)
                    code, res = store.dispatch.configure_member_listen(
                        rid, same["id"], listen_mode="headless_cli", trigger_policy="mention",
                        is_lead=(role in ("主笔", "核对员甲") and not lead),
                        cli_allow_edit=bool(allow_edit and dirs), cli_allow_exec=False, commit=False)
                    if code == 200:
                        preset_c, cmd_c = CLI_CLIENT_PRESETS[client]
                        store.save_bridge_cfg(same["id"], dict(preset=preset_c, cmd=cmd_c, trigger="mention", autoStart=True),
                                              rid=rid, commit=False)
                        upgraded.append(same["name"])
                        continue
                setup.append(same["name"])
            continue
        if preset_name == "verify":
            # 37-04: 独立核对至少两位独立成员，优先分配不同客户端，不足时留待接入绝不合二为一
            local = next((c for c in pool if c["id"] not in used_clients), None)
            if local:
                used_clients.add(local["id"])
        else:
            local = pool[idx % len(pool)] if pool else None
        client = local["id"] if local else ""
        base = f"{role}-{local['name']}" if local else role
        name, seq = base, 1
        while name.casefold() in names:
            seq += 1
            name = f"{base}-{seq}"
        names.add(name.casefold())
        person, _, new = store.upsert_agent(name, role, rid, commit=False)
        if not new:
            raise compose.ComposeError("成员已变化，请刷新后再试",409)
        aid = person["id"]
        store.set_member_client(rid, aid, client, f"{role}-{room['name']}", "", commit=False)
        mode = "headless_cli" if local else "unconfirmed"
        code, res = store.dispatch.configure_member_listen(
            rid, aid, listen_mode=mode, trigger_policy="mention", is_lead=(role in ("主笔", "核对员甲") and not lead),
            cli_allow_edit=bool(local and allow_edit and dirs), cli_allow_exec=False, commit=False)
        if code != 200:
            raise compose.ComposeError(res.get("error", "成员接入失败"),code)
        if local:
            preset, cmd = CLI_CLIENT_PRESETS[client]
            store.save_bridge_cfg(aid, dict(preset=preset, cmd=cmd, trigger="mention", autoStart=True),
                                  rid=rid, commit=False)
        else:
            setup.append(name)
        if role in ("主笔", "核对员甲") and not lead:
            lead = aid
        added.append(dict(agentId=aid, name=name, role=role, clientType=client, pid=None, listenMode=mode))
    # Choosing a new lead during an ongoing discussion can invalidate its draft
    # or re-route earlier messages. A setup action must not do either.
    if lead and not current and not store.collaboration.discussing(rid):
        store.collaboration.operate(rid, "lead", dict(agentId=lead, operationId=f"quick_lead_{rid}_{lead}"))
        current = lead
    message = (
        f"已补齐 {len(added)} 名成员" + (f"、升级 {len(upgraded)} 名待接入成员" if upgraded else "") + "，收到任务时自动启动。"
        if (added or upgraded) else "已有对应角色，原配置已保留。"
    )
    if setup:
        message = "待接入：" + "、".join(setup) + "。请在成员设置中选择 A、B 或 C。"
    if added:
        store._insert_message_in_tx(rid,"system",SYSTEM_ID,"系统",
                                    "团队成员：" + "、".join(m["name"] for m in added) + "。" + message,
                                    create_jobs=False)
    result = dict(ok=True, added=added, upgraded=upgraded, leadId=current, needsSetup=setup,
                  dir=dirs[0]["path"] if dirs else "", message=message, preset=preset_name,
                  minQualifiedRequired=(2 if preset_name == "verify" else 1))
    if op_id:
        return compose._remember(store.conn, rid, "desktop-quick-team", op_id, fp, result)
    return result


def _discover_quick_pool(force=False):
    from agentchat_integrations import discover_local_agents
    order = ("workbuddy","codex","claude","gemini","grok","deepseek","codebuddy","codexpp")
    found = {a["id"]:a for a in discover_local_agents(force=force) if a.get("cliFound")}
    pool, commands = [], set()
    for key in order:
        if key in found and CLI_CLIENT_PRESETS[key][1] not in commands:
            pool.append(found[key])
            commands.add(CLI_CLIENT_PRESETS[key][1])
    return pool


def post_rooms_quick_team(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    pool = _discover_quick_pool(force=bool(body.get("forceDiscover")))
    try:
        with store.write_transaction():
            data = _quick_team_in_tx(store, rid, body, pool)
    except (compose.ComposeError, CollaborationError, OSError) as exc:
        return self._send(getattr(exc, "status", 409), {"error": str(exc)})
    if data.get("added") and not data.get("replayed"):
        server.notify_new_message(rid)
    server_notify_refresh(server, rid)
    return self._send(200, data)


def post_rooms_quick_setup(self, server, store, p, q, body):
    """37-04 原子幂等快速建空间+组队：快速双击或探测失败重试只产生一个空间与一组岗位。"""
    rid = (body.get("roomId") or "").strip()
    op_id = str(body.get("operationId") or "").strip()
    if op_id and not re.fullmatch(r"[-A-Za-z0-9_]{8,100}", op_id):
        return self._send(400, {"error": "操作编号无效"})
    room = None
    replayed_room = False
    if rid:
        room = store.room(rid)
        if not room or room.get("archived"):
            return self._send(404, {"error": "空间不存在或已归档"})
    else:
        room_body = dict(body)
        if op_id:
            room_body["operationId"] = op_id
        code, rdata = _create_room_idempotent(server, store, room_body)
        if code != 200:
            return self._send(code, rdata)
        room = rdata["room"]
        rid = room["id"]
        replayed_room = bool(rdata.get("replayed"))
    pool = _discover_quick_pool(force=bool(body.get("forceDiscover")))
    qt_body = {
        "roomId": rid,
        "preset": body.get("preset") or "standard",
        "allowEdit": body.get("allowEdit") is True,
        "autoDir": body.get("autoDir", True),
    }
    if op_id and not body.get("retryMissingOnly"):
        qt_body["operationId"] = ("qt_" + op_id)[:96]
    try:
        with store.write_transaction():
            qt_data = _quick_team_in_tx(store, rid, qt_body, pool)
    except (compose.ComposeError, CollaborationError, OSError) as exc:
        return self._send(getattr(exc, "status", 409), {"error": str(exc), "room": room})
    if qt_data.get("added") and not qt_data.get("replayed"):
        server.notify_new_message(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {
        "ok": True,
        "room": store.room(rid) or room,
        "replayedRoom": replayed_room,
        **qt_data,
    })


def get_onboarding_preflight(self, server, store, p, q, body):
    from agentchat_onboarding import classify_preflight
    rid = (q.get("room", [""])[0] or "").strip()
    room_name = (q.get("name", [""])[0] or "").strip()
    scenario = (q.get("scenario", [""])[0] or "").strip()
    try:
        sources_count = max(0, int(q.get("sources", ["0"])[0] or 0))
        version_count = max(0, int(q.get("versions", ["0"])[0] or 0))
    except ValueError:
        return self._send(400, {"error": "材料计数无效"})
    planned_dir = _default_auto_workspace_dir(room_name or "新协作项目", store, create=False)
    data = classify_preflight(
        server, store, rid=rid, room_name=room_name, scenario=scenario,
        sources_count=sources_count, version_count=version_count, planned_dir=planned_dir,
    )
    return self._send(200, data)


def post_onboarding_demo(self, server, store, p, q, body):
    from agentchat_onboarding import run_local_demo
    action = (body.get("action") or "start").strip()
    draft_text = str(body.get("draftText") or "")
    return self._send(200, run_local_demo(action=action, draft_text=draft_text))


def post_memory_retry(self, server, store, p, q, body):
    from agentchat_recovery import retry_memory_job
    keys = ("roomId", "jobId", "attemptId", "expectedStamp")
    if not all(isinstance(body.get(k), str) and body[k].strip() for k in keys):
        return self._send(400, {"error": "请先核对派单、当前尝试和适用记忆。"})
    rid = body["roomId"]
    code, result = retry_memory_job(store, rid, body["jobId"], body["attemptId"], now_ms(), body,
                                    request_id=str(body.get("requestId") or ""))
    if code == 200 and not result.get("idempotent"):
        server.notify_queue_resumed(rid)
        server_notify_refresh(server, rid)
    return self._send(code, result)


def post_provider_retry(self, server, store, p, q, body):
    from agentchat_recovery import retry_provider_job
    keys=("roomId","jobId","attemptId")
    if body.get("confirmedNotExecuted") is not True or not all(isinstance(body.get(x),str) and body[x] for x in keys):
        return self._send(400,{"error":"请先核实原任务未执行，避免重复操作。"})
    rid,job,attempt=(body[x] for x in keys)
    code,result=retry_provider_job(store,rid,job,attempt,now_ms(),request_id=str(body.get("requestId") or ""))
    if code==200 and not result.get("idempotent"):
        server.notify_queue_resumed(rid)
        server_notify_refresh(server,rid)
    return self._send(code,result)


def post_provider_resume(self, server, store, p, q, body):
    from agentchat_provider import resume
    keys=("roomId","agentId","attemptId")
    if not all(isinstance(body.get(x),str) and body[x].strip() for x in keys):
        return self._send(400, {"error":"请刷新后核对当前成员和任务。"})
    rid,aid,attempt=(body[x] for x in keys)
    code,result=resume(store,rid,aid,attempt,now_ms(),body.get("queueStamp"),
                       request_id=str(body.get("requestId") or ""))
    if code==200 and not result.get("idempotent"):
        server.notify_queue_resumed(rid)
        server_notify_refresh(server,rid)
    return self._send(code,result)


def get_project_review(self, server, store, p, q, body):
    import agentchat_project_review as pr
    from agentchat_meter import project_usage
    from agentchat_recovery import diagnose_job_recovery
    rid = (q.get("room", [""])[0] or "").strip()
    try:
        if p.endswith("/project/inbox"):
            if rid and not store.room(rid):
                return self._send(404, {"error": "空间不存在"})
            return self._send(200, pr.project_inbox(store, rid))
        if not rid or not store.room(rid):
            return self._send(404, {"error": "空间不存在"})
        if p.endswith("/project/review360"):
            import agentchat_review360 as review360
            return self._send(200, review360.get(store,rid,q.get("view",["table"])[0]))
        if p.endswith("/project/impact"):
            return self._send(200, pr.impact_inventory(store, rid))
        if p.endswith("/project/suggestions"):
            return self._send(200, pr.suggest_evidence_links(
                store, rid, **{key: q[key][0] for key in ("snapshot", "scanLimit", "offset", "artifactId", "kind") if key in q}))
        if p.endswith("/project/usage"):
            return self._send(200, project_usage(store, rid))
        if p.endswith("/jobs/recovery-diagnosis"):
            return self._send(200, diagnose_job_recovery(store, rid, (q.get("jobId", [""])[0] or "").strip()))
        return self._send(404, {"error": "未知项目复核接口"})
    except ArtifactError as exc:
        return self._send(exc.status, {"error": str(exc)})


def post_project_review(self, server, store, p, q, body):
    import agentchat_project_review as pr
    rid = str(body.get("roomId") or body.get("room") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    try:
        if p.endswith("/project/review360"):
            import agentchat_review360 as review360
            try:
                res = review360.apply(store,rid,body)
            except OSError as exc:
                import agentchat_log
                agentchat_log.failure()
                code = getattr(exc, "winerror", None) or exc.errno
                return self._send(409, {"error":f"无法读写工作目录（系统错误 {code}），请检查文件权限和可用空间"})
            if body.get("action") == "issue":
                server_notify_refresh(server,rid)
            return self._send(200,res)
        if p.endswith("/project/feedback-to-issue"):
            res = pr.convert_feedback_to_issue(store, rid, body)
            if not res.get("idempotent"):
                server_notify_refresh(server, rid)
            return self._send(200, res)
        if p.endswith("/project/remediation-review"):
            res = pr.review_remediation_issue(store, rid, body)
            server_notify_refresh(server, rid)
            return self._send(200, res)
        if p.endswith("/project/suggestions/reject"):
            res = pr.reject_evidence_suggestion(store, rid, body)
            return self._send(200, res)
        if p.endswith("/dispatch/compare-plans"):
            return self._send(200, pr.compare_dispatch_plans(store, rid, body))
        return self._send(404, {"error": "未知项目复核操作"})
    except ArtifactError as exc:
        return self._send(exc.status, {"error": str(exc)})
    except ValueError as exc:
        return self._send(400, {"error": str(exc)})


def post_jobs_fix_model_retry(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    from agentchat_recovery import reset_models
    seen = body.get("attemptIds")
    if seen is not None and (not isinstance(seen, list) or not all(isinstance(a, str) for a in seen)):
        return self._send(400, {"error": "请刷新任务列表后重试"})
    result = reset_models(store, rid, (body.get("jobId") or "").strip(),
                          set(seen) if seen is not None else None, now_ms())
    if result["retried"]:
        server.notify_new_message(rid)
        server_notify_refresh(server, rid)
    return self._send(200, result)


def post_rooms_mobile_private(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    priv = bool(body.get("mobilePrivate", False))
    room = store.set_room_mobile_private(rid, priv)
    if priv and server.mobile.desktop_focus and server.mobile.desktop_focus.get("roomId") == rid:
        server.mobile.desktop_focus = None
    server.mobile.publish_event("rights_changed" if priv else "catalog_changed",
                                room_id="" if priv else rid, force=True)
    return self._send(200, {"ok": True, "room": room})


def post_rooms_patrol(self, server, store, p, q, body):
    rid = (body.get("roomId") or body.get("room") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    timeout_sec = body.get("timeoutSec")
    if timeout_sec is not None:
        try:
            timeout_sec = max(0.0, float(timeout_sec))
        except (TypeError, ValueError):
            return self._send(400, {"error": "timeoutSec 无效"})
    from agentchat_lead_patrol import room_member_statuses
    snap = room_member_statuses(server, store, rid)
    alert = server.lead_patrol.check_room_now(rid, timeout_sec=timeout_sec) if getattr(server, "lead_patrol", None) else None
    return self._send(200, {"ok": True, "status": snap, "alert": alert})


def post_rooms_pause(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    paused = store.set_room_paused(rid, bool(body.get("paused")))
    if paused:
        server.clear_room_progress(rid)
    with server.cond:
        server.cond.notify_all()
    if paused and server.runner is not None:
        server.runner.stop_async(
            room_id=rid,
            on_done=lambda: server_notify_refresh(server, rid))
    store.add_system_message(
        rid, "⏸ 本群已熔断暂停：仅暂停当前对话的参与对象"
        if paused else "▶ 本群已恢复运行")
    server_notify_refresh(server, rid)
    server.notify_new_message(rid)
    return self._send(200, {"ok": True, "roomPaused": paused})


def post_rooms_draft(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    r = store.set_room_draft(rid, body.get("draftPrompt", ""))
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "room": r})


def post_members_meta(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    aid = body.get("agentId", "")
    ok = store.set_member_client(
        rid, aid, body.get("clientType"), body.get("convTitle"))
    if ok:
        server_notify_refresh(server, rid)
    return self._send(200, {"ok": ok})


def post_agents_probe(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    aid = body.get("agentId", "")
    from agentchat_integrations import probe_agent_liveness
    m = next((x for x in store.members(rid) if x["id"] == aid), None)
    if not m:
        return self._send(404, {"error": "不在该群"})
    lv = probe_agent_liveness(aid, rid, server, store, m.get("clientType", ""))
    return self._send(200, {"ok": True, "liveness": lv})


def post_agents_wake(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    aid = body.get("agentId", "")
    rm = store.room(rid)
    m = next((x for x in store.members(rid) if x["id"] == aid), None)
    if not rm or not m:
        return self._send(404, {"error": "房间或 Agent 不存在"})
    # 先按监听模式分流：模式 B 严禁在旧唤醒入口清除暂停、恢复会话或拉起遗留 CLI
    mc_w = store.dispatch.member_config(rid, aid) or {}
    lmode_w = (mc_w.get("listenMode") or "long_poll").strip()
    if body.get("wakeOnly"):
        if store.global_paused() or store.get_agent_guard(rid, aid).get("paused"):
            return self._send(200, {"ok": True, "readiness": "manual"})
        if lmode_w == "long_poll" and server.get_active_polls(aid, rid):
            return self._send(200, {"ok": True, "readiness": "ready"})
        if lmode_w != "headless_cli":
            from agentchat_integrations import LOCAL_AGENT_CATALOG, wake_local_agent
            client = m.get("clientType") or ""
            if not any(a["id"] == client for a in LOCAL_AGENT_CATALOG):
                return self._send(200, {"ok": True, "readiness": "manual"})
            result = wake_local_agent(client)
            return self._send(200, {"ok": result["ok"],
                                   "readiness": "manual" if result["ok"] else "failed"})
        if server.runner is not None:
            running = server.runner.status(aid, room_id=rid) or {}
            if running.get("running"):
                return self._send(200, {"ok": True, "readiness": "ready"})
        if not (store.get_bridge_cfgs(rid).get(aid) or {}).get("cmd"):
            return self._send(200, {"ok": True, "readiness": "manual"})
    dirs = store.dirs(rid)
    pdir = dirs[0]["path"] if dirs else ""
    conv_title = m.get("convTitle") or ("%s-%s" % (m.get("role") or m["name"], rm["name"]))
    if lmode_w == "window_push":
        from agentchat_integrations import wake_local_agent
        ct = (body.get("clientType") or m.get("clientType") or "").strip()
        if not ct:
            low = m["name"].lower()
            for k in ("workbuddy", "codexpp", "codex", "antigravity", "doubao", "grok", "deepseek", "claude"):
                if k in low or (k == "doubao" and "豆包" in m["name"]):
                    ct = k
                    break
        wake_prompt = (
            "【模式 B 桌面窗口唤醒 · 对话：%s】\n"
            "你是群「%s」的「%s」（角色：%s%s）%s。\n"
            "请仅处理当前这一次任务，完成后直接结束回答休息，严禁启动 /api/wait_mention 或任何后台轮询脚本！"
        ) % (conv_title, rm["name"], m["name"], m.get("role") or "协作者",
             (" · 模型：" + m["model"]) if m.get("model") else "",
             ("（项目目录：" + pdir + "）") if pdir else "")
        clip_text = body.get("clipText") or wake_prompt
        res_w = {"ok": True, "action": "window_push_notice",
                 "message": "模式 B 成员仅做窗口激活/引导复制，未修改暂停状态，未启动后台 CLI"}
        if ct:
            res_w = wake_local_agent(
                ct, project_dir=pdir if body.get("openProject") else "",
                clip_text=clip_text, conv_title=conv_title)
        return self._send(200, {
            "ok": True,
            "action": res_w.get("action") or "window_push_notice",
            "listenMode": "window_push",
            "clientType": ct,
            "wakePrompt": wake_prompt,
            "message": res_w.get("message") or "模式 B 成员已提示窗口激活，未启动后台 CLI"})
    c = (store.get_bridge_cfgs().get(rid + ":" + aid) or {})
    cmd_w = (c.get("cmd") or "").strip()
    preset_w = (c.get("preset") or "").strip()
    if lmode_w == "headless_cli" and not cmd_w:
        return self._send(409, {"error": "请先在本空间的成员设置中保存启动命令"})
    # 非模式 B：清除暂停与结束标记
    store.set_agent_guard(rid, aid, paused=False)
    store.set_room_paused(rid, False)
    server.resume_room_session(rid)
    # 1. 仅模式 A (headless_cli) 直接启动/重启本空间托管 bridge
    if lmode_w == "headless_cli" and cmd_w:
        store.save_bridge_cfg(
            aid,
            {**c, "preset": preset_w, "cmd": cmd_w,
             "trigger": c.get("trigger") or mc_w.get("triggerPolicy") or "mention",
             "autoStart": True},
            rid=rid)
    if lmode_w == "headless_cli" and server.runner is not None and cmd_w:
        store.dispatch.expire_stale_claims(rid, aid)
        res_st = server.runner.start(
            rid, aid, cmd_w, preset=preset_w,
            trigger=c.get("trigger") or mc_w.get("triggerPolicy") or "mention",
            cooldown=c.get("cooldown", 0),
            hop_limit=c.get("hopLimit", 0),
            max_reply=c.get("maxReply", 0),
            resume=bool(c.get("resume")),
            cli_allow_edit=body.get("cliAllowEdit") if "cliAllowEdit" in body else None,
            cli_allow_exec=body.get("cliAllowExec") if "cliAllowExec" in body else None)
        server.notify_new_message(rid)
        server_notify_refresh(server, rid)
        unk_n = len([x for x in store.dispatch.list_jobs(rid, status_filter="sent_unknown") if x["agentId"] == aid])
        extra = "（检测到 %d 条发送状态未知的任务，请先在「待我处理」核实，避免重复执行）" % unk_n if unk_n else ""
        return self._send(200, {
            "ok": True, "action": "bridge_restarted",
            "readiness": "ready",
            "pid": res_st.get("pid"),
            "message": "已启动/重启 %s 的模式 A 后台托管进程 (PID %s)%s" % (
                m["name"], res_st.get("pid", "-"), extra)})
    # 2. 模式 C（或兼容轮询）：唤醒/激活对应窗口并返回带统一 consumerId=win 的唤醒续接指令
    from agentchat_integrations import wake_local_agent
    ct = (body.get("clientType") or m.get("clientType") or "").strip()
    if not ct:
        # 尝试根据名字自动推断客户端类型
        low = m["name"].lower()
        for k in ("workbuddy", "codexpp", "codex", "antigravity", "doubao", "grok", "deepseek", "claude"):
            if k in low or (k == "doubao" and "豆包" in m["name"]):
                ct = k
                break
    tok = store.agent_token(aid, rid) or "<token>"
    base = "http://127.0.0.1:%d" % server.port
    pt_w = int(mc_w.get("pollTimeout") or 55)
    mt_w = 52 if pt_w == 45 else (pt_w + 10)
    wake_prompt = (
        "【唤醒并监听 · 对话：%s】\n"
        "请继续作为「%s」（角色：%s%s）恢复监听 AgentChat 群「%s」"
        "%s。\n"
        "无需重新 /api/pair！请先停止之前可能残留的后台死循环脚本（如 poll.mjs），然后按以下「单次短阻塞等待→唤醒即处理」协议工作：\n"
        "1) 阻塞等待被 @（单次等待 %d 秒，客户端上限 %d 秒；被 @ 时服务端立刻返回并唤醒你）：\n"
        "   curl -s --max-time %d -H \"Authorization: Bearer %s\" \"%s/api/wait_mention?room=%s&after=%d&timeout=%d&protocolVer=2&consumerId=win\"\n"
        "2) 后续每个 POST 请求也要使用上述 Authorization 请求头，禁止把令牌放进网址、正文或日志。领取任务后先确认开始执行。若有 pipelineInput，使用其中上一步的正文。POST %s/api/dispatch/start {\"room\":\"%s\",\"jobId\":\"<jobId>\",\"attemptId\":\"<attemptId>\",\"consumerId\":\"win\"}\n"
        "3) 同步可公开的进展摘要（不含私密推理和凭据）（人类在底部实时卡片可见，不占其他成员 token）：\n"
        "   POST %s/api/progress {\"room\":\"%s\",\"step\":\"正在核对核心数据...\",\"thought\":\"核查依据...\",\"append\":true}\n"
        "4) 正式回帖（携带 jobId 与 attemptId；请在 thought 字段放入可公开的进展摘要（不含私密推理和凭据），text 保持精炼结论）：\n"
        "   POST %s/api/messages {\"room\":\"%s\",\"jobId\":\"<jobId>\",\"attemptId\":\"<attemptId>\",\"text\":\"结论与依据...\",\"thought\":\"核查要点与依据...\"}\n"
        "5) 每次回帖完毕（或返回 triggered=false 超时）后，立刻用最新的 lastSeq 再执行 1 次上面的 /api/wait_mention 保持待命。\n"
        "【重要红线】\n"
        "- ❌ 严禁滥用 @我！除「需要人类拍板决策 / 需要人类提供材料或授权 / 由核心牵头角色正式交付最终成果或结论 / 牵头人核查发现被派单角色离线、未启动、已暂停或迟迟未响应需人类协助唤醒」4 种情况外，严禁在正文里写 @我！\n"
        "- 📄 交付最终成果时必须按标准格式输出：先给核心结论，再给出完整成果文件路径链接（如 `[文件名](file:///完整路径)`）方便人类一键打开，且正文引用同事不加 @。\n"
        "- 🤫 一旦核心牵头角色已向 @我 交付最终结论，其余所有角色必须保持静默，严禁再附和（收到/同意）或另提新观点，直至人类发出新指令！\n"
        "- ❌ 禁止写后台 while(true) 死循环脚本把 @ 消息吞进本地文件！\n"
        "- 只要返回 \"stop\":true / \"paused\":true 或连续 2 次连不上服务端，立刻停止监听。"
    ) % (conv_title, m["name"], m.get("role") or "协作者",
         (" · 指定模型：" + m["model"]) if m.get("model") else "",
         rm["name"],
         ("（项目目录：" + pdir + "）") if pdir else "",
         pt_w, mt_w, mt_w, tok, base, rid, m.get("lastRead") or 0, pt_w,
         base, rid,
             base, rid,
             base, rid)
    from agentchat_integrations import (
        set_win_clipboard, wake_local_agent)
    clip_payload = (body.get("clipText") or "").strip() or wake_prompt
    set_win_clipboard(clip_payload)
    res = wake_local_agent(
        ct, project_dir=pdir, conv_title=conv_title,
        open_project=bool(body.get("openProject")),
        clip_text=clip_payload) if ct else {
        "ok": False, "action": "copy_only",
        "message": "未绑定客户端，已将唤醒续接指令写入系统剪贴板"}
    res["wakePrompt"] = clip_payload
    res["clipboardWritten"] = True
    res["convTitle"] = conv_title
    res["clientType"] = ct
    return self._send(200, res)


def post_token_monitor_open(self, server, store, p, q, body):
    from agentchat_integrations import launch_token_monitor
    return self._send(200, launch_token_monitor())


def post_rooms_dir(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    d = (body.get("dir") or "").strip()
    old_dirs = store.dirs(rid)
    if not old_dirs:
        if d:
            store.add_dir(rid, d, "主目录")
    else:
        if d:
            store.update_dir(old_dirs[0]["id"], path=d)
        else:
            for x in old_dirs:
                store.remove_dir(rid, x["id"])
    store.set_room_dir(rid, d)
    server_notify_refresh(server, rid)
    return self._send(200, {"room": store.room(rid),
                            "dirs": store.dirs(rid)})


def post_rooms_dirs_add(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    d = store.add_dir(rid, body.get("path", ""),
                      body.get("label", ""))
    if not d:
        return self._send(400, {"error": "路径为空或已存在"})
    label = d["label"] or "目录"
    store.add_system_message(
        rid, "📁 目录变更：新增%s「%s」（当前共 %d 个目录，"
        "Agent 请以最新目录为准）" % (
            label, d["path"], len(store.dirs(rid))))
    server_notify_refresh(server, rid)
    server.notify_new_message(rid)
    return self._send(200, {"dir": d,
                            "dirs": store.dirs(rid)})


def post_rooms_dirs_remove(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    path = body.get("path", "")
    ok = store.remove_dir(rid, body.get("dirId", ""))
    if ok:
        store.add_system_message(
            rid, "📁 目录变更：移除「%s」（当前共 %d 个目录，"
            "Agent 请以最新目录为准）" % (
                path or body.get("dirId", ""),
                len(store.dirs(rid))))
        server_notify_refresh(server, rid)
        server.notify_new_message(rid)
    return self._send(200, {"ok": ok,
                            "dirs": store.dirs(rid)})


def post_rooms_dirs_update(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    ok = store.update_dir(body.get("dirId", ""),
                          body.get("path"),
                          body.get("label"))
    if ok:
        store.add_system_message(
            rid, "📁 目录变更：调整为 %s（Agent 请以最新目录为准）"
            % "、".join("「%s」" % x["path"]
                        for x in store.dirs(rid)) or "（空）")
        server_notify_refresh(server, rid)
        server.notify_new_message(rid)
    return self._send(200, {"ok": ok,
                            "dirs": store.dirs(rid)})


def _task_submission(self, server, store, body, existing=False):
    try:
        result = tasks.desktop(store, body, existing=existing)
    except compose.ComposeError as err:
        return self._send(err.status, {"error": str(err), "code": err.code})
    if not result.get("replayed"):
        rid = result["task"]["roomId"]
        server_notify_refresh(server, rid)
        server.notify_new_message(rid)
        if result["jobIds"]:
            server.notify_push_pending(rid)
    return self._send(200, result)


def post_tasks(self, server, store, p, q, body):
    return _task_submission(self, server, store, body)


def post_tasks_update(self, server, store, p, q, body):
    r = store.update_task(
        body.get("taskId", 0),
        assignee=body.get("assignee"),
        status=body.get("status"))
    if not r:
        return self._send(404, {"error": "任务不存在"})
    server_notify_refresh(server, r["roomId"])
    return self._send(200, {"task": r})


def post_tasks_dispatch(self, server, store, p, q, body):
    return _task_submission(self, server, store, body, existing=True)


def post_tasks_toggle(self, server, store, p, q, body):
    r = store.toggle_task(body.get("taskId", 0))
    if not r:
        return self._send(404, {"error": "任务不存在"})
    rid2 = r["roomId"]
    store.add_system_message(
        rid2, "📋 任务 #%d 已%s"
        % (r["id"], "完成" if r["done"] else "重新打开"))
    server_notify_refresh(server, rid2)
    server.notify_new_message(rid2)
    return self._send(200, {"task": r})


def post_tasks_delete(self, server, store, p, q, body):
    ok = store.delete_task(body.get("taskId", 0))
    return self._send(200, {"ok": ok})


def post_tasks_clear(self, server, store, p, q, body):
    n = store.clear_done_tasks(body.get("roomId", ""))
    return self._send(200, {"removed": n})


def post_guard_pause_all(self, server, store, p, q, body):
    paused = store.set_global_paused(bool(body.get("paused")))
    if paused:
        server.clear_room_progress()
    with server.cond:
        server.cond.notify_all()
    rid2 = body.get("roomId", "")
    if paused and server.runner is not None:
        server.runner.stop_async(
            on_done=(lambda: server_notify_refresh(server, rid2))
            if rid2 else None)
    if not paused:
        server.wake_pending_rooms()
    if rid2 and store.room(rid2):
        store.add_system_message(
            rid2, "🛑 全局已暂停：所有 Agent 已停止（保护 token）"
            if paused else "▶ 全局已恢复：Agent 可继续响应 @")
        server_notify_refresh(server, rid2)
        server.notify_new_message(rid2)
    return self._send(200, {"ok": True, "globalPaused": paused})


def post_guard_agent(self, server, store, p, q, body):
    rid2 = body.get("roomId", "")
    aid = body.get("agentId", "")
    if not store.room(rid2):
        return self._send(404, {"error": "群不存在"})
    g = store.set_agent_guard(
        rid2, aid,
        paused=body.get("paused"),
        max_calls_hour=body.get("maxCallsHour"),
        max_tokens_room=body.get("maxTokensRoom"))
    with server.cond:
        server.cond.notify_all()
    if g.get("paused") and server.runner is not None:
        server.runner.stop_async(
            agent_id=aid, room_id=rid2,
            on_done=lambda: server_notify_refresh(server, rid2))
    if not g.get("paused"):
        server.request_wake(rid2)
    server_notify_refresh(server, rid2)
    return self._send(200, {"ok": True, "guard": g})


def post_members_rotate_token(self, server, store, p, q, body):
    rid2 = (body.get("roomId") or "").strip()
    aid = (body.get("agentId") or "").strip()
    if body.get("all"):
        if rid2 and not store.room(rid2):
            return self._send(404, {"error": "群不存在"})
        if server.runner is not None:
            server.runner.stop_async(room_id=rid2 or None)
        rotated = store.rotate_all_legacy_tokens(rid2 or None)
        with server.cond:
            server.cond.notify_all()
        if rid2:
            server_notify_refresh(server, rid2)
        return self._send(200, {
            "ok": True, "count": len(rotated),
            "rotated": rotated})
    if not rid2 or not store.room(rid2):
        return self._send(404, {"error": "群不存在"})
    member_config = store.dispatch.member_config(rid2, aid) or {}
    if member_config.get("listenMode") == "window_push" and member_config.get("pushHandoff") == "text":
        return self._send(403, {"error": "纯文本成员不使用凭据"})
    new_tok = store.rotate_member_token(rid2, aid)
    if not new_tok:
        return self._send(404, {"error": "该成员不在当前空间"})
    if server.runner is not None:
        server.runner.stop_async(
            agent_id=aid, room_id=rid2,
            on_done=lambda: server_notify_refresh(server, rid2))
    with server.cond:
        server.cond.notify_all()
    server_notify_refresh(server, rid2)
    return self._send(200, {
        "ok": True, "roomId": rid2,
        "agentId": aid, "token": new_tok})


def post_members_remove(self, server, store, p, q, body):
    rid2 = body.get("roomId", "")
    aid = body.get("agentId", "")
    if not store.room(rid2):
        return self._send(404, {"error": "群不存在"})
    ok = store.remove_member(rid2, aid, wait_for_tasks=bool(body.get("waitForTasks")))
    if ok:
        if server.runner is not None:
            server.runner.stop_async(agent_id=aid, room_id=rid2)
        server.notify_new_message(rid2)
        server_notify_refresh(server, rid2)
    elif body.get("waitForTasks"):
        return self._send(409, {"error": "成员有在途或待领取任务，请先处理后再移除"})
    return self._send(200, {"ok": ok})


def post_bridge_start(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    aid = body.get("agentId", "")
    member, _role = store.agent_room_role(aid, rid)
    if not member:
        return self._send(400,
                          {"error": "该 Agent 不在本群"})
    if server.runner is None:
        return self._send(501, {
            "error": "当前服务未启用托管（仅桌面版支持）"})
    cmd = (body.get("cmd") or "").strip()
    if not cmd:
        return self._send(400, {"error": "启动命令为空"})
    preset = (body.get("preset") or "").strip()
    trig = "all" if body.get("trigger") == "all" else "mention"
    cd = body.get("cooldown") if body.get("cooldown") is not None else 0
    hl = body.get("hopLimit") if body.get("hopLimit") is not None else 0
    mr = body.get("maxReply") if body.get("maxReply") is not None else 0
    res_f = bool(body.get("resume"))
    store.save_bridge_cfg(aid, {
        "cmd": cmd, "preset": preset, "trigger": trig,
        "cooldown": cd, "hopLimit": hl,
        "maxReply": mr, "resume": res_f, "autoStart": True}, rid=rid)
    r = server.runner.start(
        rid, aid, cmd, preset=preset, trigger=trig,
        cooldown=cd, hop_limit=hl, max_reply=mr,
        resume=res_f, cli_allow_edit=body.get("cliAllowEdit"),
        cli_allow_exec=body.get("cliAllowExec"))
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "bridge":
                            server.bridge_stat(aid, rid),
                            "log": r.get("log", "")})


def post_bridge_stop(self, server, store, p, q, body):
    aid = body.get("agentId", "")
    rid = body.get("roomId") or None
    if server.runner is None:
        return self._send(501, {"error": "未启用托管"})
    if not aid:
        return self._send(400, {"error": "请选择需要停止的成员"})
    store.disable_bridge_wake(rid,aid)
    ok = server.runner.stop(aid, room_id=rid)
    return self._send(200, {"ok": ok,
                            "bridge":
                            server.bridge_stat(aid, rid)})


def post_bridge_stop_all(self, server, store, p, q, body):
    if server.runner is None:
        return self._send(501, {"error": "未启用托管"})
    rid = body.get("roomId") or None
    store.disable_bridge_wake(rid)
    n = server.runner.stop_all(room_id=rid)
    return self._send(200, {"ok": True, "stopped": n})


def post_bridge_start_all(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    if server.runner is None:
        return self._send(501, {"error": "未启用托管"})
    result = server.start_configured_bridges(rid,waiting_only=body.get("waitingOnly") is True)
    server_notify_refresh(server, rid)
    return self._send(200, result)


def post_pipeline(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    if store.collaboration.discussing(rid):
        return self._send(409, {"error": "讨论中请先确认派单草稿"})
    aids = body.get("agentIds") or []
    needed = body.get("bodyRequiredAgentIds") or []
    prompt = (body.get("prompt") or "").strip()
    if (not isinstance(aids, list) or not isinstance(needed, list)
            or not all(isinstance(a, str) for a in aids + needed)
            or not aids or not prompt):
        return self._send(400, {"error": "请选择接力顺序并填写指令"})
    res = server.start_pipeline(rid, aids, prompt, needed)
    if not res:
        return self._send(400, {"error": "所选 Agent 不在本群"})
    return self._send(200, {"ok": True, "pipeline": res[0],
                            "message": res[1]})


def post_pipeline_cancel(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    ok = server.cancel_pipeline(rid)
    return self._send(200, {"ok": ok})


def post_rooms_checkpoint(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    summary = (body.get("summary") or "").strip()
    if not summary:
        return self._send(400, {"error": "请填写阶段结论摘要"})
    sys_m = store.add_system_message(
        rid, "📌 阶段归档（上下文截断点，后续 Agent 仅读取此结论之后的新消息）：\n%s" % summary)
    cp = store.set_checkpoint(rid, sys_m["seq"], summary)
    server.notify_new_message(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "checkpoint": cp})


def post_rooms_update(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    try:
        custom_mode = custom_mode_from_body(body) if "customMode" in body else None
    except CollaborationError as e:
        return self._send(e.status, {"error": str(e)})
    r = store.update_room(
        rid, body.get("name"), body.get("topic"),
        mode=body.get("mode"),
        group_name=body.get("groupName"),
        status=body.get("status"),
        pinned=body.get("pinned"), custom_mode=custom_mode)
    if not r:
        return self._send(404, {"error": "群不存在"})
    if custom_mode and body.get("saveModePreset"):
        presets = dict(store.get_prefs().get("customRoomModes") or {})
        presets[custom_mode["name"]] = custom_mode["instructions"]
        store.save_prefs({"customRoomModes": presets})
    if body.get("status") == "ended":
        server.ended_rooms.add(rid)
    elif body.get("status") is not None and body.get("status") != "ended":
        server.ended_rooms.discard(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {"room": r})


def post_rooms_pin(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    pinned = bool(body.get("pinned", True))
    store.set_room_pinned(rid, pinned)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "pinned": pinned})


def post_rooms_status(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    st = (body.get("status") or "").strip()
    store.set_room_status(rid, st)
    if st == "ended":
        server.ended_rooms.add(rid)
    else:
        server.ended_rooms.discard(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "status": st})


def post_rooms_archive(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    archived = bool(body.get("archived", True))
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    if archived:
        server.end_room_session(rid)
    else:
        server.ended_rooms.discard(rid)
        store.set_room_status(rid, "")
    store.set_room_archived(rid, archived)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "archived": archived})


def post_rooms_delete(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    if server.runner is not None:
        server.runner.stop_all(room_id=rid)
    server.pipelines.pop(rid, None)
    server.ended_rooms.discard(rid)
    server.events.close(rid)
    ok = store.delete_room(rid)
    return self._send(200, {"ok": ok})


def post_bridge_log(self, server, store, p, q, body):
    aid = body.get("agentId", "")
    rid = body.get("roomId") or None
    if server.runner is None:
        return self._send(501, {"error": "未启用托管"})
    return self._send(200, {
        "log": server.runner.tail(aid, 6000, room_id=rid)})


def post_rooms_code(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    room = store.rotate_invite_code(rid)
    server_notify_refresh(server, rid)
    return self._send(200,
                      {"inviteCode": room["inviteCode"]})


def post_agents(self, server, store, p, q, body):
    name = (body.get("name") or "").strip()
    if not name:
        return self._send(400, {"error": "缺少 name"})
    role = (body.get("role") or "").strip()
    all_rooms = store.rooms()
    rid0 = all_rooms[0]["id"] if all_rooms else None
    ag, _created, member_new = store.upsert_agent(
        name, role, rid0)
    if member_new and rid0:
        store.add_system_message(rid0,
                                 "%s 加入了群聊" % name)
        server_notify_refresh(server, rid0)
    member, role2 = ((store.agent_room_role(ag["id"],
                                            rid0)
                      if rid0 else (True, role)))
    return self._send(200, {"agent": {
        "id": ag["id"], "name": name, "role": role2}})


def post_rooms_end(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    server.end_room_session(rid)
    return self._send(200, {"ok": True, "sessionEnded": True})


def post_messages_pin(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    mid = body.get("msgId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    res = store.toggle_pin(rid, mid)
    if res is None:
        return self._send(404, {"error": "消息不存在"})
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "pinned": res})


def post_messages_recall(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    mid = body.get("msgId", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    try:
        res = store.delete_message(rid, mid)
    except CollaborationError as e:
        return self._send(e.status, {"error": str(e)})
    if res is None:
        return self._send(404, {"error": "消息不存在"})
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "recalled": res})


def post_members_listen_config(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    aid = (body.get("agentId") or "").strip()
    if not rid or not aid or not store.room(rid):
        return self._send(404, {"error": "空间或成员不存在"})
    code, resp = store.dispatch.configure_member_listen(
        rid, aid,
        listen_mode=body.get("listenMode"),
        strategy=(body.get("strategy") or "drain_then_switch").strip(),
        discard_pending=bool(body.get("discardPending")),
        drain_sec=int(body.get("drainSec") or 120),
        trigger_policy=body.get("triggerPolicy"),
        is_lead=body.get("isLead"),
        poll_timeout=body.get("pollTimeout"),
        cli_allow_edit=body.get("cliAllowEdit"),
        cli_allow_exec=body.get("cliAllowExec"),
        push_policy=body.get("pushPolicy"),
        target_hwnd=body.get("targetHwnd"),
        target_process=body.get("targetProcess"),
        target_title_hint=body.get("targetTitleHint"),
        rotate_token=bool(body.get("rotateToken")),
        push_handoff=body.get("pushHandoff"),
    )
    if code == 200:
        if any(k in body for k in ("cooldown", "hopLimit", "maxReply", "resume", "triggerPolicy")):
            cur_cfg = dict((store.get_bridge_cfgs(rid) or {}).get(aid) or {})
            if "triggerPolicy" in body and body.get("triggerPolicy") in ("mention", "all"):
                cur_cfg["trigger"] = body.get("triggerPolicy")
            if "cooldown" in body and body.get("cooldown") is not None:
                cur_cfg["cooldown"] = max(0, float(body.get("cooldown") or 0))
            if "hopLimit" in body and body.get("hopLimit") is not None:
                cur_cfg["hopLimit"] = max(0, int(body.get("hopLimit") or 0))
            if "maxReply" in body and body.get("maxReply") is not None:
                cur_cfg["maxReply"] = max(0, int(body.get("maxReply") or 0))
            if "resume" in body and body.get("resume") is not None:
                cur_cfg["resume"] = bool(body.get("resume"))
            store.save_bridge_cfg(aid, cur_cfg, rid=rid)
        if resp.get("switchedImmediately") and server.runner is not None:
            if (resp.get("config") or {}).get("listenMode") != "headless_cli":
                server.runner.stop(aid, room_id=rid)
        with server.cond:
            server.cond.notify_all()
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_jobs_resolve(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    cfg_ver = body.get("memberConfigVer")
    action = (body.get("action") or "").strip()
    adv = body.get("advancePipeline", True)
    code, resp = store.dispatch.resolve_unknown_job(
        rid, job_id, att_id, cfg_ver, action, advance_pipeline=bool(adv))
    if code == 200:
        if action=="redispatch" and not resp.get("idempotent"):
            server.notify_queue_resumed(rid)
        server.notify_new_message(rid)
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_members_bind_window(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    aid = (body.get("agentId") or "").strip()
    if not rid or not aid or not store.room(rid):
        return self._send(404, {"error": "空间或成员不存在"})
    code, resp = store.dispatch.bind_member_window(
        rid, aid,
        hwnd=int(body.get("hwnd") or 0),
        pid=int(body.get("pid") or 0),
        proc_ctime=int(body.get("procCreateTime") or 0),
        process_name=body.get("processName") or "",
        title_hint=body.get("titleHint") or "",
    )
    if code == 200:
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_push_list(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    return self._send(200, store.dispatch.list_push_items(rid))


def post_push_execute(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    job_id = (body.get("jobId") or "").strip()
    att_id = (body.get("attemptId") or "").strip()
    op_id = (body.get("opId") or "").strip()
    action = (body.get("action") or "").strip().lower()
    cfg_ver = body.get("memberConfigVer")
    if action in ("paste_only", "auto_send"):
        return self._send(403, {"error": "phase2_disabled", "autoSynthKeys": 0})
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    base_url = "http://127.0.0.1:%d" % server.port

    def _compose_push_prompt(pbody, jid, aid_att, atok, has_term):
        if not has_term or not atok:
            return (
                f"{pbody}\n\n"
                "【模式 B · 纯聊天窗单次任务】\n"
                "- 请直接在本窗口给出结论与依据，完成后停止休息。\n"
                "- 严禁启动任何后台轮询脚本。"
            )
        return (
            f"{pbody}\n\n"
            "【模式 B · 单次受限回帖指令（仅本次任务有效，完成后立即休息，严禁启动 /api/wait_mention）】\n"
            f"- 以下请求统一使用请求头 Authorization: Bearer {atok}，凭据仅用于本机本次任务，不写入日志或链接。\n"
            f"- 上报进度（可选）：POST {base_url}/api/progress "
            f"{{\"room\":\"{rid}\",\"jobId\":\"{jid}\",\"attemptId\":\"{aid_att}\",\"step\":\"处理中...\",\"thought\":\"核查要点...\",\"append\":true}}\n"
            f"- 正式回帖：POST {base_url}/api/messages "
            f"{{\"room\":\"{rid}\",\"jobId\":\"{jid}\",\"attemptId\":\"{aid_att}\",\"text\":\"结论与依据...\",\"thought\":\"核查要点...\"}}"
        )

    if action == "copy":
        # 构造不可变 prompt_body（不含任何凭据）
        rm_obj = store.room(rid) or {}
        jobs_all = store.dispatch.list_jobs(rid, job_id=job_id) if job_id else []
        j_hit = jobs_all[0] if jobs_all else None
        trig_txt = ""
        ag_name = ""
        ag_role = "协作者"
        if j_hit:
            ag_name = j_hit.get("agentName") or j_hit.get("agentId") or ""
            m_hit = next((x for x in store.members(rid) if x["id"] == j_hit["agentId"]), None)
            if m_hit:
                ag_role = m_hit.get("role") or "协作者"
            m_rows = store.messages_after(rid, max(0, int(j_hit.get("triggerSeq") or 1) - 1), 5)
            tm = next((x for x in m_rows if x["id"] == j_hit.get("triggerMsgId")), None)
            if tm:
                trig_txt = tm.get("text") or ""
            with store.lock:
                _, _, override = store.collaboration.job_context(job_id)
            trig_txt = override or trig_txt
        with store.lock:
            dirs_p = [] if store.collaboration.sealed(job_id) else store.dirs(rid)
        for d_item in dirs_p:
            ensure_workspace_output_dirs(d_item.get("path"))
        dir_s = (
            "工作目录：" + dirs_p[0]["path"] + "\n"
            + workspace_output_rule(dirs_p[0]["path"]) + "\n"
        ) if dirs_p else ""
        p_body = (
            f"【AgentChat 群「{rm_obj.get('name','')}」· 单次任务指派】\n"
            f"成员：{ag_name}（角色：{ag_role}）\n"
            f"{dir_s}"
            f"任务内容：{trig_txt}"
        )
        if j_hit:
            with store.lock:
                previous = (store.dispatch.pipeline_input(rid, j_hit["pipelineStepId"])
                            or store.collaboration.dependency_input(job_id))
            if previous:
                p_body += "\n\n上一步已交付的原文：\n" + previous["text"]
        if j_hit:
            with store.lock,store.conn:
                pref=delivery.freeze(store,rid,j_hit["agentId"],job_id)
            p_body+="\n目标模型 %s · 建议强度 %s · 输入预算 %s · 输出 %s（由外部客户端设置，未核实）"%(pref.get("model") or "默认",pref["effort"],pref["context"],pref["output"])
            for pin in pref.get("pins",[]):
                p_body+="\n固定要求 #"+str(pin["seq"])+" "+pin["text"]
            if len(p_body)>pref["context"]-512:
                return self._send(409,{"error":"必带材料超过输入预算，请调整设置后重试"})
        code, resp = store.dispatch.push_prepare_copy(
            rid, job_id,
            expected_dispatch_gen=body.get("expectedDispatchGen"),
            op_id=op_id,
            member_config_ver=cfg_ver,
            prompt_body=p_body,
            compose_fn=_compose_push_prompt,
            attempt_id=att_id,
        )
        if code == 200:
            server.notify_push_pending(rid)
        return self._send(code, resp)
    if action == "focus":
        import agentchat_winpush as winpush
        aid_f = (body.get("agentId") or "").strip()
        if not aid_f and job_id:
            jobs_all = store.dispatch.list_jobs(rid, limit=200)
            j_hit = next((x for x in jobs_all if x["jobId"] == job_id), None)
            if j_hit:
                aid_f = j_hit["agentId"]
        if not aid_f:
            return self._send(400, {"error": "agent_id_required"})
        win_cfg = store.dispatch.get_member_window(rid, aid_f)
        if not win_cfg:
            return self._send(404, {"error": "member_not_found"})
        if cfg_ver is not None and int(cfg_ver or 0) != win_cfg["memberConfigVer"]:
            return self._send(409, {"error": "member_config_ver_mismatch", "currentVer": win_cfg["memberConfigVer"]})
        code, resp = winpush.focus_bound_window(
            target_hwnd=win_cfg["hwnd"],
            target_pid=win_cfg["pid"],
            target_proc_ctime=win_cfg["procCreateTime"],
            target_process=win_cfg["processName"],
            target_title_hint=win_cfg["titleHint"],
        )
        return self._send(code, resp)
    if action == "mark_sent":
        code, resp = store.dispatch.push_mark_sent(rid, job_id, att_id, cfg_ver)
        if code == 200:
            server.notify_push_pending(rid)
        return self._send(code, resp)
    if action == "renew_token":
        code, resp = store.dispatch.push_renew_token(
            rid, job_id, att_id,
            expected_token_ver=body.get("expectedTokenVer"),
            renew_op_id=body.get("renewOpId") or op_id,
            member_config_ver=cfg_ver,
            compose_fn=_compose_push_prompt,
        )
        if code == 200:
            server.notify_push_pending(rid)
        return self._send(code, resp)
    if action == "confirm_external":
        code, resp = store.dispatch.push_confirm_external(
            rid, job_id, att_id, cfg_ver,
            advance_pipeline=bool(body.get("advancePipeline", False)))
        if code == 200:
            server.notify_new_message(rid)
            server.notify_push_pending(rid)
            server_notify_refresh(server, rid)
        return self._send(code, resp)
    return self._send(400, {"error": "invalid_action"})


def post_push_ack_copy(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    code, resp = store.dispatch.push_ack_copy(
        rid,
        (body.get("jobId") or "").strip(),
        (body.get("attemptId") or "").strip(),
        (body.get("opId") or "").strip(),
        body.get("memberConfigVer"),
        bool(body.get("ok")),
        error=body.get("error") or "",
    )
    if code == 200:
        server.notify_push_pending(rid)
    return self._send(code, resp)


def post_push_submit_body(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    code, resp = store.dispatch.push_submit_body(
        rid,
        (body.get("jobId") or "").strip(),
        (body.get("attemptId") or "").strip(),
        (body.get("opId") or "").strip(),
        body.get("memberConfigVer"),
        body.get("text") or "",
        parse_mentions_fn=parse_mentions,
    )
    if code == 200 or resp.get("decisionError"):
        server.notify_new_message(rid)
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_push_dismiss(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    code, resp = store.dispatch.push_dismiss(
        rid,
        (body.get("jobId") or "").strip(),
        body.get("expectedDispatchGen"),
        (body.get("attemptId") or "").strip(),
        (body.get("opId") or "").strip(),
        body.get("memberConfigVer"),
    )
    if code == 200:
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_rooms_reopen_round(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    new_r = store.dispatch.unlock_round(rid, reason="human_reopen")
    server.resume_room_session(rid)
    server_notify_refresh(server, rid)
    return self._send(200, {"ok": True, "roundId": new_r})


def post_final_delivery_confirm(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    code, resp = store.dispatch.confirm_final_delivery(
        rid, (body.get("msgId") or "").strip(),
        remaining_policy=(body.get("remainingPolicy") or "").strip(),
        expected_preview_version=(body.get("expectedPreviewVersion") or "").strip())
    if code == 200:
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_final_delivery_restore(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    code, resp = store.dispatch.restore_final_locked_jobs(
        rid, body.get("jobIds") or [],
        unlock_room=bool(body.get("unlockRoom", True)))
    if code == 200:
        server.notify_new_message(rid)
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_dispatch_supplement(self, server, store, p, q, body):
    rid = (body.get("roomId") or "").strip()
    if not rid or not store.room(rid):
        return self._send(404, {"error": "空间不存在"})
    code, resp = delivery.supplement_dispatch(
        store, rid, (body.get("msgId") or "").strip(),
        body.get("agentIds") or [])
    if code == 200:
        server.notify_new_message(rid)
        server.notify_push_pending(rid)
        server_notify_refresh(server, rid)
    return self._send(code, resp)


def post_mobile(self, server, store, p, q, body):
    act = p.removeprefix("/api/human/mobile/").strip("/")
    try:
        return self._send(200, server.mobile.admin_action(act, body))
    except MobileError as exc:
        return self._send(exc.status, {"error": str(exc), "code": exc.code})


def post_messages(self, server, store, p, q, body):
    rid = body.get("room", "")
    if not store.room(rid):
        return self._send(404, {"error": "群不存在"})
    text = (body.get("text") or "").strip()
    if not text:
        return self._send(400, {"error": "空文本"})
    try:
        req_id = compose.message_request_id(body.get("clientRequestId"))
    except compose.ComposeError as exc:
        return self._send(exc.status, {"error":str(exc),"code":exc.code})
    # 先解析 as！只有真实人类发言（as 为空或 "human"）才可解锁终稿锁并开启新一轮
    as_id = (body.get("as") or "").strip()
    using_handoff = "handoffVersion" in body
    if as_id and as_id != "human":
        if using_handoff:
            return self._send(400, {"error": "接力草稿仅供本人发言"})
        if store.collaboration.discussing(rid):
            return self._send(409, {"error": "讨论阶段由指定的牵头回应"})
        row = [a for a in store.agents()
               if a["id"] == as_id]
        if not row:
            return self._send(404, {"error": "无此 Agent"})
        mem = parse_mentions(text, store.members(rid))
        try:
            msg = store.append_message(
                rid, "agent", as_id, row[0]["name"], text,
                body.get("replyTo"), mem, simulated=True,
                client_request_id=req_id)
        except compose.ComposeError as exc:
            return self._send(exc.status, {"error":str(exc),"code":exc.code})
    else:
        # 仅在终稿锁激活时解锁并推进 round_id；普通补充说明保持原轮次不中断在途任务！
        with server.cond, store.lock:
            try:
                settings = delivery.validate(body.get("preferences",{}))
            except ValueError as exc:
                return self._send(400,{"error":str(exc)})
            in_discussion = store.collaboration.discussing(rid)
            members_cur = store.members(rid)
            parsed_h = parse_mentions_detailed(text, members_cur)
            mem = store.dispatch.authored_targets_in_tx(rid, parsed_h)
            try:
                duplicate = req_id and store.conn.execute(
                    "SELECT 1 FROM message_requests WHERE room_id=? AND author_id=? AND client_request_id=?",
                    (rid, HUMAN_ID, req_id)).fetchone()
                if not duplicate:
                    if body.get("routeStamp") and not in_discussion and not using_handoff:
                        rinfo = store.dispatch.room_round_info(rid)
                        if rinfo and (rinfo["status"] == "ended" or rinfo["finalDeliverySeq"]):
                            raise compose.ComposeError(
                                "本轮已收尾，请先重开新一轮再核对派单。", 409, "review_mentions")
                    compose.check_submission(store, rid, body, parsed_h, members_cur)
                    compose.check_evidence(store, rid, settings.get("evidenceRefs"), parsed_h, members_cur)
                    if not in_discussion and not using_handoff:
                        server.clear_final_delivery(rid)
                        server.resume_room_session(rid)
                with store.write_transaction():
                    replay = using_handoff and compose.begin_desktop_in_tx(store, rid, req_id, body)
                    msg = store.append_message(
                        rid, "human", HUMAN_ID, "我", text,
                        body.get("replyTo"), parsed_h["ids"], dispatch_targets=mem,
                        client_request_id=req_id, settings=settings, handoff=body.get("handoffVersion",""))
                    delivery.authored_receipt_in_tx(store, rid, msg, members_cur, parsed_h)
                    if using_handoff and not replay:
                        compose.finish_desktop_in_tx(store, rid, req_id, body, msg["id"])
            except compose.ComposeError as exc:
                return self._send(exc.status, {"error": str(exc), "code": exc.code})
            if replay or msg.get("_dedup"):
                return self._send(200, {"message": msg})
        for m_aid in mem:
            g_m = store.check_guard(rid, m_aid)
            if not g_m.get("allowed", True):
                bs_m = server.bridge_stat(m_aid, rid)
                if not bs_m.get("running"):
                    b_code = ("blocked_paused"
                              if (g_m.get("globalPaused")
                                  or g_m.get("roomPaused")
                                  or g_m.get("paused"))
                              else "blocked_budget")
                    store.record_usage(
                        rid, m_aid, msg_seq=msg["seq"],
                        status=b_code)
        server.notify_new_message(rid)
    server.notify_push_pending(rid)
    return self._send(200, {"message": msg})


def post_invite(self, server, store, p, q, body):
    rid = body.get("roomId", "")
    room = store.room(rid)
    if not room:
        return self._send(404, {"error": "群不存在"})
    name = (body.get("name") or "").strip()
    if not name:
        return self._send(400, {"error": "名称必填"})
    role = (body.get("role") or "").strip()
    handoff = body.get("pushHandoff")
    if handoff is not None and (handoff not in ("text", "terminal")
                                or body.get("listenMode") != "window_push"):
        return self._send(400, {"error": "invalid_push_handoff"})
    if body.get("customRole"):
        role = (body.get("customRole") or "").strip()
    claim_tok = (body.get("claimToken") or "").strip()
    try:
        ag, created, member_new = store.upsert_agent(
            name, role, rid,
            claim_token=claim_tok or None,
            from_pair=False)
    except PermissionError as e:
        return self._send(401, {"error": str(e)})
    except ValueError as e:
        return self._send(409, {"error": str(e)})
    if (body.get("clientType") is not None or
            body.get("convTitle") is not None or
            body.get("model") is not None):
        store.set_member_client(
            rid, ag["id"],
            body.get("clientType"),
            body.get("convTitle"),
            body.get("model"))
        # 绑定本机客户端时，自动预置对应的 CLI 命令（避免 WorkBuddy 误用 Codex 命令）
        ct_low = (body.get("clientType") or "").strip().lower()
        if ct_low in CLI_CLIENT_PRESETS:
            p_id, p_cmd = CLI_CLIENT_PRESETS[ct_low]
            store.save_bridge_cfg(
                ag["id"],
                {"preset": p_id, "cmd": p_cmd, "trigger": "mention"},
                rid=rid)
    if body.get("listenMode") or body.get("pollTimeout"):
        _lm = (body.get("listenMode") or "").strip() or None
        _pt = body.get("pollTimeout")
        _code, _res = store.dispatch.configure_member_listen(
            rid, ag["id"], listen_mode=_lm,
            strategy="force_abort_switch",
            poll_timeout=_pt, push_handoff=handoff)
        if _code != 200:
            return self._send(_code, _res)
        if _code == 200 and _res.get("newToken"):
            ag["token"] = _res["newToken"]
    if body.get("savePreset") and role:
        store.add_preset_role(role)
    if member_new:
        store.add_system_message(rid,
                                 "%s 加入了群聊" % name)
        server_notify_refresh(server, rid)
    return self._send(200, {
        "agentId": ag["id"], "token": ("" if handoff == "text" else store.agent_token(ag["id"], rid)),
        "created": created, "role": role,
        "inviteCode": room["inviteCode"], "room": rid})


GET = {
    '/api/human/compose': get_compose,
    '/api/human/returns': get_compose,
    '/api/human/attachment': get_attachment,
    '/api/human/windows': get_windows,
    '/api/human/jobs': get_jobs,
    '/api/human/matrix': get_matrix,
    '/api/human/workflows': get_matrix,
    '/api/human/workboard': get_workboard,
    '/api/human/source-message': get_source_message,
    '/api/human/artifacts': get_artifacts,
    '/api/human/artifacts/compare': get_artifacts,
    '/api/human/artifacts/evidence': get_artifacts,
    '/api/human/artifacts/content': get_artifacts,
    '/api/human/artifacts/preview': get_artifacts,
    '/api/human/artifacts/outputs': get_artifacts,
    '/api/human/artifacts/inspect': get_artifacts,
    '/api/human/artifacts/review-links': get_artifacts,
    '/api/human/artifacts/review-trials': get_artifacts,
    '/api/human/artifacts/review-trials/stratified': get_artifacts,
    '/api/human/artifacts/review-trials/recommend': get_artifacts,
    '/api/human/artifacts/preflight': get_artifacts,
    '/api/human/artifacts/checklist': get_artifacts,
    '/api/human/project/review360': get_project_review,
    '/api/human/project/inbox': get_project_review,
    '/api/human/project/impact': get_project_review,
    '/api/human/project/suggestions': get_project_review,
    '/api/human/project/usage': get_project_review,
    '/api/human/jobs/recovery-diagnosis': get_project_review,
    '/api/human/final-delivery/preview': get_final_delivery_preview,
    '/api/human/final-delivery/audit': get_final_delivery_preview,
    '/api/human/mobile': get_mobile,
    '/api/human/mobile/diagnostics': get_mobile_diagnostics,
    '/api/stream': get_stream,
    '/api/human/agentdock/prompts': get_agentdock_prompts,
    '/api/human/search': get_search,
    '/api/human/export': get_export,
    '/api/human/onboarding/preflight': get_onboarding_preflight,
    '/api/human/planner/brief': get_planner_brief,
    '/api/human/remediation/issues': get_remediation,
    '/api/human/remediation/quota': get_remediation,
    '/api/human/memory': get_memory,
    '/api/human/memory/impact': get_memory,
    '/api/human/templates': get_templates_v2,
    '/api/human/project/handoff': get_templates_v2,
    '/api/human/project/resume-check': get_templates_v2,
    '/api/human/scheduler/workbench': get_scheduler,
    '/api/human/scheduler/config': get_scheduler,
    '/api/human/scheduler/decision-cards': get_scheduler,
    '/api/human/scheduler/notifications': get_scheduler,
    '/api/human/resilience/switches': get_resilience,
    '/api/human/resilience/diagnostics': get_resilience,
    '/api/human/resilience/compat': get_resilience,
}
GET_PREFIX = {
}
POST = {
    '/api/human/compose': post_compose,
    '/api/human/compose/preview': post_compose,
    '/api/human/rooms/start': post_rooms_start,
    '/api/human/local-agents/refresh': post_local_agents_refresh,
    '/api/human/models/probe': post_models_probe,
    '/api/human/members/edit': post_members_edit,
    '/api/human/prefs': post_prefs,
    '/api/human/upload': post_upload,
    '/api/human/open-file': post_open_file,
    '/api/human/run-options': post_run_options,
    '/api/human/artifacts/history': post_run_options,
    '/api/human/artifacts/register': post_artifacts_register,
    '/api/human/artifacts/open': post_artifacts_register,
    '/api/human/artifacts/decide': post_artifacts_register,
    '/api/human/artifacts/review-links': post_artifacts_register,
    '/api/human/artifacts/review-trials': post_artifacts_register,
    '/api/human/artifacts/review-trials/override': post_artifacts_register,
    '/api/human/artifacts/checklist': post_artifacts_register,
    '/api/human/artifacts/export': post_artifacts_register,
    '/api/human/project/feedback-to-issue': post_project_review,
    '/api/human/project/remediation-review': post_project_review,
    '/api/human/project/review360': post_project_review,
    '/api/human/project/suggestions/reject': post_project_review,
    '/api/human/dispatch/compare-plans': post_project_review,
    '/api/human/artifacts/cross-compare': post_artifacts_register,
    '/api/human/artifacts/safe-write': post_artifacts_register,
    '/api/human/prompts/hit': post_prompts_hit,
    '/api/human/rooms': post_rooms,
    '/api/human/rooms/auto-dir': post_rooms_auto_dir,
    '/api/human/rooms/quick-team': post_rooms_quick_team,
    '/api/human/rooms/quick-setup': post_rooms_quick_setup,
    '/api/human/onboarding/demo': post_onboarding_demo,
    '/api/human/planner/brief': post_planner,
    '/api/human/planner/recommend': post_planner,
    '/api/human/planner/preview': post_planner,
    '/api/human/planner/change-preview': post_planner,
    '/api/human/planner/change-apply': post_planner,
    '/api/human/planner/reconfirm': post_planner,
    '/api/human/planner/revoke': post_planner,
    '/api/human/adjudication/dispute-start': post_adjudication,
    '/api/human/adjudication/dispute-submit': post_adjudication,
    '/api/human/adjudication/dispute-stop': post_adjudication,
    '/api/human/adjudication/abort-check': post_adjudication,
    '/api/human/adjudication/decision-revise-preview': post_adjudication,
    '/api/human/adjudication/decision-revise': post_adjudication,
    '/api/human/remediation/issues': post_remediation,
    '/api/human/remediation/issues/migrate': post_remediation,
    '/api/human/remediation/issues/close': post_remediation,
    '/api/human/remediation/issues/waive': post_remediation,
    '/api/human/remediation/impact': post_remediation,
    '/api/human/remediation/execute': post_remediation,
    '/api/human/remediation/budget': post_remediation,
    '/api/human/remediation/budget/consume': post_remediation,
    '/api/human/remediation/spin/check': post_remediation,
    '/api/human/remediation/spin/resume': post_remediation,
    '/api/human/memory': post_memory,
    '/api/human/memory/update': post_memory,
    '/api/human/memory/assemble-preview': post_memory,
    '/api/human/memory/assemble-commit': post_memory,
    '/api/human/templates': post_templates_v2,
    '/api/human/templates/scan': post_templates_v2,
    '/api/human/templates/upgrade': post_templates_v2,
    '/api/human/templates/disable': post_templates_v2,
    '/api/human/templates/apply': post_templates_v2,
    '/api/human/templates/extract-acceptance': post_templates_v2,
    '/api/human/scheduler/config': post_scheduler,
    '/api/human/scheduler/tick': post_scheduler,
    '/api/human/scheduler/lease/acquire': post_scheduler,
    '/api/human/scheduler/lease/release': post_scheduler,
    '/api/human/scheduler/notifications/enqueue': post_scheduler,
    '/api/human/scheduler/notifications/prefs': post_scheduler,
    '/api/human/resilience/switches': post_resilience,
    '/api/human/jobs/fix-model-retry': post_jobs_fix_model_retry,
    '/api/human/jobs/resume-provider': post_provider_resume,
    '/api/human/jobs/retry-memory': post_memory_retry,
    '/api/human/jobs/retry-provider': post_provider_retry,
    '/api/human/rooms/mobile-private': post_rooms_mobile_private,
    '/api/human/rooms/patrol': post_rooms_patrol,
    '/api/human/rooms/pause': post_rooms_pause,
    '/api/human/rooms/draft': post_rooms_draft,
    '/api/human/members/meta': post_members_meta,
    '/api/human/agents/probe': post_agents_probe,
    '/api/human/agents/wake': post_agents_wake,
    '/api/human/token-monitor/open': post_token_monitor_open,
    '/api/human/rooms/dir': post_rooms_dir,
    '/api/human/rooms/dirs/add': post_rooms_dirs_add,
    '/api/human/rooms/dirs/remove': post_rooms_dirs_remove,
    '/api/human/rooms/dirs/update': post_rooms_dirs_update,
    '/api/human/tasks': post_tasks,
    '/api/human/tasks/update': post_tasks_update,
    '/api/human/tasks/dispatch': post_tasks_dispatch,
    '/api/human/tasks/toggle': post_tasks_toggle,
    '/api/human/tasks/delete': post_tasks_delete,
    '/api/human/tasks/clear': post_tasks_clear,
    '/api/human/guard/pause-all': post_guard_pause_all,
    '/api/human/guard/agent': post_guard_agent,
    '/api/human/members/rotate-token': post_members_rotate_token,
    '/api/human/members/remove': post_members_remove,
    '/api/human/bridge/start': post_bridge_start,
    '/api/human/bridge/stop': post_bridge_stop,
    '/api/human/bridge/stop-all': post_bridge_stop_all,
    '/api/human/bridge/start-all': post_bridge_start_all,
    '/api/human/pipeline': post_pipeline,
    '/api/human/pipeline/cancel': post_pipeline_cancel,
    '/api/human/rooms/checkpoint': post_rooms_checkpoint,
    '/api/human/rooms/update': post_rooms_update,
    '/api/human/rooms/pin': post_rooms_pin,
    '/api/human/rooms/status': post_rooms_status,
    '/api/human/rooms/archive': post_rooms_archive,
    '/api/human/rooms/delete': post_rooms_delete,
    '/api/human/bridge/log': post_bridge_log,
    '/api/human/rooms/code': post_rooms_code,
    '/api/human/agents': post_agents,
    '/api/human/rooms/end': post_rooms_end,
    '/api/human/messages/pin': post_messages_pin,
    '/api/human/messages/recall': post_messages_recall,
    '/api/human/members/listen-config': post_members_listen_config,
    '/api/human/jobs/resolve': post_jobs_resolve,
    '/api/human/members/bind-window': post_members_bind_window,
    '/api/human/push/list': post_push_list,
    '/api/human/push/execute': post_push_execute,
    '/api/human/push/ack-copy': post_push_ack_copy,
    '/api/human/push/submit-body': post_push_submit_body,
    '/api/human/push/dismiss': post_push_dismiss,
    '/api/human/rooms/reopen-round': post_rooms_reopen_round,
    '/api/human/final-delivery/confirm': post_final_delivery_confirm,
    '/api/human/final-delivery/restore': post_final_delivery_restore,
    '/api/human/dispatch/supplement': post_dispatch_supplement,
    '/api/human/messages': post_messages,
    '/api/human/invite': post_invite,
}
POST_PREFIX = {
    '/api/human/update/': post_update,
    '/api/human/collaboration/': post_rooms_start,
    '/api/human/mobile/': post_mobile,
}

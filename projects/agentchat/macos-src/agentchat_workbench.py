"""桌面工作总览：派单事实按一次 SQLite 读取投影。"""
import agentchat_board_index as board_index
import hashlib
import json
import re
import time

C_QUIET_MS = 180_000
UNCLAIMED_WARN_MS = 120_000

_PASS_BODY_RE = re.compile(r"""^[\s`"'【\[（(]*PASS[\s`"'】\]）)。.!！]*$""", re.IGNORECASE)
_DELIVERABLE_FILE_RE = re.compile(
    r"(?:\.(?:docx?|xlsx?|pdf|pptx?|csv|zip|md|txt)\b|文件|附件|文档|表格|word|excel|pdf|交付件)",
    re.IGNORECASE,
)
_TRIGGER_FILE_REQ_RE = re.compile(
    r"(?:【\s*必交文件\s*】|必交文件|必须(?:提交|附带|交付)[^\n。；;]{0,12}(?:文件|附件|表格|文档|报告)|须交(?:文件|附件)|交付文件|提交附件)",
    re.IGNORECASE,
)

BLOCKER_LABELS = {
    "offline": "离线",
    "awaiting_relay": "待人工代传",
    "unclaimed": "未接单",
    "timeout": "超时",
    "paused": "已暂停",
    "quota_exceeded": "额度不足",
    "provider_hold": "接入暂缓",
    "sent_unknown": "结果待核实",
}

DELIVERY_LABELS = {
    "none": "",
    "answered": "已答复",
    "body_submitted": "已交正文",
    "awaiting_files": "待交文件",
    "pending_acceptance": "待验收",
    "accepted": "已验收",
}


def _revision_token(*parts):
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return int.from_bytes(hashlib.blake2s(raw, digest_size=6).digest(), "big")


def _extract_required_files_hint(deliverable="", trigger_text="", opts=None):
    if isinstance(opts, dict):
        if opts.get("requireFiles") or opts.get("requiresFiles"):
            return True
        if isinstance(opts.get("requiredFiles"), list) and opts.get("requiredFiles"):
            return True
    if deliverable and _DELIVERABLE_FILE_RE.search(str(deliverable)):
        return True
    if trigger_text and _TRIGGER_FILE_REQ_RE.search(str(trigger_text)):
        return True
    return False


def _derive_execution(row, as_of):
    status = row.get("status") or ""
    sub = row.get("subState") or ""
    att_status = row.get("attemptStatus") or ""
    blocked = row.get("blocked") or ""
    lease_until = int(row.get("leaseUntil") or 0)
    if status == "completed":
        code, label = "completed", "已完成"
    elif status == "failed":
        code, label = "failed", "已失败"
    elif status == "cancelled":
        code, label = "cancelled", "已取消"
    elif sub == "awaiting_human_body":
        code = "awaiting_relay"
        label = "拍板内容待更正" if row.get("correctionRequired") else "待人工代传"
    elif status == "sent_unknown":
        code, label = "sent_unknown", "结果待核实"
    elif blocked:
        code, label = "paused", blocked
    elif row.get("mode") == "window_push" and sub in ("", "payload_issued", "copied_waiting_human", "copy_failed", "user_marked_sent"):
        code = "awaiting_relay"
        label = {
            "user_marked_sent": "等待人工回传",
            "copied_waiting_human": "待人工发送",
            "copy_failed": "复制失败",
        }.get(sub, "待复制")
    elif status == "active" and att_status == "claimed":
        code = "waiting_start"
        label = "等待启动" if not (0 < lease_until <= as_of) else "等待启动（领取超时）"
    elif status == "active" and att_status == "started":
        code, label = "running", "执行中"
    else:
        code, label = "queued", "排队"
    return {
        "code": code,
        "label": label,
        "status": status,
        "subState": sub,
        "attemptId": row.get("attemptId") or "",
        "attemptStatus": att_status,
        "step": row.get("step") or "",
        "progressAt": int(row.get("progressAt") or 0),
        "noNewSteps": bool(row.get("noNewSteps")),
        "reason": row.get("reason") or "",
    }


def _derive_delivery_and_review(row, ctx):
    status = row.get("status") or ""
    outcome = row.get("outcome") or ""
    requires_files = bool(ctx.get("requiresFiles"))
    file_versions = ctx.get("fileVersions") or []
    body_versions = ctx.get("bodyVersions") or []
    accepted_versions = set(ctx.get("acceptedVersions") or ())
    returned_versions = set(ctx.get("returnedVersions") or ())
    pending_decisions = int(ctx.get("pendingDecisions") or 0)
    decided_count = int(ctx.get("decidedCount") or 0)
    audit_state = ctx.get("auditState") or ""
    downstream_jobs = ctx.get("downstreamJobs") or []
    result_text = ctx.get("resultText") or ""
    is_pass = (outcome == "pass") or bool(_PASS_BODY_RE.fullmatch(result_text.strip())) if result_text else (outcome == "pass")
    has_body = bool(body_versions) or (bool(row.get("resultMsgId")) and not is_pass)
    artifact_count = len(file_versions)

    # Required versions for acceptance: all attached file versions if file delivery or files exist;
    # otherwise body versions when under review / formal assignment.
    is_assignment = bool(ctx.get("batchId"))
    has_audit = bool(audit_state)
    needs_acceptance = bool(requires_files or artifact_count > 0 or has_audit or pending_decisions > 0 or decided_count > 0)
    req_versions = list(file_versions) if (requires_files or artifact_count > 0) else (list(body_versions) if has_audit else [])
    accepted_req_count = sum(1 for vid in req_versions if vid in accepted_versions and vid not in returned_versions)
    has_returned = any(vid in returned_versions for vid in req_versions)
    all_req_accepted = bool(req_versions) and accepted_req_count == len(req_versions) and not has_returned

    # Downstream started indicator (36-05 / R06: 以实际开始事件为准，排队/领取/重排均不得判已开工)
    downstream_queued = bool(downstream_jobs)
    downstream_started = any(bool(d.get("started")) for d in downstream_jobs)
    decision_received = decided_count > 0 or bool(accepted_versions)

    # Review state derivation
    is_sealed = bool(ctx.get("sealed"))
    if is_sealed and status == "completed":
        rev_state = "in_review"
        rev_label = "独立核对等待交齐"
    elif audit_state in ("paused", "stopped"):
        rev_state = audit_state
        rev_label = "复审已暂停" if audit_state == "paused" else "审计已终止"
    elif pending_decisions > 0:
        rev_state = "pending_decision"
        rev_label = f"待拍板（{pending_decisions}）"
    elif audit_state in ("review", "revision", "decision"):
        rev_state = "in_review"
        rev_label = {"review": "独立审计中", "revision": "整改中", "decision": "待拍板"}.get(audit_state, "复审中")
    elif audit_state == "archived" or (needs_acceptance and status == "completed" and (not requires_files or artifact_count > 0) and all_req_accepted and pending_decisions == 0):
        rev_state = "accepted"
        rev_label = "已验收"
    elif status == "completed" and needs_acceptance and (not requires_files or artifact_count > 0):
        rev_state = "pending_acceptance"
        rev_label = "已退回待重审" if has_returned else "待验收"
    else:
        rev_state = "none"
        rev_label = ""

    # Delivery tier derivation (36-03 + 38-01 checklist awareness)
    checklist_req = ctx.get("checklistRequired") or []
    checklist_missing = [it["title"] for it in checklist_req if not it.get("versionId")]
    checklist_unaccepted = [
        it["title"] for it in checklist_req
        if it.get("versionId") and (it["versionId"] not in accepted_versions or it["versionId"] in returned_versions)
    ]
    missing_files = []
    if status != "completed":
        tier = "none"
        deliverable_ready = False
    elif is_sealed:
        # Sealed independent verification: never mark deliverable before all members submit.
        tier = "pending_acceptance"
        deliverable_ready = False
    elif checklist_missing or (requires_files and artifact_count == 0):
        tier = "awaiting_files"
        deliverable_ready = False
        missing_files = checklist_missing or [ctx.get("deliverableHint") or "尚未登记必交文件版本"]
    elif checklist_unaccepted or audit_state in ("review", "revision", "decision", "accept", "paused") or pending_decisions > 0 or has_returned:
        tier = "pending_acceptance"
        deliverable_ready = False
    elif audit_state == "archived":
        tier = "accepted"
        deliverable_ready = True
    elif checklist_req or requires_files or artifact_count > 0:
        if (not checklist_unaccepted and not checklist_missing) and (not req_versions or all_req_accepted) and pending_decisions == 0:
            tier = "accepted"
            deliverable_ready = True
        else:
            tier = "pending_acceptance"
            deliverable_ready = False
    elif decided_count > 0 and is_assignment:
        # Assignment with explicit decision but no file requirement: body submitted, not auto-accepted without review archive/decision on artifact.
        tier = "body_submitted" if has_body else "answered"
        deliverable_ready = True
    elif row.get("requiresBody") or (is_assignment and has_body):
        tier = "body_submitted"
        deliverable_ready = True
    else:
        # Plain Q&A / PASS without file or formal acceptance requirement.
        tier = "answered"
        deliverable_ready = True

    delivery_obj = {
        "tier": tier,
        "label": DELIVERY_LABELS.get(tier, ""),
        "requiresFiles": requires_files,
        "deliverableReady": deliverable_ready,
        "hasBody": has_body,
        "artifactCount": artifact_count,
        "missingFiles": missing_files,
        "outcome": outcome,
    }
    review_obj = {
        "state": rev_state,
        "label": rev_label,
        "pendingDecisions": pending_decisions,
        "decidedCount": decided_count,
        "decisionReceived": decision_received,
        "downstreamQueued": downstream_queued,
        "downstreamStarted": downstream_started,
        "downstreamJobs": downstream_jobs,
        "auditState": audit_state,
        "acceptedVersions": accepted_req_count,
        "requiredVersions": len(req_versions),
    }
    return delivery_obj, review_obj


def _derive_blockers(row, as_of, live_info, guard_info):
    """Classify into the 6 canonical anomaly categories (+ sent_unknown) without auto-redispatching."""
    blockers = []
    status = row.get("status") or ""
    sub = row.get("subState") or ""
    mode = row.get("mode") or ""
    aid = row.get("agentId") or ""
    aname = row.get("agentName") or aid

    def add(code, detail):
        if any(b["code"] == code for b in blockers):
            return
        blockers.append({
            "code": code,
            "label": BLOCKER_LABELS.get(code, code),
            "detail": detail,
            "memberId": aid,
            "memberName": aname,
        })

    if status in ("completed", "failed", "cancelled"):
        return blockers
    if status == "pending" and row.get("providerHold"):
        add("provider_hold",row["providerHold"]["title"]+"。"+row["providerHold"]["advice"])

    if row.get("blocked"):
        add("paused", row["blocked"])
    if guard_info and not guard_info.get("allowed", True) and not guard_info.get("paused"):
        add("quota_exceeded", guard_info.get("reason") or "触发成员调用或令牌额度限制")

    if status == "sent_unknown":
        add("sent_unknown", row.get("reason") or "发送结果未知，仅允许人工核实，严禁自动重派")

    if sub == "awaiting_human_body":
        add("awaiting_relay", "拍板内容待更正，请补交正文" if row.get("correctionRequired") else "等待人工代传正文")
    elif mode == "window_push" and sub in ("", "payload_issued", "copied_waiting_human", "copy_failed", "user_marked_sent"):
        detail = {
            "copy_failed": "窗口复制失败，请手动复制发送",
            "copied_waiting_human": "已复制提示词，待人工发送至外部窗口",
            "user_marked_sent": "已发送至外部窗口，等待人工回传结果",
        }.get(sub, "待人工复制到外部窗口发送")
        add("awaiting_relay", detail)

    lease_until = int(row.get("leaseUntil") or 0)
    if status == "active" and row.get("attemptStatus") == "claimed" and 0 < lease_until <= as_of:
        add("timeout", "领取租约已超时（仅提示核查，不自动重派）")
    elif row.get("noNewSteps"):
        add("timeout", "长时间无新执行步骤（仅提示核查，不自动重派）")

    if status == "pending":
        wait_ms = max(0, as_of - int(row.get("createdAt") or as_of))
        if wait_ms >= UNCLAIMED_WARN_MS:
            add("unclaimed", f"已派发 {wait_ms // 1000} 秒仍未接单")

    if live_info:
        lv_state = (live_info.get("liveness") or {}).get("state") or "offline"
        if mode == "unconfirmed":
            add("offline", "成员尚未配置接入模式")
        elif mode == "headless_cli":
            if not live_info.get("bridgeRunning"):
                add("offline", "模式A托管未启动" if live_info.get("hasBridgeCfg") else "模式A未配置CLI命令")
        elif mode == "long_poll":
            if lv_state not in ("online", "working"):
                add("offline", "模式C长轮询离线，未检测到活跃轮询")

    return blockers


def _derive_actions(row, delivery, review, blockers, *, caps=None, surface="desktop", live_info=None):
    """Return strictly permitted actions for current state & capabilities.

    - sent_unknown ONLY permits verification actions (never blind retry).
    - timeout NEVER exposes or triggers auto-redispatch.
    """
    all_caps = caps is None
    def has_cap(c):
        return all_caps or (c in caps)

    actions = []
    def add(act_id, label, kind="secondary", **extra):
        if any(a["id"] == act_id for a in actions):
            return
        actions.append({"id": act_id, "label": label, "kind": kind, **extra})

    status = row.get("status") or ""
    sub = row.get("subState") or ""
    paused = any(b["code"] == "paused" for b in blockers)
    quota = any(b["code"] == "quota_exceeded" for b in blockers)
    offline = any(b["code"] == "offline" for b in blockers)

    add("locate_job", "定位原单", "link")
    add("check_receipt", "查回执", "link")

    if sub == "awaiting_human_body":
        if not paused and has_cap("decide"):
            add("submit_body", "提交更正" if row.get("correctionRequired") else "补交正文", "primary")
        return actions

    if status == "sent_unknown":
        # Strict invariant: sent_unknown only allows verification actions.
        if has_cap("decide"):
            add("verify_done", "核实已完成", "primary")
            if has_cap("dispatch"):
                add("redispatch_after_verify", "确认未送达，重派", "secondary")
            add("cancel_job", "取消该单", "danger")
        return actions

    if review.get("pendingDecisions", 0) > 0 and not paused and has_cap("decide"):
        add("decide", "去拍板", "primary")

    if delivery.get("tier") == "awaiting_files" and not paused and has_cap("write"):
        add("register_artifact", "登记必交文件", "primary")

    if delivery.get("tier") == "pending_acceptance" and not paused and has_cap("decide"):
        add("review_accept", "去验收", "primary")

    if status in ("pending", "active") and not paused:
        if row.get("mode") == "window_push" and sub in ("", "payload_issued", "copied_waiting_human", "copy_failed"):
            if surface == "desktop":
                add("open_window_push", "处理窗口代传", "primary")
            else:
                add("open_on_desktop", "须回电脑代传", "info", needsDesktop=True)
        if offline and row.get("mode") == "headless_cli" and surface == "desktop" and (live_info or {}).get("hasBridgeCfg"):
            add("start_bridge", "启动托管", "primary")

    if (paused or quota) and (surface == "desktop" or has_cap("control")):
        add("manage_guard", "查看暂停/额度", "secondary")

    return actions


def summarize_batch(items, batch_key=""):
    """Aggregate strictly within one batch (never infer batch outcome from last message alone)."""
    rows = list(items or [])
    total = len(rows)
    completed = running = waiting = attention = failed = cancelled = 0
    failed_members = []
    tiers = []
    for r in rows:
        st = r.get("status") or ""
        grp = r.get("group") or ""
        ex_code = (r.get("execution") or {}).get("code") or ""
        if st == "failed":
            failed += 1
            failed_members.append({
                "agentId": r.get("agentId", ""),
                "agentName": r.get("agentName", ""),
                "jobId": r.get("jobId", ""),
                "status": st,
                "label": r.get("label", "已失败"),
                "reason": r.get("reason", ""),
            })
        elif st == "cancelled":
            cancelled += 1
            failed_members.append({
                "agentId": r.get("agentId", ""),
                "agentName": r.get("agentName", ""),
                "jobId": r.get("jobId", ""),
                "status": st,
                "label": r.get("label", "已取消"),
                "reason": r.get("reason", ""),
            })
        elif st == "sent_unknown":
            attention += 1
            failed_members.append({
                "agentId": r.get("agentId", ""),
                "agentName": r.get("agentName", ""),
                "jobId": r.get("jobId", ""),
                "status": st,
                "label": "结果待核实",
                "reason": r.get("reason", ""),
            })
        elif st == "completed":
            completed += 1
            tiers.append((r.get("delivery") or {}).get("tier") or "answered")
        elif grp == "attention":
            attention += 1
        elif ex_code in ("running", "waiting_start"):
            running += 1
        else:
            waiting += 1

    partial_failure = bool(failed_members) and (completed > 0 or running > 0 or waiting > 0 or len(failed_members) < total)
    all_failed = total > 0 and len(failed_members) == total
    if all_failed:
        summary_tier = "failed"
        names = "、".join(m["agentName"] or m["agentId"] for m in failed_members[:4])
        summary_label = f"异常/失败（{names}）"
    elif partial_failure:
        summary_tier = "partial_failure"
        names = "、".join(m["agentName"] or m["agentId"] for m in failed_members[:4])
        summary_label = f"部分失败（{len(failed_members)}/{total}：{names}）"
    elif attention > 0:
        summary_tier = "attention"
        summary_label = f"待处理（{attention}/{total}）"
    elif running > 0 or waiting > 0:
        summary_tier = "running" if running > 0 else "waiting"
        summary_label = f"进行中（已完成 {completed}/{total}）" if completed else (f"执行中（{running}/{total}）" if running else f"排队中（{waiting}/{total}）")
    elif total > 0 and completed == total:
        # Most conservative completion tier across all items in this batch
        if "awaiting_files" in tiers:
            summary_tier, summary_label = "awaiting_files", "待交文件"
        elif "pending_acceptance" in tiers:
            summary_tier, summary_label = "pending_acceptance", "待验收"
        elif "body_submitted" in tiers:
            summary_tier, summary_label = "body_submitted", "已交正文"
        elif all(t == "accepted" for t in tiers):
            summary_tier, summary_label = "accepted", "已验收"
        else:
            summary_tier, summary_label = "answered", "已答复"
    else:
        summary_tier, summary_label = "none", ""

    return {
        "batchKey": batch_key,
        "total": total,
        "completed": completed,
        "running": running,
        "waiting": waiting,
        "attention": attention,
        "failed": failed,
        "cancelled": cancelled,
        "partialFailure": partial_failure,
        "failedMembers": failed_members,
        "summaryTier": summary_tier,
        "summaryLabel": summary_label,
    }


def enrich_task_views(server, items, as_of, *, caps=None, surface="desktop", detail_mode=False):
    """Attach canonical read-only derived task view fields onto bounded page `items`.

    Strictly preserves all existing fields, never writes a second state table,
    and queries SQLite in bulk only for the visible `items` (O(|items|)).
    R13: task_cards 功能开关停用时保留基础只读历史，不生成任务卡视图。
    """
    if not items:
        return items
    store = server.store
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "task_cards"):
        for row in items:
            row["taskCardsDisabled"] = True
            row["taskView"] = None
        return items
    job_ids = [r["jobId"] for r in items if r.get("jobId")]
    if not job_ids:
        return items
    jjson = json.dumps(job_ids)
    msg_ids = sorted({
        mid for r in items for mid in (r.get("triggerMsgId"), r.get("resultMsgId")) if mid
    })
    mjson = json.dumps(msg_ids) if msg_ids else "[]"

    dec_stats = {}
    assign_map = {}
    review_map = {}
    subs_by_job = {}
    subs_by_msg = {}
    accepted_vids = set()
    returned_vids = set()
    msg_texts = {}
    opts_map = {}
    downstream_by_job = {}
    from agentchat_provider import holds, CAUSES, description
    provider_map = {}
    guard_map = {}
    room_ids = sorted({r["roomId"] for r in items if r.get("roomId")})
    rjson = json.dumps(room_ids) if room_ids else "[]"
    sealed_jobs = set()
    checklist_by_job = {}

    with store.lock:
        c = store.conn
        for jid, pend, done in c.execute("""
            SELECT job_id,
                   SUM(CASE WHEN answer='' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN answer!='' THEN 1 ELSE 0 END)
            FROM task_decisions
            WHERE job_id IN (SELECT value FROM json_each(?))
            GROUP BY job_id
        """, (jjson,)):
            dec_stats[jid] = (int(pend or 0), int(done or 0))

        for jid, bid, item_id, deliv in c.execute("""
            SELECT job_id, batch_id, item_id, COALESCE(deliverable,'')
            FROM collaboration_assignments
            WHERE job_id IN (SELECT value FROM json_each(?))
        """, (jjson,)):
            assign_map[jid] = (bid or "", item_id or "", deliv or "")

        for jid, rstate in c.execute("""
            SELECT rj.job_id, rr.state
            FROM review_jobs rj JOIN review_runs rr ON rr.root=rj.root
            WHERE rj.job_id IN (SELECT value FROM json_each(?))
        """, (jjson,)):
            review_map[jid] = rstate or ""

        for root_jid, rstate in c.execute("""
            SELECT root, state FROM review_runs
            WHERE root IN (SELECT value FROM json_each(?))
        """, (jjson,)):
            review_map.setdefault(root_jid, rstate or "")

        # Submissions linked by job_id or result_msg_id
        vids = set()
        for jid, mid, vid, dir_id in c.execute("""
            SELECT s.job_id, s.msg_id, s.version_id, COALESCE(a.dir_id,'')
            FROM work_submissions s
            JOIN work_versions v ON v.id=s.version_id
            JOIN work_artifacts a ON a.id=v.artifact_id
            WHERE s.job_id IN (SELECT value FROM json_each(?))
               OR (s.msg_id!='' AND s.msg_id IN (SELECT value FROM json_each(?)))
        """, (jjson, mjson)):
            vids.add(vid)
            is_file = (dir_id != "@delivery")
            if jid:
                subs_by_job.setdefault(jid, {"files": set(), "bodies": set()})["files" if is_file else "bodies"].add(vid)
            if mid:
                subs_by_msg.setdefault(mid, {"files": set(), "bodies": set()})["files" if is_file else "bodies"].add(vid)

        for c_jid, c_title, c_req, c_vid in c.execute("""
            SELECT job_id, title, required, version_id FROM work_delivery_items
            WHERE room_id IN (SELECT value FROM json_each(?))
              AND job_id IN (SELECT value FROM json_each(?))
        """, (rjson, jjson)):
            if c_vid:
                vids.add(c_vid)
            checklist_by_job.setdefault(c_jid, []).append({
                "title": c_title, "required": bool(c_req), "versionId": c_vid or "",
            })

        if vids:
            vjson = json.dumps(sorted(vids))
            for vid, chk_json in c.execute("""
                SELECT d.version_id, COALESCE(wc.check_json,'')
                FROM work_decisions d
                LEFT JOIN work_checks wc ON wc.decision_id=d.id
                LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id
                WHERE d.version_id IN (SELECT value FROM json_each(?))
                  AND COALESCE(m.human_origin,'authored')!='relay'
                  AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id
                    AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed')
                  AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id)
            """, (vjson,)):
                from agentchat_artifacts import decision_kind_from_check
                kind = decision_kind_from_check(chk_json)
                if kind == "approve":
                    accepted_vids.add(vid)
                elif kind == "return":
                    returned_vids.add(vid)

        if msg_ids:
            for mid, txt in c.execute("""
                SELECT msg_id, substr(text, 1, 800)
                FROM messages
                WHERE room_id IN (SELECT value FROM json_each(?))
                  AND msg_id IN (SELECT value FROM json_each(?))
            """, (rjson, mjson)):
                msg_texts[mid] = txt or ""

        for scope, raw_opt in c.execute("""
            SELECT scope, data FROM run_options
            WHERE room IN (SELECT value FROM json_each(?))
              AND scope IN (SELECT value FROM json_each(?))
        """, (rjson, jjson)):
            try:
                opts_map[scope] = json.loads(raw_opt)
            except Exception:
                opts_map[scope] = {}

        for jid_s in job_ids:
            if store.collaboration.sealed(jid_s):
                sealed_jobs.add(jid_s)

        # Downstream jobs for assignments & pipelines (36-05)
        batch_ids = sorted({v[0] for v in assign_map.values() if v[0]})
        if batch_ids:
            bjson = json.dumps(batch_ids)
            batch_rows = c.execute("""
                SELECT a.batch_id, a.item_id, a.dependencies, a.job_id, a.agent_id,
                       COALESCE(NULLIF(rm.display_name,''), ag.name, a.agent_id),
                       COALESCE(j.status,'waiting')
                FROM collaboration_assignments a
                LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id
                LEFT JOIN agents ag ON ag.id=a.agent_id
                LEFT JOIN room_members rm ON rm.room_id=a.room_id AND rm.agent_id=a.agent_id
                WHERE a.batch_id IN (SELECT value FROM json_each(?))
            """, (bjson,)).fetchall()
            by_batch = {}
            for bid, iid, deps_j, djid, daid, dname, dst in batch_rows:
                try:
                    deps = json.loads(deps_j or "[]")
                except Exception:
                    deps = []
                by_batch.setdefault(bid, []).append((iid, deps, djid or "", daid, dname, dst))
            for jid, (bid, iid, _) in assign_map.items():
                if not bid or not iid:
                    continue
                for c_iid, deps, djid, daid, dname, dst in by_batch.get(bid, ()):
                    if iid in deps and djid:
                        downstream_by_job.setdefault(jid, []).append({
                            "itemId": c_iid, "jobId": djid, "agentId": daid,
                            "agentName": dname, "status": dst,
                        })

        # Pipeline downstream steps
        for p_jid, next_jid, next_aid, next_name, next_st in c.execute("""
            SELECT s1.job_id, s2.job_id, s2.agent_id,
                   COALESCE(NULLIF(rm.display_name,''), ag.name, s2.agent_id),
                   COALESCE(j2.status, s2.status)
            FROM pipeline_steps s1
            JOIN pipeline_steps s2 ON s2.pipeline_id=s1.pipeline_id AND s2.step_order=s1.step_order+1
            LEFT JOIN dispatch_jobs j2 ON j2.job_id=s2.job_id
            LEFT JOIN room_pipelines p ON p.pipeline_id=s1.pipeline_id
            LEFT JOIN agents ag ON ag.id=s2.agent_id
            LEFT JOIN room_members rm ON rm.room_id=p.room_id AND rm.agent_id=s2.agent_id
            WHERE s1.job_id IN (SELECT value FROM json_each(?)) AND COALESCE(s2.job_id,'')!=''
        """, (jjson,)):
            downstream_by_job.setdefault(p_jid, []).append({
                "jobId": next_jid, "agentId": next_aid, "agentName": next_name, "status": next_st,
            })

        # R06: 以 dispatch_attempts 实际开始事件（started_at > 0 且当前尝试已 started，或任务已 completed）为准，
        # 严格区分排队(pending)、领取(claimed)、实际开工(started)、重试等待(pending/claimed)与完成(completed)。
        ds_jids = sorted({
            d["jobId"] for ds_list in downstream_by_job.values() for d in ds_list if d.get("jobId")
        })
        if ds_jids:
            ds_json = json.dumps(ds_jids)
            ds_att_stats = {}
            for djid, a_st, s_at in c.execute("""
                SELECT job_id, status, COALESCE(started_at, 0)
                FROM dispatch_attempts
                WHERE job_id IN (SELECT value FROM json_each(?))
                ORDER BY created_at ASC, rowid ASC
            """, (ds_json,)):
                info = ds_att_stats.setdefault(djid, {"startedCount": 0, "activeStarted": False, "latestStatus": ""})
                if int(s_at or 0) > 0:
                    info["startedCount"] += 1
                if a_st == "started" and int(s_at or 0) > 0:
                    info["activeStarted"] = True
                info["latestStatus"] = a_st or ""
            for ds_list in downstream_by_job.values():
                for d in ds_list:
                    info = ds_att_stats.get(d.get("jobId") or "") or {"startedCount": 0, "activeStarted": False, "latestStatus": ""}
                    dst = d.get("status") or ""
                    d["startedCount"] = info["startedCount"]
                    d["latestAttemptStatus"] = info["latestStatus"]
                    d["started"] = bool(dst == "completed" or (dst == "active" and info["activeStarted"]))

        # Guard & bridge config lookup only for open jobs
        bridge_cfgs_by_room = {}
        open_pairs = sorted({(r["roomId"], r["agentId"]) for r in items if r.get("status") not in ("completed", "failed", "cancelled")})
        for rid_p, aid_p in open_pairs:
            guard_map[(rid_p, aid_p)] = store.check_guard(rid_p, aid_p)
            if rid_p not in bridge_cfgs_by_room:
                bridge_cfgs_by_room[rid_p] = store.get_bridge_cfgs(rid_p) or {}
        # Failed originals need their active hold even when a detail view
        # contains no pending tasks. Avoid probing offline members for this.
        provider_rooms = {r["roomId"] for r in items if r.get("status") in
                          ("pending","sent_unknown") or r.get("reason") in CAUSES}
        for rid_p in provider_rooms:
            for held in holds(store.conn,rid_p,as_of):
                provider_map[(rid_p,held["agentId"])] = held

    # Live status probes strictly outside store.lock (lock ordering invariant), deduplicated per (roomId, agentId).
    # Use O(1) in-memory bridge/poll/last_seen checks to avoid OS process enumeration on hot board reads.
    live_cache = {}
    if guard_map:
        for rid_p, aid_p in guard_map:
            bstat = server.bridge_stat(aid_p, rid_p) if server else {}
            bcfg = (bridge_cfgs_by_room.get(rid_p) or {}).get(aid_p) or {}
            if server and hasattr(server, "get_active_polls"):
                active_polls = int(server.get_active_polls(aid_p, rid_p) or 0)
            else:
                active_polls = int((getattr(server, "active_polls", {}) or {}).get((rid_p, aid_p), 0) or 0)
            last_sec = server.last_seen_sec(aid_p, rid_p) if (server and hasattr(server, "last_seen_sec")) else -1
            is_online = bool(bstat.get("running") or active_polls > 0 or (0 <= last_sec < 45))
            lv_state = "working" if (bstat.get("running") and bstat.get("busy")) else ("online" if is_online else "offline")
            live_cache[(rid_p, aid_p)] = {
                "liveness": {"state": lv_state},
                "bridgeRunning": bool(bstat.get("running")),
                "hasBridgeCfg": bool((bcfg.get("cmd") or "").strip()),
            }

    for row in items:
        jid = row["jobId"]
        rid_i = row["roomId"]
        aid_i = row["agentId"]
        pend_d, done_d = dec_stats.get(jid, (0, 0))
        bid, item_id, deliv_hint = assign_map.get(jid, ("", "", ""))
        audit_st = review_map.get(jid, "")
        sub_j = subs_by_job.get(jid) or {"files": set(), "bodies": set()}
        sub_m = subs_by_msg.get(row.get("resultMsgId") or "") or {"files": set(), "bodies": set()}
        file_vers = sorted(sub_j["files"] | sub_m["files"])
        body_vers = sorted(sub_j["bodies"] | sub_m["bodies"])
        trig_txt = msg_texts.get(row.get("triggerMsgId") or "", "")
        res_txt = msg_texts.get(row.get("resultMsgId") or "", "")
        chk_items = checklist_by_job.get(jid) or []
        chk_req = [x for x in chk_items if x["required"]]
        req_files = _extract_required_files_hint(deliv_hint, trig_txt, opts_map.get(jid)) or bool(chk_req)
        chk_vids = sorted({x["versionId"] for x in chk_items if x["versionId"]})
        file_vers = sorted(set(file_vers) | set(chk_vids))

        ctx = {
            "requiresFiles": req_files,
            "checklistRequired": chk_req,
            "deliverableHint": deliv_hint,
            "fileVersions": file_vers,
            "bodyVersions": body_vers,
            "acceptedVersions": accepted_vids,
            "returnedVersions": returned_vids,
            "pendingDecisions": pend_d,
            "decidedCount": done_d,
            "auditState": audit_st,
            "batchId": bid,
            "itemId": item_id,
            "downstreamJobs": downstream_by_job.get(jid) or [],
            "resultText": res_txt,
            "sealed": jid in sealed_jobs,
        }
        execution = _derive_execution(row, as_of)
        delivery, review = _derive_delivery_and_review(row, ctx)
        row["sealed"] = jid in sealed_jobs
        live_info = live_cache.get((rid_i, aid_i))
        guard_info = guard_map.get((rid_i, aid_i))
        if row.get("status") in ("failed","sent_unknown") and row.get("reason") in CAUSES:
            row["diagnosis"]=description(row["reason"])
        if row.get("status") in ("pending","failed","sent_unknown") and (rid_i,aid_i) in provider_map:
            held=provider_map[rid_i,aid_i]
            row["providerHold"]={key:held[key] for key in ("code","title","advice","until")}
        blockers = _derive_blockers(row, as_of, live_info, guard_info)
        actions = _derive_actions(row, delivery, review, blockers, caps=caps, surface=surface, live_info=live_info)
        todo_count = pend_d + int(row.get("status") == "sent_unknown") + int(row.get("subState") == "awaiting_human_body") + int(delivery["tier"] in ("awaiting_files", "pending_acceptance"))
        revision = _revision_token(
            row.get("updatedAt", 0), row.get("status", ""), row.get("attemptId", ""),
            row.get("attemptStatus", ""), row.get("subState", ""), row.get("resultMsgId", ""),
            delivery["tier"], review["state"], pend_d, done_d, len(file_vers),
            len(review["downstreamJobs"]), [b["code"] for b in blockers],
        )
        row["revision"] = revision
        row["execution"] = execution
        row["delivery"] = delivery
        row["reviewSummary"] = review
        if not detail_mode:
            row["review"] = review
        row["blockers"] = blockers
        row["actions"] = actions
        row["artifactCount"] = delivery["artifactCount"]
        row["todoCount"] = todo_count
        row["taskView"] = {
            "roomId": rid_i,
            "jobId": jid,
            "revision": revision,
            "execution": execution,
            "delivery": delivery,
            "review": review,
            "blockers": blockers,
            "actions": actions,
            "artifactCount": delivery["artifactCount"],
            "todoCount": todo_count,
            "updatedAt": int(row.get("updatedAt") or 0),
        }
        if bid and not row.get("batchId"):
            row["batchId"] = bid
        if item_id and not row.get("itemId"):
            row["itemId"] = item_id
    return items


def build_message_task_cards(server, store, rid, msg_ids, *, caps=None, surface="desktop"):
    """Build in-chat task cards keyed by trigger_msg_id for the visible message window only.

    Plain chat messages with no dispatch_jobs produce no card.
    R13: task_cards 功能开关停用时返回空映射。
    """
    if not rid or not msg_ids:
        return {}
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "task_cards"):
        return {}
    clean_ids = list(dict.fromkeys(str(m) for m in msg_ids if m))
    if not clean_ids:
        return {}
    mjson = json.dumps(clean_ids)
    with store.lock:
        c = store.conn
        jids = [
            r[0] for r in c.execute("""
                SELECT job_id FROM dispatch_jobs
                WHERE room_id=? AND trigger_msg_id IN (SELECT value FROM json_each(?))
                  AND collaboration_kind NOT IN ('discussion','plan')
                ORDER BY rowid ASC
            """, (rid, mjson))
        ]
    if not jids:
        return {}

    as_of = int(time.time() * 1000)
    _, board = read_jobs(server, room=rid, limit=2**31, matrix=True, matrix_keys=jids, snapshot_at=as_of)
    items = board.get("items") or []
    if not items:
        return {}
    _apply_progress(server, items)
    enrich_task_views(server, items, as_of, caps=caps, surface=surface)

    # Fetch bounded recent attempts & result seqs for expandable card details
    jjson = json.dumps([it["jobId"] for it in items])
    attempts_by_job = {}
    result_seq_map = {}
    with store.lock:
        c = store.conn
        for jid, att_id, ast, asub, created, started, ended, outc, reason in c.execute("""
            SELECT job_id, attempt_id, status, COALESCE(sub_state,''), created_at, started_at,
                   completed_at, COALESCE(outcome_type,''), COALESCE(NULLIF(error_code,''),invalidation_reason,'')
            FROM dispatch_attempts
            WHERE job_id IN (SELECT value FROM json_each(?))
            ORDER BY created_at DESC, rowid DESC
        """, (jjson,)):
            lst = attempts_by_job.setdefault(jid, [])
            if len(lst) < 8:
                lst.append({
                    "id": att_id, "status": ast, "subState": asub,
                    "createdAt": int(created or 0), "startedAt": int(started or 0),
                    "endedAt": int(ended or 0), "outcome": outc, "reason": reason,
                })
        res_mids = sorted({it["resultMsgId"] for it in items if it.get("resultMsgId")})
        if res_mids:
            for mid, seq, author, preview in c.execute("""
                SELECT msg_id, seq, author_name, substr(text, 1, 100)
                FROM messages
                WHERE room_id=? AND msg_id IN (SELECT value FROM json_each(?))
            """, (rid, json.dumps(res_mids))):
                result_seq_map[mid] = {"id": mid, "seq": int(seq or 0), "author": author or "", "preview": preview or ""}

    by_trigger = {}
    for it in items:
        mid = it.get("triggerMsgId") or ""
        if not mid:
            continue
        by_trigger.setdefault(mid, []).append(it)

    cards = {}
    for mid, group_items in by_trigger.items():
        batch_id = next((it.get("batchId") for it in group_items if it.get("batchId")), "")
        batch_summary = summarize_batch(group_items, batch_key=(f"batch:{batch_id}" if batch_id else f"msg:{mid}"))
        max_upd = max((int(it.get("updatedAt") or 0) for it in group_items), default=0)
        card_rev = _revision_token(mid, max_upd, [it["revision"] for it in group_items])
        task_entries = []
        for it in group_items:
            res_info = result_seq_map.get(it.get("resultMsgId") or "")
            if res_info and it.get("sealed"):
                res_info = {**res_info, "preview": "独立核对已交，等待其他成员"}
            task_entries.append({
                "roomId": it["roomId"],
                "jobId": it["jobId"],
                "agentId": it["agentId"],
                "agentName": it["agentName"],
                "mode": it["mode"],
                "revision": it["revision"],
                "status": it["status"],
                "label": it["label"],
                "diagnosis": it.get("diagnosis"),
                "execution": it["execution"],
                "delivery": it["delivery"],
                "review": it["review"],
                "blockers": it["blockers"],
                "actions": it["actions"],
                "artifactCount": it["artifactCount"],
                "todoCount": it["todoCount"],
                "updatedAt": it["updatedAt"],
                "attempts": attempts_by_job.get(it["jobId"]) or [],
                "resultMessage": res_info,
            })
        cards[mid] = {
            "roomId": rid,
            "triggerMsgId": mid,
            "batchId": batch_id,
            "revision": card_rev,
            "updatedAt": max_upd,
            "summary": batch_summary,
            "artifactCount": sum(t["artifactCount"] for t in task_entries),
            "todoCount": sum(t["todoCount"] for t in task_entries),
            "tasks": task_entries,
        }
    return cards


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
              *, permitted=None, roster=True, matrix_keys=None, snapshot_at=None,
              caps=None, surface="desktop"):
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
    if not matrix and items:
        enrich_task_views(server, items, as_of, caps=caps, surface=surface, detail_mode=bool(detail))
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

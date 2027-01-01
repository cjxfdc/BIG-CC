"""Safe, task-only recovery for an explicit CLI model rejection."""
from agentchat_winjob import cli_model, cli_tool, split_cli_command
import agentchat_delivery as delivery
import hashlib
import json


def ensure_recovery_ops_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recovery_operations(
          room_id TEXT NOT NULL,
          operation_id TEXT NOT NULL,
          action TEXT NOT NULL,
          request_hash TEXT NOT NULL,
          result_json TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          PRIMARY KEY(room_id, operation_id))
    """)


def _req_hash(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _attempt_written_files(c, rid, job_id, attempt_id=""):
    """Return any artifact submissions recorded by this job/attempt so written work is never silently re-run."""
    if attempt_id:
        rows = c.execute("""
            SELECT s.version_id, v.artifact_id, a.rel_path, v.digest, v.size, s.created_at
              FROM work_submissions s
              JOIN work_versions v ON v.id=s.version_id
              JOIN work_artifacts a ON a.id=v.artifact_id
             WHERE a.room_id=? AND (s.attempt_id=? OR (s.job_id=? AND s.attempt_id=''))
             ORDER BY s.created_at DESC
        """, (rid, attempt_id, job_id)).fetchall()
    else:
        rows = c.execute("""
            SELECT s.version_id, v.artifact_id, a.rel_path, v.digest, v.size, s.created_at
              FROM work_submissions s
              JOIN work_versions v ON v.id=s.version_id
              JOIN work_artifacts a ON a.id=v.artifact_id
             WHERE a.room_id=? AND s.job_id=?
             ORDER BY s.created_at DESC
        """, (rid, job_id)).fetchall()
    return [
        {"versionId": r[0], "artifactId": r[1], "path": r[2], "sha256": r[3], "size": r[4], "createdAt": r[5]}
        for r in rows
    ]


def diagnose_job_recovery(store, rid, job_id=""):
    """AC-05: Unified recovery view showing started, wroteFiles, receiptComplete, and safe next actions.

    Never auto-retries uncertain outcomes. Definitive failures may be human-confirmed for retry
    only when no unverified output files exist.
    """
    import agentchat_provider as provider
    with store.lock:
        c = store.conn
        now = int(__import__("time").time() * 1000)
        sql = """
            SELECT j.job_id, j.agent_id, COALESCE(NULLIF(m.display_name,''), a.name, j.agent_id),
                   j.trigger_seq, j.status, COALESCE(j.cancel_reason,''), COALESCE(j.result_msg_id,''),
                   j.mode, m.member_config_ver,
                   COALESCE(x.attempt_id,''), COALESCE(x.status,''), COALESCE(x.error_code,''),
                   COALESCE(x.started_at,0), COALESCE(x.correction_required,0), COALESCE(x.invalidated_at,0),
                   COALESCE(x.result_msg_id,'')
              FROM dispatch_jobs j
              LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
              LEFT JOIN agents a ON a.id=j.agent_id
              LEFT JOIN dispatch_attempts x ON x.rowid=(
                  SELECT x2.rowid FROM dispatch_attempts x2
                   WHERE x2.job_id=j.job_id ORDER BY x2.created_at DESC, x2.rowid DESC LIMIT 1)
             WHERE j.room_id=?
        """
        params = [rid]
        if job_id:
            sql += " AND j.job_id=?"
            params.append(job_id)
        else:
            sql += " AND j.status IN ('failed','sent_unknown')"
        sql += " ORDER BY j.updated_at DESC, j.rowid DESC LIMIT 50"
        rows = c.execute(sql, params).fetchall()

        items = []
        for (jid, aid, aname, seq, jstatus, creason, jres, mode, mver,
             att_id, att_status, err_code, started_at, corr_req, inv_at, ares) in rows:
            wrote = _attempt_written_files(c, rid, jid, att_id)
            receipt_row = c.execute("SELECT details FROM run_receipts WHERE attempt=?", (att_id,)).fetchone() if att_id else None
            has_receipt = bool(receipt_row)
            has_result_msg = bool(jres or ares)
            receipt_complete = bool(
                (jstatus == "completed" and has_result_msg)
                or (jstatus == "failed" and has_receipt and err_code == creason and not wrote)
            )
            started = bool(started_at > 0 or att_status in ("started", "completed", "sent_unknown"))
            held = bool(mver is not None and provider.active(c, rid, aid, mver, now))
            hold_stamp = provider.queue_stamp(c, rid, aid, att_id) if (held and att_id) else ""

            if jstatus == "sent_unknown" or att_status == "sent_unknown" or (jstatus == "failed" and wrote):
                outcome_kind = "uncertain"
                summary = (
                    "检测到该单已写出文件但回执未完成，结果不明，禁止自动重跑，请先核查文件与执行日志。"
                    if wrote else "客户端中断或回执丢失，结果不明，禁止自动重跑，请先核查原客户端与落盘文件。"
                )
                can_retry = False
            elif (jstatus == "failed" and att_status == "failed" and started
                  and err_code == creason and not corr_req and not inv_at
                  and (err_code in provider.CAUSES or err_code in ("invalid_model", "context_memory_conflict"))):
                outcome_kind = "definitive_failure"
                summary = ("已有明确失败记录，未发现登记文件。请先解决接入问题并恢复队列。" if held
                           else "已有明确失败记录，未发现登记文件。重试前仍需核对实际工作目录和执行记录。")
                can_retry = not held and store.check_guard(rid, aid)["allowed"] and store.collaboration.valid_job_inputs(rid, jid)
            else:
                outcome_kind = "other"
                summary = "请刷新后查看当前任务状态。"
                can_retry = False

            items.append({
                "jobId": jid,
                "agentId": aid,
                "agentName": aname,
                "triggerSeq": int(seq or 0),
                "mode": mode,
                "status": jstatus,
                "attemptId": att_id,
                "attemptStatus": att_status,
                "errorCode": err_code or creason,
                "started": started,
                "wroteFiles": wrote,
                "wroteFileCount": len(wrote),
                "receiptComplete": receipt_complete,
                "hasReceipt": has_receipt,
                "held": held,
                "queueStamp": hold_stamp,
                "outcomeKind": outcome_kind,
                "canAutoRetry": False,
                "canConfirmRetry": bool(can_retry),
                "summary": summary,
                "verifyHints": (
                    ["核对已写出文件摘要与工作目录", "查看成员 CLI 执行日志与回执", "确认未执行后再决定是否另行派单"]
                    if outcome_kind == "uncertain"
                    else ["确认接入或额度问题已解除", "由人工点击确认后重试原单"]
                ),
            })
        return {"roomId": rid, "items": items, "uncertainCount": sum(1 for i in items if i["outcomeKind"] == "uncertain")}


def model_rejections(store, rid):
    """Only the last, definitively failed attempt in this member configuration.

    A missing reply, a pending manual correction and a sent_unknown result all
    require their own reconciliation paths. No operation changes their status.
    """
    c = store.conn
    rows = c.execute("""
        SELECT j.job_id,j.agent_id,x.attempt_id
          FROM dispatch_jobs j INDEXED BY board_activity34
          JOIN dispatch_attempts x ON x.rowid=(SELECT z.rowid FROM dispatch_attempts z
                WHERE z.job_id=j.job_id ORDER BY z.created_at DESC,z.rowid DESC LIMIT 1)
          JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
          JOIN rooms r ON r.id=j.room_id AND r.round_id=j.round_id
         WHERE j.status IN ('pending','active','sent_unknown','failed')
           AND j.room_id=? AND j.status='failed' AND j.cancel_reason='invalid_model'
           AND x.status='failed' AND x.error_code='invalid_model' AND x.correction_required=0
           AND x.invalidated_at=0
           AND x.member_config_ver=m.member_config_ver AND x.agent_id=m.agent_id
           AND j.mode='headless_cli' AND m.listen_mode=j.mode AND x.mode=j.mode
           AND COALESCE(m.draining_to_mode,'')='' AND COALESCE(r.archived,0)=0
           AND COALESCE(r.final_delivery_seq,0)=0 AND COALESCE(r.status,'')!='ended'
           AND (j.collaboration_kind IN ('discussion','plan'))=?
         ORDER BY j.created_at,j.job_id
    """, (rid, int(store.collaboration.discussing(rid)))).fetchall()
    return rows


def reset_models(store, rid, target, observed, now):
    """Reset the rejected job, only retire a still-identical inherited binding."""
    with store.write_transaction() as c:
        rows = model_rejections(store, rid)
        cfgs = store.get_bridge_cfgs()
        fixed, delayed, skipped = set(), set(), []
        retried = 0
        removed = set()
        for job, aid, attempt in rows:
            if (target and target != job) or (observed is not None and attempt not in observed):
                continue
            if _attempt_written_files(c, rid, job, attempt):
                skipped.append("已有留存文件，请先核对文件与执行记录，避免重复运行")
                continue
            if not store.check_guard(rid, aid)["allowed"] or not store.collaboration.valid_job_inputs(rid, job):
                skipped.append("已暂停、额度不足或任务依据已变化")
                continue
            cfg = cfgs.get(rid + ":" + aid) or {}
            cmd = (cfg.get("cmd") or "").strip()
            # A fixed CLI argument or a required placeholder takes precedence
            # over a job override. Do not rewrite a user-provided command.
            try:
                args = split_cli_command(cmd) if cmd else []
                explicit = bool(args and cli_model(cli_tool(args[0]), args[1:]))
            except (ValueError, IndexError, OSError):
                explicit = True
            if not cmd or explicit or "{model}" in cmd:
                skipped.append("请先核对成员启动命令和固定模型")
                continue
            frozen = dict(delivery.freeze(store, rid, aid, job))
            if frozen.get("useDefaultModel"):
                skipped.append("默认模型也已被拒绝，请改选可用模型")
                continue
            inherited = delivery.options(c, rid, "inherited:" + job)
            current = c.execute("SELECT rowid,data FROM run_options WHERE room=? AND scope=?",
                                (rid, aid)).fetchone()
            requested = frozen.pop("model", None)
            reported = c.execute("SELECT details FROM run_receipts WHERE attempt=?", (attempt,)).fetchone()
            observed_model = json.loads(reported[0]).get("requestedModel") if reported else None
            if (requested and current and inherited.get("member")==aid
                    and inherited.get("model")==requested and inherited.get("revision")==current[0]
                    and (not observed_model or observed_model==requested)
                    and not delivery.options(c,rid,job).get("model")):
                prefs = json.loads(current[1])
                if prefs.get("model")==requested:
                    prefs.pop("model")
                    delivery.save(c,rid,aid,prefs)
                    removed.add(aid)
            frozen["useDefaultModel"] = True
            delivery.save(c, rid, "fixed:" + job, frozen)
            c.execute("UPDATE dispatch_attempts SET invalidated_at=?, "
                      "invalidation_reason='auto_model_fallback',updated_at=? WHERE attempt_id=?",
                      (now, now, attempt))
            c.execute("UPDATE dispatch_jobs SET status='pending',dispatch_gen=COALESCE(dispatch_gen,1)+1,"
                      "cancel_reason='',updated_at=? WHERE job_id=? AND status='failed'", (now,job))
            fixed.add(aid)
            if not cfg.get("autoStart"):
                delayed.add(aid)
            retried += 1
        message = f"已用默认模型重新排队 {retried} 单，空间默认不变。" if retried else "没有可直接重试的任务。"
        if removed:
            message += f"已移除 {len(removed)} 名成员原先失效的模型设置。"
        if delayed:
            message += "值守已停用的成员需手动启动。"
        if skipped:
            message += " ".join(dict.fromkeys(skipped))
        return dict(ok=True, retried=retried, fixedAgents=sorted(fixed), retired=sorted(removed),
                    skipped=len(skipped), message=message)


def retry_provider_job(store, rid, job, attempt, now, *, request_id=""):
    return _retry_failed_cli(store, rid, job, attempt, now, request_id=request_id)


def retry_memory_job(store, rid, job, attempt, now, selection, *, request_id=""):
    if not isinstance(selection, dict):
        return 400, {"error": "请先核实本单适用的记忆。"}
    return _retry_failed_cli(store, rid, job, attempt, now, selection=selection, request_id=request_id)


def _retry_failed_cli(store, rid, job, attempt, now, *, selection=None, request_id=""):
    """One human-confirmed retry of one definitively failed CLI task.

    Keep the original frozen settings, job ID, budget history, and dependency
    checks. An uncertain attempt or one with written files must go through
    the verification path instead. Supports idempotent requestId for AC-07.
    """
    import agentchat_provider as provider
    op_id = str(request_id or "").strip()[:100]
    req_sig = _req_hash({"action": "retry_cli", "roomId": rid, "jobId": job, "attemptId": attempt,
                         "selection": selection}) if op_id else ""
    with store.write_transaction() as c:
        if op_id:
            ensure_recovery_ops_schema(c)
            prev = c.execute(
                "SELECT request_hash, result_json FROM recovery_operations WHERE room_id=? AND operation_id=?",
                (rid, op_id),
            ).fetchone()
            if prev:
                if prev[0] != req_sig:
                    return 409, {"error": "同一恢复操作编号已用于其他请求，请刷新后重试。"}
                res = json.loads(prev[1])
                res["idempotent"] = True
                return 200, res
        row=c.execute("""SELECT j.agent_id,x.error_code,j.trigger_seq,m.member_config_ver FROM dispatch_jobs j
          JOIN dispatch_attempts x ON x.rowid=(SELECT x2.rowid FROM dispatch_attempts x2
            WHERE x2.job_id=j.job_id ORDER BY x2.created_at DESC,x2.rowid DESC LIMIT 1)
          JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
          JOIN rooms r ON r.id=j.room_id AND r.round_id=j.round_id
          JOIN messages s ON s.room_id=j.room_id AND s.msg_id=j.trigger_msg_id
          WHERE j.room_id=? AND j.job_id=? AND x.attempt_id=?
            AND j.status='failed' AND x.status='failed' AND x.error_code=j.cancel_reason
            AND x.correction_required=0 AND x.invalidated_at=0 AND x.started_at>0
            AND x.member_config_ver=m.member_config_ver AND x.agent_id=m.agent_id
            AND j.mode='headless_cli' AND m.listen_mode=j.mode AND x.mode=j.mode
            AND COALESCE(m.draining_to_mode,'')='' AND COALESCE(r.archived,0)=0
            AND COALESCE(r.final_delivery_seq,0)=0 AND COALESCE(r.status,'')!='ended'
            AND (j.collaboration_kind IN ('discussion','plan'))=?""",
            (rid,job,attempt,int(store.collaboration.discussing(rid)))).fetchone()
        eligible = provider.CAUSES if selection is None else {"context_memory_conflict"}
        if not row or row[1] not in eligible:
            return 409,{"error":"任务、原消息或成员配置已变化，请刷新核对。"}
        aid,code,seq,version=row
        if _attempt_written_files(c, rid, job, attempt):
            return 409, {"error": "检测到该次尝试已写出文件，请先核实文件与执行记录，避免重复执行。"}
        if not store.collaboration.valid_job_inputs(rid,job):
            return 409,{"error":"任务依据已变更，请重新安排。"}
        if not store.check_guard(rid,aid)["allowed"]:
            return 409,{"error":"请先检查本地暂停和用量上限。"}
        if provider.active(c, rid, aid, version, now):
            return 409,{"error":"请先在当前空间核对接入提醒并恢复队列。"}
        reason = "provider_retry"
        if selection is not None:
            from agentchat_memory import resolve_for_job_in_tx
            error = resolve_for_job_in_tx(store, rid, aid, job, attempt, selection, now)
            if error:
                return 409, {"error": error}
            reason = "memory_retry"
        c.execute("UPDATE dispatch_attempts SET invalidated_at=?,invalidation_reason=?,updated_at=? "
                  "WHERE attempt_id=?", (now,reason,now,attempt))
        c.execute("UPDATE dispatch_jobs SET status='pending',dispatch_gen=COALESCE(dispatch_gen,1)+1,"
                  "cancel_reason='',updated_at=? WHERE job_id=? AND status='failed'",(now,job))
        result = dict(ok=True, jobId=job, idempotent=False,
                      message="已将原单 #%s 重新排队，未重复派发给其他成员。" % seq)
        if op_id:
            c.execute(
                "INSERT INTO recovery_operations(room_id,operation_id,action,request_hash,result_json,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (rid, op_id, reason, req_sig, json.dumps(result, ensure_ascii=False), now),
            )
        return 200, result

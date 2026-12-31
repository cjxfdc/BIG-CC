"""Safe, task-only recovery for an explicit CLI model rejection."""
from agentchat_winjob import cli_model, cli_tool, split_cli_command
import agentchat_delivery as delivery
import json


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


def retry_provider_job(store, rid, job, attempt, now):
    return _retry_failed_cli(store, rid, job, attempt, now)


def retry_memory_job(store, rid, job, attempt, now, selection):
    if not isinstance(selection, dict):
        return 400, {"error": "请先核实本单适用的记忆。"}
    return _retry_failed_cli(store, rid, job, attempt, now, selection=selection)


def _retry_failed_cli(store, rid, job, attempt, now, *, selection=None):
    """One human-confirmed retry of one definitively failed CLI task.

    Keep the original frozen settings, job ID, budget history, and dependency
    checks. An uncertain attempt must go through the verification path instead.
    """
    import agentchat_provider as provider
    with store.write_transaction() as c:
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
        return 200,dict(ok=True,jobId=job,message="已将原单 #%s 重新排队，未重复派发给其他成员。"%seq)

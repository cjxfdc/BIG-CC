# -*- coding: utf-8 -*-
"""AgentChat Desktop v5 统一任务调度、持久化接力与单事务状态机（纯标准库）。

严格落实 Astra 四轮审计定稿（v5）协议：
- 逻辑任务 (dispatch_jobs) 与单次领取尝试 (dispatch_attempts) 分离；
- 普通消息去重 (message_requests) + 写消息 + 派单在同一 SQLite 事务内原子提交；
- 所有模式（A/B/C）必须先落库 started 才可产生外部影响或结单，彻底取消 claimed 直接结单；
- 鉴权优先于幂等重放，异载荷重试返回 409 idempotency_conflict；
- 暂停/熔断/撤销事务内持久化作废旧 started 尝试（invalidated_at），恢复后旧尝试无权结单；
- 单空间凭据轮换仅改 room_members.room_token 并递增 token_ver，不伤及同一成员的其他空间；
- 持久化接力 (room_pipelines / pipeline_steps) + 独立幂等 PASS 结单。
"""
import agentchat_log as _diagnostics
import agentchat_provider as provider
import hashlib
import json
import re
import secrets
from agentchat_auth import protect, fingerprint, seal_task, reveal_task
import time

LEAD_ROLE_KEYWORDS = ("主笔", "负责人", "总负责人", "协调人", "牵头")
VALID_LISTEN_MODES = ("unconfirmed", "headless_cli", "window_push", "long_poll")
VALID_POLL_TIMEOUTS = (45, 55, 120, 180, 240, 300)
_PASS_RE = re.compile(r"""^[\s`"'【\[（(]*PASS[\s`"'】\]）)。.!！]*$""", re.IGNORECASE)


class DecisionInputError(ValueError):
    """A recoverable validation error before dispatch completion."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _is_pass_body(text):
    return bool(_PASS_RE.fullmatch(str(text or "")))


def now_ms():
    return int(time.time() * 1000)


def payload_hash(outcome_type, text=""):
    raw = "%s|%s" % (str(outcome_type or ""), str(text or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _is_default_lead_role(role):
    r = str(role or "").strip()
    return any(k in r for k in LEAD_ROLE_KEYWORDS)


def ensure_dispatch_schema(conn):
    """增量迁移 SQLite 表结构，100% 无损兼容旧库 agentchat.db。"""
    # 1) rooms 增量列
    rcols = [r[1] for r in conn.execute("PRAGMA table_info(rooms)").fetchall()]
    if "round_id" not in rcols:
        conn.execute("ALTER TABLE rooms ADD COLUMN round_id INTEGER DEFAULT 1")
    if "final_delivery_seq" not in rcols:
        conn.execute("ALTER TABLE rooms ADD COLUMN final_delivery_seq INTEGER DEFAULT 0")
    if "final_delivery_by" not in rcols:
        conn.execute("ALTER TABLE rooms ADD COLUMN final_delivery_by TEXT DEFAULT ''")

    # 2) room_members 增量列
    mcols = [r[1] for r in conn.execute("PRAGMA table_info(room_members)").fetchall()]
    is_lead_new = "is_lead" not in mcols
    add_member_cols = [
        ("listen_mode", "TEXT DEFAULT 'unconfirmed'"),
        ("draining_to_mode", "TEXT DEFAULT ''"),
        ("drain_deadline_at", "INTEGER DEFAULT 0"),
        ("member_config_ver", "INTEGER DEFAULT 1"),
        ("token_ver", "INTEGER DEFAULT 1"),
        ("handoff_seq", "INTEGER DEFAULT 0"),
        ("trigger_policy", "TEXT DEFAULT 'mention'"),
        ("is_lead", "INTEGER DEFAULT 0"),
        ("push_policy", "TEXT DEFAULT 'manual_alert'"),
        ("push_handoff", "TEXT NOT NULL DEFAULT ''"),
        ("target_hwnd", "INTEGER DEFAULT 0"),
        ("target_pid", "INTEGER DEFAULT 0"),
        ("target_proc_ctime", "INTEGER DEFAULT 0"),
        ("target_process", "TEXT DEFAULT ''"),
        ("target_title_hint", "TEXT DEFAULT ''"),
        ("poll_timeout", "INTEGER DEFAULT 55"),
        ("cli_allow_edit", "INTEGER DEFAULT 0"),
        ("cli_allow_exec", "INTEGER DEFAULT 0"),
    ]
    for col, spec in add_member_cols:
        if col not in mcols:
            conn.execute("ALTER TABLE room_members ADD COLUMN %s %s" % (col, spec))
    if is_lead_new:
        for r_id, a_id, role in conn.execute(
                "SELECT room_id, agent_id, COALESCE(role,'') FROM room_members").fetchall():
            if _is_default_lead_role(role):
                conn.execute(
                    "UPDATE room_members SET is_lead=1 WHERE room_id=? AND agent_id=?",
                    (r_id, a_id))

    # 3) 五张新表
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS provider_holds(
          room_id TEXT NOT NULL, agent_id TEXT NOT NULL, member_ver INTEGER NOT NULL,
          job_id TEXT NOT NULL, attempt_id TEXT NOT NULL, code TEXT NOT NULL,
          created_at INTEGER NOT NULL, until_at INTEGER NOT NULL,
          failures INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(room_id,agent_id)
        );
        CREATE TABLE IF NOT EXISTS message_requests(
          room_id TEXT NOT NULL,
          author_id TEXT NOT NULL,
          client_request_id TEXT NOT NULL,
          msg_id TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          PRIMARY KEY(room_id, author_id, client_request_id)
        );
        CREATE TABLE IF NOT EXISTS dispatch_jobs(
          job_id TEXT PRIMARY KEY,
          room_id TEXT NOT NULL,
          agent_id TEXT NOT NULL,
          trigger_msg_id TEXT NOT NULL,
          trigger_seq INTEGER NOT NULL,
          round_id INTEGER NOT NULL DEFAULT 1,
          pipeline_step_id TEXT DEFAULT '',
          allow_final_delivery INTEGER DEFAULT 0,
          mode TEXT NOT NULL DEFAULT 'long_poll',
          status TEXT NOT NULL DEFAULT 'pending',
          result_msg_id TEXT DEFAULT '',
          cancel_reason TEXT DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          UNIQUE(room_id, agent_id, trigger_msg_id)
        );
        CREATE INDEX IF NOT EXISTS idx_djobs_room_status
          ON dispatch_jobs(room_id, status, created_at);
        CREATE INDEX IF NOT EXISTS idx_djobs_agent_mode
          ON dispatch_jobs(room_id, agent_id, mode, status);
        CREATE TABLE IF NOT EXISTS dispatch_attempts(
          attempt_id TEXT PRIMARY KEY,
          job_id TEXT NOT NULL,
          room_id TEXT NOT NULL,
          agent_id TEXT NOT NULL,
          member_config_ver INTEGER NOT NULL DEFAULT 1,
          mode TEXT NOT NULL,
          consumer_id TEXT DEFAULT '',
          status TEXT NOT NULL DEFAULT 'claimed',
          sub_state TEXT DEFAULT '',
          lease_expires_at INTEGER DEFAULT 0,
          started_at INTEGER DEFAULT 0,
          invalidated_at INTEGER DEFAULT 0,
          invalidation_reason TEXT DEFAULT '',
          outcome_type TEXT DEFAULT '',
          payload_hash TEXT DEFAULT '',
          result_msg_id TEXT DEFAULT '',
          budget_reserved INTEGER DEFAULT 0,
          error_code TEXT DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_datt_job ON dispatch_attempts(job_id, status);
        CREATE INDEX IF NOT EXISTS idx_datt_room_agent
          ON dispatch_attempts(room_id, agent_id, status);
        CREATE TABLE IF NOT EXISTS final_delivery_records(
          record_id TEXT PRIMARY KEY,
          room_id TEXT NOT NULL,
          round_id INTEGER NOT NULL DEFAULT 1,
          msg_id TEXT NOT NULL DEFAULT '',
          msg_seq INTEGER NOT NULL DEFAULT 0,
          actor_id TEXT NOT NULL DEFAULT '',
          actor_name TEXT NOT NULL DEFAULT '',
          trigger_source TEXT NOT NULL DEFAULT 'explicit',
          remaining_policy TEXT NOT NULL DEFAULT 'none',
          affected_json TEXT NOT NULL DEFAULT '[]',
          created_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_fdr_room
          ON final_delivery_records(room_id, created_at);
        CREATE TABLE IF NOT EXISTS room_pipelines(
          pipeline_id TEXT PRIMARY KEY,
          room_id TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'running',
          current_step INTEGER NOT NULL DEFAULT 1,
          total_steps INTEGER NOT NULL DEFAULT 1,
          prompt TEXT DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rpipe_room ON room_pipelines(room_id, status);
        CREATE TABLE IF NOT EXISTS pipeline_steps(
          step_id TEXT PRIMARY KEY,
          pipeline_id TEXT NOT NULL,
          step_order INTEGER NOT NULL,
          agent_id TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          job_id TEXT DEFAULT '',
          result_msg_id TEXT DEFAULT '',
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_psteps_pipe ON pipeline_steps(pipeline_id, step_order);
        """
    )

    if "failures" not in {r[1] for r in conn.execute("PRAGMA table_info(provider_holds)")}:
        conn.execute("ALTER TABLE provider_holds ADD COLUMN failures INTEGER NOT NULL DEFAULT 1")
    if "payload_hash" not in {r[1] for r in conn.execute("PRAGMA table_info(message_requests)")}:
        conn.execute("ALTER TABLE message_requests ADD COLUMN payload_hash TEXT NOT NULL DEFAULT ''")

    # 4) 二期（模式 B）增量列（100% 无损兼容一期已建库）
    jcols = [r[1] for r in conn.execute("PRAGMA table_info(dispatch_jobs)").fetchall()]
    for col, spec in [
        ("dispatch_gen", "INTEGER NOT NULL DEFAULT 1"),
        ("requires_body", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col not in jcols:
            conn.execute("ALTER TABLE dispatch_jobs ADD COLUMN %s %s" % (col, spec))

    if "requires_body" not in {r[1] for r in conn.execute("PRAGMA table_info(pipeline_steps)")}:
        conn.execute("ALTER TABLE pipeline_steps ADD COLUMN requires_body INTEGER NOT NULL DEFAULT 0")

    acols = [r[1] for r in conn.execute("PRAGMA table_info(dispatch_attempts)").fetchall()]
    for col, spec in [
        ("prompt_body", "TEXT DEFAULT ''"),
        ("attempt_token", "TEXT DEFAULT ''"),
        ("attempt_token_ver", "INTEGER NOT NULL DEFAULT 1"),
        ("attempt_token_expires_at", "INTEGER DEFAULT 0"),
        ("op_id", "TEXT DEFAULT ''"),
        ("last_renew_op_id", "TEXT DEFAULT ''"),
        ("completion_receipt_json", "TEXT DEFAULT ''"),
        ("completed_at", "INTEGER DEFAULT 0"),
        ("execution_seen_at", "INTEGER NOT NULL DEFAULT 0"),
        ("runtime_model", "TEXT NOT NULL DEFAULT ''"),
        ("last_new_step_at", "INTEGER NOT NULL DEFAULT 0"),
        ("last_step_digest", "TEXT NOT NULL DEFAULT ''"),
        ("correction_required", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col not in acols:
            conn.execute("ALTER TABLE dispatch_attempts ADD COLUMN %s %s" % (col, spec))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_datt_token ON dispatch_attempts(attempt_token)"
    )


class DispatchEngine:
    """挂接在 Store 上的 v5 单事务任务调度与持久化接力引擎。"""

    def __init__(self, store):
        self.store = store

    # ---------- 基础查询 ----------
    def room_round_info(self, rid):
        with self.store.lock:
            r = self.store.conn.execute(
                "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), "
                "COALESCE(final_delivery_by,''), COALESCE(status,'') "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not r:
            return None
        return {
            "roundId": int(r[0] or 1),
            "finalDeliverySeq": int(r[1] or 0),
            "finalDeliveryBy": r[2] or "",
            "status": r[3] or "",
        }

    def member_config(self, rid, aid):
        with self.store.lock:
            r = self.store.conn.execute(
                "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(draining_to_mode,''), "
                "COALESCE(drain_deadline_at,0), COALESCE(member_config_ver,1), "
                "COALESCE(token_ver,1), COALESCE(handoff_seq,0), "
                "COALESCE(trigger_policy,'mention'), COALESCE(is_lead,0), "
                "COALESCE(push_policy,'manual_alert'), COALESCE(target_hwnd,0), "
                "COALESCE(target_process,''), COALESCE(target_title_hint,''), "
                "COALESCE(poll_timeout,55), COALESCE(cli_allow_edit,0), "
                "COALESCE(cli_allow_exec,0), COALESCE(role,''),push_handoff "
                "FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
        if not r:
            return None
        return {
            "listenMode": r[0] or "unconfirmed",
            "drainingToMode": r[1] or "",
            "drainDeadlineAt": int(r[2] or 0),
            "memberConfigVer": int(r[3] or 1),
            "tokenVer": int(r[4] or 1),
            "handoffSeq": int(r[5] or 0),
            "triggerPolicy": r[6] or "mention",
            "isLead": bool(r[7]),
            "pushPolicy": r[8] or "manual_alert",
            "targetHwnd": int(r[9] or 0),
            "targetProcess": r[10] or "",
            "targetTitleHint": r[11] or "",
            "pollTimeout": int(r[12] or 55),
            "cliAllowEdit": bool(r[13]),
            "cliAllowExec": bool(r[14]),
            "role": r[15] or "",
            "pushHandoff": r[16] or "",
        }

    def _row_to_job(self, r):
        return {
            "jobId": r[0], "roomId": r[1], "agentId": r[2],
            "triggerMsgId": r[3], "triggerSeq": int(r[4] or 0),
            "roundId": int(r[5] or 1), "pipelineStepId": r[6] or "",
            "allowFinalDelivery": bool(r[7]), "mode": r[8] or "",
            "status": r[9] or "", "resultMsgId": r[10] or "",
            "cancelReason": r[11] or "", "createdAt": int(r[12] or 0),
            "updatedAt": int(r[13] or 0),
        }

    def _row_to_attempt(self, r):
        return {
            "attemptId": r[0], "jobId": r[1], "roomId": r[2], "agentId": r[3],
            "memberConfigVer": int(r[4] or 1), "mode": r[5] or "",
            "consumerId": r[6] or "", "status": r[7] or "", "subState": r[8] or "",
            "leaseExpiresAt": int(r[9] or 0), "startedAt": int(r[10] or 0),
            "invalidatedAt": int(r[11] or 0), "invalidationReason": r[12] or "",
            "outcomeType": r[13] or "", "payloadHash": r[14] or "",
            "resultMsgId": r[15] or "", "budgetReserved": bool(r[16]),
            "errorCode": r[17] or "", "createdAt": int(r[18] or 0),
            "updatedAt": int(r[19] or 0),
        }

    # ---------- 事务内工具（调用方须已持有 self.store.lock） ----------
    def _create_jobs_in_tx(self, rid, msg_id, seq, author_type, author_id,
                           mentions, simulated=False, hop=0,
                           pipeline_step_id="", pipeline_target_agent=None, *, named_only=False):
        c = self.store.conn
        if author_type == "human" and not simulated and (
                self.store.global_paused() or self.store.is_room_paused(rid)):
            # A message written while paused is never silently replayed to a new lead.
            c.execute("UPDATE messages SET dispatch_suspended=1 WHERE room_id=? AND msg_id=?", (rid, msg_id))
            return []
        if self.store.collaboration.discussing(rid):
            if author_type == "human" and not simulated:
                return self.store.collaboration.route_discussion(rid, msg_id, seq, mentions=mentions)
            if author_type == "agent" and not simulated and mentions:
                if self.store.global_paused() or self.store.is_room_paused(rid):
                    return []
                return self.store.collaboration.route_discussion(
                    rid, msg_id, seq, mentions=mentions,
                    author_type="agent", author_id=author_id)
            return []
        rm = c.execute(
            "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
            "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not rm:
            return []
        round_id, fd_seq, rm_status = int(rm[0] or 1), int(rm[1] or 0), rm[2] or ""
        if rm_status == "ended" or fd_seq > 0:
            return []
        # 检查全局暂停 / 本群暂停
        if self.store.global_paused() or self.store.is_room_paused(rid):
            return []

        now = now_ms()
        created = []
        mention_set = set(mentions or [])

        # 1) 系统接力提示：仅派指定下一棒单一成员
        if pipeline_step_id and pipeline_target_agent:
            row = c.execute(
                "SELECT COALESCE(m.listen_mode,'unconfirmed'), COALESCE(m.draining_to_mode,''), "
                "s.requires_body FROM room_members m JOIN pipeline_steps s ON s.step_id=? "
                "WHERE m.room_id=? AND m.agent_id=?",
                (pipeline_step_id, rid, pipeline_target_agent)).fetchone()
            if row and row[0] != "unconfirmed":
                # A paused next member must keep a pending handoff. Claim/start recheck permission.
                target_mode = row[1] or row[0]
                jid = "job_" + secrets.token_hex(6)
                c.execute(
                    "INSERT OR IGNORE INTO dispatch_jobs("
                    "job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                    "pipeline_step_id,allow_final_delivery,mode,status,created_at,updated_at,requires_body) "
                    "VALUES(?,?,?,?,?,?,?,0,?,'pending',?,?,?)",
                    (jid, rid, pipeline_target_agent, msg_id, seq, round_id,
                     pipeline_step_id, target_mode, now, now, row[2]))
                if c.execute("SELECT changes()").fetchone()[0] > 0:
                    created.append(jid)
                    c.execute(
                        "UPDATE pipeline_steps SET job_id=?, status='dispatched', updated_at=? "
                        "WHERE step_id=?", (jid, now, pipeline_step_id))
            if created:
                import agentchat_delivery as delivery
                for jid in created:
                    j_aid = c.execute("SELECT agent_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()
                    if j_aid:
                        delivery.snapshot_queued(self.store, rid, j_aid[0], jid)
            return created

        # 2) 普通消息：排除普通系统消息与模拟消息
        if simulated or author_type == "system":
            return []

        rows = c.execute(
            "SELECT agent_id, COALESCE(listen_mode,'unconfirmed'), "
            "COALESCE(draining_to_mode,''), COALESCE(trigger_policy,'mention') "
            "FROM room_members WHERE room_id=?", (rid,)).fetchall()
        for aid, lmode, drain_to, trig_pol in rows:
            if aid == author_id:
                continue
            if lmode == "unconfirmed":
                continue
            if aid not in mention_set and self.store.get_agent_guard(rid, aid).get("paused"):
                continue
            should = False
            if aid in mention_set:
                should = True
            elif not named_only and trig_pol == "all":
                # all 触发保留 hop_limit=2 保护（人类消息 hop=0 不受限）
                if author_type == "human" or int(hop or 0) < 2:
                    should = True
            if not should:
                continue
            target_mode = drain_to or lmode
            jid = "job_" + secrets.token_hex(6)
            c.execute(
                "INSERT OR IGNORE INTO dispatch_jobs("
                "job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                "pipeline_step_id,allow_final_delivery,mode,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,0,?,'pending',?,?)",
                (jid, rid, aid, msg_id, seq, round_id, "", target_mode, now, now))
            if c.execute("SELECT changes()").fetchone()[0] > 0:
                created.append(jid)
        if created:
            import agentchat_delivery as delivery
            for jid in created:
                j_aid = c.execute("SELECT agent_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()
                if j_aid:
                    delivery.snapshot_queued(self.store, rid, j_aid[0], jid)
        return created

    def _invalidate_in_tx(self, scope, rid=None, aid=None, trigger_msg_id=None, reason="", exclude_job_id=""):
        c = self.store.conn
        now = now_ms()
        where = ["1=1"]
        params = []
        if scope == "room" and rid:
            where.append("room_id=?")
            params.append(rid)
        elif scope == "member" and rid and aid:
            where.append("room_id=? AND agent_id=?")
            params.extend([rid, aid])
        elif scope == "message" and trigger_msg_id:
            where.append("trigger_msg_id=?")
            params.append(trigger_msg_id)
        elif scope == "global":
            pass
        else:
            return {"cancelled": 0, "invalidated": 0}
        if exclude_job_id:
            where.append("job_id<>?")
            params.append(exclude_job_id)

        w_sql = " AND ".join(where)
        # 1) pending jobs -> cancelled
        c.execute(
            "UPDATE dispatch_jobs SET status='cancelled', cancel_reason=?, updated_at=? "
            "WHERE status='pending' AND " + w_sql,
            [reason, now] + params)
        n_canc = c.execute("SELECT changes()").fetchone()[0]

        # 2) claimed attempts -> cancelled & their active jobs -> cancelled
        claimed_rows = c.execute(
            "SELECT attempt_id, job_id FROM dispatch_attempts "
            "WHERE status='claimed' AND job_id IN (SELECT job_id FROM dispatch_jobs WHERE " + w_sql + ")",
            params).fetchall()
        for att_id, j_id in claimed_rows:
            c.execute(
                "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                "invalidation_reason=?, updated_at=? WHERE attempt_id=?",
                (now, reason, now, att_id))
            c.execute(
                "UPDATE dispatch_jobs SET status='cancelled', cancel_reason=?, updated_at=? "
                "WHERE job_id=? AND status='active'",
                (reason, now, j_id))
            n_canc += 1

        # 3) started attempts -> sent_unknown + invalidated_at (持久化作废，恢复后不可再结单！)
        started_rows = c.execute(
            "SELECT attempt_id, job_id FROM dispatch_attempts "
            "WHERE status='started' AND job_id IN (SELECT job_id FROM dispatch_jobs WHERE " + w_sql + ")",
            params).fetchall()
        n_inv = 0
        for att_id, j_id in started_rows:
            c.execute(
                "UPDATE dispatch_attempts SET status='sent_unknown', invalidated_at=?, "
                "invalidation_reason=?, updated_at=? WHERE attempt_id=?",
                (now, reason, now, att_id))
            c.execute(
                "UPDATE dispatch_jobs SET status='sent_unknown', cancel_reason=?, updated_at=? "
                "WHERE job_id=?",
                (reason, now, j_id))
            n_inv += 1
        return {"cancelled": n_canc, "invalidated": n_inv}

    def invalidate_attempts(self, scope, rid=None, aid=None, trigger_msg_id=None, reason=""):
        with self.store.lock:
            try:
                res = self._invalidate_in_tx(scope, rid, aid, trigger_msg_id, reason)
                self.store.conn.commit()
                return res
            except Exception:
                self.store.conn.rollback()
                raise

    def default_lead_in_tx(self, rid):
        """A selected room lead wins. Never guess from member order or names."""
        row = self.store.conn.execute(
            "SELECT phase,lead_id FROM room_collaboration WHERE room_id=?", (rid,)).fetchone()
        if row and (row[1] or row[0] != "setup"):
            return row[1] or ""
        flagged = self.store.conn.execute(
            "SELECT agent_id FROM room_members WHERE room_id=? AND is_lead=1 LIMIT 2", (rid,)).fetchall()
        return flagged[0][0] if len(flagged) == 1 else ""

    def is_lead_in_tx(self, rid, aid):
        """Effective lead check: collaboration lead_id overrides legacy room_members.is_lead."""
        if not aid:
            return False
        row = self.store.conn.execute(
            "SELECT phase,lead_id FROM room_collaboration WHERE room_id=?", (rid,)).fetchone()
        if row and (row[1] or row[0] != "setup"):
            return row[1] == aid
        r = self.store.conn.execute(
            "SELECT COALESCE(is_lead,0) FROM room_members WHERE room_id=? AND agent_id=?",
            (rid, aid)).fetchone()
        return bool(r and r[0])

    def authored_targets_in_tx(self, rid, parsed):
        """Only human chat uses fallback. Preserve real mentions in message history."""
        if parsed["ids"] or parsed["unmatched"]:
            return parsed["ids"]
        lead = self.default_lead_in_tx(rid)
        if not lead or self.store.get_agent_guard(rid, lead).get("paused"):
            return []
        return [lead]

    def preview_message_effects_in_tx(self, rid, author_type, author_id, mentions, simulated=False, hop=0):
        """在事务内预计算发言是否会实际触发模型调用/派单及目标成员列表（覆盖讨论态牵头自动派单与普通 @/all 触发）。"""
        c = self.store.conn
        if simulated or author_type == "system":
            return {"willInvoke": False, "reason": "", "targets": [], "discussing": False}
        rm = c.execute(
            "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
            "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not rm or rm[2] == "ended" or int(rm[1] or 0) > 0:
            return {"willInvoke": False, "reason": "closed", "targets": [], "discussing": False}
        if self.store.global_paused() or self.store.is_room_paused(rid):
            return {"willInvoke": False, "reason": "paused", "targets": [], "discussing": False}
        if self.store.collaboration.discussing(rid):
            if author_type == "human":
                mention_list = list(dict.fromkeys(mentions or []))
                if mention_list:
                    valid_ids = {r[0] for r in c.execute(
                        "SELECT agent_id FROM room_members WHERE room_id=? "
                        "AND COALESCE(listen_mode,'unconfirmed')<>'unconfirmed'", (rid,)).fetchall()}
                    t = [aid for aid in mention_list if aid in valid_ids]
                    return {"willInvoke": bool(t), "reason": "discussion_mention" if t else "", "targets": t, "discussing": True}
                return {"willInvoke": False, "reason": "", "targets": [], "discussing": True}
            return {"willInvoke": False, "reason": "discussion_non_human", "targets": [], "discussing": True}
        mention_set = set(mentions or [])
        targets = []
        rows = c.execute(
            "SELECT agent_id, COALESCE(listen_mode,'unconfirmed'), COALESCE(trigger_policy,'mention') "
            "FROM room_members WHERE room_id=?", (rid,)).fetchall()
        for aid, lmode, trig_pol in rows:
            if aid == author_id or lmode == "unconfirmed":
                continue
            if aid not in mention_set and self.store.get_agent_guard(rid, aid).get("paused"):
                continue
            if aid in mention_set:
                targets.append(aid)
            elif trig_pol == "all" and (author_type == "human" or int(hop or 0) < 2):
                targets.append(aid)
        return {"willInvoke": bool(targets), "reason": "mention_or_all" if targets else "", "targets": targets, "discussing": False}

    def _unfinished_jobs_in_tx(self, c, rid, exclude_job_id=""):
        sql = (
            "SELECT j.job_id,j.agent_id,COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id),"
            "j.trigger_msg_id,j.trigger_seq,COALESCE(msg.text,''),j.status,j.mode,"
            "COALESCE(x.attempt_id,''),COALESCE(x.status,''),j.created_at,j.updated_at,"
            "COALESCE(j.dispatch_gen,1) "
            "FROM dispatch_jobs j "
            "LEFT JOIN agents a ON a.id=j.agent_id "
            "LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
            "LEFT JOIN messages msg ON msg.room_id=j.room_id AND msg.msg_id=j.trigger_msg_id "
            "LEFT JOIN dispatch_attempts x ON x.rowid=("
            "  SELECT z.rowid FROM dispatch_attempts z WHERE z.job_id=j.job_id "
            "  ORDER BY z.created_at DESC, z.rowid DESC LIMIT 1) "
            "WHERE j.room_id=? AND j.status IN ('pending','active','sent_unknown') "
            "AND j.collaboration_kind NOT IN ('discussion','plan')"
        )
        params = [rid]
        if exclude_job_id:
            sql += " AND j.job_id<>?"
            params.append(exclude_job_id)
        sql += " ORDER BY j.trigger_seq ASC, j.created_at ASC, j.job_id ASC"
        out = []
        for r in c.execute(sql, params).fetchall():
            out.append({
                "jobId": r[0], "agentId": r[1], "agentName": r[2],
                "triggerMsgId": r[3], "triggerSeq": int(r[4] or 0),
                "triggerText": str(r[5] or "")[:120],
                "status": r[6], "mode": r[7],
                "latestAttemptId": r[8], "latestAttemptStatus": r[9],
                "createdAt": int(r[10] or 0), "updatedAt": int(r[11] or 0),
                "dispatchGen": int(r[12] or 1),
            })
        return out

    @staticmethod
    def _final_preview_version(round_id, cur_fd_seq, msg_id, affected):
        snap = {
            "round": int(round_id or 1),
            "lockedSeq": int(cur_fd_seq or 0),
            "msgId": str(msg_id or ""),
            "tasks": [
                [t["jobId"], t["status"], t.get("latestAttemptId", ""),
                 t.get("latestAttemptStatus", ""), int(t.get("dispatchGen", 1))]
                for t in (affected or [])
            ],
        }
        return hashlib.sha256(json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]

    def preview_final_delivery(self, rid, msg_id=""):
        with self.store.lock:
            c = self.store.conn
            rm = c.execute(
                "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(final_delivery_by,''), COALESCE(status,'') "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
            if not rm:
                return 404, {"error": "room_not_found"}
            msg_obj = None
            if msg_id:
                mrow = c.execute(
                    "SELECT msg_id,seq,author_type,author_id,author_name,text,ts FROM messages WHERE room_id=? AND msg_id=?",
                    (rid, msg_id)).fetchone()
                if not mrow:
                    return 404, {"error": "message_not_found"}
                msg_obj = {
                    "id": mrow[0], "seq": int(mrow[1] or 0), "authorType": mrow[2],
                    "authorId": mrow[3], "authorName": mrow[4],
                    "text": str(mrow[5] or "")[:240], "ts": int(mrow[6] or 0),
                }
            affected = self._unfinished_jobs_in_tx(c, rid)
            pver = self._final_preview_version(rm[0], rm[1], msg_id, affected)
            return 200, {
                "roomId": rid,
                "roundId": int(rm[0] or 1),
                "alreadyLocked": int(rm[1] or 0) > 0,
                "finalDeliverySeq": int(rm[1] or 0),
                "finalDeliveryBy": rm[2] or "",
                "previewVersion": pver,
                "defaultPolicy": "keep_running" if affected else "none",
                "message": msg_obj,
                "affectedTasks": affected,
            }

    def confirm_final_delivery_in_tx(self, c, rid, msg_id, actor_id="human", actor_name="我",
                                     remaining_policy="", expected_preview_version="", trigger_source="human_confirm"):
        """事务内终稿确认原语（桌面与手机共用）：强制校验 previewVersion，任何新增或状态变动均 409 拒绝且零取消。"""
        now = now_ms()
        policy = str(remaining_policy or "").strip().lower()
        if policy not in ("", "cancel_pending", "keep_running"):
            return 400, {"error": "invalid_remaining_policy"}
        rm = c.execute(
            "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(final_delivery_by,''), COALESCE(status,'') "
            "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not rm:
            return 404, {"error": "room_not_found"}
        if rm[3] == "ended":
            return 423, {"error": "room_ended"}
        round_id, cur_fd_seq = int(rm[0] or 1), int(rm[1] or 0)
        mrow = c.execute(
            "SELECT msg_id,seq,author_type,author_id,author_name,text,ts FROM messages WHERE room_id=? AND msg_id=?",
            (rid, msg_id)).fetchone()
        if not mrow:
            return 404, {"error": "message_not_found"}
        m_seq = int(mrow[1] or 0)
        m_author = mrow[4] or actor_name or "牵头角色"
        if cur_fd_seq == m_seq and cur_fd_seq > 0:
            return 200, {
                "ok": True, "idempotent": True, "roomLocked": True,
                "finalDeliverySeq": cur_fd_seq, "finalDeliveryBy": rm[2] or m_author,
                "affectedTasks": [],
            }
        if cur_fd_seq > 0 and cur_fd_seq != m_seq:
            return 409, {"error": "already_locked_other_message", "finalDeliverySeq": cur_fd_seq}
        affected = self._unfinished_jobs_in_tx(c, rid)
        cur_pver = self._final_preview_version(round_id, cur_fd_seq, msg_id, affected)
        if expected_preview_version and str(expected_preview_version).strip() != cur_pver:
            return 409, {
                "error": "未完成任务清单已发生变化，请核对最新任务清单后重新确认（本次未取消任何任务）",
                "code": "stale_final_preview",
                "previewVersion": cur_pver,
                "affectedTasks": affected,
            }
        if affected and not policy:
            return 409, {
                "error": "仍有未完成任务，请确认收尾取消或保留继续执行",
                "requiresPolicyChoice": True,
                "previewVersion": cur_pver,
                "defaultPolicy": "keep_running",
                "affectedTasks": affected,
            }
        eff_policy = policy if affected else "none"
        rec_id = "fdr_" + secrets.token_hex(8)
        room_locked = False
        if eff_policy == "keep_running":
            c.execute(
                "INSERT INTO final_delivery_records("
                "record_id,room_id,round_id,msg_id,msg_seq,actor_id,actor_name,"
                "trigger_source,remaining_policy,affected_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (rec_id, rid, round_id, msg_id, m_seq, actor_id, m_author,
                 trigger_source, "keep_running", json.dumps(affected, ensure_ascii=False), now))
        else:
            c.execute(
                "UPDATE rooms SET final_delivery_seq=?, final_delivery_by=? WHERE id=?",
                (m_seq, m_author, rid))
            if affected:
                self._invalidate_in_tx("room", rid=rid, reason="final_delivery_locked")
            c.execute(
                "INSERT INTO final_delivery_records("
                "record_id,room_id,round_id,msg_id,msg_seq,actor_id,actor_name,"
                "trigger_source,remaining_policy,affected_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (rec_id, rid, round_id, msg_id, m_seq, actor_id, m_author,
                 trigger_source, eff_policy, json.dumps(affected, ensure_ascii=False), now))
            room_locked = True
        return 200, {
            "ok": True, "idempotent": False, "recordId": rec_id,
            "roomLocked": room_locked, "remainingPolicy": eff_policy,
            "finalDeliverySeq": m_seq if room_locked else 0,
            "finalDeliveryBy": m_author if room_locked else "",
            "previewVersion": cur_pver,
            "affectedTasks": affected,
        }

    def confirm_final_delivery(self, rid, msg_id, actor_id="human", actor_name="我",
                               remaining_policy="", expected_preview_version=""):
        with self.store.lock:
            try:
                code, resp = self.confirm_final_delivery_in_tx(
                    self.store.conn, rid, msg_id, actor_id=actor_id, actor_name=actor_name,
                    remaining_policy=remaining_policy, expected_preview_version=expected_preview_version)
                if code == 200 and not resp.get("idempotent"):
                    self.store.conn.commit()
                return code, resp
            except Exception:
                self.store.conn.rollback()
                raise

    def _job_restore_eligibility(self, c, rid, job_id):
        jrow = c.execute(
            "SELECT j.job_id,j.agent_id,COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id),"
            "j.trigger_msg_id,j.trigger_seq,COALESCE(msg.text,''),j.status,j.cancel_reason,"
            "j.mode,j.created_at,j.updated_at "
            "FROM dispatch_jobs j "
            "LEFT JOIN agents a ON a.id=j.agent_id "
            "LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
            "LEFT JOIN messages msg ON msg.room_id=j.room_id AND msg.msg_id=j.trigger_msg_id "
            "WHERE j.room_id=? AND j.job_id=?", (rid, job_id)).fetchone()
        if not jrow:
            return None
        atts = c.execute(
            "SELECT attempt_id,status,invalidation_reason,outcome_type FROM dispatch_attempts "
            "WHERE job_id=? ORDER BY created_at DESC, rowid DESC", (job_id,)).fetchall()
        latest_att_status = atts[0][1] if atts else ""
        ever_delivered = any(a[1] in ("started", "sent_unknown", "completed") for a in atts)
        msg_exists = bool(c.execute(
            "SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, jrow[3])).fetchone())
        restorable = False
        blocked_reason = ""
        if jrow[6] != "cancelled":
            if jrow[6] == "sent_unknown":
                blocked_reason = "任务已送达或结果待人工核实，禁止自动重发，请到派单详情核实"
            elif jrow[6] == "completed":
                blocked_reason = "任务已完成，无需恢复"
            elif jrow[6] in ("pending", "active"):
                blocked_reason = "任务仍在队列或执行中"
            else:
                blocked_reason = "当前状态不可恢复（" + str(jrow[6]) + "）"
        elif jrow[7] != "final_delivery_locked":
            blocked_reason = "非终稿锁群取消（" + str(jrow[7] or "其他原因") + "）"
        elif ever_delivered:
            blocked_reason = "任务已有启动/送达/待核实记录，禁止自动重发"
        elif not msg_exists:
            blocked_reason = "触发消息已撤回，无法恢复"
        else:
            restorable = True
        return {
            "jobId": jrow[0], "agentId": jrow[1], "agentName": jrow[2],
            "triggerMsgId": jrow[3], "triggerSeq": int(jrow[4] or 0),
            "triggerText": str(jrow[5] or "")[:120],
            "status": jrow[6], "cancelReason": jrow[7] or "",
            "mode": jrow[8], "latestAttemptStatus": latest_att_status,
            "createdAt": int(jrow[9] or 0), "updatedAt": int(jrow[10] or 0),
            "restorable": restorable, "restoreBlockedReason": blocked_reason,
        }

    def list_final_delivery_audit(self, rid):
        with self.store.lock:
            c = self.store.conn
            rm = c.execute(
                "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(final_delivery_by,'') "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
            if not rm:
                return 404, {"error": "room_not_found"}
            records = []
            covered_jobs = set()
            for r in c.execute(
                "SELECT record_id,round_id,msg_id,msg_seq,actor_id,actor_name,"
                "trigger_source,remaining_policy,affected_json,created_at "
                "FROM final_delivery_records WHERE room_id=? ORDER BY created_at DESC", (rid,)
            ).fetchall():
                msg_row = c.execute(
                    "SELECT text,ts FROM messages WHERE room_id=? AND msg_id=?", (rid, r[2])).fetchone()
                raw_aff = []
                try:
                    raw_aff = json.loads(r[8] or "[]")
                except Exception:
                    raw_aff = []
                tasks = []
                for item in raw_aff:
                    jid = item.get("jobId") or ""
                    if jid:
                        covered_jobs.add(jid)
                        live = self._job_restore_eligibility(c, rid, jid)
                        tasks.append(live if live else item)
                records.append({
                    "recordId": r[0], "roundId": int(r[1] or 1),
                    "msgId": r[2], "msgSeq": int(r[3] or 0),
                    "actorId": r[4], "actorName": r[5],
                    "msgText": str(msg_row[0] if msg_row else "")[:200],
                    "msgTs": int(msg_row[1] if msg_row else 0),
                    "triggerSource": r[6], "remainingPolicy": r[7],
                    "triggeredAt": int(r[9] or 0),
                    "affectedTasks": tasks,
                })
            # 补查旧版本未落盘 final_delivery_records 的历史锁群取消记录（只读复核）
            legacy_rows = c.execute(
                "SELECT DISTINCT j.job_id, j.updated_at FROM dispatch_jobs j "
                "LEFT JOIN dispatch_attempts x ON x.job_id=j.job_id "
                "WHERE j.room_id=? AND (j.cancel_reason='final_delivery_locked' "
                "OR x.invalidation_reason='final_delivery_locked') "
                "ORDER BY j.updated_at DESC", (rid,)).fetchall()
            legacy_tasks = []
            legacy_ts = 0
            for jid, upd in legacy_rows:
                if jid in covered_jobs:
                    continue
                live = self._job_restore_eligibility(c, rid, jid)
                if live:
                    legacy_tasks.append(live)
                    legacy_ts = max(legacy_ts, int(upd or 0))
            if legacy_tasks:
                fd_seq = int(rm[1] or 0)
                fd_by = rm[2] or ""
                fd_msg = c.execute(
                    "SELECT msg_id,text,ts FROM messages WHERE room_id=? AND seq=?", (rid, fd_seq)
                ).fetchone() if fd_seq else None
                records.append({
                    "recordId": "legacy_" + rid,
                    "roundId": int(rm[0] or 1),
                    "msgId": fd_msg[0] if fd_msg else "",
                    "msgSeq": fd_seq,
                    "actorId": "",
                    "actorName": fd_by or "历史终稿记录",
                    "msgText": str(fd_msg[1] if fd_msg else "历史版本触发的终稿锁群记录")[:200],
                    "msgTs": int(fd_msg[2] if fd_msg else legacy_ts),
                    "triggerSource": "legacy_inferred",
                    "remainingPolicy": "cancel_pending",
                    "triggeredAt": legacy_ts,
                    "affectedTasks": legacy_tasks,
                })
            return 200, {
                "roomId": rid,
                "roundId": int(rm[0] or 1),
                "finalDeliverySeq": int(rm[1] or 0),
                "finalDeliveryBy": rm[2] or "",
                "records": records,
            }

    def restore_final_locked_jobs_in_tx(self, c, rid, job_ids, unlock_room=True):
        """事务内选择性恢复原语（桌面与手机共用）：严禁恢复已送达或待核实任务。"""
        if not isinstance(job_ids, list) or not job_ids:
            return 400, {"error": "请选择至少一条需要恢复的已取消任务"}
        now = now_ms()
        clean_ids = list(dict.fromkeys(str(x or "").strip() for x in job_ids if str(x or "").strip()))
        rm = c.execute(
            "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
            "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not rm:
            return 404, {"error": "room_not_found"}
        if rm[2] == "ended":
            return 423, {"error": "room_ended"}
        cur_round, cur_fd = int(rm[0] or 1), int(rm[1] or 0)
        eligible = []
        rejected = []
        for jid in clean_ids:
            info = self._job_restore_eligibility(c, rid, jid)
            if not info:
                rejected.append({"jobId": jid, "reason": "任务不存在"})
            elif not info["restorable"]:
                rejected.append({"jobId": jid, "reason": info["restoreBlockedReason"]})
            else:
                eligible.append(info)
        if rejected and not eligible:
            return 409, {"error": rejected[0]["reason"], "rejected": rejected}
        if cur_fd > 0 and unlock_room:
            cur_round += 1
            c.execute(
                "UPDATE rooms SET round_id=?, final_delivery_seq=0, final_delivery_by='' WHERE id=?",
                (cur_round, rid))
        restored = []
        for info in eligible:
            mc = c.execute(
                "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(draining_to_mode,'') "
                "FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, info["agentId"])).fetchone()
            target_mode = (mc[1] or mc[0]) if mc and mc[0] != "unconfirmed" else info["mode"]
            c.execute(
                "UPDATE dispatch_jobs SET status='pending', mode=?, round_id=?, "
                "dispatch_gen=COALESCE(dispatch_gen,1)+1, cancel_reason='', updated_at=? "
                "WHERE job_id=? AND room_id=? AND status='cancelled' AND cancel_reason='final_delivery_locked'",
                (target_mode, cur_round, now, info["jobId"], rid))
            if c.execute("SELECT changes()").fetchone()[0] > 0:
                restored.append(info["jobId"])
        return 200, {
            "ok": True,
            "roundId": cur_round,
            "unlocked": bool(cur_fd > 0 and unlock_room),
            "restored": restored,
            "rejected": rejected,
        }

    def restore_final_locked_jobs(self, rid, job_ids, unlock_room=True):
        with self.store.lock:
            try:
                code, resp = self.restore_final_locked_jobs_in_tx(
                    self.store.conn, rid, job_ids, unlock_room=unlock_room)
                if code == 200:
                    self.store.conn.commit()
                return code, resp
            except Exception:
                self.store.conn.rollback()
                raise

    def unlock_round(self, rid, reason="human_unlock"):
        """仅真实人类解锁终稿、显式重开或恢复已结束房间时推进 round_id。"""
        with self.store.lock:
            try:
                c = self.store.conn
                r = c.execute(
                    "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0) "
                    "FROM rooms WHERE id=?", (rid,)).fetchone()
                if not r:
                    return None
                new_round = int(r[0] or 1) + 1
                c.execute(
                    "UPDATE rooms SET round_id=?, final_delivery_seq=0, final_delivery_by='' "
                    "WHERE id=?", (new_round, rid))
                c.commit()
                return new_round
            except Exception:
                self.store.conn.rollback()
                raise

    # ---------- 租约过期回收 & 冷启动恢复 ----------
    def expire_stale_claims(self, rid=None, aid=None):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                sql = ("SELECT attempt_id, job_id FROM dispatch_attempts "
                       "WHERE status='claimed' AND lease_expires_at > 0 AND lease_expires_at <= ?")
                params = [now]
                if rid:
                    sql += " AND room_id=?"
                    params.append(rid)
                if aid:
                    sql += " AND agent_id=?"
                    params.append(aid)
                rows = c.execute(sql, params).fetchall()
                for att_id, j_id in rows:
                    c.execute(
                        "UPDATE dispatch_attempts SET status='expired', updated_at=? "
                        "WHERE attempt_id=?", (now, att_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='pending', updated_at=? "
                        "WHERE job_id=? AND status='active'", (now, j_id))
                    try:
                        c.execute("DELETE FROM file_edit_leases WHERE attempt_id=?", (att_id,))
                    except sqlite3.OperationalError:
                        pass
                if rows:
                    c.commit()
                return len(rows)
            except Exception:
                self.store.conn.rollback()
                raise

    def recover_on_startup(self):
        """冷启动恢复：上次进程异常退出留下的 started 尝试转 sent_unknown（绝不自动重试），
        回收过期 claimed，收口已超时的排空切换。"""
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                # 已收到无效回帖的任务仍等更正，不属于无法确认是否发送的任务。
                srows = c.execute(
                    "SELECT attempt_id, job_id FROM dispatch_attempts WHERE status='started' "
                    "AND correction_required=0"
                ).fetchall()
                for att_id, j_id in srows:
                    c.execute(
                        "UPDATE dispatch_attempts SET status='sent_unknown', "
                        "invalidation_reason='server_restart', updated_at=? WHERE attempt_id=?",
                        (now, att_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='sent_unknown', "
                        "cancel_reason='server_restart', updated_at=? WHERE job_id=?",
                        (now, j_id))
                # 2) 过期 claimed -> expired & pending
                crows = c.execute(
                    "SELECT attempt_id, job_id FROM dispatch_attempts "
                    "WHERE status='claimed'"
                ).fetchall()
                for att_id, j_id in crows:
                    c.execute(
                        "UPDATE dispatch_attempts SET status='expired', updated_at=? "
                        "WHERE attempt_id=?", (now, att_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='pending', updated_at=? "
                        "WHERE job_id=? AND status='active'", (now, j_id))
                # 3) 超时或无在途的排空切换自动收口
                drows = c.execute(
                    "SELECT room_id, agent_id, draining_to_mode, drain_deadline_at "
                    "FROM room_members WHERE COALESCE(draining_to_mode,'')<>''"
                ).fetchall()
                for r_id, a_id, dmode, dline in drows:
                    active_s = c.execute(
                        "SELECT COUNT(*) FROM dispatch_attempts "
                        "WHERE room_id=? AND agent_id=? AND status='started'",
                        (r_id, a_id)).fetchone()[0]
                    if active_s == 0 or (dline and now >= int(dline)):
                        new_rtok = "rtok_" + secrets.token_hex(24)
                        c.execute(
                            "UPDATE room_members SET listen_mode=?, draining_to_mode='', "
                            "drain_deadline_at=0, member_config_ver=COALESCE(member_config_ver,1)+1, "
                            "token_ver=COALESCE(token_ver,1)+1, room_token=? "
                            "WHERE room_id=? AND agent_id=?",
                            (dmode, protect(c,new_rtok), r_id, a_id))
                c.commit()
                return {"recoveredUnknown": len(srows), "expiredClaims": len(crows)}
            except Exception:
                self.store.conn.rollback()
                raise

    # ---------- 领取 / 开始 / 查询 / 失败 / 结单 ----------
    def _resolve_job_output_file_in_tx(self, c, rid, job_id):
        """R10: 解析协作任务声明的目标输出文件绝对路径，用于自动文件租约保护。"""
        try:
            arow = c.execute(
                "SELECT batch_id, item_id FROM collaboration_assignments WHERE room_id=? AND job_id=?",
                (rid, job_id),
            ).fetchone()
            if not arow:
                return ""
            prow = c.execute(
                "SELECT plan FROM workflow_plans WHERE batch_id=? AND room_id=?",
                (arow[0], rid),
            ).fetchone()
            if not prow:
                return ""
            plan = json.loads(prow[0] or "{}")
            task = next((t for t in (plan.get("tasks") or []) if t.get("id") == arow[1]), None)
            out_file = str((task or {}).get("outputFile") or "").strip()
            if not out_file:
                return ""
            from pathlib import Path
            p = Path(out_file)
            if p.is_absolute():
                return str(p)
            dir_id = str((task or {}).get("dirId") or "").strip()
            if dir_id:
                drow = c.execute(
                    "SELECT path FROM room_dirs WHERE room_id=? AND id=?", (rid, dir_id),
                ).fetchone()
                if drow and drow[0]:
                    return str(Path(drow[0]).resolve(strict=False) / out_file)
            drows = c.execute(
                "SELECT path FROM room_dirs WHERE room_id=? ORDER BY sort ASC, created_at ASC",
                (rid,),
            ).fetchall()
            if not drows:
                return ""
            for (dp,) in drows:
                if dp and (Path(dp).resolve(strict=False) / out_file).exists():
                    return str(Path(dp).resolve(strict=False) / out_file)
            return str(Path(drows[0][0]).resolve(strict=False) / out_file) if drows[0][0] else ""
        except Exception:
            return ""

    def _release_attempt_leases_in_tx(self, c, attempt_id):
        if not attempt_id:
            return
        try:
            c.execute("DELETE FROM file_edit_leases WHERE attempt_id=?", (attempt_id,))
        except sqlite3.OperationalError:
            pass

    def _concurrency_limits_in_tx(self, c):
        """R07/R13: 事务内读取多项目并发调度上限（若 scheduler 开关已停用则不限制）。"""
        try:
            sw = c.execute("SELECT enabled FROM feature_switches WHERE feature_key='scheduler'").fetchone()
            if sw is not None and not bool(sw[0]):
                return 0, 0
        except sqlite3.OperationalError:
            pass
        try:
            row = c.execute(
                "SELECT global_max_concurrency, room_max_concurrency FROM scheduler_config WHERE id=1"
            ).fetchone()
            if row:
                return int(row[0] or 0), int(row[1] or 0)
        except sqlite3.OperationalError:
            pass
        return 0, 0

    def claim_job(self, rid, aid, mode, consumer_id="", lease_sec=45):
        self.expire_stale_claims()
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                rm = c.execute(
                    "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
                    "FROM rooms WHERE id=?", (rid,)).fetchone()
                if not rm or rm[2] == "ended" or int(rm[1] or 0) > 0:
                    return None
                round_id = int(rm[0] or 1)
                if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.get_agent_guard(rid, aid).get("paused"):
                    return None
                # R07: 在实际领取事务中原子校验并占用全局与单空间并发名额
                gmax, rmax = self._concurrency_limits_in_tx(c)
                if gmax > 0:
                    active_global = c.execute(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE status='active'"
                    ).fetchone()[0]
                    if active_global >= gmax:
                        return None
                if rmax > 0:
                    active_room = c.execute(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE room_id=? AND status='active'",
                        (rid,),
                    ).fetchone()[0]
                    if active_room >= rmax:
                        return None
                mc = c.execute(
                    "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(draining_to_mode,''), "
                    "COALESCE(member_config_ver,1) FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if not mc:
                    return None
                lmode, drain_to, cfg_ver = mc[0], mc[1] or "", int(mc[2] or 1)
                # 排空期间或模式不匹配时，禁止领取任何新单
                if drain_to or lmode != mode or lmode == "unconfirmed":
                    return None
                if mode == "headless_cli" and provider.active(c,rid,aid,cfg_ver,now):
                    return None
                cid_check = str(consumer_id or "").strip()[:80] or ("wait_mention" if mode == "long_poll" else "default_consumer")
                if mode != "headless_cli":
                    if c.execute("SELECT 1 FROM dispatch_jobs WHERE room_id=? AND agent_id=? AND status='active' "
                                 "AND round_id=?", (rid, aid, round_id)).fetchone():
                        return None
                else:
                    if c.execute(
                        "SELECT 1 FROM dispatch_jobs j JOIN dispatch_attempts a ON a.job_id=j.job_id "
                        "WHERE j.room_id=? AND j.agent_id=? AND j.status='active' AND j.round_id=? "
                        "AND a.status IN ('claimed','started') AND a.consumer_id<>?",
                        (rid, aid, round_id, cid_check)).fetchone():
                        return None
                jrow = c.execute(
                    "SELECT job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                    "pipeline_step_id,allow_final_delivery,mode,status,result_msg_id,"
                    "cancel_reason,created_at,updated_at "
                    "FROM dispatch_jobs "
                    "WHERE room_id=? AND agent_id=? AND mode=? AND status='pending' AND round_id=? "
                    "AND (collaboration_kind IN ('discussion','plan'))=? "
                    "ORDER BY trigger_seq ASC, created_at ASC LIMIT 1",
                    (rid, aid, mode, round_id, int(self.store.collaboration.discussing(rid)))).fetchone()
                if not jrow:
                    return None
                job = self._row_to_job(jrow)
                if not self.store.collaboration.valid_job_inputs(rid, job["jobId"]):
                    c.execute("UPDATE dispatch_jobs SET status='cancelled', cancel_reason=?, updated_at=? "
                              "WHERE job_id=?", ("拍板或验收依据已缺失，请重新安排任务", now, job["jobId"]))
                    c.commit()
                    return None
                # 核实触发消息未被撤回
                m_ok = c.execute(
                    "SELECT 1 FROM messages WHERE msg_id=? AND room_id=?",
                    (job["triggerMsgId"], rid)).fetchone()
                if not m_ok:
                    c.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='msg_recalled', "
                        "updated_at=? WHERE job_id=?", (now, job["jobId"]))
                    c.commit()
                    return None
                att_id = "att_" + secrets.token_hex(8)
                lease_exp = now + max(10, int(lease_sec or 45)) * 1000
                c.execute(
                    "UPDATE dispatch_jobs SET status='active', updated_at=? WHERE job_id=?",
                    (now, job["jobId"]))
                cid_clean = str(consumer_id or "").strip()[:80]
                if not cid_clean:
                    cid_clean = "wait_mention" if mode == "long_poll" else "default_consumer"
                c.execute(
                    "INSERT INTO dispatch_attempts("
                    "attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                    "status,sub_state,lease_expires_at,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,'claimed','',?,?,?)",
                    (att_id, job["jobId"], rid, aid, cfg_ver, mode,
                     cid_clean, lease_exp, now, now))
                from agentchat_delivery import freeze
                preferences=freeze(self.store,rid,aid,job["jobId"])
                from_lead = False
                if job.get("triggerMsgId"):
                    lrow = c.execute(
                        "SELECT author_id FROM messages "
                        "WHERE room_id=? AND msg_id=? AND author_type='agent'",
                        (rid, job["triggerMsgId"])).fetchone()
                    from_lead = bool(lrow and self.is_lead_in_tx(rid, lrow[0]))
                c.commit()
                job["status"] = "active"
                kind, _, prompt = self.store.collaboration.job_context(job["jobId"])
                return {
                    "job": job,
                    "attemptId": att_id,
                    "memberConfigVer": cfg_ver,
                    "leaseSec": max(10, int(lease_sec or 45)),
                    "leaseExpiresAt": lease_exp,
                    "pipelineInput": (self.pipeline_input(rid, job["pipelineStepId"])
                                      or self.store.collaboration.dependency_input(job["jobId"])),
                    "preferences": preferences,
                    "sealed": self.store.collaboration.sealed(job["jobId"]),
                    "fromLead": from_lead,
                    "collaborationKind": kind,
                    "collaborationPrompt": prompt,
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def start_attempt(self, rid, aid, job_id, attempt_id, consumer_id="",
                      sub_state="", check_budget=True, input_refs=None):
        """单事务全量核实执行权 + 原子预留小时次数预算 + 转 started。"""
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                    "status,sub_state,lease_expires_at,started_at,invalidated_at,"
                    "invalidation_reason,outcome_type,payload_hash,result_msg_id,"
                    "budget_reserved,error_code,created_at,updated_at "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                att = self._row_to_attempt(arow)
                if att["roomId"] != rid or att["agentId"] != aid or att["jobId"] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                expected_cid = (att["consumerId"] or "").strip()
                actual_cid = (consumer_id or "").strip()
                if not actual_cid or not expected_cid or actual_cid != expected_cid:
                    return 403, {"error": "consumer_mismatch"}

                if not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                if (att["mode"] == "headless_cli" and att["status"] in ("claimed","started")
                        and not self.store.collaboration.sealed(job_id)):
                    from agentchat_delivery import check_input_refs_in_tx
                    if not check_input_refs_in_tx(c, rid, job_id, input_refs):
                        return 409, {"error":"本次依据或固定要求已变化，请刷新后重新选择",
                                     "code":"context_missing_reference"}
                # 幂等重放：仅当同一 consumer 已经合法 started 且未被作废，不重复预留预算
                if att["status"] == "started" and att["invalidatedAt"] == 0:
                    return 200, {"ok": True, "idempotent": True, "attempt": att}
                if att["status"] != "claimed":
                    return 409, {"error": "attempt_not_claimable", "status": att["status"]}
                # R07: 启动前再次在事务内核验全局/单空间并发上限，防止超发
                gmax, rmax = self._concurrency_limits_in_tx(c)
                if gmax > 0:
                    other_active = c.execute(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE status='active' AND job_id<>?",
                        (job_id,),
                    ).fetchone()[0]
                    if other_active >= gmax:
                        return 409, {"error": "global_concurrency_limit_reached", "globalMaxConcurrency": gmax}
                if rmax > 0:
                    other_room_active = c.execute(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE room_id=? AND status='active' AND job_id<>?",
                        (rid, job_id),
                    ).fetchone()[0]
                    if other_room_active >= rmax:
                        return 409, {"error": "room_concurrency_limit_reached", "roomMaxConcurrency": rmax}
                if att["invalidatedAt"] > 0:
                    return 409, {"error": "attempt_invalidated", "reason": att["invalidationReason"]}
                if att["leaseExpiresAt"] > 0 and now >= att["leaseExpiresAt"]:
                    c.execute(
                        "UPDATE dispatch_attempts SET status='expired', updated_at=? "
                        "WHERE attempt_id=?", (now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='pending', updated_at=? "
                        "WHERE job_id=? AND status='active'", (now, job_id))
                    c.commit()
                    return 409, {"error": "lease_expired"}

                # 核实房间、轮次、终稿锁、暂停、成员版本、排空状态与原消息存在性
                rm = c.execute(
                    "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
                    "FROM rooms WHERE id=?", (rid,)).fetchone()
                if not rm:
                    return 404, {"error": "room_not_found"}
                if rm[2] == "ended":
                    return 423, {"error": "room_ended", "permanent": True}
                if int(rm[1] or 0) > 0:
                    return 409, {"error": "final_delivery_locked", "permanent": True}
                if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.get_agent_guard(rid, aid).get("paused"):
                    return 423, {"error": "paused", "permanent": True}

                mc = c.execute(
                    "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(draining_to_mode,''), "
                    "COALESCE(member_config_ver,1) FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if not mc:
                    return 403, {"error": "not_a_member", "reauth": True}
                lmode, drain_to, cfg_ver = mc[0], mc[1] or "", int(mc[2] or 1)
                if drain_to or cfg_ver != att["memberConfigVer"] or lmode != att["mode"]:
                    return 409, {"error": "mode_or_version_mismatch", "reauth": True}

                jrow = c.execute(
                    "SELECT job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                    "pipeline_step_id,allow_final_delivery,mode,status,result_msg_id,"
                    "cancel_reason,created_at,updated_at "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                job = self._row_to_job(jrow)
                if job["roundId"] != int(rm[0] or 1):
                    return 409, {"error": "round_mismatch"}
                if not c.execute(
                        "SELECT 1 FROM messages WHERE msg_id=? AND room_id=?",
                        (job["triggerMsgId"], rid)).fetchone():
                    c.execute(
                        "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                        "invalidation_reason='msg_recalled', updated_at=? WHERE attempt_id=?",
                        (now, now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='msg_recalled', "
                        "updated_at=? WHERE job_id=?", (now, job_id))
                    c.commit()
                    return 409, {"error": "trigger_msg_recalled"}

                if lmode == "headless_cli" and provider.active(c,rid,aid,cfg_ver,now):
                    # A sibling attempt may have reported a failure after this lease
                    # was issued. Return unstarted work without spending any budget.
                    c.execute("UPDATE dispatch_attempts SET status='expired',updated_at=? WHERE attempt_id=?",
                              (now,attempt_id))
                    c.execute("UPDATE dispatch_jobs SET status='pending',updated_at=? WHERE job_id=? AND status='active'",
                              (now,job_id))
                    c.commit()
                    return 423, {"error":"provider_hold","permanent":True}

                # 原子预留每小时调用次数硬上限（含当前已预留但未结算的活跃占额）
                if check_budget:
                    g = self.store.check_guard(rid, aid)
                    if not g.get("allowed", True):
                        return 429, {"error": g.get("reason") or "budget_exhausted", "permanent": True}
                    max_rph = int(g.get("maxCallsHour") or g.get("maxRunsPerHour") or 0)
                    if max_rph > 0:
                        reserved_cnt = c.execute(
                            "SELECT COUNT(*) FROM dispatch_attempts "
                            "WHERE agent_id=? AND budget_reserved=1 AND status IN ('started','sent_unknown') "
                            "AND created_at >= ?",
                            (aid, now - 3600 * 1000)).fetchone()[0]
                        if int(g.get("callsHour") or g.get("runs1h") or 0) + int(reserved_cnt) >= max_rph:
                            return 429, {"error": "hourly_budget_exhausted", "permanent": True}

                c.execute(
                    "UPDATE dispatch_attempts SET status='started', sub_state=?, "
                    "started_at=?, budget_reserved=1, updated_at=? WHERE attempt_id=?",
                    (sub_state or "", now, now, attempt_id))
                if lmode == "headless_cli":
                    from agentchat_inspections import reserve
                    if not reserve(c,rid,attempt_id):
                        c.rollback()
                        return 429, {"error": "项目 Token 预留额度不足，请先对账或调整额度",
                                     "code": "project_budget_exhausted", "permanent": True}
                # R10: 若任务声明了目标输出文件且调度开关启用，在启动事务中自动获取跨空间文件编辑租约，冲突立即阻断不覆盖原件
                out_file = self._resolve_job_output_file_in_tx(c, rid, job_id)
                if out_file:
                    sw = None
                    try:
                        sw = c.execute("SELECT enabled FROM feature_switches WHERE feature_key='scheduler'").fetchone()
                    except sqlite3.OperationalError:
                        sw = None
                    if sw is None or bool(sw[0]):
                        import agentchat_scheduler as _sched
                        lease_res = _sched.acquire_file_lease_in_tx(
                            self.store, rid, out_file, aid, attempt_id, ttl_ms=180000
                        )
                        if not lease_res.get("acquired"):
                            self.store.conn.rollback()
                            return 409, {
                                "error": "file_edit_lease_conflict",
                                "message": lease_res.get("reason") or "目标文件正被另一空间或成员编辑，已阻止并发覆盖",
                                "lease": lease_res,
                            }
                c.commit()
                att["status"] = "started"
                att["subState"] = sub_state or ""
                att["startedAt"] = now
                att["budgetReserved"] = True
                return 200, {"ok": True, "idempotent": False, "attempt": att, "job": job}
            except Exception:
                self.store.conn.rollback()
                raise

    def get_attempt(self, rid, aid, attempt_id):
        with self.store.lock:
            arow = self.store.conn.execute(
                "SELECT attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                "status,sub_state,lease_expires_at,started_at,invalidated_at,"
                "invalidation_reason,outcome_type,payload_hash,result_msg_id,"
                "budget_reserved,error_code,created_at,updated_at "
                "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if not arow:
                return None
            att = self._row_to_attempt(arow)
            if att["roomId"] != rid or att["agentId"] != aid:
                return None
            return att

    def fail_attempt(self, rid, aid, job_id, attempt_id, error_code="launch_failed",
                     release_budget=True, receipt_body=None):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status FROM dispatch_attempts "
                    "WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow or arow[0] != rid or arow[1] != aid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                if self._needs_correction(attempt_id):
                    return self._correction_blocked()
                if arow[3] not in ("claimed", "started"):
                    return 409, {"error": "attempt_already_final"}
                if error_code in provider.CAUSES and arow[3]=="started":
                    release_budget=False
                bres = 0 if release_budget else 1
                c.execute(
                    "UPDATE dispatch_attempts SET status='failed', error_code=?, "
                    "budget_reserved=?, updated_at=? WHERE attempt_id=?",
                    (str(error_code or "")[:80], bres, now, attempt_id))
                c.execute(
                    "UPDATE dispatch_jobs SET status='failed', cancel_reason=?, updated_at=? "
                    "WHERE job_id=?", (str(error_code or "")[:80], now, job_id))
                self._release_attempt_leases_in_tx(c, attempt_id)
                if error_code in provider.CAUSES:
                    receipt_body = dict(receipt_body or {}, errorCode=error_code)
                if isinstance(receipt_body, dict) and receipt_body:
                    import agentchat_delivery as delivery
                    delivery.save_receipt_in_tx(c, job_id, attempt_id, receipt_body)
                jrow = c.execute(
                    "SELECT trigger_seq FROM dispatch_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                trig_seq = int(jrow[0] or 0) if jrow else 0
                hold = provider.set_hold(c,rid,aid,job_id,attempt_id,error_code,receipt_body,now)
                c.commit()
                return 200, {"ok": True, "budgetReleased": bool(release_budget), "triggerSeq": trig_seq, "providerHold": hold}
            except Exception:
                self.store.conn.rollback()
                raise

    def mark_attempt_unknown(self, rid, aid, job_id, attempt_id, reason="runtime_error",
                             receipt_body=None):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status FROM dispatch_attempts "
                    "WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow or arow[0] != rid or arow[1] != aid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                if arow[3] == "sent_unknown":
                    return 200, {"ok":True,"status":"sent_unknown","idempotent":True}
                if arow[3] not in ("claimed","started"):
                    return 409, {"error": "attempt_already_final", "status": arow[3]}
                if self._needs_correction(attempt_id):
                    return self._correction_blocked()
                if reason in provider.CAUSES:
                    receipt_body = dict(receipt_body or {}, errorCode=reason)
                if isinstance(receipt_body, dict) and receipt_body:
                    import agentchat_delivery as delivery
                    delivery.save_receipt_in_tx(c, job_id, attempt_id, receipt_body)
                c.execute(
                    "UPDATE dispatch_attempts SET status='sent_unknown', "
                    "invalidation_reason=?, updated_at=? WHERE attempt_id=?",
                    (str(reason or "")[:80], now, attempt_id))
                c.execute(
                    "UPDATE dispatch_jobs SET status='sent_unknown', cancel_reason=?, "
                    "updated_at=? WHERE job_id=?",
                    (str(reason or "")[:80], now, job_id))
                hold = provider.set_hold(c,rid,aid,job_id,attempt_id,reason,receipt_body,now)
                row = c.execute("SELECT trigger_seq FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                c.commit()
                return 200, {"ok": True, "status": "sent_unknown", "triggerSeq": int(row[0] or 0) if row else 0,
                             "providerHold":hold}
            except Exception:
                self.store.conn.rollback()
                raise

    # ---------- 持久化接力（单事务内推进） ----------
    def start_pipeline(self, rid, agent_ids, prompt, body_required_agents=(), *, commit=True):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                if self.store.collaboration.discussing(rid):
                    return None
                mrows = c.execute(
                    "SELECT m.agent_id,a.name,m.listen_mode,m.client_type,m.push_handoff FROM room_members m "
                    "JOIN agents a ON a.id=m.agent_id WHERE m.room_id=?", (rid,)).fetchall()
                names = {r[0]: r[1] for r in mrows}
                valid = [aid for aid in agent_ids if aid in names]
                if len(valid)!=len(agent_ids) or any(r[0] in valid and r[2]=="unconfirmed" for r in mrows):
                    return None
                if not valid or any(aid not in valid[:-1] for aid in body_required_agents):
                    return None
                body_required_agents = set(body_required_agents)
                body_required_agents.update(
                    r[0] for r in mrows if r[2] == "window_push"
                    and not self._has_terminal(r[3], r[4]))
                # 取消该群旧运行中接力
                c.execute(
                    "UPDATE room_pipelines SET status='cancelled', updated_at=? "
                    "WHERE room_id=? AND status='running'", (now, rid))
                pid = "pipe_" + secrets.token_hex(6)
                c.execute(
                    "INSERT INTO room_pipelines(pipeline_id,room_id,status,current_step,"
                    "total_steps,prompt,created_at,updated_at) VALUES(?,?,'running',1,?,?,?,?)",
                    (pid, rid, len(valid), prompt or "", now, now))
                first_step_id = ""
                for idx, aid in enumerate(valid, 1):
                    sid = "step_" + secrets.token_hex(6)
                    if idx == 1:
                        first_step_id = sid
                    c.execute(
                        "INSERT INTO pipeline_steps(step_id,pipeline_id,step_order,agent_id,"
                        "status,updated_at,requires_body) VALUES(?,?,?,?,'pending',?,?)",
                        (sid, pid, idx, aid, now, int(aid in body_required_agents and idx < len(valid))))
                text = "🔗 [串行接力 1/%d] @%s %s" % (len(valid), names[valid[0]], prompt or "")
                if len(valid) > 1 and valid[0] in body_required_agents:
                    text += "\n下一棒需要本步骤的结论正文，请提交正文。"
                msg = self.store._insert_message_in_tx(
                    rid, "system", "system", "系统", text,
                    mentions=[valid[0]], pipeline_step_id=first_step_id,
                    pipeline_target_agent=valid[0])
                if commit:
                    c.commit()
                return {
                    "pipelineId": pid, "current": valid[0],
                    "currentName": names[valid[0]], "step": 1, "total": len(valid),
                    "remainingNames": [names[x] for x in valid[1:]],
                    "prompt": prompt or "",
                }, msg
            except Exception:
                self.store.conn.rollback()
                raise

    def _advance_pipeline_in_tx(self, rid, step_id, result_msg_id="", last_seq=0, passed=False):
        if not step_id:
            return None
        c = self.store.conn
        now = now_ms()
        srow = c.execute(
            "SELECT pipeline_id, step_order, agent_id, status, requires_body FROM pipeline_steps "
            "WHERE step_id=?", (step_id,)).fetchone()
        if not srow or srow[3] == "completed":
            return None  # 按 step_id 幂等去重，绝不推进两次
        pid, cur_order, _, _, requires_body = srow
        prow = c.execute(
            "SELECT status, total_steps, prompt, current_step FROM room_pipelines "
            "WHERE pipeline_id=? AND room_id=?", (pid, rid)).fetchone()
        if not prow or prow[0] != "running" or prow[3] != cur_order:
            return None
        if not result_msg_id and c.execute(
                "SELECT 1 FROM dispatch_attempts a JOIN dispatch_jobs j ON j.job_id=a.job_id "
                "WHERE j.pipeline_step_id=? AND j.room_id=? AND a.correction_required=1 "
                "AND a.status IN ('started','sent_unknown')", (step_id, rid)).fetchone():
            return None
        if requires_body and not (result_msg_id and c.execute(
                "SELECT 1 FROM messages WHERE room_id=? AND msg_id=? AND length(trim(text))>0",
                (rid, result_msg_id)).fetchone()):
            return None
        if c.execute("SELECT 1 FROM task_decisions d JOIN dispatch_jobs j ON j.job_id=d.job_id "
                     "LEFT JOIN messages m ON m.room_id=j.room_id AND m.msg_id=d.answer_id AND m.seq=d.answer_seq "
                     "WHERE j.pipeline_step_id=? AND j.room_id=? AND (d.answer='' OR m.msg_id IS NULL)",
                     (step_id,rid)).fetchone():
            return None
        total_steps, prompt = int(prow[1] or 1), prow[2] or ""
        c.execute(
            "UPDATE pipeline_steps SET status='completed', result_msg_id=?, updated_at=? "
            "WHERE step_id=?", (result_msg_id or "", now, step_id))
        nxt = c.execute(
            "SELECT step_id, step_order, agent_id, requires_body FROM pipeline_steps "
            "WHERE pipeline_id=? AND step_order > ? AND status='pending' "
            "ORDER BY step_order ASC LIMIT 1", (pid, cur_order)).fetchone()
        if not nxt:
            c.execute(
                "UPDATE room_pipelines SET status='completed', updated_at=? "
                "WHERE pipeline_id=?", (now, pid))
            self.store._insert_message_in_tx(
                rid, "system", "system", "系统",
                "🔗 串行接力已完成（共 %d 步）" % total_steps,
                mentions=[], create_jobs=False)
            return {"done": True, "pipelineId": pid}
        nxt_sid, nxt_order, nxt_aid, next_requires_body = nxt
        nrow = c.execute("SELECT name FROM agents WHERE id=?", (nxt_aid,)).fetchone()
        nxt_name = nrow[0] if nrow else nxt_aid
        c.execute(
            "UPDATE room_pipelines SET current_step=?, updated_at=? WHERE pipeline_id=?",
            (nxt_order, now, pid))
        note = "（上一步返回 PASS）" if passed else ("（请承接 #%d）" % last_seq if last_seq else "")
        instruction = "请提交结论正文供下一棒使用。" if next_requires_body else "无新增结论请回复 PASS。"
        text = "🔗 [串行接力 %d/%d] @%s 请基于前面讨论按你的角色继续处理%s。%s 原任务：%s" % (
            nxt_order, total_steps, nxt_name, note, instruction, prompt)
        self.store._insert_message_in_tx(
            rid, "system", "system", "系统", text,
            mentions=[nxt_aid], pipeline_step_id=nxt_sid,
            pipeline_target_agent=nxt_aid)
        return {"done": False, "pipelineId": pid, "nextStep": nxt_order, "nextAgent": nxt_aid}

    def pipeline_input(self, rid, step_id):
        if not step_id:
            return None
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT m.msg_id,m.room_id,m.seq,m.author_type,m.author_id,m.author_name,"
                "m.text,m.mentions,m.reply_to,m.ts,m.simulated,m.hop,COALESCE(m.pinned,0),'',m.human_origin "
                "FROM pipeline_steps s JOIN room_pipelines p ON p.pipeline_id=s.pipeline_id "
                "JOIN pipeline_steps b ON b.pipeline_id=s.pipeline_id AND b.step_order=s.step_order-1 "
                "JOIN messages m ON m.msg_id=b.result_msg_id AND m.room_id=p.room_id "
                "WHERE s.step_id=? AND p.room_id=?", (step_id, rid)).fetchone()
        if not row:
            return None
        message = self.store._row2msg(row)
        message.pop("thought", None)
        with self.store.lock:
            prior = self.store.conn.execute("SELECT job_id FROM dispatch_jobs WHERE room_id=? AND result_msg_id=?",
                                            (rid,message["id"])).fetchone()
            decisions = self.store.collaboration.decision_sources(prior[0]) if prior else []
            if not self.store.collaboration.valid_evidence(rid, decisions):
                return None
            if decisions:
                message["decisions"] = decisions
                message["text"] += "".join(f"\n\n拍板 #{d['seq']}\n{d['text']}" for d in decisions)
        return message

    def active_pipeline(self, rid):
        with self.store.lock:
            prow = self.store.conn.execute(
                "SELECT pipeline_id, current_step, total_steps, prompt "
                "FROM room_pipelines WHERE room_id=? AND status='running' "
                "ORDER BY created_at DESC LIMIT 1", (rid,)).fetchone()
            if not prow:
                return None
            pid, cur_s, tot_s, prompt = prow
            srows = self.store.conn.execute(
                "SELECT s.step_order, s.agent_id, COALESCE(a.name, s.agent_id), s.status "
                "FROM pipeline_steps s LEFT JOIN agents a ON a.id=s.agent_id "
                "WHERE s.pipeline_id=? ORDER BY s.step_order ASC", (pid,)).fetchall()
        cur_aid, cur_name = "", ""
        rem = []
        for ord_n, aid, nm, st in srows:
            if ord_n == cur_s:
                cur_aid, cur_name = aid, nm
            elif ord_n > cur_s and st != "completed":
                rem.append(nm)
        return {
            "pipelineId": pid, "step": int(cur_s), "total": int(tot_s),
            "current": cur_aid, "currentName": cur_name,
            "remainingNames": rem, "prompt": prompt or "",
        }

    def cancel_pipeline(self, rid):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                c.execute(
                    "UPDATE room_pipelines SET status='cancelled', updated_at=? "
                    "WHERE room_id=? AND status='running'", (now, rid))
                changed = c.execute("SELECT changes()").fetchone()[0] > 0
                if changed:
                    self.store._insert_message_in_tx(
                        rid, "system", "system", "系统",
                        "🔗 串行接力已手动取消", mentions=[], create_jobs=False)
                c.commit()
                return changed
            except Exception:
                self.store.conn.rollback()
                raise

    # ---------- 统一结单（正式回帖 / PASS） ----------
    def complete_attempt(self, rid, aid, agent_name, job_id, attempt_id,
                         outcome_type="reply", text="", reply_to=None, hop=None,
                         thought=None, explicit_final=False,
                         is_final_fn=None, parse_mentions_fn=None,
                         remaining_policy="", detect_intent_fn=None):
        """先鉴权（归属）→ 查幂等/异载荷冲突 → 单事务校验并原子结单+锁群/推接力。"""
        now = now_ms()
        p_hash = payload_hash(outcome_type, text)
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                    "status,sub_state,lease_expires_at,started_at,invalidated_at,"
                    "invalidation_reason,outcome_type,payload_hash,result_msg_id,"
                    "budget_reserved,error_code,created_at,updated_at "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                att = self._row_to_attempt(arow)
                # 1) 严格先鉴权再查幂等
                if att["roomId"] != rid or att["agentId"] != aid or att["jobId"] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}

                # 2) 幂等重放与异载荷冲突检查
                if att["status"] == "completed":
                    if att["outcomeType"] == outcome_type and att["payloadHash"] == p_hash:
                        cached = {"ok": True, "idempotent": True, "outcome": outcome_type,
                                  "resultMsgId": att["resultMsgId"]}
                        rc_row = c.execute(
                            "SELECT COALESCE(completion_receipt_json,'') FROM dispatch_attempts WHERE attempt_id=?",
                            (attempt_id,)).fetchone()
                        if rc_row and rc_row[0]:
                            try:
                                cached["receipt"] = json.loads(rc_row[0])
                            except Exception:
                                _diagnostics.failure()
                        if att["resultMsgId"]:
                            m_row = c.execute(
                                "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                                "text,mentions,reply_to,ts,simulated,hop,thought "
                                "FROM messages WHERE msg_id=?", (att["resultMsgId"],)).fetchone()
                            if m_row:
                                cached["message"] = self.store._row2msg(m_row)
                        return 200, cached
                    return 409, {"error": "idempotency_conflict",
                                 "existingOutcome": att["outcomeType"]}

                # A restart may interrupt a known body correction. Only that original attempt
                # may resume a reply, subject to the same current-job and invalidation checks.
                correcting = (att["status"] == "sent_unknown" and att["subState"] == "awaiting_human_body"
                              and att["invalidationReason"] == "server_restart" and outcome_type == "reply")
                if att["status"] != "started" and not correcting:
                    return 409, {"error": "attempt_not_started", "status": att["status"]}
                if att["invalidatedAt"] > 0:
                    return 409, {"error": "attempt_invalidated", "reason": att["invalidationReason"]}

                # 4) 核实房间、轮次、终稿锁、暂停、成员资格与原触发消息存在性
                rm = c.execute(
                    "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
                    "FROM rooms WHERE id=?", (rid,)).fetchone()
                if not rm:
                    return 404, {"error": "room_not_found"}
                if rm[2] == "ended":
                    return 423, {"error": "room_ended"}
                if int(rm[1] or 0) > 0:
                    return 409, {"error": "final_delivery_locked"}
                if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.get_agent_guard(rid, aid).get("paused"):
                    return 423, {"error": "paused"}
                mrow = c.execute(
                    "SELECT COALESCE(is_lead,0), COALESCE(draining_to_mode,''), "
                    "COALESCE(member_config_ver,1), COALESCE(listen_mode,'unconfirmed') FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if not mrow:
                    return 403, {"error": "not_a_member"}
                is_lead = self.is_lead_in_tx(rid, aid)
                drain_to, cur_ver, cur_mode = mrow[1] or "", int(mrow[2] or 1), mrow[3] or ""
                # 排空中的在途尝试保留原版本结单权；模式 B 同模式换窗亦不强杀在途尝试
                if not drain_to and att["memberConfigVer"] != cur_ver and not (att["mode"] == "window_push" and cur_mode == "window_push"):
                    return 409, {"error": "stale_attempt"}

                jrow = c.execute(
                    "SELECT job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                    "pipeline_step_id,allow_final_delivery,mode,status,result_msg_id,"
                    "cancel_reason,created_at,updated_at "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                job = self._row_to_job(jrow)
                if not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                kind, _, _ = self.store.collaboration.job_context(job_id)
                if not self.store.collaboration.discussion_valid(rid, aid, job_id):
                    return 409, {"error": "discussion_changed"}
                if kind:
                    agent_name = next((m["name"] for m in self.store.members(rid) if m["id"] == aid), agent_name)
                if job["roundId"] != int(rm[0] or 1):
                    return 409, {"error": "round_mismatch"}
                if not c.execute(
                        "SELECT 1 FROM messages WHERE msg_id=? AND room_id=?",
                        (job["triggerMsgId"], rid)).fetchone():
                    return 409, {"error": "trigger_msg_recalled"}

                # 5) 原子写消息/PASS + 结单 + 终稿锁或推进接力
                requires_body = bool(c.execute(
                    "SELECT requires_body FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()[0])
                needs_correction = self._needs_correction(attempt_id)
                if needs_correction and (outcome_type == "pass" or not text.strip() or _is_pass_body(text)):
                    return self._correction_blocked()
                requires_body = requires_body or needs_correction
                if correcting and not requires_body:
                    return 409, {"error": "attempt_not_started"}
                if outcome_type not in ("reply", "pass"):
                    return 400, {"error": "invalid_outcome"}
                if outcome_type == "pass" and "待拍板" in text:
                    return self._reject_decision(attempt_id, now, DecisionInputError(
                        "待拍板问题须用 reply 正式回帖，不能作为 PASS 提交"))
                if requires_body:
                    blocked = self._body_confirmation_error(c, rid, aid, job_id, attempt_id)
                    if blocked:
                        return blocked
                    if outcome_type == "pass" or not str(text or "").strip() or _is_pass_body(text):
                        return self._await_body(c, attempt_id, att["status"], att["subState"], now)
                if outcome_type == "reply":
                    held = self._check_decisions(rid, job_id, attempt_id, text, requires_body, now)
                    if held:
                        return held
                msg = None
                effective_final = False
                room_locked = False
                final_blocked = ""
                final_intent = ""
                affected_tasks = []
                route_detail = None
                rem_policy = str(remaining_policy or "").strip().lower()
                if outcome_type == "reply":
                    from agentchat_delivery import route_detailed, save_message_routing
                    route_detail = route_detailed(self.store, rid, job_id, aid, text, parse_mentions_fn,
                                                  kind, job["pipelineStepId"])
                    targets = route_detail["targets"]
                    note = route_detail["note"]
                    depth = route_detail["depth"]
                    if detect_intent_fn:
                        final_intent = detect_intent_fn(text)
                    want_final = bool(is_final_fn(text, explicit_final)) if is_final_fn else bool(explicit_final)
                    if kind in ("discussion", "plan", "assignment", "review", "revision"):
                        want_final = False
                    has_next_pipe = False
                    if job["pipelineStepId"]:
                        prow = c.execute(
                            "SELECT pipeline_id, step_order FROM pipeline_steps WHERE step_id=?",
                            (job["pipelineStepId"],)).fetchone()
                        if prow:
                            has_next_pipe = bool(c.execute(
                                "SELECT 1 FROM pipeline_steps WHERE pipeline_id=? AND step_order>? AND status='pending'",
                                (prow[0], prow[1])).fetchone())
                    if want_final and (targets or has_next_pipe) and not explicit_final:
                        want_final = False
                        final_blocked = "仍有成员交办或接力，本次不锁定终稿"
                    if want_final and requires_body:
                        final_blocked = "下一棒需要正文，本条按接力结果记录"
                    elif want_final:
                        if is_lead or job["allowFinalDelivery"]:
                            affected_tasks = self._unfinished_jobs_in_tx(c, rid, exclude_job_id=job_id)
                            if affected_tasks and rem_policy == "require_confirm":
                                final_blocked = "仍有 %d 条未完成任务，需人工确认收尾或保留继续执行" % len(affected_tasks)
                            else:
                                effective_final = True
                                room_locked = (rem_policy != "keep_running")
                        else:
                            final_blocked = "非牵头角色无权终稿锁群，已按普通消息记录"
                    mem_list = [] if (effective_final and room_locked) else targets
                    if effective_final and room_locked and targets:
                        note = "已明确提交终稿，未另行派单。请开启新一轮后分派。"
                    # R10: 正常回帖结单时自动经过空转检查（无需人工调用诊断接口）；
                    # 回执/空回复或连续两轮无新增时自动抑制成员间自动接力派单，防止无限空转。
                    spin_suppressed = False
                    if not self.store.collaboration.sealed(job_id):
                        try:
                            import agentchat_remediation as _rem_spin
                            spin_res = _rem_spin.evaluate_spin_in_tx(
                                self.store, rid, f"agent:{aid}",
                                text=text, delivery_text=text,
                            )
                            if mem_list and (spin_res.get("ignoredReceipt") or spin_res.get("paused")):
                                spin_suppressed = True
                                mem_list = []
                                note = spin_res.get("reason") or "已触发防空转保护，停止自动接力"
                        except Exception:
                            pass
                    hop = depth
                    msg = self.store._insert_message_in_tx(
                        rid, "agent", aid, agent_name,
                        "独立核对已交，等待其他成员" if self.store.collaboration.sealed(job_id) else text,
                        reply_to=(job["triggerMsgId"] if kind in ("discussion", "plan", "assignment", "review", "revision")
                                  else reply_to), mentions=mem_list, hop=hop,
                        thought=None if self.store.collaboration.sealed(job_id) else thought,
                        create_jobs=(not spin_suppressed and not (effective_final and room_locked) and not job["pipelineStepId"]
                                     and kind not in ("plan", "assignment", "review", "revision")))
                    res_mid = msg["id"]
                    if note:
                        c.execute("INSERT OR REPLACE INTO route_notes VALUES(?,?,?)", (rid,job_id,note))
                    if not self.store.collaboration.sealed(job_id):
                        save_message_routing(
                            self.store, rid, res_mid,
                            dispatched=route_detail["dispatched"] if not (effective_final and room_locked) else [],
                            blocked=route_detail["blocked"],
                            unmatched=route_detail["unmatched"],
                            note=note,
                            final_intent=("final_confirmed" if effective_final else final_intent),
                            is_lead=is_lead,
                        )
                else:
                    res_mid = ""

                pipe_res = None
                if effective_final and msg:
                    rec_id = "fdr_" + secrets.token_hex(8)
                    eff_policy = ("keep_running" if not room_locked else ("cancel_pending" if affected_tasks else "none"))
                    if room_locked:
                        c.execute(
                            "UPDATE rooms SET final_delivery_seq=?, final_delivery_by=? WHERE id=?",
                            (msg["seq"], agent_name, rid))
                        # 同一事务内取消本群其余未开始的 pending 与 claimed（严格排除当前结单任务）
                        self._invalidate_in_tx("room", rid=rid, reason="final_delivery_locked", exclude_job_id=job_id)
                    c.execute(
                        "INSERT INTO final_delivery_records("
                        "record_id,room_id,round_id,msg_id,msg_seq,actor_id,actor_name,"
                        "trigger_source,remaining_policy,affected_json,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (rec_id, rid, int(rm[0] or 1), msg["id"], msg["seq"], aid, agent_name,
                         "explicit_agent", eff_policy, json.dumps(affected_tasks, ensure_ascii=False), now))
                elif job["pipelineStepId"]:
                    pipe_res = self._advance_pipeline_in_tx(
                        rid, job["pipelineStepId"],
                        result_msg_id=res_mid,
                        last_seq=(msg["seq"] if msg else 0),
                        passed=(outcome_type == "pass"))

                self._release_attempt_leases_in_tx(c, attempt_id)
                receipt_obj = {
                    "jobId": job_id,
                    "attemptId": attempt_id,
                    "roomId": rid,
                    "agentId": aid,
                    "outcome": outcome_type,
                    "resultMsgId": res_mid,
                    "completedAt": now,
                    "pipelineAdvanced": bool(pipe_res),
                    "pipeline": pipe_res,
                }
                c.execute(
                    "UPDATE dispatch_attempts SET status='completed', sub_state='completed', "
                    "correction_required=0, error_code='', outcome_type=?, "
                    "payload_hash=?, result_msg_id=?, budget_reserved=0, "
                    "completion_receipt_json=?, completed_at=?, updated_at=? "
                    "WHERE attempt_id=?",
                    (outcome_type, p_hash, res_mid,
                     json.dumps(receipt_obj, ensure_ascii=False), now, now, attempt_id))
                c.execute(
                    "UPDATE dispatch_jobs SET status='completed', result_msg_id=?, updated_at=? "
                    "WHERE job_id=?", (res_mid, now, job_id))
                if job["mode"] == "headless_cli":
                    provider.note_success(c, rid, aid, attempt_id)
                self.store.collaboration.completed(rid, job_id, msg, text)
                from agentchat_delivery import retain
                retain(self.store, rid, job_id, aid, msg, text)

                # 若成员正在优雅排空且在途已归零，自动收口切换
                drain_finished = False
                if drain_to:
                    rem_s = c.execute(
                        "SELECT COUNT(*) FROM dispatch_attempts "
                        "WHERE room_id=? AND agent_id=? AND status='started'",
                        (rid, aid)).fetchone()[0]
                    if rem_s == 0:
                        new_rtok = "rtok_" + secrets.token_hex(24)
                        c.execute(
                            "UPDATE room_members SET listen_mode=?, draining_to_mode='', "
                            "drain_deadline_at=0, member_config_ver=COALESCE(member_config_ver,1)+1, "
                            "token_ver=COALESCE(token_ver,1)+1, room_token=? "
                            "WHERE room_id=? AND agent_id=?",
                            (drain_to, protect(c,new_rtok), rid, aid))
                        drain_finished = True

                c.commit()
                resp = {
                    "ok": True, "idempotent": False, "outcome": outcome_type,
                    "finalDelivery": effective_final,
                    "roomLocked": room_locked,
                    "drainFinished": drain_finished,
                    "receipt": receipt_obj,
                }
                if final_intent:
                    resp["finalDeliveryIntent"] = final_intent
                if affected_tasks:
                    resp["affectedTasks"] = affected_tasks
                if msg:
                    resp["message"] = msg
                if final_blocked:
                    resp["finalDeliveryBlocked"] = final_blocked
                return 200, resp
            except Exception:
                self.store.conn.rollback()
                raise

    # ---------- 模式切换、凭据单空间轮换与未知任务处置 ----------
    def configure_member_listen(self, rid, aid, listen_mode=None,
                                strategy="drain_then_switch",
                                discard_pending=False, drain_sec=120,
                                trigger_policy=None, is_lead=None,
                                poll_timeout=None, cli_allow_edit=None,
                                cli_allow_exec=None, push_policy=None,
                                target_hwnd=None, target_process=None,
                                target_title_hint=None, rotate_token=False, push_handoff=None,
                                *, commit=True):
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                mc = c.execute(
                    "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(member_config_ver,1), "
                    "COALESCE(token_ver,1),push_handoff FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                cur_mode, cur_ver, cur_tver = mc[0], int(mc[1] or 1), int(mc[2] or 1)
                if push_handoff is not None and push_handoff not in ("text", "terminal"):
                    return 400, {"error": "invalid_push_handoff"}
                if push_handoff and push_handoff != mc[3] and c.execute(
                        "SELECT 1 FROM dispatch_attempts WHERE room_id=? AND agent_id=? "
                        "AND mode='window_push' AND status='started' AND invalidated_at=0",
                        (rid, aid)).fetchone():
                    return 409, {"error": "handoff_change_during_active_attempt"}

                # 先更新非模式类字段
                updates = []
                params = []
                if trigger_policy in ("mention", "all"):
                    updates.append("trigger_policy=?")
                    params.append(trigger_policy)
                if is_lead is not None:
                    updates.append("is_lead=?")
                    params.append(1 if is_lead else 0)
                if poll_timeout is not None and int(poll_timeout) in VALID_POLL_TIMEOUTS:
                    updates.append("poll_timeout=?")
                    params.append(int(poll_timeout))
                if cli_allow_edit is not None:
                    updates.append("cli_allow_edit=?")
                    params.append(1 if cli_allow_edit else 0)
                if cli_allow_exec is not None:
                    updates.append("cli_allow_exec=?")
                    params.append(1 if cli_allow_exec else 0)
                if push_policy in ("manual_alert", "paste_only", "auto_send"):
                    updates.append("push_policy=?")
                    params.append(push_policy)
                if push_handoff:
                    updates.append("push_handoff=?")
                    params.append(push_handoff)
                if target_hwnd is not None:
                    updates.append("target_hwnd=?")
                    params.append(int(target_hwnd or 0))
                if target_process is not None:
                    updates.append("target_process=?")
                    params.append(str(target_process or "")[:120])
                if target_title_hint is not None:
                    updates.append("target_title_hint=?")
                    params.append(str(target_title_hint or "")[:200])
                if updates:
                    c.execute(
                        "UPDATE room_members SET " + ",".join(updates) +
                        " WHERE room_id=? AND agent_id=?",
                        params + [rid, aid])

                switched_immediately = False
                draining = False
                new_rtok = None
                discarded_cnt = 0
                transferred_cnt = 0

                if listen_mode is not None:
                    if listen_mode not in VALID_LISTEN_MODES:
                        return 400, {"error": "invalid_listen_mode"}
                    if listen_mode != cur_mode:
                        # 统计在途 started 尝试
                        active_started = c.execute(
                            "SELECT attempt_id, job_id FROM dispatch_attempts "
                            "WHERE room_id=? AND agent_id=? AND status='started'",
                            (rid, aid)).fetchall()
                        # 先取消所有旧 claimed（未开始）并把对应任务转回 pending
                        old_claimed = c.execute(
                            "SELECT attempt_id, job_id FROM dispatch_attempts "
                            "WHERE room_id=? AND agent_id=? AND status='claimed'",
                            (rid, aid)).fetchall()
                        c_reason = "force_abort_switch" if strategy == "force_abort_switch" else "mode_switch"
                        for att_id, j_id in old_claimed:
                            c.execute(
                                "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                                "invalidation_reason=?, updated_at=? WHERE attempt_id=?",
                                (now, c_reason, now, att_id))
                            c.execute(
                                "UPDATE dispatch_jobs SET status='pending', updated_at=? "
                                "WHERE job_id=? AND status='active'", (now, j_id))

                        # 处理所有 pending 任务：原单转交新模式或显式丢弃
                        if discard_pending:
                            c.execute(
                                "UPDATE dispatch_jobs SET status='cancelled', "
                                "cancel_reason='mode_switch_discard', updated_at=? "
                                "WHERE room_id=? AND agent_id=? AND status='pending'",
                                (now, rid, aid))
                            discarded_cnt = c.execute("SELECT changes()").fetchone()[0]
                        else:
                            c.execute(
                                "UPDATE dispatch_jobs SET mode=?, updated_at=? "
                                "WHERE room_id=? AND agent_id=? AND status='pending'",
                                (listen_mode, now, rid, aid))
                            transferred_cnt = c.execute("SELECT changes()").fetchone()[0]

                        max_seq = (c.execute(
                            "SELECT MAX(seq) FROM messages WHERE room_id=?", (rid,)
                        ).fetchone()[0] or 0)

                        if strategy == "force_abort_switch" or not active_started:
                            # 立即切换：若有在途 started 则持久化标为 sent_unknown 并作废
                            for att_id, j_id in active_started:
                                c.execute(
                                    "UPDATE dispatch_attempts SET status='sent_unknown', "
                                    "invalidated_at=?, invalidation_reason='force_abort_switch', "
                                    "updated_at=? WHERE attempt_id=?",
                                    (now, now, att_id))
                                c.execute(
                                    "UPDATE dispatch_jobs SET status='sent_unknown', "
                                    "cancel_reason='force_abort_switch', updated_at=? "
                                    "WHERE job_id=?", (now, j_id))
                            new_rtok = "rtok_" + secrets.token_hex(24)
                            c.execute(
                                "UPDATE room_members SET listen_mode=?, draining_to_mode='', "
                                "drain_deadline_at=0, member_config_ver=?, token_ver=?, "
                                "handoff_seq=?, room_token=? "
                                "WHERE room_id=? AND agent_id=?",
                                (listen_mode, cur_ver + 1, cur_tver + 1, max_seq, protect(c,new_rtok), rid, aid))
                            switched_immediately = True
                        else:
                            # 优雅排空：保留在途原版本结单权，持久化截止时间
                            deadline = now + max(15, int(drain_sec or 120)) * 1000
                            c.execute(
                                "UPDATE room_members SET draining_to_mode=?, drain_deadline_at=?, "
                                "handoff_seq=? WHERE room_id=? AND agent_id=?",
                                (listen_mode, deadline, max_seq, rid, aid))
                            draining = True

                if rotate_token and not new_rtok:
                    # 仅轮换本空间 room_token + 递增 token_ver，绝不静默禁用其他空间历史全局凭据！
                    new_rtok = "rtok_" + secrets.token_hex(24)
                    c.execute(
                        "UPDATE room_members SET room_token=?, token_ver=COALESCE(token_ver,1)+1 "
                        "WHERE room_id=? AND agent_id=?",
                        (protect(c,new_rtok), rid, aid))

                if commit:
                    c.commit()
                cfg = self.member_config(rid, aid)
                return 200, {
                    "ok": True, "config": cfg,
                    "switchedImmediately": switched_immediately,
                    "draining": draining,
                    "transferredPending": transferred_cnt,
                    "discardedPending": discarded_cnt,
                    "tokenRotated": bool(new_rtok),
                    "newToken": new_rtok or "",
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def _needs_correction(self, attempt_id):
        # The caller already checked ownership and holds the dispatch lock.
        return bool(self.store.conn.execute(
            "SELECT 1 FROM dispatch_attempts WHERE attempt_id=? AND correction_required=1 "
            "AND status IN ('started','sent_unknown')", (attempt_id,)).fetchone())

    @staticmethod
    def _correction_blocked():
        return 409, {"error": "拍板内容校验未通过，请先补交更正后的正文",
                     "correctionRequired": True, "pipelineAdvanced": False}

    def _reject_decision(self, attempt_id, now, exc):
        c = self.store.conn
        # Correction belongs to this attempt, not the original job or pipeline policy.
        c.execute("UPDATE dispatch_attempts SET sub_state='awaiting_human_body',"
                  "correction_required=1,error_code=?,updated_at=? WHERE attempt_id=?",
                  (str(exc), now, attempt_id))
        c.commit()
        return exc.status, {"error": str(exc), "decisionError": True, "correctionRequired": True,
                            "subState": "awaiting_human_body", "requiresBody": True,
                            "pipelineAdvanced": False}

    def _check_decisions(self, rid, job_id, attempt_id, text, requires_body, now):
        # Caller holds the dispatch lock. Invalid replies never write a result or a decision.
        c = self.store.conn
        try:
            question_only, replay = self.store.collaboration.capture(rid, job_id, text)
        except DecisionInputError as exc:
            return self._reject_decision(attempt_id, now, exc)
        if not question_only or not requires_body:
            return None
        c.execute("UPDATE dispatch_attempts SET sub_state='awaiting_human_body',error_code='',updated_at=? "
                  "WHERE attempt_id=? AND (sub_state!='awaiting_human_body' OR error_code!='')",
                  (now, attempt_id))
        c.commit()
        return 200, {"ok": True, "subState": "awaiting_human_body", "questionOnly": True,
                     "idempotent": replay, "requiresBody": True, "pipelineAdvanced": False}

    @staticmethod
    def _await_body(c, attempt_id, status, sub_state, now):
        if sub_state != "awaiting_human_body":
            c.execute("UPDATE dispatch_attempts SET sub_state='awaiting_human_body', "
                      "updated_at=? WHERE attempt_id=?", (now, attempt_id))
            c.commit()
        return 200, {"ok": True, "status": status, "subState": "awaiting_human_body",
                     "requiresBody": True, "pipelineAdvanced": False}

    def _body_confirmation_error(self, c, rid, aid, job_id, attempt_id):
        if not self.store.collaboration.valid_job_inputs(rid, job_id):
            return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
        if not self.store.collaboration.discussion_valid(rid, aid, job_id):
            return 409, {"error": "discussion_changed"}
        row = c.execute(
            "SELECT j.status,j.round_id,r.round_id,r.status,r.final_delivery_seq,"
            "p.status,p.current_step,s.step_order,m.msg_id "
            "FROM dispatch_jobs j JOIN rooms r ON r.id=j.room_id "
            "LEFT JOIN pipeline_steps s ON s.step_id=j.pipeline_step_id "
            "LEFT JOIN room_pipelines p ON p.pipeline_id=s.pipeline_id "
            "LEFT JOIN messages m ON m.msg_id=j.trigger_msg_id AND m.room_id=j.room_id "
            "WHERE j.job_id=? AND j.room_id=? AND j.agent_id=?", (job_id, rid, aid)).fetchone()
        if not row:
            return 404, {"error": "job_not_found"}
        current = c.execute("SELECT attempt_id FROM dispatch_attempts WHERE job_id=? "
                            "ORDER BY created_at DESC,rowid DESC LIMIT 1", (job_id,)).fetchone()
        if not current or current[0] != attempt_id or row[0] not in ("active", "sent_unknown"):
            return 409, {"error": "stale_attempt_id"}
        if row[3] == "ended" or self.store.global_paused() or self.store.is_room_paused(rid) or self.store.get_agent_guard(rid, aid).get("paused"):
            return 423, {"error": "paused_or_ended"}
        if row[4] or row[1] != row[2] or not row[8]:
            return 409, {"error": "job_no_longer_actionable"}
        if row[7] is not None and (row[5] != "running" or row[6] != row[7]):
            return 409, {"error": "pipeline_step_no_longer_current"}
        return None

    def resolve_unknown_job(self, rid, job_id, attempt_id, member_config_ver,
                            action, advance_pipeline=True, *, defer_redispatch=False):
        """单事务核验 (jobId, attemptId, memberConfigVer) 处置 sent_unknown 任务（幂等）。"""
        now = now_ms()
        if action not in ("human_confirmed", "redispatch", "cancel"):
            return 400, {"error": "invalid_action"}
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                    "status,sub_state,lease_expires_at,started_at,invalidated_at,"
                    "invalidation_reason,outcome_type,payload_hash,result_msg_id,"
                    "budget_reserved,error_code,created_at,updated_at "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                att = self._row_to_attempt(arow)
                if att["roomId"] != rid or att["jobId"] != job_id:
                    return 403, {"error": "job_attempt_mismatch"}
                mc = c.execute(
                    "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(member_config_ver,1) "
                    "FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, att["agentId"])).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                cur_mode, cur_ver = mc[0], int(mc[1] or 1)
                if int(member_config_ver or 0) != cur_ver:
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": cur_ver}

                # 幂等重放
                if action == "human_confirmed" and att["status"] == "completed" and att["outcomeType"] == "human_confirmed":
                    return 200, {"ok": True, "idempotent": True, "action": action}
                if action == "cancel" and att["status"] == "cancelled" and att["invalidationReason"] == "human_cancelled":
                    return 200, {"ok": True, "idempotent": True, "action": action}
                if action == "redispatch" and att["status"] == "cancelled" and att["invalidationReason"] == "human_redispatch":
                    return 200, {"ok": True, "idempotent": True, "action": action}

                if action == "redispatch":
                    from agentchat_recovery import _attempt_written_files
                    if _attempt_written_files(c, rid, job_id, attempt_id):
                        return 409, {"error": "已登记文件，先核实结果与原客户端记录，不能直接重派"}
                if action != "cancel" and not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                if action in ("human_confirmed", "redispatch") and self._needs_correction(attempt_id):
                    return self._correction_blocked()
                if action == "redispatch" and att["subState"] == "awaiting_human_body":
                    return 409, {"error": "已确认完成，请补交正文"}
                if att["status"] not in ("sent_unknown", "started"):
                    return 409, {"error": "attempt_not_resolvable", "status": att["status"]}

                jrow = c.execute(
                    "SELECT job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
                    "pipeline_step_id,allow_final_delivery,mode,status,result_msg_id,"
                    "cancel_reason,created_at,updated_at "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                job = self._row_to_job(jrow)

                if action == "human_confirmed":
                    if c.execute("SELECT requires_body FROM dispatch_jobs WHERE job_id=?",
                                 (job_id,)).fetchone()[0]:
                        blocked = self._body_confirmation_error(c, rid, att["agentId"], job_id, attempt_id)
                        if blocked:
                            return blocked
                        return self._await_body(c, attempt_id, att["status"], att["subState"], now)
                    # 保守保留原预算占额；按 step_id 去重推进接力恰好 1 次
                    p_hash = payload_hash("human_confirmed", job_id)
                    c.execute(
                        "UPDATE dispatch_attempts SET status='completed', outcome_type='human_confirmed', "
                        "payload_hash=?, updated_at=? WHERE attempt_id=?",
                        (p_hash, now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='completed', updated_at=? WHERE job_id=?",
                        (now, job_id))
                    if advance_pipeline and job["pipelineStepId"]:
                        self._advance_pipeline_in_tx(rid, job["pipelineStepId"], passed=False)
                elif action == "redispatch":
                    if cur_mode=="headless_cli" and provider.active(c,rid,att["agentId"],cur_ver,now):
                        return 409, {"error":"该成员接入仍暂缓，请先核对并恢复队列，再单独重派原单。"}
                    # 作废旧 attempt（旧尝试迟到一律 409），原 job 回到 pending 且递增服务端代次 dispatch_gen
                    rm_round = (c.execute(
                        "SELECT COALESCE(round_id,1) FROM rooms WHERE id=?", (rid,)
                    ).fetchone() or (1,))[0]
                    c.execute(
                        "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                        "invalidation_reason='human_redispatch', updated_at=? WHERE attempt_id=?",
                        (now, now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='pending', mode=?, round_id=?, "
                        "dispatch_gen=COALESCE(dispatch_gen,1)+1, "
                        "cancel_reason='', updated_at=? WHERE job_id=?",
                        (cur_mode, int(rm_round or 1), now, job_id))
                elif action == "cancel":
                    c.execute(
                        "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                        "invalidation_reason='human_cancelled', updated_at=? WHERE attempt_id=?",
                        (now, now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='human_cancelled', "
                        "updated_at=? WHERE job_id=?", (now, job_id))

                # The mobile caller owns the outer transaction for redispatch,
                # so its receipt and its quota check must both precede commit.
                if action != "redispatch" or not defer_redispatch:
                    c.commit()
                return 200, {"ok": True, "idempotent": False, "action": action}
            except Exception:
                self.store.conn.rollback()
                raise

    def list_jobs(self, rid, status_filter=None, limit=50, job_id=None, include_discussion=False):
        with self.store.lock:
            sql = (
                "SELECT j.job_id,j.room_id,j.agent_id,j.trigger_msg_id,j.trigger_seq,"
                "j.round_id,j.pipeline_step_id,j.allow_final_delivery,j.mode,j.status,"
                "j.result_msg_id,j.cancel_reason,j.created_at,j.updated_at,"
                "COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id), COALESCE(m.member_config_ver,1), "
                "j.requires_body,j.collaboration_kind "
                "FROM dispatch_jobs j "
                "LEFT JOIN agents a ON a.id=j.agent_id "
                "LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
                "WHERE j.room_id=?"
            )
            params = [rid]
            if job_id:
                sql += " AND j.job_id=?"
                params.append(job_id)
            elif not include_discussion:
                sql += " AND j.collaboration_kind NOT IN ('discussion','plan')"
            if status_filter:
                sql += " AND j.status=?"
                params.append(status_filter)
            sql += " ORDER BY j.created_at DESC LIMIT ?"
            params.append(max(1, min(int(limit or 50), 200)))
            rows = self.store.conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                j = self._row_to_job(r[:14])
                j["agentName"] = r[14]
                j["memberConfigVer"] = int(r[15] or 1)
                j["requiresBody"] = bool(r[16])
                j["collaborationKind"] = r[17]
                arow = self.store.conn.execute(
                    "SELECT attempt_id,job_id,room_id,agent_id,member_config_ver,mode,consumer_id,"
                    "status,sub_state,lease_expires_at,started_at,invalidated_at,"
                    "invalidation_reason,outcome_type,payload_hash,result_msg_id,"
                    "budget_reserved,error_code,created_at,updated_at "
                    "FROM dispatch_attempts WHERE job_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                    (j["jobId"],)).fetchone()
                j["latestAttempt"] = self._row_to_attempt(arow) if arow else None
                out.append(j)
            return out

    # ---------- 二期（模式 B）桌面窗口提醒与单次 attempt_token 状态机 ----------
    _SUB_STATE_RANK = {
        "": 0,
        "payload_issued": 1,
        "copy_failed": 1,
        "copied_waiting_human": 2,
        "user_marked_sent": 3,
        "awaiting_human_body": 4,
        "completed": 5,
    }
    _NO_TERMINAL_CLIENTS = ("doubao", "gemini")
    _ATTEMPT_TOKEN_TTL_MS = 2 * 3600 * 1000
    _RECONCILE_WINDOW_MS = 5 * 60 * 1000

    def _next_snap_seq(self):
        cur = getattr(self, "_push_snap_seq", 0) + 1
        self._push_snap_seq = cur
        return cur

    def _has_terminal(self, client_type, handoff=""):
        if handoff:
            return handoff == "terminal"
        ct = str(client_type or "").strip().lower()
        return ct not in self._NO_TERMINAL_CLIENTS

    def bind_member_window(self, rid, aid, hwnd=0, pid=0, proc_ctime=0,
                           process_name="", title_hint=""):
        """绑定/换绑模式 B 桌面窗口：递增 member_config_ver，不强杀合法在途 started 尝试。"""
        with self.store.lock:
            try:
                c = self.store.conn
                row = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if not row:
                    return 404, {"error": "member_not_found"}
                new_ver = int(row[0] or 1) + 1
                c.execute(
                    "UPDATE room_members SET target_hwnd=?, target_pid=?, target_proc_ctime=?, "
                    "target_process=?, target_title_hint=?, member_config_ver=? "
                    "WHERE room_id=? AND agent_id=?",
                    (int(hwnd or 0), int(pid or 0), int(proc_ctime or 0),
                     str(process_name or "")[:120], str(title_hint or "")[:200],
                     new_ver, rid, aid))
                c.commit()
                return 200, {
                    "ok": True,
                    "memberConfigVer": new_ver,
                    "targetWindow": {
                        "hwnd": int(hwnd or 0),
                        "pid": int(pid or 0),
                        "procCreateTime": int(proc_ctime or 0),
                        "processName": str(process_name or "")[:120],
                        "titleHint": str(title_hint or "")[:200],
                    },
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def get_member_window(self, rid, aid):
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT COALESCE(target_hwnd,0), COALESCE(target_pid,0), "
                "COALESCE(target_proc_ctime,0), COALESCE(target_process,''), "
                "COALESCE(target_title_hint,''), COALESCE(member_config_ver,1), "
                "COALESCE(listen_mode,'unconfirmed') "
                "FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
            if not row:
                return None
            return {
                "hwnd": int(row[0] or 0),
                "pid": int(row[1] or 0),
                "procCreateTime": int(row[2] or 0),
                "processName": row[3] or "",
                "titleHint": row[4] or "",
                "memberConfigVer": int(row[5] or 1),
                "listenMode": row[6] or "unconfirmed",
            }

    def list_push_items(self, rid):
        """返回带单调 snapshotSeq 的两段拆分列表（pendingItems + unknownItems）。"""
        now = now_ms()
        with self.store.lock:
            c = self.store.conn
            snap_seq = self._next_snap_seq()
            rows = c.execute(
                "SELECT j.job_id, j.room_id, j.agent_id, j.trigger_msg_id, j.trigger_seq, "
                "j.round_id, j.pipeline_step_id, j.status, COALESCE(j.dispatch_gen,1), "
                "COALESCE(j.requires_body,0), j.created_at, j.updated_at, "
                "COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id), COALESCE(m.role,''), COALESCE(m.client_type,''), "
                "COALESCE(m.member_config_ver,1), COALESCE(m.target_hwnd,0), "
                "COALESCE(m.target_process,''), COALESCE(m.target_title_hint,''), "
                "COALESCE(msg.text,''),COALESCE(m.push_handoff,''),j.collaboration_kind "
                "FROM dispatch_jobs j "
                "LEFT JOIN agents a ON a.id=j.agent_id "
                "LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
                "LEFT JOIN messages msg ON msg.msg_id=j.trigger_msg_id "
                "WHERE j.room_id=? AND j.mode='window_push' "
                "AND j.status IN ('pending','active','sent_unknown') "
                "ORDER BY j.created_at ASC",
                (rid,)).fetchall()
            pending_items = []
            unknown_items = []
            for r in rows:
                j_id, _, aid, t_mid, t_seq, rnd, p_sid, j_st, d_gen, req_b, cr_at, up_at = r[:12]
                aname, role, ctype, mver, thwnd, tproc, thint, ttext, handoff, kind = r[12:]
                arow = c.execute(
                    "SELECT attempt_id, status, sub_state, COALESCE(attempt_token_ver,1), "
                    "COALESCE(attempt_token_expires_at,0), COALESCE(op_id,''), "
                    "COALESCE(invalidated_at,0), COALESCE(invalidation_reason,'') "
                    "FROM dispatch_attempts WHERE job_id=? ORDER BY created_at DESC LIMIT 1",
                    (j_id,)).fetchone()
                att_id = arow[0] if arow else ""
                att_st = arow[1] if arow else ""
                sub_st = arow[2] if arow else ""
                tok_ver = int(arow[3] or 1) if arow else 1
                tok_exp = int(arow[4] or 0) if arow else 0
                op_id = arow[5] if arow else ""
                tok_expired = bool(tok_exp > 0 and now >= tok_exp)
                item = {
                    "jobId": j_id,
                    "roomId": rid,
                    "agentId": aid,
                    "agentName": aname,
                    "role": role,
                    "clientType": ctype,
                    "hasTerminal": self._has_terminal(ctype, handoff),
                    "memberConfigVer": int(mver or 1),
                    "dispatchGen": int(d_gen or 1),
                    "requiresBody": bool(req_b),
                    "pipelineStepId": p_sid or "",
                    "collaborationKind": kind,
                    "triggerMsgId": t_mid,
                    "triggerSeq": int(t_seq or 0),
                    "triggerText": (ttext or "")[:160],
                    "status": j_st,
                    "attemptId": att_id if j_st in ("active", "sent_unknown") else "",
                    "attemptStatus": att_st,
                    "subState": sub_st if j_st in ("active", "sent_unknown") else "",
                    "tokenVer": tok_ver,
                    "tokenExpiresAt": tok_exp,
                    "tokenExpired": tok_expired,
                    "opId": op_id,
                    "targetWindow": {
                        "hwnd": int(thwnd or 0),
                        "processName": tproc or "",
                        "titleHint": thint or "",
                    },
                    "createdAt": cr_at,
                    "updatedAt": up_at,
                }
                if j_st == "sent_unknown":
                    unknown_items.append(item)
                else:
                    pending_items.append(item)
            return {
                "roomId": rid,
                "snapshotSeq": snap_seq,
                "pendingItems": pending_items,
                "unknownItems": unknown_items,
            }

    def push_prepare_copy(self, rid, job_id, expected_dispatch_gen, op_id,
                          member_config_ver, prompt_body, compose_fn,
                          attempt_id="", has_terminal=None):
        """
        模式 B 指定 jobId 原子领取/幂等重取：
        - 强校验 expected_dispatch_gen == job.dispatch_gen（防未点击旧页重派后误领）；
        - 不可变 prompt_body 与当前有效 attempt_token 解耦，每次返回动态拼装最新凭据正文。
        """
        now = now_ms()
        op_id = str(op_id or "").strip()[:80]
        if not op_id:
            return 400, {"error": "op_id_required"}
        with self.store.lock:
            try:
                c = self.store.conn
                jrow = c.execute(
                    "SELECT job_id, room_id, agent_id, trigger_msg_id, trigger_seq, round_id, "
                    "pipeline_step_id, allow_final_delivery, mode, status, "
                    "COALESCE(dispatch_gen,1), COALESCE(requires_body,0) "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                if jrow[1] != rid:
                    return 403, {"error": "job_room_mismatch"}
                if not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                aid, trig_mid, trig_seq, j_round, p_sid = jrow[2], jrow[3], jrow[4], int(jrow[5] or 1), jrow[6] or ""
                j_mode, j_status, cur_gen, req_body = jrow[8], jrow[9], int(jrow[10] or 1), bool(jrow[11])

                if j_mode != "window_push":
                    return 409, {"error": "mode_mismatch", "mode": j_mode}
                if int(expected_dispatch_gen or 0) != cur_gen:
                    return 409, {"error": "stale_dispatch_gen", "currentDispatchGen": cur_gen}

                mc = c.execute(
                    "SELECT COALESCE(listen_mode,'unconfirmed'), COALESCE(member_config_ver,1), "
                    "COALESCE(client_type,''), COALESCE(draining_to_mode,''),push_handoff "
                    "FROM room_members WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                cur_mode, cur_ver, ctype, drain_to = mc[0], int(mc[1] or 1), mc[2] or "", mc[3] or ""
                if cur_mode != "window_push" or drain_to:
                    return 409, {"error": "member_mode_changed", "listenMode": cur_mode}
                if int(member_config_ver or 0) != cur_ver:
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": cur_ver}

                rm = c.execute(
                    "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
                    "FROM rooms WHERE id=?", (rid,)).fetchone()
                if not rm or rm[2] == "ended":
                    return 423, {"error": "room_ended"}
                if int(rm[1] or 0) > 0:
                    return 409, {"error": "final_delivery_locked"}
                if j_round != int(rm[0] or 1):
                    return 409, {"error": "round_mismatch"}
                if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.get_agent_guard(rid, aid).get("paused"):
                    return 423, {"error": "paused"}
                if not c.execute("SELECT 1 FROM messages WHERE msg_id=? AND room_id=?", (trig_mid, rid)).fetchone():
                    return 409, {"error": "trigger_msg_recalled"}

                use_term = self._has_terminal(ctype, mc[4]) and has_terminal is not False

                # 分支 A：任务仍为 pending -> 校验 opId 未被旧尝试消费，单事务原子建 attempt + started(payload_issued)
                if j_status == "pending":
                    if attempt_id:
                        return 409, {"error": "stale_attempt_id"}
                    used = c.execute(
                        "SELECT 1 FROM dispatch_attempts WHERE job_id=? AND op_id=?",
                        (job_id, op_id)).fetchone()
                    if used:
                        return 409, {"error": "stale_operation"}
                    new_att = "att_" + secrets.token_hex(8)
                    atok = ("atok_" + secrets.token_hex(24)) if use_term else ""
                    aexp = (now + self._ATTEMPT_TOKEN_TTL_MS) if use_term else 0
                    c.execute(
                        "UPDATE dispatch_jobs SET status='active', updated_at=? WHERE job_id=?",
                        (now, job_id))
                    c.execute(
                        "INSERT INTO dispatch_attempts("
                        "attempt_id, job_id, room_id, agent_id, member_config_ver, mode, consumer_id, "
                        "status, sub_state, lease_expires_at, started_at, invalidated_at, "
                        "prompt_body, attempt_token, attempt_token_ver, attempt_token_expires_at, "
                        "op_id, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,'window_push','desktop_push','started','payload_issued',0,?,0,?,?,1,?,?,?,?)",
                        (new_att, job_id, rid, aid, cur_ver, now,
                         str(prompt_body or ""), seal_task(c, atok), aexp, op_id, now, now))
                    c.commit()
                    full_prompt = compose_fn(str(prompt_body or ""), job_id, new_att, atok, use_term)
                    return 200, {
                        "ok": True,
                        "idempotent": False,
                        "jobId": job_id,
                        "dispatchGen": cur_gen,
                        "attemptId": new_att,
                        "subState": "payload_issued",
                        "hasTerminal": use_term,
                        "tokenVer": 1,
                        "tokenExpiresAt": aexp,
                        "promptText": full_prompt,
                    }

                # 分支 B：任务已 active -> 仅同 opId 或同 attemptId 允许幂等重取，并用当前最新 attempt_token 拼装
                if j_status == "active":
                    arow = c.execute(
                        "SELECT attempt_id, status, sub_state, invalidated_at, prompt_body, "
                        "attempt_token, COALESCE(attempt_token_ver,1), COALESCE(attempt_token_expires_at,0), "
                        "COALESCE(op_id,'') "
                        "FROM dispatch_attempts WHERE job_id=? AND status='started' AND invalidated_at=0 "
                        "ORDER BY created_at DESC LIMIT 1",
                        (job_id,)).fetchone()
                    if not arow:
                        return 409, {"error": "stale_operation"}
                    a_id, a_st, a_sub, a_inv, a_body, a_tok, a_tver, a_exp, a_op = arow
                    if (attempt_id and attempt_id != a_id) or (not attempt_id and a_op != op_id):
                        return 409, {"error": "stale_operation"}
                    full_prompt = compose_fn(a_body or str(prompt_body or ""), job_id, a_id, reveal_task(c, a_tok), bool(a_tok))
                    return 200, {
                        "ok": True,
                        "idempotent": True,
                        "jobId": job_id,
                        "dispatchGen": cur_gen,
                        "attemptId": a_id,
                        "subState": a_sub,
                        "hasTerminal": bool(a_tok),
                        "tokenVer": int(a_tver or 1),
                        "tokenExpiresAt": int(a_exp or 0),
                        "promptText": full_prompt,
                    }

                return 409, {"error": "job_not_actionable", "status": j_status}
            except Exception:
                self.store.conn.rollback()
                raise

    def push_ack_copy(self, rid, job_id, attempt_id, op_id, member_config_ver, ok, error=""):
        """单调推进 sub_state：晚到的 ok=false 绝不回退 copied_waiting_human 及以上状态。"""
        now = now_ms()
        if not attempt_id:
            return 400, {"error": "attempt_id_required"}
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status, sub_state, invalidated_at "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                if arow[0] != rid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                aid, a_st, a_sub, a_inv = arow[1], arow[3], arow[4] or "", int(arow[5] or 0)
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}
                if a_st == "completed":
                    return 200, {"ok": True, "subState": "completed", "ignored": True}
                if a_st != "started" or a_inv > 0:
                    return 409, {"error": "stale_attempt_id", "status": a_st}

                cur_rank = self._SUB_STATE_RANK.get(a_sub, 0)
                if ok:
                    if cur_rank < 2:
                        c.execute(
                            "UPDATE dispatch_attempts SET sub_state='copied_waiting_human', "
                            "error_code='', updated_at=? WHERE attempt_id=?", (now, attempt_id))
                        c.commit()
                        return 200, {"ok": True, "subState": "copied_waiting_human", "ignored": False}
                    return 200, {"ok": True, "subState": a_sub, "ignored": True}
                else:
                    # 复制失败：仅在 rank < 2 时记为 started(copy_failed)，绝不回退已复制/已发送状态！
                    if cur_rank < 2:
                        c.execute(
                            "UPDATE dispatch_attempts SET sub_state='copy_failed', "
                            "error_code=?, updated_at=? WHERE attempt_id=?",
                            (str(error or "clipboard_failed")[:80], now, attempt_id))
                        c.commit()
                        return 200, {"ok": True, "subState": "copy_failed", "ignored": False}
                    return 200, {"ok": True, "subState": a_sub, "ignored": True}
            except Exception:
                self.store.conn.rollback()
                raise

    def push_mark_sent(self, rid, job_id, attempt_id, member_config_ver):
        """人工标注「已贴入发送」（仅单调标注，不结单）。"""
        now = now_ms()
        if not attempt_id:
            return 400, {"error": "attempt_id_required"}
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status, sub_state, invalidated_at "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                if arow[0] != rid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                aid, a_st, a_sub, a_inv = arow[1], arow[3], arow[4] or "", int(arow[5] or 0)
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}
                if a_st != "started" or a_inv > 0:
                    return 409, {"error": "stale_attempt_id", "status": a_st}
                if self._SUB_STATE_RANK.get(a_sub, 0) < 3:
                    c.execute(
                        "UPDATE dispatch_attempts SET sub_state='user_marked_sent', updated_at=? "
                        "WHERE attempt_id=?", (now, attempt_id))
                    c.commit()
                    return 200, {"ok": True, "subState": "user_marked_sent"}
                return 200, {"ok": True, "subState": a_sub, "idempotent": True}
            except Exception:
                self.store.conn.rollback()
                raise

    def push_renew_token(self, rid, job_id, attempt_id, expected_token_ver,
                         renew_op_id, member_config_ver, compose_fn):
        """
        带预期版本保护的幂等凭据续期（同一 attempt_id 换发新串，不新建 attempt）：
        - renew_op_id == last_renew_op_id 且 expected_token_ver == cur_tver - 1 -> 幂等返回当前最新凭据；
        - expected_token_ver != cur_tver（含 R1→R2→重放 R1）-> 409 stale_token_ver，绝不作废 R2！
        """
        now = now_ms()
        renew_op_id = str(renew_op_id or "").strip()[:80]
        if not attempt_id or not renew_op_id:
            return 400, {"error": "attempt_id_and_renew_op_id_required"}
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status, invalidated_at, prompt_body, "
                    "attempt_token, COALESCE(attempt_token_ver,1), COALESCE(attempt_token_expires_at,0), "
                    "COALESCE(last_renew_op_id,'') "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                if arow[0] != rid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                if not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                aid, a_st, a_inv, a_body, a_tok, cur_tver, a_exp, last_rop = (
                    arow[1], arow[3], int(arow[4] or 0), arow[5] or "",
                    arow[6] or "", int(arow[7] or 1), int(arow[8] or 0), arow[9] or ""
                )
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}
                if a_st != "started" or a_inv > 0:
                    return 409, {"error": "stale_attempt_id", "status": a_st}
                if not a_tok:
                    return 400, {"error": "no_terminal_member_has_no_token"}

                exp_ver = int(expected_token_ver or 0)
                # 1) 同一续期操作回包丢失后的幂等重放：返回当前已签发的新凭据，不二次作废
                if renew_op_id == last_rop and exp_ver == cur_tver - 1:
                    a_tok = reveal_task(c, a_tok)
                    full_prompt = compose_fn(a_body, job_id, attempt_id, a_tok, True)
                    return 200, {
                        "ok": True,
                        "idempotent": True,
                        "attemptId": attempt_id,
                        "tokenVer": cur_tver,
                        "tokenExpiresAt": a_exp,
                        "attemptToken": a_tok,
                        "tokenUpdateSnippet": f"【凭据已续期 v{cur_tver}】请改用新 token={a_tok} 回帖（jobId={job_id}, attemptId={attempt_id}）",
                        "promptText": full_prompt,
                    }
                # 2) 已被后续续期取代的旧操作（如 R1→R2→重放 R1）：严禁作废最新凭据！
                if exp_ver != cur_tver:
                    return 409, {"error": "stale_token_ver", "currentTokenVer": cur_tver}

                new_tok = "atok_" + secrets.token_hex(24)
                new_ver = cur_tver + 1
                new_exp = now + self._ATTEMPT_TOKEN_TTL_MS
                c.execute(
                    "UPDATE dispatch_attempts SET attempt_token=?, attempt_token_ver=?, "
                    "attempt_token_expires_at=?, last_renew_op_id=?, updated_at=? "
                    "WHERE attempt_id=?",
                    (seal_task(c, new_tok), new_ver, new_exp, renew_op_id, now, attempt_id))
                c.commit()
                full_prompt = compose_fn(a_body, job_id, attempt_id, new_tok, True)
                return 200, {
                    "ok": True,
                    "idempotent": False,
                    "attemptId": attempt_id,
                    "tokenVer": new_ver,
                    "tokenExpiresAt": new_exp,
                    "attemptToken": new_tok,
                    "tokenUpdateSnippet": f"【凭据已续期 v{new_ver}】请改用新 token={new_tok} 回帖（jobId={job_id}, attemptId={attempt_id}）",
                    "promptText": full_prompt,
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def push_confirm_external(self, rid, job_id, attempt_id, member_config_ver,
                              advance_pipeline=False):
        """
        模式 B 等待态人工确认外部已完成：
        - 若下游依赖正文（job.requires_body == 1）且尚无正式回帖 -> 转 started(awaiting_human_body)，不结单不推接力；
        - 否则 -> 单事务转 completed(outcome_type='human_confirmed', replied 不增加)，与迟到正式回帖互斥。
        """
        now = now_ms()
        if not attempt_id:
            return 400, {"error": "attempt_id_required"}
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status, sub_state, invalidated_at, outcome_type "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                if arow[0] != rid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                aid, a_st, a_sub, a_inv, a_out = arow[1], arow[3], arow[4] or "", int(arow[5] or 0), arow[6] or ""
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}

                if a_st == "completed":
                    if a_out == "human_confirmed":
                        return 200, {"ok": True, "idempotent": True, "status": "completed", "outcome": "human_confirmed"}
                    return 409, {"error": "already_completed", "existingOutcome": a_out}
                if not self.store.collaboration.valid_job_inputs(rid, job_id):
                    return 409, {"error": "拍板或验收依据已缺失，请重新安排任务"}
                if a_st != "started" or a_inv > 0:
                    return 409, {"error": "stale_attempt_id", "status": a_st}

                jrow = c.execute(
                    "SELECT pipeline_step_id, COALESCE(requires_body,0) FROM dispatch_jobs WHERE job_id=?",
                    (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                if self._needs_correction(attempt_id):
                    return self._correction_blocked()
                p_sid, req_body = jrow[0] or "", bool(jrow[1])

                # 若下游依赖正文：转 awaiting_human_body，不结单不推接力，等人工 submit-body 或 Agent 正式回帖
                if req_body:
                    blocked = self._body_confirmation_error(c, rid, aid, job_id, attempt_id)
                    if blocked:
                        return blocked
                    return self._await_body(c, attempt_id, a_st, a_sub, now)

                pipe_res = None
                if advance_pipeline and p_sid:
                    pipe_res = self._advance_pipeline_in_tx(rid, p_sid, passed=False)
                self._release_attempt_leases_in_tx(c, attempt_id)
                receipt_obj = {
                    "jobId": job_id,
                    "attemptId": attempt_id,
                    "roomId": rid,
                    "agentId": aid,
                    "outcome": "human_confirmed",
                    "resultMsgId": "",
                    "completedAt": now,
                    "pipelineAdvanced": bool(pipe_res),
                    "pipeline": pipe_res,
                }
                c.execute(
                    "UPDATE dispatch_attempts SET status='completed', sub_state='completed', "
                    "outcome_type='human_confirmed', payload_hash=?, completion_receipt_json=?, "
                    "completed_at=?, updated_at=? WHERE attempt_id=?",
                    (payload_hash("human_confirmed", job_id),
                     json.dumps(receipt_obj, ensure_ascii=False), now, now, attempt_id))
                c.execute(
                    "UPDATE dispatch_jobs SET status='completed', updated_at=? WHERE job_id=?",
                    (now, job_id))
                c.commit()
                return 200, {
                    "ok": True,
                    "status": "completed",
                    "outcome": "human_confirmed",
                    "pipelineAdvanced": bool(pipe_res),
                    "receipt": receipt_obj,
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def push_submit_body(self, rid, job_id, attempt_id, op_id, member_config_ver,
                         text, parse_mentions_fn=None):
        """
        下游依赖正文时的人工补交入口：
        - 仅允许在 started(awaiting_human_body) 态提交；
        - 落库归属人类作者（author_type='human', author_id='human'，不计作 Agent 正式回复）；
        - 单事务转 completed(outcome_type='human_confirmed') 并仅推进一次接力。
        """
        now = now_ms()
        body_txt = str(text or "").strip()
        op_id = str(op_id or "").strip()[:80]
        if not attempt_id or not body_txt or _is_pass_body(body_txt):
            return 400, {"error": "attempt_id_and_text_required"}
        p_hash = payload_hash("human_confirmed_body", body_txt)
        with self.store.lock:
            try:
                c = self.store.conn
                arow = c.execute(
                    "SELECT room_id, agent_id, job_id, status, sub_state, invalidated_at, "
                    "outcome_type, payload_hash, result_msg_id "
                    "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if not arow:
                    return 404, {"error": "attempt_not_found"}
                if arow[0] != rid or arow[2] != job_id:
                    return 403, {"error": "attempt_ownership_mismatch"}
                aid, a_st, a_sub, a_inv, a_out, a_phash, a_rmid = (
                    arow[1], arow[3], arow[4] or "", int(arow[5] or 0),
                    arow[6] or "", arow[7] or "", arow[8] or ""
                )
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}

                if a_st == "completed":
                    if a_out == "human_confirmed" and a_phash == p_hash:
                        return 200, {"ok": True, "idempotent": True, "resultMsgId": a_rmid, "outcome": "human_confirmed"}
                    return 409, {"error": "already_completed", "existingOutcome": a_out}
                if not (a_st == "started" and not a_inv or a_st == "sent_unknown"):
                    return 409, {"error": "stale_attempt_id", "status": a_st}
                if a_sub != "awaiting_human_body":
                    return 409, {"error": "not_awaiting_human_body", "subState": a_sub}
                blocked = self._body_confirmation_error(c, rid, aid, job_id, attempt_id)
                if blocked:
                    return blocked

                jrow = c.execute(
                    "SELECT pipeline_step_id, requires_body,trigger_msg_id,collaboration_kind "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                needs_correction = self._needs_correction(attempt_id)
                if not jrow[1] and not needs_correction:
                    return 409, {"error": "body_not_required"}
                held = self._check_decisions(rid, job_id, attempt_id, body_txt, True, now)
                if held:
                    return held
                p_sid = (jrow[0] or "") if jrow else ""
                aname = next((m["name"] for m in self.store.members(rid) if m["id"] == aid), aid)
                display_text = ("独立核对已交，等待其他成员" if self.store.collaboration.sealed(job_id)
                                else f"[人工代传 · {aname}]\n{body_txt}")
                msg = self.store._insert_message_in_tx(
                    rid, "human", "human", "我", display_text,
                    reply_to=jrow[2] if jrow[3] or needs_correction else None,
                    mentions=[], create_jobs=False, human_origin="relay")
                pipe_res = None
                if p_sid:
                    pipe_res = self._advance_pipeline_in_tx(
                        rid, p_sid, result_msg_id=msg["id"], last_seq=msg["seq"], passed=False)
                self._release_attempt_leases_in_tx(c, attempt_id)
                receipt_obj = {
                    "jobId": job_id,
                    "attemptId": attempt_id,
                    "roomId": rid,
                    "agentId": aid,
                    "outcome": "human_confirmed",
                    "resultMsgId": msg["id"],
                    "completedAt": now,
                    "pipelineAdvanced": bool(pipe_res),
                    "pipeline": pipe_res,
                }
                c.execute(
                    "UPDATE dispatch_attempts SET status='completed', sub_state='completed', "
                    "outcome_type='human_confirmed', correction_required=0, error_code='', payload_hash=?, result_msg_id=?, "
                    "completion_receipt_json=?, completed_at=?, updated_at=? WHERE attempt_id=?",
                    (p_hash, msg["id"], json.dumps(receipt_obj, ensure_ascii=False), now, now, attempt_id))
                c.execute(
                    "UPDATE dispatch_jobs SET status='completed', result_msg_id=?, updated_at=? "
                    "WHERE job_id=?", (msg["id"], now, job_id))
                self.store.collaboration.completed(rid, job_id, msg, body_txt)
                from agentchat_delivery import retain, route
                retain(self.store, rid, job_id, aid, msg, body_txt)
                if self.is_lead_in_tx(rid, aid):
                    from agentchat_core import parse_mentions
                    targets, note, depth = route(self.store,rid,job_id,aid,body_txt,parse_mentions,jrow[3],p_sid)
                    if targets:
                        self._create_jobs_in_tx(rid,msg["id"],msg["seq"],"agent",aid,targets,hop=depth)
                    if note:
                        c.execute("INSERT OR REPLACE INTO route_notes VALUES(?,?,?)",(rid,job_id,note))
                c.commit()
                return 200, {
                    "ok": True,
                    "idempotent": False,
                    "outcome": "human_confirmed",
                    "message": msg,
                    "pipelineAdvanced": bool(pipe_res),
                    "receipt": receipt_obj,
                }
            except Exception:
                self.store.conn.rollback()
                raise

    def push_dismiss(self, rid, job_id, expected_dispatch_gen, attempt_id, op_id, member_config_ver):
        """
        模式 B 撤销提醒：
        - pending 态：强制校验 expected_dispatch_gen == job.dispatch_gen；
        - active/started 态：禁止省略 attemptId，必须匹配当前活跃尝试，否则 409。
        """
        now = now_ms()
        with self.store.lock:
            try:
                c = self.store.conn
                jrow = c.execute(
                    "SELECT room_id, agent_id, status, COALESCE(dispatch_gen,1) "
                    "FROM dispatch_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not jrow:
                    return 404, {"error": "job_not_found"}
                if jrow[0] != rid:
                    return 403, {"error": "job_room_mismatch"}
                aid, j_st, cur_gen = jrow[1], jrow[2], int(jrow[3] or 1)
                mc = c.execute(
                    "SELECT COALESCE(member_config_ver,1) FROM room_members WHERE room_id=? AND agent_id=?",
                    (rid, aid)).fetchone()
                if not mc:
                    return 404, {"error": "member_not_found"}
                if int(member_config_ver or 0) != int(mc[0] or 1):
                    return 409, {"error": "member_config_ver_mismatch", "currentVer": int(mc[0] or 1)}

                if j_st == "cancelled":
                    return 200, {"ok": True, "idempotent": True}
                if j_st == "pending":
                    if int(expected_dispatch_gen or 0) != cur_gen:
                        return 409, {"error": "stale_dispatch_gen", "currentDispatchGen": cur_gen}
                    if attempt_id:
                        return 409, {"error": "stale_attempt_id"}
                    c.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='human_dismissed', "
                        "updated_at=? WHERE job_id=?", (now, job_id))
                    c.commit()
                    return 200, {"ok": True, "idempotent": False}
                if j_st == "active":
                    if not attempt_id:
                        return 400, {"error": "attempt_id_required"}
                    arow = c.execute(
                        "SELECT attempt_id FROM dispatch_attempts "
                        "WHERE job_id=? AND status='started' AND invalidated_at=0 "
                        "ORDER BY created_at DESC LIMIT 1", (job_id,)).fetchone()
                    if not arow or arow[0] != attempt_id:
                        return 409, {"error": "stale_attempt_id"}
                    c.execute(
                        "UPDATE dispatch_attempts SET status='cancelled', invalidated_at=?, "
                        "invalidation_reason='human_dismissed', updated_at=? WHERE attempt_id=?",
                        (now, now, attempt_id))
                    c.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='human_dismissed', "
                        "updated_at=? WHERE job_id=?", (now, job_id))
                    c.commit()
                    return 200, {"ok": True, "idempotent": False}
                return 409, {"error": "job_not_dismissable", "status": j_st}
            except Exception:
                self.store.conn.rollback()
                raise

    def auth_attempt_token(self, token, rid="", job_id="", attempt_id="",
                           endpoint="", outcome_type="", text=""):
        """
        校验单次受限 attempt_token（atok_ 开头）：
        - 禁止访问 /api/wait_mention、GET /api/messages、/api/token/rotate（返 403）；
        - 严格绑定 (room_id, job_id, attempt_id)；
        - 结单后立即撤销写权限，但在 5 分钟只读窗口内允许同载荷幂等对账或查 receipt。
        """
        now = now_ms()
        tok = str(token or "").strip()
        if not tok.startswith("atok_"):
            return 0, None  # 非 attempt_token，交由常规鉴权处理
        if (endpoint not in {"receipt", "post_message", "dispatch_complete", "progress"}
                or not rid or not attempt_id or (endpoint != "receipt" and not job_id)):
            return 403, {"error": "attempt_token_forbidden"}
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT attempt_id, job_id, room_id, agent_id, status, invalidated_at, "
                "COALESCE(attempt_token_expires_at,0), outcome_type, payload_hash, "
                "COALESCE(completed_at,0) "
                "FROM dispatch_attempts WHERE attempt_token=?", (fingerprint(tok),)).fetchone()
            if not row:
                return 401, {"error": "attempt_token_expired"}
            a_id, j_id, a_rid, a_aid, a_st, a_inv, a_exp, a_out, a_phash, a_comp_at = row
            if (rid and rid != a_rid) or (job_id and job_id != j_id) or (attempt_id and attempt_id != a_id):
                return 403, {"error": "attempt_token_scope_mismatch"}
            if a_inv > 0 or a_st in ("cancelled", "expired"):
                return 401, {"error": "attempt_token_expired"}
            def _load_ag():
                ar = self.store.conn.execute(
                    "SELECT id, name FROM agents WHERE id=?", (a_aid,)).fetchone()
                return {"id": ar[0], "name": ar[1], "scopedRoom": a_rid, "tokenKind": "attempt"} if ar else None

            if a_st == "completed":
                # 结单后：仅 5 分钟只读窗口内允许 receipt 查询或完全一致载荷的幂等重放
                in_win = (a_comp_at > 0 and (now - a_comp_at) <= self._RECONCILE_WINDOW_MS)
                if endpoint == "receipt" and in_win:
                    ag = _load_ag()
                    return (200, ag) if ag else (401, {"error": "agent_not_found"})
                if endpoint in ("post_message", "dispatch_complete") and in_win:
                    if a_out == outcome_type and a_phash == payload_hash(outcome_type, text):
                        ag = _load_ag()
                        return (200, ag) if ag else (401, {"error": "agent_not_found"})
                return 401, {"error": "attempt_token_expired"}
            if a_exp > 0 and now >= a_exp:
                return 401, {"error": "attempt_token_expired"}
            ag = _load_ag()
            if not ag:
                return 401, {"error": "agent_not_found"}
            return 200, ag

    def get_completion_receipt(self, rid, attempt_id):
        """读取结单回执（覆盖正式回帖与无正文 PASS）。"""
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT room_id, status, COALESCE(completion_receipt_json,''), "
                "COALESCE(completed_at,0), outcome_type, result_msg_id, job_id "
                "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if not row or (rid and row[0] != rid):
                return 404, {"error": "attempt_not_found"}
            if row[1] != "completed":
                return 409, {"error": "attempt_not_completed", "status": row[1]}
            rec = {}
            if row[2]:
                try:
                    rec = json.loads(row[2])
                except Exception:
                    rec = {}
            if not rec:
                rec = {
                    "jobId": row[6],
                    "attemptId": attempt_id,
                    "roomId": row[0],
                    "outcome": row[4],
                    "resultMsgId": row[5],
                    "completedAt": row[3],
                }
            return 200, {"ok": True, "receipt": rec}

    def validate_progress_attempt(self, rid, aid, job_id, attempt_id, step="", model=None):
        """校验进度上报的 (rid, aid, job_id, attempt_id) 是否为当前活跃尝试（防同任务重派旧进度覆盖）。"""
        if not attempt_id:
            return 200, None
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT room_id,agent_id,job_id,status,invalidated_at,execution_seen_at,runtime_model,"
                "mode,last_new_step_at,last_step_digest "
                "FROM dispatch_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if not row:
                return 409, {"error": "stale_attempt_id"}
            if row[0] != rid or row[1] != aid or (job_id and row[2] != job_id):
                return 403, {"error": "attempt_ownership_mismatch"}
            if row[3] != "started" or int(row[4] or 0) > 0:
                return 409, {"error": "stale_attempt_id", "status": row[3]}
            step = step.strip()[:400] if isinstance(step, str) else ""
            now = now_ms()
            seen = row[5] or (now if step else 0)
            runtime = (model if isinstance(model, str) and
                       re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@+-]{0,119}", model) else row[6])
            last_step_at, digest = row[8:10]
            if step:
                current = payload_hash("step", step)
                if current != digest:
                    last_step_at, digest = now, current
            if (seen, runtime, last_step_at, digest) != (row[5], row[6], row[8], row[9]):
                self.store.conn.execute(
                    "UPDATE dispatch_attempts SET execution_seen_at=?,runtime_model=?,last_new_step_at=?,"
                    "last_step_digest=? WHERE attempt_id=?",
                    (seen, runtime, last_step_at, digest, attempt_id))
                self.store.conn.commit()
            return 200, row[2]

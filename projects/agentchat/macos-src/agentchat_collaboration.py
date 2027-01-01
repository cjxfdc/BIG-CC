# -*- coding: utf-8 -*-
"""Room discussion, editable assignment plans and transactional dispatch receipts."""
import hashlib
import json
import re
import secrets

from agentchat_verification import VerificationMixin, ensure_checks, validate_check

from agentchat_matrix import CollaborationError, MatrixMixin, ensure_matrix_schema, migrate_applied_gates, workflow_options
from agentchat_dispatch import DecisionInputError, _is_pass_body, now_ms


def ensure_collaboration_schema(conn):
    ensure_matrix_schema(conn)
    ensure_checks(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS task_decisions(
            id TEXT PRIMARY KEY, room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
            job_id TEXT NOT NULL, question TEXT NOT NULL, options TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '', answer TEXT DEFAULT '', answer_id TEXT DEFAULT '',
            answer_seq INTEGER DEFAULT 0, UNIQUE(job_id,question,target)
        );
        CREATE INDEX IF NOT EXISTS open_questions ON task_decisions(answer,room_id);
        CREATE INDEX IF NOT EXISTS attempt_evidence ON dispatch_attempts(room_id,agent_id,mode,member_config_ver,created_at);
        CREATE TABLE IF NOT EXISTS member_connections(
            room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE, agent_id TEXT, version INTEGER,
            last_seen INTEGER, PRIMARY KEY(room_id,agent_id)
        );
        CREATE TABLE IF NOT EXISTS room_collaboration(
            room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
            phase TEXT NOT NULL DEFAULT 'setup',
            lead_id TEXT NOT NULL DEFAULT '',
            epoch INTEGER NOT NULL DEFAULT 0,
            reference TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 0,
            plan_request TEXT NOT NULL DEFAULT '',
            first_seq INTEGER NOT NULL DEFAULT 0,
            draft TEXT NOT NULL DEFAULT '{}',
            draft_members TEXT NOT NULL DEFAULT '',
            plan_error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS collaboration_receipts(
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            operation TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY(room_id, operation, operation_id)
        );
        CREATE TABLE IF NOT EXISTS collaboration_assignments(
            batch_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            agent_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            inputs TEXT NOT NULL,
            deliverable TEXT NOT NULL,
            dependencies TEXT NOT NULL,
            sources TEXT NOT NULL,
            member_version INTEGER NOT NULL,
            job_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(batch_id, item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_collaboration_job ON collaboration_assignments(job_id);
        CREATE INDEX IF NOT EXISTS idx_collaboration_room ON collaboration_assignments(room_id);
    """)
    for table, name, spec in (
        ("dispatch_jobs", "collaboration_kind", "TEXT NOT NULL DEFAULT ''"),
        ("dispatch_jobs", "collaboration_epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("dispatch_jobs", "collaboration_prompt", "TEXT NOT NULL DEFAULT ''"),
        ("rooms", "custom_mode", "TEXT NOT NULL DEFAULT ''"),
        ("room_members", "display_name", "TEXT NOT NULL DEFAULT ''"),
        ("room_collaboration", "plan_members", "TEXT NOT NULL DEFAULT ''"),
        ("collaboration_assignments", "nodes", "TEXT NOT NULL DEFAULT '[]'"),
        ("collaboration_assignments", "upstream_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("task_decisions", "actor", "TEXT NOT NULL DEFAULT '我'"),
        ("task_decisions", "version_id", "TEXT NOT NULL DEFAULT ''"),
        ("task_decisions", "evidence_hash", "TEXT NOT NULL DEFAULT ''"),
        ("task_decisions", "decided_at", "INTEGER NOT NULL DEFAULT 0"),
        ("task_decisions", "supersedes", "TEXT NOT NULL DEFAULT ''"),
        ("task_decisions", "revision_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
    migrate_applied_gates(conn)
    from agentchat_planner import ensure_planner_schema
    ensure_planner_schema(conn)
    from agentchat_remediation import ensure_remediation_schema
    ensure_remediation_schema(conn)
    from agentchat_project_review import ensure_project_review_schema, review_legacy_confirmations
    ensure_project_review_schema(conn)
    review_legacy_confirmations(conn)
    from agentchat_memory import ensure_memory_schema
    ensure_memory_schema(conn)
    from agentchat_templates import ensure_templates_schema
    ensure_templates_schema(conn)
    from agentchat_scheduler import ensure_scheduler_schema
    ensure_scheduler_schema(conn)
    from agentchat_resilience import ensure_resilience_schema
    ensure_resilience_schema(conn)


def _text(value, size):
    return value.strip()[:size] if isinstance(value, str) else ""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Collaboration(VerificationMixin, MatrixMixin):
    def __init__(self, store):
        self.store = store

    @property
    def conn(self):
        return self.store.conn

    def _row(self, rid):
        return self.conn.execute(
            "SELECT phase,lead_id,epoch,reference,revision,plan_request,first_seq,"
            "draft,draft_members,plan_error,plan_members FROM room_collaboration WHERE room_id=?",
            (rid,)).fetchone()

    def discussing(self, rid):
        with self.store.lock:
            row = self._row(rid)
            return bool(row and row[0] == "discussion")

    def _members(self, rid):
        return {m["id"]: m for m in self.store.members(rid)}

    def _signature(self, members):
        return _json([[aid, m["memberConfigVer"], m["listenMode"], m["name"],
                       m["role"], m["clientType"], m["model"], m["pushHandoff"]]
                      for aid, m in sorted(members.items())])

    def state(self, rid):
        with self.store.lock:
            row = self._row(rid)
            if not row:
                return {"phase": "setup", "leadId": "", "revision": 0}
            members = self._members(rid)
            delivery = self.conn.execute(
                "SELECT job_id,trigger_seq,status FROM dispatch_jobs WHERE room_id=? "
                "AND agent_id=? AND collaboration_epoch=? "
                "AND collaboration_kind IN ('discussion','plan') "
                "ORDER BY trigger_seq DESC LIMIT 1", (rid, row[1], row[2])).fetchone()
            assignments = self.conn.execute(
                "SELECT a.item_id,a.agent_id,a.deliverable,a.dependencies,a.sources,a.job_id,"
                "COALESCE(j.status,'waiting'),COALESCE(j.result_msg_id,''),a.batch_id "
                "FROM collaboration_assignments a LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
                "WHERE a.room_id=? ORDER BY a.rowid DESC LIMIT 60", (rid,)).fetchall()
            reviews = dict(self.conn.execute("SELECT root,state FROM review_runs WHERE room_id=?", (rid,)))
            waiting_batches = {a[8] for a in assignments if not a[5]}
            pending_inputs = self._pending_inputs(waiting_batches)
            pending_questions = {}
            for batch, item, question, target in self.conn.execute(
                    "SELECT a.batch_id,a.item_id,d.question,d.target FROM task_decisions d "
                    "JOIN collaboration_assignments a ON a.job_id=d.job_id WHERE d.room_id=? AND d.answer=''", (rid,)):
                pending_questions.setdefault((batch,item), []).append((question,target))
            return {
                "phase": row[0], "leadId": row[1] if row[1] in members else "",
                "revision": row[4], "draft": json.loads(row[7]), "planError": row[9],
                "rosterChanged": bool(row[8]) and row[8] != self._signature(members),
                "delivery": (dict(zip(("jobId", "sourceSeq", "status"), delivery))
                             if delivery else None),
                "assignments": [{**dict(zip(
                    ("itemId", "agentId", "deliverable", "dependencies", "sources",
                     "jobId", "status", "resultMsgId", "batchId"),
                    (*a[:3], json.loads(a[3]), json.loads(a[4]), *a[5:]))),
                    "reviewState": reviews.get(a[5], ""),
                    "pendingQuestions": [q for dep in json.loads(a[3])
                                         for q,t in pending_questions.get((a[8],dep),[])
                                         if not a[5] and (not t or t == a[0])],
                    "pendingInputs": [pending_inputs[(a[8], dep)] for dep in json.loads(a[3])
                                      if not a[5] and (a[8], dep) in pending_inputs]}
                    for a in reversed(assignments)],
            }

    def _pending_inputs(self, batch_ids):
        if not batch_ids:
            return {}
        slots = ",".join("?" for _ in batch_ids)
        rows = self.conn.execute(
            "SELECT a.batch_id,a.item_id,a.deliverable,a.agent_id,"
            "COALESCE(NULLIF(rm.display_name,''),ag.name,a.agent_id),"
            "COALESCE(r.state,j.status,'waiting'),COALESCE(at.sub_state,''),COALESCE(at.mode,'') "
            "FROM collaboration_assignments a "
            "LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "LEFT JOIN messages m ON m.msg_id=j.result_msg_id AND m.room_id=a.room_id "
            "LEFT JOIN agents ag ON ag.id=a.agent_id "
            "LEFT JOIN room_members rm ON rm.room_id=a.room_id AND rm.agent_id=a.agent_id "
            "LEFT JOIN dispatch_attempts at ON at.rowid=(SELECT x.rowid FROM dispatch_attempts x "
            "WHERE x.job_id=j.job_id ORDER BY x.created_at DESC,x.rowid DESC LIMIT 1) "
            "LEFT JOIN review_runs r ON r.root=a.job_id "
            f"WHERE a.batch_id IN ({slots}) AND (m.msg_id IS NULL OR r.state!='archived')", tuple(batch_ids)).fetchall()
        return {(batch, ident): {"taskId": ident, "deliverable": title,
                                 "agentId": aid, "agentName": name, "status": status,
                                 "awaitingHumanBody": sub == "awaiting_human_body" and mode == "window_push"}
                for batch, ident, title, aid, name, status, sub, mode in rows}

    def decisions(self, jid):
        rows = self.conn.execute(
            "SELECT id,question,options,target,answer,answer_id,answer_seq FROM task_decisions "
            "WHERE job_id=? ORDER BY rowid", (jid,))
        return [dict(id=i, question=q, options=json.loads(opts), target=t, answer=a,
                     messageId=mid, seq=seq) for i,q,opts,t,a,mid,seq in rows]

    def inbox(self):
        with self.store.lock:
            rows = self.conn.execute("""
                SELECT j.room_id,r.name,j.job_id,COALESCE(NULLIF(m.display_name,''),a.name,j.agent_id),
                       j.trigger_seq,substr(msg.text,1,140),j.status,x.sub_state,d.question,d.id,
                       CASE WHEN x.correction_required=1 THEN x.error_code ELSE '' END
                FROM (SELECT job_id FROM dispatch_jobs INDEXED BY board_watch34
                         WHERE status IN ('active','sent_unknown')
                      UNION SELECT job_id FROM task_decisions WHERE answer='') pending
                CROSS JOIN dispatch_jobs j ON j.job_id=pending.job_id
                JOIN rooms r ON r.id=j.room_id
                LEFT JOIN agents a ON a.id=j.agent_id
                LEFT JOIN room_members m ON m.agent_id=j.agent_id AND m.room_id=j.room_id
                LEFT JOIN messages msg ON msg.msg_id=j.trigger_msg_id
                LEFT JOIN dispatch_attempts x ON x.rowid=(SELECT rowid FROM dispatch_attempts
                    WHERE job_id=j.job_id ORDER BY created_at DESC,rowid DESC LIMIT 1)
                LEFT JOIN task_decisions d ON d.job_id=j.job_id AND d.answer=''
                WHERE j.status IN ('active','completed','sent_unknown') AND
                      (j.status='sent_unknown' OR d.id IS NOT NULL OR
                    (j.status='active' AND x.sub_state='awaiting_human_body'))
                ORDER BY j.updated_at,d.rowid""")
            items, seen = [], set()
            for rid, name, jid, agent, seq, title, status, sub, q, did, correction in rows:
                info = dict(roomId=rid, roomName=name, jobId=jid, agentName=agent,
                            triggerSeq=seq, title=title or "原消息已撤回")
                if q:
                    items.append(dict(info, action="拍板", question=q, decisionId=did))
                if jid in seen:
                    continue
                seen.add(jid)
                if sub == "awaiting_human_body" and status in ("active","sent_unknown"):
                    items.append(dict(info, action="代传正文", correctionReason=correction))
                elif status == "sent_unknown":
                    items.append(dict(info, action="核实发送状态"))
            from agentchat_provider import add_attention
            return add_attention(self.conn,items) + self._review_inbox() + self._redo_inbox()

    def capture(self, rid, jid, text):
        """Validate the whole reply before writing any decision, under the dispatch lock."""
        directives = {}
        has_body = False
        count = 0
        for number, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not re.search(r"[【\[［]\s*待拍板|^待拍板(?:$|[\s:：】|｜])", line):
                if line and not _is_pass_body(line):
                    has_body = True
                continue

            if self.sealed(jid):
                raise DecisionInputError("独立核对请只交核对正文，交齐后统一处理分歧")
            count += 1
            prefix = f"第 {number} 行待拍板"
            if count > 5:
                raise DecisionInputError("每次最多提交 5 个待拍板问题，请分次提交")
            match = re.fullmatch(r"【待拍板(?:[:：]([^【】]+))?】([^】]*)", line)
            if not match or (match[1] is not None and not match[1].strip()):
                raise DecisionInputError(prefix + "格式错误，请独立一行写【待拍板】问题｜选项一｜选项二")
            target = (match[1] or "").strip()
            question, *options = (part.strip() for part in re.split("[|｜]", match[2]))
            if not question or len(question) > 300:
                raise DecisionInputError(prefix + "问题须为 1 至 300 字")
            if not 2 <= len(options) <= 6 or not all(options):
                raise DecisionInputError(prefix + "需要 2 至 6 个非空选项，用竖线分隔")
            if any(len(option) > 100 for option in options):
                raise DecisionInputError(prefix + "每个选项最多 100 字")
            if len(set(options)) != len(options):
                raise DecisionInputError(prefix + "选项重复，请修改后重新提交")
            if target and not self.conn.execute(
                    "SELECT 1 FROM collaboration_assignments a JOIN collaboration_assignments b "
                    "ON a.batch_id=b.batch_id WHERE a.job_id=? AND b.item_id=? "
                    "AND EXISTS(SELECT 1 FROM json_each(b.dependencies) WHERE value=a.item_id)",
                    (jid, target)).fetchone():
                raise DecisionInputError(prefix + "目标不是直接后继任务，请核对编号或省略目标")

            key = (question, target)
            if key in directives and directives[key] != options:
                raise DecisionInputError(prefix + "与本次同题的选项冲突，请统一选项及顺序", 409)
            directives[key] = options

        if not directives:
            return False, False
        existing = {(d["question"], d["target"]): d["options"] for d in self.decisions(jid)}
        # A planned node constrains the options, but it isn't a submitted question.
        planned = {(g["question"], g["target"]): g["options"] for g in self._gates(jid)}
        pending = []
        for key, options in directives.items():
            if key in planned and planned[key] != options:
                raise DecisionInputError("待拍板选项与预设节点冲突，请保留预设选项及顺序", 409)
            if key in existing:
                if existing[key] != options:
                    raise DecisionInputError("待拍板选项与已登记的问题冲突，请保留原选项及顺序或另提新问题", 409)
                continue
            question, target = key
            pending.append(("dec_" + secrets.token_hex(10), rid, jid, question, _json(options), target))
        if pending:
            self.conn.executemany(
                "INSERT INTO task_decisions(id,room_id,job_id,question,options,target) VALUES(?,?,?,?,?,?)",
                pending)
            # R10: 正常派单/协作产生待拍板问题时自动入队去重通知，无需手工调用诊断接口
            try:
                import agentchat_resilience as _res_sw
                if _res_sw.is_feature_enabled(self.store, "scheduler"):
                    import agentchat_scheduler as _sched
                    for did, r_id, _jid, q_txt, _opts, _tgt in pending:
                        _sched.enqueue_notification_in_tx(
                            self.store, r_id,
                            item_type="decision", item_id=did, revision=1,
                            urgency="high", title=f"待拍板：{q_txt[:60]}", body_text=q_txt,
                        )
            except Exception:
                pass
        return not has_body, not pending

    def _decide(self, rid, row, body):
        jid, did = _text(body.get("jobId"),120), _text(body.get("decisionId"),120)
        d = next((x for x in self.decisions(jid) if x["id"] == did), None)
        job = self.conn.execute(
            "SELECT trigger_msg_id,pipeline_step_id,result_msg_id,status FROM dispatch_jobs "
            "WHERE room_id=? AND job_id=?", (rid,jid)).fetchone()
        if not d or not job:
            raise CollaborationError("找不到原任务的问题",404)
        choice = body.get("choice")
        check = self.check_decision(jid, did)
        if check and body.get("manual") is True:
            if not isinstance(choice, str) or not 1 <= len(choice.strip()) <= 500:
                raise CollaborationError("请填写人工口径及依据")
        elif choice not in d["options"]:
            raise CollaborationError("请选择给出的选项")
        if d["answer"]:
            if choice != d["answer"]:
                raise CollaborationError("已拍板为「"+d["answer"]+"」，请刷新查看",409)
            return {"idempotent": True, "messageId": d["messageId"], "jobIds": []}
        if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.is_room_ended(rid):
            raise CollaborationError("请先恢复空间运行",423)
        if job[3] not in ("active","completed","sent_unknown"):
            raise CollaborationError("原任务已失效",409)
        actor = _text(body.get("actor"), 80) or "我"
        ver_id = (check.get("versionId") or "") if isinstance(check, dict) else _text(body.get("versionId"), 80)
        ev_hash = ((check.get("excerptPack") or {}).get("packHash") or "") if isinstance(check, dict) else ""
        msg = self.store._insert_message_in_tx(
            rid,"human","human","我",f"【已拍板】{d['question']}\n决定：{choice}",
            reply_to=job[0],create_jobs=False)
        cur = self.conn.execute(
            "UPDATE task_decisions SET answer=?,answer_id=?,answer_seq=?,actor=?,version_id=?,evidence_hash=?,decided_at=? "
            "WHERE id=? AND room_id=? AND answer=''",
            (choice, msg["id"], msg["seq"], actor, ver_id, ev_hash, now_ms(), did, rid),
        )
        if cur.rowcount != 1:
            raise CollaborationError("该问题已被其他端并发拍板，请刷新查看", 409)
        batch = self.conn.execute("SELECT batch_id FROM collaboration_assignments WHERE job_id=?", (jid,)).fetchone()
        flow = self.review_for(jid)
        if flow and flow["current"] == jid and flow["state"] == "decision":
            return {"messageId": msg["id"], "jobIds": self._advance_review(flow)}
        if job[1] and job[2]:
            self.store.dispatch._advance_pipeline_in_tx(rid,job[1],job[2],msg["seq"])
        return {"messageId":msg["id"], "jobIds":self._release_ready(rid,batch[0]) if batch else []}

    def protect_evidence(self, rid, mid):
        # Called inside the same lock as delete_message and all release/claim operations.
        if self.conn.execute("SELECT 1 FROM evidence_rounds WHERE room_id=? AND (json_extract(data,'$.acceptance')=? "
                             "OR json_extract(data,'$.result')=? OR EXISTS(SELECT 1 FROM json_each(data,'$.answers') "
                             "WHERE json_extract(value,'$.messageId')=?))", (rid, mid, mid, mid)).fetchone():
            raise CollaborationError("这是独立核对或整改的交付与复审依据，不能撤回",409)
        if self.conn.execute("SELECT 1 FROM task_decisions WHERE room_id=? AND answer_id=? AND answer!=''",
                             (rid, mid)).fetchone():
            raise CollaborationError("这是流程拍板决定，已关联原任务，不能撤回", 409)
        if self.conn.execute("SELECT 1 FROM review_runs WHERE room_id=? AND state='archived' "
                             "AND json_extract(data,'$.acceptance')=?", (rid, mid)).fetchone():
            raise CollaborationError("这是已归档成果的人工验收依据，不能撤回", 409)

    def valid_evidence(self, rid, sources):
        for source in sources:
            if source.get("frozenJob") and not self._valid_frozen(rid, source):
                return False
            if source.get("decisionId") and not self.conn.execute(
                    "SELECT 1 FROM task_decisions WHERE room_id=? AND id=? AND job_id=? AND answer_id=? "
                    "AND answer_seq=? AND answer!='' AND question || char(10) || '决定：' || answer=?",
                    (rid,source["decisionId"],source.get("jobId"),source["messageId"],source["seq"],source["text"])).fetchone():
                return False
            legacy_acceptance = (source.get("taskId") == "人工验收" and
                                 source.get("text", "").startswith("已验收版本 av_"))
            if source.get("decisionId") or source.get("acceptanceId") or legacy_acceptance:
                if not self.conn.execute(
                        "SELECT 1 FROM messages WHERE room_id=? AND msg_id=? AND seq=? "
                        "AND author_type='human' AND author_id='human' AND human_origin!='relay' AND simulated=0",
                        (rid, source["messageId"], source["seq"])).fetchone():
                    return False
        return True

    def valid_job_inputs(self, rid, jid):
        # A pre-upgrade job can contain a frozen copy of a since-recalled decision.
        if not self.valid_evidence(rid, self._job_sources(jid)):
            return False
        prior = self.conn.execute(
            "SELECT p.job_id FROM dispatch_jobs j JOIN pipeline_steps s ON s.step_id=j.pipeline_step_id "
            "JOIN pipeline_steps p ON p.pipeline_id=s.pipeline_id AND p.step_order=s.step_order-1 "
            "WHERE j.room_id=? AND j.job_id=?", (rid, jid)).fetchone()
        return not prior or self.valid_evidence(rid, self.decision_sources(prior[0]))

    def decision_sources(self, jid, target=""):
        return [dict(taskId="拍板",jobId=jid,decisionId=d["id"],messageId=d["messageId"],seq=d["seq"],
                     text=d["question"]+"\n决定："+d["answer"])
                for d in self.decisions(jid) if not d["target"] or d["target"]==target]

    def operate(self, rid, operation, body):
        op_id = _text(body.get("operationId"), 120)
        allowed = {
            "impact": None, "redo": self._redo, "recheck": self._recheck, "resume-redo": self._resume_redo,
            "review": self._review_action, "save-template": self._save_template,
            "apply-template": self._apply_template,
            "lead": self._lead, "begin": self._begin, "direct": self._direct,
            "exit-discussion": self._exit_discussion,
            "request-plan": self._request_plan, "save-plan": self._save_plan,
            "confirm": self._confirm, "decide": self._decide,
        }
        if operation not in allowed:
            raise CollaborationError("未知协作操作", 404)
        if not op_id:
            raise CollaborationError("缺少操作 ID")
        digest = hashlib.sha256(_json(body).encode("utf-8")).hexdigest()
        with self.store.write_transaction():
            if not self.store.room(rid):
                raise CollaborationError("空间不存在", 404)
            if operation == "impact":
                return {"ok": True, **self._impact(rid, body)[0]}
            receipt = self.conn.execute(
                "SELECT digest,response FROM collaboration_receipts WHERE room_id=? "
                "AND operation=? AND operation_id=?", (rid, operation, op_id)).fetchone()
            if receipt:
                if receipt[0] != digest:
                    raise CollaborationError("操作已提交，内容不同", 409)
                return {**json.loads(receipt[1]), "idempotent": True}
            self.conn.execute("INSERT OR IGNORE INTO room_collaboration(room_id) VALUES(?)", (rid,))
            result = {"ok": True, **allowed[operation](rid, self._row(rid), body)}
            self.conn.execute(
                "INSERT INTO collaboration_receipts VALUES(?,?,?,?,?)",
                (rid, operation, op_id, digest, _json(result)))
            return result

    def _lead(self, rid, row, body):
        aid = _text(body.get("agentId"), 80)
        if aid not in self._members(rid):
            raise CollaborationError("请选择空间内的一名牵头成员", 409)
        if aid != row[1]:
            self._change_lead(rid, row, aid)
        return {"leadId": aid}

    def _change_lead(self, rid, row, aid):
        waiting = self.conn.execute(
            "SELECT m.msg_id,m.seq FROM messages m WHERE m.room_id=? AND m.seq>=? "
            "AND m.author_type='human' AND m.human_origin='authored' AND m.simulated=0 "
            "AND m.dispatch_suspended=0 "
            "AND (COALESCE(m.mentions,'[]') IN ('','[]') OR EXISTS ("
            "  SELECT 1 FROM dispatch_jobs j2 WHERE j2.trigger_msg_id=m.msg_id "
            "  AND j2.agent_id=? AND j2.collaboration_kind='discussion')) "
            "AND NOT EXISTS (SELECT 1 FROM dispatch_jobs j WHERE j.trigger_msg_id=m.msg_id "
            "AND j.collaboration_kind='discussion' AND j.status='completed') ORDER BY m.seq",
            (rid, row[6], row[1])).fetchall() if row[0] == "discussion" else []
        self._cancel_discussion(rid)
        self.conn.execute(
            "UPDATE room_collaboration SET lead_id=?,epoch=epoch+1,revision=revision+1,"
            "plan_request='',draft='{}',draft_members='',plan_error='',plan_members='' WHERE room_id=?", (aid, rid))
        self.conn.execute(
            "UPDATE room_members SET is_lead=CASE WHEN agent_id=? THEN 1 ELSE 0 END WHERE room_id=?",
            (aid or "", rid))
        if aid:
            for mid, seq in waiting:
                self.route_discussion(rid, mid, seq, replay=True)

    def before_remove(self, rid, aid):
        row = self._row(rid)
        if row and row[1] == aid:
            self._change_lead(rid, row, "")

    def waiting_for_member(self, rid, aid):
        if self.conn.execute(
                "SELECT 1 FROM review_runs WHERE room_id=? AND state NOT IN ('stopped','archived') "
                "AND ? IN (json_extract(data,'$.executor'),json_extract(data,'$.auditor'))", (rid, aid)).fetchone():
            return True
        return bool(self.conn.execute(
            "SELECT 1 FROM collaboration_assignments WHERE room_id=? AND agent_id=? AND job_id='' LIMIT 1",
            (rid, aid)).fetchone())

    def _cancel_discussion(self, rid):
        now = now_ms()
        self.conn.execute(
            "UPDATE dispatch_attempts SET status='cancelled',invalidated_at=?,"
            "invalidation_reason='discussion_changed',updated_at=? WHERE job_id IN "
            "(SELECT job_id FROM dispatch_jobs WHERE room_id=? "
            "AND collaboration_kind IN ('discussion','plan')) "
            "AND status IN ('claimed','started','sent_unknown')", (now, now, rid))
        self.conn.execute(
            "UPDATE dispatch_jobs SET status='cancelled',cancel_reason='discussion_changed',"
            "updated_at=? WHERE room_id=? AND collaboration_kind IN ('discussion','plan') "
            "AND status IN ('pending','active','sent_unknown')", (now, rid))

    def _require_lead(self, rid, row):
        if row[1] not in self._members(rid):
            raise CollaborationError("请先选定一名牵头成员", 409)

    def _begin(self, rid, row, body):
        self._require_lead(rid, row)
        if row[0] == "discussion":
            raise CollaborationError("此空间已在讨论中", 409)
        if self.conn.execute(
                "SELECT 1 FROM review_runs WHERE room_id=? AND state NOT IN ('stopped','archived')",
                (rid,)).fetchone():
            raise CollaborationError("请先处理当前审计流程", 409)
        if self.conn.execute(
            "SELECT 1 FROM dispatch_jobs WHERE room_id=? AND collaboration_kind NOT IN "
            "('plan','discussion') AND status IN ('pending','active','sent_unknown') LIMIT 1",
            (rid,)).fetchone():
            raise CollaborationError("请先处理空间中已经派发的任务，再开始讨论", 409)
        self._open_room(rid)
        first_seq = self.store.max_seq(rid) + 1
        self.conn.execute(
            "UPDATE room_collaboration SET phase='discussion',epoch=epoch+1,reference=?,"
            "revision=revision+1,first_seq=?,draft='{}',draft_members='',plan_request='',plan_error='' "
            "WHERE room_id=?", (_text(body.get("reference"), 20000), first_seq, rid))
        self.store._insert_message_in_tx(
            rid, "system", "system", "系统",
            "已进入任务讨论：直接发言默认由牵头成员回应；主动 @成员 或 @all 可邀对方加入讨论，成员之间也可互 @ 充分讨论与头脑风暴（仅提意见、不提前改文件），确认后请点「请牵头拟分工」或「结束讨论 · 直接开干」。",
            create_jobs=False)
        return {"phase": "discussion", "leadId": row[1]}

    def _exit_discussion(self, rid, row, body):
        if row[0] != "discussion":
            return {"phase": row[0], "alreadyExited": True, "jobIds": []}
        self._cancel_discussion(rid)
        self._open_room(rid)
        self.conn.execute(
            "UPDATE room_collaboration SET phase='free',revision=revision+1,"
            "plan_request='',plan_error='' WHERE room_id=?", (rid,))
        self.store._insert_message_in_tx(
            rid, "system", "system", "系统",
            "✅ 已解除讨论锁定，进入自由执行阶段：未点名时由牵头人接单，也可直接 @成员 派单。牵头角色也可自由 @同事 分配任务并产出成果。",
            create_jobs=False)
        kickoff_msg = None
        if body.get("kickoff"):
            members = self._members(rid)
            lead_id = row[1] if row[1] in members else ""
            lead_name = members[lead_id]["name"] if lead_id else ""
            custom_text = _text(body.get("kickoffText"), 2000)
            if lead_id:
                text = custom_text or f"@{lead_name} 讨论锁定已解除，请先核对当前在岗角色状态，按已定口径分工并 @相关成员 开展工作；若有关键角色未在线、未接入或迟迟未响应，请说明状态并 @我 协助唤醒。"
                kickoff_msg = self.store._insert_message_in_tx(
                    rid, "human", "human", "我", text,
                    mentions=[lead_id], create_jobs=True)
        return {"phase": "free", "message": kickoff_msg}

    def _open_room(self, rid):
        self.conn.execute(
            "UPDATE rooms SET paused=0,status='',draft_prompt='',final_delivery_seq=0,"
            "final_delivery_by='' WHERE id=?", (rid,))

    def _direct(self, rid, row, body):
        if row[0] == "discussion":
            raise CollaborationError("讨论中请先确认派单草稿", 409)
        if body.get("requireLead"):
            self._require_lead(rid, row)
        prompt = _text(body.get("prompt", self.store.room(rid)["draftPrompt"]), 20000)
        if not prompt:
            raise CollaborationError("请先填写或预选工作任务 Prompt")
        if self.store.global_paused():
            raise CollaborationError("全局已暂停，请恢复后再派发", 423)
        members = self._members(rid)
        unconfigured = [m["name"] for m in members.values() if m["listenMode"] == "unconfirmed"]
        if unconfigured:
            raise CollaborationError("请先配置以下成员的接入模式，再直接派发：" + "、".join(unconfigured), 409)
        self._open_room(rid)
        if body.get("sequential") and len(members) >= 2:
            pipe = self.store.dispatch.start_pipeline(rid, list(members), prompt, commit=False)
            if not pipe:
                raise CollaborationError("无法启动接力", 409)
            return {"pipeline": pipe[0], "message": pipe[1]}
        msg = self.store._insert_message_in_tx(
            rid, "human", "human", "我", prompt, create_jobs=False)
        jobs = [self._enqueue(rid, aid, msg, "direct", prompt) for aid in members]
        return {"message": msg, "jobIds": jobs}

    def _enqueue(self, rid, aid, msg, kind, prompt, epoch=0, requires_body=False, independent=False, human_released=0):
        m = self.store.dispatch.member_config(rid, aid)
        if not m:
            raise CollaborationError("成员已变更，请重新核对", 409)
        if kind == "direct" and m["listenMode"] == "window_push":
            member = self._members(rid)[aid]
            requires_body = not self.store.dispatch._has_terminal(member["clientType"], member["pushHandoff"])
        if not independent and kind in ("assignment", "direct"):
            prompt += "\n如有需要人决定的问题，在答复末尾独立一行写「【待拍板】问题｜选项一｜选项二」。仍请完成可做的工作。默认所有直接后继等待，限定某一后继时用【待拍板:后继任务编号】。"
        jid = "job_" + secrets.token_hex(8)
        round_id = self.store.dispatch.room_round_info(rid)["roundId"]
        now = now_ms()
        conflict_sql = (" ON CONFLICT(room_id,agent_id,trigger_msg_id) DO UPDATE SET "
                        "status='pending',mode=excluded.mode,round_id=excluded.round_id,"
                        "dispatch_gen=dispatch_jobs.dispatch_gen+1,cancel_reason='',"
                        "updated_at=excluded.updated_at,collaboration_epoch=excluded.collaboration_epoch,"
                        "collaboration_prompt=excluded.collaboration_prompt,"
                        "human_released=MAX(dispatch_jobs.human_released, excluded.human_released)"
                        " WHERE dispatch_jobs.collaboration_kind='discussion' "
                        "AND dispatch_jobs.status='cancelled'") if kind == "discussion" else ""
        self.conn.execute(
            "INSERT INTO dispatch_jobs(job_id,room_id,agent_id,trigger_msg_id,trigger_seq,"
            "round_id,mode,created_at,updated_at,requires_body,collaboration_kind,collaboration_epoch,"
            "collaboration_prompt,human_released) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)" + conflict_sql,
            (jid, rid, aid, msg["id"], msg["seq"], round_id, m["drainingToMode"] or m["listenMode"],
             now, now, int(requires_body), kind, epoch, prompt, int(bool(human_released))))
        job_id = self.conn.execute(
            "SELECT job_id FROM dispatch_jobs WHERE room_id=? AND agent_id=? AND trigger_msg_id=?",
            (rid, aid, msg["id"])).fetchone()[0]
        import agentchat_delivery as delivery
        delivery.snapshot_queued(self.store, rid, aid, job_id)
        return job_id

    def route_discussion(self, rid, mid, seq, mentions=None, *, replay=False,
                         author_type="human", author_id="", human_released=0):
        row = self._row(rid)
        if not row or row[0] != "discussion":
            return []
        if not replay and (row[5] or row[7] != "{}"):
            self.conn.execute(
                "UPDATE room_collaboration SET revision=revision+1,plan_request='',plan_members='',"
                "draft_members='',plan_error=? WHERE room_id=?",
                ("讨论已补充新消息，请核对草稿或重新请牵头拟分工。", rid))
        members = self._members(rid)
        lead = row[1] if row[1] in members else ""
        mrow = self.conn.execute(
            "SELECT text, author_name FROM messages WHERE room_id=? AND msg_id=?", (rid, mid)).fetchone()
        question = mrow[0] if mrow else ""
        sender_name = (members.get(author_id, {}).get("name") or (mrow[1] if mrow else "") or "同事")
        ctx_text = self._context(rid, row, seq)
        is_peer = (author_type == "agent")
        msg_heading = f"同事「{sender_name}」本条讨论消息" if is_peer else "用户本条消息"

        def _lead_prompt():
            opener = (
                f"你是本群的牵头。当前处于【任务讨论阶段】，同事「{sender_name}」在讨论中 @你 交流意见。"
                if is_peer else
                "你是本群的牵头。现在只讨论任务目标、范围、材料、交付和验收。"
            )
            return (opener +
                    "回答或提出最关键的澄清问题，严禁提前创建/修改项目文件、不提前执行任务、不派发正式任务或宣布终稿。"
                    "讨论阶段允许 @其他成员 互相讨论、头脑风暴或对账（均保持只讨论不改文件）；一旦意见收敛、达成共识或需人类拍板，请直接汇总结论并停止互 @。"
                    "若用户明确要求立即启动、派单或开始出成果，请先简明确认五项口径已齐备，并直接提醒用户点击右上角「协作」侧栏中的「请牵头拟分工」或「结束讨论 · 直接开干」按钮以解除讨论锁定，切勿继续空转追问。\n"
                    + ctx_text + f"\n\n{msg_heading}\n" + question)

        def _participant_prompt(member_info):
            role_lbl = (member_info.get("role") or "协作者").strip()
            inviter = f"同事「{sender_name}」在讨论中 @你 交流意见" if is_peer else "用户显式点名邀请你发表意见"
            return (f"你是本群参与讨论的成员（角色：{role_lbl}）。当前处于【任务讨论阶段】，{inviter}。"
                    "请仅从本专业视角提出看法、风险、口径建议或对账回复；"
                    "严禁提前创建/修改项目文件、严禁自行派单或宣称定稿。"
                    "若需继续与同事讨论可直接 @对方（仍保持只讨论不改文件）；若意见已收敛或需人类拍板，请 @牵头 或直接向人类汇总结论并停止互 @。"
                    "分工确认后将由人类点击「请牵头拟分工」或「结束讨论 · 直接开干」启动正式执行。\n"
                    + ctx_text + f"\n\n{msg_heading}\n" + question)

        # 讨论阶段：显式 @点名则邀被点名成员加入本轮讨论（支持人类点名与成员间受控互 @，均保持安全只读 discussion）；
        # 人类未 @ 任何人（或换牵头重放）仍默认找牵头；成员未 @ 任何人则自然收口不继续派发。
        explicit = [] if replay else list(dict.fromkeys(
            m for m in (mentions or []) if m in members and (not is_peer or m != author_id)
        ))
        if explicit:
            jobs = []
            for aid in explicit:
                cfg = self.store.dispatch.member_config(rid, aid)
                if not cfg or cfg.get("listenMode") == "unconfirmed":
                    continue
                prompt = _lead_prompt() if aid == lead else _participant_prompt(members[aid])
                jobs.append(self._enqueue(rid, aid, {"id": mid, "seq": seq}, "discussion",
                                          prompt, row[2], requires_body=True,
                                          human_released=human_released))
            return jobs

        if is_peer or not lead:
            return []
        lead_cfg = self.store.dispatch.member_config(rid, lead)
        if not lead_cfg or lead_cfg.get("listenMode") == "unconfirmed":
            return []
        return [self._enqueue(rid, lead, {"id": mid, "seq": seq}, "discussion",
                              _lead_prompt(), row[2], requires_body=True,
                              human_released=human_released)]

    def _context(self, rid, row, seq):
        recent = self.conn.execute(
            "SELECT author_name,text FROM messages WHERE room_id=? AND seq>=? AND seq<? "
            "AND simulated=0 AND author_type IN ('human','agent') "
            "ORDER BY seq DESC LIMIT 14", (rid, row[6], seq)).fetchall()
        return ("启动参考\n" + (row[3] or "（无）") + "\n\n近期讨论\n" +
                "\n".join(f"{name}　{text[:1800]}" for name, text in reversed(recent)))

    def _request_plan(self, rid, row, body):
        self._require_discussion(rid, row)
        self._check_revision(row, body)
        if self.conn.execute(
            "SELECT 1 FROM dispatch_jobs WHERE job_id=? AND status IN ('pending','active','sent_unknown')",
            (row[5],)).fetchone():
            raise CollaborationError("上一条拟分工请求仍待处理", 409)
        members = self._members(rid)
        member_list = [{
            "agentId": m["id"],
            "name": m["name"],
            "role": m["role"],
            "listenMode": m.get("listenMode") or "unconfirmed",
            "paused": bool(self.store.get_agent_guard(rid, m["id"]).get("paused")),
        } for m in members.values()]
        msg = self.store._insert_message_in_tx(
            rid, "system", "system", "系统", "用户请牵头根据本群讨论拟定分工草稿。",
            create_jobs=False)
        prompt = (
            "依据以下讨论，给现有成员拟可编辑的派单草稿，等待用户确认。"
            "请输出一个 JSON 对象。字段 goal、scope、acceptance 为字符串。"
            "tasks 为数组，每项字段 id、agentId、prompt、inputs、deliverable 为字符串，"
            "dependsOn 为前置任务 id 字符串数组（无依赖用 []）。仅可使用下列 agentId。"
            "请核对各成员的 listenMode 与 paused 状态，优先为已配置且未暂停的成员安排任务；"
            "同角色可分工并行或独立复核。有交付依赖时明确写入 dependsOn。\n\n"
            "可选成员（含当前接入与暂停状态）\n" + _json(member_list) + "\n\n" + self._context(rid, row, msg["seq"]))
        jid = self._enqueue(rid, row[1], msg, "plan", prompt, row[2], requires_body=True)
        self.conn.execute(
            "UPDATE room_collaboration SET plan_request=?,plan_members=?,revision=revision+1,"
            "plan_error='' WHERE room_id=?", (jid, self._signature(members), rid))
        return {"jobId": jid, "revision": row[4] + 1}

    def _require_discussion(self, rid, row):
        if row[0] != "discussion":
            raise CollaborationError("空间当前未处于讨论阶段", 409)
        self._require_lead(rid, row)

    @staticmethod
    def _check_revision(row, body):
        if body.get("revision") != row[4]:
            raise CollaborationError("草稿已更新，请重新核对", 409)

    def _validate_plan(self, plan, members, rid=""):
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            raise CollaborationError("派单草稿格式无效")
        if not 1 <= len(plan["tasks"]) <= 24:
            raise CollaborationError("请填写 1 至 24 项任务")
        tasks = {}
        for item in plan["tasks"]:
            if not isinstance(item, dict):
                raise CollaborationError("任务格式无效")
            ident = _text(item.get("id"), 40)
            aid = _text(item.get("agentId"), 80)
            prompt = _text(item.get("prompt"), 16000)
            deps = item.get("dependsOn", [])
            if (not ident or ident in tasks or aid not in members or not prompt
                    or not isinstance(deps, list) or not all(isinstance(d, str) for d in deps)):
                raise CollaborationError("任务须有唯一编号、当前空间成员及非空 Prompt，依赖须为任务编号")
            tasks[ident] = {"id": ident, "agentId": aid, "prompt": prompt,
                            "inputs": _text(item.get("inputs"), 2000),
                            "deliverable": _text(item.get("deliverable"), 2000),
                            "dependsOn": list(dict.fromkeys(deps))}
            tasks[ident].update(workflow_options({**item, "agentId": aid}, members))
            # 70-03: 保留扩展可选字段并校验越权目录与输入版本归属
            if item.get("dirId"):
                tasks[ident]["dirId"] = _text(item.get("dirId"), 80)
            if item.get("outputFile"):
                tasks[ident]["outputFile"] = _text(item.get("outputFile"), 260)
            if isinstance(item.get("inputVersionIds"), list) and item.get("inputVersionIds"):
                tasks[ident]["inputVersionIds"] = [_text(v, 80) for v in item["inputVersionIds"][:20] if _text(v, 80)]
            if item.get("requiresHumanDecision"):
                tasks[ident]["requiresHumanDecision"] = True
            if rid and (tasks[ident].get("dirId") or tasks[ident].get("outputFile")):
                from agentchat_planner import _validate_output_target
                pcode, pmsg = _validate_output_target(self.store, rid, tasks[ident].get("dirId", ""), tasks[ident].get("outputFile", ""))
                if pcode:
                    raise CollaborationError(f"任务「{ident}」{pmsg}", 400)
            if rid and tasks[ident].get("inputVersionIds"):
                for vid in tasks[ident]["inputVersionIds"]:
                    ok_v = self.conn.execute(
                        "SELECT 1 FROM work_versions v JOIN work_artifacts a ON a.id=v.artifact_id "
                        "WHERE v.id=? AND a.room_id=?", (vid, rid),
                    ).fetchone()
                    if not ok_v:
                        raise CollaborationError(f"任务「{ident}」引用的输入版本「{vid}」不存在或不属于本空间", 400)
        for ident, t in tasks.items():
            for gate in t.get("nodes", []):
                if gate["target"] and ident not in tasks.get(gate["target"], {}).get("dependsOn", []):
                    raise CollaborationError("拍板目标须为直接后继任务")
        remaining = {ident: set(item["dependsOn"]) for ident, item in tasks.items()}
        if any(not refs <= tasks.keys() for refs in remaining.values()):
            raise CollaborationError("依赖引用了不存在的任务")
        while remaining:
            ready = {ident for ident, refs in remaining.items() if not refs}
            if not ready:
                raise CollaborationError("任务依赖不能形成循环")
            remaining = {ident: refs - ready for ident, refs in remaining.items() if ident not in ready}
        out_plan = {**{k: _text(plan.get(k), 4000) for k in ("goal", "scope", "acceptance")},
                    "tasks": list(tasks.values()), **({"verification": validate_check(plan["verification"], tasks)}
                        if plan.get("verification") else {})}
        if plan.get("maxDispatchCap") is not None:
            try:
                cap = int(plan["maxDispatchCap"])
                if not 1 <= cap <= 200:
                    raise CollaborationError("派单上限须为 1 至 200")
                out_plan["maxDispatchCap"] = cap
            except (TypeError, ValueError):
                raise CollaborationError("派单上限格式无效")
        return out_plan

    def _save_plan(self, rid, row, body):
        self._require_discussion(rid, row)
        self._check_revision(row, body)
        members = self._members(rid)
        plan = self._validate_plan(body.get("draft"), members, rid=rid)
        if plan.get("verification"):
            self._material(rid, plan["verification"]["versionId"])
        self._store_plan(rid, plan, members)
        return {"revision": row[4] + 1, "draft": plan}

    def _store_plan(self, rid, plan, members):
        self.conn.execute(
            "UPDATE room_collaboration SET draft=?,draft_members=?,revision=revision+1,plan_request='',"
            "plan_error='',plan_members='' WHERE room_id=?", (_json(plan), self._signature(members), rid))

    def _confirm(self, rid, row, body):
        self._require_discussion(rid, row)
        self._check_revision(row, body)
        members = self._members(rid)
        if self._signature(members) != row[8]:
            raise CollaborationError("空间成员或成员配置已变更，请重新核对并保存草稿", 409)
        plan = self._validate_plan(json.loads(row[7]), members, rid=rid)
        if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.is_room_ended(rid):
            raise CollaborationError("请先恢复空间运行", 423)
        # 70-05: 确认时重验成员暂停、接入模式、并发写冲突、输入版本完整性与派单预算上限
        for t in plan["tasks"]:
            aid = t["agentId"]
            if members[aid]["listenMode"] == "unconfirmed":
                raise CollaborationError(f"任务「{t['id']}」负责人「{members[aid]['name']}」尚未配置接入模式", 409)
            if self.store.get_agent_guard(rid, aid).get("paused"):
                raise CollaborationError(f"任务「{t['id']}」负责人「{members[aid]['name']}」已暂停，请先恢复或改派", 409)
            aud = t.get("auditorId")
            if aud:
                if members[aud]["listenMode"] == "unconfirmed":
                    raise CollaborationError(f"任务「{t['id']}」审计成员「{members[aud]['name']}」未配置接入模式", 409)
                if self.store.get_agent_guard(rid, aud).get("paused"):
                    raise CollaborationError(f"任务「{t['id']}」审计成员「{members[aud]['name']}」已暂停，请先恢复或改派", 409)
            for vid in (t.get("inputVersionIds") or []):
                try:
                    self.store.artifacts.file(rid, vid)
                except Exception:
                    raise CollaborationError(f"任务「{t['id']}」引用的输入版本「{vid}」已损坏或不可用", 409)
        if plan.get("maxDispatchCap") and len(plan["tasks"]) > int(plan["maxDispatchCap"]):
            raise CollaborationError(f"计划任务数（{len(plan['tasks'])}）超过派单上限（{plan['maxDispatchCap']}）", 409)
        from agentchat_planner import _ancestor_sets
        tmap_c = {t["id"]: t for t in plan["tasks"]}
        anc_c = _ancestor_sets(tmap_c)
        out_groups = {}
        for t in plan["tasks"]:
            of = (t.get("outputFile") or "").strip().replace("\\", "/").casefold()
            if of:
                out_groups.setdefault((t.get("dirId") or "", of, t["outputFile"]), []).append(t["id"])
        for (_, _, orig_f), tids in out_groups.items():
            if len(tids) >= 2:
                for i in range(len(tids)):
                    for j in range(i + 1, len(tids)):
                        if tids[i] not in anc_c.get(tids[j], set()) and tids[j] not in anc_c.get(tids[i], set()):
                            raise CollaborationError(
                                f"任务「{tids[i]}」与「{tids[j]}」并行写同一工作文件「{orig_f}」，请先拆副本或改串行", 409
                            )
        self._cancel_discussion(rid)
        self.conn.execute("UPDATE room_collaboration SET phase='assigned', revision=revision+1 WHERE room_id=?", (rid,))
        sources = self.conn.execute(
            "SELECT msg_id,seq FROM messages WHERE room_id=? AND seq>=? AND author_type!='system' "
            "AND simulated=0 ORDER BY seq", (rid, row[6])).fetchall()
        source_refs = [{"id": mid, "seq": seq} for mid, seq in sources]
        batch = "batch_" + secrets.token_hex(8)
        if plan.get("verification"):
            self._init_check(rid, batch, plan["verification"])
        for t in plan["tasks"]:
            if t.get("auditorId"):
                t["configs"] = {a: members[a]["memberConfigVer"] for a in (t["agentId"], t["auditorId"])}
        team = [{k: m[k] for k in ("id", "name", "role", "listenMode", "model", "clientType", "pushHandoff")}
                for m in members.values()]
        self.conn.execute("INSERT INTO workflow_plans VALUES(?,?,?)",
                          (batch, rid, _json(dict(plan, lead=row[1], team=team))))
        for t in plan["tasks"]:
            task_prompt = t["prompt"]
            if any(plan[k] for k in ("goal", "scope", "acceptance")):
                task_prompt += "\n\n协作目标与约束\n" + "\n".join(
                    plan[k] for k in ("goal", "scope", "acceptance") if plan[k])
            self.conn.execute(
                "INSERT INTO collaboration_assignments(batch_id,item_id,room_id,agent_id,prompt,"
                "inputs,deliverable,dependencies,sources,member_version,nodes) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (batch, t["id"], rid, t["agentId"], task_prompt, t["inputs"], t["deliverable"],
                 _json(t["dependsOn"]), _json(source_refs), members[t["agentId"]]["memberConfigVer"],
                 _json(t.get("nodes", []))))
        jobs = self._release_ready(rid, batch)
        return {"batchId": batch, "revision": row[4] + 1, "jobIds": jobs}

    def _release_ready(self, rid, batch):
        # 72-06: 暂停、总熔断或已结束的空间严禁再释放后继任务
        if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.is_room_ended(rid):
            return []
        from agentchat_remediation import consume_budget_in_tx
        rows = self.conn.execute(
            "SELECT a.item_id,a.agent_id,a.prompt,a.inputs,a.deliverable,a.dependencies,a.job_id,"
            "COALESCE(m.msg_id,''),a.member_version,m.seq,m.text FROM collaboration_assignments a "
            "LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "LEFT JOIN messages m ON m.msg_id=j.result_msg_id AND m.room_id=a.room_id "
            "WHERE a.batch_id=? ORDER BY a.rowid",
            (batch,)).fetchall()
        data = self._round(batch)
        by_id = {r[0]: r for r in rows}
        self._approved_inputs(by_id)
        settings = {t["id"]: t for t in self._workflow_plan(rid, batch).get("tasks", [])}
        referenced = {dep for r in rows for dep in json.loads(r[5])}
        members = self._members(rid)
        held_items = {
            r[0] for r in self.conn.execute(
                "SELECT item_id FROM plan_holds WHERE batch_id=? AND room_id=?", (batch, rid)
            ).fetchall()
        }
        jobs = []
        for ident, aid, prompt, inputs, deliverable, dependencies, job_id, _, version, _, _ in rows:
            if job_id or ident in held_items or aid not in members or members[aid]["memberConfigVer"] != version:
                continue
            if self.store.get_agent_guard(rid, aid).get("paused"):
                continue
            deps = json.loads(dependencies)
            if not all(by_id[dep][7] for dep in deps):
                continue
            decisions = [d for dep in deps for d in self._workflow_sources(by_id[dep][6], ident)]
            extra = self._extra_inputs(data, deps, ident)
            if extra is None:
                continue
            decisions += extra
            if not self.valid_evidence(rid, decisions):
                continue
            if not self._release_budget(data, aid, by_id[deps[0]][6] if deps else ""):
                continue
            # 72-06: 事务内原子扣减持久化空间预算池（并发分支只剩 1 单时仅 1 路能成功）
            bud_res = consume_budget_in_tx(self.conn, rid, 1)
            if not bud_res.get("ok"):
                if data and data.get("kind") == "redo":
                    data.update(state="paused", reason=bud_res.get("error", "派单预算不足"),
                                jobId=data.get("jobId") or (by_id[deps[0]][6] if deps else ""))
                    self._save_round(data)
                break
            if inputs:
                prompt += "\n\n输入材料\n" + inputs
            if deliverable:
                prompt += "\n\n交付要求\n" + deliverable
            prompt = self._round_prompt(data, ident, prompt)
            msg = self.store._insert_message_in_tx(
                rid, "system", "system", "系统", f"已派发给 {members[aid]['name']} 的任务（{ident}）\n{prompt}",
                mentions=[], create_jobs=False)
            m = members[aid]
            pure_chat = m["listenMode"] == "window_push" and not self.store.dispatch._has_terminal(
                m["clientType"], m["pushHandoff"])
            targets = [r[0] for r in rows if ident in json.loads(r[5])]
            if targets:
                prompt += "\n直接后继任务编号：" + "、".join(targets)
            task = settings.get(ident, {})
            requires = ident in data.get("tasks", []) or ident in referenced or pure_chat or bool(task.get("nodes") or task.get("auditorId"))
            jid = self._enqueue(rid, aid, msg, "assignment", prompt, requires_body=requires,
                                independent=data.get("kind")=="check" and ident in data["tasks"])
            if task.get("auditorId"):
                self._start_review(rid, batch, ident, jid, aid, task)
            sources = [{"taskId": dep, "messageId": by_id[dep][7], "seq": by_id[dep][9],
                        "text": by_id[dep][10]} for dep in deps] + decisions
            self.conn.execute(
                "UPDATE collaboration_assignments SET job_id=?,upstream_json=? "
                "WHERE batch_id=? AND item_id=? AND job_id=''",
                (jid, _json(sources), batch, ident))
            jobs.append(jid)
        return jobs

    def job_context(self, jid):
        row = self.conn.execute(
            "SELECT collaboration_kind,collaboration_epoch,collaboration_prompt FROM dispatch_jobs WHERE job_id=?",
            (jid,)).fetchone()
        return row or ("", 0, "")

    def _job_sources(self, jid):
        a = self.conn.execute(
            "SELECT upstream_json FROM collaboration_assignments WHERE job_id=?", (jid,)).fetchone()
        if not a:
            a = self.conn.execute("SELECT sources FROM review_jobs WHERE job_id=?", (jid,)).fetchone()
        return json.loads(a[0]) if a else []

    def dependency_input(self, jid):
        sources = self._job_sources(jid)
        if not sources:
            return None
        rid = self.conn.execute("SELECT room_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()
        if not rid or not self.valid_evidence(rid[0], sources):
            return None
        return {"sources": sources, "text": "\n\n".join(
            f"前置任务 {m['taskId']} · 群聊 #{m['seq']}\n{m['text']}" for m in sources)}

    def discussion_valid(self, rid, aid, jid):
        kind, epoch, _ = self.job_context(jid)
        row = self._row(rid)
        if kind == "plan":
            return bool(row and row[0] == "discussion" and row[1] == aid and row[2] == epoch)
        if kind == "discussion":
            return bool(row and row[0] == "discussion" and row[2] == epoch and self.conn.execute(
                "SELECT 1 FROM dispatch_jobs WHERE job_id=? AND room_id=? AND agent_id=?",
                (jid, rid, aid)).fetchone())
        return True

    def completed(self, rid, jid, msg, text):
        kind, _, _ = self.job_context(jid)
        if msg and kind=="assignment":
            batch, item = self._round_item(jid)
            data = self._round(batch)
            if data.get("kind")=="check" and item in data["tasks"]:
                return self._check_complete(data, item, jid, msg, text)
            if data.get("kind")=="redo" and not self.review_for(jid):
                self._redo_complete(data,item,jid,msg,text)
        if msg and kind in ("assignment", "revision", "review"):
            for gate in self._gates(jid):
                self.conn.execute("INSERT OR IGNORE INTO task_decisions(id,room_id,job_id,question,options,target) "
                                  "VALUES(?,?,?,?,?,?)", ("dec_" + secrets.token_hex(10), rid, jid,
                                  gate["question"], _json(gate["options"]), gate["target"]))
            flow = self.review_for(jid)
            if flow:
                return self._review_complete(flow, msg, text) if flow["current"] == jid else []
        if kind == "assignment" and msg:
            a = self.conn.execute(
                "SELECT a.batch_id, j.agent_id FROM collaboration_assignments a "
                "JOIN dispatch_jobs j ON j.job_id=a.job_id WHERE a.job_id=?", (jid,)
            ).fetchone()
            if a:
                if (self.store.global_paused() or self.store.is_room_paused(rid)
                        or self.store.is_room_ended(rid)
                        or a[1] not in self._members(rid)
                        or self.store.get_agent_guard(rid, a[1]).get("paused")):
                    return []
                return self._release_ready(rid, a[0])
        if kind == "plan" and msg:
            row = self._row(rid)
            if row and row[5] == jid:
                members = self._members(rid)
                if row[10] != self._signature(members):
                    self.conn.execute(
                        "UPDATE room_collaboration SET plan_request='',plan_error=? WHERE room_id=?",
                        ("拟稿期间成员有更新，请重新请牵头拟分工。", rid))
                    return []
                try:
                    raw = text.strip()
                    match = re.search(r"(?s)" + chr(96) * 3 + r"(?:json)?\s*(.*?)" + chr(96) * 3, raw)
                    plan = self._validate_plan(json.loads(match[1] if match else raw), members, rid=rid)
                except (CollaborationError, ValueError):
                    self.conn.execute(
                        "UPDATE room_collaboration SET plan_request='',plan_error=? WHERE room_id=?",
                        ("牵头已回复。草稿格式未能识别，可编辑录入或重新请牵头拟分工。", rid))
                else:
                    self._store_plan(rid, plan, members)
        return []

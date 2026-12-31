# -*- coding: utf-8 -*-
"""2.8.0.0 分层记忆与上下文透明（个人/项目/角色/任务分层、候选确认、隔离装配、发送明细与遗忘）。"""
import hashlib
import json
import re
import secrets
import time


def _now_ms():
    return int(time.time() * 1000)


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clean(val, limit=2000):
    return str(val or "").strip()[:limit]


VALID_SCOPES = frozenset({"personal", "project", "role", "task"})
VALID_STATUSES = frozenset({"candidate", "active", "disabled", "rejected", "superseded", "deleted"})

_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{12,}|atok_[A-Za-z0-9_\-]{8,}|rtok_[A-Za-z0-9_\-]{8,}|"
    r"Bearer\s+[A-Za-z0-9._\-]{12,}|-----BEGIN\s+[A-Z ]*PRIVATE\s+KEY-----|"
    r"(?:password|passwd|api[_-]?key|secret[_-]?key|token)\s*[:=]\s*\S{6,})",
    re.IGNORECASE,
)
_TEMP_INSTR_RE = re.compile(r"(?:仅本次|仅这一次|临时要求|本轮临时|一次性指令|只改这次)")
_EXEC_GRANT_RE = re.compile(r"(?:授权执行命令|允许直接覆盖|赋予管理员权限|bypass\s+guard|grant\s+exec|run\s+shell)", re.IGNORECASE)
_NUM_UNIT_RE = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(亿元|万元|千元|元|%)")


def ensure_memory_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory_entries (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            scope_key TEXT NOT NULL DEFAULT '',
            room_id TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            source_type TEXT NOT NULL DEFAULT 'manual',
            source_id TEXT NOT NULL DEFAULT '',
            version_id TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 1,
            expires_at INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'candidate',
            confirmed INTEGER NOT NULL DEFAULT 0,
            supersedes TEXT NOT NULL DEFAULT '',
            sensitive_flags TEXT NOT NULL DEFAULT '[]',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_room_status ON memory_entries(room_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_scope_status ON memory_entries(scope, scope_key, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_source ON memory_entries(room_id, source_type, source_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS context_assembly_logs (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            job_id TEXT NOT NULL DEFAULT '',
            attempt_id TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            surface TEXT NOT NULL DEFAULT 'desktop',
            assembly_stamp TEXT NOT NULL DEFAULT '',
            included_json TEXT NOT NULL DEFAULT '[]',
            omitted_json TEXT NOT NULL DEFAULT '[]',
            sent_content TEXT NOT NULL DEFAULT '',
            delivery_kind TEXT NOT NULL DEFAULT 'system_sent',
            created_at INTEGER NOT NULL
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(context_assembly_logs)").fetchall()}
    if "attempt_id" not in cols:
        conn.execute("ALTER TABLE context_assembly_logs ADD COLUMN attempt_id TEXT NOT NULL DEFAULT ''")
    if "sent_content" not in cols:
        conn.execute("ALTER TABLE context_assembly_logs ADD COLUMN sent_content TEXT NOT NULL DEFAULT ''")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_memory_choices(
            room_id TEXT NOT NULL, job_id TEXT NOT NULL, source_attempt TEXT NOT NULL,
            conflict_stamp TEXT NOT NULL, picks_json TEXT NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY(room_id,job_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cal_room ON context_assembly_logs(room_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cal_job_att ON context_assembly_logs(room_id, job_id, attempt_id)")


def _detect_sensitive_flags(content, scope, *, room_sensitive=False):
    flags = []
    if _SECRET_RE.search(content):
        flags.append("credential_or_secret")
    if _TEMP_INSTR_RE.search(content):
        flags.append("temporary_instruction")
    if _EXEC_GRANT_RE.search(content):
        flags.append("file_exec_grant_stripped")
    if room_sensitive and scope == "personal":
        flags.append("project_sensitive_blocked_personal")
    return flags


def _row_to_entry(r):
    return {
        "id": r[0], "scope": r[1], "scopeKey": r[2], "roomId": r[3],
        "subject": r[4], "content": r[5], "sourceType": r[6], "sourceId": r[7],
        "versionId": r[8], "revision": int(r[9]), "expiresAt": int(r[10]),
        "status": r[11], "confirmed": bool(r[12]), "supersedes": r[13],
        "sensitiveFlags": json.loads(r[14] or "[]"),
        "createdAt": int(r[15]), "updatedAt": int(r[16]),
        "canGrantExec": False,
    }


def _source_valid(store, rid, source_type, source_id, version_id):
    """80-02: 来源不存在、被撤回或失权时即停止注入。"""
    c = store.conn
    if version_id:
        try:
            store.artifacts.file(rid, version_id)
        except Exception:
            return False, "source_version_missing_or_corrupt"
    if source_type in ("message", "decision", "device") and not source_id:
        return False, "source_id_missing"
    if source_type == "message" and source_id:
        # 盲态核对答案消息禁止作为普通记忆来源！
        from agentchat_adjudication import sealed_message_ids
        if source_id in sealed_message_ids(c, rid):
            return False, "sealed_check_answer_blocked"
        row = c.execute(
            "SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, source_id)
        ).fetchone()
        if not row:
            return False, "source_message_recalled"
    elif source_type == "decision" and source_id:
        row = c.execute(
            "SELECT answer, answer_id FROM task_decisions WHERE room_id=? AND id=?", (rid, source_id)
        ).fetchone()
        if not row or not row[0]:
            return False, "source_decision_invalid"
        if row[1] and not c.execute("SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, row[1])).fetchone():
            return False, "source_decision_message_recalled"
    elif source_type == "device" and source_id:
        row = c.execute(
            "SELECT revoked_at_ms FROM mobile_devices WHERE device_id=?", (source_id,)
        ).fetchone()
        if not row or int(row[0] or 0) > 0:
            return False, "source_device_revoked"
    return True, ""


# ==================== 80-01 / 80-02 / 80-03 记忆候选、确认与管理 ====================
def create_memory_in_tx(store, rid, body):
    scope = _clean(body.get("scope") or "project", 32).lower()
    if scope not in VALID_SCOPES:
        raise ValueError("记忆作用域须为 personal、project、role 或 task")
    if scope != "personal" and (not rid or not store.room(rid)):
        raise LookupError("非个人层记忆必须绑定有效的本空间")

    content = _clean(body.get("content"), 4000)
    subject = _clean(body.get("subject"), 160)
    if not content:
        raise ValueError("记忆内容不能为空")
    source_type = _clean(body.get("sourceType") or "manual", 40)
    source_id = _clean(body.get("sourceId"), 120)
    version_id = _clean(body.get("versionId"), 120)
    room_sensitive = bool(body.get("projectSensitive"))

    flags = _detect_sensitive_flags(subject + "\n" + content, scope, room_sensitive=room_sensitive)
    # 80-03: 默认严禁把凭据、临时指令、未公开核对答案、项目专属敏感信息写入个人层！
    if "credential_or_secret" in flags:
        raise ValueError("检测到疑似凭据或密钥，默认禁止保存为记忆条目")
    if scope == "personal":
        if "temporary_instruction" in flags:
            raise ValueError("临时一次性指令禁止升级保存为个人长期记忆")
        if "project_sensitive_blocked_personal" in flags:
            raise ValueError("项目专属敏感信息禁止跨入个人层记忆")
        if not body.get("explicitPersonalAuth"):
            raise ValueError("个人层记忆必须经过用户明确授权（explicitPersonalAuth=true）")

    # 校验来源合法性（含盲态核对答案隔离！）
    if rid:
        ok_src, src_reason = _source_valid(store, rid, source_type, source_id, version_id)
        if not ok_src:
            raise ValueError(f"来源不可用或处于盲态保护（{src_reason}），已拒绝提取记忆")

    # 规范作用域键
    if scope == "personal":
        scope_key = "user:self"
        eff_rid = ""
    elif scope == "project":
        scope_key = rid
        eff_rid = rid
    elif scope == "role":
        aid = _clean(body.get("agentId") or body.get("scopeKey"), 80)
        if not aid:
            raise ValueError("角色层记忆必须指定本空间成员标识")
        scope_key = f"{rid}:{aid}"
        eff_rid = rid
    else:  # task
        tk = _clean(body.get("batchId") or body.get("jobId") or body.get("scopeKey"), 80)
        if not tk:
            raise ValueError("任务层记忆必须指定当前批次或任务标识")
        scope_key = f"{rid}:{tk}"
        eff_rid = rid

    expires_at = int(body.get("expiresAt") or 0)
    confirm_now = bool(body.get("confirm", False))
    status = "active" if confirm_now else "candidate"
    now = _now_ms()
    mid = "mem_" + secrets.token_hex(8)
    store.conn.execute(
        "INSERT INTO memory_entries(id,scope,scope_key,room_id,subject,content,source_type,source_id,"
        "version_id,revision,expires_at,status,confirmed,supersedes,sensitive_flags,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, scope, scope_key, eff_rid, subject, content, source_type, source_id, version_id,
         1, expires_at, status, 1 if confirm_now else 0, "", _jdump(flags), now, now),
    )
    row = store.conn.execute("SELECT * FROM memory_entries WHERE id=?", (mid,)).fetchone()
    return _row_to_entry(row)


def update_memory_in_tx(store, rid, mem_id, body):
    """80-03 / 80-06: 确认、编辑更正（创建替代修订）、禁用、拒绝或删除记忆。"""
    c = store.conn
    row = c.execute("SELECT * FROM memory_entries WHERE id=?", (mem_id,)).fetchone()
    if not row:
        raise LookupError("记忆条目不存在")
    cur = _row_to_entry(row)
    if cur["roomId"] and cur["roomId"] != rid:
        raise LookupError("记忆条目不属于当前空间")

    action = _clean(body.get("action"), 32).lower()
    now = _now_ms()

    if action != "delete" and cur["status"] in ("deleted", "superseded"):
        raise ValueError("该记忆已删除或已有更新版本，请刷新后核对")
    if action == "confirm":
        c.execute("UPDATE memory_entries SET status='active', confirmed=1, updated_at=? WHERE id=?", (now, mem_id))
        return {"ok": True, "entry": _row_to_entry(c.execute("SELECT * FROM memory_entries WHERE id=?", (mem_id,)).fetchone())}

    if action in ("disable", "reject"):
        new_st = "disabled" if action == "disable" else "rejected"
        c.execute("UPDATE memory_entries SET status=?, updated_at=? WHERE id=?", (new_st, now, mem_id))
        return {"ok": True, "entry": _row_to_entry(c.execute("SELECT * FROM memory_entries WHERE id=?", (mem_id,)).fetchone())}

    if action == "correct":
        # 80-06 / 80-T2: 更正生成新修订并把旧条目标为 superseded，后续装配只见新版！
        new_content = _clean(body.get("content"), 4000)
        if not new_content:
            raise ValueError("更正后的内容不能为空")
        subject = _clean(body.get("subject"), 160) or cur["subject"]
        flags = _detect_sensitive_flags(subject + "\n" + new_content, cur["scope"],
                                        room_sensitive=bool(body.get("projectSensitive")))
        if cur["scope"] == "personal" and ({"temporary_instruction", "project_sensitive_blocked_personal"} & set(flags)):
            raise ValueError("请勿将临时要求或项目专属敏感信息保存为个人记忆")
        if "credential_or_secret" in flags:
            raise ValueError("更正内容包含凭据或密钥，已拒绝保存")
        new_id = "mem_" + secrets.token_hex(8)
        new_rev = cur["revision"] + 1
        new_exp = int(body["expiresAt"]) if "expiresAt" in body else cur["expiresAt"]
        c.execute("UPDATE memory_entries SET status='superseded', updated_at=? WHERE id=?", (now, mem_id))
        c.execute(
            "INSERT INTO memory_entries(id,scope,scope_key,room_id,subject,content,source_type,source_id,"
            "version_id,revision,expires_at,status,confirmed,supersedes,sensitive_flags,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_id, cur["scope"], cur["scopeKey"], cur["roomId"],
             subject, new_content,
             cur["sourceType"], cur["sourceId"], _clean(body.get("versionId"), 120) or cur["versionId"],
             new_rev, new_exp, "active", 1, mem_id, _jdump(flags), now, now),
        )
        return {
            "ok": True,
            "supersededId": mem_id,
            "entry": _row_to_entry(c.execute("SELECT * FROM memory_entries WHERE id=?", (new_id,)).fetchone()),
        }

    if action == "delete":
        # 80-06: 删除清除正文与派生引用；未发送任务标需重装；明确区分外部副本与留档，绝不承诺全网抹除！
        c.execute("DELETE FROM memory_entries WHERE id=?", (mem_id,))
        # One entry may appear in many rooms if it was personal. Match structured IDs,
        # never a substring of someone else's note. Only a deliberate delete scrubs copies.
        ref_logs = []
        candidates = c.execute("""
            SELECT id,job_id,delivery_kind,included_json FROM context_assembly_logs
            WHERE (?='' OR room_id=?) AND instr(included_json,?)>0
        """, (cur["roomId"], cur["roomId"], mem_id)).fetchall()
        for lid, jid, kind, raw in candidates:
            refs = json.loads(raw)
            hit = False
            for item in refs:
                if item.get("kind") == "memory" and item.get("id") == mem_id:
                    item.pop("content", None)
                    item.pop("text", None)
                    item.pop("subject", None)
                    item["redacted"] = True
                    hit = True
            if hit:
                # Retain the audit identity. Never reconstruct a historical multi-line sent payload.
                c.execute("UPDATE context_assembly_logs SET included_json=?,sent_content='' WHERE id=?",
                          (_jdump(refs), lid))
                ref_logs.append((lid, jid, kind))
        return {
            "ok": True,
            "deletedId": mem_id,
            "cacheCleared": True,
            "pendingTasksRequireReassembly": True,
            "affectedArchivedLogs": [{"logId": r[0], "jobId": r[1], "deliveryKind": r[2]} for r in ref_logs],
            "externalCopiesNotice": "已发送至外部客户端/窗口的副本无法自动回收，请人工在外部确认处理。",
            "archivedRecordsNotice": "已生成的历史审计日志仅保留最小追踪标识，不再参与后续检索或上下文注入。",
            "networkWideErasurePromised": False,
        }

    raise ValueError("不支持的记忆操作（仅支持 confirm / disable / reject / correct / delete）")


def _safe_to_include(entry):
    flags = set(_detect_sensitive_flags(entry["subject"] + "\n" + entry["content"], entry["scope"]))
    flags.update(entry["sensitiveFlags"])
    if entry["scope"] == "personal" and "temporary_instruction" in flags:
        return False
    return not {"credential_or_secret", "file_exec_grant_stripped", "project_sensitive_blocked_personal"} & flags


def list_memories(store, rid, *, scope="", include_inactive=False, query=""):
    now = _now_ms()
    kw = (query or "").strip().lower()
    with store.lock:
        c = store.conn
        if scope == "personal":
            rows = c.execute("SELECT * FROM memory_entries WHERE scope='personal' ORDER BY updated_at DESC").fetchall()
        elif rid:
            rows = c.execute(
                "SELECT * FROM memory_entries WHERE (room_id=? OR scope='personal') ORDER BY updated_at DESC",
                (rid,),
            ).fetchall()
        else:
            rows = c.execute("SELECT * FROM memory_entries ORDER BY updated_at DESC").fetchall()

        out = []
        for r in rows:
            e = _row_to_entry(r)
            if scope and e["scope"] != scope:
                continue
            expired = bool(e["expiresAt"] and e["expiresAt"] <= now)
            src_ok, src_reason = _source_valid(store, e["roomId"] or rid, e["sourceType"], e["sourceId"], e["versionId"])
            effective_active = (e["status"] == "active" and e["confirmed"] and not expired
                                and src_ok and _safe_to_include(e))
            e["expired"] = expired
            e["sourceValid"] = src_ok
            e["sourceInvalidReason"] = src_reason
            e["effectiveActive"] = effective_active
            if not include_inactive and not effective_active:
                continue
            if kw and kw not in e["content"].lower() and kw not in e["subject"].lower():
                continue
            out.append(e)
    return out


def impact_by_source(store, rid, source_id):
    with store.lock:
        rows = store.conn.execute(
            "SELECT * FROM memory_entries WHERE room_id=? AND (source_id=? OR version_id=?) ORDER BY updated_at DESC",
            (rid, source_id, source_id),
        ).fetchall()
        entries = [_row_to_entry(r) for r in rows]
        logs = store.conn.execute(
            "SELECT id, job_id, message_id, surface, delivery_kind, created_at FROM context_assembly_logs "
            "WHERE room_id=? AND included_json LIKE ? ORDER BY created_at DESC LIMIT 50",
            (rid, f"%{source_id}%"),
        ).fetchall()
    return {
        "roomId": rid, "sourceId": source_id,
        "memories": entries,
        "assemblyLogs": [
            {"id": l[0], "jobId": l[1], "messageId": l[2], "surface": l[3], "deliveryKind": l[4], "createdAt": l[5]}
            for l in logs
        ],
    }


# ==================== 80-04 / 80-05 上下文装配预览与发送明细 ====================
def _extract_subject_basis_sig(text):
    m = _NUM_UNIT_RE.search(text or "")
    tax = "不含税" if "不含税" in (text or "") else ("含税" if "含税" in (text or "") else "")
    return (m.group(1).replace(",", "") if m else "", m.group(2) if m else "", tax)


def _conflicts(eligible_mems):
    conflicts = []
    by_subj = {}
    # Trimming either of two contradictory sources must not silently select a winner.
    for it in eligible_mems:
        if it.get("subject"):
            by_subj.setdefault(it["subject"], []).append(it)
    for subj, items_s in by_subj.items():
        if len(items_s) < 2:
            continue
        sigs = {_extract_subject_basis_sig(x["content"]) for x in items_s}
        texts = {x["content"] for x in items_s}
        if len(sigs) > 1 or len(texts) > 1:
            conflicts.append({
                "subject": subj,
                "sources": [
                    {"id": x["id"], "revision": x["revision"], "scope": x["scope"], "content": x["content"]}
                    for x in items_s
                ],
                "reason": f"主题「{subj}」存在 {len(items_s)} 条冲突口径记忆，已暂停自动装配，请人工确认采信版本",
            })

    return conflicts


def _conflict_stamp(groups):
    refs = sorted(sorted((r["id"], r["revision"]) for r in g["sources"]) for g in groups)
    return hashlib.sha256(_jdump(refs).encode("utf8")).hexdigest()[:24]


def _valid_picks(groups, selected):
    if not isinstance(selected, list) or len(selected) != len(groups):
        return False
    if not all(isinstance(s, str) for s in selected):
        return False
    picks = set(selected)
    return all(len(picks.intersection(x["id"] for x in g["sources"])) == 1 for g in groups)


def resolve_for_job_in_tx(store, rid, aid, job_id, attempt_id, selection, now):
    """A one-job selection references revisions. It never edits or disables a shared memory."""
    import agentchat_resilience as resilience
    if not resilience.is_feature_enabled(store, "memory"):
        return "项目记忆已停用，请核实后再处理。"
    c = store.conn
    if not c.execute("""SELECT 1 FROM context_assembly_logs WHERE room_id=? AND job_id=?
            AND attempt_id=? AND surface='dispatch_start' AND delivery_kind='blocked_not_sent'""",
            (rid, job_id, attempt_id)).fetchone():
        return "没有找到本单启动前的拦截记录，请核对实际执行情况。"
    fields = {"agentId": aid, "jobId": job_id}
    preview = assemble_context_preview(store, rid, fields)
    groups = preview["conflicts"]
    picks = selection.get("selectedIds")
    if preview["sealedCheck"] or selection.get("expectedStamp") != preview["assemblyStamp"]:
        return "口径或任务范围已变化，请刷新后重新核对。"
    if not _valid_picks(groups, picks):
        return "请为每个冲突主题选择一条有效记忆。"
    choice = (_conflict_stamp(groups), _jdump(sorted(picks)))
    final = assemble_context_preview(store, rid, fields, choice=choice)
    if final["blocked"]:
        return "所选口径超出记忆预算或已变化，请先整理项目记忆。"
    c.execute("""INSERT OR REPLACE INTO job_memory_choices
        (room_id,job_id,source_attempt,conflict_stamp,picks_json,created_at) VALUES(?,?,?,?,?,?)""",
        (rid, job_id, attempt_id, *choice, now))
    return ""


def assemble_context_preview(store, rid, body, *, choice=None):
    """80-04 / 80-05: 权限与盲态隔离过滤 -> 优先级排序 -> 口径冲突阻断 -> 超预算裁历史保硬约束 -> 生成装配摘要。"""
    agent_id = _clean(body.get("agentId"), 80)
    batch_id = _clean(body.get("batchId"), 80)
    job_id = _clean(body.get("jobId"), 80)
    device_id = _clean(body.get("deviceId"), 80)
    hard_constraints = [_clean(x, 4000) for x in (body.get("hardConstraints") or []) if _clean(x, 4000)]
    history_lines = [_clean(x, 4000) for x in (body.get("history") or []) if _clean(x, 4000)]
    max_chars = max(200, min(int(body.get("maxChars") or 12000), 100000))
    now = _now_ms()

    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        c = store.conn
        # Bind task memory to this job's actual batch. A missing task is not a wildcard.
        if job_id:
            target = c.execute("""
                SELECT j.agent_id, COALESCE(a.batch_id,'')
                FROM dispatch_jobs j LEFT JOIN collaboration_assignments a ON a.job_id=j.job_id
                WHERE j.room_id=? AND j.job_id=?
            """, (rid, job_id)).fetchone()
            if not target or (agent_id and target[0] != agent_id):
                raise LookupError("任务不属于当前空间或指定成员")
            agent_id, batch_id = target
        task_keys = {f"{rid}:{key}" for key in (batch_id, job_id) if key}
        # 检查是否处于独立核对盲态首轮
        is_sealed_check = False
        if job_id and store.collaboration.sealed(job_id):
            is_sealed_check = True
        elif agent_id and store.collaboration.sealed_member(rid, agent_id):
            is_sealed_check = True
        if body.get("sealedCheck"):
            is_sealed_check = True

        # 检查调用设备是否已被撤权（80-T2）
        device_revoked = False
        if device_id:
            drow = c.execute("SELECT revoked_at_ms FROM mobile_devices WHERE device_id=?", (device_id,)).fetchone()
            if not drow or int(drow[0] or 0) > 0:
                device_revoked = True

        # 收集候选条目：仅限本空间 project/role/task + 个人层 personal（严禁跨空间读取其他项目记忆！）
        rows = c.execute(
            "SELECT * FROM memory_entries WHERE room_id=? OR scope='personal' ORDER BY revision DESC, updated_at DESC",
            (rid,),
        ).fetchall()
        pins = c.execute(
            "SELECT msg_id, seq, text FROM messages WHERE room_id=? AND COALESCE(pinned,0)=1 ORDER BY seq DESC LIMIT 10",
            (rid,),
        ).fetchall()
        decisions = c.execute(
            "SELECT id, question, answer, answer_id, COALESCE(version_id,'') FROM task_decisions "
            "WHERE room_id=? AND answer!='' ORDER BY answer_seq DESC LIMIT 20",
            (rid,),
        ).fetchall()
        checkpoint = store.get_checkpoint(rid)

    included = []
    omitted = []

    if device_revoked:
        return {
            "readOnly": True, "roomId": rid, "blocked": True,
            "blockReason": "当前设备授权已撤销，禁止装配上下文或发送内容",
            "included": [], "omitted": [{"id": "all", "reason": "device_revoked"}],
            "conflicts": [], "assemblyStamp": "",
        }

    # 1) 硬约束最高优先级（超预算时绝不静默丢弃，放不下直接阻断并提示缩小输入！）
    used_chars = 0
    hard_blocked = False
    for idx, hc in enumerate(hard_constraints, 1):
        if used_chars + len(hc) > max_chars:
            hard_blocked = True
            omitted.append({"id": f"hard_{idx}", "kind": "hard_constraint", "reason": "hard_constraint_exceeds_budget"})
        else:
            used_chars += len(hc)
            included.append({"id": f"hard_{idx}", "kind": "hard_constraint", "priority": 1, "content": hc, "chars": len(hc)})

    # 2) 独立核对首轮盲态隔离（80-T1: 不带个人答案、旧摘要、置顶、同伴意见与非共同版本记忆）
    eligible_mems = []
    conflicts = []
    selection_stale = False
    picked_ids = set()
    if is_sealed_check:
        if checkpoint and checkpoint.get("summary"):
            omitted.append({"id": "checkpoint", "kind": "summary", "reason": "sealed_check_isolated"})
        for mid, seq, _ in pins:
            omitted.append({"id": mid, "kind": "pin", "seq": seq, "reason": "sealed_check_isolated"})
        for r in rows:
            e = _row_to_entry(r)
            omitted.append({"id": e["id"], "kind": "memory", "scope": e["scope"], "revision": e["revision"], "reason": "sealed_check_isolated"})
    else:
        # 有效决定（优先级 2）
        for did, q, ans, aid_m, vid in decisions:
            txt = f"决定：{q} => {ans}"
            if used_chars + len(txt) <= max_chars:
                used_chars += len(txt)
                included.append({
                    "id": did, "kind": "decision", "priority": 2, "versionId": vid,
                    "messageId": aid_m, "content": txt, "chars": len(txt),
                })
            else:
                omitted.append({"id": did, "kind": "decision", "reason": "budget_trimmed"})

        # 过滤并按作用域排序记忆条目：project -> role -> task -> personal（优先级 3）
        scope_rank = {"project": 30, "role": 31, "task": 32, "personal": 33}
        with store.lock:
            for r in rows:
                e = _row_to_entry(r)
                if e["scope"] == "role" and (not agent_id or e["scopeKey"] != f"{rid}:{agent_id}"):
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "role_scope_mismatch"})
                    continue
                if e["scope"] == "task" and e["scopeKey"] not in task_keys:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "task_scope_mismatch"})
                    continue
                if e["status"] != "active" or not e["confirmed"]:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": f"status_{e['status']}"})
                    continue
                if e["expiresAt"] and e["expiresAt"] <= now:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "expired"})
                    continue
                src_ok, src_reason = _source_valid(store, rid, e["sourceType"], e["sourceId"], e["versionId"])
                if not src_ok:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": src_reason})
                    continue
                if not _safe_to_include(e):
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "unsafe_instruction"})
                    continue
                eligible_mems.append(e)

        conflicts = _conflicts(eligible_mems)
        if choice is not None:
            picks = json.loads(choice[1])
            if choice[0] != _conflict_stamp(conflicts) or not _valid_picks(conflicts, picks):
                selection_stale = True
            else:
                picked_ids = set(picks)
                excluded = {x["id"] for group in conflicts for x in group["sources"]} - picked_ids
                for e in eligible_mems:
                    if e["id"] in excluded:
                        omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"],
                                        "reason": "other_revision_selected_for_job"})
                eligible_mems = [e for e in eligible_mems if e["id"] not in excluded]
                conflicts = []
        eligible_mems.sort(key=lambda x: (x["id"] not in picked_ids, scope_rank.get(x["scope"], 99),
                                          -x["revision"], -x["updatedAt"], x["id"]))
        for e in eligible_mems:
            if used_chars + len(e["content"]) <= max_chars:
                used_chars += len(e["content"])
                included.append({
                    "id": e["id"], "kind": "memory", "scope": e["scope"], "subject": e["subject"],
                    "revision": e["revision"], "versionId": e["versionId"], "sourceId": e["sourceId"],
                    "priority": 3, "content": e["content"], "chars": len(e["content"]),
                })
            else:
                omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "budget_trimmed"})

        # 旧置顶（沿用本空间原作用域，不自动升级为长期记忆）
        for mid, seq, txt in pins:
            if used_chars + len(txt) <= max_chars:
                used_chars += len(txt)
                included.append({"id": mid, "kind": "pin", "seq": seq, "priority": 4, "content": txt, "chars": len(txt)})
            else:
                omitted.append({"id": mid, "kind": "pin", "seq": seq, "reason": "budget_trimmed"})

        # 历史消息最后装配，超预算优先裁减历史（80-04）
        for idx, hl in enumerate(history_lines, 1):
            if used_chars + len(hl) <= max_chars:
                used_chars += len(hl)
                included.append({"id": f"hist_{idx}", "kind": "history", "priority": 5, "content": hl, "chars": len(hl)})
            else:
                omitted.append({"id": f"hist_{idx}", "kind": "history", "reason": "budget_trimmed_history_first"})

    if picked_ids - {x["id"] for x in included if x.get("kind") == "memory"}:
        selection_stale = True
    blocked = bool(hard_blocked or conflicts or selection_stale)
    block_reason = ""
    if hard_blocked:
        block_reason = f"关键硬约束超出上下文预算上限（{max_chars} 字），已阻断发送，请缩小输入材料或提高上下文预算"
    elif selection_stale:
        block_reason = "本单选择的记忆已变化或超出预算，请重新核对。"
    elif conflicts:
        block_reason = conflicts[0]["reason"]

    stamp_payload = {
        "rid": rid, "agentId": agent_id, "sealed": is_sealed_check, "maxChars": max_chars,
        "hard": hard_constraints, "job": job_id, "selectionStale": selection_stale,
        "included": [(x["id"], x.get("revision", 0), x.get("versionId", ""), x["chars"]) for x in included],
        "conflicts": [[(src["id"], src["revision"]) for src in conflict["sources"]]
                      for conflict in conflicts],
    }
    stamp = hashlib.sha256(_jdump(stamp_payload).encode("utf-8")).hexdigest()[:24]

    return {
        "readOnly": True,
        "roomId": rid,
        "sealedCheck": is_sealed_check,
        "maxChars": max_chars,
        "usedChars": used_chars,
        "hardConstraintsBlocked": hard_blocked,
        "needsConfirmation": bool(conflicts),
        "blocked": blocked,
        "blockReason": block_reason,
        "included": included,
        "omitted": omitted,
        "conflicts": conflicts,
        "assemblyStamp": stamp,
    }


def _format_sent_memory_content(preview):
    """将已通过权限、修订与盲态隔离校验的记忆条目格式化为实际下发正文。"""
    if preview.get("blocked") or preview.get("sealedCheck"):
        return ""
    lines = []
    for item in (preview.get("included") or []):
        if item.get("kind") == "memory":
            subj = str(item.get("subject") or "").strip()
            txt = str(item.get("content") or item.get("text") or "").strip()
            scope = str(item.get("scope") or "").strip()
            rev = int(item.get("revision") or 1)
            prefix = f"[{scope}·r{rev}]" + (f" {subj}：" if subj else " ")
            if txt:
                lines.append(prefix + txt)
    return "\n".join(lines)


def assemble_for_dispatch_in_tx(store, rid, agent_id, job_id, attempt_id, *, surface="dispatch", bridge=False):
    """R08: 实际外发（领取/开始）前重新核查开关、权限、来源与最新修订；日志绑定 jobId、attemptId 与实际已发内容。"""
    import agentchat_resilience as _res_sw
    if not _res_sw.is_feature_enabled(store, "memory"):
        return {
            "enabled": False,
            "roomId": rid,
            "jobId": job_id,
            "attemptId": attempt_id,
            "memoryContext": "",
            "included": [],
            "omitted": [{"id": "all", "reason": "feature_disabled"}],
            "blocked": False,
            "systemSent": False,
            "logId": "",
        }
    choice = store.conn.execute("""SELECT conflict_stamp,picks_json FROM job_memory_choices
        WHERE room_id=? AND job_id=?""", (rid, job_id)).fetchone()
    preview = assemble_context_preview(store, rid, {"agentId": agent_id, "jobId": job_id}, choice=choice)
    sent_text = _format_sent_memory_content(preview)
    inc_refs = [
        {"id": x["id"], "kind": x["kind"], "revision": x.get("revision", 0),
         "versionId": x.get("versionId", ""), "scope": x.get("scope", ""),
         "subject": x.get("subject", ""),
         "content": (x.get("content") or x.get("text") or "") if x.get("kind") == "memory" else ""}
        for x in preview["included"]
    ]
    stamp = preview["assemblyStamp"]
    delivery_kind = "bridge_prepared" if bridge else "system_sent"
    if preview["blocked"]:
        delivery_kind = "blocked_not_sent"
    if bridge or preview["blocked"]:
        # The CLI bridge needs the text once in the response, never as an audit copy.
        inc_refs = [{k: v for k, v in x.items() if k not in ("content", "subject")} for x in inc_refs]
    existing = store.conn.execute(
        "SELECT id FROM context_assembly_logs WHERE room_id=? AND job_id=? AND attempt_id=? AND assembly_stamp=? "
        "AND delivery_kind=? ORDER BY created_at DESC LIMIT 1",
        (rid, str(job_id or ""), str(attempt_id or ""), stamp, delivery_kind),
    ).fetchone()
    if existing:
        lid = existing[0]
    else:
        lid = "asm_" + secrets.token_hex(8)
        store.conn.execute(
            "INSERT INTO context_assembly_logs(id,room_id,job_id,attempt_id,message_id,surface,assembly_stamp,"
            "included_json,omitted_json,sent_content,delivery_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, rid, str(job_id or ""), str(attempt_id or ""), "", surface, stamp,
             _jdump(inc_refs), _jdump(preview["omitted"]), "" if bridge else sent_text, delivery_kind, _now_ms()),
        )
    return {
        "enabled": True,
        "logId": lid,
        "roomId": rid,
        "jobId": str(job_id or ""),
        "attemptId": str(attempt_id or ""),
        "assemblyStamp": stamp,
        "sealedCheck": preview["sealedCheck"],
        "blocked": preview["blocked"],
        "blockReason": "记忆口径存在冲突，请先确认采信版本" if preview["blocked"] else "",
        "memoryContext": sent_text,
        "included": inc_refs,
        "omitted": preview["omitted"],
        "systemSent": delivery_kind == "system_sent",
        "clientActuallyUsedVerified": False,
    }


def commit_assembly_in_tx(store, rid, body):
    """80-05 / 80-T3 / R08: 执行发送前重验 assemblyStamp；仅当绑定真实任务尝试或已落库消息时才可标记 systemSent=True。"""
    expected_stamp = _clean(body.get("expectedStamp") or body.get("assemblyStamp"), 80)
    preview = assemble_context_preview(store, rid, body)
    if preview["blocked"]:
        raise ValueError(preview["blockReason"] or "上下文存在冲突或超出硬约束预算，已阻断发送")
    if expected_stamp and expected_stamp != preview["assemblyStamp"]:
        raise RuntimeError("context_preview_stale: 预览后关键输入、记忆或决定已发生变化，请重新核对发送明细")

    job_id = _clean(body.get("jobId"), 80)
    attempt_id = _clean(body.get("attemptId"), 80)
    message_id = _clean(body.get("messageId"), 80)

    # An old attempt is not proof of sending a newly-confirmed candidate. Require the
    # exact start/claim snapshot or a successful pipe receipt, never client-supplied labels.
    surface = "human_review"
    is_ext_relay = bool(body.get("externalRelay"))
    proof = None
    if job_id and attempt_id and not is_ext_relay and not preview["sealedCheck"]:
        proof = store.conn.execute("""
            SELECT l.id,l.delivery_kind FROM context_assembly_logs l
            JOIN dispatch_attempts a ON a.attempt_id=l.attempt_id AND a.job_id=l.job_id
            JOIN dispatch_jobs j ON j.job_id=a.job_id AND j.room_id=l.room_id
            WHERE l.room_id=? AND l.job_id=? AND l.attempt_id=? AND l.assembly_stamp=?
            AND (?='' OR j.trigger_msg_id=? OR a.result_msg_id=?)
            AND l.surface IN ('dispatch_start','dispatch_claim','wait_mention')
            AND l.delivery_kind IN ('system_sent','bridge_stdin')
            ORDER BY l.created_at DESC LIMIT 1""",
            (rid, job_id, attempt_id, preview["assemblyStamp"], message_id, message_id, message_id)).fetchone()
    system_sent = proof is not None
    delivery_kind = "external_relay_prepared" if is_ext_relay else "assembled_only"
    notice = ("已完成外部代传组装，待人工确认发送及客户端实际使用范围。" if is_ext_relay
              else "仅完成上下文组装，未找到与本次内容一致的实际发送记录。")
    if proof:
        delivery_kind = proof[1]
        notice = "已核实同一任务尝试的发送记录，模型是否采用未核实。"
    sent_content = _format_sent_memory_content(preview) if proof else ""
    lid = "asm_" + secrets.token_hex(8)
    now = _now_ms()
    inc_refs = [
        {"id": x["id"], "kind": x["kind"], "revision": x.get("revision", 0), "versionId": x.get("versionId", ""), "scope": x.get("scope", "")}
        for x in preview["included"]
    ]
    if proof:
        lid = proof[0]
    else:
        store.conn.execute(
            "INSERT INTO context_assembly_logs(id,room_id,job_id,attempt_id,message_id,surface,assembly_stamp,"
            "included_json,omitted_json,sent_content,delivery_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, rid, job_id, attempt_id, message_id, surface, preview["assemblyStamp"],
             _jdump(inc_refs), _jdump(preview["omitted"]), "", delivery_kind, now),
        )
    return {
        "ok": True,
        "logId": lid,
        "jobId": job_id,
        "attemptId": attempt_id,
        "messageId": message_id,
        "assemblyStamp": preview["assemblyStamp"],
        "included": inc_refs,
        "omitted": preview["omitted"],
        "deliveryKind": delivery_kind,
        "assembledOnly": not system_sent,
        "systemSent": system_sent,
        "sentContent": sent_content,
        "clientActuallyUsedVerified": False,
        "externalRelayNotice": notice,
    }

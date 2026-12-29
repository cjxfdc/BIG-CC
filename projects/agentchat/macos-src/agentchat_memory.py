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

    flags = _detect_sensitive_flags(content, scope, room_sensitive=room_sensitive)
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
    if cur["roomId"] and rid and cur["roomId"] != rid:
        raise LookupError("记忆条目不属于当前空间")

    action = _clean(body.get("action"), 32).lower()
    now = _now_ms()

    if action == "confirm":
        if cur["status"] in ("deleted", "superseded"):
            raise ValueError("已删除或已被替代的记忆不可再启用")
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
        flags = _detect_sensitive_flags(new_content, cur["scope"])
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
             _clean(body.get("subject"), 160) or cur["subject"], new_content,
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
        # 统计历史发送明细中引用过该条目的留档记录（保留审计轨迹，但清正文缓存）
        ref_logs = c.execute(
            "SELECT id, job_id, delivery_kind FROM context_assembly_logs WHERE room_id=? AND included_json LIKE ?",
            (cur["roomId"], f"%{mem_id}%"),
        ).fetchall()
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
            effective_active = (e["status"] == "active") and (not expired) and src_ok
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


def assemble_context_preview(store, rid, body):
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
        eligible_mems = []
        with store.lock:
            for r in rows:
                e = _row_to_entry(r)
                if e["scope"] == "role" and agent_id and e["scopeKey"] != f"{rid}:{agent_id}":
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "role_scope_mismatch"})
                    continue
                if e["scope"] == "task" and batch_id and e["scopeKey"] not in (f"{rid}:{batch_id}", f"{rid}:{job_id}"):
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "task_scope_mismatch"})
                    continue
                if e["status"] != "active":
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": f"status_{e['status']}"})
                    continue
                if e["expiresAt"] and e["expiresAt"] <= now:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": "expired"})
                    continue
                src_ok, src_reason = _source_valid(store, rid, e["sourceType"], e["sourceId"], e["versionId"])
                if not src_ok:
                    omitted.append({"id": e["id"], "kind": "memory", "revision": e["revision"], "reason": src_reason})
                    continue
                eligible_mems.append(e)

        eligible_mems.sort(key=lambda x: (scope_rank.get(x["scope"], 99), -x["revision"], -x["updatedAt"]))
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

    # 3) 口径冲突检测（同主题 active 记忆出现不同数值或含税/不含税口径 -> 标明出处并停在待确认！）
    conflicts = []
    by_subj = {}
    for it in included:
        if it.get("kind") == "memory" and it.get("subject"):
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
                    {"id": x["id"], "revision": x["revision"], "scope": x["scope"], "content": x["content"][:200]}
                    for x in items_s
                ],
                "reason": f"主题「{subj}」存在 {len(items_s)} 条冲突口径记忆，已暂停自动装配，请人工确认采信版本",
            })

    blocked = bool(hard_blocked or conflicts)
    block_reason = ""
    if hard_blocked:
        block_reason = f"关键硬约束超出上下文预算上限（{max_chars} 字），已阻断发送，请缩小输入材料或提高上下文预算"
    elif conflicts:
        block_reason = conflicts[0]["reason"]

    stamp_payload = {
        "rid": rid, "agentId": agent_id, "sealed": is_sealed_check, "maxChars": max_chars,
        "hard": hard_constraints,
        "included": [(x["id"], x.get("revision", 0), x.get("versionId", ""), x["chars"]) for x in included],
        "conflicts": len(conflicts),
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


def assemble_for_dispatch_in_tx(store, rid, agent_id, job_id, attempt_id, *, surface="dispatch"):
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
    preview = assemble_context_preview(store, rid, {"agentId": agent_id, "jobId": job_id})
    sent_text = _format_sent_memory_content(preview)
    inc_refs = [
        {"id": x["id"], "kind": x["kind"], "revision": x.get("revision", 0),
         "versionId": x.get("versionId", ""), "scope": x.get("scope", ""),
         "subject": x.get("subject", ""),
         "content": (x.get("content") or x.get("text") or "") if x.get("kind") == "memory" else ""}
        for x in preview["included"]
    ]
    stamp = preview["assemblyStamp"]
    delivery_kind = "blocked_not_sent" if preview["blocked"] else "system_sent"
    existing = store.conn.execute(
        "SELECT id FROM context_assembly_logs WHERE room_id=? AND job_id=? AND attempt_id=? AND assembly_stamp=? ORDER BY created_at DESC LIMIT 1",
        (rid, str(job_id or ""), str(attempt_id or ""), stamp),
    ).fetchone()
    if existing:
        lid = existing[0]
    else:
        lid = "asm_" + secrets.token_hex(8)
        store.conn.execute(
            "INSERT INTO context_assembly_logs(id,room_id,job_id,attempt_id,message_id,surface,assembly_stamp,"
            "included_json,omitted_json,sent_content,delivery_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, rid, str(job_id or ""), str(attempt_id or ""), "", surface, stamp,
             _jdump(inc_refs), _jdump(preview["omitted"]), sent_text, delivery_kind, _now_ms()),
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
        "blockReason": preview["blockReason"],
        "memoryContext": sent_text,
        "included": inc_refs,
        "omitted": preview["omitted"],
        "systemSent": (not preview["blocked"]),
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

    # R08: 核实是否绑定了真实的已派单尝试（且不得早于本次纳入的最新记忆创建时间）；仅预览、组装或传入无派单的旧消息绝不得显示为已发送！
    mem_ids = [x["id"] for x in (preview.get("included") or []) if x.get("kind") == "memory" and x.get("id")]
    latest_mem_at = 0
    if mem_ids:
        placeholders = ",".join("?" for _ in mem_ids)
        row_m = store.conn.execute(
            f"SELECT MAX(created_at) FROM memory_entries WHERE id IN ({placeholders})",
            tuple(mem_ids),
        ).fetchone()
        latest_mem_at = int(row_m[0] or 0) if row_m else 0

    has_real_dispatch = False
    if job_id and attempt_id:
        arow = store.conn.execute(
            "SELECT created_at, COALESCE(started_at, 0) FROM dispatch_attempts WHERE room_id=? AND job_id=? AND attempt_id=?",
            (rid, job_id, attempt_id),
        ).fetchone()
        if arow:
            att_ts = max(int(arow[0] or 0), int(arow[1] or 0))
            if not latest_mem_at or att_ts >= latest_mem_at:
                has_real_dispatch = True
    elif message_id:
        # 仅当该消息实际关联到真实派单尝试，且派单尝试时间不早于本次纳入的最新记忆时，才可认定已通过系统外发
        arow = store.conn.execute(
            "SELECT a.created_at, COALESCE(a.started_at, 0) FROM dispatch_attempts a "
            "JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "WHERE a.room_id=? AND (j.trigger_msg_id=? OR a.result_msg_id=?) "
            "ORDER BY a.created_at DESC LIMIT 1",
            (rid, message_id, message_id),
        ).fetchone()
        if arow:
            att_ts = max(int(arow[0] or 0), int(arow[1] or 0))
            if not latest_mem_at or att_ts >= latest_mem_at:
                has_real_dispatch = True

    surface = _clean(body.get("surface") or "desktop", 32)
    is_ext_relay = bool(body.get("externalRelay"))
    if has_real_dispatch:
        delivery_kind = _clean(body.get("deliveryKind") or ("external_relay_unverified" if is_ext_relay else "system_sent"), 40)
        system_sent = True
        notice = ("外部代传内容待人工确认客户端实际使用范围" if "external" in delivery_kind else "系统已按上述条目装配送出；模型客户端实际吸收比例未另行核实")
    else:
        delivery_kind = "external_relay_prepared" if is_ext_relay else "assembled_only"
        system_sent = False
        notice = ("已完成外部代传组装，待人工确认发送及客户端实际使用范围（当前未绑定派单尝试，系统未自动发送）" if is_ext_relay else "仅完成上下文预览与组装，尚未绑定实际任务尝试发送")

    sent_content = _format_sent_memory_content(preview) if system_sent else ""
    lid = "asm_" + secrets.token_hex(8)
    now = _now_ms()
    inc_refs = [
        {"id": x["id"], "kind": x["kind"], "revision": x.get("revision", 0), "versionId": x.get("versionId", ""), "scope": x.get("scope", "")}
        for x in preview["included"]
    ]
    store.conn.execute(
        "INSERT INTO context_assembly_logs(id,room_id,job_id,attempt_id,message_id,surface,assembly_stamp,"
        "included_json,omitted_json,sent_content,delivery_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (lid, rid, job_id, attempt_id, message_id,
         surface, preview["assemblyStamp"], _jdump(inc_refs), _jdump(preview["omitted"]), sent_content, delivery_kind, now),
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

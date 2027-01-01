# -*- coding: utf-8 -*-
"""2.8.1.0 流程模板与项目接续（模板分级、脱敏清理、三套内置流程、幂等升级、项目交接与暂停再开）。"""
import copy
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


_CRED_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{8,}|atok_[A-Za-z0-9_\-]{4,}|rtok_[A-Za-z0-9_\-]{4,}|"
    r"Bearer\s+[A-Za-z0-9._\-]{8,}|(?:password|passwd|api[_-]?key|secret|token)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"'<>|]+|/(?:Users|home|var|etc|opt|mnt)/[^\s\"'<>|]+)")
_ENDPOINT_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_RUNTIME_ID_RE = re.compile(r"\b(?:room|batch|job|msg|agt|av|dec|iss)_[a-f0-9]{4,}\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:亿元|万元|千元|元|USD|CNY|RMB)")
_PROJ_OR_ORG_RE = re.compile(r"(?:[\u4e00-\u9fa5A-Za-z0-9]{2,16}(?:有限公司|集团|项目|工程|标段))")

# 81-03: 三套内置流程（明确必填材料与可省略岗位）
BUILTIN_TEMPLATES = {
    "tpl_report_drafting": {
        "id": "tpl_report_drafting",
        "name": "报告起草流程",
        "tier": "recommended",
        "builtin": True,
        "templateVersion": 1,
        "sourceStatus": "verified",
        "description": "主笔起草、核对校审、终稿交稿三步闭环。",
        "requiredMaterials": ["背景说明或原始数据留存版"],
        "optionalRoles": ["挑刺者（可省略，但建议保留核对员）"],
        "roles": [
            {"slot": "drafter", "roleName": "主笔", "required": True},
            {"slot": "checker", "roleName": "核对员", "required": True},
            {"slot": "finalizer", "roleName": "交稿汇总", "required": False},
        ],
        "tasks": [
            {"id": "t1", "slot": "drafter", "prompt": "依据 {{材料_原始数据}} 起草报告初稿", "inputSlots": ["材料_原始数据"], "deliverable": "报告初稿", "dependsOn": [], "budget": 2, "maxRounds": 2, "presetGates": []},
            {"id": "t2", "slot": "checker", "prompt": "对照 {{材料_原始数据}} 核对初稿数据、逻辑与出处", "inputSlots": ["材料_原始数据"], "deliverable": "核对意见", "dependsOn": ["t1"], "budget": 2, "maxRounds": 2, "presetGates": [{"question": "核对问题是否已全部确认？", "options": ["通过并交稿", "退回主笔修改"], "target": "t3"}]},
            {"id": "t3", "slot": "finalizer", "prompt": "整合修改并整理正式交付清单与终稿", "inputSlots": [], "deliverable": "正式报告终稿", "dependsOn": ["t2"], "budget": 1, "maxRounds": 1, "presetGates": []},
        ],
    },
    "tpl_amount_verification": {
        "id": "tpl_amount_verification",
        "name": "金额独立核对流程",
        "tier": "recommended",
        "builtin": True,
        "templateVersion": 1,
        "sourceStatus": "verified",
        "description": "共同只读摘录、双人隔离分别作答、分歧人工裁决。",
        "requiredMaterials": ["报价表或测算文件留存版（DOCX/XLSX/TXT）"],
        "optionalRoles": ["第三核对员（可省略，最少须 2 名不同成员）"],
        "roles": [
            {"slot": "checker_a", "roleName": "独立核对员 A", "required": True},
            {"slot": "checker_b", "roleName": "独立核对员 B", "required": True},
            {"slot": "summary", "roleName": "汇总人", "required": False},
        ],
        "tasks": [
            {"id": "c1", "slot": "checker_a", "prompt": "仅依据共同摘录 {{材料_报价表}} 独立提取关键金额与口径", "inputSlots": ["材料_报价表"], "deliverable": "独立核对表 A", "dependsOn": [], "budget": 1, "maxRounds": 1, "presetGates": []},
            {"id": "c2", "slot": "checker_b", "prompt": "仅依据共同摘录 {{材料_报价表}} 独立提取关键金额与口径", "inputSlots": ["材料_报价表"], "deliverable": "独立核对表 B", "dependsOn": [], "budget": 1, "maxRounds": 1, "presetGates": []},
            {"id": "sum", "slot": "summary", "prompt": "按人工裁决口径汇总最终金额核对表", "inputSlots": [], "deliverable": "汇总金额定稿", "dependsOn": ["c1", "c2"], "budget": 1, "maxRounds": 1, "presetGates": []},
        ],
        "verificationPreset": {"fields": ["总投资", "工程费", "税率"], "tasks": ["c1", "c2"]},
    },
    "tpl_remediation_recheck": {
        "id": "tpl_remediation_recheck",
        "name": "整改回查流程",
        "tier": "recommended",
        "builtin": True,
        "templateVersion": 1,
        "sourceStatus": "verified",
        "description": "按审计问题清单局部整改并逐项提供关闭证据复审。",
        "requiredMaterials": ["原审计问题清单", "基线留存文件版本"],
        "optionalRoles": ["汇总归档人（可省略，由复审人直接放行）"],
        "roles": [
            {"slot": "owner", "roleName": "整改责任人", "required": True},
            {"slot": "reviewer", "roleName": "独立复审人", "required": True},
        ],
        "tasks": [
            {"id": "r1", "slot": "owner", "prompt": "按 {{材料_问题清单}} 逐项修改 {{材料_基线文件}} 并给出新位置证据", "inputSlots": ["材料_问题清单", "材料_基线文件"], "deliverable": "整改新版与定位说明", "dependsOn": [], "budget": 2, "maxRounds": 2, "presetGates": []},
            {"id": "r2", "slot": "reviewer", "prompt": "逐条核对新版文件证据后决定放行或退回", "inputSlots": ["材料_问题清单"], "deliverable": "逐项复审结论", "dependsOn": ["r1"], "budget": 2, "maxRounds": 2, "presetGates": [{"question": "所有审计问题是否已有有效关闭证据？", "options": ["逐项通过放行", "退回补充证据"], "target": ""}]},
        ],
    },
}


def ensure_templates_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS process_templates (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'draft',
            template_version INTEGER NOT NULL DEFAULT 1,
            schema_version INTEGER NOT NULL DEFAULT 1,
            source_room_id TEXT NOT NULL DEFAULT '',
            source_status TEXT NOT NULL DEFAULT 'unverified',
            disabled INTEGER NOT NULL DEFAULT 0,
            body_json TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ptpl_tier ON process_templates(tier, disabled)")


# ==================== 81-02 清除项目数据与风险扫描 ====================
def scan_and_sanitize_template(body):
    """剥离原件、会话、答案、授权、路径、端点、密钥、运行标识，并标出疑似金额/人名/项目名。"""
    clean = copy.deepcopy(body if isinstance(body, dict) else {})
    # 强制移除任何禁带字段（原件、答案、授权、会话、路径、凭据、旧批准、手机意见、私有记忆）
    for forbidden in ("answers", "firstAnswers", "files", "fileBytes", "auth", "token", "tokens",
                      "credentials", "secrets", "roomId", "sourceRoomDirs", "messages", "history",
                      "approvals", "decisions", "workDecisions", "mobileFeedback", "feedback",
                      "privateMemory", "personalMemory", "fileAuthorizations", "dirAuthorizations"):
        clean.pop(forbidden, None)

    flagged = []
    redacted_count = 0

    def _scrub_str(s, loc):
        nonlocal redacted_count
        text = str(s or "")
        for pat, kind, repl in (
            (_CRED_RE, "credential", "{{已清除凭据}}"),
            (_ABS_PATH_RE, "abs_path", "{{路径占位}}"),
            (_ENDPOINT_RE, "endpoint", "{{端点占位}}"),
            (_RUNTIME_ID_RE, "runtime_id", "{{运行标识占位}}"),
        ):
            if pat.search(text):
                for m in pat.finditer(text):
                    flagged.append({"location": loc, "kind": kind, "matched": m.group(0)[:80], "autoRedacted": True})
                text = pat.sub(repl, text)
                redacted_count += 1
        # 自由文本疑似金额、项目/机构名：标出供预览替换成占位或删除后方可推荐
        for m in _AMOUNT_RE.finditer(text):
            flagged.append({"location": loc, "kind": "suspected_amount", "matched": m.group(0), "autoRedacted": False})
        for m in _PROJ_OR_ORG_RE.finditer(text):
            flagged.append({"location": loc, "kind": "suspected_project_or_org", "matched": m.group(0), "autoRedacted": False})
        return text

    for k in ("name", "description", "goal", "scope", "acceptance"):
        if k in clean and isinstance(clean[k], str):
            clean[k] = _scrub_str(clean[k], k)

    tasks_out = []
    for idx, t in enumerate(clean.get("tasks") or []):
        if not isinstance(t, dict):
            continue
        nt = {
            "id": _clean(t.get("id") or f"t{idx+1}", 40),
            "slot": _clean(t.get("slot") or t.get("role") or f"role_{idx+1}", 60),
            "prompt": _scrub_str(t.get("prompt") or "", f"tasks[{idx}].prompt"),
            "inputSlots": [_scrub_str(x, f"tasks[{idx}].inputSlots") for x in (t.get("inputSlots") or [])[:12]],
            "deliverable": _scrub_str(t.get("deliverable") or "", f"tasks[{idx}].deliverable"),
            "dependsOn": list(dict.fromkeys(str(d) for d in (t.get("dependsOn") or []) if isinstance(d, str))),
            "budget": max(1, min(int(t.get("budget") or 2), 50)),
            "maxRounds": max(1, min(int(t.get("maxRounds") or 2), 10)),
            "presetGates": [],
        }
        seen_gates = set()
        for g_idx, g in enumerate(t.get("presetGates") or t.get("nodes") or []):
            if not isinstance(g, dict):
                continue
            q = _scrub_str(g.get("question") or "", f"tasks[{idx}].presetGates[{g_idx}].question")
            opts = [_scrub_str(o, f"tasks[{idx}].presetGates[{g_idx}].options") for o in (g.get("options") or [])]
            tgt = _clean(g.get("target"), 40)
            gkey = (q, tuple(opts), tgt)
            if q and gkey not in seen_gates:
                seen_gates.add(gkey)
                nt["presetGates"].append({"question": q, "options": opts, "target": tgt})
        tasks_out.append(nt)
    clean["tasks"] = tasks_out

    roles_out = []
    for r in (clean.get("roles") or []):
        if isinstance(r, dict):
            roles_out.append({
                "slot": _clean(r.get("slot"), 60),
                "roleName": _clean(r.get("roleName") or r.get("slot"), 60),
                "required": bool(r.get("required", True)),
            })
    clean["roles"] = roles_out
    clean["requiredMaterials"] = [_scrub_str(x, "requiredMaterials") for x in (clean.get("requiredMaterials") or [])[:20]]
    clean["optionalRoles"] = [_clean(x, 120) for x in (clean.get("optionalRoles") or [])[:20]]

    # AC-31: 保留脱敏后的验收规则、必交清单结构与核查维度（不含旧批准、旧意见、私有记忆或文件授权）
    raw_rules = clean.get("acceptanceRules") if isinstance(clean.get("acceptanceRules"), dict) else {}
    if raw_rules:
        clean["acceptanceRules"] = {
            "requireExplicitApproval": bool(raw_rules.get("requireExplicitApproval", True)),
            "requireEvidenceCheck": bool(raw_rules.get("requireEvidenceCheck", True)),
            "checklistStructure": [
                {
                    "title": _scrub_str(it.get("title") or "", "acceptanceRules.checklistStructure"),
                    "required": bool(it.get("required", True)),
                }
                for it in (raw_rules.get("checklistStructure") or [])[:30]
                if isinstance(it, dict) and str(it.get("title") or "").strip()
            ],
            "reviewFields": [
                _scrub_str(f, "acceptanceRules.reviewFields")
                for f in (raw_rules.get("reviewFields") or [])[:40]
                if isinstance(f, str) and f.strip()
            ],
            "defaultBudgetDispatches": max(0, min(int(raw_rules.get("defaultBudgetDispatches") or 0), 200)),
        }

    unresolved_flags = [f for f in flagged if not f["autoRedacted"]]
    return {
        "sanitized": clean,
        "flaggedItems": flagged,
        "unresolvedFlags": unresolved_flags,
        "redactedCount": redacted_count,
        "readyToRecommend": len(unresolved_flags) == 0,
    }


def _verify_template_source(conn, source_room_id, *, source_batch_id="", source_decision_id="", source_version_id=""):
    """R09: 服务端独立核验模板来源空间、已验收决定与留存版本，绝不轻信客户端自报 recommended / verified。"""
    from agentchat_artifacts import decision_kind_from_check
    rid = _clean(source_room_id, 80)
    if not rid:
        return False, "缺少来源空间（sourceRoomId）", {}
    rm = conn.execute("SELECT id, COALESCE(archived, 0) FROM rooms WHERE id=?", (rid,)).fetchone()
    if not rm or int(rm[1] or 0) != 0:
        return False, "来源空间不存在或已归档失效", {}

    s_batch = _clean(source_batch_id, 80)
    s_dec = _clean(source_decision_id, 80)
    s_ver = _clean(source_version_id, 80)

    # 1) 若显式指定了验收决定，必须核实其属于来源空间且当前仍为有效批准（未被替代/退回）
    if s_dec:
        drow = conn.execute(
            "SELECT d.id, d.version_id, COALESCE(wc.check_json,'') "
            "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
            "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
            "WHERE d.id=? AND d.room_id=? "
            "AND COALESCE(m.human_origin,'authored')!='relay' "
            "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
            "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
            "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id)",
            (s_dec, rid),
        ).fetchone()
        if drow:
            if decision_kind_from_check(drow[2]) != "approve":
                return False, "指定的验收决定不是有效批准状态", {}
            if s_ver and drow[1] != s_ver:
                return False, "指定的验收决定与版本不匹配", {}
            s_ver = drow[1]
            return True, "", {"sourceRoomId": rid, "sourceBatchId": s_batch, "sourceDecisionId": s_dec, "sourceVersionId": s_ver}
        trow = conn.execute(
            "SELECT id FROM task_decisions WHERE id=? AND room_id=? AND answer!=''",
            (s_dec, rid),
        ).fetchone()
        if trow:
            return True, "", {"sourceRoomId": rid, "sourceBatchId": s_batch, "sourceDecisionId": s_dec, "sourceVersionId": s_ver}
        return False, "指定的验收决定不存在、不属于来源空间或已被替代失效", {}

    # 2) 若显式指定了版本，核实其属于来源空间且具备当前有效批准决定
    if s_ver:
        vrow = conn.execute(
            "SELECT d.id, COALESCE(wc.check_json,'') "
            "FROM work_versions v JOIN work_artifacts a ON a.id=v.artifact_id "
            "JOIN work_decisions d ON d.version_id=v.id AND d.room_id=a.room_id "
            "LEFT JOIN work_checks wc ON wc.decision_id=d.id "
            "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
            "WHERE v.id=? AND a.room_id=? "
            "AND COALESCE(m.human_origin,'authored')!='relay' "
            "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
            "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
            "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
            "ORDER BY d.created_at DESC LIMIT 1",
            (s_ver, rid),
        ).fetchone()
        if not vrow or decision_kind_from_check(vrow[1]) != "approve":
            return False, "指定的来源版本尚未获得当前有效批准决定", {}
        return True, "", {"sourceRoomId": rid, "sourceBatchId": s_batch, "sourceDecisionId": vrow[0], "sourceVersionId": s_ver}

    # 辅助：检索来源空间当前有效的显式人工批准决定（排除代传、被替代与未核记录）
    def _find_active_approval():
        rows = conn.execute(
            "SELECT d.id, d.version_id, COALESCE(wc.check_json,'') "
            "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
            "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
            "WHERE d.room_id=? "
            "AND COALESCE(m.human_origin,'authored')!='relay' "
            "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
            "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
            "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
            "ORDER BY d.created_at DESC, d.rowid DESC",
            (rid,),
        ).fetchall()
        for did, vid, chk in rows:
            if decision_kind_from_check(chk) == "approve":
                return did, vid
        return "", ""

    # 3) 若显式指定了批次，核实该批次属于来源空间、全部任务已完成且该空间具备当前有效人工批准决定（0 批准不可推荐）
    if s_batch:
        brow = conn.execute(
            "SELECT 1 FROM workflow_plans WHERE batch_id=? AND room_id=?",
            (s_batch, rid),
        ).fetchone()
        if not brow:
            return False, "指定的来源流程批次不存在于来源空间", {}
        stats = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN COALESCE(j.status,'')='completed' THEN 1 ELSE 0 END) "
            "FROM collaboration_assignments a LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "WHERE a.room_id=? AND a.batch_id=?",
            (rid, s_batch),
        ).fetchone()
        if not stats or int(stats[0] or 0) == 0 or int(stats[1] or 0) < int(stats[0] or 0):
            return False, "指定的来源流程批次尚未全部完成", {}
        appr_did, appr_vid = _find_active_approval()
        if not appr_did:
            return False, "指定的来源流程批次尚无当前有效的人工批准验收决定（批准数为 0），无法设为推荐模板", {}
        return True, "", {"sourceRoomId": rid, "sourceBatchId": s_batch, "sourceDecisionId": appr_did, "sourceVersionId": appr_vid}

    # 4) 仅提供 sourceRoomId 时，必须存在当前有效的显式人工批准决定（仅任务完成而无人工批准不得设为推荐）
    appr_did, appr_vid = _find_active_approval()
    if appr_did:
        return True, "", {"sourceRoomId": rid, "sourceBatchId": "", "sourceDecisionId": appr_did, "sourceVersionId": appr_vid}

    return False, "来源空间尚无已通过正式人工批准的验收决定，无法设为推荐模板", {}


def save_template_in_tx(store, body):
    name = _clean(body.get("name"), 120)
    if not name:
        raise ValueError("模板名称不能为空")
    tier = _clean(body.get("tier") or "draft", 32).lower()
    if tier not in ("draft", "recommended"):
        raise ValueError("模板分级须为 draft 或 recommended")

    scan = scan_and_sanitize_template(body)
    if tier == "recommended" and not scan["readyToRecommend"]:
        raise ValueError("模板自由文本仍含未替换的疑似金额、项目或机构名称，请先替换为占位符或删除后再设为推荐模板")

    now = _now_ms()
    tid = _clean(body.get("id"), 80)
    conn = store.conn

    # 读取已有记录的来源信息（便于草稿升级为推荐时沿用已登记来源）
    existing_row = None
    existing_prov = {}
    if tid and tid not in BUILTIN_TEMPLATES:
        existing_row = conn.execute(
            "SELECT template_version, source_room_id, body_json FROM process_templates WHERE id=?", (tid,)
        ).fetchone()
        if existing_row:
            try:
                existing_prov = json.loads(existing_row[2] or "{}").get("sourceProvenance") or {}
            except Exception:
                existing_prov = {}

    src_rid = _clean(body.get("sourceRoomId") or (existing_row[1] if existing_row else "") or existing_prov.get("sourceRoomId"), 80)
    src_bid = _clean(body.get("sourceBatchId") or existing_prov.get("sourceBatchId"), 80)
    src_did = _clean(body.get("sourceDecisionId") or existing_prov.get("sourceDecisionId"), 80)
    src_vid = _clean(body.get("sourceVersionId") or existing_prov.get("sourceVersionId"), 80)

    # R09: 服务端核验来源空间、验收决定与版本，绝不无来源直接授予 recommended / verified
    verified, verify_err, prov = _verify_template_source(
        conn, src_rid, source_batch_id=src_bid, source_decision_id=src_did, source_version_id=src_vid,
    )
    if tier == "recommended":
        if not (scan["sanitized"].get("tasks") or []):
            raise ValueError("空白模板不能设为推荐模板，请至少包含一项有效任务并关联已验收来源")
        if not verified:
            raise ValueError(f"无法授予推荐模板标识（{verify_err}）；请先关联已验收来源或以草稿 (draft) 保存")

    src_st = "verified" if verified else "unverified"
    body_to_store = dict(scan["sanitized"])
    if prov:
        body_to_store["sourceProvenance"] = prov

    if existing_row:
        new_ver = int(existing_row[0]) + 1
        conn.execute(
            "UPDATE process_templates SET name=?, tier=?, template_version=?, source_room_id=?, source_status=?, "
            "body_json=?, updated_at=? WHERE id=?",
            (name, tier, new_ver, src_rid, src_st, _jdump(body_to_store), now, tid),
        )
        return {
            "ok": True, "template": _get_template_by_id(conn, tid),
            "flaggedItems": scan["flaggedItems"], "unresolvedFlags": scan["unresolvedFlags"],
        }
    tid = "ptpl_" + secrets.token_hex(8)
    conn.execute(
        "INSERT INTO process_templates(id,name,tier,template_version,schema_version,source_room_id,"
        "source_status,disabled,body_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (tid, name, tier, 1, 2, src_rid, src_st, 0, _jdump(body_to_store), now, now),
    )
    return {
        "ok": True, "template": _get_template_by_id(conn, tid),
        "flaggedItems": scan["flaggedItems"], "unresolvedFlags": scan["unresolvedFlags"],
    }


def _get_template_by_id(conn, tid):
    if tid in BUILTIN_TEMPLATES:
        return copy.deepcopy(BUILTIN_TEMPLATES[tid])
    row = conn.execute(
        "SELECT id,name,tier,template_version,schema_version,source_room_id,source_status,disabled,body_json,created_at,updated_at "
        "FROM process_templates WHERE id=?", (tid,),
    ).fetchone()
    if not row:
        raise LookupError("流程模板不存在")
    body = json.loads(row[8] or "{}")
    tier = row[2]
    src_rid = row[5] or ""
    src_st = row[6] or "unverified"
    downgraded = False
    downgrade_reason = ""

    # R09: 推荐模板读取时实时复核来源有效性，来源失效/删除/验收被替代时自动降级为草稿
    if tier == "recommended":
        prov = body.get("sourceProvenance") or {}
        if src_st == "source_deleted" or not src_rid:
            tier = "draft"
            downgraded = True
            downgrade_reason = "原验证来源已删除或缺失，已自动降级为草稿"
            if src_st != "source_deleted":
                src_st = "source_invalid"
        else:
            ok, why, _ = _verify_template_source(
                conn, src_rid,
                source_batch_id=prov.get("sourceBatchId", ""),
                source_decision_id=prov.get("sourceDecisionId", ""),
                source_version_id=prov.get("sourceVersionId", ""),
            )
            if not ok:
                tier = "draft"
                src_st = "source_invalid"
                downgraded = True
                downgrade_reason = f"原验证来源已失效（{why}），已自动降级为草稿"

    return {
        **body,
        "id": row[0], "name": row[1], "tier": tier,
        "templateVersion": int(row[3]), "schemaVersion": int(row[4]),
        "sourceRoomId": src_rid,
        "sourceStatus": src_st, "disabled": bool(row[7]), "builtin": False,
        "citable": src_st not in ("source_deleted", "source_invalid"),
        "downgraded": downgraded,
        "downgradeReason": downgrade_reason,
        "createdAt": int(row[9]), "updatedAt": int(row[10]),
    }


def list_templates(store, *, include_disabled=False):
    out = [copy.deepcopy(v) for v in BUILTIN_TEMPLATES.values()]
    with store.lock:
        sql = "SELECT id FROM process_templates"
        if not include_disabled:
            sql += " WHERE disabled=0"
        sql += " ORDER BY updated_at DESC"
        for (tid,) in store.conn.execute(sql).fetchall():
            out.append(_get_template_by_id(store.conn, tid))
    return out


def upgrade_template_idempotent_in_tx(store, tid):
    """81-04 / 81-T2: 旧模板升级两次严格幂等，绝不增加重复预设门禁节点或任务槽位。"""
    conn = store.conn
    tpl = _get_template_by_id(conn, tid)
    if tpl.get("builtin"):
        return {"ok": True, "template": tpl, "upgraded": False, "gateCount": sum(len(t.get("presetGates") or []) for t in tpl["tasks"])}
    # 规范化去重所有 presetGates 和 dependsOn，写入 schema_version=2
    tasks = []
    for t in (tpl.get("tasks") or []):
        nt = dict(t)
        nt["dependsOn"] = list(dict.fromkeys(nt.get("dependsOn") or []))
        seen = set()
        dedup_gates = []
        for g in (nt.get("presetGates") or []):
            if not isinstance(g, dict):
                continue
            key = (g.get("question", ""), tuple(g.get("options") or []), g.get("target", ""))
            if key not in seen:
                seen.add(key)
                dedup_gates.append({"question": g.get("question", ""), "options": list(g.get("options") or []), "target": g.get("target", "")})
        nt["presetGates"] = dedup_gates
        nt["gatePolicy"] = "planned"
        tasks.append(nt)
    body_new = {k: v for k, v in tpl.items() if k not in ("id", "tier", "templateVersion", "schemaVersion", "sourceStatus", "disabled", "builtin", "citable", "createdAt", "updatedAt")}
    body_new["tasks"] = tasks
    now = _now_ms()
    conn.execute(
        "UPDATE process_templates SET schema_version=2, body_json=?, updated_at=? WHERE id=?",
        (_jdump(body_new), now, tid),
    )
    updated = _get_template_by_id(conn, tid)
    return {
        "ok": True, "template": updated, "upgraded": True,
        "gateCount": sum(len(t.get("presetGates") or []) for t in updated["tasks"]),
    }


def disable_or_mark_source_deleted_in_tx(store, tid, *, disable=None, source_deleted=False):
    """81-06: 停用模板不删除历史；删除来源保留最少审计标识并标不可引用。"""
    conn = store.conn
    if tid in BUILTIN_TEMPLATES:
        raise ValueError("内置模板不可停用或删除")
    _get_template_by_id(conn, tid)
    now = _now_ms()
    if disable is not None:
        conn.execute("UPDATE process_templates SET disabled=?, updated_at=? WHERE id=?", (1 if disable else 0, now, tid))
    if source_deleted:
        conn.execute(
            "UPDATE process_templates SET tier='draft', source_status='source_deleted', source_room_id='', updated_at=? WHERE id=?",
            (now, tid),
        )
    return {"ok": True, "template": _get_template_by_id(conn, tid)}


def apply_template_to_room_in_tx(store, rid, body):
    """81-04 / 81-T1: 套用模板到目标空间：映射角色与材料槽位，展示缺岗/权限/预估单数，仅保存草稿绝不自动派单。"""
    if not store.room(rid):
        raise LookupError("空间不存在")
    tid = _clean(body.get("templateId"), 80)
    tpl = _get_template_by_id(store.conn, tid)
    if tpl.get("disabled"):
        raise ValueError("该模板已停用，不可新套用（历史使用记录仍可读）")
    role_map = body.get("roleMap") if isinstance(body.get("roleMap"), dict) else {}
    material_map = body.get("materialMap") if isinstance(body.get("materialMap"), dict) else {}

    members = {m["id"]: m for m in store.members(rid)}
    missing_roles = []
    missing_materials = []
    permission_notes = []

    # 检查角色映射（绝不虚构成员，仅限当前空间真实未暂停成员）
    resolved_roles = {}
    for r in (tpl.get("roles") or []):
        slot = r["slot"]
        aid = _clean(role_map.get(slot), 80)
        if aid and aid in members:
            g = store.get_agent_guard(rid, aid)
            if g.get("paused"):
                missing_roles.append(f"{r['roleName']}（已选成员「{members[aid]['name']}」处于暂停状态）")
            else:
                resolved_roles[slot] = aid
                if not members[aid].get("cliAllowEdit") and members[aid].get("listenMode") == "headless_cli":
                    permission_notes.append(f"{members[aid]['name']} 当前仅具只读权限（未开启本地文件编辑）")
        elif r.get("required", True):
            missing_roles.append(f"{r['roleName']}（槽位 {slot} 缺岗）")

    # 检查材料槽位映射（严禁带入其他空间版本）
    resolved_materials = {}
    for t in (tpl.get("tasks") or []):
        for ms in (t.get("inputSlots") or []):
            if ms in resolved_materials:
                continue
            vid = _clean(material_map.get(ms), 80)
            if not vid:
                missing_materials.append(ms)
            else:
                ok_v = store.conn.execute(
                    "SELECT 1 FROM work_versions v JOIN work_artifacts a ON a.id=v.artifact_id "
                    "WHERE v.id=? AND a.room_id=?", (vid, rid),
                ).fetchone()
                if not ok_v:
                    missing_materials.append(f"{ms}（所选版本不属于当前空间）")
                else:
                    resolved_materials[ms] = vid

    # 构造新草稿（不含任何旧项目原文、密钥或旧空间授权！）
    draft_tasks = []
    for t in (tpl.get("tasks") or []):
        prompt = t["prompt"]
        in_vids = []
        for ms in (t.get("inputSlots") or []):
            vid = resolved_materials.get(ms, "")
            if vid:
                prompt = prompt.replace("{{" + ms + "}}", f"留存版本 {vid}")
                in_vids.append(vid)
        draft_tasks.append({
            "id": t["id"],
            "agentId": resolved_roles.get(t["slot"], ""),
            "slot": t["slot"],
            "prompt": prompt,
            "inputs": "、".join(in_vids),
            "inputVersionIds": in_vids,
            "deliverable": t.get("deliverable", ""),
            "dependsOn": list(t.get("dependsOn") or []),
            "budget": t.get("budget", 2),
            "maxRounds": t.get("maxRounds", 2),
            "nodes": list(t.get("presetGates") or []),
        })

    draft = {
        "goal": tpl.get("name", ""),
        "scope": tpl.get("description", ""),
        "acceptance": "按模板标准完成人工核对与验收",
        "templateSnapshot": {"id": tpl["id"], "version": tpl["templateVersion"], "tier": tpl["tier"]},
        "tasks": draft_tasks,
    }
    can_confirm = (len(missing_roles) == 0 and len(missing_materials) == 0 and all(t["agentId"] for t in draft_tasks))

    # AC-31: 计算模板差异与必须重新绑定的清单（绝不沿用旧批准、意见、私有记忆或文件授权）
    acc_rules = tpl.get("acceptanceRules") if isinstance(tpl.get("acceptanceRules"), dict) else {}
    target_budget = body.get("budgetLimit")
    tpl_budget = int(acc_rules.get("defaultBudgetDispatches") or 0)
    rebind_required = {
        "memberAuthorization": True,
        "originalMaterials": True,
        "budgetConfirmation": True,
        "personalMemory": True,
        "priorApprovalsStripped": True,
        "feedbackStripped": True,
        "fileAuthorizationsStripped": True,
    }
    template_diff = {
        "missingRoles": list(missing_roles),
        "missingMaterials": list(missing_materials),
        "budgetChanged": bool(target_budget is not None and tpl_budget and int(target_budget) != tpl_budget),
        "templateBudget": tpl_budget,
        "targetBudget": target_budget,
        "acceptanceRulesCarried": acc_rules,
        "strippedCategories": ["prior_approvals", "review_opinions", "private_memory", "file_authorizations", "raw_files"],
    }

    # 始终只保存草稿、绝不自动派单（确认后才执行）
    estimated_dispatches = sum(int(t.get("budget") or 1) for t in draft_tasks)
    return {
        "ok": True,
        "draftOnly": True,
        "dispatchedJobs": 0,
        "canConfirm": can_confirm,
        "missingRoles": missing_roles,
        "missingMaterials": missing_materials,
        "permissionNotes": permission_notes,
        "estimatedDispatches": estimated_dispatches,
        "templateSnapshot": draft["templateSnapshot"],
        "acceptanceRules": acc_rules,
        "rebindRequired": rebind_required,
        "templateDiff": template_diff,
        "draft": draft,
    }


def extract_acceptance_template_in_tx(store, rid, body):
    """AC-31: Extract reusable workflow steps & acceptance rules from an accepted project room.

    Carries ONLY sanitized steps, role slots, required checklist structure and review field names.
    Never carries old approvals, mobile/review opinions, private memory, raw files, or directory grants.
    """
    conn = store.conn
    if not store.room(rid):
        raise LookupError("来源空间不存在")
    ensure_templates_schema(conn)
    ok_src, err_src, verified = _verify_template_source(
        conn, rid,
        source_batch_id=body.get("sourceBatchId") or "",
        source_decision_id=body.get("sourceDecisionId") or "",
        source_version_id=body.get("sourceVersionId") or "",
    )
    if not ok_src:
        raise ValueError(f"来源空间尚未完成有效验收，无法抽取验收规则模板：{err_src}")

    name = _clean(body.get("name"), 120) or f"项目验收模板 · {time.strftime('%m%d-%H%M')}"
    desc = _clean(body.get("description"), 400) or "由已验收项目抽取的流程与验收规则模板（不含旧项目数据）"

    # Extract checklist structure (titles & required flags only — NEVER version_id / artifact_id)
    checklist_structure = [
        {"title": r[0], "required": bool(r[1])}
        for r in conn.execute(
            "SELECT title, required FROM work_delivery_items WHERE room_id=? ORDER BY created_at ASC",
            (rid,),
        ).fetchall()
    ]
    # Extract distinct review field names from evidence links (field names only — NEVER quotes/files/feedback)
    review_fields = []
    has_ev = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_review_events'"
    ).fetchone()
    if has_ev:
        for (raw_ev,) in conn.execute(
            "SELECT data FROM evidence_review_events WHERE room_id=? AND action IN ('confirm','supplement') "
            "ORDER BY seq DESC LIMIT 60",
            (rid,),
        ).fetchall():
            try:
                f = str(json.loads(raw_ev).get("field") or "").strip()
                if f and f not in review_fields:
                    review_fields.append(f)
            except Exception:
                pass

    # Extract role slots from current room members (roles only — NEVER member IDs, tokens or authorizations)
    roles = []
    seen_slots = set()
    for idx, m in enumerate(store.members(rid)):
        role_name = str(m.get("role") or f"岗位{idx+1}").strip()[:40]
        slot = f"role_{idx+1}"
        if slot not in seen_slots:
            seen_slots.add(slot)
            roles.append({"slot": slot, "roleName": role_name, "required": idx < 2})
    if not roles:
        roles = [
            {"slot": "drafter", "roleName": "主笔", "required": True},
            {"slot": "reviewer", "roleName": "独立复核", "required": True},
        ]

    # Extract sanitized tasks from latest workflow_plan if any, otherwise default two-step acceptance flow
    tasks = []
    plan_row = conn.execute(
        "SELECT batch_id FROM workflow_plans WHERE room_id=? ORDER BY rowid DESC LIMIT 1", (rid,)
    ).fetchone()
    if plan_row:
        try:
            plan = store.collaboration._workflow_plan(rid, plan_row[0]) or {}
            for idx, t in enumerate(plan.get("tasks") or []):
                slot = roles[idx % len(roles)]["slot"]
                tasks.append({
                    "id": _clean(t.get("id") or f"t{idx+1}", 40),
                    "slot": slot,
                    "prompt": _clean(t.get("prompt") or f"按验收规则完成第 {idx+1} 步交付", 400),
                    "inputSlots": ["材料_原始依据"],
                    "deliverable": _clean(t.get("deliverable") or "阶段成果", 120),
                    "dependsOn": list(t.get("dependsOn") or []),
                    "budget": max(1, min(int(t.get("budget") or 2), 20)),
                    "maxRounds": max(1, min(int(t.get("maxRounds") or 2), 5)),
                    "presetGates": [],
                })
        except Exception:
            tasks = []
    if not tasks:
        tasks = [
            {
                "id": "t1", "slot": roles[0]["slot"],
                "prompt": "依据 {{材料_原始依据}} 完成初稿与依据登记",
                "inputSlots": ["材料_原始依据"],
                "deliverable": checklist_structure[0]["title"] if checklist_structure else "主交付成果",
                "dependsOn": [], "budget": 2, "maxRounds": 2, "presetGates": [],
            },
            {
                "id": "t2", "slot": roles[-1]["slot"],
                "prompt": "按验收规则核对 {{材料_原始依据}} 与交付成果，列出分歧交人工拍板",
                "inputSlots": ["材料_原始依据"],
                "deliverable": "独立复核意见",
                "dependsOn": ["t1"], "budget": 2, "maxRounds": 2,
                "presetGates": [{"question": "所有必交项与依据复核是否均已人工确认？", "options": ["确认放行", "退回整改"], "target": ""}],
            },
        ]

    # Budget baseline (if configured)
    budget_row = conn.execute(
        "SELECT max_dispatches FROM room_budget_pools WHERE room_id=?", (rid,)
    ).fetchone() if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_budget_pools'"
    ).fetchone() else None
    default_budget = int(budget_row[0]) if budget_row else sum(t["budget"] for t in tasks)

    raw_body = {
        "name": name,
        "description": desc,
        "roles": roles,
        "tasks": tasks,
        "requiredMaterials": ["材料_原始依据"],
        "acceptanceRules": {
            "requireExplicitApproval": True,
            "requireEvidenceCheck": True,
            "checklistStructure": checklist_structure,
            "reviewFields": review_fields,
            "defaultBudgetDispatches": default_budget,
        },
        # Explicitly exclude any project runtime artifacts/approvals/opinions/memory
    }
    scan = scan_and_sanitize_template(raw_body)
    sanitized = scan["sanitized"]
    tier = "recommended" if scan["readyToRecommend"] and body.get("tier") == "recommended" else "draft"
    tid = "tpl_" + secrets.token_hex(8)
    now = _now_ms()
    conn.execute(
        "INSERT INTO process_templates(id,name,tier,template_version,schema_version,source_room_id,"
        "source_status,disabled,body_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (tid, sanitized["name"], tier, 1, 2, rid, "verified", 0, _jdump(sanitized), now, now),
    )
    tpl = _get_template_by_id(conn, tid)
    return {
        "ok": True,
        "template": tpl,
        "scan": scan,
        "verifiedSource": verified,
        "stripped": ["prior_approvals", "mobile_feedback", "private_memory", "raw_files", "directory_authorizations"],
    }


# ==================== 81-05 项目交接 & 81-06 暂停再开 ====================
def build_project_handoff(store, server, rid, *, incoming_agent_id=""):
    """81-05: 生成项目接续简报，每项带可跳转依据引用，区分已验收/待核实/历史版本，新成员仅见获准范围。"""
    from agentchat_remediation import get_cost_quota_breakdown, list_issues
    with store.lock:
        room = store.room(rid)
        if not room:
            raise LookupError("空间不存在")
        c = store.conn
        decisions = [
            {
                "decisionId": r[0], "jobId": r[1], "question": r[2], "answer": r[3],
                "messageId": r[4], "seq": r[5], "versionId": r[6], "actor": r[7],
                "sourceRef": {"type": "message", "roomId": rid, "messageId": r[4], "seq": r[5]},
            }
            for r in c.execute(
                "SELECT id,job_id,question,answer,answer_id,answer_seq,COALESCE(version_id,''),COALESCE(actor,'我') "
                "FROM task_decisions WHERE room_id=? AND answer!='' ORDER BY answer_seq DESC LIMIT 50",
                (rid,),
            ).fetchall()
        ]
        members = store.members(rid)
        incoming = next((m for m in members if m["id"] == incoming_agent_id), None) if incoming_agent_id else None
        permitted_scope = {
            "roomId": rid,
            "roomName": room["name"],
            "agentId": incoming["id"] if incoming else "",
            "listenMode": incoming["listenMode"] if incoming else "",
            "canEdit": bool(incoming.get("cliAllowEdit")) if incoming else False,
            "canExec": bool(incoming.get("cliAllowExec")) if incoming else False,
            "dirsCount": len(store.dirs(rid)),
        }

    cat = store.artifacts.list(rid)
    from agentchat_artifacts import decision_kind_from_check
    accepted_arts, pending_arts, historical_arts = [], [], []
    for a in (cat.get("artifacts") or []):
        for idx, v in enumerate(a.get("versions") or []):
            is_acc = any(
                (not d.get("superseded"))
                and (not d.get("requiresConfirmation"))
                and decision_kind_from_check(d.get("decisionKind") or d.get("working")) == "approve"
                for d in (v.get("decisions") or [])
            )
            entry = {
                "artifactId": a["id"], "path": a["path"], "versionId": v["id"],
                "sha256": v["sha256"], "workingState": (v.get("working") or {}).get("state", ""),
                "sourceRef": {"type": "artifact_version", "roomId": rid, "versionId": v["id"]},
            }
            if is_acc:
                accepted_arts.append(entry)
            elif idx == 0:
                pending_arts.append(entry)
            else:
                historical_arts.append(entry)

    open_issues = [i for i in list_issues(store, rid) if i["status"] != "closed"]
    quota = get_cost_quota_breakdown(store, server, rid)

    return {
        "roomId": rid,
        "roomName": room["name"],
        "generatedAt": _now_ms(),
        "confirmedDecisions": decisions,
        "artifacts": {
            "accepted": accepted_arts,
            "needsVerification": pending_arts,
            "historical": historical_arts,
        },
        "openIssues": open_issues,
        "remainingQuota": quota,
        "incomingPermissions": permitted_scope,
    }


def resume_project_check(store, rid, *, batch_id=""):
    """81-06 / 81-T3: 暂停再开前重查来源、成员、工作文件与最近回执；精准定位变化并建议只续做未完项。"""
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        c = store.conn
        if not batch_id:
            row_b = c.execute(
                "SELECT batch_id FROM workflow_plans WHERE room_id=? ORDER BY rowid DESC LIMIT 1", (rid,)
            ).fetchone()
            batch_id = row_b[0] if row_b else ""
        if not batch_id:
            return {
                "roomId": rid, "batchId": "", "changedFiles": [], "departedMembers": [],
                "mustReselectMaterials": False, "mustReselectMembers": False,
                "continueTasks": [], "skipAcceptedTasks": [],
            }
        plan = store.collaboration._workflow_plan(rid, batch_id)
        cur_members = {m["id"]: m for m in store.members(rid)}
        rows = c.execute(
            "SELECT a.item_id, a.agent_id, a.job_id, COALESCE(j.status,'waiting'), COALESCE(j.result_msg_id,'') "
            "FROM collaboration_assignments a LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "WHERE a.room_id=? AND a.batch_id=? ORDER BY a.rowid",
            (rid, batch_id),
        ).fetchall()

    plan_tasks = {t["id"]: t for t in (plan.get("tasks") or [])}
    team_snap = {m["id"]: m for m in (plan.get("team") or [])}

    changed_files = []
    departed_members = []
    continue_tasks = []
    skip_accepted_tasks = []

    for item_id, aid, jid, status, result_mid in rows:
        t = plan_tasks.get(item_id, {})
        # 检查工作文件 / 输入版本是否换版或不可读
        item_file_changed = False
        for vid in (t.get("inputVersionIds") or []):
            ws_st = store.artifacts.working_status(rid, vid)
            if ws_st.get("state") in ("changed", "unreadable"):
                item_file_changed = True
                changed_files.append({
                    "itemId": item_id, "versionId": vid,
                    "state": ws_st["state"], "label": ws_st["label"],
                })
        # 检查成员是否退出、移除或暂停
        member_gone = aid not in cur_members
        member_paused = (not member_gone) and store.get_agent_guard(rid, aid).get("paused")
        if member_gone or member_paused:
            departed_members.append({
                "itemId": item_id, "agentId": aid,
                "name": (team_snap.get(aid) or {}).get("name", aid),
                "reason": "成员已退出空间" if member_gone else "成员已暂停",
            })

        is_completed = (status == "completed" and bool(result_mid))
        if is_completed and not item_file_changed:
            skip_accepted_tasks.append({
                "itemId": item_id, "jobId": jid, "resultMsgId": result_mid,
                "note": "已完成且输入文件未变，恢复后不重新执行",
            })
        else:
            continue_tasks.append({
                "itemId": item_id, "agentId": aid, "jobId": jid, "status": status,
                "needsMaterialReselect": item_file_changed,
                "needsMemberReselect": bool(member_gone or member_paused),
            })

    return {
        "roomId": rid,
        "batchId": batch_id,
        "changedFiles": changed_files,
        "departedMembers": departed_members,
        "mustReselectMaterials": len(changed_files) > 0,
        "mustReselectMembers": len(departed_members) > 0,
        "continueTasks": continue_tasks,
        "skipAcceptedTasks": skip_accepted_tasks,
    }

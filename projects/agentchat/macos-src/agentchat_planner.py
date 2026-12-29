# -*- coding: utf-8 -*-
"""2.7.0.0 项目经理与可确认计划（任务简报、推荐团队、计划预览、途中变更与撤回）。"""
import hashlib
import json
from pathlib import Path
import re
import time

from agentchat_matrix import workflow_options
from agentchat_verification import validate_check


def _now_ms():
    return int(time.time() * 1000)


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clean_text(val, limit=4000):
    return str(val or "").strip()[:limit]


def ensure_planner_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS plan_briefs (
            room_id TEXT PRIMARY KEY,
            raw_instruction TEXT NOT NULL DEFAULT '',
            brief_json TEXT NOT NULL DEFAULT '{}',
            history_json TEXT NOT NULL DEFAULT '[]',
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS plan_holds (
            batch_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'awaiting_reconfirm',
            reason TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (batch_id, item_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS plan_change_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            action TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)


# ==================== 70-01 任务简报 ====================
def get_brief(store, rid):
    with store.lock:
        if not store.room(rid):
            raise ValueError("空间不存在")
        row = store.conn.execute(
            "SELECT raw_instruction, brief_json, history_json, updated_at FROM plan_briefs WHERE room_id=?",
            (rid,),
        ).fetchone()
    if not row:
        return None
    return {
        "roomId": rid,
        "rawInstruction": row[0],
        "brief": json.loads(row[1] or "{}"),
        "revisions": json.loads(row[2] or "[]"),
        "updatedAt": row[3],
    }


def save_brief_in_tx(store, rid, body):
    """整理任务简报：保留用户原话与修改记录，只追问阻断执行的缺失信息。"""
    if not store.room(rid):
        raise LookupError("空间不存在")
    conn = store.conn
    existing = conn.execute(
        "SELECT raw_instruction, brief_json, history_json FROM plan_briefs WHERE room_id=?",
        (rid,),
    ).fetchone()
    raw_in = _clean_text(body.get("instruction") or body.get("rawInstruction") or (existing[0] if existing else ""), 8000)
    # 首次原话永久保留；若已有原话则不覆写原始记录，仅将新修改追加到 history
    original_raw = existing[0] if (existing and existing[0]) else raw_in
    history = json.loads(existing[2] or "[]") if existing else []

    goal = _clean_text(body.get("goal") or raw_in[:200], 2000)
    scope = _clean_text(body.get("scope"), 2000)
    acceptance = _clean_text(body.get("acceptance"), 2000)
    deliverables = [
        _clean_text(x, 200) for x in (body.get("deliverables") or [])
        if _clean_text(x, 200)
    ][:20]
    input_versions = []
    invalid_versions = []
    for vid in (body.get("inputVersions") or [])[:30]:
        vs = str(vid or "").strip()
        if not vs:
            continue
        row_v = conn.execute(
            "SELECT v.id, a.rel_path, v.digest FROM work_versions v "
            "JOIN work_artifacts a ON a.id=v.artifact_id WHERE v.id=? AND a.room_id=?",
            (vs, rid),
        ).fetchone()
        if row_v:
            input_versions.append({"versionId": row_v[0], "path": row_v[1], "sha256": row_v[2]})
        else:
            invalid_versions.append(vs)

    # 70-01: 只追问真正阻断执行的缺失信息
    blocking_questions = []
    if not goal:
        blocking_questions.append({"field": "goal", "question": "请补充本次任务的核心目标，否则无法形成可执行计划。"})
    if invalid_versions:
        blocking_questions.append({
            "field": "inputVersions",
            "question": f"以下输入版本不属于当前空间或已失效：{', '.join(invalid_versions)}，请重新选择留存版本。",
        })
    needs_file = any(kw in raw_in for kw in ("核对", "审稿", "合同", "报价", "Word", "Excel", "表", "文档"))
    if needs_file and not input_versions and not store.dirs(rid):
        blocking_questions.append({
            "field": "inputVersions",
            "question": "当前任务涉及文件核对/修改，但空间尚未登记留存版本或工作目录，请先指定材料来源。",
        })

    brief = {
        "rawInstruction": original_raw,
        "latestInstruction": raw_in,
        "goal": goal,
        "scope": scope,
        "inputVersions": input_versions,
        "deliverables": deliverables,
        "acceptance": acceptance,
        "blockingQuestions": blocking_questions,
        "ready": len(blocking_questions) == 0,
    }
    now = _now_ms()
    history.append({
        "at": now,
        "instruction": raw_in,
        "goal": goal,
        "note": _clean_text(body.get("editNote") or ("初始简报" if not existing else "修订简报"), 200),
    })
    history = history[-30:]
    conn.execute(
        "INSERT OR REPLACE INTO plan_briefs(room_id, raw_instruction, brief_json, history_json, updated_at) "
        "VALUES(?,?,?,?,?)",
        (rid, original_raw, _jdump(brief), _jdump(history), now),
    )
    return {
        "roomId": rid,
        "rawInstruction": original_raw,
        "brief": brief,
        "revisions": history,
        "updatedAt": now,
    }


# ==================== 70-02 推荐团队 ====================
def recommend_team(store, rid, body=None):
    """根据真实成员能力、接入方式、暂停状态、权限与负载推荐团队；绝不虚构成员，绝不静默切换供应方。"""
    body = body or {}
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        members = store.members(rid)
        active_loads = {
            row[0]: int(row[1])
            for row in store.conn.execute(
                "SELECT agent_id, COUNT(*) FROM dispatch_jobs "
                "WHERE room_id=? AND status IN ('pending','active','sent_unknown') GROUP BY agent_id",
                (rid,),
            ).fetchall()
        }
        guards = {m["id"]: store.get_agent_guard(rid, m["id"]) for m in members}

    mode = str(body.get("mode") or "").strip().lower()
    instruction = str(body.get("instruction") or body.get("goal") or "").strip()
    if not mode:
        if any(k in instruction for k in ("双人核对", "独立核对", "交叉复核", "两人核对", "复审")):
            mode = "verify"
        elif any(k in instruction for k in ("改写", "润色", "翻译", "总结", "摘要", "整理")):
            mode = "rewrite"
        else:
            mode = "standard"

    require_edit = bool(body.get("requireEdit")) or any(k in instruction for k in ("改文件", "修改代码", "写入文件"))
    requested_provider = str(body.get("provider") or "").strip().lower()

    scored = []
    skipped = []
    for m in members:
        aid = m["id"]
        g = guards.get(aid) or {}
        paused = bool(g.get("paused"))
        lm = m.get("listenMode") or "unconfirmed"
        load = active_loads.get(aid, 0)
        can_edit = bool(m.get("cliAllowEdit"))
        can_exec = bool(m.get("cliAllowExec"))
        client = (m.get("clientType") or "").strip().lower()
        model = (m.get("model") or "").strip()
        relay_cost = "需人工复制代传并贴回正文" if lm == "window_push" else ("自动接单（无人工代传成本）" if lm in ("headless_cli", "long_poll") else "尚未配置接入模式")

        reasons = []
        block_reasons = []
        if paused:
            block_reasons.append("已暂停")
        if lm == "unconfirmed":
            block_reasons.append("未配置接入模式")
        if require_edit and lm == "headless_cli" and not can_edit:
            block_reasons.append("未开启本地文件编辑权限")
        # 70-02: 指定供应方/模型不可用时严禁静默切换到未授权供应方
        if requested_provider and client and client != requested_provider:
            block_reasons.append(f"供应方为 {client}，与指定的 {requested_provider} 不一致（禁止静默切换供应方）")

        if block_reasons:
            skipped.append({
                "agentId": aid, "name": m["name"], "role": m.get("role") or "",
                "listenMode": lm, "paused": paused, "load": load,
                "reason": "；".join(block_reasons),
            })
            continue

        score = 100
        if lm == "headless_cli":
            score += 20
            reasons.append("本机自动接单")
        elif lm == "long_poll":
            score += 15
            reasons.append("在线轮询自动接单")
        else:
            score -= 10
            reasons.append("窗口代传（需人工配合）")
        score -= load * 12
        reasons.append(f"当前负载 {load} 单")
        if can_edit:
            reasons.append("具文件编辑权限")
        if m.get("role"):
            reasons.append(f"角色：{m['role']}")

        scored.append({
            "score": score,
            "agentId": aid,
            "name": m["name"],
            "role": m.get("role") or "",
            "listenMode": lm,
            "clientType": client,
            "model": model,
            "load": load,
            "canEdit": can_edit,
            "canExec": can_exec,
            "manualRelayCost": relay_cost,
            "reason": "，".join(reasons),
        })

    scored.sort(key=lambda x: (-x["score"], x["load"], x["name"]))

    recommended = []
    missing_roles = []
    if mode in ("rewrite", "simple"):
        # 70-T1: 简单改写只推荐 1 人，不铺张派单
        if scored:
            top = dict(scored[0])
            top["slot"] = "主执行"
            top["alternatives"] = [{"agentId": c["agentId"], "name": c["name"], "reason": c["reason"]} for c in scored[1:3]]
            recommended.append(top)
        else:
            missing_roles.append("主执行（当前无可用未暂停成员）")
    elif mode in ("verify", "dual_check"):
        # 70-T1: 双人核对绝不能由同一成员兼任
        if len(scored) >= 2:
            s1, s2 = dict(scored[0]), dict(scored[1])
            s1["slot"] = "独立核对 A"
            s1["alternatives"] = [{"agentId": c["agentId"], "name": c["name"]} for c in scored[2:4]]
            s2["slot"] = "独立核对 B（与 A 隔离）"
            s2["alternatives"] = [{"agentId": c["agentId"], "name": c["name"]} for c in scored[2:4]]
            recommended.extend([s1, s2])
        elif len(scored) == 1:
            s1 = dict(scored[0])
            s1["slot"] = "独立核对 A"
            s1["alternatives"] = []
            recommended.append(s1)
            missing_roles.append("独立核对 B（双人核对不能由同一成员兼任，当前仅 1 名可用成员）")
        else:
            missing_roles.extend(["独立核对 A", "独立核对 B（当前无可用未暂停成员）"])
    else:
        desired = ["主笔/执行", "核对/审核"]
        for idx, slot_name in enumerate(desired):
            if idx < len(scored):
                item = dict(scored[idx])
                item["slot"] = slot_name
                item["alternatives"] = [{"agentId": c["agentId"], "name": c["name"]} for c in scored[len(desired):len(desired)+2]]
                recommended.append(item)
            else:
                missing_roles.append(f"{slot_name}（可用成员不足）")

    can_execute = len(missing_roles) == 0 and len(recommended) > 0
    return {
        "roomId": rid,
        "mode": mode,
        "canExecute": can_execute,
        "draftOnly": not can_execute,
        "allowManualOverride": True,
        "noSilentProviderSwitch": True,
        "recommended": recommended,
        "missingRoles": missing_roles,
        "skippedMembers": skipped,
        "notice": (
            "无足够可用岗位，已保留为草稿状态（严禁虚构成员），请先恢复/邀请成员或改由手工分派。"
            if not can_execute else "可直接使用推荐团队或手工改派任一任务负责人。"
        ),
    }


# ==================== 70-03 / 70-04 / 70-05 扩展校验与只读预览 ====================
def _validate_output_target(store, rid, dir_id, output_file):
    """校验计划中可选的目录与输出文件边界，严禁越权目录或路径穿越。"""
    out_s = str(output_file or "").strip()
    did_s = str(dir_id or "").strip()
    if not out_s and not did_s:
        return None, ""
    dirs = store.dirs(rid)
    dir_map = {d["id"]: d for d in dirs}
    if did_s and did_s not in dir_map:
        return "unauthorized_dir", f"映射目录 {did_s} 不属于当前空间授权目录"
    if out_s:
        # 拒绝绝对路径、盘符、UNC 与 .. 穿越
        if re.match(r"^[A-Za-z]:", out_s) or out_s.startswith(("/", "\\")) or ".." in Path(out_s.replace("\\", "/")).parts:
            return "unauthorized_path", f"输出路径「{out_s}」越权或包含非法上级目录穿越，仅允许空间授权目录内相对路径"
        if not dirs:
            return "unauthorized_dir", f"当前空间未授权任何工作目录，无法指定输出文件「{out_s}」"
        target_dir = dir_map[did_s] if did_s else dirs[0]
        try:
            root = Path(target_dir["path"]).resolve(strict=True)
            cand = root.joinpath(*Path(out_s.replace("\\", "/")).parts).resolve(strict=False)
            if not cand.is_relative_to(root):
                return "unauthorized_path", f"输出路径「{out_s}」超出空间授权目录范围"
        except OSError:
            return "unauthorized_dir", f"空间授权目录不可访问"
    return None, ""


def _ancestor_sets(tasks_map):
    """Compute transitive dependency ancestors for every task (assuming acyclic)."""
    anc = {}
    def get_anc(tid, seen=None):
        if tid in anc:
            return anc[tid]
        seen = seen or set()
        res = set()
        for d in tasks_map.get(tid, {}).get("dependsOn") or []:
            if d in tasks_map and d not in seen:
                res.add(d)
                res |= get_anc(d, seen | {tid})
        anc[tid] = res
        return res
    for tid in tasks_map:
        get_anc(tid)
    return anc


def validate_plan_detailed(store, rid, plan, members, *, check_runtime=False):
    """返回 (normalized_plan_or_None, issues_list)。每条错误带精确修正位置 location。"""
    issues = []
    if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
        issues.append({"location": "draft", "taskId": "", "code": "invalid_format", "message": "派单草稿格式无效"})
        return None, issues

    raw_tasks = plan["tasks"]
    if len(raw_tasks) < 1 or len(raw_tasks) > 24:
        issues.append({
            "location": "tasks", "taskId": "", "code": "task_count_limit",
            "message": f"任务数量须为 1 至 24 项（当前 {len(raw_tasks)} 项）",
        })

    tasks_map = {}
    for idx, item in enumerate(raw_tasks):
        loc_base = f"tasks[{idx}]"
        if not isinstance(item, dict):
            issues.append({"location": loc_base, "taskId": "", "code": "invalid_task", "message": "任务项格式无效"})
            continue
        ident = _clean_text(item.get("id"), 40)
        aid = _clean_text(item.get("agentId"), 80)
        prompt = _clean_text(item.get("prompt"), 16000)
        deps = item.get("dependsOn", [])
        if not ident:
            issues.append({"location": f"{loc_base}.id", "taskId": "", "code": "empty_id", "message": "任务编号不能为空"})
        elif ident in tasks_map:
            issues.append({"location": f"{loc_base}.id", "taskId": ident, "code": "duplicate_id", "message": f"任务编号「{ident}」重复"})
        if not aid or aid not in members:
            issues.append({"location": f"{loc_base}.agentId", "taskId": ident, "code": "unknown_member", "message": f"成员「{aid or '空'}」不属于当前空间，禁止虚构或伪造成员"})
        if not prompt:
            issues.append({"location": f"{loc_base}.prompt", "taskId": ident, "code": "empty_prompt", "message": f"任务「{ident or loc_base}」的 Prompt 不能为空"})
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            issues.append({"location": f"{loc_base}.dependsOn", "taskId": ident, "code": "invalid_deps", "message": "前置依赖须为任务编号字符串数组"})
            deps = []

        # 独立审计与门禁校验（保留 workflow_options 规则，禁止自审）
        wf_opts = {}
        if aid in members:
            try:
                wf_opts = workflow_options({**item, "agentId": aid}, members)
            except Exception as exc:
                issues.append({
                    "location": f"{loc_base}.auditorId", "taskId": ident,
                    "code": "invalid_review_option", "message": str(exc),
                })

        # 70-03/70-04: 可选输出目录/文件边界校验
        dir_id = _clean_text(item.get("dirId"), 80)
        out_file = _clean_text(item.get("outputFile"), 260)
        path_code, path_msg = _validate_output_target(store, rid, dir_id, out_file)
        if path_code:
            issues.append({"location": f"{loc_base}.outputFile", "taskId": ident, "code": path_code, "message": path_msg})

        # 可选输入版本校验（必须属于当前空间）
        in_vids = []
        raw_in_vids = item.get("inputVersionIds") or []
        if isinstance(raw_in_vids, list):
            for vid in raw_in_vids[:20]:
                vs = str(vid or "").strip()
                if not vs:
                    continue
                exists_v = store.conn.execute(
                    "SELECT 1 FROM work_versions v JOIN work_artifacts a ON a.id=v.artifact_id "
                    "WHERE v.id=? AND a.room_id=?", (vs, rid),
                ).fetchone()
                if not exists_v:
                    issues.append({
                        "location": f"{loc_base}.inputVersionIds", "taskId": ident,
                        "code": "invalid_input_version", "message": f"输入留存版本「{vs}」不存在或不属于本空间",
                    })
                else:
                    in_vids.append(vs)

        if check_runtime and aid in members:
            g = store.get_agent_guard(rid, aid)
            if g.get("paused"):
                issues.append({
                    "location": f"{loc_base}.agentId", "taskId": ident,
                    "code": "member_paused", "message": f"成员「{members[aid]['name']}」已暂停，不能派单",
                })
            if members[aid].get("listenMode") == "unconfirmed":
                issues.append({
                    "location": f"{loc_base}.agentId", "taskId": ident,
                    "code": "member_unconfirmed", "message": f"成员「{members[aid]['name']}」尚未配置接入模式",
                })
            aud = wf_opts.get("auditorId")
            if aud and aud in members:
                ga = store.get_agent_guard(rid, aud)
                if ga.get("paused"):
                    issues.append({
                        "location": f"{loc_base}.auditorId", "taskId": ident,
                        "code": "auditor_paused", "message": f"审核成员「{members[aud]['name']}」已暂停",
                    })
                if members[aud].get("listenMode") == "unconfirmed":
                    issues.append({
                        "location": f"{loc_base}.auditorId", "taskId": ident,
                        "code": "auditor_unconfirmed", "message": f"审核成员「{members[aud]['name']}」尚未配置接入模式",
                    })

        if ident and ident not in tasks_map:
            t_norm = {
                "id": ident, "agentId": aid, "prompt": prompt,
                "inputs": _clean_text(item.get("inputs"), 2000),
                "deliverable": _clean_text(item.get("deliverable"), 2000),
                "dependsOn": list(dict.fromkeys(deps)),
                **wf_opts,
            }
            if dir_id:
                t_norm["dirId"] = dir_id
            if out_file:
                t_norm["outputFile"] = out_file
            if in_vids:
                t_norm["inputVersionIds"] = in_vids
            if item.get("requiresHumanDecision"):
                t_norm["requiresHumanDecision"] = True
            tasks_map[ident] = t_norm

    # 依赖存在性与循环检测（给出具体位置）
    for tid, t in tasks_map.items():
        for dep in t["dependsOn"]:
            if dep == tid:
                issues.append({"location": f"tasks[{tid}].dependsOn", "taskId": tid, "code": "self_cycle", "message": f"任务「{tid}」不能依赖自身"})
            elif dep not in tasks_map:
                issues.append({"location": f"tasks[{tid}].dependsOn", "taskId": tid, "code": "missing_dep", "message": f"任务「{tid}」引用了不存在的前置任务「{dep}」"})

    if not any(i["code"] in ("missing_dep", "self_cycle") for i in issues):
        rem = {tid: set(t["dependsOn"]) for tid, t in tasks_map.items()}
        while rem:
            ready = {tid for tid, refs in rem.items() if not refs}
            if not ready:
                cyc = sorted(rem.keys())
                issues.append({
                    "location": f"tasks[{cyc[0]}].dependsOn", "taskId": cyc[0],
                    "code": "cyclic_dependency",
                    "message": f"任务依赖形成循环（涉及：{' → '.join(cyc)}）",
                })
                break
            rem = {tid: refs - ready for tid, refs in rem.items() if tid not in ready}

    # 独立核对校验
    ver_norm = None
    if plan.get("verification"):
        try:
            ver_norm = validate_check(plan["verification"], tasks_map)
        except Exception as exc:
            issues.append({"location": "verification", "taskId": "", "code": "invalid_verification", "message": str(exc)})

    if issues:
        return None, issues

    norm = {
        "goal": _clean_text(plan.get("goal"), 4000),
        "scope": _clean_text(plan.get("scope"), 4000),
        "acceptance": _clean_text(plan.get("acceptance"), 4000),
        "tasks": list(tasks_map.values()),
    }
    if ver_norm:
        norm["verification"] = ver_norm
    if plan.get("maxDispatchCap") is not None:
        try:
            cap = int(plan["maxDispatchCap"])
            if 1 <= cap <= 200:
                norm["maxDispatchCap"] = cap
        except (TypeError, ValueError):
            pass
    return norm, []


def preview_plan(store, rid, draft):
    """70-04 / 70-05: 严格只读的计划预览，重算串并行波次、冲突检测、预算上限与具体修正位置。"""
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        members = {m["id"]: m for m in store.members(rid)}
        norm, issues = validate_plan_detailed(store, rid, draft, members, check_runtime=True)
        # 计算拓扑波次（串并行执行顺序）与同文件写冲突
        stages = []
        write_conflicts = []
        task_views = []
        if norm:
            tmap = {t["id"]: t for t in norm["tasks"]}
            rem = {tid: set(t["dependsOn"]) for tid, t in tmap.items()}
            wave_idx = 0
            stage_of = {}
            while rem:
                ready = sorted(tid for tid, refs in rem.items() if not refs)
                if not ready:
                    break
                wave_idx += 1
                stages.append({"stage": wave_idx, "parallel": len(ready) > 1, "taskIds": ready})
                for tid in ready:
                    stage_of[tid] = wave_idx
                rem = {tid: refs - set(ready) for tid, refs in rem.items() if tid not in ready}

            # 70-04: 多人并发写同一工作文件检测 -> 要求拆副本或改串行
            anc = _ancestor_sets(tmap)
            by_file = {}
            for t in norm["tasks"]:
                of = (t.get("outputFile") or "").strip().replace("\\", "/").casefold()
                if of:
                    by_file.setdefault((t.get("dirId") or "", of, t["outputFile"]), []).append(t["id"])
            for (_, _, orig_name), tids in by_file.items():
                if len(tids) < 2:
                    continue
                concurrent_pair = False
                for i in range(len(tids)):
                    for j in range(i + 1, len(tids)):
                        a, b = tids[i], tids[j]
                        if a not in anc.get(b, set()) and b not in anc.get(a, set()):
                            concurrent_pair = True
                            break
                if concurrent_pair:
                    write_conflicts.append({
                        "outputFile": orig_name,
                        "taskIds": tids,
                        "suggestion": f"任务 {'、'.join(tids)} 并行指向同一输出文件「{orig_name}」，请先拆分为各自副本文件，或添加 dependsOn 改为串行执行。",
                    })

            for t in norm["tasks"]:
                m = members[t["agentId"]]
                aud = members.get(t.get("auditorId") or "")
                lm = m.get("listenMode") or "unconfirmed"
                task_views.append({
                    "id": t["id"],
                    "stage": stage_of.get(t["id"], 0),
                    "agentId": t["agentId"],
                    "agentName": m["name"],
                    "listenMode": lm,
                    "manualRelay": lm == "window_push",
                    "auditorId": aud["id"] if aud else "",
                    "auditorName": aud["name"] if aud else "",
                    "inputs": t.get("inputs") or "",
                    "inputVersionIds": t.get("inputVersionIds") or [],
                    "outputFile": t.get("outputFile") or "",
                    "deliverable": t.get("deliverable") or "",
                    "dependsOn": t.get("dependsOn") or [],
                    "humanDecisionPoints": [g.get("question", "") for g in (t.get("nodes") or []) if isinstance(g, dict)],
                    "budget": t.get("budget") or 1,
                })

        total_dispatch_cap = norm.get("maxDispatchCap") if norm else None
        estimated_min_calls = len(norm["tasks"]) if norm else 0
        estimated_max_calls = sum(int(t.get("budget") or 1) for t in (norm["tasks"] if norm else []))

    return {
        "readOnly": True,
        "valid": len(issues) == 0 and len(write_conflicts) == 0,
        "issues": issues,
        "writeConflicts": write_conflicts,
        "stages": stages,
        "tasks": task_views,
        "estimatedMinCalls": estimated_min_calls,
        "estimatedMaxCalls": estimated_max_calls,
        "maxDispatchCap": total_dispatch_cap,
    }


# ==================== 70-06 途中改计划与撤回 ====================
def _load_batch_assignments(conn, rid, batch_id):
    rows = conn.execute(
        "SELECT a.item_id, a.agent_id, a.prompt, a.inputs, a.deliverable, a.dependencies, a.job_id, "
        "COALESCE(j.status,''), COALESCE(j.result_msg_id,''), COALESCE(h.state,'') "
        "FROM collaboration_assignments a "
        "LEFT JOIN dispatch_jobs j ON j.job_id=a.job_id "
        "LEFT JOIN plan_holds h ON h.batch_id=a.batch_id AND h.item_id=a.item_id "
        "WHERE a.room_id=? AND a.batch_id=? ORDER BY a.rowid",
        (rid, batch_id),
    ).fetchall()
    return [
        {
            "itemId": r[0], "agentId": r[1], "prompt": r[2], "inputs": r[3],
            "deliverable": r[4], "dependsOn": json.loads(r[5] or "[]"),
            "jobId": r[6], "jobStatus": r[7], "resultMsgId": r[8], "holdState": r[9],
        }
        for r in rows
    ]


def plan_change_preview(store, rid, body):
    """70-06: 途中改计划 / 更换材料时，先只读生成差异预览（保留/暂停待确认/先核实/作废/需重做）。"""
    batch_id = str(body.get("batchId") or "").strip()
    changed_materials = [str(x).strip() for x in (body.get("changedMaterials") or body.get("changedInputVersions") or []) if str(x).strip()]
    new_draft = body.get("newDraft") if isinstance(body.get("newDraft"), dict) else None
    affected_roots = {str(x).strip() for x in (body.get("affectedTaskIds") or []) if str(x).strip()}

    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        items = _load_batch_assignments(store.conn, rid, batch_id)
        if not items:
            raise LookupError("未找到对应的已确认批次")
        wf_row = store.conn.execute(
            "SELECT plan FROM workflow_plans WHERE batch_id=? AND room_id=?", (batch_id, rid)
        ).fetchone()
        old_plan = json.loads(wf_row[0]) if wf_row else {}
        old_tasks_by_id = {t["id"]: t for t in old_plan.get("tasks") or []}

    new_tasks_by_id = {t["id"]: t for t in (new_draft.get("tasks") or []) if isinstance(t, dict) and t.get("id")} if new_draft else None
    by_id = {it["itemId"]: it for it in items}

    # Find tasks directly impacted by changed materials or draft prompt/input edits
    direct_impacted = set(affected_roots)
    for it in items:
        tid = it["itemId"]
        old_t = old_tasks_by_id.get(tid, {})
        in_vids = set(old_t.get("inputVersionIds") or [])
        if changed_materials and (in_vids & set(changed_materials) or any(cm in (it["inputs"] or "") for cm in changed_materials)):
            direct_impacted.add(tid)
        if new_tasks_by_id is not None and tid in new_tasks_by_id:
            nt = new_tasks_by_id[tid]
            if (nt.get("prompt") or "").strip() != (old_t.get("prompt") or "").strip() or (nt.get("inputs") or "").strip() != (it["inputs"] or "").strip():
                direct_impacted.add(tid)

    # Propagate downstream through dependsOn
    impacted = set(direct_impacted)
    changed = True
    while changed:
        changed = False
        for it in items:
            if it["itemId"] not in impacted and any(d in impacted for d in it["dependsOn"]):
                impacted.add(it["itemId"])
                changed = True

    keep, verify_first, wait_reconfirm, cancel, redo = [], [], [], [], []
    for it in items:
        tid = it["itemId"]
        completed = bool(it["resultMsgId"]) or it["jobStatus"] == "completed"
        in_flight = bool(it["jobId"]) and it["jobStatus"] in ("active", "sent_unknown")
        pending_or_unstarted = (not it["jobId"]) or it["jobStatus"] == "pending"
        removed = (new_tasks_by_id is not None) and (tid not in new_tasks_by_id)

        entry = {
            "itemId": tid, "agentId": it["agentId"], "jobId": it["jobId"],
            "jobStatus": it["jobStatus"] or "waiting", "resultMsgId": it["resultMsgId"],
        }
        if completed:
            # 70-T3: 已完成项始终保留原证据，绝不覆盖或清空；若直接受新材料影响则标为可另行重做
            entry["preserveEvidence"] = True
            if tid in direct_impacted:
                entry["note"] = "已完成项保留原证据；因材料变更建议确认后发起局部重做"
                redo.append(entry)
            else:
                entry["note"] = "已完成项，保留原证据不变"
                keep.append(entry)
        elif in_flight:
            entry["note"] = "已启动或送达状态未知，禁止直接覆盖，须先人工核实执行结果"
            verify_first.append(entry)
        elif removed and pending_or_unstarted:
            entry["note"] = "未执行任务已从新计划移除，确认后作废"
            cancel.append(entry)
        elif tid in impacted and pending_or_unstarted:
            entry["note"] = "受上游变更或新材料影响的未执行后继，暂停放行并等待重新确认"
            wait_reconfirm.append(entry)
        else:
            entry["note"] = "不受本次变更影响，保持原样"
            keep.append(entry)

    sig_payload = {
        "batchId": batch_id,
        "states": [(it["itemId"], it["jobId"], it["jobStatus"], it["resultMsgId"]) for it in items],
        "changedMaterials": sorted(changed_materials),
        "waitReconfirm": [x["itemId"] for x in wait_reconfirm],
        "cancel": [x["itemId"] for x in cancel],
    }
    token = hashlib.sha256(_jdump(sig_payload).encode("utf-8")).hexdigest()[:24]
    return {
        "readOnly": True,
        "batchId": batch_id,
        "previewToken": token,
        "keep": keep,
        "verifyFirst": verify_first,
        "pauseOrWaitReconfirm": wait_reconfirm,
        "cancel": cancel,
        "redo": redo,
        "changedMaterials": changed_materials,
    }


def apply_plan_change_in_tx(store, rid, body):
    """应用途中变更：只改未执行部分，受影响后继置 awaiting_reconfirm 阻断自动放行，已完成项保留原证据。"""
    preview = plan_change_preview(store, rid, body)
    expected = str(body.get("previewToken") or "").strip()
    if expected != preview["previewToken"]:
        raise ValueError("计划状态已变化，请重新生成差异预览后再应用")
    batch_id = preview["batchId"]
    conn = store.conn
    now = _now_ms()
    reason = _clean_text(body.get("reason") or "途中更换材料或调整计划，等待重新确认", 300)

    held_ids = []
    for it in preview["pauseOrWaitReconfirm"]:
        conn.execute(
            "INSERT OR REPLACE INTO plan_holds(batch_id, item_id, room_id, state, reason, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (batch_id, it["itemId"], rid, "awaiting_reconfirm", reason, now),
        )
        if it["jobId"] and it["jobStatus"] == "pending":
            conn.execute(
                "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='plan_changed_reconfirm', updated_at=? "
                "WHERE job_id=? AND room_id=? AND status='pending'",
                (now, it["jobId"], rid),
            )
            conn.execute(
                "UPDATE collaboration_assignments SET job_id='' WHERE batch_id=? AND item_id=? AND room_id=?",
                (batch_id, it["itemId"], rid),
            )
        held_ids.append(it["itemId"])

    cancelled_ids = []
    for it in preview["cancel"]:
        conn.execute(
            "INSERT OR REPLACE INTO plan_holds(batch_id, item_id, room_id, state, reason, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (batch_id, it["itemId"], rid, "cancelled", reason, now),
        )
        if it["jobId"] and it["jobStatus"] == "pending":
            conn.execute(
                "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='plan_item_removed', updated_at=? "
                "WHERE job_id=? AND room_id=? AND status='pending'",
                (now, it["jobId"], rid),
            )
        cancelled_ids.append(it["itemId"])

    summary = {
        "heldForReconfirm": held_ids,
        "cancelled": cancelled_ids,
        "keptCompleted": [x["itemId"] for x in preview["keep"] if x.get("preserveEvidence")],
        "verifyFirst": [x["itemId"] for x in preview["verifyFirst"]],
        "reason": reason,
    }
    conn.execute(
        "INSERT INTO plan_change_logs(room_id, batch_id, action, summary_json, created_at) VALUES(?,?,?,?,?)",
        (rid, batch_id, "apply_change", _jdump(summary), now),
    )
    return {"ok": True, "batchId": batch_id, **summary}


def reconfirm_held_in_tx(store, rid, batch_id, item_ids=None):
    """重新确认受影响的后继任务，解除 plan_holds 并交由 _release_ready 继续放行。"""
    conn = store.conn
    if not store.room(rid):
        raise LookupError("空间不存在")
    targets = [str(x).strip() for x in (item_ids or []) if str(x).strip()]
    if targets:
        qmarks = ",".join("?" for _ in targets)
        conn.execute(
            f"DELETE FROM plan_holds WHERE room_id=? AND batch_id=? AND state='awaiting_reconfirm' AND item_id IN ({qmarks})",
            (rid, batch_id, *targets),
        )
    else:
        conn.execute(
            "DELETE FROM plan_holds WHERE room_id=? AND batch_id=? AND state='awaiting_reconfirm'",
            (rid, batch_id),
        )
    jobs = store.collaboration._release_ready(rid, batch_id)
    return {"ok": True, "batchId": batch_id, "releasedJobIds": jobs}


def revoke_plan(store, rid, body):
    """70-06: 撤销计划（dryRun=True 预览 / dryRun=False 执行），列出已产生文件与不可撤回外部影响。"""
    batch_id = str(body.get("batchId") or "").strip()
    dry_run = bool(body.get("dryRun", True))
    with store.lock:
        if not store.room(rid):
            raise LookupError("空间不存在")
        items = _load_batch_assignments(store.conn, rid, batch_id)
        if not items:
            raise LookupError("未找到对应的已确认批次")
        members = {m["id"]: m for m in store.members(rid)}
        job_ids = [it["jobId"] for it in items if it["jobId"]]
        produced_files = []
        if job_ids:
            qmarks = ",".join("?" for _ in job_ids)
            for aid, rel_path, vid, sha in store.conn.execute(
                f"SELECT a.id, a.rel_path, v.id, v.digest FROM work_submissions s "
                f"JOIN work_versions v ON v.id=s.version_id "
                f"JOIN work_artifacts a ON a.id=v.artifact_id "
                f"WHERE a.room_id=? AND s.job_id IN ({qmarks})",
                (rid, *job_ids),
            ).fetchall():
                produced_files.append({"artifactId": aid, "path": rel_path, "versionId": vid, "sha256": sha})

        irreversible = []
        cancellable = []
        for it in items:
            m = members.get(it["agentId"]) or {}
            st = it["jobStatus"] or "waiting"
            if it["jobId"] and st in ("active", "sent_unknown", "completed"):
                irreversible.append({
                    "itemId": it["itemId"], "jobId": it["jobId"], "status": st,
                    "agentName": m.get("name", it["agentId"]),
                    "listenMode": m.get("listenMode", ""),
                    "reason": "已送达外部窗口/已开始执行或已完成，外部影响无法自动撤回，请人工核实并处理已产生内容",
                })
            else:
                cancellable.append({"itemId": it["itemId"], "jobId": it["jobId"], "status": st})

    if not dry_run:
        with store.write_transaction():
            now = _now_ms()
            conn = store.conn
            for c_it in cancellable:
                conn.execute(
                    "INSERT OR REPLACE INTO plan_holds(batch_id, item_id, room_id, state, reason, updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (batch_id, c_it["itemId"], rid, "revoked", "用户撤销计划", now),
                )
                if c_it["jobId"]:
                    conn.execute(
                        "UPDATE dispatch_jobs SET status='cancelled', cancel_reason='plan_revoked', updated_at=? "
                        "WHERE job_id=? AND room_id=? AND status='pending'",
                        (now, c_it["jobId"], rid),
                    )
            conn.execute(
                "INSERT INTO plan_change_logs(room_id, batch_id, action, summary_json, created_at) VALUES(?,?,?,?,?)",
                (rid, batch_id, "revoke", _jdump({"cancelled": [x["itemId"] for x in cancellable], "producedFiles": produced_files}), now),
            )

    return {
        "ok": True,
        "dryRun": dry_run,
        "batchId": batch_id,
        "cancelledItems": [x["itemId"] for x in cancellable],
        "producedFiles": produced_files,
        "irreversibleExternalEffects": irreversible,
    }

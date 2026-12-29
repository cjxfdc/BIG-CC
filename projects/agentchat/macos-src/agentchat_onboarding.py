# -*- coding: utf-8 -*-
"""2.6.37.0 首单引导、接入预检、本地模拟演示与恢复帮助（纯标准库，零外部副作用）。"""
import copy
import re
import time

ONBOARDING_SCENARIOS = [
    {
        "id": "draft_material",
        "title": "起草材料",
        "desc": "由单人主笔根据目标与要点起草初稿或汇报材料。",
        "recommendedPreset": "single",
        "minQualifiedMembers": 1,
        "requiredInputs": ["任务目标", "背景要点或参考材料"],
        "defaultRoles": ["主笔"],
        "expectedOutput": "初稿正文与可留存成果文档",
        "missingCheck": "none",
        "promptTemplate": "请围绕以下目标起草初稿，并明确结构、关键结论与待确认项：\n目标：\n参考要点：",
    },
    {
        "id": "verify_data",
        "title": "核对数据",
        "desc": "至少两位合格成员独立核对同一份来源材料，防止单点漏判。",
        "recommendedPreset": "verify",
        "minQualifiedMembers": 2,
        "requiredInputs": ["至少一份核对来源文件或原文材料", "需核对的关键字段与口径"],
        "defaultRoles": ["核对员甲", "核对员乙"],
        "expectedOutput": "独立核对结论、出处定位与分歧清单",
        "missingCheck": "source",
        "promptTemplate": "请基于附带来源材料独立核对以下数据字段（需标出数值、单位、口径与原文位置）：\n核对字段：",
    },
    {
        "id": "compare_versions",
        "title": "对比两版",
        "desc": "逐项比对旧版与新版材料，定位关键增删改与口径变动。",
        "recommendedPreset": "single",
        "minQualifiedMembers": 1,
        "requiredInputs": ["旧版材料（V1）", "新版材料（V2）"],
        "defaultRoles": ["主笔"],
        "expectedOutput": "两版逐项差异清单与改动影响说明",
        "missingCheck": "two_versions",
        "promptTemplate": "请对比以下两版材料（V1 与 V2），按重要性列出关键数值、条款与口径变化：\n旧版（V1）：\n新版（V2）：",
    },
    {
        "id": "free_discuss",
        "title": "自由讨论",
        "desc": "多角色围绕议题充分讨论，形成共识或可确认的分工草稿。",
        "recommendedPreset": "duo",
        "minQualifiedMembers": 2,
        "requiredInputs": ["讨论议题或待决策问题"],
        "defaultRoles": ["主笔", "挑刺者"],
        "expectedOutput": "讨论纪要、备选方案或下一步分工建议",
        "missingCheck": "none",
        "promptTemplate": "请围绕以下议题先展开自由讨论，各自提出观点与风险点，暂不改写工作原件：\n议题：",
    },
]

HELP_GUIDE = {
    "manualRelay": {
        "title": "手工代传如何补正文",
        "steps": [
            "1. 在任务卡或弹窗点「复制提示词」，粘贴到外部客户端窗口发送。",
            "2. 收到外部答复后，回到本任务详情或待办箱点「补交正文」，粘贴完整答复内容并提交。",
            "3. 注意：仅包含【待拍板】问题的代传不算正式交稿，需先完成拍板并补交完整正文后才可推进下游或结单。",
        ],
    },
    "whenAcceptable": {
        "title": "何时可以验收",
        "rules": [
            "普通问答无文件要求：答复完成后标为「已答复」，无需额外验收。",
            "要求必交文件的任务：缺文件时标为「待交文件」（不可交付）；登记留存文件后变为「待验收」。",
            "人工核对留存版本并提交有效批准决定（且无未闭拍板/阻断）后，才会标为「已验收」。",
        ],
    },
    "howToFindTasks": {
        "title": "如何找回进行中或异常任务",
        "paths": [
            "群聊内：直接在触发消息下方的「群内任务卡」查看进度、阻塞原因与展开尝试。",
            "跨空间：打开左上角「跨空间任务总览」或「待我处理」按空间/成员筛选并一键定位原消息。",
            "手机续办：在手机端「待办」查看同源详情，断线恢复后会自动先查原单再决定是否重试。",
        ],
    },
}

_DEMO_STEPS = {
    "start": {
        "step": "start",
        "title": "步骤 1/3 · 本地模拟派单（未调用任何外部客户端）",
        "summary": "已创建本地合成任务「核对 1280 万元 + 40 万元 = 1320 万元」，默认最少权限（只读）。",
        "status": "running",
        "allowedNext": ["simulate_failure", "continue", "exit"],
        "taskPreview": {
            "owner": "模拟主笔（本地演示）",
            "deliveryTier": "none",
            "permissions": "只读（不修改任何本机文件）",
        },
    },
    "simulate_failure": {
        "step": "simulate_failure",
        "title": "步骤 2/3 · 模拟可恢复异常（仅问题代传 / 外部暂不可用）",
        "summary": "模拟外部窗口仅回传了【待拍板】问题而未附正文。系统已拦截：只有问题的代传不算交稿。你可以选择「返回修订」、「继续原单」或「退出演示」。",
        "status": "attention",
        "questionOnlyBlocked": True,
        "allowedNext": ["revise", "continue", "exit"],
        "taskPreview": {
            "owner": "模拟主笔（本地演示）",
            "deliveryTier": "none",
            "blocker": "待人工代传：仅含待拍板问题，尚未提交正式正文",
        },
    },
    "revise": {
        "step": "revise",
        "title": "已从失败步骤返回修订（保留原草稿）",
        "summary": "原任务目标与输入已完整保留，你修改要求后可选择「继续原单」或「退出演示」。",
        "status": "draft",
        "allowedNext": ["continue", "exit"],
        "taskPreview": {
            "owner": "模拟主笔（本地演示）",
            "deliveryTier": "none",
            "note": "修订稿已保留，未产生重复派单",
        },
    },
    "continue": {
        "step": "continue",
        "title": "步骤 3/3 · 模拟补交正文并完成验收闭环",
        "summary": "模拟主笔已提交完整正文（总投资 1320 万元），任务卡已更新为「已答复」。演示全程未发生任何外部调用。",
        "status": "completed",
        "allowedNext": ["start", "exit"],
        "taskPreview": {
            "owner": "模拟主笔（本地演示）",
            "deliveryTier": "answered",
            "deliveryLabel": "已答复",
        },
    },
    "exit": {
        "step": "exit",
        "title": "已安全退出演示",
        "summary": "所有本地演示状态已清除，未改动你的真实项目、目录或成员配置。",
        "status": "exited",
        "allowedNext": ["start"],
        "taskPreview": None,
    },
}


def get_scenario(scenario_id):
    sid = str(scenario_id or "").strip()
    for sc in ONBOARDING_SCENARIOS:
        if sc["id"] == sid:
            return copy.deepcopy(sc)
    return None


def check_scenario_inputs(scenario_id, *, sources_count=0, version_count=0):
    """37-01: Return missing input diagnostics & fill entry when verify lacks source or compare lacks second version."""
    sc = get_scenario(scenario_id)
    if not sc:
        return {"scenario": None, "ready": True, "missingInputs": [], "fillEntries": []}
    missing, fills = [], []
    if sc["missingCheck"] == "source" and int(sources_count or 0) < 1:
        missing.append("缺少核对来源材料（至少需要 1 份文件或原文材料）")
        fills.append({"id": "attach_source", "label": "补齐核对来源材料", "action": "pick_material"})
    elif sc["missingCheck"] == "two_versions":
        vc = int(version_count or 0)
        if vc < 1:
            missing.append("缺少旧版（V1）与新版（V2）两份材料")
            fills.append({"id": "attach_v1", "label": "补齐旧版材料（V1）", "action": "pick_material"})
            fills.append({"id": "attach_v2", "label": "补齐新版材料（V2）", "action": "pick_second_version"})
        elif vc < 2:
            missing.append("对比两版缺少另一份对比版本（当前仅有 1 份）")
            fills.append({"id": "attach_v2", "label": "补齐另一对比版本", "action": "pick_second_version"})
    return {
        "scenario": sc,
        "ready": not missing,
        "missingInputs": missing,
        "fillEntries": fills,
    }


def classify_preflight(server, store, *, rid="", room_name="", scenario="", sources_count=0, version_count=0,
                       planned_dir="", local_agents=None):
    """37-03 接入预检：复用现有探测，不自动安装、不改权、未实测能力标未知。"""
    from agentchat_integrations import discover_local_agents, check_cli_start
    from agentchat_lead_patrol import room_member_statuses

    agents = list(local_agents) if local_agents is not None else discover_local_agents()
    clients = []
    ready_clients = 0
    for a in agents:
        cid = a.get("id") or ""
        cli_found = bool(a.get("cliFound"))
        cli_cmd = (a.get("cli") or "").strip()
        cli_status = check_cli_start(cid, cli_cmd, cli_found) if cli_found else "未检测到本机命令行"
        low_status = str(cli_status or "").lower()
        needs_login = cli_found and any(k in low_status for k in ("登录", "login", "auth", "未登录", "token", "key"))
        if not cli_found:
            state_code = "not_found"
            state_label = "未发现"
            capability = "unknown"
        elif needs_login:
            state_code = "needs_login"
            state_label = "待登录"
            capability = "unknown"
        else:
            # 命令行已发现且非明确待登录，但尚未完成一次真实模型往返时能力标注「未知/待实测」
            state_code = "discovered"
            state_label = "已发现"
            capability = "verified" if a.get("currentModel") else "unknown"
            ready_clients += 1
        clients.append({
            "id": cid,
            "name": a.get("name") or cid,
            "cliFound": cli_found,
            "state": state_code,
            "stateLabel": state_label,
            "cliStatus": cli_status,
            "capabilityStatus": capability,
            "capabilityLabel": "已探明模型" if capability == "verified" else "未知（未实测）",
            "editableDefault": False,  # 默认最少权限：不可编辑
        })

    members_check = []
    if rid and store.room(rid):
        snap = room_member_statuses(server, store, rid)
        with store.lock:
            raw_mems = {m["id"]: m for m in store.members(rid)}
        for m in snap.get("members") or []:
            rm = raw_mems.get(m["id"]) or {}
            mode = m.get("listenMode") or "unconfirmed"
            allow_edit = bool(rm.get("cliAllowEdit"))
            flags = []
            if mode == "window_push":
                primary = ("needs_relay", "需人工代传")
                flags.append("needs_relay")
            elif mode == "long_poll":
                if m.get("online"):
                    primary = ("ready", "可接单")
                    flags.append("ready")
                else:
                    primary = ("external_idle", "外接未轮询")
                    flags.append("external_idle")
            elif mode == "headless_cli":
                if m.get("bridgeRunning") or m.get("hasBridgeCfg"):
                    primary = ("ready", "可接单")
                    flags.append("ready")
                else:
                    primary = ("discovered", "已发现待配置")
                    flags.append("discovered")
            else:
                primary = ("needs_login", "待接入配置")
                flags.append("needs_login")
            if not allow_edit:
                flags.append("read_only")
            members_check.append({
                "id": m["id"],
                "name": m["name"],
                "role": m.get("role") or "",
                "listenMode": mode,
                "state": primary[0],
                "stateLabel": primary[1],
                "flags": flags,
                "readOnly": not allow_edit,
                "readOnlyLabel": "可编辑目录" if allow_edit else "不可编辑（只读）",
                "capabilityStatus": "unknown" if not rm.get("model") else "configured",
                "capabilityLabel": "未知（未实测）" if not rm.get("model") else f"已配置 {rm.get('model')}",
                "statusLabel": m.get("statusLabel") or "",
            })

    sc_check = check_scenario_inputs(scenario, sources_count=sources_count, version_count=version_count)
    can_save_draft = True
    return {
        "checkedAt": int(time.time() * 1000),
        "scenarios": ONBOARDING_SCENARIOS,
        "scenarioCheck": sc_check,
        "clients": clients,
        "readyClientCount": ready_clients,
        "members": members_check,
        "plannedDirectory": planned_dir,
        "canSaveDraft": can_save_draft,
        "noClientAvailable": ready_clients == 0,
        "noClientHint": (
            "本机暂未检测到可直接托管的客户端；你可以先保存草稿、选择「外部窗口代传」或运行「本地模拟演示」（系统不会自动安装或修改权限）。"
            if ready_clients == 0 else ""
        ),
        "helpGuide": HELP_GUIDE,
    }


def run_local_demo(action="start", draft_text=""):
    """37-06: Completely local synthetic demo flow. Zero external calls, zero side effects."""
    act = str(action or "start").strip().lower()
    if act not in _DEMO_STEPS:
        act = "start"
    state = copy.deepcopy(_DEMO_STEPS[act])
    if draft_text and act in ("revise", "continue"):
        state["revisedDraft"] = str(draft_text)[:1000]
    return {
        "ok": True,
        "isDemo": True,
        "externalCalls": 0,
        "demoBanner": "本地模拟演示（完全本地合成数据，绝不调用外部客户端或产生费用）",
        "state": state,
        "helpGuide": HELP_GUIDE,
        "at": int(time.time() * 1000),
    }

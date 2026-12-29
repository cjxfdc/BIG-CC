"""Shared desktop presets and room modes."""
import os
import time
from agentchat_collaboration import CollaborationError

# 统一工作目录隔离规范：严禁把中间文件或成果散落到映射目录根目录
WORKSPACE_OUTPUT_ROOT = "中间文件和成果"
WORKSPACE_INTERMEDIATE_DIR = "中间文件"
WORKSPACE_DELIVERABLES_DIR = "成果"
WORKSPACE_OUTPUT_DIRS = {
    "root": WORKSPACE_OUTPUT_ROOT,
    "intermediate": f"{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_INTERMEDIATE_DIR}",
    "deliverables": f"{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_DELIVERABLES_DIR}",
}


def ensure_workspace_output_dirs(dir_path):
    """在已存在的本机映射目录下幂等创建「中间文件和成果/中间文件」与「中间文件和成果/成果」。"""
    base = str(dir_path or "").strip()
    if not base or not os.path.isdir(base):
        return None
    out_root = os.path.join(base, WORKSPACE_OUTPUT_ROOT)
    inter_dir = os.path.join(out_root, WORKSPACE_INTERMEDIATE_DIR)
    deliv_dir = os.path.join(out_root, WORKSPACE_DELIVERABLES_DIR)
    try:
        os.makedirs(inter_dir, exist_ok=True)
        os.makedirs(deliv_dir, exist_ok=True)
        return (out_root, inter_dir, deliv_dir)
    except OSError:
        return None


def workspace_output_rule(primary_dir=""):
    """生成给 Agent 的工作目录产物隔离铁律说明。"""
    base = str(primary_dir or "").strip()
    if base:
        inter_p = os.path.join(base, WORKSPACE_OUTPUT_ROOT, WORKSPACE_INTERMEDIATE_DIR)
        deliv_p = os.path.join(base, WORKSPACE_OUTPUT_ROOT, WORKSPACE_DELIVERABLES_DIR)
        return (
            "【文件存放铁律（严禁污染根目录与原文件）】"
            "开展工作时新产生的所有中间文件与成果文件，严禁放在映射目录根目录，也严禁覆盖或改动原有素材文件（除非人类明确点名原地修改某特定文件）；"
            f"全部统一放入映射目录下的「{WORKSPACE_OUTPUT_ROOT}」文件夹分类存放：\n"
            f"  - 中间文件（草稿、过程稿、核对表、审阅批注、临时数据、脚本、缓存等）→ {inter_p}\n"
            f"  - 正式成果（终稿、正式报告、可交付文档/表格/图表等）→ {deliv_p}\n"
            f"  （如任务指明操作其他映射目录，请同样放入该目录自身的「{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_INTERMEDIATE_DIR}」或「{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_DELIVERABLES_DIR}」。）"
        )
    return (
        "【文件存放铁律（严禁污染根目录与原文件）】"
        "所有映射本机目录开展工作时，严禁把新产生的中间文件或成果文件散放在映射目录根目录，也严禁覆盖原文件（除非人类明确点名原地修改某特定文件）；"
        f"全部统一在该映射目录下新建/使用「{WORKSPACE_OUTPUT_ROOT}」文件夹分类存放："
        f"中间文件（草稿/过程稿/核对表/临时数据/脚本等）存入「{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_INTERMEDIATE_DIR}/」，"
        f"正式交付成果存入「{WORKSPACE_OUTPUT_ROOT}/{WORKSPACE_DELIVERABLES_DIR}/」。"
    )


PRESET_ROLES = ["核对员", "主笔", "挑刺者", "资料员", "协调人"]
ROOM_MODES = [
    {"id": "brainstorm", "name": "💡 讨论思路", "short": "讨论思路",
     "desc": "最终产出思路、框架或方法论文档，不需要动手做具体成品",
     "prompt": "【本群模式：讨论思路】目标是对齐思路、拆解框架、比较方法论，最终沉淀为思路/方法文档；不需要现在产出具体成品或写完整代码/长报告，聚焦关键逻辑、路径选择与边界条件。"},
    {"id": "deliverable", "name": "🎯 产出成果", "short": "产出成果",
     "desc": "直接产出可交付的成果文件（报告/代码/表格/定稿）",
     "prompt": "【本群模式：产出成果】目标是在本群映射目录的「中间文件和成果/成果」中产出可直接交付的成品文件（报告/方案/代码/表格），过程草稿与中间数据放「中间文件和成果/中间文件」，严禁散落到映射目录根目录；每次回复需明确产出路径、完成进度与验收依据，少说空话。"},
    {"id": "review", "name": "🔍 复核纠错", "short": "复核纠错",
     "desc": "交叉核对数字、条款、代码或逻辑漏洞，无问题直接 PASS",
     "prompt": "【本群模式：复核纠错】目标是严格核对事实、数字、口径、条款或代码缺陷；每条问题必须给出明确出处（文件名/页码/行号）和修正值，没发现新问题直接回复 PASS。"},
    {"id": "decision", "name": "⚖ 方案比选", "short": "方案比选",
     "desc": "多方案优缺点、风险与成本对比，形成决策矩阵由人拍板",
     "prompt": "【本群模式：方案比选】目标是对多个备选方案做结构化对比（收益/成本/风险/适用前提），明确给出推荐项与否决理由，便于人类快速拍板。"},
    {"id": "research", "name": "📚 资料拆解", "short": "资料拆解",
     "desc": "分工阅读目录内材料，提炼结构化摘要与关键事实",
     "prompt": "【本群模式：资料拆解】目标是分工消化给定目录中的文档与资料，提炼结构化要点、核心数据与引用出处，不要重复别人已提炼过的内容。"},
]
for _id, _name, _prompt in (
    ("clarify", "任务澄清", "收敛目标、范围、材料和验收条件，列出待用户确认的问题。"),
    ("risk", "风险评估", "列出风险、影响和证据，给出可采取的措施和责任建议。"),
    ("editing", "编辑定稿", "按指定口径修订，保留出处及重要改动记录。"),
    ("retrospective", "进度复盘", "核对计划与实际，记录偏差、阻塞及下一步行动。"),
    ("compilation", "多方材料汇编", "按主题归并资料，保留来源，标出冲突或缺失的部分。"),
):
    ROOM_MODES.append({"id": _id, "name": _name, "short": _name, "desc": _prompt, "prompt": _prompt})
ROOM_MODE_MAP = {m["id"]: m for m in ROOM_MODES}
CLI_CLIENT_PRESETS = {
    "workbuddy": ("workbuddy", "codebuddy -p"),
    "codebuddy": ("workbuddy", "codebuddy -p"),
    "codex": ("codex", "codex exec --skip-git-repo-check -"),
    "codexpp": ("codex", "codex exec --skip-git-repo-check -"),
    "grok": ("grok", "grok -p"), "claude": ("claude", "claude -p"),
    "gemini": ("gemini", "gemini -p"), "deepseek": ("custom", "dsh headless -"),
}


def room_mode_info(room):
    if not room:
        return None
    custom = room.get("customMode")
    if room.get("mode") == "custom" and custom:
        return {"id": "custom", "name": custom["name"], "short": custom["name"],
                "desc": custom["instructions"], "prompt": custom["instructions"]}
    return ROOM_MODE_MAP.get(room.get("mode"))


def custom_mode_from_body(body):
    if body.get("mode") != "custom":
        return None
    raw = body.get("customMode")
    if not isinstance(raw, dict) or not all(
            isinstance(raw.get(k), str) and raw[k].strip() for k in ("name", "instructions")):
        raise CollaborationError("请填写自定义模式的名称和工作要求")
    return {"name": raw["name"].strip()[:40], "instructions": raw["instructions"].strip()[:4000]}

# 通用默认角色库（可按需在界面自定义并保存个人预设）
ROLE_CATEGORIES = [
    {
        "id": "core",
        "name": "⭐ 常用核心",
        "roles": ["主笔", "核对员", "挑刺者", "资料员", "协调人"],
    },
    {
        "id": "project",
        "name": "📐 通用项目协作",
        "roles": [
            "项目经理(PM)", "方案主笔", "数据核对", "质量验收(QA)",
            "风险评估", "进度协调",
        ],
    },
    {
        "id": "tech",
        "name": "💻 软件研发",
        "roles": [
            "架构师", "前端工程师", "后端工程师", "测试工程师(QA)",
            "代码审查员", "运维工程师",
        ],
    },
    {
        "id": "research",
        "name": "📝 研究与写作",
        "roles": [
            "调研员", "大纲策划", "内容主笔", "事实核查员", "编辑润色",
        ],
    },
]

# 通用默认协作小组模板
ORG_TEMPLATES = [
    {
        "id": "standard_trio",
        "name": "标准三人协作组",
        "desc": "起草、核对、挑刺闭环，适合大多数日常任务",
        "roles": ["主笔", "核对员", "挑刺者"],
    },
    {
        "id": "project_team",
        "name": "项目交付小组",
        "desc": "项目统筹、方案起草、数据复核与验收把关",
        "roles": ["项目经理(PM)", "方案主笔", "数据核对", "质量验收(QA)"],
    },
    {
        "id": "dev_team",
        "name": "软件研发小组",
        "desc": "需求拆解、架构设计、编码实现与测试验收",
        "roles": ["架构师", "前端工程师", "后端工程师", "测试工程师(QA)"],
    },
]

HUMAN_ID = "human"
SYSTEM_ID = "system"
PAGE_SIZE = 300
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")

__author__ = "AgentChat"
__copyright__ = "Copyright (c) 2026 AgentChat. All Rights Reserved."
__owner_id__ = ""
__owner_sig__ = ""
__owner_enc__ = ""


def now_ms():
    return int(time.time() * 1000)



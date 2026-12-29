# -*- coding: utf-8 -*-
"""AgentChat 本机集成模块（纯 Python 标准库，零第三方依赖）：
1. 读取内置与自定义多角色常用工作 Prompt
2. 探测本机已安装 Agent（Codex / Antigravity / WorkBuddy / 豆包 / Grok / DeepSeek / Claude / Gemini）
3. 整合 Token Monitor（%APPDATA%\\Token Monitor）真实今日/近7日 Token 消耗数据
4. 主动探测托管进程与子进程树（判断 正在后台工作 / 在线待命 / 疑似卡死 / 已退出）
5. 一键唤醒/激活本机桌面 Agent 窗口（找不到窗口时自动拉起）
"""
import agentchat_log as _diagnostics
from contextlib import closing
import csv
import ctypes
from ctypes import wintypes as wt
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib

AGENTDOCK_DIRS = []

__author__ = "AgentChat"
__copyright__ = "Copyright (c) 2026 AgentChat. All Rights Reserved."
__owner_sig__ = ""
__owner_enc__ = ""

# 本机常见桌面/CLI Agent 定义（通过系统标准目录与 PATH 自动探测）
LOCAL_AGENT_CATALOG = [
    {"id": "workbuddy", "name": "WorkBuddy", "kind": "desktop",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\WorkBuddy\WorkBuddy.exe")],
     "process": "WorkBuddy.exe", "titleRe": r"(?i)workbuddy",
     "cli": "codebuddy -p", "tmKey": "workbuddy", "supportsDirArg": True,
     "models": ["hy4.1-flash", "deepseek-v4.1-flash", "glm-5.4", "minimax-m4", "kimi-k3.2-flash"]},
    {"id": "codex", "name": "Codex", "kind": "desktop",
     "exe": [],
     "process": "ChatGPT.exe", "titleRe": r"(?i)(chatgpt|codex)",
     "cli": "codex exec --skip-git-repo-check -", "tmKey": "codex",
     "models": ["gpt-5.3-codex", "gpt-5.2-codex", "o3", "o4-mini"]},
    {"id": "antigravity", "name": "Antigravity", "kind": "desktop",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Antigravity\Antigravity.exe")],
     "process": "Antigravity.exe", "titleRe": r"(?i)antigravity",
     "cli": "", "tmKey": "antigravity", "supportsDirArg": True,
     "models": ["Gemini 4 Neon", "Claude Opus 5.5", "Claude Sonnet", "Gemini 3 Flash"]},
    {"id": "doubao", "name": "豆包", "kind": "desktop",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Doubao\Doubao.exe")],
     "process": "Doubao.exe", "titleRe": r"(?i)(豆包|doubao)",
     "cli": "", "tmKey": "doubao",
     "models": ["豆包 1.6 Pro", "豆包 1.6 Thinking", "豆包 1.6 Lite（省token）"]},
    {"id": "grok", "name": "Grok", "kind": "desktop",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                          r"Programs\Grok Bot\Grok Bot.exe")],
     "process": "Grok Bot.exe", "titleRe": r"(?i)grok",
     "cli": "", "tmKey": "grok",
     "models": ["Grok 4", "Grok 4 Fast", "Grok 3 Mini"]},
    {"id": "deepseek", "name": "DeepSeek", "kind": "desktop",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                          r"Programs\DeepSeek Harness\DeepSeek Harness.exe")],
     "process": "DeepSeek Harness.exe", "titleRe": r"(?i)deepseek",
     "cli": "", "tmKey": "deepseek",
     "models": ["DeepSeek-V4.1-Flash", "DeepSeek-R1", "DeepSeek-V3.2"]},
    {"id": "claude", "name": "Claude Code", "kind": "cli",
     "exe": [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                          r"AnthropicClaude\claude.exe")],
     "process": "Claude.exe", "titleRe": r"(?i)claude",
     "cli": "claude -p --permission-mode acceptEdits", "tmKey": "claude",
     "models": ["claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5（省token）"]},
    {"id": "gemini", "name": "Gemini CLI", "kind": "cli",
     "exe": [], "process": "", "titleRe": r"(?i)gemini",
     "cli": "gemini -p", "tmKey": "gemini",
     "models": ["gemini-2.5-pro", "gemini-2.5-flash"]},
]

TOOL_KEYS = {
    "codex": ("codex",),
    "claude": ("claude", "claude-code"),
    "workbuddy": ("workbuddy",),
    "gemini": ("gemini-cli", "gemini"),
    "grok": ("grok-build", "grok"),
    "doubao": ("doubao",),
    "antigravity": ("antigravity", "agy"),
    "deepseek": ("deepseek", "deepseek-harness"),
}

_TM_CACHE = {"at": 0.0, "data": None}
_DISCOVER_CACHE = {"at": 0.0, "data": None}
_SNAP_CACHE = {"at": 0.0, "children": {}}
_CPU_CACHE = {}  # pid -> (cpu_time_100ns, ts, same_since_ts)
_WB_CONFIG_CACHE = {"sig": None, "default": None, "models": []}
_CODEBUDDY_HELP_CACHE = {}  # (exe_path, mtime_ns) -> (at, models)
_CLI_START_CACHE = {}       # (client, cmd, exe_path, mtime_ns) -> (at, status_str)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ---------------- 1. 常用工作 Prompt 读取、多角色改造与智能分类 ----------------
PROMPT_CATEGORIES = [
    {"id": "hot", "name": "🔥 高频常用"},
    {"id": "review", "name": "📊 核对与评审"},
    {"id": "doc", "name": "📝 文档与整理"},
    {"id": "dev", "name": "💻 研发与排错"},
    {"id": "research", "name": "🔍 调研与分析"},
    {"id": "creative", "name": "✨ 创作与自定义"},
]

_CAT_RULES = [
    ("review", ("核对", "评审", "对比", "版本差异", "校验", "验收")),
    ("doc", ("文档", "润色", "摘要", "纪要", "汇报", "方案")),
    ("dev", ("需求", "开发", "界面", "故障", "代码", "打包", "测试")),
    ("research", ("调研", "分析", "资料", "竞品", "提炼")),
    ("creative", ("策划", "文案", "脚本", "创意")),
]

_DEFAULT_HOT_NAMES = (
    "多角色深度核对与验收", "需求拆解与方案评审", "结构化方案起草与校核",
    "疑难故障联合排查", "多文档资料拆解与提炼",
)

# 内置通用多角色协作模板（开箱即用，不含任何个人或特定机构业务内容）
BUILTIN_MULTIROLE_PROMPTS = [
    {
        "id": "bi_review_check", "name": "多角色深度核对与验收", "category": "review", "defaultHot": True,
        "text": "请围绕本群映射目录中的交付材料开展多角色交叉核对：\n1. 主笔先列出本次待验收的核心文件清单与关键数据口径；\n2. 核对员逐项核查数字、比例、金额、日期与原文出处（精确到文件名/页码/行号）；\n3. 挑刺者重点排查逻辑漏洞、前后矛盾与遗漏风险，给出可落地的修改建议。\n协作时请显式 @ 下一位负责同事，全部收口后请 @我 拍板。",
    },
    {
        "id": "bi_review_diff", "name": "多版本差异逐项比对", "category": "review", "defaultHot": True,
        "text": "请比对目录中新旧两版文件的全部实质性差异（数字变化、条款增删、口径调整）：\n1. 先输出差异总表（章节 / 旧版 / 新版 / 影响评估）；\n2. 核对员复核有无遗漏的隐蔽改动；\n3. 挑刺者指出可能引发疑问的关键改动点，完成后 @我。",
    },
    {
        "id": "bi_doc_draft", "name": "结构化方案起草与校核", "category": "doc", "defaultHot": True,
        "text": "请基于目录中的参考资料起草正式方案/报告：\n1. 主笔先输出提纲与核心结论并 @核对员 确认事实数据；\n2. 主笔形成正式定稿（落盘到映射目录的「中间文件和成果/成果」，过程稿放「中间文件和成果/中间文件」，勿放根目录），语言精炼、逻辑闭环；\n3. 挑刺者从审阅视角做最后一轮挑错与润色，定稿后 @我 审阅。",
    },
    {
        "id": "bi_doc_brief", "name": "一页纸核心结论摘要", "category": "doc", "defaultHot": False,
        "text": "请把目录中的长材料提炼为「一页纸核心结论摘要」（800字以内）：\n- 核心结论与建议动作（一句话明确）\n- 关键支撑数据（不超过5个核心指标，带出处）\n- 主要风险与备选预案\n起草后请 @挑刺者 压缩废话并核验口径，完成后 @我。",
    },
    {
        "id": "bi_doc_minutes", "name": "会议纪要与行动项清单", "category": "doc", "defaultHot": False,
        "text": "请整理本群/目录中的讨论素材，输出结构化会议纪要：\n1. 已确认事项（结论 + 依据）\n2. 待决分歧点（各方观点 + 需人工拍板项）\n3. 行动项清单（任务 / 负责人 / 截止节点 / 验收标准），整理完毕请 @我。",
    },
    {
        "id": "bi_dev_req", "name": "需求拆解与方案评审", "category": "dev", "defaultHot": True,
        "text": "先不要急着写代码！请团队按以下流程完成需求与方案对齐：\n1. 方案设计/主笔拆解核心需求、边界条件与模块架构；\n2. 挑刺者/测试评估潜在回归风险、性能瓶颈与异常处理盲区；\n3. 输出可执行实施清单与验收用例，全部对齐后 @我 确认再开工。",
    },
    {
        "id": "bi_dev_debug", "name": "疑难故障联合排查", "category": "dev", "defaultHot": True,
        "text": "请针对当前问题开展多角色联合排障：\n1. 先收集复现步骤、日志与现场证据，禁止凭空猜测；\n2. 定位根因并提出最小改动修复方案 + 回滚方案；\n3. 复核/测试角色实测验证修复结果并检查是否引入回归，验证通过后 @我。",
    },
    {
        "id": "bi_dev_review", "name": "代码走查与上线验收", "category": "dev", "defaultHot": False,
        "text": "请对映射目录中的最新代码变更做上线前验收：\n1. 核对功能是否完整覆盖需求与边界场景；\n2. 排查安全隐患、并发/空值异常与硬编码问题；\n3. 运行自动化测试并给出明确的「通过 / 打回（附具体文件行号）」结论后 @我。",
    },
    {
        "id": "bi_res_deep", "name": "专题与竞品深度调研", "category": "research", "defaultHot": False,
        "text": "请分工完成专题调研并输出结构化调研报告：\n1. 资料/调研角色搜集核心数据、标杆案例与权威出处；\n2. 分析角色横向对比优劣势、核心差异与适用场景；\n3. 挑刺者检验结论是否经得起反问，形成最终结论矩阵后 @我。",
    },
    {
        "id": "bi_res_digest", "name": "多文档资料拆解与提炼", "category": "research", "defaultHot": True,
        "text": "请分工阅读映射目录中的全部文档资料，避免重复劳动：\n- 每位成员认领对应文件，提炼核心事实、关键指标、限制条件与引用出处；\n- 汇总形成一份可直接检索的《资料要点总表》落盘到「中间文件和成果/成果」（个人拆分底稿放「中间文件和成果/中间文件」，勿放根目录），完成后 @我。",
    },
    {
        "id": "bi_creative_copy", "name": "多角度内容策划与打磨", "category": "creative", "defaultHot": False,
        "text": "请团队协作产出高质量内容/文案方案：\n1. 主笔先给 3 个不同切入角度的标题与大纲；\n2. 挑刺者从受众视角剔除套话、强化表达与逻辑；\n3. 打磨出最终成稿并附发布建议，完成后 @我 选择。",
    },
]


def _classify_prompt(name):
    for cid, kws in _CAT_RULES:
        if any(k in name for k in kws):
            return cid
    return "creative"


def _adapt_multi_role(text):
    """把原有一对一指令改造成适合多角色群聊协作的口径。"""
    t = (text or "").strip()
    if not t:
        return t
    if "群内各角色" in t or "按各自角色分工" in t:
        return t
    header = (
        "【多角色协同要求】请群内各成员按各自角色分工协作（主笔负责起草整合、核对员核查数字与出处、挑刺者查漏补缺），"
        "紧扣已有结论推进，不重复复述别人已确认内容；无新增发现请直接回复 PASS。\n\n"
    )
    # 去掉过于绑定单一客户端的开场白
    t = re.sub(r"^请安排\s*WorkBuddy\s*使用[^，。；]*[，。；]\s*", "", t)
    return header + t


def load_agentdock_prompts(usage_counts=None, custom_tpls=None):
    """读取常设 Prompt，改造为多角色协作版，按业务场景分类并结合频次排序。"""
    usage = usage_counts if isinstance(usage_counts, dict) else {}
    examples = [
        ("material-gaps", "材料缺口盘点", "research",
         "按交付要求核对材料，列出缺项、影响和建议来源，标出须先补齐的内容。"),
        ("draft-comparison", "多稿差异对比", "review",
         "按条款比较各稿，标出事实、口径及表述差异，附出处和建议采用的写法。"),
        ("independent-review", "同角色独立复核", "review",
         "按同一清单独立复核指定稿件。逐条提交问题、位置、依据和修订建议。"),
        ("risk-mitigation", "风险及补救措施", "research",
         "列出风险、证据、影响和可能性。提出可执行措施，注明建议责任人及触发条件。"),
        ("meeting-actions", "会议纪要拆成行动项", "doc",
         "从纪要提取决定和待办，列出责任人、期限、前置条件，缺失项标为待确认。"),
        ("final-draft", "主笔汇总定稿", "doc",
         "合并已提交意见，给出采纳、修改或保留的理由，提交修订稿及待拍板事项。"),
    ]
    out = [{"id": ident, "name": name, "category": category, "text": prompt,
            "count": int(usage.get(ident) or 0), "defaultHot": True}
           for ident, name, category, prompt in examples]
    seen_name = {item["name"] for item in out}
    for base in AGENTDOCK_DIRS:
        pf = base / "config" / "prompts.json"
        if not pf.is_file():
            continue
        doc = _read_json(pf)
        agents_map = doc.get("agents") or {}
        for _agent_key, block in agents_map.items():
            if not isinstance(block, dict):
                continue
            for item in (block.get("prompts") or []):
                if not isinstance(item, dict) or not item.get("enabled", True):
                    continue
                name = (item.get("name") or "").strip()
                text = (item.get("text") or "").strip()
                if not name or not text or name in seen_name:
                    continue
                seen_name.add(name)
                pid = "p_" + (item.get("id") or name)
                cnt = int(usage.get(pid) or 0)
                out.append({
                    "id": pid,
                    "name": name,
                    "category": _classify_prompt(name),
                    "text": _adapt_multi_role(text),
                    "count": cnt,
                    "defaultHot": name in _DEFAULT_HOT_NAMES,
                })
        break
    # 始终补齐内置多角色任务模板（按名称去重），确保任何环境/电脑下都有完整模板可用
    for bi in BUILTIN_MULTIROLE_PROMPTS:
        if bi["name"] in seen_name:
            continue
        seen_name.add(bi["name"])
        pid = bi["id"]
        out.append({
            "id": pid,
            "name": bi["name"],
            "category": bi["category"],
            "text": _adapt_multi_role(bi["text"]),
            "count": int(usage.get(pid) or 0),
            "defaultHot": bool(bi.get("defaultHot")),
        })
    for i, ct in enumerate(custom_tpls or []):
        if not isinstance(ct, dict):
            continue
        name = (ct.get("label") or ct.get("name") or "").strip()
        text = (ct.get("text") or "").strip()
        if not name or not text:
            continue
        pid = "custom_%d_%s" % (i, name)
        out.append({
            "id": pid,
            "name": name,
            "category": "creative",
            "text": text,
            "count": int(usage.get(pid) or 0),
            "defaultHot": False,
            "custom": True,
        })
    # 同分类内按使用频次降序，其次默认高频优先
    out.sort(key=lambda x: (-x["count"], 0 if x["defaultHot"] else 1, x["name"]))
    return {"ok": True, "categories": PROMPT_CATEGORIES, "prompts": out}


# ---------------- 2. 本机已有 Agent 探测 & 唤醒 ----------------
def _running_process_names():
    """快速列出当前运行中的进程名集合（Windows Toolhelp32，零子进程开销）。"""
    names = set()
    if sys.platform != "win32":
        return names
    try:
        k32 = ctypes.windll.kernel32
        TH32CS_SNAPPROCESS = 0x00000002

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
            ]

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == -1 or snap == 0:
            return names
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    names.add(pe.szExeFile.lower())
                    if not k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            k32.CloseHandle(snap)
    except Exception:
        _diagnostics.failure()
    return names


def detect_live_models(agent_id, fallback_models=None):
    """实时读取本机各 Agent 配置文件中的真实当前模型与可用模型列表（只读模型名，绝不读取任何密钥）。"""
    home = os.path.expanduser("~")
    cur = ""
    models = []
    seen = set()

    def _add(m):
        s = str(m or "").strip().strip('"\'')
        if s and len(s) <= 80 and s.lower() not in seen:
            seen.add(s.lower())
            models.append(s)

    aid = (agent_id or "").lower()
    try:
        if aid in ("codex", "codexpp"):
            codex_home = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
            cfg_p = os.path.join(codex_home, "config.toml")
            if os.path.isfile(cfg_p):
                txt = open(cfg_p, encoding="utf-8", errors="ignore").read()
                m = re.search(r'^\s*model\s*=\s*["\']?([^"\'#\r\n]+)', txt, re.M)
                if m:
                    cur = m.group(1).strip()
                    _add(cur)
            cache_p = os.path.join(codex_home, "models_cache.json")
            if os.path.isfile(cache_p):
                d = _read_json(cache_p)
                for item in (d.get("models") or [])[:20]:
                    if isinstance(item, dict):
                        _add(item.get("slug") or item.get("id") or item.get("name"))
                    elif isinstance(item, str):
                        _add(item)
        elif aid == "claude":
            d = _read_json(os.path.join(home, ".claude", "settings.json"))
            env = d.get("env") if isinstance(d.get("env"), dict) else {}
            for k in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                      "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                      "CLAUDE_CODE_SUBAGENT_MODEL"):
                v = env.get(k)
                if v:
                    if not cur:
                        cur = str(v).strip()
                    _add(v)
            if d.get("model"):
                if not cur:
                    cur = str(d.get("model")).strip()
                _add(d.get("model"))
        elif aid in ("workbuddy", "codebuddy"):
            home_p = Path(home)
            cfg_def, cfg_models = _workbuddy_product_config_models(home_p)
            if cfg_def:
                cur = cfg_def["id"]
                _add(cur)
            for item in cfg_models:
                _add(item["id"])
            rec = _workbuddy_recent_model(home_p, ())
            if rec:
                if not cur:
                    cur = rec["id"]
                _add(rec["id"])
            for folder_name in (".workbuddy", ".codebuddy"):
                for fn in ("user-state.json", "settings.json", "config.json", "models.json"):
                    fp = os.path.join(home, folder_name, fn)
                    if not os.path.isfile(fp):
                        continue
                    try:
                        raw = json.loads(open(fp, encoding="utf-8-sig").read())
                    except Exception:
                        continue
                    if isinstance(raw, list):
                        for m_item in raw[:50]:
                            _add(_extract_model_value(m_item))
                        continue
                    if not isinstance(raw, dict):
                        continue
                    for k in ("model", "currentModel", "defaultModel", "selectedModel", "defaultModelId"):
                        v = _extract_model_value(raw.get(k))
                        if v:
                            if not cur:
                                cur = v.strip()
                            _add(v)
                    for m_item in (raw.get("models") or raw.get("availableModels") or [])[:50]:
                        _add(_extract_model_value(m_item))
        elif aid in ("grok", "deepseek", "gemini"):
            sub_map = {"grok": ".grok", "deepseek": ".dsh", "gemini": ".gemini"}
            dp = os.path.join(home, sub_map[aid])
            for fn in ("settings.json", "config.json"):
                d = _read_json(os.path.join(dp, fn))
                if d:
                    for k in ("model", "defaultModel", "currentModel"):
                        if d.get(k):
                            if not cur:
                                cur = str(d.get(k)).strip()
                            _add(d.get(k))
    except Exception:
        _diagnostics.failure()

    if not models and fallback_models:
        for fm in fallback_models:
            _add(fm)
    return cur, models


def _model_metadata(value, source, kind):
    if not isinstance(value, str) or not re.fullmatch(r"[\w][\w ./:\-+()（）]{0,79}", value.strip()):
        return None
    value = value.strip()
    if value.lower().startswith(("sk-", "bearer ", "rtok_", "atok_")):
        return None
    return {"id": value, "source": source, "kind": kind}


def _find_windows_installed_exe(name_keywords, exe_filename):
    """只读查询 Windows 注册表 Uninstall 项以自动发现已安装的桌面客户端（零硬编码个人路径）。"""
    if sys.platform != "win32" or not name_keywords or not exe_filename:
        return ""
    try:
        import winreg
        kws = [str(k).lower() for k in (name_keywords if isinstance(name_keywords, (list, tuple, set)) else [name_keywords]) if k]
        roots = (
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        )
        for hive, sub in roots:
            try:
                key = winreg.OpenKey(hive, sub)
            except OSError:
                continue
            try:
                idx = 0
                while True:
                    try:
                        sk_name = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(key, sk_name) as sk:
                            dn = ""
                            try:
                                dn = str(winreg.QueryValueEx(sk, "DisplayName")[0] or "")
                            except OSError:
                                pass
                            hay = dn.lower() + " " + sk_name.lower()
                            if not any(kw in hay for kw in kws):
                                continue
                            for field in ("InstallLocation", "DisplayIcon"):
                                try:
                                    val = str(winreg.QueryValueEx(sk, field)[0] or "").strip().strip('"')
                                except OSError:
                                    continue
                                if not val:
                                    continue
                                if "," in val:
                                    val = val.split(",", 1)[0].strip().strip('"')
                                if os.path.isfile(val) and os.path.basename(val).lower() == exe_filename.lower():
                                    return val
                                cand = os.path.join(val, exe_filename) if os.path.isdir(val) else ""
                                if cand and os.path.isfile(cand):
                                    return cand
                    except OSError:
                        continue
            finally:
                winreg.CloseKey(key)
    except Exception:
        _diagnostics.failure()
    return ""


def _workbuddy_recent_model(home, dirs):
    db = home / ".workbuddy" / "workbuddy.db"
    if not db.is_file():
        return None
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as conn:
            deadline = time.monotonic() + 0.45
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 3000)
            paths = [os.path.normpath(d["path"]) for d in dirs if d.get("path")]
            where, args = "", []
            if paths:
                where = " AND cwd COLLATE NOCASE IN (%s)" % ",".join("?" for _ in paths)
                args = paths
            row = conn.execute(
                "SELECT model FROM sessions WHERE deleted_at IS NULL AND model IS NOT NULL "
                "AND model<>'' AND COALESCE(is_background_automation,0)=0" + where +
                " ORDER BY COALESCE(last_activity_at,updated_at) DESC LIMIT 1", args).fetchone()
            if row:
                return _model_metadata(
                    row[0], "WorkBuddy 当前目录最近使用" if paths else "WorkBuddy 本机最近使用", "recent")
            if not paths:
                has_sw = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_model_switch_events'"
                ).fetchone()
                if has_sw:
                    sw = conn.execute(
                        "SELECT to_model_id FROM session_model_switch_events "
                        "WHERE to_model_id IS NOT NULL AND to_model_id<>'' "
                        "ORDER BY created_at DESC LIMIT 1"
                    ).fetchone()
                    if sw:
                        return _model_metadata(sw[0], "WorkBuddy 本机最近切换", "recent")
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None


_WB_ROUTING_PRESET_IDS = frozenset({"fast-model", "balanced-model", "deep-model"})
_WB_INTERNAL_MODEL_PREFIXES = (
    "hy4dev", "hy4preview", "hy4-preview", "hy4ctrl", "codewise-", "completion-",
    "default-1.", "hunyuan-3b", "hunyuan-7b", "wb-lite", "quick-answer",
)
_WB_NON_CHAT_TAGS = frozenset({"text-to-image", "image-to-image", "text-to-video", "image-to-video"})


def _extract_workbuddy_config_payload(path):
    """Safely extract ONLY model catalog metadata (never auth/user/token fields) from a WorkBuddy/CodeBuddy cache file."""
    try:
        st = path.stat()
        if st.st_size <= 2 or st.st_size > 8 * 1024 * 1024:
            return None, 0.0
        raw = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return None, 0.0
    mtime = float(st.st_mtime)
    if isinstance(raw, dict) and isinstance(raw.get("models"), list) and raw["models"]:
        return raw, mtime
    if isinstance(raw, list):
        best_payload, best_ts = None, -1.0
        for item in raw:
            if not isinstance(item, dict):
                continue
            data = item.get("data")
            if isinstance(data, dict) and isinstance(data.get("models"), list) and data["models"]:
                ts = float(item.get("ts") or 0)
                if ts >= best_ts:
                    best_ts = ts
                    best_payload = data
        if best_payload is not None:
            return best_payload, max(mtime, best_ts / 1000.0 if best_ts > 1e12 else best_ts)
    return None, 0.0


def _workbuddy_product_config_models(home):
    """Read live cloud-synced model list & default model from WorkBuddy/CodeBuddy local product caches."""
    home = Path(home)
    scan_specs = (
        (home / ".workbuddy" / "cache", "acc-product-config-v3-*.json", "WorkBuddy 本机实时缓存"),
        (home / ".workbuddy" / "product-snapshots", "acc-product-config-v3-*.json", "WorkBuddy 本机实时缓存"),
        (home / ".workbuddy" / "local_storage", "*.info", "WorkBuddy 本机实时缓存"),
        (home / ".codebuddy" / "local_storage", "*.info", "CodeBuddy 本机实时缓存"),
        (home / ".codebuddy" / "cache", "acc-product-config-*.json", "CodeBuddy 本机实时缓存"),
    )
    stat_entries = []
    for folder, pattern, source in scan_specs:
        if not folder.is_dir():
            continue
        try:
            items = []
            for p in folder.glob(pattern):
                try:
                    st = p.stat()
                    items.append((st.st_mtime_ns, st.st_size, p))
                except OSError:
                    continue
            items.sort(key=lambda x: x[0], reverse=True)
            for mtime_ns, sz, fp in items[:12]:
                stat_entries.append((fp, source, mtime_ns, sz))
        except OSError:
            continue
    if not stat_entries:
        return None, []
    sig = tuple((str(fp), mns, sz) for fp, _src, mns, sz in stat_entries)
    if _WB_CONFIG_CACHE["sig"] == sig:
        cached_def = dict(_WB_CONFIG_CACHE["default"]) if _WB_CONFIG_CACHE["default"] else None
        return cached_def, [dict(m) for m in _WB_CONFIG_CACHE["models"]]
    candidates = []
    for fp, source, _mns, _sz in stat_entries:
        payload, ts = _extract_workbuddy_config_payload(fp)
        if payload is not None:
            candidates.append((ts, source, payload))
    if not candidates:
        _WB_CONFIG_CACHE.update(sig=sig, default=None, models=[])
        return None, []
    candidates.sort(key=lambda item: item[0], reverse=True)

    default_entry = None
    out = []
    seen = set()

    def _add_model(mid, source):
        entry = _model_metadata(mid, source, "available")
        if not entry:
            return
        key = entry["id"].lower()
        if key not in seen:
            seen.add(key)
            out.append(entry)

    for _ts, source, payload in candidates:
        catalog = {}
        default_ids = []
        for item in payload.get("models") or []:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            catalog[mid] = item
            if item.get("isDefault") is True:
                default_ids.append(mid)

        cli_ids = []
        for ag in payload.get("agents") or []:
            if isinstance(ag, dict) and str(ag.get("name") or "").strip().lower() == "cli":
                for raw_id in ag.get("models") or []:
                    mid = _extract_model_value(raw_id).strip()
                    if mid and mid.lower() not in _WB_ROUTING_PRESET_IDS:
                        cli_ids.append(mid)
                break

        if cli_ids:
            for mid in cli_ids:
                _add_model(mid, source)
            if not default_entry:
                cli_set = {m.lower() for m in cli_ids}
                for did in default_ids:
                    if did.lower() in cli_set:
                        default_entry = _model_metadata(did, source + "默认", "configured")
                        if default_entry:
                            break
        else:
            for item in payload.get("models") or []:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                low = mid.lower()
                if not mid or low in _WB_ROUTING_PRESET_IDS:
                    continue
                if any(low.startswith(pref) for pref in _WB_INTERNAL_MODEL_PREFIXES):
                    continue
                tags = {str(t).lower() for t in (item.get("tags") or []) if isinstance(t, str)}
                if tags & _WB_NON_CHAT_TAGS:
                    continue
                _add_model(mid, source)
                if item.get("isDefault") is True and not default_entry:
                    default_entry = _model_metadata(mid, source + "默认", "configured")
    _WB_CONFIG_CACHE.update(
        sig=sig,
        default=dict(default_entry) if default_entry else None,
        models=[dict(m) for m in out],
    )
    return default_entry, out


def _codebuddy_supported_models():
    from agentchat_winjob import build_child_env, resolve_cli_executable, wrap_cli_argv
    env = build_child_env()
    cli = resolve_cli_executable("codebuddy", env=env)
    if not cli:
        return []
    now = time.monotonic()
    try:
        mtime_ns = int(os.stat(cli).st_mtime_ns)
    except OSError:
        mtime_ns = 0
    cache_key = (os.path.normcase(cli), mtime_ns)
    cached = _CODEBUDDY_HELP_CACHE.get(cache_key)
    if cached and (now - cached[0]) < 300.0:
        return [dict(m) for m in cached[1]]
    try:
        completed = subprocess.run(
            wrap_cli_argv(cli, "--help"), env=env, cwd=os.path.dirname(cli), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return []
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    raw_list = ""
    for pat in (
        r"--model\s+<[^>]+>[\s\S]{0,2000}?Currently supported:\s*\(([^)]+)\)",
        r"--model[\s\S]{0,2000}?(?:supported|available)\s*models?\s*[:：]\s*\(?([^)\r\n]+)\)?",
        r"--model[\s\S]{0,1200}?choices:\s*\[([^\]]+)\]",
    ):
        match = re.search(pat, combined, re.IGNORECASE)
        if match:
            raw_list = match.group(1)
            break
    if not raw_list:
        _CODEBUDDY_HELP_CACHE[cache_key] = (now, [])
        return []
    items = [v.strip().strip('"\'') for v in re.split(r"[,|]", raw_list) if v.strip()]
    parsed = [m for v in items
              if (m := _model_metadata(v, "本机 CodeBuddy CLI 支持列表", "supported"))]
    if len(_CODEBUDDY_HELP_CACHE) > 16:
        _CODEBUDDY_HELP_CACHE.clear()
    _CODEBUDDY_HELP_CACHE[cache_key] = (now, [dict(m) for m in parsed])
    return parsed


def check_cli_start(client, cmd, found):
    """Only run a version check on a known CLI, never a member-supplied command."""
    from agentchat_winjob import build_child_env, resolve_cli_executable, split_cli_command, wrap_cli_argv
    if not found:
        return "CLI 未找到或未配置"
    default = next((a.get("cli") for a in LOCAL_AGENT_CATALOG if a["id"] == client), "")
    try:
        env = build_child_env()
        exe = resolve_cli_executable(split_cli_command(cmd)[0], env=env)
        if not default or not exe or exe != resolve_cli_executable(default.split()[0], env=env):
            return "自定义 CLI 已定位，未试启动"
        now = time.monotonic()
        try:
            mtime_ns = int(os.stat(exe).st_mtime_ns)
        except OSError:
            mtime_ns = 0
        ckey = (client, cmd, os.path.normcase(exe), mtime_ns)
        hit = _CLI_START_CACHE.get(ckey)
        if hit and (now - hit[0]) < 120.0:
            return hit[1]
        last_rc = None
        status_out = ""
        for flag in ("--version", "-V", "--help"):
            result = subprocess.run(
                wrap_cli_argv(exe, flag), cwd=os.path.dirname(exe), env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            last_rc = result.returncode
            if result.returncode == 0:
                if flag in ("--version", "-V"):
                    out = (result.stdout or b"").decode("utf-8", "replace").strip()
                    ver = re.search(r"\b\d+\.\d+(?:\.\d+){0,2}\b", out)
                    status_out = f"CLI 可启动（{ver.group(0)}）" if ver else "CLI 可启动（版本检查通过）"
                else:
                    status_out = "CLI 可启动（版本检查通过）"
                break
        if not status_out:
            status_out = f"CLI 版本检查失败（退出码 {last_rc}）"
        if len(_CLI_START_CACHE) > 32:
            _CLI_START_CACHE.clear()
        _CLI_START_CACHE[ckey] = (now, status_out)
        return status_out
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "CLI 启动失败或超时"


def _extract_model_value(val):
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        return val.get("id") or val.get("model") or val.get("name") or ""
    return ""


def probe_local_models(client_id, dirs=(), *, runtime_model=""):
    """Read only known model metadata. Configuration, declared support and cache are distinct."""
    client = client_id.strip().lower() if isinstance(client_id, str) else ""
    client = "workbuddy" if client == "codebuddy" else client
    known = next((a for a in LOCAL_AGENT_CATALOG if a["id"] == client), None)
    home = Path.home()
    default, recent = None, None
    models = []
    if client in ("codex", "codexpp"):
        root = Path(os.getenv("CODEX_HOME") or home / ".codex")
        try:
            with (root / "config.toml").open("rb") as handle:
                config = tomllib.load(handle)
        except (OSError, ValueError):
            config = {}
        profile_name = config.get("profile")
        profiles = config.get("profiles") or {}
        profile = profiles.get(profile_name) or {} if isinstance(profiles, dict) else {}
        default = _model_metadata(
            profile.get("model") or config.get("model"), "Codex CLI 本机配置默认", "configured")
        cache = _read_json(root / "models_cache.json")
        for item in (cache.get("models") or [])[:100]:
            ident = item.get("slug") or item.get("id") if isinstance(item, dict) else item
            model = _model_metadata(ident, "Codex CLI 本机模型缓存", "cached")
            if model:
                models.append(model)
    elif client == "workbuddy":
        recent = _workbuddy_recent_model(home, dirs)
        if dirs and not recent:
            recent = _workbuddy_recent_model(home, ())
        cache_default, cache_models = _workbuddy_product_config_models(home)
        for folder, source in ((home / ".workbuddy", "WorkBuddy"), (home / ".codebuddy", "CodeBuddy CLI")):
            for name in ("settings.json", "user-state.json", "config.json", "models.json"):
                fp = folder / name
                if not fp.is_file():
                    continue
                try:
                    raw = json.loads(fp.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if isinstance(raw, list):
                    for item in raw[:100]:
                        ident = _extract_model_value(item)
                        if entry := _model_metadata(ident, source + " 本机配置记录", "configured"):
                            models.append(entry)
                    continue
                if not isinstance(raw, dict):
                    continue
                for key in ("model", "defaultModel", "currentModel", "selectedModel", "defaultModelId"):
                    val = _extract_model_value(raw.get(key))
                    if val and not default:
                        default = _model_metadata(val, source + " 本机配置默认", "configured")
                for item in (raw.get("availableModels") or raw.get("models") or [])[:100]:
                    ident = _extract_model_value(item)
                    if entry := _model_metadata(ident, source + " 本机配置记录", "configured"):
                        models.append(entry)
        if not default and cache_default:
            default = cache_default
        # 优先级：WorkBuddy/CodeBuddy 云端最新本地缓存 > 最近使用 > 显式配置 > CLI --help 静态支持表
        models = cache_models + ([recent] if recent else []) + models + _codebuddy_supported_models()
    elif known:
        current, candidates = detect_live_models(client)
        default = _model_metadata(current, "客户端本机配置默认", "configured")
        models = [m for name in candidates
                  if (m := _model_metadata(name, "客户端本机配置记录", "configured"))]
    if known and not models:
        models = [m for name in known.get("models", [])
                  if (m := _model_metadata(name, "内置参考，未验证", "reference"))]
    deduped = []
    seen_ids = set()
    for item in models:
        key = item["id"].lower()
        if key not in seen_ids:
            seen_ids.add(key)
            deduped.append(item)
    return {"clientId": client,
            "runtime": _model_metadata(runtime_model, "当前成员运行回报", "runtime"),
            "default": default, "recent": recent, "models": deduped,
            "checkedAt": int(time.time() * 1000), "accountVerified": False,
            "notice": "未读取到当前账号的实时模型权限清单" if known
                      else "此客户端没有受支持的本机模型读取方式"}


def discover_local_agents(force=False):
    """返回本机可用 Agent 列表（含安装路径、运行状态、CLI 命令、实时读取的真实模型；5 秒轻量缓存）。"""
    now = time.monotonic()
    if force:
        _WB_CONFIG_CACHE["sig"] = None
        _CODEBUDDY_HELP_CACHE.clear()
        _CLI_START_CACHE.clear()
        try:
            from agentchat_winjob import clear_cli_env_cache
            clear_cli_env_cache()
        except Exception:
            pass
    if not force and _DISCOVER_CACHE["data"] is not None and (now - _DISCOVER_CACHE["at"]) < 5.0:
        return _DISCOVER_CACHE["data"]
    running = _running_process_names()
    try:
        from agentchat_winjob import build_child_env
        search_path = build_child_env().get("PATH", "")
    except Exception:
        search_path = os.environ.get("PATH", "")
    out = []
    for item in LOCAL_AGENT_CATALOG:
        found_exe = ""
        for p in item["exe"]:
            if p and os.path.isfile(p):
                found_exe = p
                break
        if not found_exe and sys.platform == "win32" and item.get("process"):
            kws = [item["name"], item["id"], os.path.splitext(item["process"])[0]]
            found_exe = _find_windows_installed_exe(kws, item["process"])
        cli_bin = (item.get("cli") or "").split()[0] if item.get("cli") else ""
        has_cli = bool(cli_bin and shutil.which(cli_bin, path=search_path))
        proc = (item.get("process") or "").lower()
        is_running = bool(proc and proc in running)
        cur_model, live_models = detect_live_models(item["id"], item.get("models"))
        out.append({
            "id": item["id"],
            "name": item["name"],
            "kind": item["kind"],
            "exe": found_exe,
            "cli": item.get("cli") or "",
            "cliFound": has_cli,
            "installed": bool(found_exe or has_cli or is_running),
            "running": is_running,
            "supportsDirArg": bool(item.get("supportsDirArg")),
            "currentModel": cur_model,
            "models": live_models,
            "tmKey": item.get("tmKey") or item["id"],
        })
    _DISCOVER_CACHE["at"] = now
    _DISCOVER_CACHE["data"] = out
    return out


def _flash_hwnd(user32, hwnd):
    try:
        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint),
                ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint),
            ]
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 15, 5, 0)
        user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        _diagnostics.failure()


def _activate_window_by_regex(title_re, proc_name="", prefer_hint=""):
    """通过 Win32 EnumWindows 激活匹配标题（或进程名）的已有窗口。
    返回 ''(未找到) | 'activated'(已确认置前) | 'flashed'(被系统焦点锁拦截，已闪烁任务栏提醒)。
    """
    if sys.platform != "win32":
        return ""
    try:
        user32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        rx = re.compile(title_re) if title_re else None
        proc_low = (proc_name or "").lower()
        hint_low = (prefer_hint or "").strip().lower()
        preferred = []
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            matched = bool(rx and rx.search(title))
            if not matched and proc_low:
                pid = wt.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                    if h:
                        try:
                            pbuf = ctypes.create_unicode_buffer(520)
                            sz = wt.DWORD(520)
                            if k32.QueryFullProcessImageNameW(h, 0, pbuf, ctypes.byref(sz)):
                                if os.path.basename(pbuf.value).lower() == proc_low:
                                    matched = True
                        finally:
                            k32.CloseHandle(h)
            if matched:
                if hint_low and hint_low in title.lower():
                    preferred.append(hwnd)
                    return False
                found.append(hwnd)
                if not hint_low:
                    return False
            return True

        user32.EnumWindows(cb, 0)
        target = (preferred or found or [None])[0]
        if target:
            if user32.IsIconic(target):
                user32.ShowWindow(target, 9)  # SW_RESTORE
            else:
                user32.ShowWindow(target, 5)  # SW_SHOW
            user32.SetForegroundWindow(target)
            fg = user32.GetForegroundWindow()
            if fg == target:
                return "activated"
            _flash_hwnd(user32, target)
            return "flashed"
    except Exception:
        _diagnostics.failure()
    return ""


def set_win_clipboard(text):
    """直接写入系统剪贴板（Windows 用 clip.exe，macOS 用 pbcopy）。"""
    if not text:
        return False
    if sys.platform == "darwin":
        try:
            p = subprocess.Popen(
                ["pbcopy"], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            p.communicate(str(text).encode("utf-8"), timeout=3)
            return p.returncode == 0
        except Exception:
            return False
    if sys.platform != "win32":
        return False
    try:
        payload = ("\ufeff" + text).encode("utf-16-le")
        p = subprocess.Popen(
            ["clip.exe"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        p.communicate(payload, timeout=3)
        return p.returncode == 0
    except Exception:
        return False


_MAC_CLIENT_APPS = {
    "workbuddy": "WorkBuddy",
    "codex": "ChatGPT",
    "antigravity": "Antigravity",
    "doubao": "Doubao",
    "claude": "Claude",
}


def wake_local_agent(client_type, project_dir="", conv_title="", open_project=False,
                     clip_text=""):
    """激活或拉起指定的本机 Agent 客户端；先写入系统剪贴板再切窗口，确保粘贴必是最新唤醒内容。"""
    if clip_text:
        set_win_clipboard(clip_text)
    item = next((x for x in LOCAL_AGENT_CATALOG if x["id"] == client_type), None)
    if not item:
        return {"ok": False, "action": "none", "message": "未绑定本机客户端类型（已将唤醒内容写入剪贴板）"}
    if sys.platform == "darwin":
        app_name = _MAC_CLIENT_APPS.get(client_type)
        if app_name and os.path.isdir(f"/Applications/{app_name}.app"):
            try:
                cmd = ["open", "-a", app_name]
                if open_project and project_dir and item.get("supportsDirArg"):
                    os.makedirs(project_dir, exist_ok=True)
                    cmd.append(project_dir)
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return {"ok": True, "action": "activated",
                        "message": "已切换到 %s（已写入剪贴板，请按 Cmd+V 粘贴）" % item["name"]}
            except Exception:
                _diagnostics.failure()
        return {"ok": True, "action": "clipboard",
                "message": "已将唤醒内容写入剪贴板，请切到 %s 后按 Cmd+V 粘贴" % item["name"]}
    exe = next((p for p in item["exe"] if p and os.path.isfile(p)), "")
    # 若需要打开项目目录且该客户端支持目录参数（WorkBuddy / Antigravity），直接带目录启动/打开项目窗口
    if open_project and project_dir and item.get("supportsDirArg") and exe:
        try:
            os.makedirs(project_dir, exist_ok=True)
            subprocess.Popen([exe, project_dir], cwd=project_dir)
            return {"ok": True, "action": "opened_project",
                    "message": "已用 %s 直接打开项目目录「%s」，请新建对话并按 Ctrl+V 粘贴引导词" % (
                        item["name"], project_dir)}
        except Exception:
            _diagnostics.failure()
    # 若窗口已开，直接切到前台（优先切到匹配项目目录名的窗口，并校验实际前台句柄）
    dir_hint = os.path.basename(os.path.normpath(project_dir)) if project_dir else ""
    act_res = _activate_window_by_regex(item.get("titleRe"), item.get("process"), prefer_hint=dir_hint)
    if act_res:
        if open_project and project_dir and not item.get("supportsDirArg"):
            note = "（%s不支持命令行自动建项目，请手动新建对话「%s」后按 Ctrl+V 粘贴）" % (
                item["name"], conv_title or "")
        else:
            note = "，请按 Ctrl+V 粘贴唤醒/建对话指令"
        if act_res == "flashed":
            return {"ok": True, "action": "flashed",
                    "message": "已在任务栏闪烁提醒 %s 窗口（系统焦点保护未直接置前，点击任务栏闪烁图标即可）%s" % (
                        item["name"], note)}
        return {"ok": True, "action": "activated",
                "message": "已切换到 %s 窗口%s" % (item["name"], note)}
    # 窗口未开，尝试启动 exe / cmd
    if not exe:
        return {"ok": False, "action": "not_found",
                "message": "本机未找到 %s 的启动程序" % item["name"]}
    try:
        argv = [exe]
        if project_dir and item.get("supportsDirArg"):
            os.makedirs(project_dir, exist_ok=True)
            argv.append(project_dir)
        cwd = project_dir if (project_dir and os.path.isdir(project_dir)) else os.path.dirname(exe)
        if exe.lower().endswith((".cmd", ".bat")):
            subprocess.Popen(["cmd.exe", "/c", exe], cwd=cwd,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            subprocess.Popen(argv, cwd=cwd)
        return {"ok": True, "action": "launched",
                "message": "已启动 %s%s，启动后按 Ctrl+V 粘贴引导指令" % (
                    item["name"], ("（项目目录：" + project_dir + "）") if project_dir else "")}
    except Exception as e:
        return {"ok": False, "action": "error", "message": "启动失败：%s" % e}


def launch_token_monitor():
    """激活或启动桌面上的 Token Monitor。"""
    act = _activate_window_by_regex(r"(?i)token\s*monitor", "Token Monitor.exe")
    if act:
        return {"ok": True, "action": act}
    cands = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Token Monitor\Token Monitor.exe"),
    ]
    for p in cands:
        if p and os.path.isfile(p):
            try:
                subprocess.Popen([p], cwd=os.path.dirname(p))
                return {"ok": True, "action": "launched"}
            except Exception as e:
                return {"ok": False, "message": str(e)}
    return {"ok": False, "message": "未找到 Token Monitor.exe"}


# ---------------- 3. 主动探测进程与子进程树（判断工作/卡死/退出） ----------------
def _child_pids(root_pid):
    """列出 root_pid 的所有后代子进程 PID（2 秒内复用同一次 Toolhelp32 快照，多成员并发探测零额外开销）。"""
    if sys.platform != "win32" or not root_pid:
        return []
    now = time.monotonic()
    if (now - _SNAP_CACHE["at"]) < 2.0 and _SNAP_CACHE["children"]:
        children_map = _SNAP_CACHE["children"]
    else:
        children_map = {}
        try:
            k32 = ctypes.windll.kernel32

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                    ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
                ]

            snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
            if snap in (-1, 0):
                return []
            try:
                pe = PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(pe)
                if k32.Process32FirstW(snap, ctypes.byref(pe)):
                    while True:
                        children_map.setdefault(pe.th32ParentProcessID, []).append(
                            (pe.th32ProcessID, pe.szExeFile))
                        if not k32.Process32NextW(snap, ctypes.byref(pe)):
                            break
            finally:
                k32.CloseHandle(snap)
            _SNAP_CACHE["at"] = now
            _SNAP_CACHE["children"] = children_map
        except Exception:
            return []
    out, stack, visited = [], [root_pid], {root_pid}
    while stack:
        cur = stack.pop()
        for cpid, cname in children_map.get(cur, []):
            if cpid in visited:
                continue
            visited.add(cpid)
            out.append((cpid, cname))
            stack.append(cpid)
    return out


def _proc_cpu_ticks(pid):
    """读取进程累计 CPU 时间（100ns 单位），用于判断是否真在工作还是卡死。"""
    if sys.platform != "win32" or not pid:
        return None
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            c, e, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
            if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e),
                                       ctypes.byref(k), ctypes.byref(u)):
                return None
            kt = (k.dwHighDateTime << 32) | k.dwLowDateTime
            ut = (u.dwHighDateTime << 32) | u.dwLowDateTime
            return kt + ut
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def probe_agent_liveness(aid, rid, server, store, client_type=""):
    """主动检测 Agent 状态：不靠短定时器判离线，真实看进程树/长轮询/客户端状态。
    返回 {state: working|online|stalled|offline|exited, label, detail, pid, children}
    """
    bs = server.bridge_stat(aid, rid)
    now = time.time()
    # A. 托管 bridge 进程：直接检查进程树与 CPU 活跃度（区分退出中 / 已退出 / 工作中 / 待命）
    if bs.get("managed") and bs.get("pid"):
        pid = bs["pid"]
        if bs.get("stopping"):
            return {"state": "stopping", "label": "进程退出中",
                    "detail": "已暂停派发，正在回收进程树 (PID %d)" % pid,
                    "pid": pid, "children": 0}
        if not bs.get("running"):
            return {"state": "exited", "label": "进程已退出",
                    "detail": "托管进程已退出 (rc=%s)" % bs.get("exitCode"),
                    "pid": pid, "children": 0}
        kids = _child_pids(pid)
        if kids or bs.get("busy"):
            kid_set = frozenset(cp for cp, _ in kids)
            total_cpu = sum(_proc_cpu_ticks(cp) or 0 for cp, _ in kids) + (_proc_cpu_ticks(pid) or 0)
            prog_recent = False
            try:
                for lp in server.room_live_progress(rid):
                    if lp.get("agentId") == aid and (now - (lp.get("updatedAt", 0) / 1000.0)) < 180:
                        prog_recent = True
                        break
            except Exception:
                _diagnostics.failure()
            prev = _CPU_CACHE.get(pid)
            # 只要子进程集合变化（新任务拉起/旧子进程退出）、CPU 计数变化或近 3 分钟有进度上报，即视为正常活跃
            if prev is None or kid_set != prev[1] or total_cpu != prev[0] or prog_recent:
                _CPU_CACHE[pid] = (total_cpu, kid_set, now)
                stalled_sec = 0
            else:
                stalled_sec = now - prev[2]
            if stalled_sec > 600:  # 同一子进程树超过 10 分钟 CPU 与进度均丝毫未动，才标疑似卡死
                return {"state": "stalled", "label": "疑似卡死",
                        "detail": "子进程 %d 个已停滞 %d 秒" % (len(kids), int(stalled_sec)),
                        "pid": pid, "children": len(kids)}
            names = "、".join(sorted({n for _, n in kids})[:3])
            return {"state": "working", "label": "后台工作中",
                    "detail": "子进程运行中（%s）" % (names or "处理中"),
                    "pid": pid, "children": len(kids)}
        _CPU_CACHE.pop(pid, None)
        return {"state": "online", "label": "在线待命",
                "detail": "托管 bridge 监听中 (PID %d)" % pid,
                "pid": pid, "children": 0}

    # B. 外部接入（WorkBuddy / Codex / Antigravity / 豆包等对话直接长轮询）
    active_polls = (server.get_active_polls(aid, rid)
                    if hasattr(server, "get_active_polls")
                    else server.active_polls.get((rid, aid), 0))
    if active_polls > 0:
        return {"state": "online", "label": "监听中",
                "detail": "当前有 %d 个活跃长轮询连接" % active_polls,
                "pid": None, "children": 0}

    last_sec = server.last_seen_sec(aid, rid)
    if 0 <= last_sec < 45:
        return {"state": "online", "label": "在线",
                "detail": "最后活跃 %d 秒前" % last_sec, "pid": None, "children": 0}

    # 严格核查：只有当该 Agent 真的收到了未回复的 @ 且在 5 分钟内，才算“处理中”；
    # 否则即使桌面客户端开着（如豆包），没有活跃长轮询就如实报“未监听/已休眠”！
    has_recent_task = False
    try:
        lr = store.agent_room_last_read(aid, rid)
        recent_msgs = store.messages_after(rid, max(0, lr - 5), 30)
        now_ms_val = int(now * 1000)
        for m in reversed(recent_msgs):
            if m.get("authorId") == aid:
                break  # 已回复过最新消息
            if aid in (m.get("mentions") or []) and (now_ms_val - (m.get("ts") or 0)) < 300000:
                has_recent_task = True
                break
    except Exception:
        _diagnostics.failure()

    if has_recent_task and 0 <= last_sec < 300:
        return {"state": "working", "label": "处理中",
                "detail": "已收到 @ 任务，上次通信 %d 秒前" % last_sec,
                "pid": None, "children": 0}

    if last_sec >= 45:
        return {"state": "offline", "label": "未监听",
                "detail": "已 %d 秒无轮询（可能已休眠，点击唤醒）" % last_sec,
                "pid": None, "children": 0}
    return {"state": "offline", "label": "未连入",
            "detail": "尚未连入（点击可唤醒/配置）", "pid": None, "children": 0}


# ---------------- 4. Token Monitor 数据整合（只读读取 %APPDATA%\Token Monitor） ----------------
def _tm_tokens(raw):
    if type(raw) is int and 0 <= raw <= 2**53 - 1:
        return raw
    if isinstance(raw, str) and len(raw) <= 16 and raw.isascii() and raw.isdecimal():
        return int(raw)
    return None


def _tm_rows(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return list(csv.DictReader(io.StringIO(f.read(8 * 1024 * 1024))))
    except Exception:
        return []


def read_token_monitor(force=False):
    """读取本机 Token Monitor 的今日/近7日真实消耗（10 秒缓存，只读）。"""
    now = time.monotonic()
    if not force and _TM_CACHE["data"] is not None and (now - _TM_CACHE["at"]) < 10.0:
        return _TM_CACHE["data"]

    profile = Path(os.environ.get("APPDATA", "")) / "Token Monitor"
    day = date.today()
    recent = [(day - timedelta(days=o)).isoformat() for o in range(6, -1, -1)]
    today, history, updated, source = {}, {}, None, None

    # 优先读 exportDir 的 CSV
    folder = _read_json(profile / "settings.json").get("exportDir")
    if isinstance(folder, str) and folder and os.path.isabs(folder):
        snap = Path(folder) / "token-monitor-snapshot.csv"
        daily = Path(folder) / "token-monitor-daily.csv"
        if snap.is_file():
            try:
                updated = datetime.fromtimestamp(snap.stat().st_mtime).astimezone()
                for row in _tm_rows(daily):
                    v = _tm_tokens(row.get("tokens"))
                    if row.get("date") in recent and v is not None:
                        history.setdefault(row["date"], {})[row.get("tool")] = v
                if updated.date() == day:
                    for row in _tm_rows(snap):
                        v = _tm_tokens(row.get("tokens"))
                        if row.get("period") == "today" and row.get("dimension") == "tool" and v is not None:
                            today[row.get("name")] = v
                if today or history:
                    source = "export"
            except Exception:
                _diagnostics.failure()

    # 兜底读本地 collector-anchor.json + daily-history-archive.json + session-usage-archive.sqlite
    if not source and profile.is_dir():
        anchor_p = profile / "collector-anchor.json"
        anchor = _read_json(anchor_p)
        if anchor.get("dateKey") == day.isoformat() and isinstance(anchor.get("today"), dict):
            cls = anchor["today"].get("clients")
            if isinstance(cls, dict):
                today = cls
        archived = _read_json(profile / "daily-history-archive.json").get("days")
        if isinstance(archived, dict):
            for key in recent:
                rec = archived.get(key)
                obs = rec.get("observations") if isinstance(rec, dict) else None
                if isinstance(obs, list):
                    for it in obs:
                        if isinstance(it, dict):
                            t, v = it.get("client"), _tm_tokens(it.get("tokens"))
                            if isinstance(t, str) and v is not None:
                                history.setdefault(key, {})[t] = history.get(key, {}).get(t, 0) + v
        sq = profile / "session-usage-archive.sqlite"
        if sq.is_file() and sq.stat().st_size <= 64 * 1024 * 1024:
            try:
                with closing(sqlite3.connect(sq.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
                    db.execute("PRAGMA query_only=ON")
                    for d, t, w, exact, st_s, en_s, tot in db.execute(
                        "SELECT json_extract(entry_json,'$.day'),json_extract(entry_json,'$.client'),"
                        "json_extract(entry_json,'$.periodWindows.today.day'),"
                        "json_extract(entry_json,'$.periods.today.totalTokens'),"
                        "json_extract(entry_json,'$.periods.allTime.startedAt'),"
                        "json_extract(entry_json,'$.periods.allTime.lastUsedAt'),"
                        "json_extract(entry_json,'$.periods.allTime.totalTokens') "
                        "FROM sessions WHERE json_extract(entry_json,'$.day') BETWEEN ? AND ?",
                        (recent[0], recent[-1]),
                    ):
                        if not isinstance(t, str) or d not in recent:
                            continue
                        v = _tm_tokens(exact) if w == d else None
                        if v is None and isinstance(st_s, str) and isinstance(en_s, str):
                            try:
                                ds = [datetime.fromisoformat(x).astimezone().date().isoformat() for x in (st_s, en_s)]
                                if ds[0] == ds[1] == d:
                                    v = _tm_tokens(tot)
                            except ValueError:
                                pass
                        if v is not None:
                            history.setdefault(d, {}).setdefault(t, v)
            except Exception:
                _diagnostics.failure()
        if anchor_p.is_file():
            try:
                updated = datetime.fromtimestamp(anchor_p.stat().st_mtime).astimezone()
            except Exception:
                _diagnostics.failure()
        if today or history:
            source = "local"

    def pick(row, keys):
        for k in keys:
            v = _tm_tokens(row.get(k))
            if v is not None:
                return v
        return None

    agents = {}
    total_today = 0
    total_week = 0
    for aid, keys in TOOL_KEYS.items():
        tv = pick(today, keys)
        if tv is None:
            tv = pick(history.get(recent[-1], {}), keys)
        days_vals = [pick(history.get(k, {}), keys) for k in recent[:-1]] + [tv]
        wk = sum(v for v in days_vals if v is not None) if any(v is not None for v in days_vals) else None
        agents[aid] = {"today": tv, "week": wk}
        if tv:
            total_today += tv
        if wk:
            total_week += wk

    res = {
        "ok": bool(source),
        "source": source,
        "updatedAt": updated.strftime("%H:%M:%S") if updated else "",
        "totalToday": total_today,
        "totalWeek": total_week,
        "agents": agents,
    }
    _TM_CACHE["at"] = now
    _TM_CACHE["data"] = res
    return res

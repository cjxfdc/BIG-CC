# -*- coding: utf-8 -*-
"""AgentChat 桌面版核心：SQLite 存储 + 内嵌 HTTP API 服务。

契约与旧 server.js 保持一致（/api/pair、/api/me、/api/rooms、
/api/messages、/api/stream、/api/human/*），另加桌面服务标记
GET /api/desktop/ping 用于区分新旧服务。
- 存储：单个 SQLite 库（本地持久化），旧 JSON/JSONL 首次只读迁移，原文件不改。
- /api/human/* 仅允许 127.0.0.1（本机边界）。
- 邀请带角色：每房间每成员一个角色；预设或自定义角色。
"""
import agentchat_log as _diagnostics
import base64
import agentchat_auth as vault
import agentchat_security as security
from contextlib import nullcontext
import hashlib
import json
import mimetypes
import os
import re
import secrets
import socket
from agentchat_db import ThreadDatabase
import subprocess
import sys
import threading
import time
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from agentchat_dispatch import (
    DispatchEngine,
    VALID_POLL_TIMEOUTS,
    _is_default_lead_role,
    ensure_dispatch_schema,
)
from agentchat_artifacts import Artifacts, ArtifactError, ensure_artifacts_schema
from agentchat_mobile import MobileError, MobileGateway, ensure_mobile_schema
import agentchat_delivery as delivery
from agentchat_collaboration import Collaboration, CollaborationError, ensure_collaboration_schema
from agentchat_workbench import read_jobs

from agentchat_config import (
    CLI_CLIENT_PRESETS,
    HUMAN_ID,
    ORG_TEMPLATES,
    PAGE_SIZE,
    PRESET_ROLES,
    ROLE_CATEGORIES,
    ROOM_MODES,
    ROOM_MODE_MAP,
    SYSTEM_ID,
    UI_DIR,
    __author__,
    __copyright__,
    __owner_enc__,
    __owner_id__,
    __owner_sig__,
    custom_mode_from_body,
    now_ms,
    room_mode_info,
)
from agentchat_store import Store


COLLAB_RULE = (
    "【多角色协作、成果呈现与单一收口铁律】"
    "1) 其他成员默认只在被 @ 时才会唤醒，需要某位同事接力/核对/配合时，请在正文里显式 @对方完整名字（单点）或 @角色名（同角色群发）。"
    "2) 严禁滥用 @我！仅在「需要人类拍板决策」「需要人类提供材料/授权」「由核心牵头角色正式交付最终成果或最终结论」「牵头人核查发现被派单角色离线、未启动、未接入、已暂停或迟迟未响应，需人类协助唤醒」这 4 种场景才允许写 @我；"
    "辅助角色（资料员/核对员/书记员等）完成本职工作后只 @ 牵头角色或下一棒，禁止抢先 @我。"
    "牵头人在发布任务或分工前应先核对群内角色实时在岗状态（可查看 members 列表或调用 GET /api/room_status），若所需角色不在岗或派单后迟迟无响应，应立即核查其状态并 @我 提醒唤醒。"
    "3) 【成果呈现规范】交付最终结论或成果时，必须按常规 Agent 成果格式清晰呈现："
    "先给「核心结论」，紧接着必须给出「成果文件链接」（写完整绝对路径或 Markdown 链接如 `[文件名](file:///H:/完整路径/文件名.docx)`，方便人类一键直达打开），最后列关键变更或待拍板项。"
    "4) 【终稿单一收口与静默闭环】最终成果与结论由核心牵头角色（如主笔/负责人）统一收口并 @我 交付，正文引用同事时只写名字不加 @；"
    "一旦群内出现向 @我 交付的最终结论，其余所有角色必须保持静默，严禁再发“收到/同意/已闭环”附和或另提新观点，直至人类发出新指令！"
    "5) 请把可公开的进展摘要（不含私密推理和凭据）同步给人类（请省略敏感信息）："
    "执行中可多次调用 POST /api/progress 上报 step 与 thought（可带 append:true 增量追加）；"
    "正式回帖 POST /api/messages 时请在 thought 字段附上核查要点与依据，正文 text 保持精炼结论。"
    "6) 【文件存放铁律（严禁污染根目录与原文件）】在任意映射本机目录开展工作时，新产生的中间文件与成果严禁放在映射目录根目录，也严禁覆盖原文件（除非人类明确点名原地修改某特定文件）；"
    "全部统一放入该映射目录下的「中间文件和成果」文件夹内分类存放：中间文件（草稿/过程稿/核对表/临时数据/脚本等）存入「中间文件和成果/中间文件/」，正式交付成果存入「中间文件和成果/成果/」。"
)


_FINAL_DELIVERY_RE = re.compile(
    r"最终成果|最终结论|终稿|最终版|定稿|验收通过|正式交付|交付成果|成果交付|成果清单|交付清单|最终收口|汇总交付",
    re.I,
)
_FINAL_NEGATION_RE = re.compile(
    r"还没有终稿|还没终稿|没有终稿|无终稿|未定稿|尚未完成|还未完成|待确认|尚待确认|不要锁定|请勿锁定|暂不锁定|勿锁|尚待选择|待选择|请拍板|待您拍板|待你拍板|进度汇报|正在核对|初稿|草稿",
    re.I,
)
_DECISION_REQUEST_RE = re.compile(
    r"请拍板|待您拍板|待你拍板|尚待选择|请决策|请确认方案|待确认方案|请定夺",
    re.I,
)


def _detect_final_delivery_intent(text):
    """纯提示性质的意图分类：拆开「申请拍板 / 候选终稿 / 汇报进度」，绝不据此自动锁群或取消任何任务。"""
    s = str(text or "")
    cleaned = re.sub(r"[（(][^）)\n]{0,24}@(?:我|人类|老板)[^）)\n]{0,24}[）)]", "", s)
    has_human_mention = bool(re.search(
        r"(?:^|[\s，。！？,.:;；：\*_])@(?:我|人类|老板)(?=$|[\s，。！？,.:;；：\*_])",
        cleaned, re.I,
    ))
    if not has_human_mention:
        return ""
    if _DECISION_REQUEST_RE.search(cleaned):
        return "decision_request"
    if _FINAL_NEGATION_RE.search(cleaned):
        return "progress_report"
    if _FINAL_DELIVERY_RE.search(cleaned):
        return "final_candidate"
    return "progress_report"


def _is_final_delivery_to_human(text, explicit_flag=False):
    """终稿锁群必须来自有权限的明确交付标记或人工结构化确认；普通文本关键词绝不自动锁群。"""
    return bool(explicit_flag)


def _normalize_win_quotes(path_str):
    """将 Agent 误写的 ASCII 英文直引号 \"...\" 还原为 Windows 中文弯引号 “...”（NTFS 路径不允许 ASCII 直引号）。"""
    s = str(path_str or "")
    if '"' not in s:
        return s
    return re.sub(r'"([^"\\/\r\n]+)"', r'“\1”', s)


from agentchat_files import resolve as _resolve_local_file
import agentchat_files as files
from agentchat_events import Events
from agentchat_refresh import Snapshots, Diagnostics, pending_mentions


def _strip_thought(msgs):
    """下发给其他 Agent 的消息剥离 thought 字段，避免思考过程消耗其他 Agent 的 token。"""
    out = []
    for m in msgs or []:
        if "thought" in m:
            c = dict(m)
            c.pop("thought", None)
            out.append(c)
        else:
            out.append(m)
    return out


def parse_mentions_detailed(text, members):
    """解析可执行正文中的 @ 点名，区分引用/代码区，支持 Markdown 加粗/斜体/列表格式。
    返回: {
      "ids": [agent_id, ...],
      "matched": [{"agentId", "name", "token", "matchType"}],
      "unmatched": [{"token", "reasonCode", "reason", "candidates": [{"agentId", "name", "role"}]}]
    }
    """
    ids = []
    matched = []
    unmatched = []
    members = list(members or [])
    raw = str(text or "").replace("＠", "@")
    # 1) 剥离不可执行区域：围栏代码块、引用行、行内代码、引号内容、邮箱中的 @
    body = re.sub(r"(?ms)^\s*(?:\x60{3}|~~~).*?(?:^\s*(?:\x60{3}|~~~)|\Z)", " ", raw)
    body = re.sub(r'(?m)^\s*(?:>|＞|引用[：:]).*$|\x60[^\x60\n]*\x60|“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"', " ", body)
    body = re.sub(r"(?<=[A-Za-z0-9._%+-])@", " ", body)
    # 2) 解包包含 @ 的 Markdown 加粗/斜体标记（保留普通列表前缀与标点分隔）
    body = re.sub(r"\*\*([^*\n]*@[^*\n]*)\*\*", r" \1 ", body)
    body = re.sub(r"(?<![A-Za-z0-9_])__([^_\n]*@[^_\n]*)__(?![A-Za-z0-9_])", r" \1 ", body)
    body = re.sub(r"(?<!\*)\*([^*\n]*@[^*\n]*)\*(?!\*)", r" \1 ", body)
    body = re.sub(r"(?<![A-Za-z0-9_])_([^_\n]*@[^_\n]*)_(?![A-Za-z0-9_])", r" \1 ", body)
    body = re.sub(r"@\*\*([^*\n]+)\*\*", r"@\1 ", body)
    # 列表前导符号（- / * / + / • / 1.）不阻断 @ 识别
    body = re.sub(r"(?m)^\s*(?:[-*+•·]|\d+[.)、])\s+(?=@)", " ", body)

    boundary = r"(?=$|[\s、，。！？,.:;；：)\]）】（(【/@！!?…\*])"
    if re.search(r"@(?:all|全体|所有人)" + boundary, body, re.I):
        all_ids = [m["id"] for m in members]
        all_matched = [{"agentId": m["id"], "name": m.get("name", ""), "token": "@all", "matchType": "all"} for m in members]
        return {"ids": all_ids, "matched": all_matched, "unmatched": []}

    remaining = body
    # 屏蔽人类称呼（@我 / @人类 / @老板），避免误报未匹配
    remaining = re.sub(r"@(?:我|人类|老板)" + boundary, " ", remaining, flags=re.I)

    def _add_match(m, token, match_type):
        if m["id"] not in ids:
            ids.append(m["id"])
            matched.append({"agentId": m["id"], "name": m.get("name", ""), "token": token, "matchType": match_type})

    # 3) 按成员完整名称从长到短精准匹配，并将已命中的 @ 片段遮蔽
    named = sorted(
        [m for m in members if (m.get("name") or "").strip()],
        key=lambda m: len((m.get("name") or "").strip()),
        reverse=True,
    )
    for m in named:
        nm = (m.get("name") or "").strip()
        pat = re.escape(nm).replace(r"\-", r"[\-\s_]")
        rx = re.compile("@" + pat + boundary, re.I)
        hit = rx.search(remaining)
        if hit:
            _add_match(m, hit.group(0), "exact_name")
            remaining = rx.sub(" ", remaining)

    # 4) 按角色名从长到短匹配（独立角色名命中该角色所有成员）
    role_groups = {}
    for m in members:
        role = (m.get("role") or "").strip()
        if role:
            role_groups.setdefault(role, []).append(m)
    for role in sorted(role_groups.keys(), key=len, reverse=True):
        rx = re.compile("@" + re.escape(role) + boundary, re.I)
        hit = rx.search(remaining)
        if hit:
            for m in role_groups[role]:
                _add_match(m, hit.group(0), "role")
            remaining = rx.sub(" ", remaining)

    # 5) 连字符分段别名：唯一别名直接命中；冲突别名不猜测群发，转为待用户确认候选
    if "@" in remaining:
        tok_map = {}
        for m in members:
            for part in re.split(r"[\-\s_/·]+", (m.get("name") or "").strip()):
                p = part.strip()
                if len(p) >= 2:
                    tok_map.setdefault(p.lower(), []).append(m)
        role_lowers = {r.lower() for r in role_groups.keys()}
        for tok in sorted(tok_map.keys(), key=len, reverse=True):
            if tok in role_lowers:
                continue
            uniq_m = []
            seen_mid = set()
            for m in tok_map[tok]:
                if m["id"] not in seen_mid:
                    seen_mid.add(m["id"])
                    uniq_m.append(m)
            rx = re.compile("@" + re.escape(tok) + boundary, re.I)
            hit = rx.search(remaining)
            if not hit:
                continue
            if len(uniq_m) == 1:
                _add_match(uniq_m[0], hit.group(0), "unique_alias")
            else:
                unmatched.append({
                    "token": hit.group(0),
                    "reasonCode": "alias_conflict",
                    "reason": "别名存在多位匹配成员，请确认目标后补派",
                    "candidates": [{"agentId": x["id"], "name": x.get("name", ""), "role": x.get("role", "")} for x in uniq_m],
                })
            remaining = rx.sub(" ", remaining)

    # 6) 支持 @1、@2、@3 按本群成员序号快捷点名
    def _num_sub(match):
        idx = int(match.group(1))
        if 1 <= idx <= len(members):
            _add_match(members[idx - 1], match.group(0), "index")
            return " "
        return match.group(0)
    remaining = re.sub(r"@(\d{1,6})" + boundary, _num_sub, remaining)

    # 7) 检查剩余未匹配的 @ 片段（如紧连中文 @审核员请核对 或未知成员名），绝不猜测式群发
    if "@" in remaining:
        seen_unmatched = set()
        for hit in re.finditer(r"@([^\s、，。！？,.:;；：)\]）】（(【/@！!?…\*]+)", remaining):
            raw_tok = hit.group(1).strip()
            if not raw_tok:
                continue
            if raw_tok in ("我", "人类", "老板") or raw_tok.startswith(("我", "人类", "老板")) and len(raw_tok) <= 2:
                continue
            full_tok = "@" + raw_tok
            if full_tok in seen_unmatched:
                continue
            seen_unmatched.add(full_tok)
            # 检测是否因紧连中文导致无法可靠分词
            prefix_cands = []
            seen_cid = set()
            raw_low = raw_tok.lower()
            for m in named:
                nm = (m.get("name") or "").strip()
                if nm and len(raw_tok) > len(nm) and raw_low.startswith(nm.lower()):
                    if m["id"] not in seen_cid:
                        seen_cid.add(m["id"])
                        prefix_cands.append({"agentId": m["id"], "name": nm, "role": m.get("role", "")})
            for role in sorted(role_groups.keys(), key=len, reverse=True):
                if len(raw_tok) > len(role) and raw_low.startswith(role.lower()):
                    for m in role_groups[role]:
                        if m["id"] not in seen_cid:
                            seen_cid.add(m["id"])
                            prefix_cands.append({"agentId": m["id"], "name": m.get("name", ""), "role": role})
            if prefix_cands:
                unmatched.append({
                    "token": full_tok,
                    "reasonCode": "tight_chinese_boundary",
                    "reason": "紧连中文无法可靠分词，请确认目标后补派",
                    "candidates": prefix_cands,
                })
            else:
                unmatched.append({
                    "token": full_tok,
                    "reasonCode": "unknown_member",
                    "reason": "未匹配到群内成员或角色",
                    "candidates": [],
                })

    return {"ids": ids, "matched": matched, "unmatched": unmatched}


def parse_mentions(text, members):
    """支持 @完整成员名、@角色名、Markdown 加粗/斜体点名、唯一别名、@1/@2、@all/@全体/@所有人。"""
    return parse_mentions_detailed(text, members)["ids"]


class AgentChatServer:
    """内嵌 HTTP 服务（线程安全，事件驱动长轮询）。"""

    def __init__(self, store, host="127.0.0.1", port=0):
        self.store = store
        self.host = host
        self.cond = threading.Condition()
        # Only queue changes with no new message need this extra wakeup.
        self._queue_epochs = {}
        self._wake_lock = threading.Lock()
        self._waking = {}
        self.events = Events()
        self.snapshots = Snapshots()
        self.probes = Diagnostics(self)
        self.model_checks = {}
        self.seen = {}           # (rid, agentId) -> last active ts
        self.active_polls = {}   # (rid, agentId) -> 当前挂起中的长轮询连接数
        self.bridge_status = {}  # (rid, agentId) -> {room,queued,busy,at,mode}
        self.live_progress = {}  # (rid, agentId) -> 实时思考与工作步骤（仅展示给人类，完成后折叠进气泡）
        self.final_deliveries = {}  # rid -> {seq, by, at} 终稿已向@我交付锁（人类发言后自动解除）
        self.pipelines = {}      # rid -> {queue:[aid], current:aid, names:{}, step, total, prompt}
        self.ended_rooms = set(store.ended_room_ids())  # 持久化恢复已结束空间
        self.renew_launch()
        self.session_token = secrets.token_hex(24)      # 桌面 UI 会话防伪凭据
        self.closing = False     # 服务正在关闭，唤醒所有长轮询并通知 stop:true
        self.runner = None       # BridgeRunner（main 注入，桌面端一键挂机）
        self.updates = None
        self.update_test_exit = None
        self.show_window_cb = None  # 桌面端回调：从系统托盘恢复主窗口
        self.port = port
        self.httpd = None
        self.security = security.Channels(self)
        self.mobile = MobileGateway(self, UI_DIR)
        if hasattr(store, "dispatch"):
            try:
                store.dispatch.recover_on_startup()
            except Exception:
                _diagnostics.failure()
        from agentchat_lead_patrol import LeadPatrol
        self.lead_patrol = LeadPatrol(self)
        self.lead_patrol.start()

    def renew_launch(self):
        with self.cond:
            self.launch_code = secrets.token_urlsafe(32)
            self.launch_deadline = time.monotonic() + 120
            return self.launch_code

    def mark_closing(self):
        self.security.flush()
        self.events.close()
        self.probes.close()
        self.closing = True
        if getattr(self, "lead_patrol", None):
            try:
                self.lead_patrol.close()
            except Exception:
                _diagnostics.failure()
        with self.cond:
            self.cond.notify_all()
        if getattr(self, "mobile", None):
            try:
                self.mobile.disable(revoke_all=False)
            except Exception:
                _diagnostics.failure()

    def mark_final_delivery(self, rid, seq, agent_name):
        if not rid:
            return
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE rooms SET final_delivery_seq=?, final_delivery_by=? WHERE id=?",
                (int(seq or 0), str(agent_name or ""), rid))
            self.store.dispatch._invalidate_in_tx("room", rid=rid, reason="final_delivery_locked")
            self.store.conn.commit()
        with self.cond:
            self.final_deliveries[rid] = {
                "seq": int(seq or 0), "by": str(agent_name or ""),
                "at": now_ms(),
            }
            self.cond.notify_all()

    def clear_final_delivery(self, rid):
        if not rid:
            return
        info = self.store.dispatch.room_round_info(rid)
        if info and info.get("finalDeliverySeq", 0) > 0:
            self.store.dispatch.unlock_round(rid, reason="human_unlock")
        with self.cond:
            self.final_deliveries.pop(rid, None)

    def get_final_delivery(self, rid):
        if not rid:
            return None
        info = self.store.dispatch.room_round_info(rid)
        if info and info.get("finalDeliverySeq", 0) > 0:
            return {"seq": info["finalDeliverySeq"], "by": info["finalDeliveryBy"]}
        return None

    def notify_push_pending(self, rid):
        """严格在 SQLite commit() 之后发送脱敏的 push_pending SSE 计数事件。"""
        if not rid or not self.events.subscribed(rid):
            return
        try:
            snap = self.store.dispatch.list_push_items(rid)
            ev = {
                "type": "push_pending",
                "roomId": rid,
                "snapshotSeq": snap["snapshotSeq"],
                "pendingCount": len(snap["pendingItems"]),
                "unknownCount": len(snap["unknownItems"]),
            }
            self.events.publish(rid,ev)
        except Exception:
            _diagnostics.failure()

    def update_progress(self, rid, aid, agent_name, role="", step="",
                        thought="", status="working", phase="thinking",
                        steps=None, append=False, job_id="", attempt_id=""):
        """记录 Agent 实时思考/工作过程并广播 SSE 进度事件（按四元组隔离，不污染其他 Agent 上下文）。"""
        key = (rid, aid, str(job_id or ""), str(attempt_id or ""))
        now = time.time()
        with self.cond:
            if status in ("clear", "done", "idle"):
                removed = self.live_progress.pop(key, None) is not None
            else:
                rec = self.live_progress.get(key)
                if not rec or (now - rec.get("updatedAt", 0)) > 300:
                    rec = {
                        "agentId": aid, "agentName": agent_name,
                        "role": role or "", "phase": phase or "thinking",
                        "jobId": str(job_id or ""), "attemptId": str(attempt_id or ""),
                        "summary": "", "thought": "", "steps": [],
                        "startedAt": int(now * 1000), "updatedAt": now,
                    }
                    self.live_progress[key] = rec
                rec["agentName"] = agent_name or rec["agentName"]
                if role:
                    rec["role"] = role
                if phase:
                    rec["phase"] = phase[:32]
                if isinstance(steps, list) and steps:
                    norm_steps = []
                    for item in steps[-120:]:
                        if isinstance(item, dict):
                            st = str(item.get("text") or "").strip()[:400]
                            if st:
                                norm_steps.append({"ts": int(item.get("ts") or int(now * 1000)), "text": st})
                        else:
                            st = str(item or "").strip()[:400]
                            if st:
                                norm_steps.append({"ts": int(now * 1000), "text": st})
                    if norm_steps:
                        rec["steps"] = norm_steps[-120:]
                step_txt = (step or "").strip()[:400]
                if step_txt:
                    rec["summary"] = step_txt
                    if not rec["steps"] or rec["steps"][-1].get("text") != step_txt:
                        rec["steps"].append({"ts": int(now * 1000), "text": step_txt})
                        if len(rec["steps"]) > 120:
                            rec["steps"] = rec["steps"][-120:]
                if thought:
                    t_new = str(thought).strip()
                    if t_new:
                        if append and rec.get("thought"):
                            combined = rec["thought"] + "\n" + t_new
                            rec["thought"] = combined[-50000:]
                        else:
                            rec["thought"] = t_new[-50000:]
                        if not rec["summary"]:
                            rec["summary"] = t_new.splitlines()[-1][:140]
                rec["updatedAt"] = now
                removed = True
        if removed:
            self.events.publish(rid,{"type": "progress", "roomId": rid})
            if getattr(self, "mobile", None):
                self.mobile.publish_event("progress", room_id=rid)

    def pop_progress_as_thought(self, rid, aid, job_id="", attempt_id=""):
        """Agent 发出正式回复时，自动把实时工作进度归档为该条消息的折叠思考记录（按四元组精准匹配）。"""
        key = (rid, aid, str(job_id or ""), str(attempt_id or ""))
        with self.cond:
            rec = self.live_progress.pop(key, None)
            if rec is None and (job_id or attempt_id):
                rec = self.live_progress.pop((rid, aid, "", ""), None)
        if not rec:
            return None
        dur = max(1, int(time.time() - (rec.get("startedAt", now_ms()) / 1000.0)))
        steps = rec.get("steps") or []
        thought_txt = rec.get("thought") or ""
        if not steps and not thought_txt:
            return None
        return {
            "summary": rec.get("summary") or (steps[-1]["text"] if steps else "工作过程记录"),
            "steps": steps,
            "text": thought_txt,
            "durationSec": dur,
        }

    def clear_room_progress(self, rid=None):
        with self.cond:
            if rid:
                for k in [k for k in list(self.live_progress.keys()) if k[0] == rid]:
                    self.live_progress.pop(k, None)
            else:
                self.live_progress.clear()

    def room_live_progress(self, rid):
        if not rid:
            return []
        now = time.time()
        out = []
        with self.cond:
            for k in [k for k in list(self.live_progress.keys()) if k[0] == rid]:
                rec = self.live_progress[k]
                if (now - rec.get("updatedAt", 0)) > 180:
                    self.live_progress.pop(k, None)
                    continue
                out.append({
                    "agentId": rec["agentId"],
                    "agentName": rec["agentName"],
                    "role": rec["role"],
                    "agentRole": rec["role"],
                    "jobId": rec.get("jobId", ""),
                    "attemptId": rec.get("attemptId", ""),
                    "phase": rec["phase"],
                    "step": rec["summary"],
                    "summary": rec["summary"],
                    "thought": rec["thought"],
                    "steps": list(rec["steps"]),
                    "startedAt": rec["startedAt"],
                    "updatedAt": int(rec.get("updatedAt", now) * 1000),
                    "elapsedSec": max(0, int(now - (rec["startedAt"] / 1000.0))),
                })
        out.sort(key=lambda x: x["startedAt"])
        return out

    def is_room_ended(self, rid):
        if not rid:
            return False
        if rid in self.ended_rooms:
            return True
        if self.store.is_room_ended(rid):
            self.ended_rooms.add(rid)
            return True
        return False

    def resume_room_session(self, rid):
        if not rid:
            return
        self.ended_rooms.discard(rid)
        rm = self.store.room(rid)
        if rm and rm.get("status") == "ended":
            self.store.set_room_status(rid, "")

    def inc_active_poll(self, aid, rid=""):
        key = (rid or "", aid)
        with self.cond:
            self.active_polls[key] = self.active_polls.get(key, 0) + 1

    def dec_active_poll(self, aid, rid=""):
        key = (rid or "", aid)
        with self.cond:
            rem = max(0, self.active_polls.get(key, 1) - 1)
            if rem:
                self.active_polls[key] = rem
            else:
                self.active_polls.pop(key, None)

    def get_active_polls(self, aid, rid=None):
        if rid is not None:
            return self.active_polls.get((rid, aid), 0)
        return sum(v for (_r, a), v in list(self.active_polls.items()) if a == aid)

    def compute_room_status(self, r, global_paused, msg_count, task_total,
                            task_undone, member_ids):
        """推断或读取房间当前状态（供左侧栏实时显示）。"""
        rid = r["id"]
        if r.get("archived"):
            return {"code": "archived", "label": "已归档", "cls": "st-arch"}
        manual = (r.get("status") or "").strip()
        if manual == "done":
            return {"code": "done", "label": "已完成", "cls": "st-done"}
        if global_paused or r.get("paused"):
            return {"code": "paused", "label": "已暂停", "cls": "st-paused"}
        if self.is_room_ended(rid) or manual == "ended":
            return {"code": "ended", "label": "已结束", "cls": "st-ended"}
        # 判断是否有正在运行的串行接力或在线监听/挂机 Agent（严格按空间隔离）
        if self.store.dispatch.active_pipeline(rid):
            return {"code": "running", "label": "接力中", "cls": "st-run"}
        for aid in (member_ids or []):
            if self.get_active_polls(aid, rid) > 0:
                return {"code": "running", "label": "进行中", "cls": "st-run"}
            bs = self.bridge_stat(aid, rid)
            if bs.get("running") or bs.get("busy"):
                return {"code": "running", "label": "进行中", "cls": "st-run"}
            if self.is_online(aid, rid):
                return {"code": "running", "label": "进行中", "cls": "st-run"}
        if (r.get("draftPrompt") or "").strip():
            return {"code": "ready", "label": "待开始", "cls": "st-ready"}
        if task_total > 0 and task_undone == 0:
            return {"code": "done", "label": "已完成", "cls": "st-done"}
        if manual == "active":
            return {"code": "running", "label": "进行中", "cls": "st-run"}
        if msg_count > 0:
            return {"code": "idle", "label": "待命", "cls": "st-idle"}
        return {"code": "new", "label": "未开始", "cls": "st-new"}

    def end_room_session(self, rid):
        self.ended_rooms.add(rid)
        self.pipelines.pop(rid, None)
        self.clear_room_progress(rid)
        self.store.set_room_status(rid, "ended")
        with self.cond:
            self.cond.notify_all()
        if self.runner is not None:
            self.runner.stop_async(
                room_id=rid,
                on_done=lambda: server_notify_refresh(self, rid))
        self.store.add_system_message(
            rid, "⏹ 本轮对话已结束，已通知所有 Agent 立即停止轮询与监听。")
        with self.cond:
            self.cond.notify_all()
        server_notify_refresh(self, rid)

    def start_pipeline(self, rid, agent_ids, prompt, body_required_agents=()):
        res = self.store.dispatch.start_pipeline(rid, agent_ids, prompt, body_required_agents)
        if not res:
            return None
        p, msg = res
        self.notify_new_message(rid)
        server_notify_refresh(self, rid)
        return p, msg

    def advance_pipeline(self, rid, finished_aid, last_seq=0, passed=False):
        # 兼容旧无 jobId 客户端：仅推进持久化接力中当前步骤匹配的成员
        p = self.store.dispatch.active_pipeline(rid)
        if not p or p.get("current") != finished_aid:
            return
        if self.store.global_paused():
            return
        with self.store.lock:
            srow = self.store.conn.execute(
                "SELECT step_id FROM pipeline_steps "
                "WHERE pipeline_id=? AND step_order=? AND agent_id=? AND status!='completed'",
                (p["pipelineId"], p["step"], finished_aid)).fetchone()
            if srow:
                self.store.dispatch._advance_pipeline_in_tx(
                    rid, srow[0], last_seq=last_seq, passed=passed)
                self.store.conn.commit()
        self.notify_new_message(rid)
        server_notify_refresh(self, rid)

    def cancel_pipeline(self, rid):
        ok = self.store.dispatch.cancel_pipeline(rid)
        if ok:
            self.notify_new_message(rid)
            server_notify_refresh(self, rid)
        return ok

    def _may_wake(self):
        return self.runner is not None and not self.closing and not getattr(self.updates, "exit_status", "")

    def wake_pending_rooms(self):
        """Recover only already queued, explicitly enabled A members after startup."""
        if not self._may_wake():
            return
        try:
            with self.store.lock:
                rooms = self.store.conn.execute(
                    "SELECT DISTINCT room_id FROM dispatch_jobs INDEXED BY board_wake341 "
                    "WHERE mode='headless_cli' AND status='pending'").fetchall()
            for rid, in rooms:
                self.request_wake(rid)
        except Exception:
            _diagnostics.failure()

    def request_wake(self, rid):
        """Coalesce concurrent events per room without blocking the HTTP response."""
        if not rid or not self._may_wake():
            return
        try:
            with self.store.lock:
                if self.store.conn.in_transaction or not self.store.conn.execute(
                    "SELECT 1 FROM dispatch_jobs INDEXED BY board_wake341 "
                    "WHERE room_id=? AND mode='headless_cli' AND status='pending' LIMIT 1",
                    (rid,)).fetchone():
                    return
            with self._wake_lock:
                if rid in self._waking:
                    self._waking[rid] = True
                    return
                self._waking[rid] = False
            def wake():
                try:
                    # A quick pause/resume may arrive during process cleanup.
                    for n in range(24):
                        stopping = self.ensure_autostart_bridges(rid)
                        with self._wake_lock:
                            if not self._waking.get(rid) and not stopping:
                                self._waking.pop(rid, None)
                                return
                            self._waking[rid] = False
                        if stopping:
                            time.sleep(0.25)
                except Exception:
                    _diagnostics.failure()
                with self._wake_lock:
                    self._waking.pop(rid, None)
            threading.Thread(target=wake, name="pending-bridge", daemon=True).start()
        except Exception:
            _diagnostics.failure()

    def start_configured_bridges(self, rid, only="", waiting_only=False):
        """Desktop and mobile batch start never guess a command or change a listening mode."""
        started, running, skipped = [], [], []
        with self.store.lock:
            cfgs = self.store.get_bridge_cfgs()
            room = self.store.room(rid)
            members = self.store.members(rid)
            waiting = {m["id"] for m in pending_mentions(self.store,rid,members,now_ms()-120000)} if waiting_only else None
            for m in members:
                if waiting is not None and m["id"] not in waiting:
                    continue
                aid, name = m["id"], m["name"]
                if (only and only!=aid) or m.get("listenMode")!="headless_cli":
                    continue
                cfg = cfgs.get(rid + ":" + aid) or {}
                cmd = (cfg.get("cmd") or "").strip()
                reason = ""
                if not cmd:
                    reason = "请在电脑端配置启动命令"
                elif not self._may_wake() or not room or room.get("archived") or self.is_room_ended(rid):
                    reason = "空间或服务已停止"
                else:
                    guard = self.store.check_guard(rid,aid)
                    if not guard["allowed"]:
                        reason = guard["reason"]
                if reason:
                    skipped.append(dict(name=name,reason=reason))
                    continue
                try:
                    result = self.runner.start(
                        rid,aid,cmd,preset=cfg.get("preset",""),cooldown=cfg.get("cooldown",0),
                        hop_limit=cfg.get("hopLimit",0),max_reply=cfg.get("maxReply",0),
                        resume=bool(cfg.get("resume")),only_idle=True)
                except Exception:
                    _diagnostics.failure()
                    skipped.append(dict(name=name,reason="启动失败，请检查电脑端的成员配置"))
                    continue
                if result.get("pid"):
                    started.append(name)
                elif (self.runner.status(aid,room_id=rid) or {}).get("running"):
                    running.append(name)
                else:
                    skipped.append(dict(name=name,reason="成员正在切换或停止，请稍后再试"))
                    continue
                if cfg.get("autoStart") is not True:
                    self.store.save_bridge_cfg(aid,dict(cfg,autoStart=True),rid=rid)
        return dict(ok=True,started=started,running=running,skipped=skipped)

    def ensure_autostart_bridges(self, rid):
        """Never change a mode, start an inferred command, or reissue an existing task."""
        woken, stopping = [], False
        with self.store.lock:
            if not self._may_wake() or self.is_room_ended(rid) or self.store.global_paused():
                return False
            stage = int(self.store.collaboration.discussing(rid))
            pending = self.store.conn.execute(
                "SELECT DISTINCT j.agent_id FROM dispatch_jobs j INDEXED BY board_wake341 "
                "JOIN rooms r ON r.id=j.room_id AND r.round_id=j.round_id "
                "JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id "
                "WHERE j.room_id=? AND j.mode='headless_cli' AND j.status='pending' "
                "AND COALESCE(r.final_delivery_seq,0)=0 AND COALESCE(r.archived,0)=0 "
                "AND COALESCE(r.paused,0)=0 AND m.listen_mode='headless_cli' "
                "AND COALESCE(m.draining_to_mode,'')='' "
                "AND (j.collaboration_kind IN ('discussion','plan'))=?", (rid,stage)).fetchall()
            if not pending:
                return False
            # Legacy unscoped commands cannot opt another space into auto-start.
            cfgs = self.store.get_bridge_cfgs()
            for aid, in pending:
                if not self._may_wake():
                    break
                cfg = cfgs.get(rid + ":" + aid) or {}
                cmd = (cfg.get("cmd") or "").strip()
                if not cmd or cfg.get("autoStart") is not True:
                    continue
                st = self.runner.status(aid, room_id=rid) or {}
                if st.get("running"):
                    continue
                if st.get("stopping"):
                    stopping = True
                    continue
                if not self.store.check_guard(rid, aid).get("allowed", False):
                    continue
                try:
                    started = self.runner.start(
                        rid, aid, cmd, preset=cfg.get("preset", ""),
                        cooldown=cfg.get("cooldown", 0), hop_limit=cfg.get("hopLimit", 0),
                        max_reply=cfg.get("maxReply", 0), resume=bool(cfg.get("resume")),
                        only_idle=True)
                    if started.get("pid"):
                        woken.append(aid)
                except Exception:
                    _diagnostics.failure()
        if woken:
            server_notify_refresh(self, rid)
        return stopping

    def touch(self, aid, rid=None):
        self.seen[(rid or "", aid)] = time.time()
        if rid:
            with self.store.lock:
                c = self.store.conn
                if not c.in_transaction:
                    with c:
                        c.execute("INSERT OR REPLACE INTO member_connections "
                                  "SELECT room_id,agent_id,member_config_ver,? FROM room_members "
                                  "WHERE room_id=? AND agent_id=? AND listen_mode='long_poll'", (now_ms(),rid,aid))

    def access_evidence(self, rid, member):
        aid, mode, ver = member["id"], member["listenMode"], member["memberConfigVer"]
        with self.store.lock:
            c = self.store.conn
            conn = c.execute("SELECT last_seen FROM member_connections WHERE room_id=? AND agent_id=? "
                             "AND version=?", (rid,aid,ver)).fetchone()
            args = (rid, aid, mode, ver)
            key = " WHERE room_id=? AND agent_id=? AND mode=? AND member_config_ver=? "
            done = key + "AND status='completed' AND result_msg_id!='' "
            reply_where = done + "AND outcome_type!='human_confirmed' "
            reply = c.execute("SELECT max(completed_at) FROM dispatch_attempts INDEXED BY board_reply34" +
                              reply_where, args).fetchone()[0]
            relay = c.execute("SELECT max(completed_at) FROM dispatch_attempts INDEXED BY board_relay34" +
                              done + "AND outcome_type='human_confirmed'", args).fetchone()[0]
            claim = c.execute("SELECT max(created_at) FROM dispatch_attempts" + key,args).fetchone()[0]
            success = c.execute("SELECT runtime_model,completed_at FROM dispatch_attempts INDEXED BY board_success34" +
                reply_where + "AND runtime_model!='' ORDER BY completed_at DESC,rowid DESC LIMIT 1",args).fetchone()
            reported = c.execute("SELECT runtime_model FROM dispatch_attempts INDEXED BY board_report34" + key +
                "AND runtime_model!='' ORDER BY created_at DESC,rowid DESC LIMIT 1",args).fetchone()
        return dict(lastConnectedAt=conn[0] if conn else None, lastClaimAt=claim,
                    lastReplyAt=reply, lastRelayAt=relay, reportedModel=reported[0] if reported else "",
                    successModel=success[0] if success else "", successAt=success[1] if success else None,
                    **self.model_checks.get((rid, member["clientType"], aid, ver), {}))

    def is_online(self, aid, rid=None):
        # 托管 bridge 在运行或忙碌时恒为在线；外部轮询/发言 180s 内算在线（按空间隔离）
        bs = self.bridge_stat(aid, rid)
        if bs.get("running") or bs.get("busy"):
            return True
        if self.get_active_polls(aid, rid) > 0:
            return True
        ls = self.last_seen_sec(aid, rid)
        return 0 <= ls < 180

    def last_seen_sec(self, aid, rid=None):
        if rid:
            ts = self.seen.get((rid, aid), 0)
        else:
            vals = [v for (_r, a), v in list(self.seen.items()) if a == aid]
            ts = max(vals) if vals else 0
        return int(time.time() - ts) if ts else -1

    def bridge_stat(self, aid, rid=None):
        """成员挂机状态：bridge 自报的队列 + 桌面端托管的进程状态（按空间隔离）。"""
        if rid:
            st = self.bridge_status.get((rid, aid)) or {}
        else:
            cands = [v for (_r, a), v in list(self.bridge_status.items()) if a == aid]
            st = max(cands, key=lambda x: x.get("at") or 0) if cands else {}
        fresh = (time.time() - (st.get("at") or 0)) < 90
        out = {"queued": (st.get("queued") or 0) if fresh else 0,
               "busy": bool(st.get("busy")) if fresh else False,
               "mode": st.get("mode", "") if fresh else "",
               "reportedAt": st.get("at") or 0,
               "running": False, "stopping": False, "managed": False,
               "pid": None, "preset": "", "since": 0, "exitCode": None}
        if self.runner is not None:
            rs = self.runner.status(aid, room_id=rid)
            if rs:
                out.update(rs)
            elif fresh and (not rid or st.get("room") == rid):
                out["running"] = True   # 外部手动启动的 bridge
        elif fresh and (not rid or st.get("room") == rid):
            out["running"] = True   # 外部手动启动的 bridge
        if fresh and out["running"] and (not out["managed"] or out["pid"] == st.get("pid")):
            out["runtimeModel"] = st.get("runtimeModel", "")
        return out

    # ---- 事件 ----
    def notify_new_message(self, rid):
        self.request_wake(rid)
        with self.cond:
            self.cond.notify_all()
        event = {"type": "message", "roomId": rid}
        if self.events.subscribed(rid):
            try:
                latest = self.store.messages_before(rid, self.store.max_seq(rid)+1, 1)
                if latest and len(latest[0]["text"]) < 65536:
                    msg = latest[0]
                    route = delivery.get_message_routing_map(self.store, rid, [msg["id"]])
                    if msg["id"] in route:
                        msg["routing"] = route[msg["id"]]
                    event["message"] = msg
            except Exception:
                # A display-only enrichment cannot change the outcome of a committed send.
                _diagnostics.failure()
                event["type"] = "resync"
        self.events.publish(rid, event)
        if getattr(self, "mobile", None):
            self.mobile.publish_event("message", room_id=rid)

    def queue_epoch(self, rid):
        with self.cond:
            return self._queue_epochs.get(rid, 0)

    def notify_queue_resumed(self, rid):
        """Wake bridge long polls without fabricating or re-publishing a chat message."""
        with self.cond:
            if len(self._queue_epochs) >= 4096 and rid not in self._queue_epochs:
                self._queue_epochs.pop(next(iter(self._queue_epochs)))
            self._queue_epochs[rid] = time.monotonic_ns()
            self.cond.notify_all()
        self.request_wake(rid)

    def wait_for_change(self, rid, after_seq, timeout, *, queue_epoch=""):

        deadline = time.time() + timeout
        with self.cond:
            while True:
                if (self.closing or self.is_room_ended(rid)
                        or self.store.global_paused()
                        or self.store.is_room_paused(rid)):
                    return True
                if queue_epoch and queue_epoch != str(self._queue_epochs.get(rid,0)):
                    return True
                if self.store.max_seq(rid) > after_seq:
                    return True
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 1.0))

    def make_handler(self):
        server = self
        store = self.store

        import agentchat_routes_agent, agentchat_routes_human, agentchat_state
        routes = {"GET": {}, "POST": {}}
        prefixes = {"GET": {}, "POST": {}}
        for module in (agentchat_routes_agent, agentchat_routes_human, agentchat_state, security):
            for method in routes:
                routes[method].update(getattr(module, method, {}))
                prefixes[method].update(getattr(module, method+"_PREFIX", {}))

        class Handler(BaseHTTPRequestHandler):
            timeout = 90
            server_version = "AgentChat"
            sys_version = ""
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, fmt, *args):
                pass  # 静默，避免刷控制台/泄露 token

            def end_headers(self):
                self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("X-Frame-Options","DENY")
                self.send_header("Permissions-Policy", "camera=(), geolocation=(), payment=(), usb=()")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.send_header("Referrer-Policy","no-referrer")
                self.send_header("Cross-Origin-Resource-Policy","same-origin")
                policy=("default-src 'none'; sandbox" if getattr(self,"path","").partition('?')[0]=="/api/human/attachment" else
                        "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'self'; connect-src 'self'; "
                        "script-src 'self'; script-src-attr 'none'; style-src 'self' 'unsafe-inline'; "
                        "img-src 'self' data: blob:; frame-src 'self' blob:; media-src 'self' blob:")
                self.send_header("Content-Security-Policy",policy)
                super().end_headers()

            def finish(self):
                try:
                    super().finish()
                finally:
                    if hasattr(store,'release_thread'):
                        store.release_thread()

            def _check_host(self):
                """Check transport before routing either a user or a worker."""
                if not security.clean_headers(self.headers) or not self.path.startswith("/") or "#" in self.path:
                    self.close_connection = True
                    self._send(400, {"error": "请求头或地址无效"})
                    return False
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    self.close_connection = True
                    self._send(403, {"error": "仅限本机"})
                    return False
                host_hdr = (self.headers.get("Host") or "").strip().lower()
                if not host_hdr or len(self.headers.get_all("Host",[]))!=1:
                    self.close_connection=True
                    self._send(400,{"error":"缺少或重复 Host"})
                    return False
                allowed_hosts = {
                    "127.0.0.1",
                    "localhost",
                    "[::1]",
                    "127.0.0.1:%d" % server.port,
                    "localhost:%d" % server.port,
                    "[::1]:%d" % server.port,
                }
                if host_hdr not in allowed_hosts:
                    self.close_connection = True
                    self._send(403, {"error": "非法 Host 请求头（防 DNS Rebinding 拦截）"})
                    return False
                return True

            def _file(self, relpath):
                """读 UI 静态文件（相对 UI_DIR，防目录穿越，并为 index.html 注入会话凭据）。"""
                safe = os.path.normpath(relpath)
                if safe.startswith("..") or os.path.isabs(safe) or not files.local(safe):
                    self._send(403, {"error": "forbidden"})
                    return
                fp = os.path.join(UI_DIR, safe)
                if not os.path.isfile(fp):
                    return self._send(404, {"error": "not found"})
                ctype = "text/html; charset=utf-8"
                if fp.endswith(".js"):
                    ctype = "text/javascript; charset=utf-8"
                elif fp.endswith(".css"):
                    ctype = "text/css; charset=utf-8"
                elif fp.endswith(".svg"):
                    ctype = "image/svg+xml"
                elif fp.endswith(".png"):
                    ctype = "image/png"
                with open(fp, "rb") as f:
                    body = f.read()
                if os.path.basename(fp).lower() == "index.html":
                    meta_tag = ('<meta name="x-ac-session" content="%s">'
                                % (server.session_token if self._valid_session() else "")).encode("utf-8")
                    if b"</head>" in body:
                        body = body.replace(b"</head>", meta_tag + b"\n</head>", 1)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send(self, code, obj, ctype="application/json; charset=utf-8"):
                path = self.path.partition("?")[0]
                if code in (400, 401, 403, 413, 429):
                    channel = "agent" if path in agentchat_routes_agent.GET or path in agentchat_routes_agent.POST else "desktop"
                    if code != 400 or channel == "agent" or path.startswith("/api/"):
                        server.security.note(channel, "request" if code in (400, 413) else "limited" if code == 429 else "denied")
                elif code == 200 and path in ("/api/human/members/rotate-token","/api/token/rotate"):
                    server.security.note("agent", "rotation")
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def handle_one_request(self):
                if hasattr(self, "_cached_body"):
                    delattr(self, "_cached_body")
                try:
                    return super().handle_one_request()
                except (ConnectionError, TimeoutError):
                    self.close_connection = True

            def _body(self,upload=False):
                lengths=self.headers.get_all("Content-Length",[])
                if self.headers.get("Transfer-Encoding") or len(lengths)!=1 or not re.fullmatch("[0-9]{1,10}",lengths[0]):
                    raise ValueError("请求长度无效")
                length=int(lengths[0])
                if length>(32 if upload else 2)*1024*1024:
                    raise OverflowError
                raw=self.rfile.read(length)
                if len(raw)!=length:
                    raise ValueError("请求不完整")
                return security.parse_body(raw) if raw else {}

            def _valid_session(self):
                value=self.headers.get("X-AgentChat-Token","")
                return value.isascii() and secrets.compare_digest(value,server.session_token)

            def _local_only(self, path=""):
                ip = self.client_address[0]
                if ip not in ("127.0.0.1", "::1"):
                    self._send(403, {"error": "human api 仅限本机 127.0.0.1"})
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if "Origin" in self.headers:
                    allowed = {
                        "http://127.0.0.1:%d" % server.port,
                        "http://localhost:%d" % server.port,
                    }
                    if origin not in allowed:
                        self._send(403, {"error": "跨源请求已被本地安全策略拦截"})
                        return False
                sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sec_site and sec_site not in ("same-origin", "none"):
                    self._send(403, {"error": "跨站或跨端口请求已被本地安全策略拦截"})
                    return False
                if self.command=="POST" and self.headers.get_content_type()!="application/json":
                    self._send(403,{"error":"需使用 JSON 请求"})
                    return False
                return True

            def _require_session_token(self):
                if not self._valid_session():
                    self._send(403 if self.headers.get("X-AgentChat-Token") else 401,
                               {"error":"请通过本机桌面打开，缺少有效会话凭据"})
                    return False
                return True

            def _auth_token(self, token, rid=None, job_id="", attempt_id="",
                            endpoint="", outcome_type="", text=""):
                auth=self.headers.get("Authorization")
                if token and not auth:
                    if server.security.policy["headersOnly"]:
                        self._send(401, {"error": "请使用 Authorization: Bearer 请求头传递凭据"})
                        return None
                    server.security.note("agent", "legacy")
                if auth is not None:
                    scheme,_,secret=auth.partition(" ")
                    token=secret.strip() if scheme.lower()=="bearer" else ""
                if not isinstance(token,str) or len(token)>512 or not token.isascii():
                    token=""
                tok_s = token.strip()
                if tok_s.startswith("atok_"):
                    code, res = store.dispatch.auth_attempt_token(
                        tok_s, rid=rid or "", job_id=job_id or "",
                        attempt_id=attempt_id or "", endpoint=endpoint or "",
                        outcome_type=outcome_type or "", text=text or "")
                    if code == 200 and res:
                        return res
                    self._send(code or 401, res if isinstance(res, dict) else {"error": "attempt_token_invalid"})
                    return None
                ag, code, err = store.resolve_token(token, rid=rid)
                if ag and ag.get("tokenKind") == "legacy" and server.security.policy["headersOnly"]:
                    self._send(403, {"error": "请更换为空间专属凭据"})
                    return None
                if not ag:
                    self._send(code, {"error": err or "token 无效"})
                    return None
                return ag

            def _auth(self, q, rid=None, endpoint=""):
                token = q.get("token", [""])[0]
                return self._auth_token(
                    token, rid=rid,
                    job_id=(q.get("jobId", [""])[0] or "").strip(),
                    attempt_id=(q.get("attemptId", [""])[0] or "").strip(),
                    endpoint=endpoint)

            def _request_target(self):
                from urllib.parse import urlsplit, parse_qs
                if not self._check_host():
                    return None
                try:
                    url = urlsplit(self.path)
                    if url.netloc or url.scheme:
                        raise ValueError()
                    q = parse_qs(url.query, max_num_fields=128)
                    if any(len(q.get(k, ())) > 1 for k in ("token", "room", "jobId", "attemptId")):
                        raise ValueError()
                except ValueError:
                    self._send(400, {"error": "请求参数无效"})
                    return None
                if url.path.startswith("/api/") and not self._local_only(url.path):
                    return None
                if url.path in agentchat_routes_agent.GET or url.path in agentchat_routes_agent.POST:
                    if "token" in q and server.security.policy["headersOnly"]:
                        self._send(401, {"error": "禁止在网址中包含凭据，请改用 Authorization 请求头"})
                        return None
                return url.path, q

            # ---- 路由 ----
            def do_GET(self):
                target = self._request_target()
                if not target:
                    self.close_connection = True
                    return
                p, q = target
                if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length","0")!="0":
                    self.close_connection=True
                    return self._send(400,{"error":"GET 不接受请求体"})
                if p.startswith("/api/human/") or p=="/api/stream":
                    if not self._require_session_token():
                        return
                if p == "/" or p == "/index.html":
                    return self._file("index.html")
                if p.startswith("/ui/"):
                    return self._file(p[4:])
                if p == "/api/desktop/ping":
                    return self._send(200, {"app": "agentchat-desktop",
                                            "version": 1,
                                            "copyright": __copyright__,
                                            "sig": __owner_sig__[:16]})
                if p == "/api/desktop/show":
                    if not self._local_only(p):
                        return
                    ok = False
                    if callable(server.show_window_cb):
                        try:
                            server.show_window_cb()
                            ok = True
                        except Exception:
                            ok = False
                    return self._send(200, {"ok": ok})
                return self._route("GET", p, q, None)

            def do_POST(self):
                target = self._request_target()
                if not target:
                    self.close_connection = True
                    return
                p, q = target
                if p.startswith("/api/human/") and not self._require_session_token():
                    self.close_connection=True
                    return
                try:
                    body = self._body(p=="/api/human/upload")
                except OverflowError:
                    self.close_connection=True
                    return self._send(413,{"error":"请求体超过上限"})
                except (ValueError,RecursionError):
                    self.close_connection=True
                    return self._send(400,{"error":"请求长度或 JSON 格式无效"})
                if p in agentchat_routes_agent.POST and server.security.policy["headersOnly"] and (
                        "token" in body or body.get("claimToken")):
                    return self._send(401, {"error": "请使用空间凭据和 Authorization 请求头"})
                if p=="/api/desktop/session":
                    with server.cond:
                        code=body.get("launch")
                        if time.monotonic() >= server.launch_deadline:
                            server.launch_code = None
                        if not server.launch_code or not isinstance(code,str) or not code.isascii() or not secrets.compare_digest(code,server.launch_code):
                            return self._send(401,{"error":"启动凭据失效"})
                        server.launch_code=None
                        token=server.session_token
                    server.security.note("desktop", "session")
                    return self._send(200,{"token":token})
                updates = server.updates
                with updates.ingress if updates else nullcontext():
                    if updates and not updates.allows_post(p, body):
                        return self._send(423, {"error": "更新收尾中，暂缓新任务或配置变更"})
                    return self._handle_post(p, q, body)

            def _handle_post(self, p, q, body):
                return self._route("POST", p, q, body)

            def _route(self, method, p, q, body):
                handler = routes[method].get(p)
                if handler is None:
                    handler = next((fn for prefix, fn in prefixes[method].items()
                                    if p.startswith(prefix)), None)
                if handler is None:
                    return self._send(404, {"error": "not found"})
                return handler(self, server, store, p, q, body)

        return Handler


def server_notify_refresh(server, rid):
    server.events.publish(rid,{"type": "refresh"})
    if getattr(server, "mobile", None):
        server.mobile.publish_event("refresh", room_id=rid)


def build_markdown(store, rid):
    """把整群记录导出为 Markdown（送审/归档用）。"""
    room = store.room(rid)
    dirs = store.dirs(rid)
    tasks = store.tasks(rid)
    members = store.members(rid)
    msgs = store.messages_after(rid, 0, 1000000)
    out = ["# %s" % room["name"], ""]
    meta = ["- 导出时间：%s" % time.strftime("%Y-%m-%d %H:%M"),
            "- 消息数：%d" % len(msgs)]
    if room.get("topic"):
        meta.insert(0, "- 目标：%s" % room["topic"])
    out += meta
    if members:
        out.append("- 成员：" + "、".join(
            "%s（%s）" % (m["name"], m["role"] or "协作者")
            for m in members))
    if dirs:
        out.append("- 目录：" + "、".join(d["path"] for d in dirs))
    out.append("")
    pend = [t for t in tasks if not t["done"]]
    if tasks:
        out += ["## 任务清单（待办 %d / 共 %d）" % (len(pend), len(tasks)), ""]
        for t in tasks:
            out.append("- [%s] #%d %s" % ("x" if t["done"] else " ",
                                         t["id"], t["text"]))
        out.append("")
    out += ["## 对话记录", ""]
    for m in msgs:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime((m["ts"] or 0)
                                                            / 1000.0))
        if m["authorType"] == "system":
            out += ["> **系统**：%s" % m["text"].replace("\n", " "), ""]
            continue
        tag = ""
        if m["authorType"] == "human":
            tag = "（人类）"
        elif m.get("simulated"):
            tag = "（模拟）"
        out.append("### #%d %s%s · %s" % (m["seq"], m["authorName"], tag, ts))
        out += [m["text"], ""]
    return "\n".join(out)


def find_port(host, start, marker_check=True):
    """返回 (port, marker)。7300 被占时探测是否本桌面服务；
    否则视为旧服务/其它程序占用，从 start+1 起找空闲端口。"""
    if marker_check:
        is_desktop = False
        try:
            import urllib.request
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                "http://%s:%s/api/desktop/ping" % (host, start))
            with opener.open(req, timeout=1.2) as resp:
                is_desktop = b"agentchat-desktop" in resp.read()
        except Exception:
            is_desktop = False
        if is_desktop:
            return start, True  # 已有桌面服务实例
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, start))
        s.close()
        return start, False
    except OSError:
        s.close()
    for p in range(start + 1, start + 40):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, p))
            s.close()
            return p, False
        except OSError:
            s.close()
    raise OSError("no free port near %d" % start)

# -*- coding: utf-8 -*-
"""Lead-side member presence snapshot & unresponsive-role patrol with @我 wake-up alerts.

Responsibilities:
1. Build live, lock-safe member presence + pending/stalled job diagnostics for a room
   (used by /api/room_status, /api/wait_mention, /api/messages, and prompt builders).
2. Run a lightweight background patrol daemon that detects when assigned/mentioned
   non-lead roles stay unresponsive past the timeout, inspects their exact live status
   (offline, Mode A bridge stopped/unconfigured, Mode B awaiting human, Mode C not
   polling, paused, unconfirmed, budget/guard blocked), and posts a deduplicated
   `@我` wake-up alert from the room lead without triggering extra agent jobs.
"""
import os
import threading
import time

import agentchat_log as _diagnostics

DEFAULT_PATROL_TIMEOUT_SEC = 120.0
DEFAULT_PATROL_INTERVAL_SEC = 10.0

MODE_LABELS = {
    "headless_cli": "模式A托管",
    "window_push": "模式B窗口代传",
    "long_poll": "模式C轮询",
    "unconfirmed": "未配置接入",
}


def ensure_patrol_schema(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS lead_patrol_alerts(
            job_id TEXT NOT NULL,
            dispatch_gen INTEGER NOT NULL DEFAULT 1,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            alerted_at INTEGER NOT NULL,
            alert_msg_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(job_id, dispatch_gen)
        );
        CREATE INDEX IF NOT EXISTS idx_lead_patrol_room ON lead_patrol_alerts(room_id, alerted_at);
        """
    )


def _now_ms():
    return int(time.time() * 1000)


def _patrol_timeout_sec():
    raw = os.environ.get("AGENTCHAT_LEAD_PATROL_SEC", "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_PATROL_TIMEOUT_SEC


def _patrol_interval_sec():
    raw = os.environ.get("AGENTCHAT_LEAD_PATROL_INTERVAL_SEC", "").strip()
    if raw:
        try:
            return max(0.2, float(raw))
        except ValueError:
            pass
    return DEFAULT_PATROL_INTERVAL_SEC


def _diagnose_member(mode, lv, guard, bridge_stat, has_bridge_cfg, unknown_jobs, awaiting_body_jobs):
    """Return (status_label, action_hint, ready_for_work)."""
    lv_state = (lv or {}).get("state") or "offline"
    lv_label = (lv or {}).get("label") or ""
    if mode == "unconfirmed":
        return "尚未配置接入模式", "请在电脑端为该成员配置 A/B/C 接入模式", False
    if guard.get("paused"):
        return "已被暂停值守", "请在值守面板取消该成员的暂停状态", False
    if not guard.get("allowed", True):
        reason = guard.get("reason") or "触发值守/预算限制"
        return f"额度不足/受值守限制（{reason}）", "请检查值守与额度配置", False
    if unknown_jobs:
        return "窗口发送状态未知（待人工核实）", "请在工作台或待办箱核实发送状态后决定重发或确认", False
    if awaiting_body_jobs:
        return "模式B等待人工代传回复", "请从对应客户端复制结果并代传回群", False
    if mode == "headless_cli":
        if bridge_stat.get("running"):
            if lv_state == "working":
                return "模式A运行中（正在执行任务）", "", True
            return "模式A托管在线", "", True
        if has_bridge_cfg:
            return "模式A托管未启动（已配命令）", "可点顶部「启动待接单的 A 成员」或进入成员设置一键启动", False
        return "模式A未配置 CLI 命令", "请在成员设置中绑定本机 CLI 客户端并启动托管", False
    if mode == "window_push":
        return "模式B窗口代传（需人工转发/回传）", "请查看推送提醒并将任务转交对应窗口", True
    if mode == "long_poll":
        if lv_state in ("online", "working"):
            return f"模式C长轮询在线（{lv_label}）" if lv_label else "模式C长轮询在线", "", True
        return "模式C长轮询离线（未检测到活跃轮询）", "请在对应 Agent 客户端恢复轮询或改用模式A托管", False
    return lv_label or "离线", "请检查该成员连接状态", lv_state in ("online", "working")


def classify_member_anomaly(mode, lv, guard, bridge_stat, has_bridge_cfg, pending_jobs, active_jobs, unknown_jobs, awaiting_body_jobs, now_ms=None):
    """Classify member live anomaly into canonical 36-04 blocker codes."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    codes = []
    if guard.get("paused"):
        codes.append("paused")
    elif not guard.get("allowed", True):
        codes.append("quota_exceeded")
    if unknown_jobs:
        codes.append("sent_unknown")
    if awaiting_body_jobs or (mode == "window_push" and (pending_jobs or active_jobs)):
        codes.append("awaiting_relay")
    lv_state = (lv or {}).get("state") or "offline"
    if mode == "unconfirmed":
        codes.append("offline")
    elif mode == "headless_cli" and not bridge_stat.get("running"):
        codes.append("offline")
    elif mode == "long_poll" and lv_state not in ("online", "working"):
        codes.append("offline")
    if any(int(j.get("waitSec") or 0) >= 120 for j in (pending_jobs or [])):
        codes.append("unclaimed")
    if any(int(j.get("staleSec") or 0) >= 180 for j in (active_jobs or [])):
        codes.append("timeout")
    return list(dict.fromkeys(codes))


def room_member_statuses(server, store, rid):
    """Build lock-safe live member status snapshot for `rid`.

    Strictly releases `store.lock` before calling `probe_agent_liveness` / `bridge_stat`
    to preserve the global lock ordering invariant.
    """
    from agentchat_integrations import probe_agent_liveness

    now = _now_ms()
    with store.lock:
        rm = store.conn.execute(
            "SELECT COALESCE(round_id,1) FROM rooms WHERE id=?", (rid,)
        ).fetchone()
        if not rm:
            return {"roomId": rid, "leadId": "", "members": [], "checkedAt": now}
        round_id = int(rm[0] or 1)
        members = store.members(rid)
        lead_id = store.dispatch.default_lead_in_tx(rid)
        lead_flags = {m["id"]: store.dispatch.is_lead_in_tx(rid, m["id"]) for m in members}
        guards = {m["id"]: store.check_guard(rid, m["id"]) for m in members}
        bridge_cfgs = store.get_bridge_cfgs(rid) or {}
        jrows = store.conn.execute(
            "SELECT j.job_id, j.agent_id, j.trigger_seq, j.status, j.mode, "
            "j.created_at, j.updated_at, COALESCE(j.dispatch_gen,1), "
            "COALESCE(j.collaboration_kind,''), COALESCE(x.sub_state,'') "
            "FROM dispatch_jobs j "
            "LEFT JOIN dispatch_attempts x ON x.rowid=("
            "  SELECT z.rowid FROM dispatch_attempts z WHERE z.job_id=j.job_id "
            "  ORDER BY z.created_at DESC, z.rowid DESC LIMIT 1) "
            "WHERE j.room_id=? AND j.round_id=? AND j.status IN ('pending','active','sent_unknown') "
            "ORDER BY j.created_at ASC",
            (rid, round_id),
        ).fetchall()

    jobs_by_aid = {}
    for jid, aid, seq, st, jmode, created_at, updated_at, gen, ckind, sub_state in jrows:
        jobs_by_aid.setdefault(aid, []).append({
            "jobId": jid,
            "triggerSeq": int(seq or 0),
            "status": st,
            "mode": jmode or "",
            "createdAt": int(created_at or 0),
            "updatedAt": int(updated_at or 0),
            "dispatchGen": int(gen or 1),
            "collaborationKind": ckind or "",
            "subState": sub_state or "",
            "waitSec": max(0, int((now - int(created_at or now)) / 1000)),
            "staleSec": max(0, int((now - int(updated_at or created_at or now)) / 1000)),
        })

    out = []
    for m in members:
        aid = m["id"]
        mode = m.get("drainingToMode") or m.get("listenMode") or "unconfirmed"
        lv = probe_agent_liveness(aid, rid, server, store, m.get("clientType", ""))
        bstat = server.bridge_stat(aid, rid) if server else {}
        bcfg = bridge_cfgs.get(aid) or {}
        has_cmd = bool((bcfg.get("cmd") or "").strip())
        guard = guards.get(aid) or {"allowed": True, "paused": False}
        mjobs = jobs_by_aid.get(aid) or []
        pending_jobs = [j for j in mjobs if j["status"] == "pending"]
        unknown_jobs = [j for j in mjobs if j["status"] == "sent_unknown"]
        awaiting_body_jobs = [
            j for j in mjobs if j["status"] == "active" and j["subState"] == "awaiting_human_body"
        ]
        active_jobs = [j for j in mjobs if j["status"] == "active"]
        status_label, action_hint, ready = _diagnose_member(
            mode, lv, guard, bstat, has_cmd, unknown_jobs, awaiting_body_jobs
        )
        anomaly_codes = classify_member_anomaly(
            mode, lv, guard, bstat, has_cmd, pending_jobs, active_jobs, unknown_jobs, awaiting_body_jobs, now_ms=now
        )
        max_wait = max((j["waitSec"] for j in pending_jobs), default=0)
        out.append({
            "id": aid,
            "name": m["name"],
            "role": m.get("role") or "",
            "isLead": bool(lead_flags.get(aid)),
            "listenMode": mode,
            "modeLabel": MODE_LABELS.get(mode, mode),
            "online": lv.get("state") in ("online", "working"),
            "ready": ready,
            "liveness": lv.get("state") or "offline",
            "livenessLabel": lv.get("label") or "",
            "statusLabel": status_label,
            "actionHint": action_hint,
            "anomalyCodes": anomaly_codes,
            "paused": bool(guard.get("paused")),
            "guardAllowed": bool(guard.get("allowed", True)),
            "guardReason": guard.get("reason") or "",
            "bridgeRunning": bool(bstat.get("running")),
            "hasBridgeCfg": has_cmd,
            "pendingCount": len(pending_jobs),
            "activeCount": len(active_jobs),
            "unknownCount": len(unknown_jobs),
            "maxWaitSec": max_wait,
            "pendingJobs": pending_jobs,
            "activeJobs": active_jobs,
            "unknownJobs": unknown_jobs,
        })
    return {"roomId": rid, "leadId": lead_id, "members": out, "checkedAt": now}


def format_roster_lines(members, *, is_lead=False):
    """Format member presence & stalled jobs into concise prompt text."""
    if not members:
        return []
    parts = []
    unavailable = []
    stalled = []
    for m in members:
        name = m.get("name") or "?"
        role = m.get("role") or "协作者"
        status_lbl = m.get("statusLabel") or ("在线" if m.get("online") else "离线")
        lead_tag = "·牵头" if m.get("isLead") else ""
        extra = ""
        p_cnt = int(m.get("pendingCount") or 0)
        u_cnt = int(m.get("unknownCount") or 0)
        if p_cnt > 0:
            w = int(m.get("maxWaitSec") or 0)
            extra = f"·待接单{p_cnt}项({w}s)" if w > 0 else f"·待接单{p_cnt}项"
            if w >= 60:
                stalled.append((name, role, status_lbl, w, m.get("actionHint") or ""))
        elif u_cnt > 0:
            extra = f"·状态未知{u_cnt}项"
            stalled.append((name, role, status_lbl, 0, m.get("actionHint") or ""))
        parts.append(f"@{name}（{role}{lead_tag}｜{status_lbl}{extra}）")
        if m.get("ready") is False and not m.get("isLead"):
            unavailable.append(f"{name}（{role}：{status_lbl}）")
    lines = [
        "本群成员与实时在岗状态（同事接力请直接 @ 对应名字）：" + "、".join(parts)
    ]
    if is_lead:
        lines.append(
            "【牵头人巡检与唤醒职责】发布任务或分工前，请先核对上方各角色的实时在岗状态；"
            "若需要协作的角色当前离线、未启动托管、未配置接入、已暂停，或派单后迟迟未响应，"
            "请明确说明其当前状态并直接 @我 提醒人类协助唤醒（也可调用 GET /api/room_status 实时核查）。"
        )
        if unavailable:
            lines.append("【当前不可直接响应的角色】" + "；".join(unavailable))
        if stalled:
            st_desc = "；".join(
                f"{n}（{r}，{st}，已等待{w}s{('，建议：' + h) if h else ''}）"
                for n, r, st, w, h in stalled
            )
            lines.append("【当前已等待较久的任务】" + st_desc)
    return lines


class LeadPatrol:
    """Background watchdog: when non-lead roles stay unresponsive, lead checks status & @我."""

    def __init__(self, server, timeout_sec=None, interval_sec=None):
        self.server = server
        self.store = server.store
        self.timeout_sec = float(timeout_sec) if timeout_sec is not None else _patrol_timeout_sec()
        self.interval_sec = float(interval_sec) if interval_sec is not None else _patrol_interval_sec()
        self.stop_event = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        with self._lock:
            if self._thread is not None or self.stop_event.is_set():
                return
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="agentchat-lead-patrol"
            )
            self._thread.start()

    def close(self):
        self.stop_event.set()
        t = self._thread
        if t and t != threading.current_thread():
            t.join(timeout=1.5)

    def _run(self):
        # Wait one interval before the first automatic sweep so startup stays instant.
        while not self.stop_event.wait(self.interval_sec):
            if self.server.closing:
                return
            try:
                self.sweep_all()
            except Exception:
                _diagnostics.failure()

    def sweep_all(self, *, timeout_sec=None):
        if self.server.closing or self.store.global_paused():
            return []
        with self.store.lock:
            rids = [
                r[0]
                for r in self.store.conn.execute(
                    "SELECT id FROM rooms WHERE COALESCE(archived,0)=0 "
                    "AND COALESCE(paused,0)=0 AND COALESCE(final_delivery_seq,0)=0 "
                    "AND COALESCE(status,'')!='ended'"
                ).fetchall()
            ]
        alerted = []
        for rid in rids:
            if self.server.closing:
                break
            res = self.check_room_now(rid, timeout_sec=timeout_sec)
            if res:
                alerted.append(res)
        return alerted

    def check_room_now(self, rid, *, timeout_sec=None):
        """Inspect `rid` for unresponsive non-lead jobs; if found, post lead `@我` wake-up alert."""
        if not rid or self.server.closing or self.store.global_paused():
            return None
        cutoff_ms = int((float(timeout_sec) if timeout_sec is not None else self.timeout_sec) * 1000)
        now = _now_ms()
        with self.store.lock:
            rm = self.store.conn.execute(
                "SELECT COALESCE(round_id,1), COALESCE(archived,0), COALESCE(paused,0), "
                "COALESCE(final_delivery_seq,0), COALESCE(status,'') FROM rooms WHERE id=?",
                (rid,),
            ).fetchone()
            if not rm or rm[1] or rm[2] or int(rm[3] or 0) > 0 or rm[4] == "ended":
                return None
            round_id = int(rm[0] or 1)
            lead_id = self.store.dispatch.default_lead_in_tx(rid)
            if not lead_id:
                return None
            lead_row = self.store.conn.execute(
                "SELECT COALESCE(NULLIF(rm.display_name,''),a.name,rm.agent_id) "
                "FROM room_members rm LEFT JOIN agents a ON a.id=rm.agent_id "
                "WHERE rm.room_id=? AND rm.agent_id=?",
                (rid, lead_id),
            ).fetchone()
            if not lead_row:
                return None
            lead_name = lead_row[0] or "牵头人"
            candidates = self.store.conn.execute(
                "SELECT j.job_id, j.agent_id, j.trigger_seq, j.status, "
                "j.created_at, j.updated_at, COALESCE(j.dispatch_gen,1), COALESCE(x.sub_state,'') "
                "FROM dispatch_jobs j "
                "LEFT JOIN dispatch_attempts x ON x.rowid=("
                "  SELECT z.rowid FROM dispatch_attempts z WHERE z.job_id=j.job_id "
                "  ORDER BY z.created_at DESC, z.rowid DESC LIMIT 1) "
                "LEFT JOIN lead_patrol_alerts a ON a.job_id=j.job_id AND a.dispatch_gen=COALESCE(j.dispatch_gen,1) "
                "WHERE j.room_id=? AND j.round_id=? AND j.agent_id<>? AND a.job_id IS NULL "
                "AND ("
                "  (j.status='pending' AND j.created_at<=?) "
                "  OR (j.status='sent_unknown' AND j.updated_at<=?) "
                "  OR (j.status='active' AND COALESCE(x.sub_state,'')='awaiting_human_body' AND j.updated_at<=?)"
                ") ORDER BY j.created_at ASC",
                (rid, round_id, lead_id, now - cutoff_ms, now - cutoff_ms, now - cutoff_ms),
            ).fetchall()
        if not candidates:
            return None

        # Gather lock-safe real-time status for all members outside store.lock.
        snap = room_member_statuses(self.server, self.store, rid)
        by_aid = {m["id"]: m for m in snap["members"]}
        online_others = [
            f"{m['name']}（{m['role'] or '协作者'} · {m['statusLabel']}）"
            for m in snap["members"]
            if m["online"] or m["id"] == lead_id
        ]

        # Re-verify inside a single write transaction so completed/cancelled jobs are never alerted.
        with self.store.write_transaction():
            rm2 = self.store.conn.execute(
                "SELECT COALESCE(round_id,1), COALESCE(archived,0), COALESCE(paused,0), "
                "COALESCE(final_delivery_seq,0), COALESCE(status,'') FROM rooms WHERE id=?",
                (rid,),
            ).fetchone()
            if not rm2 or rm2[1] or rm2[2] or int(rm2[3] or 0) > 0 or rm2[4] == "ended" or int(rm2[0] or 1) != round_id:
                return None
            confirmed = []
            for jid, aid, seq, st, created_at, updated_at, gen, sub_state in candidates:
                still = self.store.conn.execute(
                    "SELECT j.status, COALESCE(j.dispatch_gen,1) FROM dispatch_jobs j "
                    "LEFT JOIN lead_patrol_alerts a ON a.job_id=j.job_id AND a.dispatch_gen=COALESCE(j.dispatch_gen,1) "
                    "WHERE j.job_id=? AND j.room_id=? AND j.round_id=? AND a.job_id IS NULL",
                    (jid, rid, round_id),
                ).fetchone()
                if not still or still[0] != st or int(still[1] or 1) != int(gen or 1):
                    continue
                confirmed.append((jid, aid, int(seq or 0), st, int(created_at or 0), int(updated_at or 0), int(gen or 1), sub_state))
            if not confirmed:
                return None

            lines = [
                "@我 牵头人任务巡检提醒：以下角色收到任务后迟迟未响应，我已核查其实时状态，请协助唤醒或处理："
            ]
            reported_agents = []
            for jid, aid, seq, st, created_at, updated_at, gen, sub_state in confirmed:
                info = by_aid.get(aid) or {}
                name = info.get("name") or aid
                role = info.get("role") or "协作者"
                status_lbl = info.get("statusLabel") or "离线"
                hint = info.get("actionHint") or ""
                ref_ts = created_at if st == "pending" else (updated_at or created_at)
                wait_sec = max(1, int((now - ref_ts) / 1000))
                seq_part = f"任务来自 #{seq}，" if seq else ""
                hint_part = f"｜建议：{hint}" if hint else ""
                lines.append(
                    f"- {name}（{role}）：{seq_part}已等待 {wait_sec} 秒｜当前状态：{status_lbl}{hint_part}"
                )
                reported_agents.append({"agentId": aid, "name": name, "jobId": jid, "status": status_lbl, "waitSec": wait_sec})
            if online_others:
                lines.append("当前在岗/在线角色：" + "、".join(online_others))
            alert_text = "\n".join(lines)
            msg = self.store._insert_message_in_tx(
                rid, "agent", lead_id, lead_name, alert_text,
                mentions=[], create_jobs=False,
            )
            for jid, _aid, _seq, _st, _ca, _ua, gen, _sub in confirmed:
                self.store.conn.execute(
                    "INSERT OR IGNORE INTO lead_patrol_alerts(job_id, dispatch_gen, room_id, alerted_at, alert_msg_id) "
                    "VALUES(?,?,?,?,?)",
                    (jid, gen, rid, now, msg["id"]),
                )

        self.server.notify_new_message(rid)
        return {
            "roomId": rid,
            "leadId": lead_id,
            "leadName": lead_name,
            "messageId": msg["id"],
            "seq": msg["seq"],
            "reported": reported_agents,
        }

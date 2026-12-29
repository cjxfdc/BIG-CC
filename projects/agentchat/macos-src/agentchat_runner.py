# -*- coding: utf-8 -*-
"""一键挂机：由桌面端托管 bridge 子进程（启动 / 停止 / 状态 / 日志）。

设计要点：
- 只托管本进程拉起的 bridge；外部手动启动的 bridge 仍可通过自报状态显示；
- 停止时先 terminate，宽限期后按进程树强杀（CLI 子进程也一起收掉，
  避免 shell=True 留下孤儿进程继续烧 token）；
- 输出全部写日志文件（窗口模式下没有控制台），界面可查看日志尾巴；
- 冻结（PyInstaller）模式下用同一个 exe 加 --bridge 参数启动桥，
  源码模式则用当前 Python 解释器 + agentchat_bridge.py。
"""
import agentchat_log as _diagnostics
import os
import signal
import uuid
import subprocess
import sys
import threading
import time
from agentchat_winjob import WinJobObject, build_child_env, spawn_in_job

HERE = os.path.dirname(os.path.abspath(__file__))
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# 预设挂机命令：都是"从 stdin 读 prompt、把回答写到 stdout"的用法。
# 具体参数随 CLI 版本不同，界面上可直接改，这里只做默认值。
PRESETS = [
    {"id": "codex", "name": "Codex",
     "cmd": "codex exec --skip-git-repo-check -",
     "note": "OpenAI Codex CLI（从 stdin 读 prompt）"},
    {"id": "claude", "name": "Claude Code",
     "cmd": "claude -p --permission-mode acceptEdits",
     "note": "Claude Code，-p 非交互模式"},
    {"id": "claude-haiku", "name": "Claude Haiku（省token）",
     "cmd": "claude -p --model haiku --permission-mode acceptEdits",
     "note": "轻量快速模型，适合核对员/挑刺者"},
    {"id": "workbuddy", "name": "WorkBuddy / CodeBuddy",
     "cmd": "codebuddy -p",
     "note": "WorkBuddy / CodeBuddy CLI（自动寻路）"},
    {"id": "grok", "name": "Grok Build CLI",
     "cmd": "grok -p",
     "note": "Grok Build CLI（自动寻路，需按需开启授权）"},
    {"id": "gemini", "name": "Gemini CLI",
     "cmd": "gemini -p",
     "note": "Google Gemini CLI 非交互模式"},
    {"id": "custom", "name": "自定义命令",
     "cmd": "", "note": "任意「读 stdin 写 stdout」的命令"},
]


def preset_list():
    return [dict(p) for p in PRESETS]


class BridgeRunner:
    def __init__(self, store, data_dir, port):
        self.store = store
        self.data_dir = data_dir
        self.port = port
        self.procs = {}        # (roomId, agentId) -> {p, room, agent, preset, cmd, started, log}
        self.stopping = {}     # (roomId, agentId) -> {pid, room, preset, since, log}
        self.last_exited = {}  # (roomId, agentId) -> {pid, room, preset, since, log, exitCode, exitedAt}
        self.lock = threading.RLock()
        self.log_dir = os.path.join(data_dir, "bridge-logs")
        os.makedirs(self.log_dir, exist_ok=True)
        try:
            self.root_job = WinJobObject()
        except Exception as e:
            print("[runner] 初始化 root_job 失败（将降级进程树清理）：%s" % e, flush=True)
            self.root_job = None

    # ---------- 内部 ----------
    def _bridge_argv(self, token, room, cmd, trigger, cooldown,
                     hop_limit=0, max_reply=0, resume=False,
                     allow_edit=False, allow_exec=False, model=""):
        if getattr(sys, "frozen", False):
            base = [sys.executable, "--bridge"]
        else:
            base = [sys.executable, os.path.join(HERE,
                                                  "agentchat_bridge.py")]
        argv = base + [
            "--port", str(self.port),
            "--room", room,
            "--cmd", cmd,
            "--trigger", trigger,
        ]
        try:
            cd = float(cooldown)
        except (TypeError, ValueError):
            cd = 0.0
        argv += ["--cooldown", str(max(0.0, cd))]
        try:
            hl = max(0, int(hop_limit))
        except (TypeError, ValueError):
            hl = 0
        argv += ["--hop-limit", str(hl)]
        try:
            mr = max(0, int(max_reply))
        except (TypeError, ValueError):
            mr = 0
        argv += ["--max-reply", str(mr)]
        if resume:
            argv.append("--resume")
        if allow_edit:
            argv.append("--allow-edit")
        if allow_exec:
            argv.append("--allow-exec")
        if model:
            argv.append("--model=" + model)
        argv.extend(["--workspace", os.path.abspath(
            os.path.join(self.data_dir, "workspaces", room))])
        return argv

    def _log_path(self, aid, name, room_id=""):
        tag = ("%s-%s-%s" % (name or aid, aid[-6:], room_id[:8])) if room_id else (name or aid)
        safe = "".join(c for c in tag
                       if c not in '\\/:*?"<>|').strip() or aid
        return os.path.join(self.log_dir, "%s.log" % safe)

    @staticmethod
    def _terminate_proc_tree(p):
        if p.poll() is None:
            # 先温和结束整棵进程树，宽限 2 秒后强杀（CLI 子进程一并收掉）
            try:
                if sys.platform == "win32":
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = subprocess.SW_HIDE
                    subprocess.run(["taskkill", "/PID", str(p.pid), "/T"],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=8,
                                   creationflags=CREATE_NO_WINDOW,
                                   startupinfo=si)
                else:
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                    except OSError:
                        p.terminate()
            except Exception:
                _diagnostics.failure()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    if sys.platform == "win32":
                        si = subprocess.STARTUPINFO()
                        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        si.wShowWindow = subprocess.SW_HIDE
                        subprocess.run(["taskkill", "/PID", str(p.pid),
                                        "/T", "/F"],
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=8,
                                       creationflags=CREATE_NO_WINDOW,
                                       startupinfo=si)
                    else:
                        try:
                            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                        except OSError:
                            os.kill(p.pid, signal.SIGKILL)
                except Exception:
                    _diagnostics.failure()
            try:
                p.wait(timeout=3)
            except Exception:
                _diagnostics.failure()
        return p.poll()

    def _detach_for_stop_locked(self, key):
        rec = self.procs.pop(key, None)
        if not rec:
            return None
        p = rec["p"]
        self.stopping[key] = {
            "pid": p.pid, "room": rec["room"], "preset": rec["preset"],
            "since": int(rec["started"]), "log": rec["log"]}
        return rec

    def _finish_stop(self, key, rec):
        p = rec["p"]
        rc = self._terminate_proc_tree(p)
        if rc is not None:
            self._release_worker(key, rec["consumer"])
        with self.lock:
            self.stopping.pop(key, None)
            self.last_exited[key] = {
                "pid": p.pid, "room": rec["room"], "preset": rec["preset"],
                "since": int(rec["started"]), "log": rec["log"],
                "exitCode": rc, "exitedAt": int(time.time())}

    def current_consumer(self, room, agent, consumer):
        # Launcher and worker PIDs may differ on Windows. Bind checks and
        # cleanup to the same launch, including after an automatic restart.
        with self.lock:
            rec = self.procs.get((room, agent))
            return bool(rec and rec["consumer"] == consumer and rec["p"].poll() is None)

    def _release_worker(self, key, consumer):
        # The dead PID can no longer return a start acknowledgement. Never replay a started CLI.
        with self.store.lock, self.store.conn:
            c=self.store.conn
            now=int(time.time()*1000)
            rows=c.execute("""SELECT job_id,attempt_id,status FROM dispatch_attempts WHERE
                room_id=? AND agent_id=? AND mode='headless_cli' AND consumer_id=?
                AND status IN ('claimed','started') AND correction_required=0""",(*key,consumer)).fetchall()
            for jid,attempt,status in rows:
                launched=status=='started'
                c.execute("UPDATE dispatch_attempts SET status=?,updated_at=?,invalidation_reason='bridge_exit' WHERE attempt_id=?",
                          ('sent_unknown' if launched else 'expired',now,attempt))
                c.execute("UPDATE dispatch_jobs SET status=?,updated_at=?,cancel_reason=? WHERE job_id=? AND status='active'",
                          ('sent_unknown' if launched else 'pending',now,'bridge_exit' if launched else '',jid))

    def _watch(self,key,rec,argv,env):
        for retry in range(2):
            proc=rec["p"]
            code=proc.wait()
            self._release_worker(key, rec["consumer"])
            if retry or not code:
                return
            time.sleep(0.6)
            with self.store.lock:
                cfg=self.store.dispatch.member_config(*key)
                if not cfg or cfg["listenMode"]!="headless_cli" or cfg["memberConfigVer"]!=rec["config"]:
                    return
                if not self.store.check_guard(*key)["allowed"]:
                    return
            with self.lock:
                if self.procs.get(key) is not rec:
                    return
                with open(rec["log"],"a",encoding="utf8") as lf:
                    lf.write("托管监听意外退出 %s，尝试恢复一次。已启动任务不重发。\n"%code)
                    lf.flush()
                    env["AGENTCHAT_MANAGED_CONSUMER"] = "managed_bridge_" + uuid.uuid4().hex
                    rec["p"]=spawn_in_job(argv,job_obj=self.root_job,stdout=lf,stderr=subprocess.STDOUT,
                                          stdin=subprocess.DEVNULL,cwd=None,env=env)
                    rec["consumer"] = env["AGENTCHAT_MANAGED_CONSUMER"]
                    rec["started"]=time.time()
        return

    # ---------- 对外 ----------
    def start(self, room_id, agent_id, cmd, preset="", trigger="mention",
              cooldown=0, hop_limit=0, max_reply=0, resume=False,
              cli_allow_edit=None, cli_allow_exec=None, *, only_idle=False):
        token = self.store.agent_token(agent_id, room_id)
        name = ""
        model = ""
        for m in self.store.members(room_id):
            if m["id"] == agent_id:
                name = m["name"]
                model = m.get("model") or ""
                break
        if not token:
            raise ValueError("agent 不存在或没有 token")
        key = (room_id, agent_id)
        old_rec = None
        with self.lock:
            if only_idle:
                # Auto-wake must never terminate a live worker or change the
                # listening mode on a concurrent manual start or switch.
                running = self.procs.get(key)
                if key in self.stopping or (running and running["p"].poll() is None):
                    return {"unchanged": True}
            elif key in self.procs:
                old_rec = self._detach_for_stop_locked(key)
        if old_rec is not None:
            self._finish_stop(key, old_rec)
        # 启动托管时确保成员已切至 headless_cli 模式并同步 trigger_policy
        allow_edit = False
        allow_exec = False
        if hasattr(self.store, "dispatch"):
            mc = self.store.dispatch.member_config(room_id, agent_id) or {}
            if only_idle:
                if mc.get("listenMode") != "headless_cli" or mc.get("drainingToMode"):
                    return {"unchanged": True}
                trigger = mc["triggerPolicy"]
            if (mc.get("listenMode") != "headless_cli" or mc.get("triggerPolicy") != trigger
                    or cli_allow_edit is not None or cli_allow_exec is not None):
                code, result = self.store.dispatch.configure_member_listen(
                    room_id, agent_id, listen_mode="headless_cli",
                    strategy="force_abort_switch", trigger_policy=trigger,
                    cli_allow_edit=cli_allow_edit, cli_allow_exec=cli_allow_exec)
                if code != 200:
                    raise ValueError(result.get("error") or "无法设置模式 A")
                mc = result["config"]
                token = result.get("newToken") or token
            allow_edit = bool(mc.get("cliAllowEdit"))
            allow_exec = bool(mc.get("cliAllowExec"))
        config=(self.store.dispatch.member_config(room_id,agent_id) or {}).get("memberConfigVer")
        with self.lock:
            existing=self.procs.get(key)
            if existing and existing["p"].poll() is None:
                return {"pid":existing["p"].pid,"log":existing["log"]}
            self.last_exited.pop(key, None)
            log = self._log_path(agent_id, name, room_id)
            argv = self._bridge_argv(token, room_id, cmd, trigger, cooldown,
                                     hop_limit=hop_limit, max_reply=max_reply,
                                     resume=resume, allow_edit=allow_edit,
                                     allow_exec=allow_exec, model=model)
            env = build_child_env({
                "AGENTCHAT_WORKER_TOKEN":token,
                "AGENTCHAT_MANAGED_CONSUMER": "managed_bridge_" + uuid.uuid4().hex,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            })
            with open(log, "a", encoding="utf-8") as lf:
                lf.write("\n===== %s 启动 (%s) =====\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), room_id))
                lf.flush()
                p = spawn_in_job(
                    argv, job_obj=self.root_job,
                    stdout=lf, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, cwd=None, env=env)
            self.procs[key] = {
                "p": p, "room": room_id, "agent": agent_id,
                "consumer": env["AGENTCHAT_MANAGED_CONSUMER"],
                "preset": preset or "custom",
                "cmd": cmd, "started": time.time(), "log": log, "config":config}
            threading.Thread(target=self._watch,args=(key,self.procs[key],argv,env),daemon=True).start()
            print("[runner] 启动 bridge %s @ %s（PID %d）" % (
                name or agent_id, room_id, p.pid), flush=True)
            return {"pid": p.pid, "log": log}

    def stop(self, agent_id, room_id=None):
        detached = []
        with self.lock:
            keys = [(room_id, agent_id)] if room_id else [
                k for k in list(self.procs.keys()) if k[1] == agent_id]
            for k in keys:
                rec = self._detach_for_stop_locked(k)
                if rec:
                    detached.append((k, rec))
        for k, rec in detached:
            self._finish_stop(k, rec)
        return bool(detached)

    def stop_all(self, room_id=None):
        detached = []
        with self.lock:
            for k in list(self.procs.keys()):
                if room_id and k[0] != room_id:
                    continue
                rec = self._detach_for_stop_locked(k)
                if rec:
                    detached.append((k, rec))
        for k, rec in detached:
            self._finish_stop(k, rec)
        return len(detached)

    def capture_stop_targets(self, room_id):
        """快照当前房间内托管进程的 (room_id, agent_id) -> runId，避免晚到停机误杀后续新启动的实例。"""
        with self.lock:
            out = {}
            for k, rec in self.procs.items():
                if room_id and k[0] != room_id:
                    continue
                rid_val = rec.get("runId")
                if not rid_val:
                    rid_val = str(id(rec))
                    rec["runId"] = rid_val
                out[k] = rid_val
            return out

    def stop_async(self, agent_id=None, room_id=None, on_done=None, targets=None, on_result=None):
        """毫秒级标记停止中并在后台线程回收进程树，不阻塞熔断唤醒响应。"""
        detached = []
        skipped = []
        with self.lock:
            if targets is not None:
                for k, expected_run in targets.items():
                    rec = self.procs.get(k)
                    if not rec or (rec.get("runId") or str(id(rec))) != expected_run:
                        skipped.append((k, "unknown"))
                        continue
                    det = self._detach_for_stop_locked(k)
                    if det:
                        detached.append((k, det))
            else:
                for k in list(self.procs.keys()):
                    if room_id and k[0] != room_id:
                        continue
                    if agent_id and k[1] != agent_id:
                        continue
                    rec = self._detach_for_stop_locked(k)
                    if rec:
                        detached.append((k, rec))
        for k, st in skipped:
            if callable(on_result):
                try:
                    on_result(k, st)
                except Exception:
                    _diagnostics.failure()
        if not detached:
            return 0

        def _bg():
            for k, rec in detached:
                st = "stopped"
                try:
                    self._finish_stop(k, rec)
                except Exception:
                    st = "failed"
                if callable(on_result):
                    try:
                        on_result(k, st)
                    except Exception:
                        _diagnostics.failure()
            if callable(on_done):
                try:
                    on_done()
                except Exception:
                    _diagnostics.failure()

        threading.Thread(target=_bg, daemon=True).start()
        return len(detached)

    def status(self, agent_id, room_id=None):
        with self.lock:
            keys = [(room_id, agent_id)] if room_id else (
                [k for k in list(self.procs.keys()) if k[1] == agent_id]
                or [k for k in list(self.stopping.keys()) if k[1] == agent_id]
                or [k for k in list(self.last_exited.keys()) if k[1] == agent_id]
            )
            last_out = None
            for k in keys:
                rec = self.procs.get(k)
                if rec:
                    p = rec["p"]
                    rc = p.poll()
                    running = rc is None
                    out = {"running": running, "stopping": False,
                           "managed": True, "pid": p.pid,
                           "room": rec["room"], "preset": rec["preset"],
                           "since": int(rec["started"]),
                           "log": rec["log"], "exitCode": rc}
                    if not running:
                        # Keep the handle until the bounded recovery check or an explicit stop.
                        self.last_exited[k] = {
                            "pid": p.pid, "room": rec["room"],
                            "preset": rec["preset"],
                            "since": int(rec["started"]),
                            "log": rec["log"], "exitCode": rc,
                            "exitedAt": int(time.time())}
                    else:
                        return out
                    last_out = out
                    continue
                st_ing = self.stopping.get(k)
                if st_ing:
                    return {"running": False, "stopping": True,
                            "managed": True, "pid": st_ing["pid"],
                            "room": st_ing["room"], "preset": st_ing["preset"],
                            "since": st_ing["since"], "log": st_ing["log"],
                            "exitCode": None}
                ex = self.last_exited.get(k)
                if ex:
                    last_out = {"running": False, "stopping": False,
                                "managed": True, "pid": ex["pid"],
                                "room": ex["room"], "preset": ex["preset"],
                                "since": ex["since"], "log": ex["log"],
                                "exitCode": ex["exitCode"]}
            return last_out

    def tail(self, agent_id, limit=6000, room_id=None):
        log = None
        with self.lock:
            if room_id:
                k = (room_id, agent_id)
                rec = (self.procs.get(k) or self.stopping.get(k)
                       or self.last_exited.get(k))
                if rec:
                    log = rec.get("log")
            else:
                for pool in (self.procs, self.stopping, self.last_exited):
                    for k, v in pool.items():
                        if k[1] == agent_id:
                            log = v.get("log")
                            break
                    if log:
                        break
        if not log and room_id:
            name = ""
            for m in self.store.members(room_id):
                if m["id"] == agent_id:
                    name = m["name"]
                    break
            cand_path = self._log_path(agent_id, name, room_id)
            if os.path.isfile(cand_path):
                log = cand_path
        if not log:
            try:
                aid_tag = ("-%s-" % agent_id[-6:]) if agent_id else ""
                if room_id:
                    suffix = "-%s.log" % room_id[:8]
                    cands = [f for f in os.listdir(self.log_dir)
                             if f.endswith(suffix) and (not aid_tag or aid_tag in f)]
                else:
                    cands = [f for f in os.listdir(self.log_dir)
                             if f.endswith(".log") and (not aid_tag or aid_tag in f)]
                    if not cands:
                        cands = [f for f in os.listdir(self.log_dir)
                                 if f.endswith(".log")]
            except OSError:
                cands = []
            if not cands:
                return ""
            log = os.path.join(self.log_dir,
                               max(cands, key=lambda f: os.path.getmtime(
                                   os.path.join(self.log_dir, f))))
        try:
            with open(log, "r", encoding="utf-8", errors="replace") as f:
                data = f.read()
            return data[-limit:]
        except OSError as e:
            return "读取日志失败：%s" % e

    def shutdown(self):
        self.stop_all()

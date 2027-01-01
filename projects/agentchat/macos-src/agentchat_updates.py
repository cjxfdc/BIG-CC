# -*- coding: utf-8 -*-
"""Desktop update preferences, checking and orderly exit coordination."""

import hashlib
from pathlib import Path
import subprocess
import sys
import threading
import time

from agentchat_update_trust import RELEASE_PAGE, UpdateError, download, json_write, select_release, stored

INTERVAL = 6 * 3600
DRAIN_SECONDS = 12


def _friendly_update_error(exc):
    if isinstance(exc, UpdateError):
        return str(exc)
    raw = f"{type(exc).__name__}: {exc}".lower()
    if any(k in raw for k in ("getaddrinfo failed", "11001", "name or service not known", "temporary failure in name resolution")):
        return "当前无法解析 GitHub 更新域名（网络未连接或未开启代理），请检查网络后点「重新检查」"
    if any(k in raw for k in ("timed out", "timeouterror", "10060")):
        return "连接 GitHub 更新源超时，请检查网络或本机代理后点「重新检查」"
    if any(k in raw for k in ("10054", "10061", "connectionreset", "connection refused", "eof occurred in violation")):
        return "GitHub 更新连接被重置或代理端口未就绪，请检查网络后点「重新检查」"
    return f"检查或下载未完成，请检查网络后重新检查（{type(exc).__name__}）"


class UpdateController:
    def __init__(self, server, installed, policy, installer=None):
        self.server = server
        self.installed = installed
        self.policy = policy
        self.installer = installer
        self.lock = threading.RLock()
        self.ingress = threading.RLock()
        self.exiting = False
        self.checking = False
        self.last_check = 0
        self.selection = {}
        self.prepared = None
        self.message = ""
        self.exit_status = ""
        self.apply = False
        self.stage = "idle"
        self.download_bytes = 0
        self.download_total = 0
        self.install_now_pending = False
        self.settings = installer.root / "preferences.json" if installer else None
        self.automatic = bool(self.settings and stored(self.settings).get("automatic"))
        self._exe_sha256 = self._compute_exe_digest()

    def _compute_exe_digest(self):
        try:
            target = Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__).resolve()
            if target.is_file():
                with target.open("rb") as f:
                    return hashlib.file_digest(f, "sha256").hexdigest()
        except Exception:
            pass
        return ""

    def status(self):
        with self.lock:
            pct = 0
            if self.download_total > 0:
                pct = min(100, int(self.download_bytes * 100 / self.download_total))
            elif self.prepared:
                pct = 100
            identity = self.installer.runtime_identity(self.installed) if self.installer else {
                "runningVersion": self.installed,
                "installDir": "",
                "installDirVersion": self.installed,
                "pendingSwitch": False,
                "versionMismatch": False,
                "lastSwitchState": "",
                "lastSwitchReason": "",
                "lastSwitchPhase": "",
                "lastSwitchTarget": "",
                "lastSwitchAt": 0,
            }
            pending_switch = bool(
                identity["pendingSwitch"] or self.apply or self.install_now_pending
                or self.exit_status == "draining" or self.stage == "installing"
            )
            channel = "stable" if self.policy.environment == "production" else self.policy.environment
            last_state = identity["lastSwitchState"]
            last_reason = identity["lastSwitchReason"]
            if self.exit_status == "deferred":
                last_state = "deferred"
                last_reason = "应用仍有在途任务或 B 待回传，更新已推迟，尚未安装切换"
            elif self.exit_status == "draining" or self.stage == "installing":
                last_state = "waiting"
                last_reason = "正在等待在途任务收尾并切换版本，尚未安装完成"
            return {
                "installed": self.installed,
                "runningVersion": identity["runningVersion"],
                "installDir": identity["installDir"],
                "installDirVersion": identity["installDirVersion"],
                "versionMismatch": identity["versionMismatch"],
                "channel": channel,
                "exeSha256": self._exe_sha256,
                "pendingSwitch": pending_switch,
                "lastSwitchState": last_state,
                "lastSwitchReason": last_reason,
                "lastSwitchPhase": identity["lastSwitchPhase"],
                "lastSwitchTarget": identity["lastSwitchTarget"],
                "lastSwitchAt": identity["lastSwitchAt"],
                "environment": self.policy.environment,
                "signedInstallAvailable": bool(self.policy.root and self.installer),
                "automatic": self.automatic, "checking": self.checking, "prepared": bool(self.prepared),
                "stage": self.stage,
                "downloadBytes": self.download_bytes,
                "downloadTotal": self.download_total,
                "downloadPercent": pct,
                "installNowPending": self.install_now_pending,
                "availableVersion": self.selection.get("version", ""),
                "releaseId": self.selection.get("releaseId"),
                "sha256": (self.selection.get("manifest") or {}).get("sha256", ""),
                "verified": self.selection.get("verified", False),
                "status": self.selection.get("status", "idle"),
                "reason": self.message or self.selection.get("reason", ""),
                "lastChecked": int(self.last_check),
                "exitStatus": self.exit_status, "releasePage": RELEASE_PAGE,
                "recoveryFolder": str(self.installer.root) if self.installer and
                    (self.installer.root / "恢复 AgentChat.cmd").is_file() else "",
            }

    def set_automatic(self, value):
        if value and not (self.policy.root and self.installer):
            raise UpdateError("此安装当前仅支持提醒和官方发布页")
        with self.lock:
            if self.exiting:
                raise UpdateError("已请求退出，请等待收尾")
            if self.settings:
                json_write(self.settings, {"automatic": value})
            self.automatic = value
            if not value:
                self.prepared = None
                self.install_now_pending = False
                self.download_bytes = 0
                self.download_total = 0
                if self.stage in ("downloading", "prepared"):
                    self.stage = "idle"
        if value:
            self.check()

    def install_now(self):
        if not (self.policy.root and self.installer):
            raise UpdateError("此安装当前仅支持提醒和官方发布页")
        exit_fn = getattr(self.server, "desktop_exit_fn", None)
        trigger_exit = False
        need_check = False
        with self.lock:
            if self.exiting:
                raise UpdateError("已请求退出并准备安装，请稍候")
            if self.settings:
                json_write(self.settings, {"automatic": True})
            self.automatic = True
            self.install_now_pending = True
            self.message = ""
            if self.prepared:
                trigger_exit = True
                self.stage = "installing"
            elif not self.checking:
                need_check = True
        if trigger_exit:
            if exit_fn:
                threading.Thread(target=exit_fn, daemon=True).start()
            return
        if need_check:
            self.check()

    def check(self):
        with self.lock:
            if self.checking or self.exiting:
                return
            self.checking = True
            self.stage = "checking"
            self.last_check = time.time()
            self.message = ""
        threading.Thread(target=self._check, daemon=True).start()

    def _on_download_progress(self, downloaded, total):
        with self.lock:
            self.stage = "downloading"
            self.download_bytes = int(downloaded)
            self.download_total = int(total)

    def _check(self):
        ledger_file = self.installer.root / "trust.json" if self.installer else None
        trigger_exit_after = False
        try:
            trust = stored(ledger_file) if ledger_file else {}
            persist = (lambda state: json_write(ledger_file, state)) if ledger_file else None
            selection = select_release(self.policy, self.installed, trust, persist=persist)
            self.server.security.note("update", "verified" if selection.get("verified") else
                                      "current" if selection.get("status") == "current" else "failed")
            with self.lock:
                self.selection = selection
                should_stage = (self.automatic or self.install_now_pending) and selection.get("verified") and self.installer
                ready = self.prepared == selection.get("manifest")
                if not ready:
                    self.prepared = None
                    self.download_bytes = 0
                    self.download_total = int((selection.get("manifest") or {}).get("size") or 0)
                if should_stage and not ready:
                    self.stage = "downloading"
                elif ready and selection.get("verified"):
                    self.stage = "prepared"
                else:
                    self.stage = "idle"
                    self.install_now_pending = False
            if should_stage and not ready:
                download(self.policy, selection["packageUrl"], self.installer.root / "download.zip",
                         selection["manifest"], on_progress=self._on_download_progress)
                self.server.security.note("update", "downloaded")
                with self.lock:
                    if self.automatic or self.install_now_pending:
                        self.installer.worker()
                        self.prepared = selection["manifest"]
                        self.download_bytes = int(selection["manifest"]["size"])
                        self.download_total = int(selection["manifest"]["size"])
                        self.stage = "prepared"
                        self.installer.log(f"已暂存 {selection['version']} · {selection['manifest']['sha256']}")
                        if self.install_now_pending:
                            self.stage = "installing"
                            trigger_exit_after = True
            elif should_stage and ready:
                with self.lock:
                    if self.install_now_pending:
                        self.stage = "installing"
                        trigger_exit_after = True
        except (UpdateError, OSError, KeyError, TypeError, ValueError) as exc:
            self.server.security.note("update", "failed")
            with self.lock:
                self.prepared = None
                self.install_now_pending = False
                self.stage = "error"
                self.selection = {"status": "error", "version": "", "verified": False}
                self.message = _friendly_update_error(exc)
            if self.installer:
                self.installer.log(self.message)
        finally:
            with self.lock:
                self.checking = False
        if trigger_exit_after:
            exit_fn = getattr(self.server, "desktop_exit_fn", None)
            if exit_fn:
                threading.Thread(target=exit_fn, daemon=True).start()

    def schedule(self, notify):
        # Notify once per version on this run. Preferences do not change the check-only default.
        def poll():
            last = ""
            while not self.server.closing:
                if time.time() - self.last_check >= INTERVAL:
                    self.check()
                status = self.status()
                candidate = status["availableVersion"]
                if candidate and candidate != last and not status["checking"]:
                    last = candidate
                    notify(f"发现 AgentChat {candidate}，可在设置中查看更新。")
                time.sleep(5)

        threading.Thread(target=poll, daemon=True).start()

    def allows_post(self, route, body):
        if not self.exiting:
            return True
        if route == "/api/human/push/execute":
            return body.get("action") in ("confirm_external", "mark_sent")
        if route == "/api/human/jobs/resolve":
            return body.get("action") == "human_confirmed"
        if route == "/api/messages":
            return bool(body.get("jobId") and body.get("attemptId"))
        return route in {
            "/api/dispatch/start", "/api/dispatch/complete", "/api/dispatch/fail", "/api/dispatch/unknown",
            "/api/progress", "/api/bridge/status", "/api/bridge/usage", "/api/human/push/list",
            "/api/human/push/submit-body", "/api/human/push/ack-copy", "/api/human/update/status",
        }

    def busy(self):
        with self.server.store.lock:
            row = self.server.store.conn.execute(
                "SELECT 1 FROM dispatch_attempts WHERE status IN ('claimed','started') "
                "OR (mode='window_push' AND status='sent_unknown') LIMIT 1").fetchone()
        return bool(row)

    def request_exit(self, on_exit, on_deferred):
        # Only real exits call here. Work already accepted may complete during the drain.
        with self.ingress, self.lock:
            if self.exiting:
                return
            if not (self.automatic and self.prepared and self.installer):
                on_exit()
                return
            self.exiting = True
            self.exit_status = "draining"

        def drain():
            deadline = time.monotonic() + DRAIN_SECONDS
            while True:
                with self.ingress, self.lock:
                    if not self.busy():
                        try:
                            json_write(self.installer.root / "apply.json", {
                                "manifest": self.prepared,
                                "testConfig": str(self.policy.config) if self.policy.config else None,
                            })
                        except OSError:
                            break
                        self.apply = True
                        self.exit_status = "ready"
                        on_exit()
                        return
                    if time.monotonic() >= deadline:
                        break
                time.sleep(0.15)
            with self.ingress, self.lock:
                self.exiting = False
                self.install_now_pending = False
                self.stage = "prepared" if self.prepared else "idle"
                self.exit_status = "deferred"
            with self.server.cond:
                self.server.cond.notify_all()
            message = "应用仍有在途任务或 B 待回传，更新已推迟"
            self.installer.log(message)
            self.installer.record_status("deferred", message, old_version=self.installed,
                                         target_version=(self.prepared or {}).get("version", ""), phase="deferred")
            on_deferred(message)

        threading.Thread(target=drain, daemon=True).start()

    def launch_worker(self, *, relaunch=False):
        if self.apply:
            import sys
            exe = self.installer.worker()
            argv = [str(exe), "--update-apply"]
            if relaunch:
                argv.append("--relaunch")
            kw = {"cwd": exe.parent}
            if sys.platform == "win32":
                kw["creationflags"] = subprocess.CREATE_NO_WINDOW
            subprocess.Popen(argv, **kw)

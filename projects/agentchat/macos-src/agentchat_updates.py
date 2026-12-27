# -*- coding: utf-8 -*-
"""Desktop update preferences, checking and orderly exit coordination."""

import subprocess
import threading
import time

from agentchat_update_trust import RELEASE_PAGE, UpdateError, download, json_write, select_release, stored

INTERVAL = 6 * 3600
DRAIN_SECONDS = 12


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
        self.settings = installer.root / "preferences.json" if installer else None
        self.automatic = bool(self.settings and stored(self.settings).get("automatic"))

    def status(self):
        with self.lock:
            return {
                "installed": self.installed, "environment": self.policy.environment,
                "signedInstallAvailable": bool(self.policy.root and self.installer),
                "automatic": self.automatic, "checking": self.checking, "prepared": bool(self.prepared),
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
        if value:
            self.check()

    def check(self):
        with self.lock:
            if self.checking or self.exiting:
                return
            self.checking = True
            self.last_check = time.time()
            self.message = ""
        threading.Thread(target=self._check, daemon=True).start()

    def _check(self):
        ledger_file = self.installer.root / "trust.json" if self.installer else None
        try:
            trust = stored(ledger_file) if ledger_file else {}
            persist = (lambda state: json_write(ledger_file, state)) if ledger_file else None
            selection = select_release(self.policy, self.installed, trust, persist=persist)
            with self.lock:
                self.selection = selection
                should_stage = self.automatic and selection.get("verified") and self.installer
                ready = self.prepared == selection.get("manifest")
                if not ready:
                    self.prepared = None
            if should_stage and not ready:
                download(self.policy, selection["packageUrl"], self.installer.root / "download.zip",
                         selection["manifest"])
                with self.lock:
                    if self.automatic:
                        self.installer.worker()
                        self.prepared = selection["manifest"]
                        self.installer.log(f"已暂存 {selection['version']} · {selection['manifest']['sha256']}")
        except (UpdateError, OSError, KeyError, TypeError, ValueError) as exc:
            with self.lock:
                self.prepared = None
                self.message = f"检查或下载未完成，可重新检查（{type(exc).__name__}）"
            if self.installer:
                self.installer.log(self.message)
        finally:
            with self.lock:
                self.checking = False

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
                self.exit_status = "deferred"
            with self.server.cond:
                self.server.cond.notify_all()
            message = "应用仍有在途任务或 B 待回传，更新已推迟"
            self.installer.log(message)
            on_deferred(message)

        threading.Thread(target=drain, daemon=True).start()

    def launch_worker(self):
        if self.apply:
            import sys
            exe = self.installer.worker()
            kw = {"cwd": exe.parent}
            if sys.platform == "win32":
                kw["creationflags"] = subprocess.CREATE_NO_WINDOW
            subprocess.Popen([str(exe), "--update-apply"], **kw)

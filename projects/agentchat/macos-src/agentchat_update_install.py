# -*- coding: utf-8 -*-
"""Offline bootstrap verification, same-volume installation and recovery."""

import argparse
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from uuid import uuid4
from zipfile import ZipFile

from agentchat_update_trust import (
    Policy, UpdateError, app_version, check_package, json_write, select_release, stored,
    unpack, validate_keyring, validate_manifest,
)


class InstallLease:
    """Shared by the normal desktop process and the recovery worker."""

    def __init__(self, root):
        self.path = root / "install.lock"
        self.file = None

    def acquire(self, seconds=0):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + seconds
        handle = self.path.open("a+b")
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.file = handle
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    return False
                time.sleep(0.1)

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


def plain(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise UpdateError("安装与数据目录不能包含链接或重解析点")


def update_root(install):
    install = Path(install).absolute()
    current = install.parent
    while current != current.parent:
        plain(current)
        current = current.parent
    if install.exists():
        plain(install)
    root = install.with_name(install.name + "-AgentChat恢复")
    if root.exists():
        plain(root)
    return root


def db_inventory(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=6)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise UpdateError("数据库完整性检查失败")
        info = {}
        existing_tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for name in ("rooms", "room_members", "messages", "tasks", "dispatch_jobs",
                     "dispatch_attempts", "work_versions", "work_decisions",
                     "collaboration_receipts", "collaboration_assignments"):
            info[name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        for name in ("task_decisions", "workflow_templates", "workflow_plans",
                     "review_runs", "review_jobs", "evidence_rounds",
                     "change_requests", "work_checks"):
            if name in existing_tables:
                info[name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        info["maxMessageSeq"] = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM messages").fetchone()[0]
        for digest, suffix, size in conn.execute("SELECT DISTINCT digest,suffix,size FROM work_versions"):
            if not re.fullmatch(r"[0-9a-f]{64}", digest) or not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                raise UpdateError("成果快照引用格式无效")
            artifact = db.parent / "work-artifacts" / (digest + suffix)
            plain(artifact)
            with artifact.open("rb") as file:
                if artifact.stat().st_size != size or hashlib.file_digest(file, "sha256").hexdigest() != digest:
                    raise UpdateError("成果快照校验失败")
    return info


def copy_profile(source, target):
    plain(source)
    for path in source.rglob("*"):
        plain(path)
    target.mkdir()
    for file in source.iterdir():
        if file.name in {"agentchat.db", "agentchat.db-wal", "agentchat.db-shm", "port.json"}:
            continue
        destination = target / file.name
        if file.is_dir():
            shutil.copytree(file, destination)
        else:
            shutil.copy2(file, destination)
    database = source / "agentchat.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=6)) as original:
        with closing(sqlite3.connect(target / "agentchat.db")) as copied:
            original.backup(copied)
    return db_inventory(target / "agentchat.db")


class Installer:
    def __init__(self, install):
        self.install = Path(install).absolute()
        self.root = update_root(self.install)
        self.journal = self.root / "transaction.json"
        self.status_file = self.root / "last_status.json"
        self.lease = InstallLease(self.root)

    def record_status(self, state, reason="", *, old_version="", target_version="", phase=""):
        """Persist explicit switch outcome so waiting/timeout/failure is never reported as success."""
        payload = {
            "state": str(state or "idle"),
            "reason": str(reason or ""),
            "oldVersion": str(old_version or ""),
            "targetVersion": str(target_version or ""),
            "phase": str(phase or ""),
            "updatedAt": int(time.time() * 1000),
            "atText": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            json_write(self.status_file, payload)
        except OSError:
            pass
        return payload

    def runtime_identity(self, running_version):
        """Report running version, on-disk install version, pending switch and last switch outcome."""
        disk_version = ""
        try:
            internal = self.install / "_internal"
            if (internal / "version_info.txt").is_file():
                disk_version = app_version(internal)
        except Exception:
            disk_version = ""
        journal = {}
        try:
            journal = stored(self.journal)
        except Exception:
            journal = {}
        last = {}
        try:
            last = stored(self.status_file)
        except Exception:
            last = {}
        apply_pending = (self.root / "apply.json").is_file()
        in_transition = journal.get("phase") in ("preparing", "backed-up", "switching", "old-moved", "candidate-moved", "preserving")
        mismatch = bool(disk_version and running_version and disk_version != running_version)
        pending_switch = bool(apply_pending or in_transition or mismatch)
        switch_state = last.get("state") or ""
        switch_reason = last.get("reason") or ""
        if not switch_state and journal.get("phase"):
            ph = journal["phase"]
            switch_state = {
                "confirmed": "confirmed",
                "automatically-restored": "rolled_back",
                "manual-restored": "manual_restored",
            }.get(ph, "pending")
        # Waiting or timeout must never be represented as confirmed success.
        if switch_state == "confirmed" and pending_switch and mismatch:
            switch_state = "pending_restart"
            switch_reason = f"磁盘已切换至 {disk_version}，当前进程仍在运行 {running_version}，请重启生效"
        return {
            "runningVersion": str(running_version or ""),
            "installDir": str(self.install),
            "installDirVersion": disk_version,
            "pendingSwitch": pending_switch,
            "versionMismatch": mismatch,
            "lastSwitchState": switch_state,
            "lastSwitchReason": switch_reason,
            "lastSwitchPhase": journal.get("phase", ""),
            "lastSwitchTarget": last.get("targetVersion") or journal.get("version", ""),
            "lastSwitchAt": last.get("updatedAt") or 0,
        }

    def log(self, message):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "update.log").open("a", encoding="utf-8") as file:
            file.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(message) + "\n")

    def phase(self, record, name):
        record["phase"] = name
        json_write(self.journal, record)
        self.log(f"{record['id']} {name} · {record['oldVersion']} → {record['version']}")

    def run_paths(self, record):
        if not re.fullmatch(r"[a-f0-9]{32}", record.get("id", "")):
            raise UpdateError("恢复事务编号无效")
        run = self.root / "transactions" / record["id"]
        for path in (self.root / "transactions", run, run / "previous"):
            if path.exists():
                plain(path)
        return run, run / "previous"

    def recovery_needed(self):
        return stored(self.journal).get("phase") in ("switching", "old-moved", "candidate-moved", "preserving")

    def recover(self, *, manual=False):
        record = stored(self.journal)
        phase = record.get("phase")
        if not record or not (self.recovery_needed() or (manual and phase in ("confirmed", "preserving"))):
            return False
        run, previous = self.run_paths(record)
        if phase == "confirmed":
            if app_version(self.install / "_internal") != record["version"]:
                raise UpdateError("当前版本与本次备份不对应")
            db = self.install / "app-data" / "agentchat.db"
            record["preservedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            record["preservedInventory"] = db_inventory(db)
            json_write(self.root / "preferences.json", {"automatic": False})
            self.phase(record, "preserving")
        if previous.exists():
            if self.install.exists():
                plain(self.install)
                target = run / ("preserved-new-version" if manual or phase == "preserving" else "unopened-candidate")
                self.install.rename(target)
            previous.rename(self.install)
        if not self.install.exists():
            raise UpdateError("恢复后安装目录不存在")
        self.phase(record, "manual-restored" if manual or phase == "preserving" else "automatically-restored")
        return True

    def worker(self):
        stable = self.root / "worker"
        executable = stable / "AgentChat.exe"
        need_refresh = True
        if executable.is_file():
            plain(stable)
            plain(executable)
            try:
                if app_version(stable / "_internal") == app_version(self.install / "_internal"):
                    need_refresh = False
            except Exception:
                need_refresh = True
        if need_refresh:
            temp = self.root / ("worker-" + uuid4().hex)
            temp.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.install / "AgentChat.exe", temp / "AgentChat.exe")
            shutil.copytree(self.install / "_internal", temp / "_internal")
            if stable.exists():
                old_worker = self.root / ("worker-prev-" + uuid4().hex)
                try:
                    stable.rename(old_worker)
                    shutil.rmtree(old_worker, ignore_errors=True)
                except OSError:
                    shutil.rmtree(temp, ignore_errors=True)
                    return executable
            temp.rename(stable)
        (self.root / "恢复 AgentChat.cmd").write_text(
            '@echo off\n"%~dp0worker\\AgentChat.exe" --update-recover\n', encoding="ascii")
        (self.root / "手动回退并保留新版数据.cmd").write_text(
            '@echo off\n"%~dp0worker\\AgentChat.exe" --update-rollback\n', encoding="ascii")
        return executable

    def snapshot_size(self):
        return sum(file.stat().st_size for file in (self.install / "app-data").rglob("*") if file.is_file())

    def install_release(self, package, selection, *, fault="", progress=None):
        def _step(pct, text):
            if progress:
                try:
                    progress(pct, text)
                except Exception:
                    pass

        manifest = selection["manifest"]
        _step(25, f"正在核验安装包签名与指纹（v{manifest['version']}）…")
        check_package(package, manifest)
        with ZipFile(package) as archive:
            needed = min(sum(item.file_size for item in archive.infolist()), 768 * 1024**2)
        if shutil.disk_usage(self.root).free < needed + self.snapshot_size() + 64 * 1024**2:
            raise UpdateError("同卷磁盘空间不足")
        record = {"id": uuid4().hex, "oldVersion": app_version(self.install / "_internal"),
                  "version": manifest["version"], "sha256": manifest["sha256"],
                  "releaseId": selection.get("releaseId"), "backupAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        run, previous = self.run_paths(record)
        run.mkdir(parents=True)
        self.phase(record, "preparing")
        _step(45, f"正在解压新版程序文件（v{manifest['version']}）…")
        unpack(package, run)
        candidate = run / "AgentChat"
        if app_version(candidate / "_internal") != manifest["version"]:
            raise UpdateError("ZIP 内程序版本与签名清单不符")
        _step(62, "正在安全备份您的数据（app-data）…")
        record["backupInventory"] = copy_profile(self.install / "app-data", candidate / "app-data")
        self.phase(record, "backed-up")
        if fault == "after-backup":
            os._exit(82)
        _step(78, "正在对新版程序执行启动健康检查…")
        health = run / "health.json"
        nonce = uuid4().hex
        executable = candidate / "AgentChat.exe"
        probe = subprocess.run([str(executable), "--update-health", str(candidate / "app-data"),
                                str(health), nonce], cwd=run, timeout=35,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        outcome = stored(health)
        if (fault == "health-failure" or probe.returncode or outcome.get("nonce") != nonce
                or outcome.get("version") != manifest["version"]
                or outcome.get("inventory") != record["backupInventory"]):
            raise UpdateError("新版维护模式健康检查失败")
        _step(92, "正在无损切换新版程序目录…")
        self.phase(record, "switching")
        self.install.rename(previous)
        self.phase(record, "old-moved")
        if fault == "old-moved":
            os._exit(83)
        candidate.rename(self.install)
        self.phase(record, "candidate-moved")
        if fault == "candidate-moved":
            os._exit(84)
        self.phase(record, "confirmed")
        self.record_status("confirmed", f"已切换至 {manifest['version']}",
                           old_version=record["oldVersion"], target_version=manifest["version"], phase="confirmed")
        _step(100, f"已升级至 v{manifest['version']}，正在启动新版 AgentChat…")

    def apply_requested(self, *, progress=None):
        request_file = self.root / "apply.json"
        request = stored(request_file)
        if not request:
            return False
        try:
            if not stored(self.root / "preferences.json").get("automatic"):
                raise UpdateError("自动安装已关闭")
            if progress:
                progress(18, "正在连接校验最新官方签名清单…")
            policy = Policy(config=request.get("testConfig"), install=self.install)
            if not policy.root:
                raise UpdateError("没有可信签名根")
            ledger_file = self.root / "trust.json"
            trust = stored(ledger_file)
            selected = select_release(policy, app_version(self.install / "_internal"), trust,
                                      persist=lambda state: json_write(ledger_file, state))
            if selected.get("manifest") != request.get("manifest"):
                raise UpdateError("安装前重新验签失败或发现更新内容已变化")
            fault = stored(policy.config).get("fault", "") if policy.environment == "test" else ""
            self.install_release(self.root / "download.zip", selected, fault=fault, progress=progress)
        finally:
            request_file.unlink(missing_ok=True)
        return True


class _UpdateProgressWindow:
    """Lightweight topmost Tkinter progress window shown during production update apply."""

    def __init__(self, enabled=False):
        self.enabled = bool(enabled and sys.platform == "win32")
        self._state = {"pct": 8, "text": "正在等待旧版 AgentChat 安全退出…", "closed": False}
        self._thread = None
        if self.enabled:
            import threading
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def _run(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            root = tk.Tk()
            root.title("AgentChat 正在更新")
            root.resizable(False, False)
            root.attributes("-topmost", True)
            w, h = 420, 150
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            root.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")
            root.configure(bg="#FFFFFF")
            root.protocol("WM_DELETE_WINDOW", lambda: None)

            tk.Label(root, text="AgentChat 正在安装更新", font=("Microsoft YaHei UI", 12, "bold"),
                     bg="#FFFFFF", fg="#111827").pack(anchor="w", padx=22, pady=(18, 6))
            status_var = tk.StringVar(value=self._state["text"])
            tk.Label(root, textvariable=status_var, font=("Microsoft YaHei UI", 9),
                     bg="#FFFFFF", fg="#4B5563", wraplength=376, justify="left").pack(anchor="w", padx=22, pady=(0, 10))
            bar = ttk.Progressbar(root, orient="horizontal", length=376, mode="determinate", maximum=100)
            bar["value"] = self._state["pct"]
            bar.pack(padx=22, pady=(0, 8))
            pct_var = tk.StringVar(value=f"{self._state['pct']}% · 完成后将自动启动新版，请勿重复点击图标")
            tk.Label(root, textvariable=pct_var, font=("Microsoft YaHei UI", 8),
                     bg="#FFFFFF", fg="#6B7280").pack(anchor="w", padx=22)

            def _tick():
                if self._state["closed"]:
                    root.destroy()
                    return
                pct = int(self._state["pct"])
                status_var.set(self._state["text"])
                bar["value"] = pct
                pct_var.set(f"{pct}% · 完成后将自动启动新版，请勿重复点击图标")
                root.after(120, _tick)

            root.after(120, _tick)
            root.mainloop()
        except Exception:
            pass

    def update(self, pct, text):
        self._state["pct"] = max(0, min(100, int(pct)))
        self._state["text"] = str(text)

    def close(self):
        self._state["closed"] = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)


def _show_win_notice(title, text, *, error=False):
    if sys.platform != "win32":
        return
    try:
        import ctypes
        flags = (0x10 if error else 0x40) | 0x40000  # MB_ICONERROR / MB_ICONINFORMATION | MB_TOPMOST
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title), flags)
    except Exception:
        pass


def maintain(here, args):
    if args.update_health:
        data, target, nonce = args.update_health
        data = Path(data).resolve(strict=True)
        if data != (Path(sys.executable).parent / "app-data").resolve() or "transactions" not in data.parts:
            raise UpdateError("维护检查只能使用隔离的暂存数据")
        from agentchat_core import Store

        store = Store(str(data / "agentchat.db"))
        store.close()
        json_write(Path(target), {"nonce": nonce, "version": app_version(here),
                                 "inventory": db_inventory(data / "agentchat.db")})
        return 0
    if not getattr(sys, "frozen", False):
        raise UpdateError("恢复进程必须使用打包版")
    root = Path(sys.executable).resolve().parent.parent
    install = Path(stored(root / "install.json")["directory"]).absolute()
    installer = Installer(install)
    relaunch = bool(getattr(args, "relaunch", False))
    ui = _UpdateProgressWindow(enabled=relaunch and (args.update_apply or args.update_recover))
    if installer.root != root or not installer.lease.acquire(25 if args.update_apply or args.update_recover else 0):
        ui.close()
        installer.record_status("timeout", "旧版 AgentChat 尚未完全退出（等待超时），本次未安装切换", phase="lease_timeout")
        installer.log("等待旧版退出超时，未执行安装切换")
        if relaunch:
            _show_win_notice("AgentChat 更新提示", "旧版 AgentChat 尚未完全退出，更新已暂停。请彻底退出后重新打开重试。", error=True)
        raise UpdateError("AgentChat 尚在运行或恢复入口与安装目录不匹配")
    applied = False
    try:
        if args.update_rollback:
            installer.recover(manual=True)
            installer.record_status("manual_restored", "已手动回退至原版本并保留新版数据", phase="manual-restored")
        else:
            restored = installer.recover()
            if restored or args.update_recover:
                (installer.root / "apply.json").unlink(missing_ok=True)
                installer.record_status("rolled_back", "已自动恢复原版本", phase="automatically-restored")
                ui.update(100, "已自动恢复原版本，正在重新启动 AgentChat…")
                applied = True
            elif args.update_apply:
                applied = bool(installer.apply_requested(progress=ui.update))
    except (UpdateError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        installer.log(f"更新停止：{exc}")
        installer.recover()
        installer.record_status("failed", f"安装未完成并已回滚：{exc}", phase="failed")
        ui.close()
        if relaunch:
            _show_win_notice(
                "AgentChat 更新未完成",
                f"安装过程中遇到问题：{exc}\n\n已自动回滚到原版本，您的数据完整保留。可重新打开 AgentChat 后再试。",
                error=True,
            )
        return 5
    finally:
        installer.lease.close()
    if relaunch:
        exe = installer.install / "AgentChat.exe"
        if exe.is_file():
            try:
                subprocess.Popen([str(exe)], cwd=str(installer.install))
                if applied:
                    time.sleep(1.2)
            except Exception as exc:
                installer.log(f"自动重启新版失败：{exc}")
        ui.close()
    return 0


def offline_verify():
    """Verify U1 with an independently obtained root and verifier, before executing the ZIP."""
    parser = argparse.ArgumentParser(description=offline_verify.__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--root-public-key-file", type=Path, required=True)
    parser.add_argument("--installed", default="2.6.22.3")
    parser.add_argument("--environment", choices=("test", "production"), required=True)
    args = parser.parse_args()
    policy = Policy()
    policy.environment = args.environment
    policy.root = args.root_public_key_file.read_text(encoding="ascii").strip()
    contents = args.evidence
    ring = validate_keyring(policy, (contents / "agentchat-keyring.json").read_bytes(),
                            (contents / "agentchat-keyring.sig").read_bytes(), 0, int(time.time()))
    manifest = validate_manifest(policy, (contents / "agentchat-update.json").read_bytes(),
                                 (contents / "agentchat-update.sig").read_bytes(), ring,
                                 args.installed, int(time.time()), bootstrap=True)
    check_package(args.bundle, manifest)
    print(f"{manifest['product']} {manifest['version']} · {policy.environment} · {manifest['sha256']}")


if __name__ == "__main__":
    offline_verify()

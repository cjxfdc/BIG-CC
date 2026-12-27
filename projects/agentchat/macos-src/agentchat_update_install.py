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
        self.lease = InstallLease(self.root)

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
        if executable.is_file():
            plain(stable)
            plain(executable)
        else:
            temp = self.root / ("worker-" + uuid4().hex)
            temp.mkdir()
            shutil.copy2(self.install / "AgentChat.exe", temp / "AgentChat.exe")
            shutil.copytree(self.install / "_internal", temp / "_internal")
            temp.rename(stable)
        (self.root / "恢复 AgentChat.cmd").write_text(
            '@echo off\n"%~dp0worker\\AgentChat.exe" --update-recover\n', encoding="ascii")
        (self.root / "手动回退并保留新版数据.cmd").write_text(
            '@echo off\n"%~dp0worker\\AgentChat.exe" --update-rollback\n', encoding="ascii")
        return executable

    def snapshot_size(self):
        return sum(file.stat().st_size for file in (self.install / "app-data").rglob("*") if file.is_file())

    def install_release(self, package, selection, *, fault=""):
        manifest = selection["manifest"]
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
        unpack(package, run)
        candidate = run / "AgentChat"
        if app_version(candidate / "_internal") != manifest["version"]:
            raise UpdateError("ZIP 内程序版本与签名清单不符")
        record["backupInventory"] = copy_profile(self.install / "app-data", candidate / "app-data")
        self.phase(record, "backed-up")
        if fault == "after-backup":
            os._exit(82)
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

    def apply_requested(self):
        request_file = self.root / "apply.json"
        request = stored(request_file)
        if not request:
            return False
        try:
            if not stored(self.root / "preferences.json").get("automatic"):
                raise UpdateError("自动安装已关闭")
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
            self.install_release(self.root / "download.zip", selected, fault=fault)
        finally:
            request_file.unlink(missing_ok=True)
        return True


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
    if installer.root != root or not installer.lease.acquire(25 if args.update_apply or args.update_recover else 0):
        raise UpdateError("AgentChat 尚在运行或恢复入口与安装目录不匹配")
    try:
        if args.update_rollback:
            installer.recover(manual=True)
        else:
            restored = installer.recover()
            if restored or args.update_recover:
                (installer.root / "apply.json").unlink(missing_ok=True)
            elif args.update_apply:
                installer.apply_requested()
    except (UpdateError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        installer.log(f"更新停止：{exc}")
        installer.recover()
        return 5
    finally:
        installer.lease.close()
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

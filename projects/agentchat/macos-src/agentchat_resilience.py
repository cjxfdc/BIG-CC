# -*- coding: utf-8 -*-
"""2.9.1.0 兼容、性能与故障演练（一致性备份迁移、跨版防误开、四组版本混用能力矩阵、脱敏诊断与五大功能停用开关）。"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time


CURRENT_SCHEMA_VERSION = 300
MIN_READER_VERSION = "2.9.1.0"

FEATURE_SWITCH_META = {
    "task_cards": {
        "label": "任务卡与完成层级",
        "fallbackBehavior": "停用后退回原有消息流与基础派单状态，历史任务记录只读保留，已执行派单不重放。",
        "dataRetention": "保留 dispatch_jobs / messages 全部历史。",
        "recoverySteps": "重新开启 task_cards 开关即可恢复任务卡视图。",
    },
    "office_evidence": {
        "label": "Word / Excel 只读证据核对",
        "fallbackBehavior": "停用后停止新建结构化解析与跨文件对照，保留原文本对比与历史留存快照只读查看。",
        "dataRetention": "保留 work_artifacts / work_versions 全部快照与摘要。",
        "recoverySteps": "重新开启 office_evidence 开关即可恢复 Office 证据提取。",
    },
    "planner": {
        "label": "项目经理与可确认计划",
        "fallbackBehavior": "停用后停止新建简报/团队推荐/计划预览，原有手工派单与自由讨论照常可用，已确认批次不重放。",
        "dataRetention": "保留 plan_briefs / workflow_plans / plan_change_logs 只读历史。",
        "recoverySteps": "重新开启 planner 开关即可恢复规划功能。",
    },
    "memory": {
        "label": "分层记忆与上下文透明",
        "fallbackBehavior": "停用后停止向任何任务注入分层记忆条目，仅沿用当前消息与原有置顶作用域。",
        "dataRetention": "保留 memory_entries 与 context_assembly_logs 只读记录。",
        "recoverySteps": "重新开启 memory 开关并复核有效条目后恢复注入。",
    },
    "scheduler": {
        "label": "多项目并发调度与通知合并",
        "fallbackBehavior": "停用后退回原单空间直接派单领取，已生效暂停与配额继续生效。",
        "dataRetention": "保留 scheduler_config / mobile_notifications 历史记录。",
        "recoverySteps": "重新开启 scheduler 开关即可恢复全局公平调度。",
    },
}


def _now_ms():
    return int(time.time() * 1000)


def _ver_tuple(ver_str):
    parts = []
    for tok in str(ver_str or "0").split("."):
        digits = "".join(ch for ch in tok if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def ensure_resilience_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feature_switches (
            feature_key TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(CURRENT_SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('min_reader_version', ?)",
        (MIN_READER_VERSION,),
    )
    conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")


# ==================== 91-01 / 91-02 一致性备份、防旧版误开与恢复校验 ====================
def check_db_compat_for_reader(db_path, reader_version):
    """91-02: 禁止旧程序直接打开迁移后的新库（fail-closed）。"""
    con = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    try:
        u_ver = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        min_ver = ""
        try:
            row = con.execute("SELECT value FROM meta WHERE key='min_reader_version'").fetchone()
            min_ver = row[0] if row else ""
        except sqlite3.OperationalError:
            min_ver = ""
    finally:
        con.close()

    if min_ver and _ver_tuple(reader_version) < _ver_tuple(min_ver):
        return {
            "compatible": False,
            "readerVersion": reader_version,
            "minReaderVersion": min_ver,
            "schemaVersion": u_ver,
            "reason": f"当前程序版本（{reader_version}）低于数据库最低可读版本（{min_ver}），禁止直接打开新库以防损坏，请先升级程序或从升级前备份恢复",
        }
    return {
        "compatible": True,
        "readerVersion": reader_version,
        "minReaderVersion": min_ver or "2.6.35.1",
        "schemaVersion": u_ver,
        "reason": "",
    }


def prepare_upgrade_isolated_dir(data_dir):
    """R12: 升级前一致性备份并隔离 v3 新版数据库目录，防止已分发的旧程序沿原路径写入新库。"""
    root = Path(data_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    v3_dir = root / "v3"
    v3_db = v3_dir / "agentchat.db"
    legacy_db = root / "agentchat.db"

    if v3_db.is_file():
        return {"dbPath": str(v3_db), "isolated": True, "upgraded": False, "backupDir": ""}

    if legacy_db.is_file() and legacy_db.stat().st_size > 0:
        con = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
        try:
            u_ver = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
            min_ver = ""
            try:
                row = con.execute("SELECT value FROM meta WHERE key='min_reader_version'").fetchone()
                min_ver = row[0] if row else ""
            except sqlite3.OperationalError:
                min_ver = ""
        finally:
            con.close()

        is_legacy = (u_ver < CURRENT_SCHEMA_VERSION) and (
            not min_ver or _ver_tuple(min_ver) < _ver_tuple(MIN_READER_VERSION)
        )
        if is_legacy:
            backup_dir = root / "pre-upgrade-backup"
            if backup_dir.exists():
                backup_dir = root / f"pre-upgrade-backup-{_now_ms()}"
            manifest = backup_db_consistent(legacy_db, backup_dir)
            restore_db_to_empty_dir(backup_dir, v3_dir)
            # R01 迁移隔离防护：旧库升级至 v3 时，把缺少显式 v3 来源的历史 work_checks 批准记录显式降级为待核
            try:
                v3_con = sqlite3.connect(str(v3_db))
                try:
                    has_wc = v3_con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_checks'"
                    ).fetchone()
                    if has_wc:
                        rows = v3_con.execute("SELECT decision_id, check_json FROM work_checks").fetchall()
                        changed = False
                        for did, raw_chk in rows:
                            try:
                                obj = json.loads(raw_chk) if raw_chk else {}
                            except Exception:
                                obj = {}
                            if isinstance(obj, dict) and obj.get("decisionSource") != "explicit_v3":
                                prev_dk = str(obj.get("decisionKind") or "").strip().lower()
                                if prev_dk in ("", "approve"):
                                    obj["legacyDecisionKind"] = prev_dk or "unspecified"
                                    obj["decisionKind"] = "pending_review"
                                    obj["legacyUnverified"] = True
                                    v3_con.execute(
                                        "UPDATE work_checks SET check_json=? WHERE decision_id=?",
                                        (json.dumps(obj, ensure_ascii=False), did),
                                    )
                                    changed = True
                        if changed:
                            v3_con.commit()
                finally:
                    v3_con.close()
            except Exception:
                pass
            pointer = {
                "isolated": True,
                "legacyDbPath": str(legacy_db),
                "isolatedDbPath": str(v3_db),
                "backupDir": str(backup_dir),
                "legacySha256": manifest["sha256"],
                "upgradedAt": _now_ms(),
            }
            (root / "v3-isolation.json").write_text(
                json.dumps(pointer, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return {"dbPath": str(v3_db), "isolated": True, "upgraded": True, "backupDir": str(backup_dir)}

    return {"dbPath": str(legacy_db), "isolated": False, "upgraded": False, "backupDir": ""}


def _db_table_counts(con):
    tables = [
        r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    counts = {}
    for t in tables:
        try:
            counts[t] = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
        except sqlite3.OperationalError:
            counts[t] = -1
    return counts


def _sha256_file(path):
    h = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _db_required_snapshots(con):
    """读取数据库中 work_versions 登记的全部成果快照文件规格（文件名 -> {sha256, size, versionIds}）。"""
    required = {}
    has_tbl = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_versions'"
    ).fetchone()
    if not has_tbl:
        return required
    for vid, digest, suffix, size in con.execute(
        "SELECT id, digest, suffix, size FROM work_versions"
    ).fetchall():
        fname = f"{digest}{suffix}"
        entry = required.setdefault(fname, {
            "filename": fname, "sha256": str(digest or "").lower(),
            "size": int(size or 0), "versionIds": [],
        })
        entry["versionIds"].append(vid)
    return required


def backup_db_consistent(src_db_path, backup_dir):
    """91-02 / R11: 使用 SQLite 在线备份 API 生成一致性数据库与成果快照备份及摘要清单。"""
    src_p = Path(src_db_path).resolve()
    src_art_dir = src_p.parent / "work-artifacts"
    bdir = Path(backup_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    dst_p = bdir / src_p.name
    src_con = sqlite3.connect(str(src_p))
    dst_con = sqlite3.connect(str(dst_p))
    try:
        src_con.backup(dst_con)
        counts = _db_table_counts(dst_con)
        u_ver = int(dst_con.execute("PRAGMA user_version").fetchone()[0] or 0)
        required_snaps = _db_required_snapshots(dst_con)
    finally:
        dst_con.close()
        src_con.close()

    # R11: 同步备份全部已登记的成果快照文件与目录中留存快照，并逐件校验 SHA-256 与大小
    dst_art_dir = bdir / "work-artifacts"
    artifacts_manifest = []
    copied_names = set()
    if required_snaps or (src_art_dir.is_dir() and any(src_art_dir.iterdir())):
        dst_art_dir.mkdir(parents=True, exist_ok=True)

    for fname, spec in sorted(required_snaps.items()):
        src_snap = src_art_dir / fname
        if not src_snap.is_file() or src_snap.is_symlink():
            raise ValueError(f"成果快照缺失或不可读，无法生成一致性备份：{fname}")
        dst_snap = dst_art_dir / fname
        shutil.copyfile(src_snap, dst_snap)
        snap_sha, snap_size = _sha256_file(dst_snap)
        if snap_sha != spec["sha256"] or snap_size != spec["size"]:
            dst_snap.unlink(missing_ok=True)
            raise ValueError(f"成果快照校验失败（摘要或大小不符）：{fname}")
        artifacts_manifest.append({
            "filename": fname, "sha256": snap_sha, "size": snap_size,
            "versionIds": sorted(spec["versionIds"]),
        })
        copied_names.add(fname)

    if src_art_dir.is_dir():
        for entry in sorted(src_art_dir.iterdir(), key=lambda p: p.name):
            if entry.name in copied_names or not entry.is_file() or entry.is_symlink():
                continue
            dst_snap = dst_art_dir / entry.name
            shutil.copyfile(entry, dst_snap)
            snap_sha, snap_size = _sha256_file(dst_snap)
            artifacts_manifest.append({
                "filename": entry.name, "sha256": snap_sha, "size": snap_size,
                "versionIds": [],
            })

    sha, db_size = _sha256_file(dst_p)
    manifest = {
        "sourceName": src_p.name,
        "backupPath": str(dst_p),
        "sha256": sha,
        "size": db_size,
        "schemaVersion": u_ver,
        "tableCounts": counts,
        "artifactsDir": "work-artifacts",
        "artifacts": artifacts_manifest,
        "createdAt": _now_ms(),
    }
    manifest_tmp = bdir / ".migration-manifest.json.tmp"
    manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(manifest_tmp, bdir / "migration-manifest.json")
    return manifest


def restore_db_to_empty_dir(backup_dir, target_empty_dir, *, interrupt_after=0):
    """91-02 / 91-T1 / R11: 将一致性备份（数据库 + 成果快照）还原到空目录，逐件校验后才报成功；缺件、损坏或中断不留半成品且保留原库。"""
    bdir = Path(backup_dir)
    tdir = Path(target_empty_dir)
    manifest_path = bdir / "migration-manifest.json"
    if not manifest_path.is_file():
        raise ValueError("备份清单 migration-manifest.json 缺失，拒绝恢复")
    manifest = json.loads(manifest_path.read_text("utf-8"))
    src_p = bdir / manifest["sourceName"]
    if not src_p.is_file():
        raise ValueError("备份数据库文件缺失，拒绝恢复")
    db_sha, _ = _sha256_file(src_p)
    if db_sha != manifest["sha256"]:
        raise ValueError("备份快照 SHA-256 校验失败，拒绝恢复")

    if tdir.exists() and any(tdir.iterdir()):
        raise ValueError("恢复目标目录非空，请指定新的空目录")

    # 1) 预核验：检查备份数据库登记的所有 work_versions 快照是否全部在备份清单及备份目录中且摘要完整
    ro_con = sqlite3.connect(f"file:{src_p}?mode=ro", uri=True)
    try:
        required_snaps = _db_required_snapshots(ro_con)
    finally:
        ro_con.close()

    art_entries = list(manifest.get("artifacts") or [])
    by_name = {a["filename"]: a for a in art_entries if isinstance(a, dict) and a.get("filename")}
    for fname, spec in required_snaps.items():
        if fname not in by_name:
            raise ValueError(f"备份清单缺少已登记的成果快照条目：{fname}，拒绝恢复")
        if str(by_name[fname].get("sha256") or "").lower() != spec["sha256"] or int(by_name[fname].get("size") or -1) != spec["size"]:
            raise ValueError(f"备份清单中成果快照摘要与数据库记录不符：{fname}")

    src_art_dir = bdir / str(manifest.get("artifactsDir") or "work-artifacts")
    for entry in art_entries:
        fname = str(entry.get("filename") or "")
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            raise ValueError(f"非法快照文件名：{fname}")
        snap_src = src_art_dir / fname
        if not snap_src.is_file() or snap_src.is_symlink():
            raise ValueError(f"备份目录缺少成果快照文件：{fname}，拒绝恢复")
        got_sha, got_size = _sha256_file(snap_src)
        if got_sha != str(entry.get("sha256") or "").lower() or got_size != int(entry.get("size") or -1):
            raise ValueError(f"备份成果快照损坏（SHA-256 或大小校验失败）：{fname}")

    # 2) 在暂存目录中执行恢复与逐件二次校验，全部通过后才原子移入目标目录；任何失败或中断彻底清理暂存
    tdir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".restore-staging-", dir=tdir))
    try:
        staged_db = staging / manifest["sourceName"]
        shutil.copyfile(src_p, staged_db)
        restored_sha, _ = _sha256_file(staged_db)
        if restored_sha != manifest["sha256"]:
            raise ValueError("恢复后数据库 SHA-256 校验失败")

        con = sqlite3.connect(str(staged_db))
        try:
            counts = _db_table_counts(con)
        finally:
            con.close()
        if counts != manifest["tableCounts"]:
            raise ValueError("恢复后表记录数量与备份清单不一致")

        staged_art_dir = staging / "work-artifacts"
        restored_artifacts = []
        if art_entries:
            staged_art_dir.mkdir(parents=True, exist_ok=True)
        for idx, entry in enumerate(art_entries, 1):
            if interrupt_after and idx > interrupt_after:
                raise ValueError("恢复过程被模拟中断，已回滚清理暂存内容")
            fname = entry["filename"]
            dst_snap = staged_art_dir / fname
            shutil.copyfile(src_art_dir / fname, dst_snap)
            chk_sha, chk_size = _sha256_file(dst_snap)
            if chk_sha != str(entry["sha256"]).lower() or chk_size != int(entry["size"]):
                raise ValueError(f"落盘成果快照二次校验失败：{fname}")
            restored_artifacts.append({"filename": fname, "sha256": chk_sha, "size": chk_size})

        # 全部校验通过后，将已验文件和快照原子移入目标目录
        dst_p = tdir / manifest["sourceName"]
        if staged_art_dir.exists():
            os.replace(staged_art_dir, tdir / "work-artifacts")
        os.replace(staged_db, dst_p)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        # 清理可能残留的目标文件，确保不留半成品
        (tdir / manifest["sourceName"]).unlink(missing_ok=True)
        shutil.rmtree(tdir / "work-artifacts", ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return {
        "ok": True,
        "restoredPath": str(dst_p),
        "sha256": manifest["sha256"],
        "tableCounts": counts,
        "restoredArtifacts": len(restored_artifacts),
        "artifacts": restored_artifacts,
    }


# ==================== 91-03 四组版本混用能力矩阵（缺省严禁授予写/批/下/派权） ====================
_REQUIRED_WRITE_CAPS = frozenset({"version_pinning", "safety_v3"})


def evaluate_client_capabilities(host_version, client_kind, client_version, declared_caps=None):
    """91-03 / 91-T2: 评估新旧电脑/手机/外接成员四组混用能力；缺省或旧端严禁自动获得批准、下载、派单或编辑权。"""
    hv = _ver_tuple(host_version)
    cv = _ver_tuple(client_version)
    v3_floor = _ver_tuple("2.9.0.0")
    caps = {str(c).strip().lower() for c in (declared_caps or []) if str(c).strip()}
    kind = str(client_kind or "mobile").strip().lower()

    host_is_new = hv >= v3_floor
    client_is_new = cv >= v3_floor
    has_required_safety = _REQUIRED_WRITE_CAPS <= caps

    if host_is_new and not client_is_new:
        combo = f"new_host_old_{kind}"
    elif not host_is_new and client_is_new:
        combo = f"old_host_new_{kind}"
    elif host_is_new and client_is_new:
        combo = f"new_host_new_{kind}"
    else:
        combo = f"old_host_old_{kind}"

    # 91-T2 铁律：旧客户端或字段缺省绝不能获得批准、下载、派单或编辑权！
    full_write_allowed = bool(host_is_new and client_is_new and has_required_safety)
    readable = ["view_messages", "view_artifacts_metadata", "manual_relay_copy"]
    writable = ["approve", "download", "dispatch", "edit"] if full_write_allowed else []
    restricted = [] if full_write_allowed else ["approve", "download", "dispatch", "edit"]
    upgrade_needed = []
    if not host_is_new:
        upgrade_needed.append(f"电脑端需升级至 {MIN_READER_VERSION} 及以上")
    if not client_is_new:
        upgrade_needed.append(f"{'手机端' if kind == 'mobile' else '外接成员客户端'}需升级至 {MIN_READER_VERSION} 及以上")
    if not has_required_safety:
        missing = sorted(_REQUIRED_WRITE_CAPS - caps)
        upgrade_needed.append(f"客户端缺少安全校验能力声明：{', '.join(missing)}")

    return {
        "combination": combo,
        "hostVersion": host_version,
        "clientKind": kind,
        "clientVersion": client_version,
        "readable": readable,
        "writable": writable,
        "restricted": restricted,
        "manualRelayAllowed": True,
        "readOnlyFallback": not full_write_allowed,
        "upgradeRequired": bool(upgrade_needed),
        "upgradePath": "；".join(upgrade_needed) or "版本与安全能力完整匹配，全部已授权操作可用。",
    }


# ==================== 91-06 五大功能可关闭与回退开关 ====================
def get_feature_switches(store):
    with store.lock:
        rows = {
            r[0]: (bool(r[1]), int(r[2]))
            for r in store.conn.execute("SELECT feature_key, enabled, updated_at FROM feature_switches").fetchall()
        }
    out = {}
    for key, meta in FEATURE_SWITCH_META.items():
        en, uat = rows.get(key, (True, 0))
        out[key] = {"enabled": en, "updatedAt": uat, **meta}
    return out


def is_feature_enabled(store, key):
    if key not in FEATURE_SWITCH_META:
        return True
    with store.lock:
        row = store.conn.execute("SELECT enabled FROM feature_switches WHERE feature_key=?", (key,)).fetchone()
    return True if row is None else bool(row[0])


def set_feature_switch_in_tx(store, key, enabled):
    if key not in FEATURE_SWITCH_META:
        raise ValueError(f"未知功能开关：{key}（可选：{', '.join(sorted(FEATURE_SWITCH_META))}）")
    now = _now_ms()
    store.conn.execute(
        "INSERT OR REPLACE INTO feature_switches(feature_key, enabled, updated_at) VALUES(?,?,?)",
        (key, 1 if enabled else 0, now),
    )
    return {"ok": True, "featureKey": key, "enabled": bool(enabled), **FEATURE_SWITCH_META[key], "updatedAt": now}


# ==================== 91-05 脱敏诊断（仅类别和必要计数，零正文、零路径、零凭据） ====================
def build_sanitized_diagnostics(store):
    with store.lock:
        c = store.conn
        room_count = c.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        private_rooms = c.execute("SELECT COUNT(*) FROM rooms WHERE COALESCE(mobile_private,0)=1").fetchone()[0]
        job_counts = {
            r[0]: int(r[1])
            for r in c.execute("SELECT status, COUNT(*) FROM dispatch_jobs GROUP BY status").fetchall()
        }
        revoked_devices = c.execute("SELECT COUNT(*) FROM mobile_devices WHERE revoked_at_ms>0").fetchone()[0]
        active_devices = c.execute("SELECT COUNT(*) FROM mobile_devices WHERE revoked_at_ms=0").fetchone()[0]
        open_issues = c.execute("SELECT COUNT(*) FROM remediation_issues WHERE status!='closed'").fetchone()[0]
        spin_paused = c.execute("SELECT COUNT(*) FROM spin_guards WHERE paused=1").fetchone()[0]
        active_memories = c.execute("SELECT COUNT(*) FROM memory_entries WHERE status='active'").fetchone()[0]
        schema_ver = int(c.execute("PRAGMA user_version").fetchone()[0] or 0)
    return {
        "schemaVersion": schema_ver,
        "minReaderVersion": MIN_READER_VERSION,
        "globalPaused": bool(store.global_paused()),
        "counts": {
            "rooms": room_count,
            "mobilePrivateRooms": private_rooms,
            "jobsByStatus": job_counts,
            "activeMobileDevices": active_devices,
            "revokedMobileDevices": revoked_devices,
            "openRemediationIssues": open_issues,
            "spinPausedScopes": spin_paused,
            "activeMemories": active_memories,
        },
        "featureSwitches": {k: v["enabled"] for k, v in get_feature_switches(store).items()},
        "sanitized": True,
        "asOf": _now_ms(),
    }

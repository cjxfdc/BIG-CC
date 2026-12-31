"""AgentChat 独立监听、进程内逻辑隔离的手机远程续办网关核心。

设计遵循独立审计意见：
- 独立监听 127.0.0.1:<port>，与桌面 /api/human/* 管理面隔离；
- 跨重启设备持久化仅存 token_hash + 本机 host_fingerprint（旧库/换机不复活）；
- 按实际执行动作（含讨论态自动唤醒、拍板放行后继、终稿取消他人任务）细粒度鉴权；
- 业务变更、幂等回执与审计日志同事务提交，提供单次与近期回执查询；
- 独立 state_version / control_version / history_version 与事件 ID 环形队列驱动 SSE 续接；
- 桌面端主动发布短时定位（desktop_focus），手机仅在有权限时可见且仅用户主动开启“跟随”才同步。
"""
import agentchat_log as _diagnostics
import agentchat_compose as compose
from base64 import b64encode
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from agentchat_security import LocalServer
import io
import json
import os
import tempfile
from pathlib import Path
import re
import secrets
import socket
import ipaddress
import subprocess
import sys
from threading import Condition, Lock, Thread
import time
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from agentchat_artifacts import ArtifactError
from agentchat_mobile_ext import (
    KeepAliveManager,
    MobileApkUpdater,
    MobileAuthGuard,
    MobileUploadManager,
    extract_xlsx_preview_paged,
    probe_origin_health,
    resolve_tailscale_exe,
    tailscale_serve_control,
)
from agentchat_workbench import build_message_task_cards, enrich_task_views, read_jobs

DEFAULT_PORT = 7380
PAIR_TTL_MS = 300 * 1000
IDLE_TTL_MS = 30 * 86400 * 1000
SESSION_TTL_MS = 90 * 86400 * 1000
DEFAULT_TTL_HOURS = 720
MAX_TTL_HOURS = 2160
PAGE_SIZE = 60
CAPABILITIES = frozenset(("view", "write", "dispatch", "control", "decide", "download", "upload", "ops"))
OP_ID = re.compile(r"[-A-Za-z0-9_]{12,100}\Z")
MAX_SSE_PER_DEVICE = 2
FOCUS_TTL_MS = 30 * 60 * 1000


class MobileError(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = dict(extra or {})


def ensure_mobile_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS mobile_devices (
            device_id TEXT PRIMARY KEY,
            token_hash TEXT UNIQUE NOT NULL,
            label TEXT NOT NULL,
            grants_json TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            last_active_at_ms INTEGER NOT NULL,
            revoked_at_ms INTEGER NOT NULL DEFAULT 0,
            host_fingerprint TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS mobile_operations (
            device_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            action TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            requires_dispatch INTEGER NOT NULL DEFAULT 0,
            required_caps TEXT NOT NULL DEFAULT '[]',
            message_id TEXT,
            receipt TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (device_id, room_id, operation_id)
        );
        CREATE TABLE IF NOT EXISTS mobile_audit (
            id INTEGER PRIMARY KEY,
            device_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            action TEXT NOT NULL,
            target_id TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mobile_room_versions (
            room_id TEXT PRIMARY KEY,
            control_version INTEGER NOT NULL DEFAULT 0,
            history_version INTEGER NOT NULL DEFAULT 0,
            state_version INTEGER NOT NULL DEFAULT 0,
            artifact_version INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS mobile_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mobile_preview_reads (
            device_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            max_end INTEGER NOT NULL DEFAULT 0,
            total_items INTEGER NOT NULL DEFAULT 0,
            viewed_sheets TEXT NOT NULL DEFAULT '[]',
            complete INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (device_id, version_id)
        );
        CREATE TABLE IF NOT EXISTS mobile_uploads (
            upload_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            ext TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            received_bytes INTEGER NOT NULL DEFAULT 0,
            expected_sha256 TEXT NOT NULL DEFAULT '',
            actual_sha256 TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'staged',
            rel_path TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        );
    """)
    # 兼容旧库增量列
    dev_cols = {r[1] for r in conn.execute("PRAGMA table_info(mobile_devices)")}
    if "suspended_at_ms" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN suspended_at_ms INTEGER NOT NULL DEFAULT 0")
    if "issued_origin" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN issued_origin TEXT NOT NULL DEFAULT ''")
        # Preserve existing phone sessions at their last owner-selected address.
        conn.execute("""UPDATE mobile_devices SET issued_origin=COALESCE(
            (SELECT value FROM mobile_config WHERE key='origin'), '') WHERE revoked_at_ms=0""")
    if "scope_mode" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN scope_mode TEXT NOT NULL DEFAULT 'allowlist'")
    pr_cols = {r[1] for r in conn.execute("PRAGMA table_info(mobile_preview_reads)")}
    if "covered_ranges" not in pr_cols:
        conn.execute("ALTER TABLE mobile_preview_reads ADD COLUMN covered_ranges TEXT NOT NULL DEFAULT '{}'")
    if "default_caps_json" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN default_caps_json TEXT NOT NULL DEFAULT '[\"view\"]'")
    if "group_grants_json" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN group_grants_json TEXT NOT NULL DEFAULT '{}'")
    if "expires_at_ms" not in dev_cols:
        conn.execute("ALTER TABLE mobile_devices ADD COLUMN expires_at_ms INTEGER NOT NULL DEFAULT 0")
    op_cols = {r[1] for r in conn.execute("PRAGMA table_info(mobile_operations)")}
    if "required_caps" not in op_cols:
        conn.execute("ALTER TABLE mobile_operations ADD COLUMN required_caps TEXT NOT NULL DEFAULT '[]'")
    aud_cols = {r[1] for r in conn.execute("PRAGMA table_info(mobile_audit)")}
    if "detail" not in aud_cols:
        conn.execute("ALTER TABLE mobile_audit ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
    ver_cols = {r[1] for r in conn.execute("PRAGMA table_info(mobile_room_versions)")}
    if "state_version" not in ver_cols:
        conn.execute("ALTER TABLE mobile_room_versions ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0")

    if "artifact_version" not in ver_cols:
        conn.execute("ALTER TABLE mobile_room_versions ADD COLUMN artifact_version INTEGER NOT NULL DEFAULT 0")

    # 独立空间状态版本触发器：无新消息时也能即时感知任务、暂停、终稿锁、拍板与成果变化
    conn.executescript("""
        DROP TRIGGER IF EXISTS mobile_room_paused;
        CREATE TRIGGER mobile_room_paused
        AFTER UPDATE OF paused, status, round_id, final_delivery_seq ON rooms
        WHEN OLD.paused IS NOT NEW.paused OR OLD.status IS NOT NEW.status
          OR OLD.round_id IS NOT NEW.round_id OR OLD.final_delivery_seq IS NOT NEW.final_delivery_seq
        BEGIN
            INSERT INTO mobile_room_versions(room_id, control_version, state_version) VALUES (NEW.id, 1, 1)
            ON CONFLICT(room_id) DO UPDATE SET
                control_version = control_version + 1,
                state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_history_delete;
        CREATE TRIGGER mobile_history_delete AFTER DELETE ON messages
        BEGIN
            INSERT INTO mobile_room_versions(room_id, history_version, state_version) VALUES (OLD.room_id, 1, 1)
            ON CONFLICT(room_id) DO UPDATE SET
                history_version = history_version + 1,
                state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_history_update;
        CREATE TRIGGER mobile_history_update
        AFTER UPDATE OF text, reply_to ON messages
        WHEN OLD.text IS NOT NEW.text OR OLD.reply_to IS NOT NEW.reply_to
        BEGIN
            INSERT INTO mobile_room_versions(room_id, history_version, state_version) VALUES (NEW.room_id, 1, 1)
            ON CONFLICT(room_id) DO UPDATE SET
                history_version = history_version + 1,
                state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_msg_insert;
        CREATE TRIGGER mobile_msg_insert AFTER INSERT ON messages
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_job_insert;
        CREATE TRIGGER mobile_job_insert AFTER INSERT ON dispatch_jobs
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_job_update;
        CREATE TRIGGER mobile_job_update
        AFTER UPDATE OF status, result_msg_id, cancel_reason, dispatch_gen ON dispatch_jobs
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_attempt_update;
        CREATE TRIGGER mobile_attempt_update
        AFTER UPDATE OF status, sub_state, outcome_type, correction_required ON dispatch_attempts
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        -- Bindings affect the room's review entry, not the workspace file list.
        DROP TRIGGER IF EXISTS mobile_review_entry;
        CREATE TRIGGER mobile_review_entry AFTER INSERT ON evidence_review_events
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_artifact_ver_ins;
        CREATE TRIGGER mobile_artifact_ver_ins AFTER INSERT ON work_current_versions
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version, artifact_version)
            SELECT room_id, 1, 1 FROM work_artifacts WHERE id = NEW.artifact_id
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1,
                artifact_version = artifact_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_artifact_ver_upd;
        CREATE TRIGGER mobile_artifact_ver_upd AFTER UPDATE OF version_id, registered_at ON work_current_versions
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version, artifact_version)
            SELECT room_id, 1, 1 FROM work_artifacts WHERE id = NEW.artifact_id
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1,
                artifact_version = artifact_version + 1;
        END;

        -- File lists also contain completed jobs, decisions and source references.
        -- Ordinary messages, progress pulses and task edits must not rescan workspaces.
        DROP TRIGGER IF EXISTS mobile_artifact_job;
        CREATE TRIGGER mobile_artifact_job AFTER UPDATE OF status, result_msg_id ON dispatch_jobs
        WHEN (OLD.status='completed' OR NEW.status='completed') AND
             (OLD.status IS NOT NEW.status OR OLD.result_msg_id IS NOT NEW.result_msg_id)
        BEGIN
            INSERT INTO mobile_room_versions(room_id, artifact_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET artifact_version = artifact_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_artifact_decision;
        CREATE TRIGGER mobile_artifact_decision AFTER INSERT ON work_decisions
        BEGIN
            INSERT INTO mobile_room_versions(room_id, artifact_version, state_version)
            VALUES (NEW.room_id, 1, 1)
            ON CONFLICT(room_id) DO UPDATE SET artifact_version = artifact_version + 1,
                state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_decision_upd;
        CREATE TRIGGER mobile_decision_upd AFTER UPDATE OF answer ON task_decisions
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_tasks_ins;
        CREATE TRIGGER mobile_tasks_ins AFTER INSERT ON tasks
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_tasks_upd;
        CREATE TRIGGER mobile_tasks_upd AFTER UPDATE ON tasks
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (NEW.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_tasks_del;
        CREATE TRIGGER mobile_tasks_del AFTER DELETE ON tasks
        BEGIN
            INSERT INTO mobile_room_versions(room_id, state_version) VALUES (OLD.room_id, 1)
            ON CONFLICT(room_id) DO UPDATE SET state_version = state_version + 1;
        END;

        DROP TRIGGER IF EXISTS mobile_catalog_ins;
        CREATE TRIGGER mobile_catalog_ins AFTER INSERT ON rooms
        WHEN COALESCE(NEW.mobile_private, 0) = 0
        BEGIN
            INSERT INTO mobile_config(key, value) VALUES('catalog_version', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT);
        END;

        DROP TRIGGER IF EXISTS mobile_catalog_upd;
        CREATE TRIGGER mobile_catalog_upd
        AFTER UPDATE OF name, group_name, archived, mobile_private ON rooms
        WHEN OLD.name IS NOT NEW.name OR OLD.group_name IS NOT NEW.group_name
          OR OLD.archived IS NOT NEW.archived OR OLD.mobile_private IS NOT NEW.mobile_private
        BEGIN
            INSERT INTO mobile_config(key, value) VALUES('catalog_version', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT);
        END;

        DROP TRIGGER IF EXISTS mobile_catalog_del;
        CREATE TRIGGER mobile_catalog_del AFTER DELETE ON rooms
        BEGIN
            INSERT INTO mobile_config(key, value) VALUES('catalog_version', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT);
        END;
    """)
    for event, ref in (("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE", "NEW")):
        conn.executescript(f"""
            DROP TRIGGER IF EXISTS mobile_artifact_dir_{event};
            CREATE TRIGGER mobile_artifact_dir_{event} AFTER {event} ON room_dirs
            BEGIN
                INSERT INTO mobile_room_versions(room_id, artifact_version, state_version)
                VALUES ({ref}.room_id, 1, 1)
                ON CONFLICT(room_id) DO UPDATE SET artifact_version = artifact_version + 1,
                    state_version = state_version + 1;
            END;
        """)


def field(data, name, limit, *, required=True):
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise MobileError(400, "bad_input", "请检查输入内容")
    return value.strip()


def number(value, default=None):
    if value is None:
        return default
    if type(value) is int and 0 <= value < 2**63 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        return int(value)
    raise MobileError(400, "bad_input", "游标或版本号无效")


def digest(text):
    return sha256(str(text).encode("utf-8")).hexdigest()


def https_origin(value):
    raw = field({"url": value}, "url", 256)
    try:
        url = urlsplit(raw)
        port = url.port
        hostname = (url.hostname or "").lower()
        valid_host = re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", hostname)
        labels = hostname.split(".")
        if (any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in labels) or len(hostname)>253 or re.search(r"[\x00-\x20\\?#]",raw)
                or url.scheme != "https" or not valid_host or port == 0 or url.path not in ("", "/")
                or url.query or url.fragment
                or url.netloc.lower() != hostname + (f":{port}" if port else "")):
            raise ValueError()
    except ValueError as err:
        raise MobileError(400, "bad_origin", "请输入私网 HTTPS 地址，例如 https://你的电脑.tailnet.ts.net") from err
    return f"https://{hostname}" + (f":{port}" if port not in (None, 443) else "")


def is_tailnet(origin):
    host = urlsplit(origin).hostname or ""
    return host.endswith(".ts.net") and len(host.split(".")) >= 4


def private_origin(value, tailnet_only=False, *, resolve=False):
    """Permit a canonical Serve endpoint or a privately resolved HTTPS origin."""
    origin = https_origin(value)
    if is_tailnet(origin) and not resolve:
        return origin
    host = urlsplit(origin).hostname
    if tailnet_only and not is_tailnet(origin):
        raise MobileError(403, "private_only", "安全中心已限定使用 Tailscale 的设备域名")
    networks = tuple(ipaddress.ip_network(x) for x in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7"))
    try:
        addresses = {ipaddress.ip_address(row[4][0]) for row in
                     socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        if addresses and all(any(ip in net for net in networks) for ip in addresses):
            return origin
    except (OSError, ValueError):
        pass
    raise MobileError(400, "private_only", "仅支持 Tailscale 设备域名或全部解析到私网的 HTTPS 入口")


def _load_or_create_host_fingerprint(db_path):
    """生成绑定当前本机与安装目录的指纹（密钥存放在库外同级文件，恢复旧库或换机后旧设备授权自动失效）。"""
    db_file = Path(db_path).resolve()
    key_file = db_file.parent / ".mobile-host-key"
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if key_file.is_file():
            host_secret = key_file.read_text("utf-8").strip()
        else:
            host_secret = secrets.token_hex(32)
            from agentchat_auth import write_owner_file
            write_owner_file(key_file, host_secret.encode("ascii"))
    except OSError:
        host_secret = secrets.token_hex(32)
    raw = f"{socket.gethostname().lower()}|{str(db_file).lower()}|{host_secret}"
    return sha256(raw.encode("utf-8")).hexdigest()[:32]


def _extract_xlsx_preview(path, max_sheets=12, max_rows=80, max_cols=16):
    """纯标准库读取 .xlsx 只读表格预览（零外部依赖，受字节和行列上限保护）。"""
    sheets = []
    warnings = ["表格只读预览：仅展示工作表单元格文本值，不含公式重算、条件格式、图表与批注修订。"]
    try:
        with ZipFile(path, "r") as zf:
            # 1) sharedStrings
            shared = []
            if "xl/sharedStrings.xml" in zf.namelist():
                raw_ss = zf.read("xl/sharedStrings.xml")
                if len(raw_ss) <= 8 * 1024 * 1024:
                    root_ss = ET.fromstring(raw_ss)
                    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    for si in root_ss.findall("m:si", ns):
                        parts = [t.text or "" for t in si.findall(".//m:t", ns)]
                        shared.append("".join(parts))
            # 2) workbook sheet names & rels
            wb_xml = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_xml = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {el.attrib.get("Id", ""): el.attrib.get("Target", "") for el in rels_xml}
            ns_wb = {
                "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            }
            sheet_els = wb_xml.findall(".//m:sheet", ns_wb)
            if len(sheet_els) > max_sheets:
                warnings.append(f"工作簿共 {len(sheet_els)} 个工作表，当前预览前 {max_sheets} 个；完整查看请下载原件。")
            for s_el in sheet_els[:max_sheets]:
                sname = s_el.attrib.get("name", "Sheet")
                rid_rel = s_el.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
                target = rel_map.get(rid_rel, "").lstrip("/")
                if not target.startswith("xl/"):
                    target = "xl/" + target
                if target not in zf.namelist():
                    continue
                raw_sh = zf.read(target)
                if len(raw_sh) > 6 * 1024 * 1024:
                    warnings.append(f"工作表「{sname}」体积过大，已跳过内联解析，请下载查看。")
                    continue
                sh_root = ET.fromstring(raw_sh)
                rows_out = []
                truncated = False
                for r_idx, row_el in enumerate(sh_root.findall(".//m:sheetData/m:row", ns_wb)):
                    if r_idx >= max_rows:
                        truncated = True
                        break
                    cells = []
                    for c_idx, c_el in enumerate(row_el.findall("m:c", ns_wb)):
                        if c_idx >= max_cols:
                            break
                        ctype = c_el.attrib.get("t", "")
                        val = ""
                        if ctype == "s":
                            v_el = c_el.find("m:v", ns_wb)
                            if v_el is not None and (v_el.text or "").isdigit():
                                idx = int(v_el.text)
                                val = shared[idx] if 0 <= idx < len(shared) else ""
                        elif ctype == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.findall(".//m:t", ns_wb))
                        else:
                            v_el = c_el.find("m:v", ns_wb)
                            val = (v_el.text or "") if v_el is not None else ""
                        cells.append(val[:240])
                    if any(x.strip() for x in cells):
                        rows_out.append(cells)
                sheets.append({"name": sname, "rows": rows_out, "truncated": truncated})
    except Exception:
        warnings.append("电子表格预览解析失败，可按权限下载原件查看。")
    return sheets, warnings


def serve_mapping(snapshot, dns, port, https_port=443):
    """Match this machine's root HTTPS endpoint and exact target, never a substring."""
    endpoint = f"{dns.rstrip('.').lower()}:{https_port}"
    matches = conflict = public = False
    roots = [snapshot]
    while roots:
        item = roots.pop()
        if not isinstance(item, dict):
            continue
        for nested in ("Foreground", "Services"):
            section = item.get(nested)
            if isinstance(section, dict):
                roots.extend(section.values())
        tcp = (item.get("TCP") or {}).get(str(https_port), {})
        tls = isinstance(tcp, dict) and tcp.get("HTTPS") is True
        funnel = {str(k).lower() for k,v in (item.get("AllowFunnel") or {}).items() if v is True}
        if endpoint in funnel:
            public = True
        for hp, cfg in (item.get("Web") or {}).items():
            if not isinstance(cfg, dict):
                continue
            handlers = cfg.get("Handlers") or {}
            where = str(hp).lower()
            for prefix, handler in handlers.items():
                if not isinstance(handler, dict):
                    continue
                proxy = str(handler.get("Proxy") or "").lower()
                target = proxy in {f"http://{host}:{port}{suffix}"
                                   for host in ("127.0.0.1", "localhost") for suffix in ("", "/")}
                if where in funnel and target:
                    public = True
                if where == endpoint:
                    if prefix == "/" and target and tls:
                        matches = True
                    else:
                        # A second handler can shadow a portion of the shared origin.
                        conflict = True
        if tcp and not tls:
            conflict = True
    return {"serveReady": bool(matches and not conflict and not public),
            "public": public, "conflict": conflict}


def tailscale_diagnostics(port=DEFAULT_PORT, https_port=443):
    """只读探测本机 Tailscale Serve 私网 HTTPS 入口（静默执行，零控制台黑框）。"""
    out = {"installed": False, "running": False, "dnsName": "", "serveUrl": "", "serveReady": False,
           "public": False, "conflict": False, "checked": False, "hint": ""}
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": 3}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw["startupinfo"] = si
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    ts_exe = resolve_tailscale_exe()
    try:
        p1 = subprocess.run([ts_exe, "status", "--json"], **kw)
        out["installed"] = True
        if p1.returncode == 0:
            st = json.loads(p1.stdout.decode("utf-8", "replace") or "{}")
            out["running"] = (st.get("BackendState") == "Running")
            dns = ((st.get("Self") or {}).get("DNSName") or "").rstrip(".")
            out["dnsName"] = dns
            if dns:
                out["serveUrl"] = https_origin("https://" + dns + (f":{https_port}" if https_port != 443 else ""))
    except FileNotFoundError:
        out["hint"] = "未检测到 Tailscale，请先安装并登录同一 Tailscale 账号后执行 tailscale serve --bg http://127.0.0.1:7380"
        return out
    except Exception:
        return out
    if out["running"]:
        try:
            p2 = subprocess.run([ts_exe, "serve", "status", "--json"], **kw)
            if p2.returncode == 0:
                sv = json.loads(p2.stdout.decode("utf-8", "replace") or "{}")
                if isinstance(sv, dict) and out["dnsName"]:
                    out.update(serve_mapping(sv, out["dnsName"], port, https_port))
                    out["checked"] = True
        except Exception:
            _diagnostics.failure()
    if out["public"]:
        out["hint"] = "检测到此入口或目标端口允许公网 Funnel，已阻止连接。请先在 Tailscale 中停用该公网映射。"
    elif out["conflict"]:
        out["hint"] = "此 HTTPS 入口已有其他映射或子路径。请核对 Serve 配置，避免覆盖其他服务。"
    elif not out["serveReady"] and out["dnsName"]:
        out["hint"] = f"未核实到本机根路径转发至 127.0.0.1:{port} 的私网 HTTPS 服务，请检查 Tailscale Serve。"
    return out


def _has_thought(raw):
    if not raw:
        return False
    if isinstance(raw, dict):
        return bool(
            str(raw.get("summary") or "").strip()
            or raw.get("steps")
            or str(raw.get("text") or "").strip()
            or str(raw.get("content") or "").strip()
        )
    if isinstance(raw, list):
        return any(bool(x) for x in raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s in ("{}", "[]", "null"):
            return False
        if s.startswith(("{", "[")):
            try:
                return _has_thought(json.loads(s))
            except Exception:
                return True
        return True
    return bool(raw)


def _format_thought(raw):
    if not raw:
        return ""
    val = raw
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return ""
        if s.startswith(("{", "[")):
            try:
                val = json.loads(s)
            except Exception:
                return s
        else:
            return s
    if isinstance(val, dict):
        parts = []
        summary = str(val.get("summary") or "").strip()
        if summary:
            parts.append(summary)
        text = str(val.get("text") or val.get("content") or "").strip()
        if text:
            parts.append(text)
        steps = val.get("steps")
        if isinstance(steps, list) and steps:
            lines = [f"{i}. {str(item).strip()}" for i, item in enumerate(steps, 1) if str(item or "").strip()]
            if lines:
                parts.append("\n".join(lines))
        return "\n\n".join(parts)
    if isinstance(val, list):
        return "\n".join(str(x).strip() for x in val if str(x or "").strip())
    return str(val).strip()


@dataclass
class Pair:
    id: str
    confirmation: str
    label: str
    invitation: str
    expires_ms: int
    grants: dict | None = None
    scope_mode: str = "allowlist"
    default_caps: list | None = None
    group_grants: dict | None = None
    ttl_hours: int = DEFAULT_TTL_HOURS
    issued_token: str = ""


def _preview_text_page(source, offset, limit):
    """Bound work for single-line logs and excessive line counts. Never invent a next page."""
    cap = 8 * 1024 * 1024
    with source.open("rb") as stream:
        raw = stream.read(cap + 1)
    notes = []
    if len(raw) > cap:
        notes.append("文件超过 8 MiB，仅展示开头部分")
        raw = raw[:cap]
    codec = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = raw.decode(codec)
    except UnicodeError:
        try:
            text = raw.decode("gb18030")
            codec = "GB18030"
        except UnicodeError:
            text = raw.decode(codec, errors="replace")
        notes.append("文件编码需要用原件核对")
    page, total, long_lines = [], 0, False
    for line in io.StringIO(text, newline=None):
        if total >= 200000:
            notes.append("仅预览前 20 万行")
            break
        line = line.rstrip("\n")
        long_lines |= len(line) > 4096
        if offset <= total < offset + limit:
            page.append(line if len(line) <= 4096 else line[:4096] + "…（本行已截断）")
        total += 1
    if long_lines:
        notes.append("过长的行仅显示前 4096 个字符")
    if not text.strip():
        notes.append("未读取到可核对的正文")
    start, end = (offset + 1, offset + len(page)) if page else (0, 0)
    more = bool(page and end < total)
    summary = f"{codec.upper().removesuffix('-SIG')} 文本预览 · 第 {start}–{end} 行，共 {total} 行"
    return {
        "kind": "text", "text": "\n".join(page), "offset": offset, "limit": limit,
        "totalItems": total, "shownStart": start, "shownEnd": end,
        "hasMore": more, "truncated": bool(notes) or more, "warnings": notes,
        "approvalBlocked": bool(notes), "coverageNote": summary,
    }


class MobileGateway:
    is_tailnet = staticmethod(is_tailnet)

    @property
    def idle_ms(self):
        return self.server.security.policy["mobileIdleHours"] * 3600000

    def _note(self, action):
        self.server.security.note("mobile", action)

    def __init__(self, server, ui_dir, clock_ms=None):
        self.server = server
        self.store = server.store
        self.ui_dir = Path(ui_dir)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.host_fingerprint = _load_or_create_host_fingerprint(self.store.db_path)
        self.auth_guard = MobileAuthGuard(self.store.db_path, self.host_fingerprint)
        self.keep_alive = KeepAliveManager(clock_ms=self.clock_ms)
        self.uploads = MobileUploadManager(self.store.db_path)
        self.apk_updater = MobileApkUpdater(self.store.db_path)
        self.host_name = socket.gethostname()
        self.lifecycle = Lock()
        self.listener = None
        self.origin = ""
        self.epoch = ""
        self.auto_start_error = ""
        self.serve_verified = False
        self.serve_warning = ""
        self.invite = None  # (code_hash, expires_ms)
        self.pairs = {}     # secret_hash -> Pair
        self.pair_hits = deque()
        self.stop_reports = {}
        self.desktop_focus = None
        # 审计 §六.3：远程无人值守独立保护规则（与本地不限额分离：设定时长/调用次数硬上限，触发即停派）
        self.remote_guard = {
            "enabled": False,
            "maxCalls": 0,
            "maxMinutes": 0,
            "usedCalls": 0,
            "startedAt": 0,
            "tripped": False,
            "tripReason": "",
        }
        with self.store.write_transaction() as c:
            # Keep the previous behavior for an existing installation that already
            # has a private endpoint. New profiles require explicit consent.
            c.execute("""INSERT OR IGNORE INTO mobile_config(key,value)
                         SELECT 'auto_start', CASE WHEN EXISTS(
                         SELECT 1 FROM mobile_config WHERE key='origin' AND value<>'')
                         THEN '1' ELSE '0' END""")
            row = c.execute("SELECT value FROM mobile_config WHERE key='remote_guard35'").fetchone()
            if row:
                try:
                    g = json.loads(row[0])
                    if (not isinstance(g, dict) or set(g) != set(self.remote_guard)
                            or any(type(g[k]) is not type(v) for k, v in self.remote_guard.items())
                            or any(g[k]<0 for k in ("maxCalls","usedCalls","maxMinutes","startedAt"))
                            or g["maxCalls"] > 10000 or g["maxMinutes"] > 129600
                            or (g["enabled"] and not (g["maxCalls"] or g["maxMinutes"]))
                            or g["startedAt"] > self._now_ms() + 300000):
                        raise ValueError()
                    self.remote_guard = g
                except (TypeError, ValueError, RecursionError):
                    self.remote_guard.update(enabled=True, tripped=True, tripReason="派单保护配置异常，请在电脑端重新设置")
        # SSE 事件分发与环形缓冲
        self.ev_cond = Condition()
        self.ev_seq = 0
        self.ev_ring = deque(maxlen=600)
        self.sse_counts = {}  # device_id -> active sse connections
        # 启动即核对库外授权代次账本，若同机恢复旧备份则立即作废旧授权
        with self.store.lock:
            rolled = self.auth_guard.reconcile_in_tx(self.store.conn, self._now_ms())
            if rolled:
                self._audit_in_tx("system", "", "rollback_detected", "guard", self.auth_guard.rollback_reason)
                self._note("rollback")
            self.store.conn.commit()

    def _now_ms(self):
        return int(self.clock_ms())

    def _bump_catalog_version_in_tx(self):
        self.store.conn.execute(
            "INSERT INTO mobile_config(key,value) VALUES('catalog_version','1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")

    def _catalog_version_in_tx(self):
        row = self.store.conn.execute(
            "SELECT value FROM mobile_config WHERE key='catalog_version'").fetchone()
        return int(row[0]) if row and str(row[0]).isdigit() else 0

    def _auto_start_enabled_in_tx(self):
        row = self.store.conn.execute(
            "SELECT value FROM mobile_config WHERE key='auto_start'").fetchone()
        return bool(row and str(row[0]).strip().lower() in ("1", "true", "on", "yes"))

    def set_auto_start(self, enabled):
        flag = bool(enabled)
        with self.store.lock:
            self.store.conn.execute(
                "INSERT OR REPLACE INTO mobile_config(key,value) VALUES('auto_start',?)",
                ("1" if flag else "0",),
            )
            self.store.conn.commit()
        if not flag:
            self.auto_start_error = ""
        return self.admin_state()

    def auto_start_on_boot(self, allow_tailscale_probe=True):
        """Only explicitly enabled or previously configured gateways may restart."""
        with self.store.lock:
            if not self._auto_start_enabled_in_tx():
                return False
            if self.listener:
                return True
            if self.auth_guard.rollback_detected:
                return False
            saved_origin = ""
            saved_port = DEFAULT_PORT
            for k, v in self.store.conn.execute("SELECT key,value FROM mobile_config").fetchall():
                if k == "origin":
                    saved_origin = str(v or "").strip()
                elif k == "port" and str(v).isdigit():
                    p = int(v)
                    if 1024 <= p <= 65535:
                        saved_port = p
        if saved_origin:
            try:
                self.enable(saved_origin, saved_port, channel="tailscale", automatic=True)
                self.auto_start_error = ""
                return True
            except MobileError as exc:
                self.auto_start_error = exc.message
                _diagnostics.failure()
                return False
            except Exception as exc:
                self.auto_start_error = str(exc)
                _diagnostics.failure()
                return False
        if allow_tailscale_probe:
            def _probe_and_enable():
                try:
                    info = tailscale_diagnostics(saved_port)
                    url = str(info.get("serveUrl") or "").strip()
                    if not (info.get("serveReady") and url.startswith("https://")):
                        return
                    with self.store.lock:
                        if (not self._auto_start_enabled_in_tx()
                                or self.listener
                                or self.auth_guard.rollback_detected):
                            return
                    self.enable(url, saved_port, channel="tailscale", automatic=True)
                    self.auto_start_error = ""
                except MobileError as exc:
                    self.auto_start_error = exc.message
                    _diagnostics.failure()
                except Exception:
                    _diagnostics.failure()

            Thread(target=_probe_and_enable, daemon=True, name="agentchat-mobile-autostart").start()
        return False

    def publish_event(self, ev_type, room_id="", seq=0, force=False):
        if room_id and not force:
            try:
                rm = self.store.room(room_id)
                if rm and rm.get("mobilePrivate"):
                    return None  # 私密空间零推送、零事件外泄
            except Exception:
                _diagnostics.failure()
        with self.ev_cond:
            self.ev_seq += 1
            ev = {
                "id": self.ev_seq,
                "epoch": self.epoch,
                "type": str(ev_type or "update"),
                "roomId": str(room_id or ""),
                "seq": int(seq or 0),
                "at": self._now_ms(),
            }
            self.ev_ring.append(ev)
            self.ev_cond.notify_all()
            return ev

    @staticmethod
    def inspect_serve(origin, port, strict):
        if not is_tailnet(origin):
            if strict:
                raise MobileError(403, "private_only", "请使用已验证的 Tailscale Serve 入口")
            return False, ""
        info = tailscale_diagnostics(port, urlsplit(origin).port or 443)
        if info["public"]:
            raise MobileError(403, "public_funnel", info["hint"])
        verified = info["serveReady"] and info["serveUrl"] == origin
        if strict and not verified:
            raise MobileError(403, "serve_unverified", info["hint"] or "入口与本机 Serve 地址不符")
        return bool(verified), "" if verified else "未核实到本机对应的 Serve 映射，请在配对前核对私网地址与端口。"

    def _watch_serve(self, listener, origin):
        # An explicit Funnel marker is also rejected on every incoming request.
        while True:
            with self.ev_cond:
                if self.ev_cond.wait_for(lambda: self.listener is not listener, timeout=60):
                    return
            try:
                verified, warning = self.inspect_serve(origin, listener.server_port,
                                                       self.server.security.policy["tailnetOnly"])
                with self.store.lock:
                    if self.listener is listener:
                        self.serve_verified, self.serve_warning = verified, warning
            except MobileError as exc:
                self._note("origin")
                self.disable(only_if=listener, reason=exc.message)
                return

    def enable(self, origin, port=DEFAULT_PORT, channel="tailscale", *, automatic=False):
        from agentchat_mobile_http import mobile_handler

        ch = str(channel or "tailscale").strip().lower()
        if ch == "cloudflare":
            raise MobileError(
                400, "cloudflare_deferred",
                "公网免 VPN（Cloudflare Access）入口按审计要求暂缓放行：须完成原生登录续期与边缘 JWT 验签联验后方可启用；当前请使用私网 Tailscale Serve。")
        if ch != "tailscale":
            raise MobileError(400, "bad_channel", "请使用已支持的私网通道")
        origin = private_origin(origin, self.server.security.policy["tailnetOnly"])
        port = number(port, DEFAULT_PORT)
        if port > 65535 or 0 < port < 1024:
            raise MobileError(400, "bad_port", "请输入有效的移动端口")
        current = self.listener
        actual = port or (current.server_port if current else 0)
        verified, warning = self.inspect_serve(origin, actual, self.server.security.policy["tailnetOnly"])
        with self.lifecycle, self.store.lock:
            if self.server.security.policy["tailnetOnly"] and not verified:
                raise MobileError(403, "private_only", "安全中心已限定使用 Tailscale 的设备域名")
            if self.listener:
                if self.origin == origin and (port == 0 or port == self.listener.server_port):
                    self.auto_start_error = ""
                    same_active = True
                else:
                    raise MobileError(409, "enabled", "请先关闭当前手机连接")
            else:
                same_active = False
            if not same_active:
                if automatic and (not self._auto_start_enabled_in_tx() or self.auth_guard.rollback_detected):
                    raise MobileError(403, "disabled", "请在电脑端确认后手动开启")
                rolled = self.auth_guard.reconcile_in_tx(self.store.conn, self._now_ms())
                if rolled:
                    self._audit_in_tx("system", "", "rollback_detected", "enable", self.auth_guard.rollback_reason)
                    self.store.conn.commit()
                if self.auth_guard.rollback_detected:
                    if automatic:
                        raise MobileError(403, "rollback", "请在电脑端确认恢复后重新开启")
                    # 电脑端用户显式重新开启网关即视为确认恢复：切换新授权代次，永久保留历史撤销记录
                    new_ep = self.auth_guard.confirm_recovery_in_tx(self.store.conn, self._now_ms())
                    self._audit_in_tx("system", "", "recovery_confirmed", "enable", f"epoch={new_ep}")
                    self.store.conn.commit()
                # Pairings never silently follow a change of remote HTTPS origin.
                self.pairs.clear()
                self.invite = None
                try:
                    listener = LocalServer(("127.0.0.1", port), mobile_handler(self, origin), capacity=48)
                except OSError as err:
                    raise MobileError(409, "bind_failed", "移动端口不可用，请更换端口") from err
                self.listener = listener
                self.serve_verified, self.serve_warning = verified, warning
                self.origin = origin
                self.epoch = secrets.token_urlsafe(18)
                self.auto_start_error = ""
                self.store.conn.execute(
                    "INSERT OR REPLACE INTO mobile_config(key,value) VALUES('origin',?),('port',?)",
                    (origin, str(listener.server_port)))
                self.store.conn.commit()
                Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.1},
                       daemon=True, name="agentchat-mobile").start()
        if not same_active:
            if is_tailnet(origin):
                Thread(target=self._watch_serve, args=(listener, origin),
                       daemon=True, name="agentchat-serve-check").start()
            self._note("enabled")
            self.publish_event("enabled", force=True)
        return self.admin_state()

    def _save_guard_in_tx(self, guard):
        self.store.conn.execute("INSERT OR REPLACE INTO mobile_config(key,value) VALUES('remote_guard35',?)",
                                (json.dumps(guard, ensure_ascii=False),))

    def _remote_guard_status(self):
        g = dict(self.remote_guard)
        if g.get("enabled") and g.get("startedAt") and g.get("maxMinutes"):
            elapsed_min = max(0.0, (self._now_ms() - int(g["startedAt"])) / 60000.0)
            g["elapsedMinutes"] = round(elapsed_min, 1)
            g["remainingMinutes"] = max(0, int(g["maxMinutes"] - elapsed_min))
        else:
            g["elapsedMinutes"] = 0.0
            g["remainingMinutes"] = 0
        if g["enabled"] and not g["tripped"] and (
                (g["maxCalls"] and g["usedCalls"] >= g["maxCalls"]) or
                (g["maxMinutes"] and self._now_ms() >= g["startedAt"] + g["maxMinutes"] * 60000)):
            g.update(tripped=True, tripReason="已达远程派单限额或时限，请在电脑端重新设置")
        return g

    def _check_remote_guard_in_tx(self, count, *, preview=False):
        """Direct mobile dispatches per configured runtime session, not model billing."""
        if not count or not self.remote_guard.get("enabled"):
            return
        g = self.remote_guard
        if g.get("tripped"):
            raise MobileError(429, "remote_guard_tripped", g.get("tripReason") or "远程值守预算已达上限，已自动停止新增派单，请人工恢复")
        now = self._now_ms()
        max_min = int(g.get("maxMinutes") or 0)
        max_calls = int(g.get("maxCalls") or 0)
        if max_min > 0 and g.get("startedAt") and (now - int(g["startedAt"])) >= max_min * 60000:
            reason = f"远程值守已达定时上限（{max_min} 分钟），已自动停止新增派单"
            if not preview:
                g.update(tripped=True, tripReason=reason)
            raise MobileError(429, "remote_guard_tripped", reason)
        if max_calls > 0 and int(g.get("usedCalls") or 0) >= max_calls:
            reason = f"远程值守已达派单上限（{max_calls} 单），请在电脑端恢复"
            if not preview:
                g.update(tripped=True, tripReason=reason)
            raise MobileError(429, "remote_guard_tripped", reason)
        remaining = max_calls - int(g.get("usedCalls") or 0)
        if max_calls > 0 and count > remaining:
            raise MobileError(429, "remote_guard_batch",
                              f"远程值守剩余 {remaining} 单，本次需要 {count} 单。请减少派单人数，或在电脑端调整额度。")

    def configure_remote_guard(self, enabled, max_calls=0, max_minutes=0):
        with self.lifecycle, self.store.lock:
            if type(enabled) is not bool:
                raise MobileError(400, "bad_guard", "派单保护开关无效")
            en = enabled
            calls, minutes = number(max_calls, 0), number(max_minutes, 0)
            if calls > 10000 or minutes > 129600:
                raise MobileError(400, "bad_guard", "派单上限为 10000 次，时限最长 90 天")
            if en and not (calls or minutes):
                raise MobileError(400, "bad_guard", "请至少指定一个派单限额或时间上限")
            updated = {
                "enabled": en,
                "maxCalls": calls,
                "maxMinutes": minutes,
                "usedCalls": 0,
                "startedAt": self._now_ms() if en else 0,
                "tripped": False,
                "tripReason": "",
            }
            with self.store.conn:
                self._save_guard_in_tx(updated)
            self.remote_guard = updated
        self._note("budget")
        self.publish_event("remote_guard_changed", force=True)
        return self.admin_state()

    def confirm_recovery(self):
        with self.lifecycle, self.store.lock:
            new_ep = self.auth_guard.confirm_recovery_in_tx(self.store.conn, self._now_ms())
            self._audit_in_tx("system", "", "recovery_confirmed", "manual", f"epoch={new_ep}")
            self.store.conn.commit()
        return self.admin_state()

    def disable(self, revoke_all=False, *, only_if=None, reason=""):
        with self.lifecycle:
            if only_if is not None and self.listener is not only_if:
                return
            self.serve_warning = reason
            self.serve_verified = False
            self.keep_alive.set_enabled(False)
            with self.store.lock:
                listener, self.listener = self.listener, None
                self.origin = ""
                self.epoch = ""
                self.invite = None
                self.pairs.clear()
                if revoke_all:
                    now = self._now_ms()
                    rev_ids = [r[0] for r in self.store.conn.execute(
                        "SELECT device_id FROM mobile_devices WHERE revoked_at_ms=0").fetchall()]
                    self.store.conn.execute(
                        "UPDATE mobile_devices SET revoked_at_ms=? WHERE revoked_at_ms=0", (now,))
                    if rev_ids:
                        self.auth_guard.record_change_in_tx(self.store.conn, now, revoked_ids=rev_ids)
                        self._bump_catalog_version_in_tx()
                    self.store.conn.commit()
            with self.ev_cond:
                self.ev_cond.notify_all()
            if listener:
                self._note("disabled")
                listener.shutdown()
                listener.server_close()
        return self.admin_state()

    def _enabled(self):
        if not self.listener:
            raise MobileError(503, "disabled", "请在电脑端开启远程手机控制")

    def _prune_in_tx(self):
        inherited = self.store.conn.in_transaction
        now = self._now_ms()
        # 优先核对脱库授权代次与撤销账本（防同机备份回档复活旧设备）
        rolled = self.auth_guard.reconcile_in_tx(self.store.conn, now)
        if rolled:
            self._audit_in_tx("system", "", "rollback_detected", "prune", self.auth_guard.rollback_reason)
            self._note("rollback")
            self.pairs.clear()
            self.invite = None
            if self.listener:
                # 发现回档立即关闭远程入口
                lst, self.listener = self.listener, None
                self.origin = ""
                self.epoch = ""
                with self.ev_cond:
                    self.ev_cond.notify_all()
                Thread(target=lambda l=lst: (l.shutdown(), l.server_close()), daemon=True).start()
        if self.invite and self.invite[1] <= now:
            self.invite = None
        # 清理内存待配对
        for key, pair in list(self.pairs.items()):
            if pair.expires_ms <= now:
                del self.pairs[key]
        # 标记已过期（含临时外出时间窗）或不属于本机指纹的设备失效
        expired_ids = [r[0] for r in self.store.conn.execute(
            "SELECT device_id FROM mobile_devices "
            "WHERE revoked_at_ms=0 AND ("
            "  host_fingerprint<>? OR (? - last_active_at_ms) >= ? OR (? - created_at_ms) >= ? "
            "  OR (expires_at_ms > 0 AND ? >= expires_at_ms)"
            ")",
            (self.host_fingerprint, now, self.idle_ms, now, SESSION_TTL_MS, now)).fetchall()]
        if expired_ids:
            self.store.conn.execute(
                "UPDATE mobile_devices SET revoked_at_ms=? "
                "WHERE revoked_at_ms=0 AND ("
                "  host_fingerprint<>? OR (? - last_active_at_ms) >= ? OR (? - created_at_ms) >= ? "
                "  OR (expires_at_ms > 0 AND ? >= expires_at_ms)"
                ")",
                (now, self.host_fingerprint, now, self.idle_ms, now, SESSION_TTL_MS, now))
            self.auth_guard.record_change_in_tx(self.store.conn, now, revoked_ids=expired_ids)
            self._bump_catalog_version_in_tx()
            self._note("expired")
        if not inherited and (expired_ids or rolled):
            # Persist a revocation even when authentication immediately fails.
            self.store.conn.commit()

    def _active_devices_in_tx(self):
        self._prune_in_tx()
        now = self._now_ms()
        rows = self.store.conn.execute(
            "SELECT device_id,label,grants_json,created_at_ms,last_active_at_ms,"
            "COALESCE(scope_mode,'allowlist'),COALESCE(default_caps_json,'[\"view\"]'),"
            "COALESCE(group_grants_json,'{}'),COALESCE(expires_at_ms,0),suspended_at_ms,issued_origin "
            "FROM mobile_devices WHERE revoked_at_ms=0 AND host_fingerprint=? ORDER BY created_at_ms DESC",
            (self.host_fingerprint,)).fetchall()
        out = []
        for did, label, gj, created, active, smode, dcg, ggj, exp_ms, suspended, issuer in rows:
            try:
                grants = json.loads(gj or "{}")
            except Exception:
                grants = {}
            try:
                dcaps = json.loads(dcg or '["view"]')
            except Exception:
                dcaps = ["view"]
            try:
                ggrants = json.loads(ggj or "{}")
            except Exception:
                ggrants = {}
            hard_exp = min(created + SESSION_TTL_MS, exp_ms) if exp_ms > 0 else (created + SESSION_TTL_MS)
            rem_ms = min(active + self.idle_ms, hard_exp) - now
            out.append({
                "id": did, "label": label, "grants": grants,
                "suspended": bool(suspended), "originMismatch": bool(self.listener and issuer != self.origin),
                "inUse": bool(self.sse_counts.get(did)), "idleExpiresAt": active + self.idle_ms,
                "scopeMode": smode, "defaultCaps": dcaps, "groupGrants": ggrants,
                "createdAt": created, "lastActiveAt": active, "expiresAt": hard_exp,
                "expiresIn": max(0, int(rem_ms // 1000)),
            })
        return out

    def admin_state(self):
        with self.store.lock:
            devices = self._active_devices_in_tx()
            self.store.conn.commit()
            now = self._now_ms()
            all_rooms = [r for r in self.store.rooms() if not r["archived"]]
            rooms = [{
                "id": r["id"], "name": r["name"], "groupName": r.get("groupName", ""),
                "mobilePrivate": bool(r.get("mobilePrivate")),
            } for r in all_rooms]
            groups = sorted({r["groupName"] for r in all_rooms if r.get("groupName") and not r.get("mobilePrivate")})
            pairs = [{"id": p.id, "label": p.label, "confirmation": p.confirmation}
                     for p in self.pairs.values() if p.grants is None and self.invite
                     and self.invite[1] > now and p.invitation == self.invite[0]]
            approving = [
                {
                    "id": p.id,
                    "label": p.label,
                    "confirmation": p.confirmation,
                    "scopeMode": p.scope_mode,
                    "expiresIn": max(0, int((p.expires_ms - now) // 1000)),
                }
                for p in self.pairs.values()
                if p.grants is not None and not p.issued_token and p.expires_ms > now
            ]
            saved_origin = ""
            saved_port = DEFAULT_PORT
            for k, v in self.store.conn.execute("SELECT key,value FROM mobile_config").fetchall():
                if k == "origin":
                    saved_origin = v
                elif k == "port" and str(v).isdigit():
                    saved_port = int(v)
            recent_audit = [
                {"id": r[0], "deviceId": r[1], "roomId": r[2], "action": r[3], "targetId": r[4], "detail": r[5], "at": r[6]}
                for r in self.store.conn.execute(
                    "SELECT id,device_id,room_id,action,target_id,detail,at FROM mobile_audit ORDER BY id DESC LIMIT 30"
                ).fetchall()
            ]
            return {
                "enabled": bool(self.listener),
                "autoStart": self._auto_start_enabled_in_tx(),
                "readOnly": self.server.security.policy["mobileReadOnly"],
                "idleHours": self.server.security.policy["mobileIdleHours"],
                "serveVerified": self.serve_verified, "serveWarning": self.serve_warning,
                "inviteActive": bool(self.invite),
                "inviteExpiresIn": max(0, (self.invite[1]-now)//1000) if self.invite else 0,
                "autoStartError": self.auto_start_error,
                "origin": self.origin or saved_origin,
                "port": self.listener.server_port if self.listener else saved_port,
                "hostName": self.host_name,
                "spaces": rooms,
                "groups": groups,
                "pending": pairs,
                "approving": approving,
                "devices": devices,
                "recentAudit": recent_audit,
                "keepAlive": self.keep_alive.status(),
                "remoteGuard": self._remote_guard_status(),
                "rollbackDetected": self.auth_guard.rollback_detected,
                "rollbackReason": self.auth_guard.rollback_reason,
                "capabilities": [
                    {"id": "view", "label": "查看", "desc": "查看消息、公开进度、任务状态、成果预览与复核清单"},
                    {"id": "write", "label": "发言", "desc": "发送不触发模型调用的普通文字说明与备忘任务"},
                    {"id": "dispatch", "label": "派单", "desc": "允许触发模型调用（@点名、讨论唤醒牵头、补派缺项、任务派发）"},
                    {"id": "control", "label": "控场", "desc": "暂停/恢复空间、切换讨论↔开干、重开轮次、取消未完任务"},
                    {"id": "decide", "label": "拍板", "desc": "回答【待拍板】（含放行已批准后继）、审稿退回、核实待确认任务、终稿确认与核稿批准"},
                    {"id": "download", "label": "下载预览", "desc": "在线预览及断点续传下载已留存成果快照（看过或下载后无法远程收回）"},
                    {"id": "upload", "label": "上传资料", "desc": "分片上传文档/图片到空间隔离区（仅落盘不覆盖原件、不自动派单）"},
                    {"id": "ops", "label": "成员运维", "desc": "查看 A 模式托管成员脱敏状态与受控启停（严禁改命令或提权）"},
                ],
            }

    def issue_invite(self):
        import qrcode
        from qrcode.image.svg import SvgPathFillImage

        with self.store.lock:
            self._enabled()
            token = secrets.token_urlsafe(24)
            self.invite = (digest(token), self._now_ms() + PAIR_TTL_MS)
            self.pairs = {k: p for k, p in self.pairs.items() if p.grants is not None}
            url = self.origin + "/#pair=" + token
        self._note("invite")
        qr = qrcode.make(url, image_factory=SvgPathFillImage).to_string()
        return {"url": url, "qr": "data:image/svg+xml;base64," + b64encode(qr).decode(),
                "expiresIn": PAIR_TTL_MS // 1000}

    def begin_pair(self, code, label, previous):
        with self.store.lock:
            self._enabled()
            self._prune_in_tx()
            now = self._now_ms()
            while self.pair_hits and now - self.pair_hits[0] > 60_000:
                self.pair_hits.popleft()
            if len(self.pair_hits) >= 20:
                raise MobileError(429, "pair_rate_limit", "配对尝试过于频繁，请 1 分钟后重试")
            self.pair_hits.append(now)

            old = self.pairs.get(digest(previous)) if previous else None
            if old and secrets.compare_digest(old.invitation, digest(code)):
                return {"confirmation": old.confirmation, "pending": True}, previous
            invitation = self.invite
            if (not invitation or invitation[1] <= now
                    or not secrets.compare_digest(invitation[0], digest(code))):
                raise MobileError(403, "pair_code", "配对链接已失效，请在电脑端重新生成")
            if len(self.pairs) >= 24:
                raise MobileError(429, "pair_busy", "待配对请求较多，请重新生成配对链接")
            secret = secrets.token_urlsafe(32)
            confirmation = f"{secrets.randbelow(100_000_000):08d}"
            self.pairs[digest(secret)] = Pair(
                secrets.token_urlsafe(16), confirmation, label, invitation[0], invitation[1])
            return {"confirmation": confirmation, "pending": True}, secret

    def reject_pair(self, pair_id=None):
        """Cancel one pending or approved-but-uncollected request or invalidate the open QR."""
        with self.store.lock:
            self._prune_in_tx()
            if pair_id is None:
                self.invite = None
                self.pairs = {k:p for k,p in self.pairs.items() if p.grants is not None}
            else:
                key = next((k for k,p in self.pairs.items() if p.id == pair_id and not p.issued_token), None)
                if key is None:
                    raise MobileError(409, "pair_changed", "此请求已变化或已领取，请刷新设备列表")
                del self.pairs[key]
            self.store.conn.commit()
        self._note("rejected")
        return self.admin_state()

    def suspend_device(self, device_id, suspended):
        """Pause access without resetting the expiry, token, or stored grants."""
        with self.store.lock:
            self._prune_in_tx()
            now = self._now_ms()
            with self.store.conn:
                updated = self.store.conn.execute(
                    "UPDATE mobile_devices SET suspended_at_ms=? WHERE device_id=? "
                    "AND host_fingerprint=? AND revoked_at_ms=0",
                    (now if suspended else 0, device_id, self.host_fingerprint))
                if not updated.rowcount:
                    raise MobileError(404, "no_device", "设备已失效，请刷新")
                self.auth_guard.record_change_in_tx(self.store.conn, now)
                self._bump_catalog_version_in_tx()
                action = "suspended" if suspended else "resumed"
                self._audit_in_tx(device_id, "", action, device_id)
        self._note(action)
        self.publish_event("rights_changed", force=True)
        return self.admin_state()

    @staticmethod
    def _ttl(value):
        duration = number(value)
        if duration is None or not 1 <= duration <= MAX_TTL_HOURS:
            raise MobileError(400, "bad_duration", "授权时间须为 1 至 2160 小时")
        return duration

    def _validate_caps(self, values, *, allow_empty=False):
        if not isinstance(values, list) or any(not isinstance(v, str) or v not in CAPABILITIES for v in values):
            raise MobileError(400, "bad_grants", "所选权限项无效")
        caps = frozenset(values)
        if not caps:
            if allow_empty:
                return []
            raise MobileError(400, "bad_grants", "权限列表不能为空")
        if "view" not in caps:
            raise MobileError(400, "bad_grants", "所有操作权限均需配套授予「查看」权限")
        if ("dispatch" in caps or "decide" in caps or "upload" in caps) and "write" not in caps:
            raise MobileError(400, "bad_grants", "「派单」「拍板」「上传」权限需配套授予「发言」权限")
        if "ops" in caps and "control" not in caps:
            raise MobileError(400, "bad_grants", "「成员运维」权限需配套授予「控场」权限")
        return sorted(caps)

    def _grants(self, selections):
        if selections is None:
            return {}
        if not isinstance(selections, dict):
            raise MobileError(400, "bad_grants", "请选择空间权限")
        result = {}
        for rid, values in selections.items():
            room = self.store.room(rid)
            if not room or room["archived"] or room.get("mobilePrivate"):
                raise MobileError(400, "bad_grants", "所选空间已归档、不存在或设为「仅限本机」")
            caps = self._validate_caps(values, allow_empty=True)
            if not caps:
                continue
            result[rid] = caps
        return result

    def _group_grants(self, raw):
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise MobileError(400, "bad_grants", "项目组预授权格式无效")
        out = {}
        for gname, vals in raw.items():
            g = str(gname or "").strip()[:40]
            if not g:
                continue
            caps = self._validate_caps(vals, allow_empty=True)
            if caps:
                out[g] = caps
        return out

    def approve(self, pair_id, selections, *, scope_mode="allowlist", default_caps=None,
                group_grants=None, ttl_hours=DEFAULT_TTL_HOURS):
        with self.store.lock:
            self._enabled()
            self._prune_in_tx()
            now = self._now_ms()
            sm = "all_spaces" if str(scope_mode or "") == "all_spaces" else "allowlist"
            grants = self._grants(selections or {})
            dcaps = self._validate_caps(default_caps if default_caps is not None else ["view"])
            ggrants = self._group_grants(group_grants)
            if sm == "allowlist" and not grants:
                raise MobileError(400, "empty_grants", "至少授权一个空间，或选择「自动同步现有及新增空间」")
            ttl_h = self._ttl(ttl_hours)
            for p in self.pairs.values():
                if (p.id == pair_id and p.grants is None and self.invite
                        and p.invitation == self.invite[0] and now < self.invite[1]):
                    p.grants = grants
                    p.scope_mode = sm
                    p.default_caps = dcaps
                    p.group_grants = ggrants
                    p.ttl_hours = ttl_h
                    p.expires_ms = now + PAIR_TTL_MS
                    self.invite = None
                    self.pairs = {key: pair for key, pair in self.pairs.items() if pair.grants is not None}
                    return self.admin_state()
            raise MobileError(409, "pair_not_pending", "二维码或待确认设备已失效")

    def finish_pair(self, secret):
        if not secret:
            raise MobileError(401, "pair_expired", "配对已失效，请重新扫码")
        with self.store.lock:
            self._enabled()
            self._prune_in_tx()
            key = digest(secret)
            pair = self.pairs.get(key)
            if not pair:
                raise MobileError(401, "pair_expired", "配对已失效，请重新扫码")
            if pair.grants is None:
                return {"pending": True, "confirmation": pair.confirmation}, ""
            if pair.issued_token:
                self._load_device_in_tx(pair.issued_token)
            else:
                token = secrets.token_urlsafe(32)
                now = self._now_ms()
                did = "mdev_" + secrets.token_hex(8)
                exp_ms = now + max(1, min(int(pair.ttl_hours or DEFAULT_TTL_HOURS), MAX_TTL_HOURS)) * 3600 * 1000
                with self.store.conn:
                    self.store.conn.execute(
                        "INSERT INTO mobile_devices(device_id,token_hash,label,grants_json,"
                        "created_at_ms,last_active_at_ms,revoked_at_ms,host_fingerprint,"
                        "scope_mode,default_caps_json,group_grants_json,expires_at_ms) "
                        "VALUES(?,?,?,?,?,?,0,?,?,?,?,?)",
                        (did, digest(token), pair.label, json.dumps(pair.grants, ensure_ascii=False),
                         now, now, self.host_fingerprint, pair.scope_mode,
                         json.dumps(pair.default_caps or ["view"], ensure_ascii=False),
                         json.dumps(pair.group_grants or {}, ensure_ascii=False), exp_ms))
                    self.store.conn.execute("UPDATE mobile_devices SET issued_origin=? WHERE device_id=?",
                                            (self.origin, did))
                    self.auth_guard.record_change_in_tx(self.store.conn, now, issued_id=did)
                    self._bump_catalog_version_in_tx()
                    self._audit_in_tx(did, "", "paired", did, f"{pair.label} ({pair.scope_mode})")
                self._note("paired")
                pair.issued_token = token
            return {"pending": False, "token": pair.issued_token}, pair.issued_token

    def change_device(self, device_id, selections, *, revoke=False, scope_mode=None,
                      default_caps=None, group_grants=None, ttl_hours=None):
        with self.store.lock:
            self._prune_in_tx()
            now = self._now_ms()
            row = self.store.conn.execute(
                "SELECT device_id,grants_json,COALESCE(scope_mode,'allowlist'),"
                "COALESCE(default_caps_json,'[\"view\"]'),COALESCE(group_grants_json,'{}'),COALESCE(expires_at_ms,0) "
                "FROM mobile_devices WHERE device_id=? AND revoked_at_ms=0 AND host_fingerprint=?",
                (device_id, self.host_fingerprint)).fetchone()
            if not row:
                self.store.conn.commit()
                raise MobileError(404, "no_device", "设备已失效，请刷新")
            old_grants = json.loads(row[1] or "{}")
            with self.store.conn:
                if revoke:
                    self.store.conn.execute(
                        "UPDATE mobile_devices SET revoked_at_ms=? WHERE device_id=?", (now, device_id))
                    self.auth_guard.record_change_in_tx(self.store.conn, now, revoked_ids=[device_id])
                    self._bump_catalog_version_in_tx()
                    self._audit_in_tx(device_id, "", "revoked", device_id, "")
                else:
                    grants = self._grants(selections) if selections is not None else old_grants
                    sm = ("all_spaces" if scope_mode == "all_spaces" else "allowlist") if scope_mode is not None else row[2]
                    dcaps = self._validate_caps(default_caps) if default_caps is not None else json.loads(row[3] or '["view"]')
                    ggrants = self._group_grants(group_grants) if group_grants is not None else json.loads(row[4] or "{}")
                    exp_ms = now + self._ttl(ttl_hours) * 3600000 if ttl_hours is not None else int(row[5] or 0)
                    self.store.conn.execute(
                        "UPDATE mobile_devices SET grants_json=?,scope_mode=?,default_caps_json=?,"
                        "group_grants_json=?,expires_at_ms=? WHERE device_id=?",
                        (json.dumps(grants, ensure_ascii=False), sm, json.dumps(dcaps, ensure_ascii=False),
                         json.dumps(ggrants, ensure_ascii=False), exp_ms, device_id))
                    self.auth_guard.record_change_in_tx(self.store.conn, now)
                    self._bump_catalog_version_in_tx()
                    for rid in old_grants.keys() | grants.keys():
                        if old_grants.get(rid) != grants.get(rid):
                            self._audit_in_tx(device_id, rid, "rights_changed", device_id,
                                              json.dumps(grants.get(rid, []), ensure_ascii=False))
                    if sm != row[2]:
                        self._audit_in_tx(device_id, "", "scope_changed", device_id, sm)
        self._note("revoked" if revoke else "rights")
        self.publish_event("rights_changed", force=True)
        return self.admin_state()

    def logout_device(self, token):
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            now = self._now_ms()
            with self.store.conn:
                self.store.conn.execute(
                    "UPDATE mobile_devices SET revoked_at_ms=? WHERE device_id=?", (now, dev["id"]))
                self.auth_guard.record_change_in_tx(self.store.conn, now, revoked_ids=[dev["id"]])
                self._bump_catalog_version_in_tx()
                self._audit_in_tx(dev["id"], "", "logout", dev["id"], "")
        self.publish_event("rights_changed", force=True)
        return {"ok": True}

    def _load_device_in_tx(self, token, *, active=False):
        self._enabled()
        if not token:
            raise MobileError(401, "session_expired", "手机授权已失效，请重新配对")
        self._prune_in_tx()
        if not self.listener:
            raise MobileError(401, "session_expired", "检测到安全状态异常，远程入口已自动关闭")
        now = self._now_ms()
        row = self.store.conn.execute(
            "SELECT device_id,label,grants_json,created_at_ms,last_active_at_ms,"
            "COALESCE(scope_mode,'allowlist'),COALESCE(default_caps_json,'[\"view\"]'),"
            "COALESCE(group_grants_json,'{}'),COALESCE(expires_at_ms,0),suspended_at_ms,issued_origin "
            "FROM mobile_devices WHERE token_hash=? AND revoked_at_ms=0 AND host_fingerprint=?",
            (digest(token), self.host_fingerprint)).fetchone()
        if not row:
            raise MobileError(401, "session_expired", "手机授权已失效，请重新配对")
        did, label, gj, created, last_act, smode, dcg, ggj, exp_ms, suspended, issuer = row
        if issuer != self.origin:
            raise MobileError(401, "origin_changed", "此设备未在当前入口配对，请核对电脑地址")
        if suspended:
            raise MobileError(423, "device_suspended", "电脑端已暂停此设备，请恢复授权后重新连接")
        hard_exp = min(created + SESSION_TTL_MS, exp_ms) if exp_ms > 0 else (created + SESSION_TTL_MS)
        if now - last_act >= self.idle_ms or now >= hard_exp:
            self.store.conn.execute("UPDATE mobile_devices SET revoked_at_ms=? WHERE device_id=?", (now, did))
            self.auth_guard.record_change_in_tx(self.store.conn, now, revoked_ids=[did])
            raise MobileError(401, "session_expired", "手机会话已过期，请在电脑重新配对")
        if active:
            self.store.conn.execute("UPDATE mobile_devices SET last_active_at_ms=? WHERE device_id=?", (now, did))
            last_act = now
        grants = {rid: frozenset(caps) for rid, caps in (json.loads(gj or "{}")).items()}
        dcaps = frozenset(json.loads(dcg or '["view"]'))
        ggrants = {g: frozenset(c) for g, c in (json.loads(ggj or "{}")).items()}
        if self.server.security.policy["mobileReadOnly"]:
            visible = frozenset({"view"})
            grants = {r: caps & visible for r, caps in grants.items()}
            dcaps &= visible
            ggrants = {g: caps & visible for g, caps in ggrants.items()}
        return {
            "id": did, "label": label, "grants": grants, "scopeMode": smode,
            "defaultCaps": dcaps, "groupGrants": ggrants,
            "createdAt": created, "lastActiveAt": last_act, "hardExpiresAt": hard_exp,
        }

    def _effective_caps_in_tx(self, dev, room):
        """计算某设备在指定空间的最终有效权限：仅限本机(mobilePrivate)与归档永远优先拦截。"""
        if not room or room.get("archived") or room.get("mobilePrivate"):
            return frozenset()
        rid = room["id"]
        if rid in dev["grants"]:
            return dev["grants"][rid]
        if dev.get("scopeMode") == "all_spaces":
            grp = (room.get("groupName") or "").strip()
            if grp and grp in dev.get("groupGrants", {}):
                return dev["groupGrants"][grp]
            return dev.get("defaultCaps") or frozenset(("view",))
        return frozenset()

    def _access_in_tx(self, token, rid, required_caps, *, active=False):
        dev = self._load_device_in_tx(token, active=active)
        room = self.store.room(rid)
        caps = self._effective_caps_in_tx(dev, room)
        req = [required_caps] if isinstance(required_caps, str) else list(required_caps or [])
        if not room or room["archived"] or room.get("mobilePrivate") or "view" not in caps:
            raise MobileError(403, "no_access", "当前设备无权访问该空间，或空间已归档/设为仅限本机", extra={"scope": "room"})
        missing = [c for c in req if c not in caps]
        if missing:
            cap_names = {
                "view": "查看", "write": "发言", "dispatch": "派单", "control": "控场",
                "decide": "拍板", "download": "下载预览", "upload": "上传资料", "ops": "成员运维",
            }
            miss_txt = "、".join(cap_names.get(c, c) for c in missing)
            raise MobileError(
                403, "no_access",
                f"当前设备缺少此空间的「{miss_txt}」权限，请在电脑端授权",
                extra={"scope": "capability", "missingCaps": missing},
            )
        return dev, room, caps

    def access(self, token, rid, capability):
        with self.store.lock:
            return self._access_in_tx(token, rid, capability)

    def _audit_in_tx(self, device_id, rid, action, target, detail=""):
        self.store.conn.execute(
            "INSERT INTO mobile_audit(device_id,room_id,action,target_id,detail,at) VALUES (?,?,?,?,?,?)",
            (device_id, rid, action, str(target or ""), str(detail or "")[:240], self._now_ms()))

    def audit(self, device_id, rid, action, target, detail=""):
        with self.store.lock, self.store.conn:
            self._audit_in_tx(device_id, rid, action, target, detail)

    def _versions_in_tx(self, rid, *, with_artifacts=False):
        r = self.store.conn.execute(
            "SELECT control_version,history_version,state_version,artifact_version "
            "FROM mobile_room_versions WHERE room_id=?", (rid,)).fetchone()
        control, history, state, artifacts = map(int, r or (0, 0, 0, 0))
        if with_artifacts:
            # A reset or edit invalidates message-to-file bindings even at the same file count.
            return control, history, state, f"{self.epoch}:{history}:{artifacts}"
        return control, history, state

    def update_desktop_focus(self, data):
        """桌面端主动发布短时定位信息（绝不含未发草稿、窗口标题、原始思考或私密空间）。"""
        rid = str((data or {}).get("roomId") or "").strip()
        if not rid:
            self.desktop_focus = None
            return {"ok": True}
        with self.store.lock:
            rm = self.store.room(rid)
            if not rm or rm.get("archived") or rm.get("mobilePrivate"):
                self.desktop_focus = None
                return {"ok": True}
            rinfo = self.store.dispatch.room_round_info(rid)
            self.desktop_focus = {
                "roomId": rid,
                "roundId": int(rinfo["roundId"]),
                "jobId": str((data or {}).get("jobId") or "")[:64],
                "artifactId": str((data or {}).get("artifactId") or "")[:64],
                "versionId": str((data or {}).get("versionId") or "")[:64],
                "view": str((data or {}).get("view") or "chat")[:24],
                "updatedAt": self._now_ms(),
            }
        self.publish_event("focus", room_id=rid)
        return {"ok": True}

    def _visible_focus_in_tx(self, dev):
        f = self.desktop_focus
        if not f:
            return None
        if self._now_ms() - f["updatedAt"] > FOCUS_TTL_MS:
            return None
        rid = f["roomId"]
        rm = self.store.room(rid)
        if not rm or rm.get("archived") or rm.get("mobilePrivate"):
            return None
        if "view" not in self._effective_caps_in_tx(dev, rm):
            return None  # 严格隐私隔离：无权访问或仅限本机空间绝不泄露名称或 ID
        return {**f, "roomName": rm["name"]}

    def device_info(self, token, active=False):
        with self.store.lock:
            dev = self._load_device_in_tx(token, active=active)
            self.store.conn.commit()
            now = self._now_ms()
            remaining_ms = min(dev["lastActiveAt"] + self.idle_ms, dev["hardExpiresAt"]) - now
            return {
                "id": dev["id"],
                "label": dev["label"],
                "scopeMode": dev["scopeMode"],
                "readOnly": self.server.security.policy["mobileReadOnly"],
                "hostName": self.host_name,
                "serverTime": now,
                "expiresIn": max(1, int(remaining_ms // 1000)),
                "expiresAt": min(dev["lastActiveAt"] + self.idle_ms, dev["hardExpiresAt"]),
                "keepAlive": self.keep_alive.status(),
                "desktopFocus": self._visible_focus_in_tx(dev),
            }

    def spaces(self, token):
        import agentchat_delivery as delivery
        from agentchat_config import ROOM_MODES, room_mode_info

        with self.store.lock:
            dev = self._load_device_in_tx(token)
            cat_ver = self._catalog_version_in_tx()
            self.store.conn.commit()
            inbox_all = self.store.collaboration.inbox()
            act = delivery.activity(self.server, inbox_all)
            unseen, drafts = compose.badges(self.store)
            all_rooms = self.store.rooms()
            versions = {rid:(sv, f"{self.epoch}:{history}:{av}") for rid,sv,history,av in self.store.conn.execute(
                "SELECT room_id,state_version,history_version,artifact_version FROM mobile_room_versions")}
            room_caps = {}
            for r in all_rooms:
                caps = self._effective_caps_in_tx(dev, r)
                if "view" in caps:
                    room_caps[r["id"]] = caps
            inbox_counts = {}
            for item in inbox_all:
                irid = item.get("roomId")
                if irid in room_caps:
                    inbox_counts[irid] = inbox_counts.get(irid, 0) + 1
            out = []
            for r in all_rooms:
                rid = r["id"]
                if rid not in room_caps:
                    continue
                info = act.get(rid) or {"executing": [], "queued": 0, "manual": 0, "exceptions": 0, "artifacts": 0}
                sv, revision = versions.get(rid, (0, f"{self.epoch}:0:0"))
                mi = room_mode_info(r) or {}
                out.append({
                    "id": rid,
                    "name": r["name"],
                    "groupName": r.get("groupName", ""),
                    "topic": r.get("topic", ""),
                    "mode": r.get("mode", ""),
                    "modeName": mi.get("short", ""),
                    "pinned": bool(r.get("pinned")),
                    "count": int(r.get("count", 0)),
                    "paused": bool(r.get("paused")),
                    "status": r.get("status", ""),
                    "capabilities": sorted(room_caps[rid]),
                    "stateVersion": sv,
                    "artifactRevision": revision,
                    "outputListing": True,
                    "composeTools": 1,
                    "taskTargeting": 1,
                    "activity": {
                        "newResults": unseen.get(rid, 0),
                        "hasHandoff": rid in drafts and "write" in room_caps[rid],
                        "executing": info.get("executing") or [],
                        "queued": int(info.get("queued") or 0),
                        "manual": int(info.get("manual") or 0),
                        "exceptions": int(info.get("exceptions") or 0),
                        "artifacts": int(info.get("artifacts") or 0),
                        "inbox": inbox_counts.get(rid, 0),
                    },
                })
            dcaps = dev.get("defaultCaps") or frozenset()
            can_global_pause = dev["scopeMode"] == "all_spaces" and "control" in dcaps
            can_create_space = (dev["scopeMode"] == "all_spaces") and (("control" in dcaps) or ("write" in dcaps))
            return {
                "hostName": self.host_name,
                "serverTime": self._now_ms(),
                "epoch": self.epoch,
                "catalogVersion": cat_ver,
                "eventCursor": self.ev_seq,
                "scopeMode": dev["scopeMode"],
                "readOnly": self.server.security.policy["mobileReadOnly"],
                "idleHours": self.server.security.policy["mobileIdleHours"],
                "expiresAt": min(dev["lastActiveAt"] + self.idle_ms, dev["hardExpiresAt"]),
                "hardExpiresAt": dev["hardExpiresAt"],
                "globalPaused": bool(self.store.global_paused()),
                "canGlobalPause": bool(can_global_pause),
                "canCreateSpace": bool(can_create_space),
                "roomModes": [{"id": m["id"], "name": m["name"], "short": m["short"], "desc": m["desc"]} for m in ROOM_MODES],
                "desktopFocus": self._visible_focus_in_tx(dev),
                "spaces": out,
            }

    def list_returns(self, token, query):
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            spaces = {}
            for room in self.store.rooms():
                caps = self._effective_caps_in_tx(dev, room)
                if "view" in caps:
                    spaces[room["id"]] = (room["name"], "write" in caps)
            data = compose.returns(self.store, spaces, query.get("before", ""),
                                   query.get("new") == "1", query.get("room", ""))
            return self._strip_host_paths(data)

    def read_compose(self, token, rid):
        with self.store.lock:
            self._access_in_tx(token, rid, "write")
            return self._strip_host_paths(compose.read(self.store, rid))

    def preview_compose(self, token, rid, data):
        with self.store.lock:
            _, _, caps = self._access_in_tx(token, rid, "write")
            info = compose.preview(self.store, rid, data, mobile=True)
            count = len(info["targets"])
            if count and "dispatch" not in caps:
                info["warnings"].append("本机缺少派单权限。请先在电脑上授权。")
            elif count:
                try:
                    self._check_remote_guard_in_tx(count, preview=True)
                except MobileError as err:
                    info["warnings"].append(str(err))
            return self._strip_host_paths(info)

    def change_compose(self, token, rid, data):
        from agentchat_core import server_notify_refresh
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "write", active=True)
            try:
                result = compose.change_in_tx(self.store, rid, data, dev["id"])
                if not result.get("replayed"):
                    self._audit_in_tx(dev["id"], rid, "compose_" + data["action"],
                                      result.get("id") or result.get("removed") or "results")
                self.store.conn.commit()
            except BaseException:
                self.store.conn.rollback()
                raise
        server_notify_refresh(self.server, rid)
        return result

    def inbox(self, token):
        """仅返回当前设备已获「查看」授权且非「仅限本机」空间内的待办事项，并与电脑详情同源派生任务视图字段。"""
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            self.store.conn.commit()
            room_map = {r["id"]: r for r in self.store.rooms()}
            caps_by_room = {}
            items = []
            for it in self.store.collaboration.inbox():
                rid = it.get("roomId")
                caps = self._effective_caps_in_tx(dev, room_map.get(rid))
                if "view" not in caps:
                    continue
                caps_by_room[rid] = set(caps)
                items.append({**it, "capabilities": sorted(caps)})
        jids = sorted({it["jobId"] for it in items if it.get("jobId")})
        views = {}
        if jids:
            as_of = self._now_ms()
            _, board = read_jobs(self.server, room="", limit=2**31, matrix=True, matrix_keys=jids, snapshot_at=as_of)
            rows = board.get("items") or []
            for rid_k in {r["roomId"] for r in rows}:
                sub_rows = [r for r in rows if r["roomId"] == rid_k]
                enrich_task_views(self.server, sub_rows, as_of, caps=caps_by_room.get(rid_k, set()), surface="mobile")
            views = {r["jobId"]: r for r in rows}
        enriched = []
        for it in items:
            v = views.get(it.get("jobId"))
            if v:
                enriched.append({
                    **it,
                    "revision": v.get("revision", 0),
                    "execution": v.get("execution"),
                    "delivery": v.get("delivery"),
                    "review": v.get("reviewSummary"),
                    "blockers": v.get("blockers") or [],
                    "actions": v.get("actions") or [],
                    "artifactCount": v.get("artifactCount", 0),
                    "todoCount": v.get("todoCount", 0),
                    "taskView": v.get("taskView"),
                })
            else:
                enriched.append(it)
        # Re-verify current device permissions & non-private rooms after lock release (TOCTOU guard)
        with self.store.lock:
            dev_now = self._load_device_in_tx(token)
            room_map_now = {r["id"]: r for r in self.store.rooms()}
            final_items = []
            for it in enriched:
                rid_k = it.get("roomId")
                caps_now = self._effective_caps_in_tx(dev_now, room_map_now.get(rid_k))
                if "view" not in caps_now:
                    continue
                final_items.append({**it,"capabilities":sorted(caps_now)})
            self.store.conn.commit()
        return {"items": self._strip_host_paths(final_items), "serverTime": self._now_ms()}

    _WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
    _HOST_PATH_KEYS = frozenset({"fullPath", "absPath", "dir", "dirs", "workspace", "targetPath", "filePath", "exe"})

    def _strip_host_paths(self, obj):
        """递归清理绝不向手机暴露的本机路径字段与绝对盘符路径（审计 §五.3 白名单净化）。"""
        if isinstance(obj, list):
            return [self._strip_host_paths(x) for x in obj]
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if k in self._HOST_PATH_KEYS:
                    continue
                out[k] = self._strip_host_paths(v)
            return out
        if isinstance(obj, str) and ":\\" in obj:
            return self._WIN_PATH_RE.sub("[host-path]", obj)
        return obj

    def _approved_models_for_members(self, members_list, target_ids=None):
        """查询电脑端批准的成员模型白名单（仅允许已知配置模型与本机探测支持列表，禁止任意字符串注入）。"""
        from agentchat_integrations import probe_local_models
        members = {m["id"]: m for m in (members_list or [])}
        targets = [members[aid] for aid in (target_ids or []) if aid in members]
        if not targets:
            targets = list(members.values())
        allowed = set()
        probed_clients = set()
        for m in targets:
            if m.get("model"):
                allowed.add(str(m["model"]).strip())
            ct = (m.get("clientType") or "").strip().lower()
            if ct and ct not in probed_clients:
                probed_clients.add(ct)
                try:
                    pinfo = probe_local_models(ct) or {}
                    for item in (pinfo.get("models") or []):
                        mid_s = str(item.get("id") or item.get("name") or "").strip()
                        if mid_s:
                            allowed.add(mid_s)
                    if pinfo.get("default"):
                        d_s = str(pinfo["default"].get("id") or pinfo["default"].get("name") or "").strip()
                        if d_s:
                            allowed.add(d_s)
                except Exception:
                    _diagnostics.failure()
        return allowed

    def _approved_models_for_targets_in_tx(self, rid, target_ids):
        return self._approved_models_for_members(self.store.members(rid), target_ids)

    def sync(self, token, rid, query):
        import agentchat_delivery as delivery

        after, before = (number(query.get(k)) for k in ("after", "before"))
        if after is not None and before is not None:
            raise MobileError(400, "bad_cursor", "请提供一个消息游标")
        version = number(query.get("history"))
        with self.store.lock:
            dev, room, caps = self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            control, history, state_ver, revision = self._versions_in_tx(rid, with_artifacts=True)
            maximum = self.store.max_seq(rid)
            requested = after if after is not None else before
            reset = requested is not None and (
                query.get("epoch") != self.epoch or version != history
                or requested > maximum + int(before is not None) or before == 0)
            if reset or requested is None:
                messages = self.store.messages_before(rid, maximum + 1, PAGE_SIZE + 1)
                page = "reset"
            elif after is not None:
                messages = self.store.messages_after(rid, after, PAGE_SIZE + 1)
                page = "after"
            else:
                messages = self.store.messages_before(rid, before, PAGE_SIZE + 1)
                page = "before"
            more = len(messages) > PAGE_SIZE
            messages = messages[:PAGE_SIZE] if page == "after" else messages[-PAGE_SIZE:]
            # A supplementary dispatch or a state transition need not add a message.
            # Opt in to a bounded update for recent visible receipts on incremental sync.
            previous = []
            seqs = query.get("receipts", "")
            if page == "after" and seqs:
                if not re.fullmatch(r"[0-9]{1,18}(?:,[0-9]{1,18}){0,31}", seqs):
                    raise MobileError(400, "bad_cursor", "请提供最多 32 条回执序号")
                numbers = list(dict.fromkeys(int(s) for s in seqs.split(",") if int(s) <= after))
                if numbers:
                    args = ",".join("?" for _ in numbers)
                    previous = [q[0] for q in self.store.conn.execute(
                        f"SELECT msg_id FROM messages WHERE room_id=? AND seq IN ({args})", [rid, *numbers])]
            rmap = delivery.get_message_routing_map(self.store, rid, previous + [m["id"] for m in messages])
            round_info = self.store.dispatch.room_round_info(rid)
            members = self.store.members(rid)
            collab = self.store.collaboration.state(rid)
            stop = self.stop_reports.get(rid, {})
            instance_status = (dict(stop["agents"]) if room["paused"]
                               and stop.get("version") == control else {})
            if room["paused"]:
                for member in members:
                    if member["listenMode"] in ("long_poll", "window_push"):
                        instance_status[member["id"]] = "unknown"
                    elif member["listenMode"] == "headless_cli":
                        instance_status.setdefault(member["id"], "unknown")
            from agentchat_integrations import probe_agent_liveness
            from agentchat_config import room_mode_info
            bridge_cfgs = self.store.get_bridge_cfgs(rid)
            usage_sum = self.store.room_usage_summary(rid, members)
            from agentchat_provider import holds
            holds_now = holds(self.store.conn,rid,int(time.time()*1000))
            guards_by_aid = {m["id"]: self.store.get_agent_guard(rid, m["id"]) for m in members}
            msg_out = []
            for m in messages:
                # 默认不同步思考链全文以保持轻量化，仅下发 hasThought 标记供用户按需点开查看
                msg_out.append({
                    "id": m["id"], "seq": m["seq"], "text": m.get("text", ""),
                    "authorType": m.get("authorType", ""), "authorName": m.get("authorName", ""),
                    "humanOrigin": m.get("humanOrigin", ""), "simulated": bool(m.get("simulated")),
                    "replyTo": m.get("replyTo"), "ts": m.get("ts", 0),
                    "pinned": bool(m.get("pinned")),
                    "hasThought": _has_thought(m.get("thought")),
                    "routing": rmap.get(m["id"]),
                })
            mi_room = room_mode_info(room) or {}
            tasks_out = [
                {
                    "id": int(t[0]), "text": t[1], "done": bool(t[2]),
                    "assignee": t[3] or "", "status": t[4] or "", "createdAt": int(t[5] or 0),
                }
                for t in self.store.conn.execute(
                    "SELECT id,text,done,COALESCE(assignee,''),COALESCE(status,''),COALESCE(created_at,0) "
                    "FROM tasks WHERE room_id=? ORDER BY done ASC, id DESC LIMIT 80", (rid,)
                ).fetchall()
            ]
            global_paused = bool(self.store.global_paused())
            desktop_focus = self._visible_focus_in_tx(dev)
            lead_ids = {m["id"] for m in members if self.store.dispatch.is_lead_in_tx(rid, m["id"])}
        # 严格在释放 store.lock 后再调用 probe_agent_liveness / bridge_stat / room_live_progress，
        # 彻底杜绝 store.lock <-> server.cond / runner.lock 的 AB-BA 死锁与阻塞！
        member_out = []
        for m in members:
            lv = probe_agent_liveness(m["id"], rid, self.server, self.store, m.get("clientType", ""))
            bs = self.server.bridge_stat(m["id"], rid)
            gd = guards_by_aid.get(m["id"]) or {}
            bcfg = bridge_cfgs.get(m["id"]) or {}
            member_out.append({
                "id": m["id"], "name": m["name"], "role": m.get("role", ""),
                "mode": m["listenMode"], "isLead": m["id"] in lead_ids,
                "clientType": m.get("clientType", ""), "model": m.get("model", ""),
                "online": lv["state"] in ("online", "working"),
                "liveness": {"state": lv["state"], "label": lv["label"]},
                "managed": bool(bs.get("managed")),
                "bridgeRunning": bool(bs.get("running")),
                "hasBridgeCfg": bool((bcfg.get("cmd") or "").strip()),
                "muted": bool(gd.get("paused")),
                "stop": instance_status.get(m["id"]),
            })
        live_prog = [
            {
                "agentId": lp["agentId"], "agentName": lp["agentName"],
                "role": lp.get("role", ""), "phase": lp.get("phase", ""),
                "step": lp.get("step", ""), "elapsedSec": lp.get("elapsedSec", 0),
                "startedAt": int(lp.get("startedAt") or 0),
                "updatedAt": int(lp.get("updatedAt") or 0),
                "steps": (lp.get("steps") or [])[-10:],
            }
            for lp in self.server.room_live_progress(rid)
        ]
        # read_jobs 与 catalog 自管锁，避免重入死锁
        _, work = read_jobs(self.server, room=rid, limit=60, roster=False, caps=caps, surface="mobile")
        jobs = []
        for item in work["items"]:
            jobs.append({
                "jobId": item.get("jobId"), "agentId": item.get("agentId"),
                "agentName": item.get("agentName"), "mode": item.get("mode"),
                "status": item.get("status"), "subState": item.get("subState"),
                "group": item.get("group"), "label": item.get("label"),
                "step": item.get("step", ""), "reason": item.get("reason", ""),
                "noNewSteps": bool(item.get("noNewSteps")),
                "correctionRequired": bool(item.get("correctionRequired")),
                "model": item.get("model", ""), "modelSource": item.get("modelSource", ""),
                "triggerSeq": item.get("triggerSeq", 0),
                "triggerMsgId": item.get("triggerMsgId", ""),
                "resultMsgId": item.get("resultMsgId", ""),
                "memberConfigVer": item.get("memberConfigVer", 1),
                "attemptId": item.get("attemptId", ""),
                "updatedAt": item.get("updatedAt", 0),
                "revision": item.get("revision", 0),
                "execution": item.get("execution"),
                "delivery": item.get("delivery"),
                "review": item.get("reviewSummary"),
                "blockers": item.get("blockers") or [],
                "actions": item.get("actions") or [],
                "artifactCount": item.get("artifactCount", 0),
                "todoCount": item.get("todoCount", 0),
                "taskView": item.get("taskView"),
                "needsDesktop": bool(item.get("mode") == "window_push"
                                     and item.get("subState") in ("", "payload_issued", "copied_waiting_human", "copy_failed")),
            })
        card_msg_ids = previous + [m["id"] for m in messages]
        task_cards = (
            build_message_task_cards(self.server, self.store, rid, card_msg_ids, caps=caps, surface="mobile")
            if card_msg_ids else {}
        )
        # Current clients fetch the potentially expensive workspace catalog separately.
        # Keep the existing full response for clients without this opt-in.
        if query.get("catalog") == "defer":
            catalog_fields = {"catalogDeferred": True}
        else:
            cat = self._strip_host_paths(delivery.catalog(self.store, rid))
            catalog_fields = {key: cat.get(key, []) for key in ("artifacts", "rounds", "candidates")}
        approved_models = sorted(self._approved_models_for_members(members))
        with self.store.lock:
            # Re-verify view access after reading jobs/catalog outside lock (TOCTOU guard)
            _, _, caps = self._access_in_tx(token, rid, "view")
            from agentchat_mobile_review import has_links
            catalog_fields["hasReviewLinks"] = has_links(self.store.conn, rid)
        jobs = self._strip_host_paths(jobs)
        task_cards = self._strip_host_paths(task_cards)
        return {
            "epoch": self.epoch,
            "history": history,
            "stateVersion": state_ver,
            "serverTime": self._now_ms(),
            "page": page,
            "more": more,
            "messages": msg_out,
            "routingUpdates": {mid: rmap.get(mid) for mid in previous},
            "liveProgress": live_prog,
            "room": {
                "id": rid,
                "name": room["name"],
                "groupName": room.get("groupName", ""),
                "topic": room.get("topic", ""),
                "mode": room.get("mode", ""),
                "modeName": mi_room.get("short", ""),
                "pinned": bool(room.get("pinned")),
                "status": room["status"],
                "paused": bool(room["paused"]),
                "globalPaused": global_paused,
                "round": round_info["roundId"],
                "locked": bool(round_info["finalDeliverySeq"]),
                "finalDeliverySeq": int(round_info["finalDeliverySeq"] or 0),
                "finalDeliveryBy": round_info.get("finalDeliveryBy", ""),
                "controlVersion": control,
                "stateVersion": state_ver,
                "discussing": bool(collab and collab.get("phase") == "discussion"),
                "stage": (collab or {}).get("phase", "free"),
            },
            "guardSummary": {
                "heldCount": len(holds_now),
                "calls": int(usage_sum.get("roomCalls") or 0),
                "tokens": int(usage_sum.get("roomTokens") or 0),
                "blocked": int(usage_sum.get("roomBlocked") or 0),
            },
            "capabilities": sorted(caps),
            "approvedModels": approved_models,
            "jobs": jobs,
            "taskCards": task_cards,
            "tasks": tasks_out,
            "artifactRevision": revision,
            **catalog_fields,
            "members": member_out,
            "desktopFocus": desktop_focus,
        }

    def job_detail(self, token, rid, job_id):
        with self.store.lock:
            _, _, caps = self._access_in_tx(token, rid, "view")
        code, data = read_jobs(self.server, room=rid, detail=job_id, caps=caps, surface="mobile")
        if code != 200 or not data.get("items"):
            raise MobileError(404, "job_not_found", "派单不存在")
        job = data["items"][0]
        job["needsDesktop"] = bool(
            job.get("mode") == "window_push"
            and job.get("subState") in ("", "payload_issued", "copied_waiting_human", "copy_failed"))
        with self.store.lock:
            # Re-verify view access after read_jobs outside lock (TOCTOU guard)
            _, _, current = self._access_in_tx(token, rid, "view")
            if job.get("mode")=="headless_cli":
                from agentchat_provider import holds, queue_stamp
                hold = next((h for h in holds(self.store.conn,rid,self._now_ms())
                             if h["jobId"]==job_id or (job.get("status")=="pending"
                                and h["agentId"]==job.get("agentId"))), None)
                if hold:
                    if {"ops","control","dispatch","write"} <= set(current):
                        hold["queueStamp"] = queue_stamp(self.store.conn,rid,hold["agentId"],hold["attemptId"])
                    job["providerQueue"] = hold
        if job.get("taskView") and job.get("decisions"):
            from agentchat_scheduler import decision_evidence
            for d in job["decisions"]:
                proof = decision_evidence(job.get("verification"), d["id"])
                if proof:
                    d["evidence"] = proof
        return {"job": self._strip_host_paths(job)}

    def list_outputs(self, token, rid):
        from agentchat_outputs import list_outputs
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        result = list_outputs(self.store, rid)
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        return self._strip_host_paths(result)

    def list_artifacts(self, token, rid):
        import agentchat_delivery as delivery

        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            revision = self._versions_in_tx(rid, with_artifacts=True)[3]
        cat = self._strip_host_paths(delivery.catalog(self.store, rid))
        with self.store.lock:
            # Files may take seconds to inspect. Recheck permissions before sending the result.
            _, _, caps = self._access_in_tx(token, rid, "view")
            current = self._versions_in_tx(rid, with_artifacts=True)[3]
            from agentchat_mobile_review import has_links
            linked = has_links(self.store.conn, rid)
        return {
            **cat,
            "hasReviewLinks": linked,
            "artifactRevision": revision,
            "changedDuringRead": current != revision,
            "capabilities": sorted(caps),
            "previewNotice": "预览或下载到手机的文件副本无法在阅读后远程收回。",
        }

    def preview_artifact(self, token, rid, vid, offset=0, limit=200, sheet=0):
        """由电脑对留存快照生成分页只读预览，记录服务端核阅覆盖范围，防止截断误批与错列。"""
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 200), 400))
        sh_idx = max(0, int(sheet or 0))
        with self.store.lock:
            dev, _, caps = self._access_in_tx(token, rid, "view")
            art_id, dir_id, rel_path, sha_hex, suffix, size = self.store.artifacts._version(rid, vid)
            cur_row = self.store.conn.execute(
                "SELECT version_id FROM work_current_versions WHERE artifact_id=?", (art_id,)
            ).fetchone()
            cur_vid = cur_row[0] if cur_row else vid
        path = self.store.artifacts.file(rid, vid)
        suf = (suffix or path.suffix).lower()
        base_info = {
            "artifactId": art_id, "versionId": vid, "currentVersionId": cur_vid,
            "isLatest": cur_vid == vid, "dirId": dir_id, "path": rel_path,
            "sha256": sha_hex, "size": size, "suffix": suf,
            "canDownload": "download" in caps,
            "recallNotice": "手机端已阅读或下载的内容副本无法远程收回。",
        }

        def _merge_intervals(existing, seg_start, seg_end):
            segs = []
            for pair in (existing or []):
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    a, b = int(pair[0]), int(pair[1])
                    if b > a:
                        segs.append([a, b])
            s0, e0 = max(0, int(seg_start or 0)), max(0, int(seg_end or 0))
            if e0 > s0:
                segs.append([s0, e0])
            if not segs:
                return []
            segs.sort(key=lambda x: (x[0], x[1]))
            merged = [segs[0]]
            for a, b in segs[1:]:
                if a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            return merged

        def _is_full_coverage(ranges, total_cnt):
            tot = int(total_cnt or 0)
            if tot <= 0:
                return True
            return bool(len(ranges) == 1 and ranges[0][0] == 0 and ranges[0][1] >= tot)

        def _record_read(start_pos, end_pos, total_cnt, *, sheet_seen=None, total_sheets=1, blocked=False):
            """按设备+版本+摘要记录真实翻阅覆盖区间；跳页留空档绝不可获批（审计 §三 图2）。"""
            now = self._now_ms()
            with self.store.lock, self.store.conn:
                self._access_in_tx(token, rid, "view")
                prev = self.store.conn.execute(
                    "SELECT sha256,max_end,viewed_sheets,complete,covered_ranges FROM mobile_preview_reads "
                    "WHERE device_id=? AND version_id=?", (dev["id"], vid)
                ).fetchone()
                if prev and prev[0] == sha_hex:
                    new_max = max(int(prev[1] or 0), int(end_pos or 0))
                    sheets_set = set(json.loads(prev[2] or "[]"))
                    try:
                        cov_map = json.loads(prev[4] or "{}")
                        if not isinstance(cov_map, dict):
                            cov_map = {}
                    except ValueError:
                        cov_map = {}
                else:
                    new_max = int(end_pos or 0)
                    sheets_set = set()
                    cov_map = {}

                slot_key = str(int(sheet_seen)) if sheet_seen is not None else "doc"
                slot_obj = cov_map.get(slot_key) if isinstance(cov_map.get(slot_key), dict) else {}
                merged = _merge_intervals(slot_obj.get("ranges") or [], start_pos, end_pos)
                cov_map[slot_key] = {"ranges": merged, "total": int(total_cnt or 0), "blocked": bool(blocked)}
                if sheet_seen is not None:
                    if not blocked and _is_full_coverage(merged, total_cnt):
                        sheets_set.add(int(sheet_seen))
                    else:
                        sheets_set.discard(int(sheet_seen))
                    is_comp = (
                        not blocked
                        and int(total_sheets or 0) > 0
                        and all(
                            i in sheets_set
                            and isinstance(cov_map.get(str(i)), dict)
                            and not cov_map[str(i)].get("blocked")
                            and _is_full_coverage(cov_map[str(i)].get("ranges") or [], cov_map[str(i)].get("total") or 0)
                            for i in range(int(total_sheets))
                        )
                    )
                else:
                    is_comp = (not blocked) and _is_full_coverage(merged, total_cnt)

                self.store.conn.execute(
                    "INSERT INTO mobile_preview_reads(device_id,room_id,version_id,sha256,max_end,"
                    "total_items,viewed_sheets,complete,updated_at,covered_ranges) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(device_id,version_id) DO UPDATE SET sha256=excluded.sha256,"
                    "max_end=excluded.max_end,total_items=excluded.total_items,"
                    "viewed_sheets=excluded.viewed_sheets,complete=excluded.complete,"
                    "updated_at=excluded.updated_at,covered_ranges=excluded.covered_ranges",
                    (dev["id"], rid, vid, sha_hex, new_max, int(total_cnt),
                     json.dumps(sorted(sheets_set)), int(is_comp), now,
                     json.dumps(cov_map, ensure_ascii=False)),
                )
            return bool(is_comp)

        if suf in (".txt", ".md", ".csv", ".json", ".py", ".log"):
            preview = _preview_text_page(path, off, lim)
            complete = _record_read(off, preview["shownEnd"], preview["totalItems"],
                                    blocked=preview["approvalBlocked"])
            return {**base_info, **preview, "viewedComplete": complete}
        if suf == ".docx":
            from agentchat_comparison import extract
            raw_items, _, warnings = extract(path)
            item_list = [{"key": k, "loc": v[0], "text": v[1]} for k, v in raw_items.items()]
            total_items = len(item_list)
            page_items = item_list[off:off + lim]
            shown_start = (off + 1) if page_items else 0
            shown_end = off + len(page_items)
            has_more = shown_end < total_items
            viewed_complete = _record_read(off, shown_end, total_items, blocked=False)
            return {
                **base_info, "kind": "docx", "items": page_items,
                "offset": off, "limit": lim, "totalItems": total_items,
                "shownStart": shown_start, "shownEnd": shown_end,
                "hasMore": has_more, "truncated": has_more,
                "approvalBlocked": False,
                "viewedComplete": viewed_complete,
                "warnings": warnings,
                "coverageNote": f"Word 只读预览：当前第 {shown_start}–{shown_end} 处，共 {total_items} 处（须连续翻阅覆盖全部区间才允许正式批准；批注、修订、页眉页脚、图片与版式以原件为准）。",
            }
        if suf == ".xlsx":
            xl = extract_xlsx_preview_paged(path, sheet_index=sh_idx, row_offset=off, row_limit=min(lim, 200))
            viewed_complete = _record_read(
                off, xl["shownEnd"], xl["totalRows"],
                sheet_seen=xl["sheetIndex"], total_sheets=xl["sheetCount"],
                blocked=xl["approvalBlocked"],
            )
            return {
                **base_info, "kind": "xlsx",
                "sheetNames": xl["sheetNames"], "sheetIndex": xl["sheetIndex"], "sheetCount": xl["sheetCount"],
                "sheet": xl["sheet"], "sheets": xl["sheets"],
                "offset": off, "limit": min(lim, 200), "totalItems": xl["totalRows"],
                "shownStart": xl["shownStart"], "shownEnd": xl["shownEnd"],
                "hasMore": xl["hasMore"], "truncated": xl["truncated"],
                "approvalBlocked": xl["approvalBlocked"],
                "viewedComplete": viewed_complete,
                "warnings": xl["warnings"],
                "coverageNote": (
                    f"Excel 坐标对齐预览：工作表「{xl['sheet']['name'] if xl['sheet'] else ''}」第 {xl['shownStart']}–{xl['shownEnd']} 行（共 {xl['totalRows']} 行，{xl['sheet']['totalCols'] if xl['sheet'] else 0} 列）；"
                    "须逐表连续翻阅全部行才可正式批准，空行空列按坐标补齐，公式仅示缓存值，批注/图表以原件为准。"
                ),
            }
        if suf in (".pdf", ".png", ".jpg", ".jpeg"):
            is_pdf = (suf == ".pdf")
            return {
                **base_info, "kind": "media",
                "mediaType": "pdf" if is_pdf else "image",
                "inlineUrl": f"/api/mobile/v1/spaces/{rid}/artifacts/{vid}?disposition=inline",
                "viewedComplete": False, "approvalBlocked": True,
                "coverageNote": "PDF/图片需「下载预览」权限后以原件流式展示；手机端无法核实全部页面完整阅读，仅开放「留意见 / 退回修改」，正式整份批准请在电脑端核验原件后完成。",
            }
        return {
            **base_info, "kind": "unsupported", "viewedComplete": False, "approvalBlocked": True,
            "coverageNote": f"当前格式（{suf}）不支持手机在线转换预览，可按「下载预览」权限下载原件查看。",
        }

    @staticmethod
    def _match_workspace_digest(expected, actual):
        if not expected:
            return
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            raise MobileError(400, "invalid_digest", "文件摘要无效，请重新预览")
        if expected.lower() != actual:
            raise MobileError(409, "workspace_changed", "电脑上的原件已改变，请从第一页重新核对")

    def preview_workspace_file(self, token, rid, dir_id, rel_path, offset=0, limit=200, sheet=0,
                               expected_sha=""):
        """对空间映射目录内的工作区原件生成分页只读预览（禁止路径穿越、禁止正式批准未登记原件）。"""
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 200), 400))
        sh_idx = max(0, int(sheet or 0))
        did = str(dir_id or "").strip()
        raw_rel = str(rel_path or "").strip()
        if not did or not raw_rel:
            raise MobileError(400, "bad_path", "缺少目录或相对路径参数")
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        source, rel = self.store.artifacts._workspace_file(rid, did, raw_rel)
        # Parse exactly the bytes we hashed, even when the editor replaces a file while parsing.
        with tempfile.TemporaryDirectory(prefix="ac-file-") as td:
            copy = Path(td) / ("preview" + source.suffix.lower())
            with copy.open("wb") as target:
                sha_hex, size = self.store.artifacts._digest_copy(source, target)
            self._match_workspace_digest(expected_sha, sha_hex)
            result = self._workspace_snapshot_preview(copy, did, rel, sha_hex, size, off, lim, sh_idx)
        with self.store.lock:
            _, _, caps = self._access_in_tx(token, rid, "view")
            if self.store.artifacts._workspace_file(rid, did, raw_rel)[0] != source:
                raise MobileError(409, "workspace_changed", "目录映射已变化，请刷新成果")
        return {**result, "supportsIdentity": True, "canDownload": "download" in caps,
                "canRegister": "write" in caps}

    @staticmethod
    def _workspace_snapshot_preview(source, did, rel, sha_hex, size, off, lim, sh_idx):
        suf = source.suffix.lower()
        base_info = {
            "isWorkspaceDraft": True,
            "dirId": did,
            "path": rel,
            "sha256": sha_hex,
            "size": size,
            "suffix": suf,
            "isLatest": True,
            "canDownload": False,
            "approvalBlocked": True,
            "viewedComplete": False,
            "recallNotice": "工作原件可能继续变化。正式审批仅针对登记后的留存版本。",
        }
        text_exts = (".txt", ".md", ".csv", ".json", ".py", ".log", ".yaml", ".yml", ".xml", ".html", ".css", ".js", ".ts", ".sql")
        if suf in text_exts:
            return {**base_info, **_preview_text_page(source, off, lim), "approvalBlocked": True}
        if suf == ".docx":
            from agentchat_comparison import extract
            raw_items, _, warnings = extract(source)
            item_list = [{"key": k, "loc": v[0], "text": v[1]} for k, v in raw_items.items()]
            total_items = len(item_list)
            page_items = item_list[off:off + lim]
            shown_start = (off + 1) if page_items else 0
            shown_end = off + len(page_items)
            has_more = shown_end < total_items
            return {
                **base_info, "kind": "docx", "items": page_items,
                "offset": off, "limit": lim, "totalItems": total_items,
                "shownStart": shown_start, "shownEnd": shown_end,
                "hasMore": has_more, "truncated": has_more,
                "warnings": warnings,
                "coverageNote": f"工作区 Word 只读预览：当前第 {shown_start}–{shown_end} 处，共 {total_items} 处。",
            }
        if suf == ".xlsx":
            xl = extract_xlsx_preview_paged(source, sheet_index=sh_idx, row_offset=off, row_limit=min(lim, 200))
            return {
                **base_info, "kind": "xlsx",
                "sheetNames": xl["sheetNames"], "sheetIndex": xl["sheetIndex"], "sheetCount": xl["sheetCount"],
                "sheet": xl["sheet"], "sheets": xl["sheets"],
                "offset": off, "limit": min(lim, 200), "totalItems": xl["totalRows"],
                "shownStart": xl["shownStart"], "shownEnd": xl["shownEnd"],
                "hasMore": xl["hasMore"], "truncated": xl["truncated"],
                "warnings": xl["warnings"],
                "coverageNote": (
                    f"工作区 Excel 只读预览：工作表「{xl['sheet']['name'] if xl['sheet'] else ''}」"
                    f"第 {xl['shownStart']}–{xl['shownEnd']} 行（共 {xl['totalRows']} 行，{xl['sheet']['totalCols'] if xl['sheet'] else 0} 列）。"
                ),
            }
        return {
            **base_info, "kind": "unsupported",
            "coverageNote": f"工作区文件（{suf or '无后缀'}）暂不支持在线转换。已获下载权限的设备可用外部应用查看。",
        }

    def review_links(self, token, rid, *, offset=0, link="", expected=""):
        from agentchat_mobile_review import page
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        if ((link and not re.fullmatch(r"link_[0-9a-f]{20}",link))
                or (expected and not re.fullmatch(r"[0-9a-f]{64}",expected))):
            raise MobileError(400, "bad_input", "复核位置或清单版本无效")
        result = self._strip_host_paths(page(self.store, rid, offset, link, expected))
        with self.store.lock:
            _, _, caps = self._access_in_tx(token, rid, "view")
        return dict(result, canFeedback="write" in caps and "decide" in caps)

    def compare_artifacts(self, token, rid, first_vid, second_vid):
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        res = self.store.artifacts.compare(rid, first_vid, second_vid)
        # 39-06: 手机端只加载有界获准差异片段并剥离宿主机绝对路径，范围不全提示回电脑端
        changes = list(res.get("changes") or [])
        truncated = len(changes) > 60
        out = {
            **res,
            "changes": changes[:60],
            "totalChanges": len(changes),
            "mobileTruncated": truncated,
            "desktopHint": "差异条数较多或存在未核项，完整核对与批注请回电脑端工作台处理。" if (truncated or res.get("unverifiedItems") or res.get("warnings")) else "",
        }
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        return self._strip_host_paths(out)

    def artifact_evidence(self, token, rid, vid, *, offset=0, limit=40, sheet=None, cell_range=None):
        """39-06: 手机端按授权空间读取有界证据片段，绝不泄露宿主机路径或一次加载整表。"""
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 40), 60))
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        full = self.store.artifacts.extract_evidence(rid, vid, sheet=sheet, cell_range=cell_range)
        evs = full.get("evidence") or []
        total = len(evs)
        page = evs[off:off + lim]
        has_more = (off + len(page)) < total
        out = {
            "versionId": vid,
            "kind": full.get("kind"),
            "extractorVersion": full.get("extractorVersion"),
            "sheetNames": full.get("sheetNames") or [],
            "offset": off,
            "limit": lim,
            "totalItems": total,
            "hasMore": has_more,
            "truncated": has_more or bool(full.get("unverifiedItems")),
            "evidence": page,
            "warnings": full.get("warnings") or [],
            "unverifiedItems": (full.get("unverifiedItems") or [])[:30],
            "downgradeGuidance": full.get("downgradeGuidance") or "",
            "desktopHint": "手机端仅展示获准证据片段，如需完整跨文件核对或复杂表格定位请回电脑端。" if (has_more or full.get("unverifiedItems") or full.get("warnings")) else "",
        }
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        return self._strip_host_paths(out)

    def get_operation(self, token, rid, operation_id):
        """单次回执查询：网络中断或页面关闭重建后，先查服务端权威回执再决定是否重发。"""
        if not OP_ID.fullmatch(str(operation_id or "")):
            raise MobileError(400, "bad_operation", "请求标识无效")
        with self.store.lock:
            dev, _, caps = self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            row = self.store.conn.execute(
                "SELECT action,fingerprint,required_caps,receipt,created_at FROM mobile_operations "
                "WHERE device_id=? AND room_id=? AND operation_id=?",
                (dev["id"], rid, operation_id)).fetchone()
            if not row:
                return {"found": False, "cancelled": False, "operationId": operation_id}
            if row[0] == "__cancelled__":
                return {"found": False, "cancelled": True, "operationId": operation_id}
            req_caps = json.loads(row[2] or "[]")
            if any(c not in caps for c in req_caps):
                raise MobileError(403, "no_access", "设备已失去该操作对应的空间权限")
            return {
                "found": True,
                "cancelled": False,
                "operationId": operation_id,
                "action": row[0],
                "createdAt": row[4],
                "receipt": json.loads(row[3]),
            }

    def cancel_operation(self, token, rid, operation_id):
        """与 submit 共享同一数据库事务锁的原子放弃操作：已受理则返回原回执，未受理则写入作废墓碑拦截后续迟到提交。"""
        if not OP_ID.fullmatch(str(operation_id or "")):
            raise MobileError(400, "bad_operation", "请求标识无效")
        with self.store.lock:
            dev, _, caps = self._access_in_tx(token, rid, "write", active=True)
            conn = self.store.conn
            row = conn.execute(
                "SELECT action,fingerprint,required_caps,receipt,created_at FROM mobile_operations "
                "WHERE device_id=? AND room_id=? AND operation_id=?",
                (dev["id"], rid, operation_id)).fetchone()
            if row:
                if row[0] == "__cancelled__":
                    conn.commit()
                    return {"cancelled": True, "found": False, "operationId": operation_id}
                req_caps = json.loads(row[2] or "[]")
                if any(c not in caps for c in req_caps):
                    conn.commit()
                    raise MobileError(403, "no_access", "设备已失去该操作对应的空间权限")
                conn.commit()
                return {
                    "cancelled": False,
                    "found": True,
                    "operationId": operation_id,
                    "action": row[0],
                    "createdAt": row[4],
                    "receipt": json.loads(row[3]),
                }
            now = self._now_ms()
            tombstone = {"operationId": operation_id, "cancelled": True}
            conn.execute(
                "INSERT INTO mobile_operations(device_id,room_id,operation_id,action,fingerprint,"
                "requires_dispatch,required_caps,message_id,receipt,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (dev["id"], rid, operation_id, "__cancelled__", "__cancelled__",
                 0, "[]", None, json.dumps(tombstone, ensure_ascii=False), now),
            )
            self._audit_in_tx(dev["id"], rid, "operation_cancel", operation_id, "")
            conn.commit()
            return {"cancelled": True, "found": False, "operationId": operation_id}

    def list_operations(self, token, rid, limit=20):
        lim = max(1, min(int(limit or 20), 50))
        with self.store.lock:
            dev, _, caps = self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            rows = self.store.conn.execute(
                "SELECT operation_id,action,required_caps,receipt,created_at FROM mobile_operations "
                "WHERE device_id=? AND room_id=? AND action<>'__cancelled__' ORDER BY created_at DESC LIMIT ?",
                (dev["id"], rid, lim)).fetchall()
            out = []
            for op_id, action, req_j, rc_j, at in rows:
                req_caps = json.loads(req_j or "[]")
                if any(c not in caps for c in req_caps):
                    continue
                out.append({
                    "operationId": op_id, "action": action, "at": at,
                    "receipt": json.loads(rc_j),
                })
            return {"operations": out}

    def final_delivery_preview(self, token, rid, msg_id):
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        code, resp = self.store.dispatch.preview_final_delivery(rid, msg_id)
        if code != 200:
            raise MobileError(code, "preview_failed", resp.get("error", "无法获取终稿预览"))
        return resp

    def final_delivery_audit(self, token, rid):
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        code, resp = self.store.dispatch.list_final_delivery_audit(rid)
        if code != 200:
            raise MobileError(code, "audit_failed", resp.get("error", "无法获取终稿复核清单"))
        return resp

    # ==================== 桌面全功能手机操控扩展 ====================
    def workboard(self, token):
        """跨空间任务总览（严格按设备已授权且非私密空间过滤）。"""
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            self.store.conn.commit()
            allowed_rooms = {}
            for r in self.store.rooms():
                caps = self._effective_caps_in_tx(dev, r)
                if "view" in caps:
                    allowed_rooms[r["id"]] = (r, sorted(caps))
            usage_by_room = {
                row[0]: (int(row[1] or 0), int(row[2] or 0))
                for row in self.store.conn.execute(
                    "SELECT room_id, COUNT(*), COALESCE(SUM(est_tokens),0) FROM usage_log "
                    "WHERE status IN ('ok','pass','error','timeout') GROUP BY room_id"
                ).fetchall()
            }
        _, data = read_jobs(self.server, room="", limit=80, permitted=set(allowed_rooms),
                            roster=False, caps=set(), surface="mobile")
        with self.store.lock:
            dev_now = self._load_device_in_tx(token)
            room_map_now = {r["id"]: r for r in self.store.rooms()}
            allowed_now = {
                rid_k for rid_k in allowed_rooms
                if "view" in self._effective_caps_in_tx(dev_now, room_map_now.get(rid_k))
            }
            self.store.conn.commit()
        items = []
        for it in (data.get("items") or []):
            irid = it.get("roomId") or ""
            if irid not in allowed_now:
                continue
            items.append({
                "jobId": it.get("jobId"), "roomId": irid,
                "roomName": allowed_rooms[irid][0]["name"],
                "agentName": it.get("agentName"), "mode": it.get("mode"),
                "status": it.get("status"), "label": it.get("label"),
                "step": it.get("step", ""), "reason": it.get("reason", ""),
                "triggerSeq": it.get("triggerSeq", 0), "updatedAt": it.get("updatedAt", 0),
                "revision": it.get("revision", 0),
                "execution": it.get("execution"),
                "delivery": it.get("delivery"),
                "review": it.get("reviewSummary"),
                "blockers": it.get("blockers") or [],
                "artifactCount": it.get("artifactCount", 0),
                "todoCount": it.get("todoCount", 0),
            })
        rooms_out = []
        for rid, (r, caps) in allowed_rooms.items():
            if rid not in allowed_now:
                continue
            calls_r, tokens_r = usage_by_room.get(rid) or (0, 0)
            rooms_out.append({
                "id": rid, "name": r["name"], "groupName": r.get("groupName", ""),
                "status": r.get("status", ""), "paused": bool(r.get("paused")),
                "calls": calls_r, "tokens": tokens_r,
                "capabilities": caps,
            })
        return {
            "globalPaused": bool(self.store.global_paused()),
            "items": self._strip_host_paths(items),
            "rooms": self._strip_host_paths(rooms_out),
            "serverTime": self._now_ms(),
        }

    def set_global_pause(self, token, paused):
        """手机端全局总熔断开关，仅全空间控场授权可用。"""
        from agentchat_core import server_notify_refresh
        flag = bool(paused)
        with self.store.lock:
            dev = self._load_device_in_tx(token, active=True)
            dcaps = dev.get("defaultCaps") or frozenset()
            if dev["scopeMode"] != "all_spaces" or "control" not in dcaps:
                raise MobileError(403, "no_capability", "需要全空间默认控场权限才能操作全局开关")
            res = self.store.set_global_paused(flag)
            with self.store.conn:
                self._audit_in_tx(dev["id"], "", "global_pause", "global", f"paused={res}")
        if res:
            self.server.clear_room_progress()
            if getattr(self.server, "runner", None) is not None:
                self.server.runner.stop_async()
        with self.server.cond:
            self.server.cond.notify_all()
        server_notify_refresh(self.server, "")
        self.publish_event("update", force=True)
        return {"ok": True, "globalPaused": bool(res)}

    def create_space(self, token, data):
        """手机端新建协作空间（严禁指定任意本机系统目录，仅限全空间授权且具发言/控场权限）。"""
        from agentchat_core import server_notify_refresh
        name = field(data, "name", 80)
        group_name = field(data, "groupName", 40, required=False)
        topic = field(data, "topic", 300, required=False)
        mode = field(data, "mode", 40, required=False)
        with self.store.lock:
            dev = self._load_device_in_tx(token, active=True)
            dcaps = dev.get("defaultCaps") or frozenset()
            if dev.get("scopeMode") != "all_spaces" or not ({"write", "control"} & dcaps):
                raise MobileError(403, "no_capability", "需要「全空间自动同步」并授予发言/控场权限才能在手机新建空间")
            room = self.store.create_room(
                name, topic, "", mode=mode, group_name=group_name, mobile_private=False)
            with self.store.conn:
                self._bump_catalog_version_in_tx()
                self._audit_in_tx(dev["id"], room["id"], "room_create", room["id"], name[:60])
        server_notify_refresh(self.server, room["id"])
        self.publish_event("catalog_changed", room_id="", force=True)
        return {"ok": True, "room": {"id": room["id"], "name": room["name"], "groupName": room.get("groupName", "")}}

    def update_room_meta(self, token, rid, data):
        """手机端修改空间名称/分组/主题/协作模式/置顶/完成态/归档。"""
        from agentchat_core import server_notify_refresh
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "control", active=True)
            name = field(data, "name", 80) if "name" in data and data.get("name") is not None else None
            topic = field(data, "topic", 300, required=False) if "topic" in data and data.get("topic") is not None else None
            group_name = field(data, "groupName", 40, required=False) if "groupName" in data and data.get("groupName") is not None else None
            mode = field(data, "mode", 40, required=False) if "mode" in data and data.get("mode") is not None else None
            status = field(data, "status", 20, required=False) if "status" in data and data.get("status") is not None else None
            pinned = bool(data.get("pinned")) if "pinned" in data and data.get("pinned") is not None else None
            archived = bool(data.get("archived")) if "archived" in data and data.get("archived") is not None else None
            if name is not None and not name:
                raise MobileError(400, "bad_name", "空间名称不能为空")
            if any(x is not None for x in (name, topic, group_name, mode, status, pinned)):
                self.store.update_room(rid, name, topic, mode=mode, group_name=group_name, status=status, pinned=pinned)
            if archived is True:
                self.store.set_room_archived(rid, True)
            with self.store.conn:
                self._bump_catalog_version_in_tx()
                self._audit_in_tx(dev["id"], rid, "room_update", rid, f"archived={archived}")
        if archived is True:
            self.server.end_room_session(rid)
        if status == "ended":
            self.server.ended_rooms.add(rid)
        elif status is not None:
            self.server.ended_rooms.discard(rid)
        server_notify_refresh(self.server, rid)
        self.publish_event("catalog_changed", room_id=rid, force=True)
        return {"ok": True}

    def search_messages(self, token, rid, keyword):
        kw = str(keyword or "").strip()[:120]
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            rows = self.store.search_messages(rid, kw, 80) if kw else []
        return {"results": self._strip_host_paths(rows)}

    def export_markdown(self, token, rid):
        from agentchat_core import build_markdown
        with self.store.lock:
            dev, room, _ = self._access_in_tx(token, rid, "download", active=True)
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "export_md", rid, "")
            md = build_markdown(self.store, rid)
            safe_name = re.sub(r'[\\/:*?"<>|]+', "_", room["name"]).strip() or rid
        clean_md = self._strip_host_paths(md)
        fname = f"{safe_name}-{time.strftime('%Y%m%d-%H%M')}.md"
        return fname, clean_md.encode("utf-8")

    def global_workbench(self, token, *, owner="", urgency=""):
        """90-01 / 90-T2: 手机全局工作台——严格先按设备已授权且非私密空间过滤再计数与返回标题。"""
        from agentchat_scheduler import build_global_workbench
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            self.store.conn.commit()
            allowed_rids = [
                r["id"] for r in self.store.rooms()
                if "view" in self._effective_caps_in_tx(dev, r)
            ]
        wb = build_global_workbench(self.store, allowed_rooms=allowed_rids, owner=owner, urgency=urgency)
        return self._strip_host_paths(wb)

    def decision_cards(self, token, rid):
        """90-04: 手机端紧凑决策卡（仅授权空间）。"""
        from agentchat_scheduler import build_decision_cards
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
        cards = build_decision_cards(self.store, rid)
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
        return self._strip_host_paths({"cards": cards, "lastSyncedAt": self._now_ms()})

    def notifications(self, token, *, lock_screen=False):
        """90-05 / 90-T2 / 90-T3: 仅返回已授权空间去重合并后的通知，锁屏默认隐藏正文。"""
        from agentchat_scheduler import list_notifications
        with self.store.lock:
            dev = self._load_device_in_tx(token)
            self.store.conn.commit()
            allowed_rids = [
                r["id"] for r in self.store.rooms()
                if "view" in self._effective_caps_in_tx(dev, r)
            ]
        return self._strip_host_paths(list_notifications(self.store, allowed_rooms=allowed_rids, lock_screen=lock_screen))

    def verify_notification_open(self, token, body):
        """90-06: 点击通知跳转前重验电脑代次、设备状态、空间授权、事项修订与能力。"""
        rid = str(body.get("roomId") or "").strip()
        req_cap = str(body.get("requiredCap") or "view").strip()
        exp_epoch = str(body.get("epoch") or "").strip()
        exp_rev = body.get("revision")
        item_id = str(body.get("itemId") or "").strip()
        if exp_epoch and exp_epoch != self.epoch:
            raise MobileError(409, "host_epoch_changed", "电脑端会话已重启或重置，请先同步最新状态")
        with self.store.lock:
            dev, room, caps = self._access_in_tx(token, rid, req_cap)
            self.store.conn.commit()
            if item_id:
                drow = self.store.conn.execute(
                    "SELECT answer FROM task_decisions WHERE room_id=? AND id=?", (rid, item_id)
                ).fetchone()
                if drow and drow[0]:
                    raise MobileError(409, "already_resolved", "该待办事项已处理，无需重复操作")
        return {
            "ok": True, "roomId": rid, "roomName": room["name"],
            "deviceId": dev["id"], "capabilities": sorted(caps),
            "epoch": self.epoch, "revision": exp_rev,
        }

    def room_memory(self, token, rid, query=""):
        """80-02 / 80-T2: 手机端仅读取当前授权空间的有效记忆（撤权/禁用/过期/撤回来源一律不返回，剥离宿主机路径）。"""
        from agentchat_memory import list_memories
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
        entries = list_memories(self.store, rid, include_inactive=False, query=query)
        return self._strip_host_paths({"entries": entries})

    def room_quota(self, token, rid):
        """72-04: 手机端分项只读额度与用量视图（未知成本不填零，剥离宿主机路径）。"""
        from agentchat_remediation import get_cost_quota_breakdown
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
        return self._strip_host_paths(get_cost_quota_breakdown(self.store, self.server, rid))

    def room_guard(self, token, rid):
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            members = self.store.members(rid)
            usage = self.store.room_usage_summary(rid, members)
            cfgs = self.store.get_bridge_cfgs(rid)
            guards_by_aid = {m["id"]: self.store.get_agent_guard(rid, m["id"]) for m in members}
            global_paused = bool(self.store.global_paused())
        out_m = []
        for m in members:
            gd = guards_by_aid.get(m["id"]) or {}
            bs = self.server.bridge_stat(m["id"], rid)
            u_m = (usage.get("byAgent") or {}).get(m["id"]) or {}
            out_m.append({
                "id": m["id"], "name": m["name"], "role": m.get("role", ""),
                "mode": m["listenMode"],
                "muted": bool(gd.get("paused")),
                "calls": int(u_m.get("calls") or 0),
                "tokens": int(u_m.get("tokens") or 0),
                "reportedUsage": u_m.get("reportedUsage"),
                "lastMs": int(u_m.get("lastMs") or 0),
                "bridgeRunning": bool(bs.get("running")),
                "hasBridgeCfg": bool((cfgs.get(m["id"], {}).get("cmd") or "").strip()),
            })
        return {
            "globalPaused": global_paused,
            "totalCalls": int(usage.get("roomCalls") or 0),
            "totalTokens": int(usage.get("roomTokens") or 0),
            "reportedUsage": usage.get("reportedUsage"),
            "blockedCount": int(usage.get("roomBlocked") or 0),
            "departedCalls": usage["departedCalls"], "departedTokens": usage["departedTokens"],
            "members": out_m,
        }

    def member_bridge_action(self, token, rid, action, agent_id=""):
        """受控启停 A 模式托管成员值守：严格复用电脑端既有配置，严禁手机篡改 CLI 命令或提权。"""
        from agentchat_core import server_notify_refresh
        act = str(action or "").strip().lower()
        if act not in ("start", "stop", "restart", "start_all", "stop_all"):
            raise MobileError(400, "bad_action", "不支持的值守操作")
        if getattr(self.server, "runner", None) is None:
            raise MobileError(501, "no_runner", "当前桌面端未启用托管进程服务")
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "ops", active=True)
            members = {m["id"]: m for m in self.store.members(rid)}
            single = act in ("start", "stop", "restart")
            if single and agent_id not in members:
                raise MobileError(404, "no_member", "成员不存在于当前空间")
            if act in ("start","restart"):
                if members[agent_id].get("listenMode")!="headless_cli":
                    raise MobileError(409,"wrong_mode","仅可启动本空间已配置的 A 模式成员")
                cfg = self.store.get_bridge_cfgs().get(rid+":"+agent_id) or {}
                if not (cfg.get("cmd") or "").strip():
                    raise MobileError(400,"no_bridge_cfg","请先在电脑端为本空间配置启动命令")
                guard = self.store.check_guard(rid,agent_id)
                if not guard["allowed"]:
                    raise MobileError(409,"member_paused",guard["reason"])
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "bridge_" + act, agent_id or rid, "")
        runner = self.server.runner
        if act in ("stop","stop_all"):
            self.store.disable_bridge_wake(rid, agent_id if single else None)
            if single:
                result = {"ok":True,"stopped":int(bool(runner.stop(agent_id,room_id=rid)))}
            else:
                result = {"ok":True,"stopped":runner.stop_all(room_id=rid)}
        else:
            if act=="restart":
                runner.stop(agent_id,room_id=rid)
            result = self.server.start_configured_bridges(rid,agent_id if single else "")
            if single and not (result["started"] or result["running"]):
                reason = result["skipped"][0]["reason"] if result["skipped"] else "成员配置已变，请刷新后再试"
                raise MobileError(409,"not_started",reason)
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return result

    def member_bridge_log(self, token, rid, agent_id):
        with self.store.lock:
            self._access_in_tx(token, rid, "ops")
            self.store.conn.commit()
            if not any(m["id"] == agent_id for m in self.store.members(rid)):
                raise MobileError(404, "no_member", "成员不存在于当前空间")
            if self.store.collaboration.sealed_member(rid, agent_id):
                return {"log": "", "sealed": True, "notice": "独立核对交齐前隔离成员实时日志"}
        if getattr(self.server, "runner", None) is None:
            return {"log": ""}
        raw = self.server.runner.tail(agent_id, 6000, room_id=rid) or ""
        return {"log": self._strip_host_paths(raw)}

    def member_guard(self, token, rid, agent_id, paused):
        from agentchat_core import server_notify_refresh
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "control", active=True)
            if not any(m["id"] == agent_id for m in self.store.members(rid)):
                raise MobileError(404, "no_member", "成员不存在于当前空间")
            g = self.store.set_agent_guard(rid, agent_id, paused=bool(paused))
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "member_guard", agent_id, f"paused={bool(paused)}")
        if g.get("paused") and getattr(self.server, "runner", None) is not None:
            self.server.runner.stop_async(agent_id=agent_id, room_id=rid)
        with self.server.cond:
            self.server.cond.notify_all()
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return {"ok": True, "muted": bool(g.get("paused"))}

    def message_thought(self, token, rid, msg_id):
        with self.store.lock:
            self._access_in_tx(token, rid, "view")
            self.store.conn.commit()
            row = self.store.conn.execute(
                "SELECT seq,author_name,COALESCE(thought,'') FROM messages WHERE room_id=? AND msg_id=?",
                (rid, msg_id),
            ).fetchone()
            if not row:
                raise MobileError(404, "no_message", "消息不存在")
        return {"seq": int(row[0]), "authorName": row[1] or "", "thought": self._strip_host_paths(_format_thought(row[2] or ""))}

    def message_pin(self, token, rid, msg_id):
        from agentchat_core import server_notify_refresh
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "write", active=True)
            res = self.store.toggle_pin(rid, msg_id)
            if res is None:
                raise MobileError(404, "no_message", "消息不存在")
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "msg_pin", msg_id, f"pinned={bool(res)}")
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return {"ok": True, "pinned": bool(res)}

    def message_recall(self, token, rid, msg_id):
        from agentchat_core import server_notify_refresh
        with self.store.lock:
            dev, _, caps = self._access_in_tx(token, rid, "write", active=True)
            row = self.store.conn.execute(
                "SELECT author_type FROM messages WHERE room_id=? AND msg_id=?", (rid, msg_id)
            ).fetchone()
            if not row:
                raise MobileError(404, "no_message", "消息不存在")
            if row[0] != "human" and "control" not in caps:
                raise MobileError(403, "no_capability", "撤回 Agent 消息需要「控场」权限")
            try:
                res = self.store.delete_message(rid, msg_id)
            except CollaborationError as exc:
                raise MobileError(exc.status, "recall_blocked", str(exc)) from exc
            if res is None:
                raise MobileError(404, "no_message", "消息不存在")
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "msg_recall", msg_id, "")
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return {"ok": True}

    def task_action(self, token, rid, task_id, action):
        from agentchat_core import server_notify_refresh
        tid = int(task_id or 0)
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "write", active=True)
            t = self.store.task_by_id(tid)
            if not t or t.get("roomId") != rid:
                raise MobileError(404, "no_task", "任务不存在于当前空间")
            if action == "toggle":
                updated = self.store.toggle_task(tid)
                self.store.add_system_message(rid, f"📋 任务 #{tid} 已{'完成' if updated['done'] else '重新打开'}")
            elif action == "delete":
                self.store.delete_task(tid)
                updated = None
            else:
                raise MobileError(400, "bad_action", "不支持的任务操作")
            with self.store.conn:
                self._audit_in_tx(dev["id"], rid, "task_" + action, str(tid), "")
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return {"ok": True, "task": updated}

    def register_workspace_artifact(self, token, rid, data):
        """将空间映射目录内已验证的工作区原件一键登记为正式留存版本。"""
        from agentchat_core import server_notify_refresh
        did = field(data, "dirId", 64)
        rel_p = field(data, "path", 400)
        if not did or not rel_p:
            raise MobileError(400, "bad_path", "缺少映射目录或相对路径")
        expected = field(data, "expectedSha256", 64, required=False).lower()
        request_id = field(data, "registrationId", 100, required=False)
        if request_id and (not OP_ID.fullmatch(request_id) or not expected):
            raise MobileError(400, "invalid_registration", "请重新核对原件并发起登记")
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, "write")
        scoped = sha256(f"phone/{dev['id']}/{request_id}".encode()).hexdigest() if request_id else ""

        def audit_registered(vid):
            self._access_in_tx(token, rid, "write", active=True)
            self._audit_in_tx(dev["id"], rid, "artifact_register", rel_p[:120], vid)

        # Older phones may omit both fields. New phones bind the exact bytes and one operation.
        res = self.store.artifacts.register(
            rid, {"dirId": did, "path": rel_p, "expectedSha256": expected, "registrationId": scoped},
            origin="human",
            job=field(data, "jobId", 64, required=False),
            message=field(data, "messageId", 64, required=False),
            check_access=lambda: self._access_in_tx(token, rid, "write"),
            on_registered=audit_registered,
        )
        server_notify_refresh(self.server, rid)
        self.publish_event("update", room_id=rid, force=True)
        return {"ok": True, **self._strip_host_paths(res)}

    def submit(self, token, rid, action, data, target_id=""):
        """统一受保护写入口：先算实际动作与所需权限 -> 单事务落库业务+回执+审计 -> 通知两端刷新。"""
        from agentchat_core import HUMAN_ID, SYSTEM_ID, parse_mentions_detailed, server_notify_refresh
        import agentchat_delivery as delivery
        import agentchat_tasks as tasks

        operation = field(data, "operationId", 100)
        if not OP_ID.fullmatch(operation):
            raise MobileError(400, "bad_operation", "请求标识无效")

        # 构造覆盖全部参数、设置、版本与策略的严格幂等指纹
        fp_obj = {"action": action, "rid": rid, "targetId": str(target_id or "")}
        if action == "messages":
            expected = number(data.get("round"))
            if expected is None:
                raise MobileError(400, "bad_version", "请刷新空间状态后再发送")
            text = field(data, "text", 20000)
            reply = field(data, "replyTo", 100, required=False)
            raw_prefs = data.get("preferences") or {}
            try:
                prefs = delivery.validate(raw_prefs) if raw_prefs else {}
            except ValueError as exc:
                raise MobileError(400, "bad_preferences", str(exc)) from exc
            fp_obj.update(round=expected, text=text, replyTo=reply, preferences=prefs)
            if "handoffVersion" in data:
                fp_obj["handoffVersion"] = data["handoffVersion"]
        elif action in ("pause", "resume", "reopen"):
            expected = number(data.get("controlVersion"))
            if expected is None:
                raise MobileError(400, "bad_version", "请刷新空间状态后再操作")
            fp_obj.update(controlVersion=expected)
        elif action == "discussion":
            expected = number(data.get("controlVersion"))
            mode_act = field(data, "mode", 32)
            if expected is None or mode_act not in ("exit_and_start", "reenter"):
                raise MobileError(400, "bad_input", "请提供有效的阶段切换参数")
            fp_obj.update(controlVersion=expected, mode=mode_act, notifyLead=bool(data.get("notifyLead", True)))
        elif action == "supplement":
            msg_id = field(data, "msgId", 100)
            agent_ids = data.get("agentIds")
            if not isinstance(agent_ids, list) or not agent_ids:
                raise MobileError(400, "bad_input", "请选择要补派的目标成员")
            clean_aids = sorted(dict.fromkeys(str(x or "").strip() for x in agent_ids if str(x or "").strip()))
            fp_obj.update(msgId=msg_id, agentIds=clean_aids)
        elif action == "decision":
            job_id = field(data, "jobId", 100)
            choice = field(data, "choice", 200)
            fp_obj.update(jobId=job_id, decisionId=target_id, choice=choice)
            pack_hash = field(data, "packHash", 80, required=False)
            if pack_hash:
                fp_obj.update(packHash=pack_hash, manual=data.get("manual") is True)
        elif action == "artifact_decide":
            version_id = field(data, "versionId", 100)
            note_txt = field(data, "text", 4000, required=False)
            supersedes = field(data, "supersedes", 100, required=False)
            dec_kind = field(data, "decisionKind", 24, required=True)
            if dec_kind not in ("approve", "comment", "return"):
                raise MobileError(400, "bad_input", "请明确选择核稿结论类型（approve / comment / return）")
            exp_sha = field(data, "expectedSha256", 80, required=(dec_kind == "approve")).lower()
            ack = data.get("acknowledgment")
            fp_obj.update(versionId=version_id, decisionKind=dec_kind, expectedSha256=exp_sha,
                          text=note_txt, supersedes=supersedes, ack=ack)
        elif action == "task":
            task_act = field(data, "taskAction", 24)
            if task_act not in ("add", "toggle"):
                raise MobileError(400, "bad_input", "无效的任务操作")
            task_text = field(data, "text", 4000, required=(task_act == "add"))
            task_id_v = number(data.get("taskId"), 0)
            task_done = bool(data.get("done", False))
            task_dispatch = data.get("dispatch") is True
            task_assignee = field(data, "assignee", 80, required=False)
            task_team = data.get("team") is True
            task_round = number(data.get("taskRound"))
            task_roster = data.get("taskRoster")
            if task_roster is not None:
                if not isinstance(task_roster, list) or any(
                    not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) for v in row)
                    for row in task_roster
                ):
                    raise MobileError(400, "bad_input", "任务成员快照无效")
                fp_obj["taskRoster"] = task_roster
            if task_round is not None:
                fp_obj["taskRound"] = task_round
            if task_team:
                fp_obj["team"] = True
            fp_obj.update(taskAction=task_act, text=task_text, taskId=task_id_v,
                          done=task_done, dispatch=task_dispatch, assignee=task_assignee)
        elif action == "final_confirm":
            msg_id = field(data, "msgId", 100)
            policy = field(data, "remainingPolicy", 32, required=False) or "keep_running"
            if policy not in ("keep_running", "cancel_pending"):
                raise MobileError(400, "bad_input", "无效的剩余任务处理策略")
            pver = field(data, "expectedPreviewVersion", 64)
            fp_obj.update(msgId=msg_id, remainingPolicy=policy, expectedPreviewVersion=pver)
        elif action == "final_restore":
            jids = data.get("jobIds")
            if not isinstance(jids, list) or not jids:
                raise MobileError(400, "bad_input", "请选择要恢复的已取消任务")
            clean_jids = sorted(dict.fromkeys(str(x or "").strip() for x in jids if str(x or "").strip()))
            fp_obj.update(jobIds=clean_jids, unlockRoom=bool(data.get("unlockRoom", True)))
        elif action == "review_feedback":
            stamp = field(data, "stamp", 64)
            note = field(data, "note", 400)
            if not re.fullmatch(r"[0-9a-f]{64}", stamp):
                raise MobileError(400, "bad_input", "请先刷新材料变化清单")
            fp_obj.update(stamp=stamp, note=note)
        elif action == "provider_resume":
            att_id = field(data,"attemptId",100)
            queue_stamp = field(data,"queueStamp",80)
            if data.get("confirmed") is not True or not re.fullmatch(r"[0-9a-f]{64}",queue_stamp):
                raise MobileError(400,"bad_confirmation","请先核对本次接入和待办，再确认恢复。")
            fp_obj.update(attemptId=att_id,queueStamp=queue_stamp,confirmed=True)
        elif action == "job_resolve":
            att_id = field(data, "attemptId", 100)
            res_act = field(data, "action", 32)
            mver = number(data.get("memberConfigVer"))
            if res_act not in ("human_confirmed", "cancel", "redispatch") or mver is None:
                raise MobileError(400, "bad_input", "任务核实参数无效")
            fp_obj.update(jobId=target_id, attemptId=att_id, resolveAction=res_act, memberConfigVer=mver)
        elif action == "job_submit_body":
            att_id = field(data, "attemptId", 100)
            mver = number(data.get("memberConfigVer"))
            body_txt = field(data, "text", 20000)
            if mver is None:
                raise MobileError(400, "bad_version", "缺少成员配置版本")
            fp_obj.update(jobId=target_id, attemptId=att_id, memberConfigVer=mver, text=body_txt)
        elif action == "review":
            job_id = field(data, "jobId", 100)
            rev_act = field(data, "decision", 32, required=False) or field(data, "reviewAction", 32)
            note_txt = field(data, "note", 2000, required=False)
            fp_obj.update(jobId=job_id, decision=rev_act, note=note_txt,
                          revision=data.get("revision"), version=data.get("version"))
        else:
            raise MobileError(404, "not_found", "未知的移动端操作")

        fingerprint = digest(json.dumps(fp_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

        # 外部协调调用（如 decision / job_resolve / job_submit_body / artifact_decide）的权限预检与幂等处理
        targets = {}
        message_id = None
        notify_needed = False
        pause_version = 0

        with self.store.lock:
            base_cap = "view"
            dev, room, caps = self._access_in_tx(token, rid, base_cap)
            conn = self.store.conn
            old = conn.execute(
                "SELECT action,fingerprint,required_caps,receipt FROM mobile_operations "
                "WHERE device_id=? AND room_id=? AND operation_id=?",
                (dev["id"], rid, operation)).fetchone()
            if old:
                if old[0] == "__cancelled__":
                    raise MobileError(409, "operation_cancelled", "该旧单已由手机端放弃取消，迟到提交已被拦截，未重复派单")
                if old[1] != fingerprint:
                    raise MobileError(409, "operation_conflict", "同一请求标识已用于其他内容")
                old_caps = json.loads(old[2] or "[]")
                if any(c not in caps for c in old_caps):
                    raise MobileError(403, "no_access", "设备已失去此次操作的相应权限")
                return json.loads(old[3])

            req_caps = []
            needs_dispatch = False
            result = {}
            try:
                if action == "messages":
                    info = self.store.dispatch.room_round_info(rid)
                    if expected != info["roundId"]:
                        raise MobileError(409, "stale_round", "空间已进入新一轮，请刷新后确认草稿")
                    if room["paused"] or self.store.global_paused():
                        raise MobileError(409, "paused", "空间或全局已暂停，请恢复后再发言")
                    if room["status"] == "ended" or info["finalDeliverySeq"]:
                        raise MobileError(409, "closed_round", "本轮已结束或终稿已锁定，请先重开新一轮")
                    if reply and not conn.execute(
                            "SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, reply)).fetchone():
                        raise MobileError(409, "missing_reply", "回复目标已失效，请刷新消息")
                    members_cur = self.store.members(rid)
                    in_disc = self.store.collaboration.discussing(rid)
                    parsed = parse_mentions_detailed(text, members_cur)
                    mentions = self.store.dispatch.authored_targets_in_tx(rid, parsed)
                    effects = self.store.dispatch.preview_message_effects_in_tx(
                        rid, "human", HUMAN_ID, mentions, simulated=False)
                    needs_dispatch = bool(effects["willInvoke"])
                    has_model_or_effort = bool(prefs.get("model") or prefs.get("effort"))
                    if has_model_or_effort:
                        req_caps = ["write", "dispatch", "control"]
                    elif needs_dispatch or prefs:
                        req_caps = ["write", "dispatch"]
                    else:
                        req_caps = ["write"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    compose.check_submission(self.store, rid, data, parsed, members_cur)
                    compose.check_evidence(self.store, rid, prefs.get("evidenceRefs"), parsed, members_cur)
                    if prefs.get("model"):
                        approved_models = self._approved_models_for_targets_in_tx(rid, effects.get("targets") or mentions)
                        if str(prefs["model"]).strip() not in approved_models:
                            raise MobileError(
                                403, "model_not_approved",
                                "手机端仅允许选用电脑端已探测并批准的模型，禁止任意指定未核准模型",
                                extra={"approvedModels": sorted(approved_models)},
                            )
                    if "handoffVersion" in data:
                        compose.consume_in_tx(self.store, rid, data["handoffVersion"])
                    msg = self.store._insert_message_in_tx(
                        rid, "human", HUMAN_ID, "我", text,
                        reply_to=reply or None, mentions=parsed["ids"], dispatch_targets=mentions)
                    message_id = msg["id"]
                    job_ids = [row[0] for row in conn.execute(
                        "SELECT job_id FROM dispatch_jobs WHERE room_id=? AND trigger_msg_id=? ORDER BY job_id",
                        (rid, message_id))]
                    if prefs:
                        for jid in job_ids:
                            j_aid = conn.execute("SELECT agent_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()
                            delivery.save(conn, rid, jid, prefs)
                            if j_aid:
                                delivery.snapshot_queued(self.store, rid, j_aid[0], jid, override=prefs)
                    delivery.authored_receipt_in_tx(self.store, rid, msg, members_cur, parsed)
                    result = {
                        "messageId": message_id, "seq": msg["seq"], "jobIds": job_ids,
                        "round": expected, "discussing": in_disc,
                        "unmatched": parsed["unmatched"],
                    }
                    self._audit_in_tx(dev["id"], rid, "message", message_id, f"jobs={len(job_ids)}")
                    notify_needed = True

                elif action in ("pause", "resume"):
                    req_caps = ["control"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    control, _, _ = self._versions_in_tx(rid)
                    if expected != control:
                        raise MobileError(409, "stale_control", "空间状态已改变，请刷新后再操作")
                    pause = (action == "pause")
                    if bool(room["paused"]) != pause:
                        if pause and self.server.runner:
                            targets = self.server.runner.capture_stop_targets(rid)
                        self.store._set_room_paused_in_tx(rid, pause)
                        msg = self.store._insert_message_in_tx(
                            rid, "system", SYSTEM_ID, "系统",
                            "已通过手机暂停当前空间" if pause else "已通过手机恢复当前空间",
                            create_jobs=False)
                        message_id = msg["id"]
                    new_ctrl = self._versions_in_tx(rid)[0]
                    result = {"paused": pause, "controlVersion": new_ctrl}
                    self._audit_in_tx(dev["id"], rid, action, message_id or rid, "")
                    notify_needed = True

                elif action == "reopen":
                    req_caps = ["control"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    control, _, _ = self._versions_in_tx(rid)
                    if expected != control:
                        raise MobileError(409, "stale_control", "空间状态已改变，请刷新后再操作")
                    rm_r = conn.execute("SELECT COALESCE(round_id,1) FROM rooms WHERE id=?", (rid,)).fetchone()
                    new_round = int(rm_r[0] or 1) + 1
                    conn.execute(
                        "UPDATE rooms SET round_id=?, final_delivery_seq=0, final_delivery_by='', status='' WHERE id=?",
                        (new_round, rid))
                    msg = self.store._insert_message_in_tx(
                        rid, "system", SYSTEM_ID, "系统", "已通过手机开启新一轮协作", create_jobs=False)
                    message_id = msg["id"]
                    result = {"round": new_round, "controlVersion": self._versions_in_tx(rid)[0]}
                    self._audit_in_tx(dev["id"], rid, "reopen", rid, f"round={new_round}")
                    notify_needed = True

                elif action == "discussion":
                    notify_lead = bool(data.get("notifyLead", True))
                    req_caps = ["control", "dispatch"] if (mode_act == "exit_and_start" and notify_lead) else ["control"]
                    needs_dispatch = bool(mode_act == "exit_and_start" and notify_lead)
                    self._access_in_tx(token, rid, req_caps, active=True)
                    control, _, _ = self._versions_in_tx(rid)
                    if expected != control:
                        raise MobileError(409, "stale_control", "空间状态已改变，请刷新后再操作")
                    conn.execute("INSERT OR IGNORE INTO room_collaboration(room_id) VALUES(?)", (rid,))
                    crow = self.store.collaboration._row(rid)
                    if mode_act == "exit_and_start":
                        res_c = self.store.collaboration._exit_discussion(rid, crow, {"kickoff": notify_lead})
                        kmsg = res_c.get("message")
                        message_id = kmsg["id"] if isinstance(kmsg, dict) else None
                        job_ids = [row[0] for row in conn.execute(
                            "SELECT job_id FROM dispatch_jobs WHERE room_id=? AND trigger_msg_id=?",
                            (rid, message_id))] if message_id else []
                        result = {"stage": "free", "jobIds": job_ids, "controlVersion": self._versions_in_tx(rid)[0]}
                    else:
                        if not crow[1]:
                            lead_id = self.store.dispatch.default_lead_in_tx(rid)
                            if lead_id:
                                conn.execute("UPDATE room_collaboration SET lead_id=? WHERE room_id=?", (lead_id, rid))
                                conn.execute(
                                    "UPDATE room_members SET is_lead=CASE WHEN agent_id=? THEN 1 ELSE 0 END WHERE room_id=?",
                                    (lead_id, rid))
                                crow = self.store.collaboration._row(rid)
                        res_c = self.store.collaboration._begin(rid, crow, {})
                        result = {"stage": "discussion", "leadId": res_c.get("leadId", ""), "controlVersion": self._versions_in_tx(rid)[0]}
                    self._audit_in_tx(dev["id"], rid, "discussion_" + mode_act, rid, "")
                    notify_needed = True

                elif action == "supplement":
                    req_caps = ["write", "dispatch"]
                    needs_dispatch = True
                    self._access_in_tx(token, rid, req_caps, active=True)
                    code, resp = delivery.supplement_dispatch_in_tx(self.store, conn, rid, msg_id, clean_aids)
                    if code != 200:
                        raise MobileError(code, "supplement_failed", resp.get("error", "补派失败"))
                    result = resp
                    self._audit_in_tx(dev["id"], rid, "supplement", msg_id, f"created={len(resp.get('created', []))}")
                    notify_needed = True

                elif action == "final_confirm":
                    req_caps = ["write", "decide", "control"] if policy == "cancel_pending" else ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    code, resp = self.store.dispatch.confirm_final_delivery_in_tx(
                        conn, rid, msg_id, actor_id="mobile:" + dev["id"], actor_name="我（手机）",
                        remaining_policy=policy, expected_preview_version=pver, trigger_source="mobile_confirm")
                    if code != 200:
                        raise MobileError(code, resp.get("code", "final_confirm_failed"),
                                          resp.get("error", "终稿确认失败"), extra=resp)
                    result = resp
                    self._audit_in_tx(dev["id"], rid, "final_confirm", msg_id, f"policy={policy}")
                    notify_needed = True

                elif action == "final_restore":
                    req_caps = ["control", "dispatch"]
                    needs_dispatch = True
                    self._access_in_tx(token, rid, req_caps, active=True)
                    code, resp = self.store.dispatch.restore_final_locked_jobs_in_tx(
                        conn, rid, clean_jids, unlock_room=bool(data.get("unlockRoom", True)))
                    if code != 200:
                        raise MobileError(code, "restore_failed", resp.get("error", "恢复失败"), extra=resp)
                    result = resp
                    self._audit_in_tx(dev["id"], rid, "final_restore", ",".join(clean_jids[:4]), "")
                    notify_needed = True

                elif action == "decision":
                    req_caps = ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    conn.execute("INSERT OR IGNORE INTO room_collaboration(room_id) VALUES(?)", (rid,))
                    if pack_hash:
                        check = self.store.collaboration.check_decision(job_id, target_id)
                        if not check or check.get("roomId") != rid or (check.get("excerptPack") or {}).get("packHash") != pack_hash:
                            raise MobileError(409, "stale_evidence", "依据版本与本次核对不符，请刷新拍板卡")
                    res_d = self.store.collaboration._decide(
                        rid, self.store.collaboration._row(rid),
                        {"jobId": job_id, "decisionId": target_id, "choice": choice, "manual": bool(data.get("manual"))})
                    message_id = res_d.get("messageId")
                    downstream_ids = list(res_d.get("jobIds") or [])
                    ds_started = False
                    if downstream_ids:
                        ds_row = conn.execute(
                            "SELECT 1 FROM dispatch_jobs j "
                            "LEFT JOIN dispatch_attempts a ON a.job_id=j.job_id AND a.status='started' AND COALESCE(a.started_at,0)>0 "
                            "WHERE j.job_id IN (SELECT value FROM json_each(?)) "
                            "AND (j.status='completed' OR (j.status='active' AND a.attempt_id IS NOT NULL)) LIMIT 1",
                            (json.dumps(downstream_ids),),
                        ).fetchone()
                        ds_started = bool(ds_row)
                    result = {
                        **res_d,
                        "jobId": job_id,
                        "decisionId": target_id,
                        "decisionReceived": True,
                        "downstreamQueued": bool(downstream_ids),
                        "downstreamStarted": ds_started,
                        "downstreamJobIds": downstream_ids,
                    }
                    self._audit_in_tx(dev["id"], rid, "decision", target_id, choice[:80])
                    notify_needed = True

                elif action == "review":
                    req_caps = ["write", "decide", "control"] if rev_act == "stop" else ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    conn.execute("INSERT OR IGNORE INTO room_collaboration(room_id) VALUES(?)", (rid,))
                    flow = self.store.collaboration.review_for(job_id)
                    rev_body = {
                        "jobId": job_id,
                        "decision": rev_act,
                        "note": note_txt,
                        "revision": data.get("revision", flow["revision"] if flow else None),
                        "version": data.get("version", flow["version"] if flow else None),
                    }
                    for opt_k in ("budget", "maxRounds", "checks"):
                        if opt_k in data:
                            rev_body[opt_k] = data[opt_k]
                    res_r = self.store.collaboration._review_action(rid, self.store.collaboration._row(rid), rev_body)
                    message_id = res_r.get("messageId")
                    result = res_r
                    self._audit_in_tx(dev["id"], rid, "review_" + rev_act, job_id, note_txt[:80])
                    notify_needed = True

                elif action == "task":
                    if task_act == "add":
                        req_caps = ["write", "dispatch"] if task_dispatch else ["write"]
                        needs_dispatch = task_dispatch
                        self._access_in_tx(token, rid, req_caps, active=True)
                        tid_new, msg, job_ids = tasks.apply_in_tx(
                            self.store, rid, task_text, "mobile", task_dispatch, task_assignee,
                            task_team, task_roster, task_round)
                        if msg:
                            message_id = msg["id"]
                        result = {"taskId": tid_new, "jobIds": job_ids}
                        self._audit_in_tx(dev["id"], rid, "task_add", str(tid_new), f"dispatch={task_dispatch}")
                    else:
                        req_caps = ["write"]
                        self._access_in_tx(token, rid, req_caps, active=True)
                        trow = conn.execute("SELECT id FROM tasks WHERE room_id=? AND id=?", (rid, task_id_v)).fetchone()
                        if not trow:
                            raise MobileError(404, "task_not_found", "任务不存在")
                        conn.execute(
                            "UPDATE tasks SET done=?, done_at=?, status=? WHERE room_id=? AND id=?",
                            (1 if task_done else 0, self._now_ms() if task_done else 0,
                             "done" if task_done else "todo", rid, task_id_v),
                        )
                        result = {"taskId": task_id_v, "done": task_done}
                        self._audit_in_tx(dev["id"], rid, "task_toggle", str(task_id_v), str(task_done))
                    notify_needed = True

                elif action == "artifact_decide":
                    # 审计 §四.2：权限、摘要、完整区间覆盖、消息、成果决定、回执与审计全在单一事务内原子提交！
                    req_caps = ["write"] if dec_kind == "comment" else ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    v_info = self.store.artifacts._version(rid, version_id)
                    v_path = self.store.artifacts.file(rid, version_id)
                    v_sha = str(v_info[3] or "").lower()
                    v_suf = str(v_info[4] or v_path.suffix).lower()
                    if dec_kind == "approve" and not exp_sha:
                        raise MobileError(400, "missing_sha256", "正式批准必须提交明确的版本 SHA-256 摘要")
                    if exp_sha and exp_sha != v_sha:
                        raise MobileError(409, "sha_mismatch", "成果版本摘要已变更或不匹配，请刷新后重新核对")
                    if dec_kind == "approve":
                        if v_suf not in (".txt", ".md", ".csv", ".json", ".py", ".log", ".docx", ".xlsx"):
                            raise MobileError(
                                409, "incomplete_preview",
                                "当前格式无法在手机端核实完整阅读，仅开放「留意见 / 退回修改」；正式整份批准请在电脑端核验原件后完成。",
                            )
                        rrow = conn.execute(
                            "SELECT sha256, complete, updated_at FROM mobile_preview_reads WHERE device_id=? AND version_id=?",
                            (dev["id"], version_id),
                        ).fetchone()
                        if not rrow or str(rrow[0] or "").lower() != v_sha or int(rrow[1] or 0) != 1:
                            raise MobileError(
                                409, "incomplete_preview",
                                "尚未连续完整核对所选版本的全部页面/工作表（跳过中间段落或表格存在未覆盖区均不可获批）；请完整翻阅后再批，或改选「留意见/退回」。",
                            )
                        # 同设备先留意见/退回后补齐完整阅读再批准时，自动衔接替代本设备先前非批准记录，仍严守单条有效决定
                        if not supersedes:
                            prev_d = conn.execute(
                                "SELECT d.id, d.created_at, COALESCE(wc.check_json,'') "
                                "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
                                "WHERE d.room_id=? AND d.version_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
                                "ORDER BY d.created_at DESC, d.rowid DESC LIMIT 1",
                                (rid, version_id),
                            ).fetchone()
                            if prev_d and int(rrow[2] or 0) >= int(prev_d[1] or 0):
                                from agentchat_artifacts import decision_kind_from_check
                                p_kind = decision_kind_from_check(prev_d[2])
                                same_dev = conn.execute(
                                    "SELECT 1 FROM mobile_operations WHERE device_id=? AND room_id=? "
                                    "AND action='artifact_decide' AND receipt LIKE ?",
                                    (dev["id"], rid, f"%{prev_d[0]}%"),
                                ).fetchone()
                                if p_kind in ("return", "comment") and same_dev:
                                    supersedes = prev_d[0]
                    check = self.store.artifacts.working_status(rid, version_id)
                    if check["state"] in ("changed", "unreadable") and ack != check:
                        raise MobileError(
                            409, "working_changed",
                            check["label"] + "。如仅确认留存版，请明确确认后提交",
                            extra={"working": check},
                        )
                    if dec_kind == "return":
                        if not note_txt:
                            raise MobileError(400, "bad_input", "退回修改请填写具体修改意见")
                        confirm_text = f"【手机退回】{v_info[2]}（{v_sha[:12]}）：{note_txt}"
                    elif dec_kind == "comment":
                        if not note_txt:
                            raise MobileError(400, "bad_input", "请填写核稿意见")
                        confirm_text = f"【手机意见】{v_info[2]}（{v_sha[:12]}）：{note_txt}"
                    else:
                        confirm_text = note_txt or f"【手机批准】确认留存版本 {v_info[2]}（SHA-256 {v_sha[:12]}）"
                    c_msg = self.store._insert_message_in_tx(
                        rid, "human", HUMAN_ID, "我", confirm_text, create_jobs=False)
                    res_obj = self.store.artifacts.decide_in_tx(
                        rid, version_id, c_msg["id"], confirm_text, supersedes, ack,
                        decision_kind=dec_kind, expected_sha256=exp_sha)
                    message_id = c_msg["id"]
                    result = {**res_obj, "messageId": c_msg["id"], "decisionKind": dec_kind, "sha256": v_sha}
                    self._audit_in_tx(dev["id"], rid, "artifact_" + dec_kind, version_id, v_sha[:16])
                    notify_needed = True

                elif action == "review_feedback":
                    from agentchat_mobile_review import add_feedback_in_tx
                    req_caps = ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    result = add_feedback_in_tx(self.store, rid, target_id, stamp, note, self._now_ms())
                    self._audit_in_tx(dev["id"], rid, action, target_id, "feedback=%d" % result["feedbackSeq"])
                    notify_needed = True

                elif action == "provider_resume":
                    # No new jobs, no double charging. Resume, audit and the
                    # operation receipt must commit or roll back together.
                    import agentchat_provider as provider
                    req_caps = ["write","dispatch","control","ops"]
                    self._access_in_tx(token,rid,req_caps,active=True)
                    hold = next((h for h in provider.holds(conn,rid,self._now_ms())
                                 if h["jobId"]==target_id and h["attemptId"]==att_id), None)
                    if not hold:
                        raise MobileError(409,"stale_hold","接入提醒已更新或已解除，请重新核对。")
                    self._check_remote_guard_in_tx(1,preview=True)
                    code, result = provider.resume_in_tx(
                        conn,rid,hold["agentId"],att_id,self._now_ms(),queue_stamp)
                    if code!=200:
                        raise MobileError(code,"stale_queue",result["error"])
                    result.update(jobId=target_id, queued=hold["queued"], originalReplayed=False)
                    self._audit_in_tx(dev["id"],rid,action,target_id,"queued=%d" % hold["queued"])
                    notify_needed = True

                elif action in ("job_resolve", "job_submit_body"):
                    # 复用现有带内部提交的派单方法：先校验权限与前置状态，随后落回执
                    if action == "job_resolve" and res_act == "redispatch":
                        req_caps = ["write", "decide", "dispatch"]
                        needs_dispatch = True
                    else:
                        req_caps = ["write", "decide"]
                    self._access_in_tx(token, rid, req_caps, active=True)
                    if needs_dispatch:
                        code, result = self.store.dispatch.resolve_unknown_job(
                            rid, target_id, att_id, mver, res_act, defer_redispatch=True)
                        if code != 200:
                            raise MobileError(code, "resolve_failed", result.get("error", "任务核实失败"))
                        self._audit_in_tx(dev["id"], rid, action, target_id, "")
                        notify_needed = True
                    else:
                        result = None  # 核实已发送、取消、补交仍走原流程

                if result is not None:
                    # Charge only the actual new/reopened direct jobs. No charge for
                    # replay, duplicate supplement, ordinary messages, or rejected items.
                    charged = 0
                    if action in ("messages", "discussion", "task"):
                        charged = len(result.get("jobIds") or [])
                    elif action == "supplement":
                        charged = len(result.get("created") or [])
                    elif action == "final_restore":
                        charged = len(result.get("restored") or [])
                    elif action == "job_resolve":
                        charged = int(not result.get("idempotent"))
                    if charged and not needs_dispatch:
                        raise MobileError(409, "dispatch_changed", "派单对象已变化，请重新核对")
                    self._check_remote_guard_in_tx(charged)
                    receipt = {"operationId": operation, **result}
                    conn.execute(
                        "INSERT INTO mobile_operations(device_id,room_id,operation_id,action,fingerprint,"
                        "requires_dispatch,required_caps,message_id,receipt,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (dev["id"], rid, operation, action, fingerprint, int(needs_dispatch),
                         json.dumps(req_caps), message_id, json.dumps(receipt, ensure_ascii=False), self._now_ms()))
                    next_guard = self.remote_guard
                    if charged and self.remote_guard.get("enabled"):
                        next_guard = dict(self.remote_guard, usedCalls=self.remote_guard["usedCalls"] + charged)
                        self._save_guard_in_tx(next_guard)
                    conn.commit()
                    self.remote_guard = next_guard
                    if action == "pause" and message_id:
                        pause_version = self.record_pause(rid, targets)
            except MobileError:
                conn.rollback()
                raise
            except Exception as exc:
                conn.rollback()
                from agentchat_matrix import CollaborationError
                from agentchat_artifacts import ArtifactError
                if isinstance(exc, compose.ComposeError):
                    raise MobileError(exc.status, exc.code, str(exc)) from exc
                if isinstance(exc, CollaborationError):
                    raise MobileError(exc.status, "collaboration_error", str(exc)) from exc
                if isinstance(exc, ArtifactError):
                    raise MobileError(exc.status, "artifact_error", str(exc)) from exc
                raise

        # 桥接执行未知任务核实/补交正文（成果拍板已并入上方单事务原子落库，绝不重复写入）
        if result is None:
            if action == "job_resolve":
                code, res_obj = self.store.dispatch.resolve_unknown_job(
                    rid, target_id, att_id, mver, res_act)
                if code != 200:
                    raise MobileError(code, "resolve_failed", res_obj.get("error", "任务核实失败"))
                result = res_obj
            elif action == "job_submit_body":
                from agentchat_core import parse_mentions
                code, res_obj = self.store.dispatch.push_submit_body(
                    rid, target_id, att_id, "mob_" + operation, mver, body_txt,
                    parse_mentions_fn=parse_mentions)
                if code != 200:
                    raise MobileError(code, "submit_body_failed", res_obj.get("error", "补交正文失败"))
                result = res_obj

            receipt = {"operationId": operation, **result}
            with self.store.lock, self.store.conn:
                self.store.conn.execute(
                    "INSERT OR IGNORE INTO mobile_operations(device_id,room_id,operation_id,action,fingerprint,"
                    "requires_dispatch,required_caps,message_id,receipt,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (dev["id"], rid, operation, action, fingerprint, int(needs_dispatch),
                     json.dumps(req_caps), message_id, json.dumps(receipt, ensure_ascii=False), self._now_ms()))
                self._audit_in_tx(dev["id"], rid, action, target_id or rid, "")
            notify_needed = True

        if action == "pause" and pause_version:
            self.stop_for_pause(rid, pause_version, targets)
        if notify_needed:
            if action == "provider_resume":
                self.server.notify_queue_resumed(rid)
            else:
                self.server.notify_new_message(rid)
            self.server.notify_push_pending(rid)
            server_notify_refresh(self.server, rid)
            self.publish_event(action, room_id=rid)
        return receipt

    def record_pause(self, rid, targets):
        version = self._versions_in_tx(rid)[0]
        previous = self.stop_reports.get(rid)
        same_version = previous and previous["version"] == version
        statuses = previous["agents"].copy() if same_version else {}
        instances = previous["targets"].copy() if same_version else {}
        statuses.update({key[1]: "stopping" for key in targets})
        instances.update(targets)
        self.stop_reports[rid] = {"version": version, "agents": statuses, "targets": instances}
        return version

    def stop_for_pause(self, rid, version, targets):
        from agentchat_core import server_notify_refresh

        with self.server.cond, self.store.lock:
            if self._versions_in_tx(rid)[0] == version:
                self.server.clear_room_progress(rid)
        if not targets:
            return

        def stopped(key, status):
            with self.store.lock:
                report = self.stop_reports.get(rid)
                if (report and report["version"] == version
                        and report["targets"].get(key) == targets[key]):
                    report["agents"][key[1]] = status
            server_notify_refresh(self.server, rid)
            self.publish_event("pause_stopped", room_id=rid)

        self.server.runner.stop_async(targets=targets, on_result=stopped)

    # ---------- 安全隔离分片上传（审计 §五.2，绝不自动触发派单） ----------
    def upload_init(self, token, rid, data):
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, ["view", "write", "upload"], active=True)
            try:
                res = self.uploads.init_upload(
                    self.store.conn, dev["id"], rid,
                    data.get("filename", ""), number(data.get("size"), 0),
                    data.get("expectedSha256", ""), self._now_ms(),
                )
                self._audit_in_tx(dev["id"], rid, "upload_init", res["uploadId"], res["filename"])
                self.store.conn.commit()
                return res
            except ValueError as exc:
                self.store.conn.rollback()
                raise MobileError(400, "bad_upload", str(exc)) from exc

    def upload_chunk(self, token, rid, upload_id, offset, chunk_bytes):
        with self.store.lock:
            dev, _, _ = self._access_in_tx(token, rid, ["view", "write", "upload"], active=True)
            try:
                res = self.uploads.write_chunk(
                    self.store.conn, dev["id"], rid, upload_id, offset, chunk_bytes, self._now_ms()
                )
                self.store.conn.commit()
                return res
            except PermissionError as exc:
                self.store.conn.rollback()
                raise MobileError(403, "upload_forbidden", str(exc)) from exc
            except ValueError as exc:
                self.store.conn.rollback()
                raise MobileError(400, "bad_upload", str(exc)) from exc

    def upload_commit(self, token, rid, upload_id):
        with self.store.lock:
            dev, room, _ = self._access_in_tx(token, rid, ["view", "write", "upload"], active=True)
            dirs = self.store.conn.execute(
                "SELECT path FROM room_dirs WHERE room_id=? ORDER BY sort ASC LIMIT 1", (rid,)
            ).fetchone()
            room_dir = dirs[0] if dirs else room.get("dir", "")
            try:
                res = self.uploads.commit_upload(
                    self.store.conn, dev["id"], rid, upload_id, room_dir, self._now_ms()
                )
                self._audit_in_tx(dev["id"], rid, "upload_commit", upload_id, res["relPath"])
                self.store.conn.commit()
                return res
            except PermissionError as exc:
                self.store.conn.rollback()
                raise MobileError(403, "upload_forbidden", str(exc)) from exc
            except ValueError as exc:
                self.store.conn.rollback()
                raise MobileError(400, "bad_upload", str(exc)) from exc

    def admin_action(self, action, data):
        if action == "enable":
            return self.enable(data.get("origin"), data.get("port"), channel=data.get("channel", "tailscale"))
        if action == "disable":
            if data.get("disableAutoStart") or data.get("revokeAll"):
                self.set_auto_start(False)
            return self.disable(revoke_all=data.get("revokeAll") is True)
        if action == "auto-start":
            if type(data.get("enabled")) is not bool:
                raise MobileError(400, "bad_switch", "启动开关无效")
            return self.set_auto_start(data["enabled"])
        if action == "confirm-recovery":
            return self.confirm_recovery()
        if action == "remote-guard":
            return self.configure_remote_guard(
                data.get("enabled", False),
                max_calls=data.get("maxCalls", 0),
                max_minutes=data.get("maxMinutes", 0),
            )
        if action == "invite":
            return self.issue_invite()
        if action == "cancel-invite":
            return self.reject_pair()
        if action == "reject":
            return self.reject_pair(field(data, "pairId", 80))
        if action in ("suspend", "resume"):
            return self.suspend_device(field(data, "deviceId", 80), action == "suspend")
        if action == "approve":
            return self.approve(
                field(data, "pairId", 80), data.get("grants"),
                scope_mode=data.get("scopeMode", "allowlist"),
                default_caps=data.get("defaultCaps"),
                group_grants=data.get("groupGrants"),
                ttl_hours=data.get("ttlHours", DEFAULT_TTL_HOURS),
            )
        if action in ("grants", "revoke"):
            return self.change_device(
                field(data, "deviceId", 80), data.get("grants"),
                revoke=(action == "revoke"),
                scope_mode=data.get("scopeMode"),
                default_caps=data.get("defaultCaps"),
                group_grants=data.get("groupGrants"),
                ttl_hours=data.get("ttlHours"),
            )
        if action == "focus":
            return self.update_desktop_focus(data)
        if action == "diagnostics":
            port = self.listener.server_port if self.listener else number(data.get("port"), DEFAULT_PORT)
            if not 1024 <= port <= 65535:
                raise MobileError(400, "bad_port", "请输入有效的移动端口")
            return tailscale_diagnostics(port)
        if action == "keepalive":
            raw_h = data.get("hours") if "hours" in data else 720
            return self.keep_alive.set_enabled(bool(data.get("enabled", False)), hours=raw_h)
        if action == "tailscale-serve":
            port = self.listener.server_port if self.listener else number(data.get("port"), DEFAULT_PORT)
            if not 1024 <= port <= 65535 or data.get("enable", True) is not True:
                raise MobileError(400, "bad_port", "仅支持为指定的手机端口启用 Serve")
            info = tailscale_diagnostics(port)
            if info["public"] or info["conflict"] or not info["checked"]:
                raise MobileError(409, "serve_conflict", info["hint"] or "无法核对现有映射，未更改 Serve")
            if info["serveReady"]:
                return {"ok": True, "serveUrl": info["serveUrl"]}
            result = tailscale_serve_control(port, enable=True)
            if result.get("ok"):
                checked = tailscale_diagnostics(port)
                if not checked.get("serveReady"):
                    raise MobileError(409, "serve_unverified", checked.get("hint") or "尚未确认映射，请重新检测")
                return {"ok": True, "serveUrl": checked["serveUrl"]}
            return result
        if action == "health-probe":
            target = data.get("origin") or self.origin
            return probe_origin_health(private_origin(target, self.server.security.policy["tailnetOnly"], resolve=True))
        raise MobileError(404, "not_found", "未知手机连接操作")

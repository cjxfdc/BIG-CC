# -*- coding: utf-8 -*-
"""AgentChat 移动远程网关扩展模块（v2.6.29.0 审计加固版）：
- 脱库授权代次与撤销账本（防同机恢复备份复活已撤销设备）
- 精确坐标对齐 + 分页 Excel 预览解析（防空列错位、明示合并/公式/未覆盖区域）
- 隔离暂存区安全分片上传（暂存区位于工作目录之外，防穿越/覆盖/炸弹/可执行文件）
- Windows 外出值守防休眠（ES_SYSTEM_REQUIRED，允许息屏，只读检测合盖策略）
- Tailscale Serve 零命令行托管启停与端到端 HTTPS 探活
"""
import agentchat_log as _diagnostics
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from threading import Lock, Timer
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

FORBIDDEN_EXTS = frozenset((
    ".exe", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse",
    ".msi", ".msp", ".dll", ".scr", ".com", ".lnk", ".hta", ".reg", ".inf",
    ".jar", ".sh", ".cpl", ".pif", ".wsf", ".wsh",
))
MAX_UPLOAD_FILE_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_DAILY_BYTES = 500 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_CHUNK_BYTES = 2 * 1024 * 1024


def _silent_subprocess_kwargs(timeout=5):
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": timeout}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw["startupinfo"] = si
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    return kw


# ---------- 1. 脱库授权代次与撤销账本（审计 §三.1） ----------
class MobileAuthGuard:
    """将授权代次与撤销记录独立于业务 SQLite 备份保管，防同机回档、迁机或篡改复活旧授权。"""

    def __init__(self, db_path, host_fingerprint):
        self.db_path = Path(db_path).resolve()
        self.host_fingerprint = str(host_fingerprint or "")
        self.lock = Lock()
        self.rollback_detected = False
        self.rollback_reason = ""
        base = os.environ.get("AGENTCHAT_MOBILE_GUARD_DIR", "").strip()
        if base:
            guard_root = Path(base)
        elif sys.platform == "darwin":
            guard_root = Path.home() / "Library" / "Application Support" / "AgentChat" / "mobile-guard"
        else:
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".agentchat")
            guard_root = Path(local_app) / "AgentChat" / "mobile-guard"
        guard_root.mkdir(parents=True, exist_ok=True)
        key = sha256(str(self.db_path).lower().encode("utf-8")).hexdigest()[:24]
        self.file_path = guard_root / f"guard_{key}.json"

    def _read_raw(self):
        if not self.file_path.exists():
            return None
        try:
            data = json.loads(self.file_path.read_text("utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("authEpoch"), int):
                return {"_corrupt": True}
            return data
        except Exception:
            return {"_corrupt": True}

    def _write_raw(self, data):
        tmp = self.file_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.file_path)

    def _db_epoch(self, conn):
        row = conn.execute("SELECT value FROM mobile_config WHERE key='auth_epoch'").fetchone()
        return int(row[0]) if row and str(row[0]).isdigit() else 0

    def _set_db_epoch(self, conn, epoch):
        conn.execute(
            "INSERT OR REPLACE INTO mobile_config(key,value) VALUES('auth_epoch',?)",
            (str(int(epoch)),),
        )

    def reconcile_in_tx(self, conn, now_ms):
        """校验库内授权与库外账本一致性。普通重启保留有效设备；检测到同机回档/损坏/指纹变化则 fail-closed。"""
        with self.lock:
            guard = self._read_raw()
            db_epoch = self._db_epoch(conn)
            rows = conn.execute(
                "SELECT device_id, revoked_at_ms, host_fingerprint FROM mobile_devices"
            ).fetchall()
            active_ids = {r[0] for r in rows if int(r[1] or 0) == 0}
            all_db_ids = {r[0] for r in rows}

            if guard is None:
                # 审计 §五.2：账本缺失且库内已有活跃旧授权时严禁当首次安装信任，必须 fail-closed 作废旧授权！
                if active_ids:
                    conn.execute("UPDATE mobile_devices SET revoked_at_ms=? WHERE revoked_at_ms=0", (now_ms,))
                    new_ep = max(1, db_epoch) + 1
                    self._set_db_epoch(conn, new_ep)
                    self._write_raw({
                        "hostFingerprint": self.host_fingerprint,
                        "authEpoch": new_ep,
                        "revokedIds": sorted(all_db_ids),
                        "epochActiveIds": [],
                        "knownIds": sorted(all_db_ids),
                        "needsConfirm": True,
                        "updatedAt": now_ms,
                    })
                    self.rollback_detected = True
                    self.rollback_reason = "未找到脱库授权账本但库内存在旧活跃授权，已自动作废旧授权并停用远程入口，请确认恢复后重新配对"
                    return True
                init_epoch = max(1, db_epoch)
                self._set_db_epoch(conn, init_epoch)
                self._write_raw({
                    "hostFingerprint": self.host_fingerprint,
                    "authEpoch": init_epoch,
                    "revokedIds": sorted(r[0] for r in rows if int(r[1] or 0) > 0),
                    "epochActiveIds": [],
                    "knownIds": sorted(all_db_ids),
                    "needsConfirm": False,
                    "updatedAt": now_ms,
                })
                return False

            if guard.get("_corrupt"):
                if active_ids:
                    conn.execute("UPDATE mobile_devices SET revoked_at_ms=? WHERE revoked_at_ms=0", (now_ms,))
                self.rollback_detected = True
                self.rollback_reason = "脱库授权账本损坏，已自动吊销旧授权并关闭远程入口"
                new_ep = max(db_epoch, 1) + 1
                self._set_db_epoch(conn, new_ep)
                self._write_raw({
                    "hostFingerprint": self.host_fingerprint,
                    "authEpoch": new_ep,
                    "revokedIds": sorted(all_db_ids),
                    "epochActiveIds": [],
                    "knownIds": sorted(all_db_ids),
                    "needsConfirm": True,
                    "updatedAt": now_ms,
                })
                return True

            g_fp = str(guard.get("hostFingerprint") or "")
            g_epoch = int(guard.get("authEpoch") or 0)
            g_revoked = set(guard.get("revokedIds") or [])
            # 审计 §五.2：分离永久撤销历史（revokedIds）与当前代次有效集合（epochActiveIds），避免回档恢复后死锁无法再启用！
            if "epochActiveIds" in guard:
                g_epoch_active = set(guard.get("epochActiveIds") or [])
            else:
                g_epoch_active = set(guard.get("knownIds") or []) - g_revoked

            fp_changed = bool(g_fp and g_fp != self.host_fingerprint)
            resurrected = active_ids & g_revoked
            missing_epoch_active = g_epoch_active - all_db_ids
            epoch_regressed = db_epoch < g_epoch

            if fp_changed or resurrected or missing_epoch_active or epoch_regressed:
                # 检测到换机/指纹变化或同机回档：立即作废回档库中的活跃设备，永久保留撤销历史并清空当前代次有效集！
                if active_ids:
                    conn.execute("UPDATE mobile_devices SET revoked_at_ms=? WHERE revoked_at_ms=0", (now_ms,))
                new_revoked = g_revoked | g_epoch_active | active_ids | {r[0] for r in rows if int(r[1] or 0) > 0}
                new_epoch = max(g_epoch, db_epoch) + 1
                self._set_db_epoch(conn, new_epoch)
                self._write_raw({
                    "hostFingerprint": self.host_fingerprint,
                    "authEpoch": new_epoch,
                    "revokedIds": sorted(new_revoked),
                    "epochActiveIds": [],
                    "knownIds": sorted(new_revoked),
                    "needsConfirm": True,
                    "updatedAt": now_ms,
                })
                self.rollback_detected = True
                if fp_changed:
                    self.rollback_reason = "检测到本机指纹变更，历史手机授权已全部作废"
                else:
                    self.rollback_reason = "检测到数据库回档或授权代次回退，已自动关闭远程入口并使旧授权失效；可在电脑端确认恢复后重新配对"
                return True

            return False

    def confirm_recovery_in_tx(self, conn, now_ms):
        """电脑端显式确认恢复并切换新授权代次：永久保留撤销历史，清空待确认锁以允许重新启用与新设备配对。"""
        with self.lock:
            guard = self._read_raw() or {}
            revoked = set(guard.get("revokedIds") or [])
            rows = conn.execute("SELECT device_id FROM mobile_devices WHERE revoked_at_ms=0").fetchall()
            if rows:
                conn.execute("UPDATE mobile_devices SET revoked_at_ms=? WHERE revoked_at_ms=0", (now_ms,))
                revoked |= {r[0] for r in rows}
            new_epoch = max(int(guard.get("authEpoch") or 0), self._db_epoch(conn)) + 1
            self._set_db_epoch(conn, new_epoch)
            self._write_raw({
                "hostFingerprint": self.host_fingerprint,
                "authEpoch": new_epoch,
                "revokedIds": sorted(revoked),
                "epochActiveIds": [],
                "knownIds": sorted(revoked),
                "needsConfirm": False,
                "updatedAt": now_ms,
            })
            self.rollback_detected = False
            self.rollback_reason = ""
            return new_epoch

    def record_change_in_tx(self, conn, now_ms, *, issued_id="", revoked_ids=()):
        """在设备配对、吊销或权限变更提交前同步推进库内与库外授权代次。"""
        with self.lock:
            guard = self._read_raw()
            if not guard or guard.get("_corrupt"):
                guard = {
                    "hostFingerprint": self.host_fingerprint,
                    "authEpoch": max(1, self._db_epoch(conn)),
                    "revokedIds": [],
                    "epochActiveIds": [],
                    "knownIds": [],
                }
            new_epoch = max(int(guard.get("authEpoch") or 0), self._db_epoch(conn)) + 1
            revoked = set(guard.get("revokedIds") or [])
            if "epochActiveIds" in guard:
                epoch_active = set(guard.get("epochActiveIds") or [])
            else:
                epoch_active = set(guard.get("knownIds") or []) - revoked
            if issued_id:
                epoch_active.add(issued_id)
                revoked.discard(issued_id)
            for rid in revoked_ids:
                if rid:
                    epoch_active.discard(rid)
                    revoked.add(rid)
            self._set_db_epoch(conn, new_epoch)
            self._write_raw({
                "hostFingerprint": self.host_fingerprint,
                "authEpoch": new_epoch,
                "revokedIds": sorted(revoked),
                "epochActiveIds": sorted(epoch_active),
                "knownIds": sorted(revoked | epoch_active),
                "needsConfirm": False,
                "updatedAt": now_ms,
            })


# ---------- 2. 坐标精确对齐与分页的 Excel 只读预览（审计 §二） ----------
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")


def _col_letters_to_idx(letters):
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _idx_to_col_letters(idx):
    n = idx + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def extract_xlsx_preview_paged(path, sheet_index=0, row_offset=0, row_limit=80, col_limit=26):
    """按单元格真实坐标(r="C2")严格对齐行列，补齐空行与空列，明示合并单元格、公式缓存与未覆盖范围。"""
    row_offset = max(0, int(row_offset or 0))
    row_limit = max(1, min(int(row_limit or 80), 200))
    col_limit = max(1, min(int(col_limit or 26), 52))
    sheet_index = max(0, int(sheet_index or 0))

    warnings = ["表格只读预览：按工作表真实行列坐标展示单元格值，不含公式重算、条件格式、图表与批注修订。"]
    sheet_names = []
    current_sheet = None
    approval_blocked = False
    try:
        with ZipFile(path, "r") as zf:
            # 防止压缩炸弹
            total_uncomp = sum(info.file_size for info in zf.infolist())
            if total_uncomp > MAX_ZIP_UNCOMPRESSED_BYTES:
                return {
                    "sheetNames": [], "sheetIndex": 0, "sheetCount": 0,
                    "sheet": None, "sheets": [], "approvalBlocked": True,
                    "warnings": ["工作簿解压体积超出安全上限，已禁止在线解析，请按权限下载原件核对。"],
                    "totalRows": 0, "shownStart": 0, "shownEnd": 0, "hasMore": False, "truncated": True,
                }
            shared = []
            if "xl/sharedStrings.xml" in zf.namelist():
                raw_ss = zf.read("xl/sharedStrings.xml")
                if len(raw_ss) <= 8 * 1024 * 1024:
                    root_ss = ET.fromstring(raw_ss)
                    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    for si in root_ss.findall("m:si", ns):
                        shared.append("".join(t.text or "" for t in si.findall(".//m:t", ns)))
            wb_xml = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_xml = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {el.attrib.get("Id", ""): el.attrib.get("Target", "") for el in rels_xml}
            ns_wb = {
                "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            }
            sheet_els = wb_xml.findall(".//m:sheet", ns_wb)
            sheet_names = [el.attrib.get("name", f"Sheet{i+1}") for i, el in enumerate(sheet_els)]
            if not sheet_els:
                return {
                    "sheetNames": [], "sheetIndex": 0, "sheetCount": 0,
                    "sheet": None, "sheets": [], "approvalBlocked": True,
                    "warnings": ["工作簿不包含可读工作表。"],
                    "totalRows": 0, "shownStart": 0, "shownEnd": 0, "hasMore": False, "truncated": False,
                }
            if sheet_index >= len(sheet_els):
                sheet_index = 0
            s_el = sheet_els[sheet_index]
            sname = sheet_names[sheet_index]
            rid_rel = s_el.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
            target = rel_map.get(rid_rel, "").lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in zf.namelist():
                return {
                    "sheetNames": sheet_names, "sheetIndex": sheet_index, "sheetCount": len(sheet_els),
                    "sheet": None, "sheets": [], "approvalBlocked": True,
                    "warnings": [f"工作表「{sname}」部件缺失，禁止表内批准。"],
                    "totalRows": 0, "shownStart": 0, "shownEnd": 0, "hasMore": False, "truncated": True,
                }
            raw_sh = zf.read(target)
            if len(raw_sh) > 8 * 1024 * 1024:
                return {
                    "sheetNames": sheet_names, "sheetIndex": sheet_index, "sheetCount": len(sheet_els),
                    "sheet": None, "sheets": [], "approvalBlocked": True,
                    "warnings": [f"工作表「{sname}」XML 体积过大，已跳过解析，禁止表内批准，请下载原件核对。"],
                    "totalRows": 0, "shownStart": 0, "shownEnd": 0, "hasMore": False, "truncated": True,
                }
            sh_root = ET.fromstring(raw_sh)
            merged_cells = [
                mc.attrib.get("ref", "")
                for mc in sh_root.findall(".//m:mergeCells/m:mergeCell", ns_wb)
                if mc.attrib.get("ref")
            ]
            # 按真实 1-based 行号与 0-based 列号解析全部单元格
            grid_map = {}  # row_num -> {col_idx: val}
            max_row_num = 0
            max_col_idx = -1
            formula_count = 0
            alignment_unverified = False
            auto_row = 0

            for row_el in sh_root.findall(".//m:sheetData/m:row", ns_wb):
                r_attr = row_el.attrib.get("r", "")
                if r_attr.isdigit():
                    r_num = int(r_attr)
                else:
                    auto_row += 1
                    r_num = auto_row
                    alignment_unverified = True
                auto_row = max(auto_row, r_num)
                row_dict = grid_map.setdefault(r_num, {})
                auto_col = 0
                for c_el in row_el.findall("m:c", ns_wb):
                    ref = (c_el.attrib.get("r") or "").strip()
                    m_ref = _CELL_REF_RE.fullmatch(ref)
                    if m_ref:
                        c_idx = _col_letters_to_idx(m_ref.group(1))
                        c_row = int(m_ref.group(2))
                        if c_row != r_num:
                            alignment_unverified = True
                    else:
                        c_idx = auto_col
                        alignment_unverified = True
                    auto_col = c_idx + 1
                    if c_el.find("m:f", ns_wb) is not None:
                        formula_count += 1
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = c_el.find("m:v", ns_wb)
                        if v_el is not None and (v_el.text or "").isdigit():
                            idx = int(v_el.text)
                            val = shared[idx] if 0 <= idx < len(shared) else ""
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.findall(".//m:t", ns_wb))
                    elif ctype == "b":
                        v_el = c_el.find("m:v", ns_wb)
                        val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                    else:
                        v_el = c_el.find("m:v", ns_wb)
                        val = (v_el.text or "") if v_el is not None else ""
                    if val != "" or c_el.find("m:f", ns_wb) is not None:
                        row_dict[c_idx] = val[:240]
                        max_row_num = max(max_row_num, r_num)
                        max_col_idx = max(max_col_idx, c_idx)

            total_rows = max_row_num
            total_cols = max_col_idx + 1 if max_col_idx >= 0 else 0
            eff_cols = min(total_cols, col_limit)
            col_headers = [_idx_to_col_letters(i) for i in range(eff_cols)]

            start_row_1 = row_offset + 1
            end_row_1 = min(total_rows, row_offset + row_limit)
            rows_out = []
            row_numbers = []
            if total_rows > 0 and start_row_1 <= total_rows:
                for rn in range(start_row_1, end_row_1 + 1):
                    rdict = grid_map.get(rn, {})
                    # 严格按坐标填充每一列，空单元格补 ""，绝不左移错列！
                    rows_out.append([rdict.get(ci, "") for ci in range(eff_cols)])
                    row_numbers.append(rn)

            has_more_rows = end_row_1 < total_rows
            has_more_cols = total_cols > eff_cols
            has_more_sheets = len(sheet_els) > 1
            if merged_cells:
                warnings.append(f"工作表「{sname}」含 {len(merged_cells)} 处合并单元格（{', '.join(merged_cells[:6])}{'…' if len(merged_cells) > 6 else ''}），请结合原件核对。")
            if formula_count:
                warnings.append(f"工作表「{sname}」含 {formula_count} 个公式单元格，仅展示文件内保存的缓存值（不做重算）。")
            if has_more_cols:
                warnings.append(f"工作表「{sname}」共 {total_cols} 列，当前仅展示前 {eff_cols} 列（A–{col_headers[-1]}），右侧列未覆盖。")
            if alignment_unverified:
                warnings.append("检测到缺少精确坐标的单元格，无法保证列对应关系，已禁止在手机端直接表内批准。")
            if has_more_sheets:
                warnings.append(f"工作簿共 {len(sheet_els)} 个工作表（当前：{sname}），整份批准前请逐表核对。")

            # 无法保证坐标对应关系或存在未覆盖列时，禁止表内直接整份批准
            approval_blocked = bool(alignment_unverified or has_more_cols)
            current_sheet = {
                "index": sheet_index,
                "name": sname,
                "columns": col_headers,
                "rowNumbers": row_numbers,
                "rows": rows_out,
                "totalRows": total_rows,
                "totalCols": total_cols,
                "rowOffset": row_offset,
                "rowLimit": row_limit,
                "colLimit": eff_cols,
                "mergedCells": merged_cells[:40],
                "formulaCount": formula_count,
                "hasMoreRows": has_more_rows,
                "hasMoreCols": has_more_cols,
                "truncated": has_more_rows or has_more_cols,
                "alignmentUnverified": alignment_unverified,
            }
            return {
                "sheetNames": sheet_names,
                "sheetIndex": sheet_index,
                "sheetCount": len(sheet_els),
                "sheet": current_sheet,
                "sheets": [current_sheet],
                "totalRows": total_rows,
                "shownStart": start_row_1 if row_numbers else 0,
                "shownEnd": end_row_1 if row_numbers else 0,
                "hasMore": has_more_rows,
                "truncated": has_more_rows or has_more_cols,
                "approvalBlocked": approval_blocked,
                "warnings": warnings,
            }
    except (BadZipFile, KeyError, ET.ParseError, OSError, ValueError):
        return {
            "sheetNames": sheet_names, "sheetIndex": sheet_index, "sheetCount": len(sheet_names),
            "sheet": None, "sheets": [], "approvalBlocked": True,
            "warnings": ["电子表格解析失败，已禁止表内批准，请按权限下载原件核对。"],
            "totalRows": 0, "shownStart": 0, "shownEnd": 0, "hasMore": False, "truncated": True,
        }


# ---------- 3. Windows 外出值守防休眠（ES_SYSTEM_REQUIRED，允许息屏，只读检测合盖策略） ----------
class KeepAliveManager:
    def __init__(self, clock_ms=None):
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.lock = Lock()
        self.enabled = False
        self.permanent = False
        self.expires_at_ms = 0
        self._timer = None
        self._lid_warning = ""
        self._lid_checked = False
        self._mac_caffeinate = None

    def _stop_mac_caffeinate(self):
        proc = self._mac_caffeinate
        self._mac_caffeinate = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _apply_os(self, active):
        if sys.platform == "darwin":
            if active:
                if self._mac_caffeinate is not None and self._mac_caffeinate.poll() is None:
                    return True
                self._stop_mac_caffeinate()
                caf = shutil.which("caffeinate") or "/usr/bin/caffeinate"
                if not os.path.isfile(caf):
                    return False
                try:
                    import atexit
                    self._mac_caffeinate = subprocess.Popen(
                        [caf, "-i", "-s", "-w", str(os.getpid())],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    atexit.register(self._stop_mac_caffeinate)
                    return True
                except Exception:
                    self._mac_caffeinate = None
                    return False
            self._stop_mac_caffeinate()
            return True
        if sys.platform != "win32":
            return True
        try:
            flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if active else ES_CONTINUOUS
            ctypes.windll.kernel32.SetThreadExecutionState(flags)
            return True
        except Exception:
            return False

    def _check_lid_policy_readonly(self):
        """只读检测 Windows 接通电源合盖策略，绝不修改任何系统电源计划。"""
        if self._lid_checked:
            return self._lid_warning
        self._lid_checked = True
        if sys.platform != "win32":
            return ""
        try:
            p = subprocess.run(
                ["powercfg", "/query", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION"],
                **_silent_subprocess_kwargs(timeout=3),
            )
            if p.returncode == 0:
                txt = p.stdout.decode("gbk", "replace")
                # 常见输出：当前交流电源设置索引: 0x00000001 (1=睡眠, 2=休眠, 3=关机, 0=不采取任何操作)
                m = re.search(r"(?:Current AC Power Setting Index|当前交流电源设置索引)\s*:\s*0x([0-9a-fA-F]+)", txt)
                if m and int(m.group(1), 16) != 0:
                    self._lid_warning = "检测到笔记本「接通电源合盖」会触发睡眠/休眠，外出值守请保持开盖或在 Windows 电源选项中自行调整。"
        except Exception:
            _diagnostics.failure()
        return self._lid_warning

    def _arm_timer_unlocked(self):
        """分片定时（单次最长 24 小时），避免 Windows threading.TIMEOUT_MAX（~49.7 天）溢出。"""
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if not self.enabled or self.permanent or not self.expires_at_ms:
            return
        now = int(self.clock_ms())
        rem_sec = max(1.0, (self.expires_at_ms - now) / 1000.0)
        delay = min(rem_sec, 86400.0)
        self._timer = Timer(delay, self._timer_tick)
        self._timer.daemon = True
        self._timer.start()

    def _timer_tick(self):
        with self.lock:
            self._timer = None
            if not self.enabled or self.permanent:
                return
            now = int(self.clock_ms())
            if self.expires_at_ms and now >= self.expires_at_ms:
                self.enabled = False
                self.permanent = False
                self.expires_at_ms = 0
                self._apply_os(False)
            else:
                self._arm_timer_unlocked()

    def set_enabled(self, enable, hours=720):
        with self.lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            if not enable:
                self.enabled = False
                self.permanent = False
                self.expires_at_ms = 0
                self._apply_os(False)
                return self.status_unlocked()
            raw_h = 720 if hours is None else int(hours)
            self.enabled = True
            if raw_h <= 0:
                self.permanent = True
                self.expires_at_ms = 0
                self._apply_os(True)
                return self.status_unlocked()
            hrs = max(1, min(raw_h, 8760))
            now = int(self.clock_ms())
            self.permanent = False
            self.expires_at_ms = now + hrs * 3600 * 1000
            self._apply_os(True)
            self._arm_timer_unlocked()
            return self.status_unlocked()

    def status_unlocked(self):
        now = int(self.clock_ms())
        if self.enabled and not self.permanent and self.expires_at_ms and now >= self.expires_at_ms:
            self.enabled = False
            self.permanent = False
            self.expires_at_ms = 0
            self._apply_os(False)
        rem = max(0, int((self.expires_at_ms - now) // 1000)) if (self.enabled and not self.permanent and self.expires_at_ms) else 0
        return {
            "enabled": self.enabled,
            "permanent": bool(self.enabled and self.permanent),
            "remainingSec": rem,
            "expiresAt": self.expires_at_ms,
            "lidWarning": self._check_lid_policy_readonly(),
            "note": "仅阻止系统空闲睡眠（允许显示器熄灭）；合盖、手动睡眠、退出程序或断网仍会中断远程连接。",
        }

    def status(self):
        with self.lock:
            return self.status_unlocked()


# ---------- 4. Tailscale Serve 零命令行托管与 HTTPS 探活 ----------
def resolve_tailscale_exe():
    """跨平台定位 tailscale CLI（兼容 macOS App Store / Standalone .app 与 Homebrew）。"""
    found = shutil.which("tailscale")
    if found and os.path.isfile(found):
        return found
    if sys.platform == "darwin":
        for cand in (
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            "/opt/homebrew/bin/tailscale",
            "/usr/local/bin/tailscale",
        ):
            if os.path.isfile(cand):
                return cand
    return "tailscale"


def tailscale_serve_control(port, enable=True):
    kw = _silent_subprocess_kwargs(timeout=6)
    ts_exe = resolve_tailscale_exe()
    try:
        if enable:
            p = subprocess.run([ts_exe, "serve", "--bg", f"http://127.0.0.1:{int(port)}"], **kw)
        else:
            p = subprocess.run([ts_exe, "serve", "off"], **kw)
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
        return {"ok": p.returncode == 0, "stdout": out[:300], "stderr": err[:300]}
    except FileNotFoundError:
        return {"ok": False, "stderr": "未在本机找到 tailscale 命令，请先安装 Tailscale 并登录。"}
    except Exception as exc:
        return {"ok": False, "stderr": str(exc)[:200]}


def probe_origin_health(origin):
    url = str(origin or "").rstrip("/") + "/api/mobile/v1/health"
    req = urllib.request.Request(url, headers={"User-Agent": "AgentChat-Probe/2.6.29"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            ms = int((time.monotonic() - t0) * 1000)
            body = json.loads(resp.read(4096).decode("utf-8", "replace"))
            return {"ok": resp.status == 200 and bool(body.get("ok")), "status": resp.status, "latencyMs": ms, "detail": body}
    except Exception as exc:
        return {"ok": False, "status": 0, "latencyMs": int((time.monotonic() - t0) * 1000), "error": str(exc)[:240]}


# ---------- 5. 隔离暂存区安全分片上传（审计 §五.2） ----------
class MobileUploadManager:
    """所有上传分片先落盘于项目工作目录之外的 <data_dir>/mobile-staging/，校验后再安全落入空间隔离区。"""

    def __init__(self, db_path):
        self.staging_root = Path(db_path).resolve().parent / "mobile-staging"
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self.lock = Lock()

    @staticmethod
    def sanitize_filename(name):
        base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
        base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(". ")
        if not base:
            return ""
        if len(base) > 120:
            p = Path(base)
            base = p.stem[:90] + p.suffix[:20]
        return base

    def _validate_filename(self, name):
        safe = self.sanitize_filename(name)
        if not safe or ".." in str(name or "") or "/" in str(name or "") or "\\" in str(name or ""):
            raise ValueError("文件名无效或包含不允许的路径字符")
        ext = Path(safe).suffix.lower()
        if ext in FORBIDDEN_EXTS:
            raise ValueError(f"安全限制：禁止从手机上传可执行或脚本文件（{ext}）")
        return safe, ext

    def _daily_used_bytes(self, conn, rid, now_ms):
        day_start = now_ms - 86400 * 1000
        row = conn.execute(
            "SELECT COALESCE(SUM(size),0) FROM mobile_uploads WHERE room_id=? AND created_at>=? AND status IN ('staged','committed')",
            (rid, day_start),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def init_upload(self, conn, dev_id, rid, filename, total_size, expected_sha256, now_ms):
        safe, ext = self._validate_filename(filename)
        total_size = int(total_size or 0)
        if not 1 <= total_size <= MAX_UPLOAD_FILE_BYTES:
            raise ValueError(f"单文件大小须在 1 字节至 {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB 之间")
        sha_clean = str(expected_sha256 or "").strip().lower()
        if sha_clean and not re.fullmatch(r"[0-9a-f]{64}", sha_clean):
            raise ValueError("文件 SHA-256 摘要格式无效")
        if self._daily_used_bytes(conn, rid, now_ms) + total_size > MAX_UPLOAD_DAILY_BYTES:
            raise ValueError("该空间 24 小时手机上传配额已满（500 MB），请稍后再试")
        uid = "up_" + secrets.token_hex(10)
        stage_dir = self.staging_root / rid / uid
        stage_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / "payload.bin").write_bytes(b"")
        conn.execute(
            "INSERT INTO mobile_uploads(upload_id,device_id,room_id,filename,ext,size,received_bytes,"
            "expected_sha256,actual_sha256,status,rel_path,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,0,?,?,'staged','',?,?)",
            (uid, dev_id, rid, safe, ext, total_size, sha_clean, "", now_ms, now_ms),
        )
        return {"uploadId": uid, "filename": safe, "size": total_size, "chunkSize": 512 * 1024}

    def write_chunk(self, conn, dev_id, rid, upload_id, offset, chunk_bytes, now_ms):
        row = conn.execute(
            "SELECT device_id,room_id,size,received_bytes,status FROM mobile_uploads WHERE upload_id=?",
            (upload_id,),
        ).fetchone()
        if not row or row[0] != dev_id or row[1] != rid:
            raise PermissionError("上传任务不存在或不属于当前设备/空间")
        if row[4] != "staged":
            raise ValueError("上传任务已完成或已关闭")
        total_size, rec_bytes = int(row[2]), int(row[3])
        offset = int(offset or 0)
        if offset != rec_bytes:
            raise ValueError(f"分片偏移不一致（期望 {rec_bytes}，收到 {offset}）")
        if not 1 <= len(chunk_bytes) <= MAX_CHUNK_BYTES:
            raise ValueError("单分片大小超出限制")
        if offset + len(chunk_bytes) > total_size:
            raise ValueError("写入字节超出声明的文件大小")
        stage_file = self.staging_root / rid / upload_id / "payload.bin"
        if not stage_file.is_file():
            raise ValueError("暂存文件已失效，请重新发起上传")
        with stage_file.open("r+b") as fh:
            fh.seek(offset)
            fh.write(chunk_bytes)
        new_rec = offset + len(chunk_bytes)
        conn.execute(
            "UPDATE mobile_uploads SET received_bytes=?, updated_at=? WHERE upload_id=?",
            (new_rec, now_ms, upload_id),
        )
        return {"uploadId": upload_id, "receivedBytes": new_rec, "totalSize": total_size}

    def commit_upload(self, conn, dev_id, rid, upload_id, room_dir, now_ms):
        row = conn.execute(
            "SELECT device_id,room_id,filename,ext,size,received_bytes,expected_sha256,status,rel_path,actual_sha256 "
            "FROM mobile_uploads WHERE upload_id=?",
            (upload_id,),
        ).fetchone()
        if not row or row[0] != dev_id or row[1] != rid:
            raise PermissionError("上传任务不存在或不属于当前设备/空间")
        if row[7] == "committed":
            return {"uploadId": upload_id, "relPath": row[8], "size": int(row[4]), "sha256": row[9], "idempotent": True}
        if row[7] != "staged":
            raise ValueError("上传任务状态无效")
        filename, ext, total_size, rec_bytes, exp_sha = row[2], row[3], int(row[4]), int(row[5]), row[6]
        if rec_bytes != total_size:
            raise ValueError(f"文件尚未传完（已收 {rec_bytes}/{total_size} 字节）")
        stage_dir = self.staging_root / rid / upload_id
        stage_file = stage_dir / "payload.bin"
        if not stage_file.is_file():
            raise ValueError("暂存文件不存在")
        # 计算校验 SHA-256 + 压缩炸弹检查
        h = sha256()
        with stage_file.open("rb") as fh:
            for blk in iter(lambda: fh.read(65536), b""):
                h.update(blk)
        actual_sha = h.hexdigest()
        if exp_sha and actual_sha != exp_sha:
            raise ValueError("文件摘要校验失败，请重新上传")
        if ext in (".docx", ".xlsx", ".pptx", ".zip"):
            try:
                with ZipFile(stage_file, "r") as zf:
                    if sum(i.file_size for i in zf.infolist()) > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise ValueError("压缩文档解压体积超出安全上限，已拒绝落盘")
            except BadZipFile as exc:
                raise ValueError("文档压缩包结构损坏，已拒绝落盘") from exc
        if not room_dir or not Path(room_dir).is_dir():
            raise ValueError("当前空间未绑定有效工作目录，无法落盘上传文件")
        day_tag = time.strftime("%Y%m%d", time.localtime(now_ms / 1000))
        dest_root = (Path(room_dir).resolve() / "_mobile_uploads" / day_tag)
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_name = f"{upload_id}_{filename}"
        dest_file = (dest_root / dest_name).resolve()
        # 严格校验目标绝不逃逸出空间目录且绝不覆盖已有原件
        if not str(dest_file).lower().startswith(str(Path(room_dir).resolve()).lower() + os.sep):
            raise ValueError("目标路径越界，已拒绝落盘")
        if dest_file.exists():
            raise ValueError("目标文件已存在，禁止覆盖")
        shutil.copy2(stage_file, dest_file)
        shutil.rmtree(stage_dir, ignore_errors=True)
        rel_path = f"_mobile_uploads/{day_tag}/{dest_name}"
        conn.execute(
            "UPDATE mobile_uploads SET status='committed', actual_sha256=?, rel_path=?, updated_at=? WHERE upload_id=?",
            (actual_sha, rel_path, now_ms, upload_id),
        )
        return {"uploadId": upload_id, "relPath": rel_path, "size": total_size, "sha256": actual_sha, "idempotent": False}


# ---------- 6. 手机端应用内自更新代理（桌面端拉取并校验 GitHub Release APK，通过私网隧道安全下发） ----------
APK_REPO_DEFAULT = "cjxfdc/BIG-CC"
APK_ASSET_RE = re.compile(r"^AgentChat-([0-9]+(?:\.[0-9]+){1,4})-android-[a-z0-9_-]+\.apk$", re.IGNORECASE)
MAX_APK_BYTES = 80 * 1024 * 1024


def _parse_ver_tuple(ver_str):
    cleaned = re.sub(r"^v", "", str(ver_str or "").strip(), flags=re.IGNORECASE)
    nums = [int(x) for x in re.findall(r"\d+", cleaned)[:6]]
    return tuple(nums) if nums else (0,)


def _ver_is_newer(latest, current):
    a = list(_parse_ver_tuple(latest))
    b = list(_parse_ver_tuple(current))
    n = max(len(a), len(b))
    a.extend([0] * (n - len(a)))
    b.extend([0] * (n - len(b)))
    return tuple(a) > tuple(b)


def _friendly_github_error(exc):
    raw = f"{type(exc).__name__}: {exc}".lower()
    if any(k in raw for k in ("getaddrinfo failed", "11001", "name or service not known", "temporary failure in name resolution")):
        return "电脑端当前无法解析 GitHub 域名（网络未连接或本机代理未开启），请检查电脑网络或开启代理后点「重新检查」"
    if any(k in raw for k in ("timed out", "timeouterror", "10060")):
        return "电脑端连接 GitHub 超时，请检查电脑网络或代理状态后点「重新检查」"
    if any(k in raw for k in ("10054", "10061", "connectionreset", "connection refused", "eof occurred in violation")):
        return "电脑端连接 GitHub 被重置或代理端口未就绪，请检查电脑网络后点「重新检查」"
    if "http error 403" in raw or "rate limit" in raw:
        return "GitHub API 访问频次受限（HTTP 403），请稍候几分钟再点「重新检查」"
    return f"电脑端暂时无法连接 GitHub Releases，请检查电脑网络后重试（{type(exc).__name__}）"


class MobileApkUpdater:
    """由电脑端代手机检查 GitHub Release 最新 APK、校验 SHA-256 并缓存分发，免去手机开 VPN 或手动传包。"""

    def __init__(self, db_path, repo=None):
        self.cache_dir = Path(db_path).resolve().parent / "mobile-apk-cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.repo = (repo or os.environ.get("AGENTCHAT_APK_REPO") or APK_REPO_DEFAULT).strip()
        self.lock = Lock()
        self._meta_cache = None
        self._meta_at = 0.0

    def _open_github_url(self, req, timeout=15):
        import socket
        last_err = None
        for attempt in range(2):
            try:
                return urllib.request.urlopen(req, timeout=timeout)
            except Exception as exc:
                last_err = exc
                if attempt == 0:
                    tried = set()
                    sys_proxies = urllib.request.getproxies()
                    for p_url in (sys_proxies.get("https"), sys_proxies.get("http")):
                        if p_url and p_url not in tried:
                            tried.add(p_url)
                            try:
                                op = urllib.request.build_opener(urllib.request.ProxyHandler({
                                    "http": p_url, "https": p_url,
                                }))
                                return op.open(req, timeout=timeout)
                            except Exception:
                                continue
                    # 若系统代理未开导致 GitHub 域名直连失败，尝试本机常见代理端口（如 Clash/Mihomo/v2rayN）
                    for port in (7890, 7897, 10809, 10808, 20171):
                        p_url = f"http://127.0.0.1:{port}"
                        if p_url in tried:
                            continue
                        tried.add(p_url)
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                                pass
                            op = urllib.request.build_opener(urllib.request.ProxyHandler({
                                "http": p_url,
                                "https": p_url,
                            }))
                            return op.open(req, timeout=timeout)
                        except Exception:
                            continue
                    time.sleep(0.6)
        raise last_err

    def _github_get_json(self, url, timeout=15):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "AgentChat-Mobile-Updater/2.6.34",
                "Accept": "application/vnd.github+json",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        with self._open_github_url(req, timeout=timeout) as resp:
            return json.loads(resp.read(512 * 1024).decode("utf-8", "replace"))

    def _github_get_text(self, url, timeout=15):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "AgentChat-Mobile-Updater/2.6.34",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        with self._open_github_url(req, timeout=timeout) as resp:
            return resp.read(4096).decode("utf-8", "replace").strip()

    def _validate_download_url(self, url):
        u = urllib.parse.urlparse(str(url or "").strip())
        test_api = os.environ.get("AGENTCHAT_APK_API_URL") or ""
        if test_api.startswith("http://127.0.0.1:") and u.scheme == "http" and u.hostname == "127.0.0.1":
            return url
        if u.scheme != "https":
            raise ValueError("仅允许 HTTPS 官方 Release 下载源")
        host = (u.hostname or "").lower()
        allowed_hosts = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
        if host not in allowed_hosts and not host.endswith(".githubusercontent.com"):
            raise ValueError("更新包下载地址不在受信任 GitHub 域名范围内")
        return url

    def fetch_latest_meta(self, force=False):
        with self.lock:
            if not force and self._meta_cache and (time.monotonic() - self._meta_at) < 60:
                return dict(self._meta_cache)
        api_base = os.environ.get("AGENTCHAT_APK_API_URL") or f"https://api.github.com/repos/{self.repo}/releases/latest"
        try:
            rel = self._github_get_json(api_base, timeout=15)
        except Exception as exc:
            raise RuntimeError(_friendly_github_error(exc)) from exc

        tag = str(rel.get("tag_name") or "").strip()
        latest_ver = re.sub(r"^v", "", tag, flags=re.IGNORECASE)
        assets = rel.get("assets") or []
        apk_asset = None
        sha_asset = None
        for a in assets:
            name = str(a.get("name") or "").strip()
            if APK_ASSET_RE.fullmatch(name):
                apk_asset = a
                break
        if not apk_asset:
            raise RuntimeError(f"最新版本 {tag or '(未知)'} 尚未附带 Android APK 安装包，请稍等 GitHub Actions 构建完成后重试")
        apk_name = str(apk_asset.get("name") or "").strip()
        for a in assets:
            if str(a.get("name") or "").strip() == apk_name + ".sha256":
                sha_asset = a
                break
        expected_sha = ""
        if sha_asset and sha_asset.get("browser_download_url"):
            sha_url = self._validate_download_url(sha_asset["browser_download_url"])
            try:
                raw_sha = self._github_get_text(sha_url, timeout=15)
            except Exception as exc:
                raise RuntimeError(_friendly_github_error(exc)) from exc
            tok = raw_sha.split()[0].lower() if raw_sha else ""
            if re.fullmatch(r"[0-9a-f]{64}", tok):
                expected_sha = tok
        if not expected_sha:
            raise RuntimeError(f"最新版本 {tag} 缺少有效的 .sha256 校验文件，已拒绝不安全更新")

        apk_url = self._validate_download_url(apk_asset.get("browser_download_url") or "")
        size = int(apk_asset.get("size") or 0)
        if size <= 0 or size > MAX_APK_BYTES:
            raise RuntimeError("安装包体积异常，已拦截")

        meta = {
            "latestVersion": latest_ver,
            "tagName": tag,
            "assetName": apk_name,
            "size": size,
            "sha256": expected_sha,
            "downloadUrl": apk_url,
            "releaseUrl": str(rel.get("html_url") or f"https://github.com/{self.repo}/releases/tag/{tag}"),
            "releaseNotes": str(rel.get("body") or "").strip()[:4000],
            "publishedAt": str(rel.get("published_at") or ""),
        }
        with self.lock:
            self._meta_cache = dict(meta)
            self._meta_at = time.monotonic()
        return meta

    def check(self, current_version="", force=False):
        meta = self.fetch_latest_meta(force=force)
        cur = re.sub(r"^v", "", str(current_version or "").strip(), flags=re.IGNORECASE)
        has_update = _ver_is_newer(meta["latestVersion"], cur) if cur else True
        return {
            "ok": True,
            "currentVersion": cur or "未知",
            "latestVersion": meta["latestVersion"],
            "tagName": meta["tagName"],
            "hasUpdate": bool(has_update),
            "assetName": meta["assetName"],
            "size": meta["size"],
            "sha256": meta["sha256"],
            "releaseNotes": meta["releaseNotes"],
            "releaseUrl": meta["releaseUrl"],
            "publishedAt": meta["publishedAt"],
            "downloadPath": "/app-update/apk",
        }

    def ensure_verified_apk(self, force=False):
        meta = self.fetch_latest_meta(force=force)
        apk_name = meta["assetName"]
        expected_sha = meta["sha256"]
        target = (self.cache_dir / apk_name).resolve()
        if not str(target).lower().startswith(str(self.cache_dir.resolve()).lower() + os.sep):
            raise RuntimeError("安装包缓存路径越界")

        def _file_sha(path):
            h = sha256()
            with path.open("rb") as fh:
                for blk in iter(lambda: fh.read(65536), b""):
                    h.update(blk)
            return h.hexdigest().lower()

        with self.lock:
            if target.is_file() and _file_sha(target) == expected_sha:
                return target, meta
            tmp = target.with_suffix(".apk.tmp")
            try:
                req = urllib.request.Request(meta["downloadUrl"], headers={"User-Agent": "AgentChat-Mobile-Updater/2.6.29"})
                h = sha256()
                total = 0
                with self._open_github_url(req, timeout=90) as resp, tmp.open("wb") as out:
                    while True:
                        blk = resp.read(65536)
                        if not blk:
                            break
                        total += len(blk)
                        if total > MAX_APK_BYTES:
                            raise RuntimeError("安装包体积超过安全上限")
                        h.update(blk)
                        out.write(blk)
                actual = h.hexdigest().lower()
                if actual != expected_sha:
                    raise RuntimeError(f"安装包 SHA-256 校验失败（期望 {expected_sha[:12]}，实际 {actual[:12]}）")
                tmp.replace(target)
                # 清理旧版缓存 APK，只保留最近 2 个
                apks = sorted(self.cache_dir.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
                for old in apks[2:]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
                return target, meta
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

# -*- coding: utf-8 -*-
"""Read-only Word (.docx) & Excel (.xlsx) evidence extraction and cross-file comparison (v2.6.39.0).

Design principles:
- Pure Python stdlib (zipfile + xml.etree.ElementTree + decimal) — zero new packaging dependencies.
- Strict fail-closed security:
  * Rejects <!DOCTYPE / <!ENTITY in all XML parts (XXE defense).
  * Enforces true streaming decompressed byte limits per part and across the archive (zip-bomb defense,
    never trusting ZipInfo.file_size alone).
  * Blocks macro-enabled workbooks (.xlsm/.xlsb/vbaProject.bin) and active external links / DDE.
  * Never executes macros, never makes network/external requests, never modifies source files.
  * Never fabricates page numbers and never presents cached formula values as recomputed values.
"""
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import time
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

EXTRACTOR_VERSION = "2.6.39.0-office-v1"

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
X_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

DEFAULT_LIMITS = {
    "maxFileBytes": 16 * 1024 * 1024,
    "maxPartBytes": 8 * 1024 * 1024,
    "maxTotalUncompressedBytes": 32 * 1024 * 1024,
    "maxParts": 64,
    "maxRows": 5000,
    "maxCols": 100,
    "maxCells": 20000,
    "maxSeconds": 5.0,
}

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
MACRO_SUFFIXES = frozenset({".xlsm", ".xlsb", ".xltm", ".xlam", ".docm", ".dotm"})
LEGACY_SUFFIXES = frozenset({".xls", ".doc", ".ppt"})

_CURRENCY_RE = r"(?:(?:US|HK|NT|CN)\s*[$￥¥]|[$￥¥€£₩₽฿]|(?:RMB|CNY|USD|EUR|GBP|JPY|HKD)(?=\s*[\d+\-−﹣－(（]))"
_AMOUNT_RE = re.compile(
    r"(?<![\d.])"
    r"(?:"
    r"[(\（]\s*(?:" + _CURRENCY_RE + r"\s*)?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:亿元|万元|千元|元|%|吨|天|件|USD|CNY|RMB|EUR|GBP|JPY|HKD)?\s*[)\）]"
    r"|"
    r"(?:[-+−﹣－]\s*(?:" + _CURRENCY_RE + r"\s*)?|(?:" + _CURRENCY_RE + r"\s*)[-+−﹣－]\s*|(?:" + _CURRENCY_RE + r"\s*))?"
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:亿元|万元|千元|元|%|吨|天|件|USD|CNY|RMB|EUR|GBP|JPY|HKD)?"
    r")",
    re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"(?:\b20\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|\b\d{1,2}月\d{1,2}日|\b20\d{2}Q[1-4]\b)"
)
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([0-9]{1,7})$")
_RANGE_RE = re.compile(r"^([A-Za-z]{1,3})([0-9]{1,7}):([A-Za-z]{1,3})([0-9]{1,7})$")
_VOLATILE_FUNCS = ("NOW(", "TODAY(", "RAND(", "RANDBETWEEN(", "OFFSET(", "INDIRECT(", "INFO(", "CELL(")

_MONEY_UNIT_SCALE = {
    "亿元": Decimal("100000000"),
    "万元": Decimal("10000"),
    "千元": Decimal("1000"),
    "元": Decimal("1"),
}

_CURRENCY_MAP = {
    "¥": "CNY", "￥": "CNY", "RMB": "CNY", "CNY": "CNY", "CN¥": "CNY", "CN￥": "CNY",
    "$": "USD", "USD": "USD", "US$": "USD",
    "HK$": "HKD", "HKD": "HKD",
    "€": "EUR", "EUR": "EUR",
    "£": "GBP", "GBP": "GBP",
}

_SCOPE_TERMS = (
    "总投资", "工程费", "建安费", "设备费", "预备费", "合同总价", "签约合同价",
    "小计", "合计", "总计", "含税总价", "不含税总价", "税额", "单价",
)


def _merge_limits(limits):
    cfg = dict(DEFAULT_LIMITS)
    if isinstance(limits, dict):
        for k, v in limits.items():
            if k in cfg and isinstance(v, (int, float)) and v > 0:
                cfg[k] = v
    return cfg


def _col_to_idx(letters):
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _idx_to_col(idx):
    n = idx + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _parse_range(range_str):
    if not range_str:
        return None
    m = _RANGE_RE.fullmatch(str(range_str).strip())
    if not m:
        return None
    c1, r1, c2, r2 = _col_to_idx(m.group(1)), int(m.group(2)), _col_to_idx(m.group(3)), int(m.group(4))
    return (min(r1, r2), max(r1, r2), min(c1, c2), max(c1, c2))


def _read_zip_member_safe(zf, member_name, budget):
    """Stream-read a zip member enforcing per-part, total decompressed, and part-count limits."""
    if budget["parts"] >= budget["limits"]["maxParts"]:
        raise ValueError("limit_parts")
    info = zf.getinfo(member_name)
    budget["parts"] += 1
    part_cap = int(budget["limits"]["maxPartBytes"])
    total_cap = int(budget["limits"]["maxTotalUncompressedBytes"])
    chunks = []
    read_part = 0
    with zf.open(info, "r") as fh:
        while True:
            if time.monotonic() > budget["deadline"]:
                raise TimeoutError("limit_time")
            chunk = fh.read(65536)
            if not chunk:
                break
            read_part += len(chunk)
            budget["totalBytes"] += len(chunk)
            if read_part > part_cap:
                raise ValueError("limit_part_bytes")
            if budget["totalBytes"] > total_cap:
                raise ValueError("limit_total_bytes")
            chunks.append(chunk)
    raw = b"".join(chunks)
    cleaned = raw.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in cleaned or b"<!ENTITY" in cleaned:
        raise PermissionError("doctype_rejected")
    return raw


def _detect_file_guard(path, limits):
    """Detect size cap, legacy formats, OLE2 encrypted/password-protected containers, or macro formats."""
    path = Path(path)
    suf = path.suffix.lower()
    if suf in MACRO_SUFFIXES:
        return {
            "blocked": True,
            "code": "macro_format",
            "warning": f"文件为含宏格式（{suf}），已禁止自动解析宏与活动内容，请转换为无宏 .xlsx/.docx 或人工核对。",
            "downgradeGuidance": "请在办公软件中另存为无宏 .xlsx/.docx 后重新登记，或人工核对后登记摘录。",
        }
    if suf in LEGACY_SUFFIXES:
        return {
            "blocked": True,
            "code": "legacy_format",
            "warning": f"旧版二进制格式（{suf}）不支持只读结构化提取，请转换格式或登记摘录。",
            "downgradeGuidance": "请转换为 .docx/.xlsx 后重新登记，或将关键字段整理为摘录文本后登记。",
        }
    try:
        st = path.stat()
    except OSError:
        return {
            "blocked": True,
            "code": "unreadable",
            "warning": "文件不可读取，无法提取证据。",
            "downgradeGuidance": "请检查留存快照或工作原件路径是否可用。",
        }
    if st.st_size > int(limits["maxFileBytes"]):
        return {
            "blocked": True,
            "code": "file_too_large",
            "warning": f"文件大小超过上限（{int(limits['maxFileBytes']) // (1024 * 1024)} MiB），未自动提取。",
            "downgradeGuidance": "请拆分工作表/章节或登记关键字段摘录后核对。",
        }
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return {
            "blocked": True,
            "code": "unreadable",
            "warning": "文件不可读取，无法提取证据。",
            "downgradeGuidance": "请核对文件访问权限。",
        }
    if head.startswith(OLE2_MAGIC):
        return {
            "blocked": True,
            "code": "encrypted_or_ole2",
            "warning": "检测到加密/密码保护或旧版 OLE2 容器文件，禁止尝试破解，未提取内容。",
            "downgradeGuidance": "请先在办公软件中解除密码保护并另存为标准 .docx/.xlsx，或登记人工摘录。",
        }
    return None


def parse_number_and_unit(text, fallback_unit="", fallback_currency=""):
    """Extract first structured signed Decimal, unit, and currency from text."""
    s = str(text or "").strip()
    if not s:
        return None
    m = _AMOUNT_RE.search(s)
    if not m:
        return None
    tok = m.group(0).strip()
    accounting_neg = (tok.startswith("(") and tok.endswith(")")) or (tok.startswith("（") and tok.endswith("）"))
    inner = tok[1:-1].strip() if accounting_neg else tok
    m2 = re.fullmatch(
        r"(?i)(?:([-+−﹣－])\s*)?(?:(" + _CURRENCY_RE + r")\s*)?(?:([-+−﹣－])\s*)?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(.*)",
        inner,
    )
    if not m2:
        return None
    s1, cur_tok, s2, digits, unit = m2.groups()
    if s1 and s2:
        return None
    sign = "-" if accounting_neg or (s1 or s2) in ("-", "−", "﹣", "－") else ""
    try:
        dec = Decimal(sign + digits.replace(",", ""))
    except InvalidOperation:
        return None
    unit_clean = (unit or "").strip()
    currency = ""
    if cur_tok:
        currency = _CURRENCY_MAP.get(cur_tok.strip().upper(), cur_tok.strip().upper())
    if unit_clean.upper() in _CURRENCY_MAP:
        currency = _CURRENCY_MAP[unit_clean.upper()]
        unit_clean = ""
    if not unit_clean and fallback_unit:
        unit_clean = fallback_unit
    if not currency and fallback_currency:
        currency = fallback_currency
    return {
        "rawToken": tok,
        "decimal": dec,
        "value": str(dec),
        "unit": unit_clean,
        "currency": currency,
    }


def infer_unit_from_text_or_fmt(fmt_code="", header_text=""):
    """Infer display unit and currency conservatively from Excel number format or column header."""
    unit = ""
    currency = ""
    for src in (fmt_code or "", header_text or ""):
        if not src:
            continue
        if not unit:
            for u in ("亿元", "万元", "千元", "元", "%"):
                if u in src:
                    unit = u
                    break
        if not currency:
            if "USD" in src.upper() or "$" in src:
                currency = "USD"
            elif "EUR" in src.upper() or "€" in src:
                currency = "EUR"
            elif "CNY" in src.upper() or "RMB" in src.upper() or "¥" in src or "￥" in src:
                currency = "CNY"
    return unit, currency


def infer_basis_hints(text):
    """Extract explicit tax / time-point / currency / scope basis tags when present in text."""
    s = str(text or "")
    tax = ""
    if "不含税" in s or "除税" in s or "未税" in s:
        tax = "不含税"
    elif "含税" in s or "税后" in s:
        tax = "含税"
    currency = ""
    if any(k in s.upper() for k in ("USD", "美元", "US$")):
        currency = "USD"
    elif any(k in s.upper() for k in ("EUR", "欧元", "€")):
        currency = "EUR"
    elif any(k in s.upper() for k in ("CNY", "RMB", "人民币", "¥", "￥", "万元", "亿元", "元")):
        currency = "CNY"
    scope = ""
    for term in _SCOPE_TERMS:
        if term in s:
            scope = term
            break
    dm = _DATE_RE.search(s)
    time_point = dm.group(0) if dm else ""
    return {
        "tax": tax,
        "currency": currency,
        "scope": scope,
        "timePoint": time_point,
    }


def make_evidence_record(*, version_id="", part="", key="", location="", raw_text="",
                         value="", unit="", basis="", extract_method="",
                         confidence="verified_location", unverified_reason="", extra=None):
    rec = {
        "versionId": str(version_id or ""),
        "extractorVersion": EXTRACTOR_VERSION,
        "part": str(part or ""),
        "key": str(key or ""),
        "location": str(location or ""),
        "rawText": str(raw_text or ""),
        "value": str(value or ""),
        "unit": str(unit or ""),
        "basis": str(basis or ""),
        "extractMethod": str(extract_method or ""),
        "confidence": str(confidence or "verified_location"),
        "unverifiedReason": str(unverified_reason or ""),
    }
    if isinstance(extra, dict):
        rec.update(extra)
    return rec


def classify_change_categories(before_text, after_text, *, key="", part="", formula_changed=False, unverified=False):
    """Tag diff entries for 39-06 filter workbench (amount, date, name, formula, unverified)."""
    cats = []
    combined = f"{before_text or ''} {after_text or ''}"
    if formula_changed:
        cats.append("formula")
    if unverified:
        cats.append("unverified")
    if _AMOUNT_RE.search(before_text or "") or _AMOUNT_RE.search(after_text or ""):
        cats.append("amount")
    if _DATE_RE.search(before_text or "") or _DATE_RE.search(after_text or ""):
        cats.append("date")
    if key.startswith(("H", "F", "CM")) or "header" in part or "footer" in part or "comment" in part:
        cats.append("header_footer")
    if (before_text or after_text) and not any(c in cats for c in ("amount", "date", "formula")):
        cats.append("name")
    elif any(kw in combined for kw in ("名称", "项目", "单位", "公司", "甲方", "乙方", "科目", "总投资", "工程费")):
        if "name" not in cats:
            cats.append("name")
    return cats or ["name"]


# ==================== 39-02 Word (.docx) 扩展部件提取 ====================
def _docx_paragraph_text(node):
    values = {W_NS + "tab": "\t", W_NS + "br": "\n", W_NS + "cr": "\n"}
    return "".join((n.text or "") if n.tag == W_NS + "t" else values.get(n.tag, "") for n in node.iter())


def _docx_deleted_text(node):
    return "".join((n.text or "") for n in node.iter() if n.tag == W_NS + "delText")


def extract_docx_extra_parts(path, *, version_id="", limits=None):
    """Extract Word headers, footers, comments, revisions, and unverified items safely.

    Returns dict(items, evidence, revisions, unverifiedItems, warnings, downgradeGuidance, limits).
    Does NOT emit spurious warnings on clean simple .docx without complex features.
    """
    cfg = _merge_limits(limits)
    guard = _detect_file_guard(path, cfg)
    if guard:
        return {
            "items": {}, "evidence": [], "revisions": [],
            "unverifiedItems": [{"location": "整份文件", "reason": guard["warning"], "code": guard["code"]}],
            "warnings": [guard["warning"]],
            "downgradeGuidance": guard["downgradeGuidance"],
            "limits": {"blocked": True, "code": guard["code"]},
        }

    items = {}
    evidence = []
    revisions = []
    unverified = []
    warnings = []
    downgrade = ""
    budget = {"parts": 0, "totalBytes": 0, "limits": cfg, "deadline": time.monotonic() + float(cfg["maxSeconds"])}

    try:
        with ZipFile(path, "r") as zf:
            names = zf.namelist()
            # Block embedded macros/VBA inside docx
            if any("vbaproject.bin" in n.lower() or "/activex/" in n.lower() for n in names):
                msg = "Word 文档包含宏或活动控件（vbaProject/activeX），已禁止提取活动内容"
                return {
                    "items": {}, "evidence": [], "revisions": [],
                    "unverifiedItems": [{"location": "整份文件", "reason": msg, "code": "macro_content"}],
                    "warnings": [msg],
                    "downgradeGuidance": "请另存为无宏 .docx 后重新登记。",
                    "limits": {"blocked": True, "code": "macro_content"},
                }

            # 1. Inspect document.xml for revisions & image-only / scanned doc detection
            if "word/document.xml" in names:
                raw_doc = _read_zip_member_safe(zf, "word/document.xml", budget)
                root_doc = ET.fromstring(raw_doc)
                body = root_doc.find(W_NS + "body")
                if body is not None:
                    has_drawing = False
                    body_text_chars = 0
                    for idx_p, el in enumerate(body.findall(W_NS + "p"), 1):
                        body_text_chars += len(_docx_paragraph_text(el).strip())
                        for ins in el.findall(".//" + W_NS + "ins"):
                            txt = _docx_paragraph_text(ins)
                            revisions.append({
                                "type": "ins", "location": f"正文第 {idx_p} 段", "key": f"P{idx_p}",
                                "author": ins.attrib.get(W_NS + "author", ""),
                                "date": ins.attrib.get(W_NS + "date", ""),
                                "text": txt[:200],
                            })
                        for dl in el.findall(".//" + W_NS + "del"):
                            txt = _docx_deleted_text(dl)
                            revisions.append({
                                "type": "del", "location": f"正文第 {idx_p} 段", "key": f"P{idx_p}",
                                "author": dl.attrib.get(W_NS + "author", ""),
                                "date": dl.attrib.get(W_NS + "date", ""),
                                "text": txt[:200],
                            })
                    for n in body.iter():
                        if n.tag in (W_NS + "drawing", W_NS + "object"):
                            has_drawing = True
                            break
                    if revisions:
                        unverified.append({
                            "location": "正文修订标记",
                            "code": "revision_semantics",
                            "reason": f"检测到 {len(revisions)} 处修订标记（插入/删除），修订采纳语义须人工复核。",
                        })
                    if has_drawing:
                        unverified.append({
                            "location": "文档图件/嵌入对象",
                            "code": "drawing_unverified",
                            "reason": "含图像或嵌入对象，未提取图内文字，须人工复核。",
                        })
                        if body_text_chars == 0:
                            warnings.append("Word 文档仅含图像无正文文字（可能为扫描件），请核对原件或登记摘录")
                            downgrade = "检测到扫描件/纯图件，请人工核对原件或将关键字段整理为摘录文本后登记。"

            # 2. Headers: word/header*.xml
            header_parts = sorted(n for n in names if re.fullmatch(r"word/header\d+\.xml", n))
            for h_idx, h_name in enumerate(header_parts, 1):
                raw_h = _read_zip_member_safe(zf, h_name, budget)
                root_h = ET.fromstring(raw_h)
                p_idx = 0
                for el in root_h.iter(W_NS + "p"):
                    txt = _docx_paragraph_text(el)
                    if not txt.strip():
                        continue
                    p_idx += 1
                    key = f"H{h_idx}P{p_idx}"
                    loc = f"页眉 {h_idx} · 第 {p_idx} 段"
                    items[key] = (loc, txt)
                    parsed = parse_number_and_unit(txt)
                    evidence.append(make_evidence_record(
                        version_id=version_id, part=h_name, key=key, location=loc, raw_text=txt,
                        value=parsed["value"] if parsed else "", unit=parsed["unit"] if parsed else "",
                        extract_method="docx_xml_header", confidence="verified_location",
                    ))

            # 3. Footers: word/footer*.xml
            footer_parts = sorted(n for n in names if re.fullmatch(r"word/footer\d+\.xml", n))
            for f_idx, f_name in enumerate(footer_parts, 1):
                raw_f = _read_zip_member_safe(zf, f_name, budget)
                root_f = ET.fromstring(raw_f)
                p_idx = 0
                for el in root_f.iter(W_NS + "p"):
                    txt = _docx_paragraph_text(el)
                    if not txt.strip():
                        continue
                    p_idx += 1
                    key = f"F{f_idx}P{p_idx}"
                    loc = f"页脚 {f_idx} · 第 {p_idx} 段"
                    items[key] = (loc, txt)
                    parsed = parse_number_and_unit(txt)
                    evidence.append(make_evidence_record(
                        version_id=version_id, part=f_name, key=key, location=loc, raw_text=txt,
                        value=parsed["value"] if parsed else "", unit=parsed["unit"] if parsed else "",
                        extract_method="docx_xml_footer", confidence="verified_location",
                    ))

            # 4. Comments: word/comments.xml
            if "word/comments.xml" in names:
                raw_c = _read_zip_member_safe(zf, "word/comments.xml", budget)
                root_c = ET.fromstring(raw_c)
                for c_idx, c_el in enumerate(root_c.findall(W_NS + "comment"), 1):
                    author = c_el.attrib.get(W_NS + "author", "")
                    date_s = c_el.attrib.get(W_NS + "date", "")
                    txt = "\n".join(_docx_paragraph_text(p) for p in c_el.findall(W_NS + "p")).strip()
                    key = f"CM{c_idx}"
                    loc = f"批注 {c_idx}" + (f" · {author}" if author else "")
                    items[key] = (loc, txt)
                    evidence.append(make_evidence_record(
                        version_id=version_id, part="word/comments.xml", key=key, location=loc, raw_text=txt,
                        extract_method="docx_xml_comment", confidence="verified_location",
                        extra={"author": author, "date": date_s},
                    ))
    except PermissionError:
        warnings.append("含文档类型声明（DOCTYPE/ENTITY），已拒绝解析")
    except TimeoutError:
        warnings.append("Word 附加部件解析超时，已按上限截断")
        unverified.append({"location": "Word 附加部件", "code": "limit_time", "reason": "解析超过时间上限"})
    except ValueError as exc:
        warnings.append(f"Word 附加部件超出安全上限（{exc}），已停止提取")
        unverified.append({"location": "Word 附加部件", "code": str(exc), "reason": "超出解压量或部件上限"})
    except (BadZipFile, KeyError, ET.ParseError, OSError):
        pass

    return {
        "items": items,
        "evidence": evidence,
        "revisions": revisions,
        "unverifiedItems": unverified,
        "warnings": list(dict.fromkeys(warnings)),
        "downgradeGuidance": downgrade,
        "limits": {
            "partsRead": budget["parts"],
            "totalDecompressedBytes": budget["totalBytes"],
            "maxPartBytes": cfg["maxPartBytes"],
            "maxTotalUncompressedBytes": cfg["maxTotalUncompressedBytes"],
        },
    }


# ==================== 39-03 只读 Excel (.xlsx) 证据提取与比较 ====================
def _load_xlsx_numfmts(zf, budget):
    """Map cellXfs style index -> number format code (best-effort, read-only)."""
    if "xl/styles.xml" not in zf.namelist():
        return {}
    raw = _read_zip_member_safe(zf, "xl/styles.xml", budget)
    root = ET.fromstring(raw)
    custom = {}
    for nf in root.findall(f".//{X_NS}numFmts/{X_NS}numFmt"):
        nfid = nf.attrib.get("numFmtId", "")
        code = nf.attrib.get("formatCode", "")
        if nfid.isdigit():
            custom[int(nfid)] = code
    builtin = {
        9: "0%", 10: "0.00%",
        14: "yyyy-mm-dd", 15: "d-mmm-yy", 22: "yyyy-mm-dd h:mm",
    }
    xf_map = {}
    cell_xfs = root.find(f"{X_NS}cellXfs")
    if cell_xfs is not None:
        for idx, xf in enumerate(cell_xfs.findall(f"{X_NS}xf")):
            nfid_s = xf.attrib.get("numFmtId", "")
            if nfid_s.isdigit():
                nfid = int(nfid_s)
                code = custom.get(nfid) or builtin.get(nfid, "")
                if code:
                    xf_map[idx] = code
    return xf_map


def _in_merge_range(row_num, col_idx, merged_bounds):
    for ref, (r1, r2, c1, c2) in merged_bounds:
        if r1 <= row_num <= r2 and c1 <= col_idx <= c2:
            return ref
    return ""


def extract_xlsx_evidence(path, *, sheet=None, cell_range=None, header_row=1, key_fields=None,
                          version_id="", limits=None):
    """Read-only structured Excel (.xlsx) evidence extraction with strict security & limit guards."""
    cfg = _merge_limits(limits)
    path = Path(path)
    guard = _detect_file_guard(path, cfg)
    if guard:
        return {
            "ok": False,
            "extractorVersion": EXTRACTOR_VERSION,
            "items": {},
            "cells": {},
            "evidence": [],
            "sheets": [],
            "warnings": [guard["warning"]],
            "unverifiedItems": [{"location": "整份工作簿", "code": guard["code"], "reason": guard["warning"]}],
            "downgradeGuidance": guard["downgradeGuidance"],
            "limits": {"blocked": True, "code": guard["code"]},
        }

    range_bounds = _parse_range(cell_range)
    key_filter = {str(k).strip() for k in (key_fields or []) if str(k).strip()}
    header_row = max(1, int(header_row or 1))
    budget = {"parts": 0, "totalBytes": 0, "limits": cfg, "deadline": time.monotonic() + float(cfg["maxSeconds"])}

    items = {}
    cells = {}
    evidence = []
    sheets_meta = []
    warnings = []
    unverified = []
    downgrade = ""
    limit_hit = ""

    try:
        with ZipFile(path, "r") as zf:
            names = zf.namelist()
            if len(names) > int(cfg["maxParts"]) * 4:
                msg = f"工作簿内部部件过多（{len(names)} 个），超出安全上限"
                return {
                    "ok": False, "extractorVersion": EXTRACTOR_VERSION,
                    "items": {}, "cells": {}, "evidence": [], "sheets": [],
                    "warnings": [msg],
                    "unverifiedItems": [{"location": "整份工作簿", "code": "limit_parts", "reason": msg}],
                    "downgradeGuidance": "请拆分工作簿或导出关键工作表后重新登记。",
                    "limits": {"blocked": True, "code": "limit_parts"},
                }

            # Block macros, ActiveX, externalLinks, DDE
            lower_names = [n.lower() for n in names]
            if any("vbaproject.bin" in n or "/activex/" in n for n in lower_names):
                msg = "工作簿包含宏或 ActiveX（vbaProject.bin），已禁止解析与执行宏"
                return {
                    "ok": False, "extractorVersion": EXTRACTOR_VERSION,
                    "items": {}, "cells": {}, "evidence": [], "sheets": [],
                    "warnings": [msg],
                    "unverifiedItems": [{"location": "整份工作簿", "code": "macro_blocked", "reason": msg}],
                    "downgradeGuidance": "请另存为无宏 .xlsx 文件后重新登记。",
                    "limits": {"blocked": True, "code": "macro_blocked"},
                }
            if any("externallinks/" in n for n in lower_names):
                msg = "工作簿包含外部链接（externalLinks），已禁止访问外链并标记未核"
                warnings.append(msg)
                unverified.append({"location": "工作簿外部链接", "code": "external_link", "reason": msg})

            # Read workbook.xml & rels
            if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
                msg = "工作簿缺少核心结构（workbook.xml），无法提取证据"
                return {
                    "ok": False, "extractorVersion": EXTRACTOR_VERSION,
                    "items": {}, "cells": {}, "evidence": [], "sheets": [],
                    "warnings": [msg],
                    "unverifiedItems": [{"location": "整份工作簿", "code": "corrupt_xlsx", "reason": msg}],
                    "downgradeGuidance": "请确认文件为未损坏的标准 .xlsx 格式。",
                    "limits": {"blocked": True, "code": "corrupt_xlsx"},
                }

            wb_root = ET.fromstring(_read_zip_member_safe(zf, "xl/workbook.xml", budget))
            rels_root = ET.fromstring(_read_zip_member_safe(zf, "xl/_rels/workbook.xml.rels", budget))
            rel_map = {el.attrib.get("Id", ""): el.attrib.get("Target", "") for el in rels_root}

            calc_pr = wb_root.find(f".//{X_NS}calcPr")
            full_calc_on_load = bool(calc_pr is not None and calc_pr.attrib.get("fullCalcOnLoad") in ("1", "true", "True"))
            # A recalc flag is about cached formula results, not a failure to read literal cells.
            recalc_warning = "工作簿标记了打开时全量重算（fullCalcOnLoad），所有公式缓存值存在过期风险"

            # Shared strings
            shared_strings = []
            if "xl/sharedStrings.xml" in names:
                ss_root = ET.fromstring(_read_zip_member_safe(zf, "xl/sharedStrings.xml", budget))
                for si in ss_root.findall(f"{X_NS}si"):
                    shared_strings.append("".join(t.text or "" for t in si.findall(f".//{X_NS}t")))

            xf_map = _load_xlsx_numfmts(zf, budget)
            sheet_els = wb_root.findall(f".//{X_NS}sheets/{X_NS}sheet")
            all_sheet_names = [el.attrib.get("name", f"Sheet{i+1}") for i, el in enumerate(sheet_els)]

            # Select sheets
            selected_indices = list(range(len(sheet_els)))
            if sheet is not None and str(sheet).strip() != "":
                if isinstance(sheet, int) or (isinstance(sheet, str) and sheet.strip().isdigit()):
                    idx_s = int(sheet)
                    selected_indices = [idx_s] if 0 <= idx_s < len(sheet_els) else []
                else:
                    s_target = str(sheet).strip()
                    selected_indices = [i for i, nm in enumerate(all_sheet_names) if nm == s_target]

            for s_idx in selected_indices:
                if time.monotonic() > budget["deadline"]:
                    limit_hit = "limit_time"
                    break
                s_el = sheet_els[s_idx]
                sname = all_sheet_names[s_idx]
                rel_id = s_el.attrib.get(f"{R_NS}id", "")
                target = rel_map.get(rel_id, "").lstrip("/")
                if target.startswith("../"):
                    warnings.append(f"工作表「{sname}」路径异常，已跳过")
                    continue
                if not target.startswith("xl/"):
                    target = "xl/" + target
                if target not in names:
                    warnings.append(f"工作表「{sname}」部件缺失")
                    continue

                raw_sh = _read_zip_member_safe(zf, target, budget)
                if b"DDELINK" in raw_sh.upper():
                    msg = f"工作表「{sname}」包含 DDE 动态链接，已禁止解析"
                    warnings.append(msg)
                    unverified.append({"location": f"工作表「{sname}」", "code": "dde_blocked", "reason": msg})
                    continue
                sh_root = ET.fromstring(raw_sh)

                merged_refs = [
                    mc.attrib.get("ref", "")
                    for mc in sh_root.findall(f".//{X_NS}mergeCells/{X_NS}mergeCell")
                    if mc.attrib.get("ref")
                ]
                merged_bounds = []
                for mr in merged_refs:
                    mb = _parse_range(mr)
                    if mb:
                        merged_bounds.append((mr, mb))

                # First pass: read grid rows/cells within caps
                raw_grid = {}  # (r_num, c_idx) -> cell_info
                max_r = 0
                max_c = 0
                auto_row = 0
                sheet_truncated = False

                for row_el in sh_root.findall(f".//{X_NS}sheetData/{X_NS}row"):
                    if time.monotonic() > budget["deadline"]:
                        limit_hit = "limit_time"
                        sheet_truncated = True
                        break
                    r_attr = row_el.attrib.get("r", "")
                    r_num = int(r_attr) if r_attr.isdigit() else (auto_row + 1)
                    auto_row = max(auto_row, r_num)
                    if r_num > int(cfg["maxRows"]):
                        limit_hit = "limit_rows"
                        sheet_truncated = True
                        break
                    auto_col = 0
                    for c_el in row_el.findall(f"{X_NS}c"):
                        if len(cells) >= int(cfg["maxCells"]):
                            limit_hit = "limit_cells"
                            sheet_truncated = True
                            break
                        ref = (c_el.attrib.get("r") or "").strip().upper()
                        m_ref = _CELL_REF_RE.fullmatch(ref)
                        if m_ref:
                            c_idx = _col_to_idx(m_ref.group(1))
                            c_row = int(m_ref.group(2))
                        else:
                            c_idx = auto_col
                            c_row = r_num
                            ref = f"{_idx_to_col(c_idx)}{c_row}"
                        auto_col = c_idx + 1
                        if c_idx >= int(cfg["maxCols"]):
                            limit_hit = "limit_cols"
                            sheet_truncated = True
                            continue
                        if range_bounds:
                            rb1, rb2, cb1, cb2 = range_bounds
                            if not (rb1 <= c_row <= rb2 and cb1 <= c_idx <= cb2):
                                continue

                        f_el = c_el.find(f"{X_NS}f")
                        v_el = c_el.find(f"{X_NS}v")
                        formula_txt = (f_el.text or "").strip() if f_el is not None else ""
                        has_formula = f_el is not None
                        ctype = c_el.attrib.get("t", "")
                        style_s = c_el.attrib.get("s", "")
                        num_fmt = xf_map.get(int(style_s), "") if style_s.isdigit() else ""

                        raw_val = ""
                        if ctype == "s":
                            if v_el is not None and (v_el.text or "").isdigit():
                                ss_i = int(v_el.text)
                                raw_val = shared_strings[ss_i] if 0 <= ss_i < len(shared_strings) else ""
                        elif ctype == "inlineStr":
                            raw_val = "".join(t.text or "" for t in c_el.findall(f".//{X_NS}t"))
                        elif ctype == "b":
                            raw_val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                        elif ctype == "e":
                            raw_val = (v_el.text or "#ERROR") if v_el is not None else "#ERROR"
                        else:
                            raw_val = (v_el.text or "") if v_el is not None else ""

                        if raw_val == "" and not has_formula:
                            continue

                        max_r = max(max_r, c_row)
                        max_c = max(max_c, c_idx + 1)
                        raw_grid[(c_row, c_idx)] = {
                            "sheet": sname,
                            "part": target,
                            "coord": ref,
                            "row": c_row,
                            "col": c_idx,
                            "raw": raw_val,
                            "formula": formula_txt,
                            "hasFormula": has_formula,
                            "cached": raw_val if has_formula else "",
                            "ctype": ctype,
                            "numFmt": num_fmt,
                        }
                    if sheet_truncated and limit_hit in ("limit_cells", "limit_time", "limit_rows"):
                        break

                # Build column header map (from header_row) and row label map (col 0)
                col_headers = {}
                row_labels = {}
                for (r_n, c_i), info in raw_grid.items():
                    if r_n == header_row and info["raw"]:
                        col_headers[c_i] = info["raw"][:64]
                    if c_i == 0 and info["raw"]:
                        row_labels[r_n] = info["raw"][:64]

                for (r_n, c_i) in sorted(raw_grid.keys()):
                    info = raw_grid[(r_n, c_i)]
                    col_hdr = col_headers.get(c_i, "")
                    row_lbl = row_labels.get(r_n, "")
                    if key_filter and r_n != header_row:
                        if not any(kf in col_hdr or kf in row_lbl or kf in info["raw"] for kf in key_filter):
                            continue

                    unit_fmt, cur_fmt = infer_unit_from_text_or_fmt(info["numFmt"], col_hdr)
                    if not unit_fmt and row_lbl:
                        u_r, c_r = infer_unit_from_text_or_fmt("", row_lbl)
                        unit_fmt = unit_fmt or u_r
                        cur_fmt = cur_fmt or c_r
                    unit_ref = ""
                    # Check adjacent column (e.g. unit column) in same row if header mentions 单位
                    if not unit_fmt:
                        for uc_i, uh in col_headers.items():
                            if "单位" in uh and (r_n, uc_i) in raw_grid:
                                u_adj, c_adj = infer_unit_from_text_or_fmt("", raw_grid[(r_n, uc_i)]["raw"])
                                if u_adj:
                                    unit_ref = raw_grid[(r_n, uc_i)]["coord"]
                                    unit_fmt = u_adj
                                    cur_fmt = cur_fmt or c_adj
                                    break

                    parsed = parse_number_and_unit(info["raw"], fallback_unit=unit_fmt, fallback_currency=cur_fmt)
                    # Build cell unverified flags
                    reasons = []
                    codes = []
                    merge_ref = _in_merge_range(r_n, c_i, merged_bounds)
                    if merge_ref:
                        codes.append("merged_cell")
                        reasons.append(f"位于合并单元格 {merge_ref}")
                    if info["ctype"] == "e":
                        codes.append("error_value")
                        reasons.append(f"单元格错误值 {info['raw']}")
                    if info["hasFormula"]:
                        if info["cached"] == "":
                            codes.append("missing_cache")
                            reasons.append("公式缺少缓存值，未进行复算")
                        if "!" in info["formula"]:
                            codes.append("cross_sheet_ref")
                            reasons.append("含跨表引用，缓存值未复算核实")
                        f_up = info["formula"].upper()
                        if full_calc_on_load or any(vf in f_up for vf in _VOLATILE_FUNCS):
                            codes.append("stale_cache_risk")
                            reasons.append("公式缓存存在过期风险，须在原表复核")

                    key = f"S:{sname}!{info['coord']}"
                    loc_parts = [f"工作表「{sname}」· {info['coord']}"]
                    if row_lbl and c_i > 0:
                        loc_parts.append(f"{row_lbl}行")
                    if col_hdr and r_n != header_row:
                        loc_parts.append(f"{col_hdr}列")
                    loc = " · ".join(loc_parts)

                    display_text = info["raw"]
                    if parsed and unit_fmt and unit_fmt not in display_text:
                        display_text = f"{info['raw']} {unit_fmt}"
                    if info["hasFormula"] and info["cached"] == "":
                        display_text = f"〔公式无缓存: ={info['formula']}〕"

                    items[key] = (loc, display_text)
                    cell_rec = {
                        **info,
                        "key": key,
                        "location": loc,
                        "display": display_text,
                        "header": col_hdr,
                        "rowLabel": row_lbl,
                        "unit": parsed["unit"] if parsed else unit_fmt,
                        "currency": parsed["currency"] if parsed else cur_fmt,
                        "value": parsed["value"] if parsed else "",
                        "unitRef": unit_ref,
                        "mergedRef": merge_ref,
                        "unverifiedCodes": codes,
                        "unverifiedReason": "；".join(reasons),
                    }
                    cells[key] = cell_rec
                    conf = "unverified" if reasons else ("cached_only" if info["hasFormula"] else "verified_location")
                    evidence.append(make_evidence_record(
                        version_id=version_id, part=target, key=key, location=loc, raw_text=display_text,
                        value=cell_rec["value"], unit=cell_rec["unit"],
                        basis=row_lbl or col_hdr,
                        extract_method="xlsx_xml_formula_cached" if info["hasFormula"] else "xlsx_xml_cell",
                        confidence=conf,
                        unverified_reason=cell_rec["unverifiedReason"],
                        extra={
                            "sheet": sname, "coord": info["coord"],
                            "formula": info["formula"], "cached": info["cached"],
                            "hasFormula": info["hasFormula"], "numFmt": info["numFmt"],
                            "header": col_hdr, "rowLabel": row_lbl,
                            "unverifiedCodes": codes,
                        },
                    ))
                    if reasons:
                        unverified.append({
                            "key": key, "location": loc, "codes": codes,
                            "reason": "；".join(reasons),
                        })

                sheets_meta.append({
                    "name": sname, "index": s_idx, "part": target,
                    "maxRow": max_r, "maxCol": max_c,
                    "mergedCells": merged_refs[:40],
                    "truncated": sheet_truncated,
                })

            if limit_hit:
                lmsg = {
                    "limit_rows": f"工作表行数超过上限（{cfg['maxRows']} 行），超出部分未提取",
                    "limit_cols": f"工作表列数超过上限（{cfg['maxCols']} 列），超出部分未提取",
                    "limit_cells": f"单元格总数超过上限（{cfg['maxCells']} 格），超出部分未提取",
                    "limit_time": f"工作簿解析超过时间上限（{cfg['maxSeconds']} 秒），已截断",
                }.get(limit_hit, f"达到解析安全上限（{limit_hit}），已截断")
                warnings.append(lmsg)
                unverified.append({"location": "工作簿范围", "code": limit_hit, "reason": lmsg})
                downgrade = "工作簿超出自动提取范围上限，请通过指定工作表/范围缩小核对范围，或在电脑端核对原件。"

    except PermissionError:
        msg = "工作簿 XML 包含禁止的文档类型声明（DOCTYPE/ENTITY），已拒绝解析"
        return {
            "ok": False, "extractorVersion": EXTRACTOR_VERSION,
            "items": {}, "cells": {}, "evidence": [], "sheets": [],
            "warnings": [msg],
            "unverifiedItems": [{"location": "整份工作簿", "code": "doctype_rejected", "reason": msg}],
            "downgradeGuidance": "请检查文件来源并使用标准办公软件重新保存。",
            "limits": {"blocked": True, "code": "doctype_rejected"},
        }
    except TimeoutError:
        msg = f"工作簿解析超过时间上限（{cfg['maxSeconds']} 秒），已中止"
        warnings.append(msg)
        unverified.append({"location": "整份工作簿", "code": "limit_time", "reason": msg})
        downgrade = "请缩小工作表或单元格范围后重试。"
    except ValueError as exc:
        code = str(exc)
        msg = f"工作簿解压体积或部件数超出安全上限（{code}），已拒绝继续提取"
        return {
            "ok": False, "extractorVersion": EXTRACTOR_VERSION,
            "items": {}, "cells": {}, "evidence": [], "sheets": [],
            "warnings": [msg],
            "unverifiedItems": [{"location": "整份工作簿", "code": code, "reason": msg}],
            "downgradeGuidance": "请检查是否存在异常压缩数据，或拆分小表后重新登记。",
            "limits": {"blocked": True, "code": code, "totalDecompressedBytes": budget["totalBytes"]},
        }
    except (BadZipFile, KeyError, ET.ParseError, OSError):
        msg = "Excel 工作簿无法读取或结构损坏"
        return {
            "ok": False, "extractorVersion": EXTRACTOR_VERSION,
            "items": {}, "cells": {}, "evidence": [], "sheets": [],
            "warnings": [msg],
            "unverifiedItems": [{"location": "整份工作簿", "code": "corrupt_xlsx", "reason": msg}],
            "downgradeGuidance": "请确认文件为未加密的标准 .xlsx 文件。",
            "limits": {"blocked": True, "code": "corrupt_xlsx"},
        }

    return {
        "ok": True,
        "extractorVersion": EXTRACTOR_VERSION,
        "items": items,
        "cells": cells,
        "evidence": evidence,
        "sheets": sheets_meta,
        "sheetNames": [s["name"] for s in sheets_meta],
        "extractionWarnings": list(dict.fromkeys(warnings)),
        "warnings": ([recalc_warning] if full_calc_on_load and any(
            cell["hasFormula"] for cell in cells.values()) else []) + list(dict.fromkeys(warnings)),
        "unverifiedItems": unverified,
        "downgradeGuidance": downgrade,
        "limits": {
            "partsRead": budget["parts"],
            "totalDecompressedBytes": budget["totalBytes"],
            "limitHit": limit_hit,
            "maxRows": cfg["maxRows"],
            "maxCols": cfg["maxCols"],
            "maxCells": cfg["maxCells"],
        },
    }


def _format_cell_delta(old_cell, new_cell):
    """Format numeric change between two Excel cells using Decimal, preserving units."""
    old_txt = (old_cell or {}).get("display", "")
    new_txt = (new_cell or {}).get("display", "")
    old_u = (old_cell or {}).get("unit", "")
    new_u = (new_cell or {}).get("unit", "")
    a = parse_number_and_unit(old_txt, fallback_unit=old_u)
    b = parse_number_and_unit(new_txt, fallback_unit=new_u)
    if not a or not b:
        return ""
    if a["rawToken"] == b["rawToken"] and a["unit"] == b["unit"]:
        return ""
    label = f"{old_txt} → {new_txt}"
    # Same unit direct delta
    if a["unit"] == b["unit"]:
        delta = b["decimal"] - a["decimal"]
        if delta:
            u_str = " 个百分点" if a["unit"] == "%" else a["unit"]
            label += ("，增加 " if delta > 0 else "，减少 ") + _fmt_dec(abs(delta)) + u_str
    elif a["unit"] in _MONEY_UNIT_SCALE and b["unit"] in _MONEY_UNIT_SCALE and (a["currency"] or "CNY") == (b["currency"] or "CNY"):
        norm_a = a["decimal"] * _MONEY_UNIT_SCALE[a["unit"]]
        norm_b = b["decimal"] * _MONEY_UNIT_SCALE[b["unit"]]
        delta = norm_b - norm_a
        if delta:
            label += ("，折合增加 " if delta > 0 else "，折合减少 ") + _fmt_dec(abs(delta)) + "元"
    return label[:300]


def _fmt_dec(d):
    s = format(d.normalize(), "f") if d != 0 else "0"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def compare_xlsx(first_path, second_path, *, first_version_id="", second_version_id="", limits=None):
    """Compare two .xlsx retained snapshots cell-by-cell, catching value changes AND formula-only changes."""
    ea = extract_xlsx_evidence(first_path, version_id=first_version_id, limits=limits)
    eb = extract_xlsx_evidence(second_path, version_id=second_version_id, limits=limits)
    warnings = list(dict.fromkeys((ea.get("warnings") or []) + (eb.get("warnings") or [])))
    unverified = list(ea.get("unverifiedItems") or []) + list(eb.get("unverifiedItems") or [])
    ca, cb = ea.get("cells") or {}, eb.get("cells") or {}

    changes = []
    lines = []
    size = 0
    for key in dict.fromkeys([*ca, *cb]):
        cell_a = ca.get(key)
        cell_b = cb.get(key)
        val_a = cell_a["display"] if cell_a else None
        val_b = cell_b["display"] if cell_b else None
        f_a = cell_a["formula"] if (cell_a and cell_a["hasFormula"]) else ""
        f_b = cell_b["formula"] if (cell_b and cell_b["hasFormula"]) else ""
        formula_changed = (f_a != f_b)
        value_changed = (val_a != val_b)
        if not value_changed and not formula_changed:
            continue

        loc = (cell_b or cell_a)["location"]
        numbers = _format_cell_delta(cell_a, cell_b) if (cell_a and cell_b and value_changed) else ""
        note_bits = []
        if formula_changed and not value_changed:
            note_bits.append(f"公式文本变化（={f_a or '无'} → ={f_b or '无'}），但缓存值未变，须人工复核复算结果")
            warnings.append(f"{loc} 公式文本变化但缓存值未变，须人工复核")
        elif formula_changed:
            note_bits.append(f"公式变化：={f_a or '无'} → ={f_b or '无'}")
        unv_r = (cell_b or {}).get("unverifiedReason") or (cell_a or {}).get("unverifiedReason") or ""
        if unv_r:
            note_bits.append("未核原因：" + unv_r)

        size += len(val_a or "") + len(val_b or "") + len(f_a) + len(f_b)
        if size > 140000 or len(changes) >= 500:
            warnings.append("差异输出达到上限，剩余单元格未展示")
            break

        cats = classify_change_categories(
            val_a or "", val_b or "", key=key, part=(cell_b or cell_a)["part"],
            formula_changed=formula_changed, unverified=bool(unv_r),
        )
        changes.append({
            "key": key,
            "location": loc,
            "beforeLocation": cell_a["location"] if cell_a else "",
            "afterLocation": cell_b["location"] if cell_b else "",
            "sheet": (cell_b or cell_a)["sheet"],
            "coord": (cell_b or cell_a)["coord"],
            "before": val_a,
            "after": val_b,
            "beforeFormula": f_a,
            "afterFormula": f_b,
            "formulaChanged": formula_changed,
            "cacheUnchangedWarning": bool(formula_changed and not value_changed),
            "numbers": numbers,
            "note": "；".join(note_bits),
            "unverifiedReason": unv_r,
            "categories": cats,
        })
        lines.extend([
            f"{loc} {numbers or ('；'.join(note_bits))}".strip(),
            "-" + (val_a if val_a is not None else "〔无〕") + (f" [={f_a}]" if f_a else ""),
            "+" + (val_b if val_b is not None else "〔无〕") + (f" [={f_b}]" if f_b else ""),
        ])

    warnings = list(dict.fromkeys(warnings))
    if not ca and not cb:
        warnings.append("没有可比较的表格单元格")
    coverage = (
        f"登记文件 · Excel 只读工作表单元格与公式文本 · 对照 {len(ca)} 格，目标 {len(cb)} 格。"
        "仅读取文件内保存的单元格原值、公式文本与缓存值，禁止执行宏、访问外链或将缓存冒充复算值，样式/图表/条件格式未比较，须人工复核。"
    )
    if warnings:
        coverage += " 需人工核查。" + "。".join(warnings)
    return {
        "extractorVersion": EXTRACTOR_VERSION,
        "lines": lines,
        "coverage": coverage,
        "changes": changes,
        "warnings": warnings,
        "unverifiedItems": unverified[:200],
        "downgradeGuidance": ea.get("downgradeGuidance") or eb.get("downgradeGuidance") or "",
        "limits": {"first": ea.get("limits"), "second": eb.get("limits")},
        "summary": "已定位表格变化" if changes else ("无法判断，请人工核查" if warnings else "仅提取范围内单元格与公式一致"),
    }


# ==================== 39-04 跨文件对照（Word <-> Excel / 留存版本） ====================
def _extract_generic_for_cross(path, version_id="", limits=None):
    """Extract normalized key -> record map from .xlsx, .docx, or .txt/.md."""
    path = Path(path)
    suf = path.suffix.lower()
    if suf == ".xlsx":
        res = extract_xlsx_evidence(path, version_id=version_id, limits=limits)
        return {
            "kind": "xlsx",
            "records": {e["key"]: e for e in res.get("evidence") or []},
            "cells": res.get("cells") or {},
            "warnings": res.get("warnings") or [],
            "unverifiedItems": res.get("unverifiedItems") or [],
        }
    from agentchat_comparison import extract as comp_extract
    items, _, warnings = comp_extract(path)
    extra = extract_docx_extra_parts(path, version_id=version_id, limits=limits) if suf == ".docx" else {}
    all_items = dict(items)
    all_items.update(extra.get("items") or {})
    records = {}
    for k, (loc, txt) in all_items.items():
        parsed = parse_number_and_unit(txt)
        hints = infer_basis_hints(txt)
        records[k] = make_evidence_record(
            version_id=version_id,
            part="word/document.xml" if suf == ".docx" and not k.startswith(("H", "F", "CM")) else ("text" if suf in (".txt", ".md") else "word/extra"),
            key=k, location=loc, raw_text=txt,
            value=parsed["value"] if parsed else "",
            unit=parsed["unit"] if parsed else "",
            basis=hints.get("scope") or "",
            extract_method="docx_xml" if suf == ".docx" else "utf8_line",
            confidence="verified_location",
            extra={"currency": parsed["currency"] if parsed else hints.get("currency", ""), "basisHints": hints},
        )
    return {
        "kind": "docx" if suf == ".docx" else "text",
        "records": records,
        "cells": {},
        "warnings": list(dict.fromkeys(warnings + (extra.get("warnings") or []))),
        "unverifiedItems": extra.get("unverifiedItems") or [],
    }


def _normalize_money_decimal(dec_val, unit, currency):
    """Normalize money units (亿元/万元/千元/元) to 元 using Decimal fixed-point arithmetic."""
    cur = currency or "CNY"
    if unit in _MONEY_UNIT_SCALE:
        return dec_val * _MONEY_UNIT_SCALE[unit], "元", cur
    return dec_val, unit, cur


def _basis_dict(explicit_basis, text_hints):
    """Build normalized basis dictionary separating tax, timePoint, currency, scope."""
    out = {"tax": "", "timePoint": "", "currency": "", "scope": ""}
    if isinstance(text_hints, dict):
        for k in out:
            if text_hints.get(k):
                out[k] = str(text_hints[k]).strip()
    if isinstance(explicit_basis, dict):
        for k in out:
            if explicit_basis.get(k) is not None and str(explicit_basis.get(k)).strip():
                out[k] = str(explicit_basis[k]).strip()
    elif isinstance(explicit_basis, str) and explicit_basis.strip():
        eb = explicit_basis.strip()
        eh = infer_basis_hints(eb)
        for k in out:
            if eh.get(k):
                out[k] = eh[k]
        if not any(eh.values()):
            out["scope"] = eb
    return out


def cross_file_compare(left_path, right_path, mappings, *, left_version_id="", right_version_id="", limits=None):
    """Compare selected fields across two retained files (e.g., Word body vs Excel source cells).

    - Uses Decimal fixed-point unit unification while preserving original numbers.
    - Separates tax / timePoint / currency / scope (总额 vs 分项):
      * Same value with different basis -> status='basis_conflict', passed=False.
      * Unconfirmed basis -> status='needs_basis_confirmation', passed=False.
    - Detects field-label mismatch (e.g., Word citing 工程费 as 总投资) and points back to matching Excel cell.
    """
    left_doc = _extract_generic_for_cross(left_path, version_id=left_version_id, limits=limits)
    right_doc = _extract_generic_for_cross(right_path, version_id=right_version_id, limits=limits)

    results = []
    for idx, mp in enumerate(mappings or [], 1):
        if not isinstance(mp, dict):
            continue
        lkey = str(mp.get("leftKey") or "").strip()
        rkey = str(mp.get("rightKey") or "").strip()
        label = str(mp.get("label") or mp.get("targetField") or mp.get("field") or "").strip()
        lrec = left_doc["records"].get(lkey)
        rrec = right_doc["records"].get(rkey)

        if not lrec or not rrec:
            results.append({
                "index": idx, "label": label, "leftKey": lkey, "rightKey": rkey,
                "status": "missing_location", "passed": False,
                "reason": "未在留存版本中找到对应定位，无法自动核对，请人工确认位置（严禁编造页码或坐标）",
                "left": lrec, "right": rrec,
            })
            continue

        lp = parse_number_and_unit(lrec["rawText"], fallback_unit=lrec.get("unit", ""), fallback_currency=lrec.get("currency", ""))
        rp = parse_number_and_unit(rrec["rawText"], fallback_unit=rrec.get("unit", ""), fallback_currency=rrec.get("currency", ""))

        l_hints = infer_basis_hints(lrec["rawText"] + " " + label)
        r_text_full = " ".join(filter(None, [rrec.get("rowLabel", ""), rrec.get("header", ""), rrec["rawText"]]))
        r_hints = infer_basis_hints(r_text_full)
        l_basis = _basis_dict(mp.get("leftBasis"), l_hints)
        r_basis = _basis_dict(mp.get("rightBasis"), r_hints)
        if lp and lp.get("currency") and not l_basis["currency"]:
            l_basis["currency"] = lp["currency"]
        if rp and rp.get("currency") and not r_basis["currency"]:
            r_basis["currency"] = rp["currency"]

        basis_confirmed = bool(mp.get("basisConfirmed"))
        basis_conflicts = []
        for dim, dim_lbl in (("tax", "含税口径"), ("currency", "币种"), ("timePoint", "时点"), ("scope", "总额/分项口径")):
            lv, rv = l_basis[dim], r_basis[dim]
            if lv and rv and lv != rv:
                basis_conflicts.append(f"{dim_lbl}不一致（左：{lv} vs 右：{rv}）")

        # Also check if caller specified a targetField/label (e.g. 总投资) that conflicts with right cell's rowLabel/header (e.g. 工程费)
        suggested_source = None
        if right_doc["kind"] == "xlsx":
            target_scope = label or l_basis.get("scope", "")
            r_row_lbl = (rrec.get("rowLabel") or "").strip()
            r_hdr = (rrec.get("header") or "").strip()
            if target_scope and r_row_lbl and target_scope != r_row_lbl and target_scope not in r_row_lbl:
                # Search Excel sheet for the true cell matching target_scope (e.g. 总投资)
                for ck, cinfo in right_doc["cells"].items():
                    if ck == rkey:
                        continue
                    if (target_scope in (cinfo.get("rowLabel") or "") or target_scope in (cinfo.get("header") or "")) and cinfo.get("value"):
                        suggested_source = {
                            "key": ck, "sheet": cinfo["sheet"], "coord": cinfo["coord"],
                            "location": cinfo["location"], "rawText": cinfo["display"],
                            "value": cinfo["value"], "unit": cinfo["unit"],
                            "rowLabel": cinfo["rowLabel"], "header": cinfo["header"],
                        }
                        break
                if suggested_source and not any("总额/分项" in bc for bc in basis_conflicts):
                    basis_conflicts.append(f"字段归属冲突（正文指向「{target_scope}」，引用单元格实为「{r_row_lbl}」）")
            # Also detect if Word value matches a DIFFERENT labeled row in Excel (e.g. Word wrote 1280 for 总投资, while Excel has 工程费=1280 and 总投资=1320)
            if lp and target_scope and not suggested_source:
                l_norm_tmp, _, l_cur_tmp = _normalize_money_decimal(lp["decimal"], lp["unit"], lp["currency"])
                for ck, cinfo in right_doc["cells"].items():
                    if ck == rkey or not cinfo.get("value"):
                        continue
                    cp = parse_number_and_unit(cinfo["display"], fallback_unit=cinfo["unit"], fallback_currency=cinfo["currency"])
                    if not cp:
                        continue
                    c_norm, _, c_cur = _normalize_money_decimal(cp["decimal"], cp["unit"], cp["currency"])
                    if c_norm == l_norm_tmp and c_cur == l_cur_tmp and (cinfo.get("rowLabel") or "") != target_scope:
                        suggested_source = {
                            "key": ck, "sheet": cinfo["sheet"], "coord": cinfo["coord"],
                            "location": cinfo["location"], "rawText": cinfo["display"],
                            "value": cinfo["value"], "unit": cinfo["unit"],
                            "rowLabel": cinfo["rowLabel"], "header": cinfo["header"],
                            "matchNote": f"正文数值与工作表「{cinfo['sheet']}」{cinfo['coord']}（{cinfo['rowLabel']}）一致，疑似误引分项",
                        }
                        break

        unv_reasons = [r for r in (lrec.get("unverifiedReason"), rrec.get("unverifiedReason")) if r]

        if not lp or not rp:
            results.append({
                "index": idx, "label": label, "leftKey": lkey, "rightKey": rkey,
                "status": "non_numeric", "passed": False,
                "reason": "至少一侧未提取到可比对数值，需人工核对原文",
                "left": lrec, "right": rrec, "leftBasis": l_basis, "rightBasis": r_basis,
                "suggestedSource": suggested_source,
            })
            continue

        lnorm, l_norm_u, l_cur = _normalize_money_decimal(lp["decimal"], lp["unit"], l_basis["currency"] or lp["currency"])
        rnorm, r_norm_u, r_cur = _normalize_money_decimal(rp["decimal"], rp["unit"], r_basis["currency"] or rp["currency"])

        unit_compatible = (l_norm_u == r_norm_u) and (l_cur == r_cur)
        delta_norm = (lnorm - rnorm) if unit_compatible else None
        numeric_equal = bool(unit_compatible and delta_norm == 0)

        if not unit_compatible:
            status = "unit_or_currency_mismatch"
            passed = False
            reason = f"量纲或币种不可直接折算（左：{lp['value']}{lp['unit']} {l_cur} vs 右：{rp['value']}{rp['unit']} {r_cur}）"
        elif basis_conflicts:
            status = "basis_conflict"
            passed = False
            reason = "同值异口径或归属冲突，不得判通过：" + "；".join(basis_conflicts)
        elif not numeric_equal:
            status = "value_mismatch"
            passed = False
            diff_str = _fmt_dec(abs(delta_norm)) + l_norm_u
            reason = f"数值不一致（左：{lrec['rawText']} vs 右：{rrec['rawText']}，差额 {diff_str}）"
            if suggested_source and suggested_source.get("matchNote"):
                reason += "；" + suggested_source["matchNote"]
        elif unv_reasons:
            status = "unverified_evidence"
            passed = False
            reason = "数值相符但来源存在未核项，不得自动通过：" + "；".join(unv_reasons)
        elif not basis_confirmed:
            # 39-04: 口径未确认时禁止仅按数字自动通过
            explicit_same = bool(
                (l_basis["tax"] and l_basis["tax"] == r_basis["tax"])
                and (l_basis["scope"] and l_basis["scope"] == r_basis["scope"])
                and (l_basis["currency"] == r_basis["currency"])
            )
            if explicit_same:
                status = "matched"
                passed = True
                reason = "十进制定点统一量纲后数值与显式业务口径一致（已保留原数）"
            else:
                status = "needs_basis_confirmation"
                passed = False
                reason = "数值统一量纲后一致，但含税/时点/总额分项口径尚未人工确认，禁止仅按数字自动通过"
        else:
            status = "matched"
            passed = True
            reason = "十进制定点统一量纲后数值一致且业务口径已确认（已保留原数）"

        results.append({
            "index": idx,
            "label": label,
            "leftKey": lkey,
            "rightKey": rkey,
            "status": status,
            "passed": passed,
            "reason": reason,
            "left": {
                "versionId": left_version_id, "key": lkey, "location": lrec["location"],
                "rawText": lrec["rawText"], "originalValue": lp["value"], "originalUnit": lp["unit"],
                "normalizedValue": _fmt_dec(lnorm), "normalizedUnit": l_norm_u, "currency": l_cur,
            },
            "right": {
                "versionId": right_version_id, "key": rkey, "location": rrec["location"],
                "rawText": rrec["rawText"], "originalValue": rp["value"], "originalUnit": rp["unit"],
                "normalizedValue": _fmt_dec(rnorm), "normalizedUnit": r_norm_u, "currency": r_cur,
                "sheet": rrec.get("sheet", ""), "coord": rrec.get("coord", ""),
                "rowLabel": rrec.get("rowLabel", ""), "header": rrec.get("header", ""),
                "formula": rrec.get("formula", ""),
            },
            "delta": _fmt_dec(delta_norm) if delta_norm is not None else "",
            "deltaUnit": l_norm_u if unit_compatible else "",
            "leftBasis": l_basis,
            "rightBasis": r_basis,
            "basisConflicts": basis_conflicts,
            "suggestedSource": suggested_source,
        })

    return {
        "extractorVersion": EXTRACTOR_VERSION,
        "leftVersionId": left_version_id,
        "rightVersionId": right_version_id,
        "results": results,
        "allPassed": bool(results) and all(r["passed"] for r in results),
        "warnings": list(dict.fromkeys(left_doc["warnings"] + right_doc["warnings"])),
        "unverifiedItems": (left_doc["unverifiedItems"] + right_doc["unverifiedItems"])[:100],
    }

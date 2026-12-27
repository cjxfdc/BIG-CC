"""Bounded positional comparison of retained text. No attempt to render Word layout."""
import re
from decimal import Decimal
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
LIMIT = 8 * 1024 * 1024
_CURRENCY = r"(?:(?:US|HK|NT|CN)\s*[$￥¥]|[$￥¥€£₩₽฿]|(?:RMB|CNY|USD|EUR|GBP|JPY|HKD)(?=\s*[\d+\-−﹣－(（]))"
NUMBER = re.compile(
    r"(?<![\d.])"
    r"(?:"
    r"[(\（]\s*(?:" + _CURRENCY + r"\s*)?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:万元|亿元|元|%|吨|天|件|USD|CNY|RMB|EUR|GBP|JPY|HKD)?\s*[)\）]"
    r"|"
    r"(?:[-+−﹣－]\s*(?:" + _CURRENCY + r"\s*)?|(?:" + _CURRENCY + r"\s*)[-+−﹣－]\s*|(?:" + _CURRENCY + r"\s*))?"
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:万元|亿元|元|%|吨|天|件|USD|CNY|RMB|EUR|GBP|JPY|HKD)?"
    r")",
    re.IGNORECASE,
)


def paragraph(node):
    values = {W+"tab": "\t", W+"br": "\n", W+"cr": "\n"}
    return "".join((n.text or "") if n.tag == W+"t" else values.get(n.tag, "") for n in node.iter())


def extract(path):
    """Return key -> (location, text), shape, and explicit exclusions."""
    items, shape, warnings = {}, [], []
    if path.suffix in (".txt", ".md"):
        if path.stat().st_size > LIMIT:
            return {}, [], ["文本超过 8 MiB，未提取"]
        try:
            lines = path.read_text("utf-8-sig").split("\n")
        except UnicodeError:
            return {}, [], ["非 UTF-8，未提取"]
        if len(lines) > 20000:
            warnings.append("文本仅比较前 20000 行")
        for i, text in enumerate(lines[:20000], 1):
            items[f"L{i}"] = (f"第 {i} 行", text)
        return items, [len(lines)], warnings
    if path.suffix != ".docx":
        return {}, [], ["格式不支持文本提取"]
    try:
        with ZipFile(path) as z:
            part = z.getinfo("word/document.xml")
            if part.file_size > LIMIT:
                return {}, [], ["正文 XML 超过 8 MiB，未提取"]
            with z.open(part) as fh:
                raw = fh.read(LIMIT + 1)
            if len(raw) > LIMIT:
                return {}, [], ["正文 XML 超过 8 MiB，未提取"]
        if b"<!DOCTYPE" in raw.replace(b"\x00",b"").upper():
            return {}, [], ["含文档类型声明，未提取"]
        body = ET.fromstring(raw).find(W+"body")
        if body is None:
            return {}, [], ["未找到 Word 正文"]
    except (BadZipFile, KeyError, RuntimeError, ValueError, ET.ParseError, LookupError):
        return {}, [], ["Word 正文无法读取"]
    complex_tags = {W+k for k in ("ins", "del", "moveFrom", "moveTo", "fldChar", "fldSimple",
                                   "sdt", "txbxContent", "altChunk", "drawing", "object")}
    if any(n.tag in complex_tags for n in body.iter()):
        warnings.append("含修订、域或嵌入内容，提取文字仅供定位")
    p = t = 0
    for part in body:
        if len(items) >= 20000:
            warnings.append("仅处理前 20000 个文本位置")
            break
        if part.tag == W+"p":
            p += 1
            items[f"P{p}"] = (f"正文第 {p} 段", paragraph(part))
            shape.append("p")
        elif part.tag == W+"tbl":
            t += 1
            grid = [[cell for cell in row.findall(W+"tc")] for row in part.findall(W+"tr")]
            if (not grid or not grid[0] or any(len(r) != len(grid[0]) for r in grid)
                    or any(n.tag in (W+"vMerge", W+"gridSpan", W+"hMerge", W+"gridBefore", W+"gridAfter")
                           or (n is not part and n.tag == W+"tbl") for n in part.iter())):
                warnings.append(f"表 {t} 存在合并、嵌套或不规则行列，跳过该表")
                continue
            if len(grid)*len(grid[0]) + len(items) > 20000:
                warnings.append(f"表 {t} 超出位置上限，跳过该表")
                continue
            rows = [["\n".join(map(paragraph, cell.findall(W+"p"))) for cell in row] for row in grid]
            # Header/row-key changes make alignment ambiguous even with unchanged dimensions.
            shape.append((len(rows), len(rows[0]), rows[0] if len(rows)>1 else [],
                          [r[0] for r in rows] if len(rows[0])>1 else []))
            for i, row in enumerate(rows, 1):
                for j, value in enumerate(row, 1):
                    name = f"表 {t} · 第 {i} 行第 {j} 列"
                    if j > 1:
                        name += " · " + row[0][:32] + "行"
                    if i > 1:
                        name += " · " + rows[0][j-1][:32] + "列"
                    items[f"T{t}R{i}C{j}"] = (name, value)
        elif part.tag != W+"sectPr":
            warnings.append("存在未提取的非标准正文结构")
    return items, shape, list(dict.fromkeys(warnings))


def _parse_signed_amount(token):
    s = token.strip()
    accounting_neg = (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）"))
    if accounting_neg:
        s = s[1:-1].strip()
    m = re.fullmatch(
        r"(?i)(?:([-+−﹣－])\s*)?(?:" + _CURRENCY + r"\s*)?(?:([-+−﹣－])\s*)?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(.*)",
        s,
    )
    if not m:
        return None
    s1, s2, digits, unit = m.groups()
    if s1 and s2:
        return None
    sign = "-" if accounting_neg or (s1 or s2) in ("-", "−", "﹣", "－") else ""
    return sign + digits.replace(",", ""), unit.strip()


def number_change(old, new):
    before, after = [NUMBER.findall(s) for s in (old, new)]
    if before == after or not (before or after):
        return ""
    label = "、".join(before[:10]) + " → " + "、".join(after[:10])
    if len(before) == len(after) == 1:
        a, b = _parse_signed_amount(before[0]), _parse_signed_amount(after[0])
        if a and b and a[1] == b[1] and max(len(a[0]), len(b[0])) < 25:
            delta = Decimal(b[0]) - Decimal(a[0])
            if delta:
                label += ("，增加 " if delta > 0 else "，减少 ") + str(abs(delta)) + (" 个百分点" if a[1]=="%" else a[1])
    return label[:300]


def compare(paths, delivery):
    (a, sa, wa), (b, sb, wb) = map(extract, paths)
    warnings = list(dict.fromkeys(wa + wb))
    if sa != sb:
        warnings.append("行列、标题或段落结构变化，按位置展示，无法可靠对齐")
    if not a and not b:
        warnings.append("没有可比较的文本")
    changes, lines, size = [], [], 0
    for key in dict.fromkeys([*a, *b]):
        if (wa or wb) and (key not in a or key not in b):
            continue  # An excluded table or truncated input is not a deletion.
        if key in a and key in b and a[key][1] == b[key][1]:
            continue
        label = (b.get(key) or a[key])[0]
        old, new = a.get(key, ("", None))[1], b.get(key, ("", None))[1]
        size += len(old or "") + len(new or "")
        if size > 140000 or len(changes) >= 500:
            warnings.append("差异输出达到上限，剩余位置未展示")
            break
        numbers = number_change(old or "", new or "")
        changes.append(dict(key=key, location=label, before=old, after=new, numbers=numbers))
        lines.extend([label+" "+numbers, "-"+(old if old is not None else "〔无〕"), "+"+(new if new is not None else "〔无〕")])
    word = paths[0].suffix == ".docx"
    scope = ("群内交付正文" if delivery else "登记文件") + (" · Word 顶层段落和普通表格单元格" if word else " · UTF-8 文本行")
    excluded = "未比较页眉页脚、图件、格式样式、批注、修订语义及其他部件，须人工复核。" if word else "仅核对提取文字，换行编码和格式未比较。"
    coverage = f"{scope} · 对照 {len(a)} 处，目标 {len(b)} 处。{excluded}"
    if warnings:
        coverage += " 需人工核查。" + "。".join(warnings)
    return dict(lines=lines, coverage=coverage, changes=changes, warnings=warnings,
                summary="已定位文本变化" if changes else ("无法判断，请人工核查" if warnings else "仅提取范围内文字一致"))

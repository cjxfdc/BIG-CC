"""Resolve amounts at retained offsets, shared by independent checks and issue closure."""
from dataclasses import dataclass, replace
from decimal import localcontext
import re

from agentchat_office_evidence import _AMOUNT_RE, _MONEY_UNIT_SCALE, parse_number_and_unit


_SCOPE_KEYWORDS = (
    "增值税及附加", "增值税税金及附加", "增值税附加", "增值税及附加税费", "税金及附加",
    "借款本金偿还", "借款利息支付", "借款本金", "借款利息", "贷款本金", "贷款利息",
    "建设期贷款利息", "建筑安装工程费", "工程建设其他费",
    "总投资", "静态投资", "动态投资", "工程费", "建筑工程费", "安装工程费", "建安费",
    "设备购置费", "设备费", "工程建设其他费用", "其他费用", "预备费", "基本预备费", "涨价预备费",
    "建设期利息", "资本金", "流动资金", "铺底流动资金", "贷款", "借款", "自筹资金",
    "合同总价", "签约合同价", "小计", "合计", "总计", "税额", "税费", "增值税",
    "运费", "单价", "利润", "净利润", "营业收入", "年均收入", "运营成本",
    "管理费", "财务费", "征地拆迁费", "勘察设计费",
)
_SCOPE = re.compile("|".join(sorted(_SCOPE_KEYWORDS, key=len, reverse=True)))
_GENERIC = {"金额", "数值", "价格", "费用", "数字", "数额", "价款", "款项", "指标", "数量"}
_TAX = re.compile(r"不含(?:增值)?税|未含税|未税|除税|含(?:增值)?税|税前|税后")
_PHASE = re.compile(r"第?([一二三四五六七八九十百两\d]+)期")
_PERIOD = re.compile(r"(?:19|20)\d\d年(?:度|[01]?\d月)?")
_HISTORIC = re.compile(r"此前|之前|曾经|最初|原方案|旧方案|原先|原来|原始|原有|原定|原核定|原批准|原批复|原值|原为|原是|原系|原计|"
                       r"上轮|上次|前次|上期|去年|上年|上版|旧版?|历史|曾为|曾经|调整前|变更前|修改前|先前|原(?=总|合同|工程|投资|含税|不含税)")
_CHANGE = (r"(?:调[整增减]|[上下]调|核[增减定]|修改|修订|修正|更正|变更|改列|重列|核实|审定|确定|核准|更新|替换|改|换|减|增|降|升|变)"
           r"(?:为|至|到|成)")
_CURRENT = re.compile(r"最新|现经|重新|新方案|现行|实际生效|现(?=总|合同|工程|投资|含税|不含税)|目前|当前|本次|本期|现值|现为|现是|现调整|最终|调整后|变更后|修改后|" + _CHANGE)
_UNCERTAIN = re.compile(r"计划调整|拟(?:将|定|改|调整|上调|下调)|暂定|暂为|待定|误填|错误|有误|失效|无效|未通过|已撤回|未生效|尚未|未获|未批|并非|不是|不得|"
                        r"不应|不超过|不低于|至少|上限|下限|建议|目标值|预计调整|作废|取消|不采用|尚待|"
                        r"未经(?:审核|批准|确认)|仅供参考|暂估|暂按|估计约|大约|约(?:为|计)?\s*$|拟议|备选|否决|撤销|不生效")
_DENIED = re.compile(r"(?:不是|并非|而非|不为)\s*$")
_PARALLEL = re.compile(r"(?:分别|依次|各自|各)\s*(?:为|是|约为?|达到?|计为?|[:：=])")
_JOIN = re.compile(r"[、，,]|以及|和|与|及")
_BREAK = re.compile(r"[。；;！!？?\r\n]")
_GROUP = re.compile(r"(?<=\d)，(?=\d{3}(?:\D|$))")
_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
_LIMIT = 256


def normalize(text):
    # One-to-one transformation only: quotation offsets always refer to the retained string.
    return _GROUP.sub(",", text).translate(str.maketrans("０１２３４５６７８９．", "0123456789."))


def _phase_id(value):
    if value.isdigit():
        return value.lstrip("0") or "0"
    digits = "零一二三四五六七八九"
    value = value.replace("两", "二")
    if len(value) == 1 and value in digits:
        return str(digits.index(value))
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        tens, ones = value.split("十")
        return str(10 * digits.index(tens or "一") + digits.index(ones or "零"))
    return value


def _single(values):
    choices = set(filter(None, values))
    return next(iter(choices)) if len(choices) == 1 else "?" if choices else ""


@dataclass(frozen=True)
class Subject:
    name: str = ""
    tax: str = ""
    phase: str = ""
    period: str = ""

    def merge(self, other):
        return Subject(*(_single(pair) for pair in zip(self.parts(), other.parts())))

    def parts(self):
        return self.name, self.tax, self.phase, self.period

    def label(self):
        return self.period + (f"第{self.phase}期" if self.phase else "") + self.tax + self.name

    def accepts(self, actual):
        return ("?" not in self.parts() and "?" not in actual.parts()
                and all(not t or t == v for t, v in zip(self.parts(), actual.parts())))


def subject(text, *, fallback=False):
    s = re.sub(r"\s+", "", normalize(text))
    tax = _single("不含税" if t.startswith(("不", "未", "除")) else "含税" if t.startswith("含") else t
                  for t in _TAX.findall(s))
    phase = _single(_phase_id(t) for t in _PHASE.findall(s))
    period = _single(_PERIOD.findall(s))
    name = _single(_SCOPE.findall(_TAX.sub("", s)))
    if not name and fallback:
        rest = _PERIOD.sub("", _PHASE.sub("", _TAX.sub("", s)))
        rest = _CURRENT.sub("", _HISTORIC.sub("", rest))
        rest = re.sub(r"^(?:其中|包括|另有|以及|本项目|该项目|另|及|与|和|第\d+行)+", "", rest)
        rest = re.sub(r"(?:由|从|为|是|达到?|共计|约|计|共|人民币|[（）：:=()])+$", "", rest)
        if re.fullmatch(r"[\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9]{1,39}", rest) and rest not in _GENERIC:
            name = rest
    return Subject(name, tax, phase, period)


def numeric_key(parsed):
    unit = parsed["unit"]
    if unit in _MONEY_UNIT_SCALE:
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(parsed["value"]) + 10)
            return parsed["decimal"] * _MONEY_UNIT_SCALE[unit], "元", parsed["currency"] or "CNY"
    return parsed["decimal"], unit, parsed["currency"]


@dataclass
class Amount:
    start: int
    end: int
    parsed: dict
    owner: Subject = Subject()
    old: bool = False
    reason: str = ""
    current: bool = False


def tokens(text):
    """Ignore years, phase numbers and line numbers. Never parse a malformed grouping as its tail."""
    for m in _AMOUNT_RE.finditer(text):
        p = parse_number_and_unit(m.group())
        if not p or not (p["unit"] or p["currency"]):
            continue
        item = Amount(m.start(), m.start() + len(m.group().rstrip()), p)
        digits = re.search(r"\d[\d,.]*", m.group())
        if (not digits or not _NUMBER.fullmatch(digits.group()) or
                re.search(r"[\d.，,]\s*[,，.]\s*$|[-+−﹣－±负亏扣/／]\s*$", text[max(0, m.start()-12):m.start()])):
            item.reason = "数字、符号或千位分隔不明确"
        if re.match(r"\s*(?:人民币\s*)?[/／·]", text[item.end:]):
            item.reason = "单价或复合单位不能作为总额"
        if re.search(r"\d\s+$", text[max(0, m.start()-8):m.start()]):
            item.reason = "金额中的数字被空格分隔"
        if re.match(r"\s*(?:或|至|到|和|与|及|[-~～—–±])\s*[-+￥¥]?\d", text[item.end:]) and not _PARALLEL.search(text):
            item.reason = "备选或区间金额并非单一数值"
        yield item


def _parallel(sentence, rows, offset):
    marker = _PARALLEL.search(sentence)
    if not marker:
        return False
    left = sentence[:marker.start()].strip()
    if re.search(r"[、和与及]", re.split("[，,]", left)[-1]):
        left = re.split("[，,]", left)[-1]
    parts = [subject(t, fallback=True) for t in _JOIN.split(left)]
    # “一期、二期、三期总投资” shares the last noun but not its phase.
    names = _single(p.name for p in parts)
    if names and names != "?":
        parts = [replace(p, name=names) if not p.name and p.label() else p for p in parts]
    valid = (len(parts) >= 2 and len(parts) == len(rows) and len(set(parts)) == len(parts)
             and all(p.name and "?" not in p.parts() for p in parts)
             and not _PARALLEL.search(sentence, marker.end()))
    pos = marker.end()
    for i, row in enumerate(rows):
        gap = sentence[pos:row.start-offset].strip()
        if (row.start-offset < pos or (i and not _JOIN.fullmatch(gap))
                or (not i and gap not in ("", "约", "人民币"))):
            valid = False
        pos = row.end-offset
    for i, row in enumerate(rows):
        if valid:
            row.owner = parts[i]
            row.old = bool(_HISTORIC.search(left))
            if _UNCERTAIN.search(sentence):
                row.reason = "并列金额包含拟议、限制或否定表述"
        else:
            row.reason = "并列的科目和金额无法一一对应"
    return True

def _attribute(sentence, rows, offset, header, previous):
    if _parallel(sentence, rows, offset):
        return
    for i, row in enumerate(rows):
        lo = rows[i-1].end - offset if i else 0
        hi = rows[i+1].start - offset if i+1 < len(rows) else len(sentence)
        gap = sentence[lo:row.start-offset]
        right = sentence[row.end-offset:hi]
        left = re.split(r"[,，、]", gap)[-1]
        tag = re.match(r"\s*[（(]([^()（）]{1,20})[）)]", right)
        row.current = bool(_CURRENT.search(left) or (not i and _CURRENT.search(gap)))
        denied = bool(_DENIED.search(left))
        row.old = denied or bool(_HISTORIC.search(left)) or bool(tag and _HISTORIC.search(tag[1]))
        scope = subject(left, fallback=not (previous and (row.old or row.current)))
        if tag:
            scope = scope.merge(subject(tag[1]))
        if not scope.name and len(rows) == 1:
            scope = scope.merge(header)
        if not denied and (_UNCERTAIN.search(left) or _UNCERTAIN.search(re.split("[，,]", right)[0])
                or i+1 == len(rows) and _UNCERTAIN.search(right)):
            row.reason = "原文为拟议、限制或否定表述，不能确认生效金额"
        if previous:
            if not scope.name and (row.current or row.old or scope.tax or scope.phase or scope.period):
                if (row.current and not previous.old and i >= 2 and not scope.label()
                        and len({r.owner.name for r in rows[:i] if not r.old and r.owner.name}) > 1):
                    for r in rows[:i+1]:
                        r.reason = "前文存在多个科目，变更金额的归属不明确"
                parent = previous.owner
                scope = Subject(parent.name, scope.tax or parent.tax, scope.phase or parent.phase,
                                scope.period or parent.period)
            if row.current and not row.old and scope == previous.owner:
                if not previous.current or re.search(r"最新|最终|重新|修订|调整|变更", left):
                    previous.old = True
            if i and not denied and (not scope.label() or re.fullmatch(r"\s*(?:或|至|到|[-~～—–±])\s*", gap)):
                previous.reason = row.reason = "同句有未明确归属的金额，请人工复核"
        if not scope.name and not i and re.match(r"\s*(?:为|系|是)", right):
            scope = scope.merge(subject(re.split("[，,]", right)[0]))
        row.owner = scope
        previous = row


def amounts(text, label=""):
    raw = normalize(text)
    if len(raw) > 30000:
        return []
    header = subject(label) if " · " in label else Subject()
    rows = []
    start = 0
    for end in [m.start() for m in _BREAK.finditer(raw)] + [len(raw)]:
        sent = raw[start:end]
        group = list(tokens(sent))
        if len(rows) + len(group) > _LIMIT:
            return []
        for row in group:
            row.start += start
            row.end += start
        if group:
            _attribute(sent, group, start, header, rows[-1] if rows else None)
            rows.extend(group)
        elif rows and _UNCERTAIN.search(sent):
            # The revocation may be a separate sentence, without an amount to parse.
            named = subject(sent)
            if named.name or re.search(r"该金额|此金额|上述|前述|该数|此数|以上|原批复|该批复|^\s*(?:已|现)?(?:撤销|作废|无效|未获|未经|尚未|仅供)", sent):
                candidates = [r for r in rows if not r.old and named.accepts(r.owner)]
                if candidates:
                    candidates[-1].reason = "后文对该金额有限制、撤销或待确认说明"
        start = end+1
    return rows


def _passage(items, location, raw):
    """Keep paragraph offsets. Never attach an adjacent table cell, comment or header to body text."""
    if not items or not re.fullmatch(r"[PL]\d+", location):
        return raw, 0
    parts, offset, length = [], 0, 0
    for name, (_, text) in items.items():
        if not re.fullmatch(location[0] + r"\d+", name):
            continue
        if name == location:
            offset = length
        parts.append(text)
        length += len(text) + 1
        if length > 30001:
            return "", 0
    return "\n".join(parts), offset


def check_context(raw, label, wanted, quote, *, spans=None, key=None, items=None, location=""):
    """A quote locates candidate tokens. Only the complete retained passage assigns their meaning."""
    if not quote or not raw or (not wanted.label() and key is not None):
        return False, "缺少可定位的引文或目标科目，请人工复核"
    start = raw.find(quote)
    if start < 0 or raw.find(quote, start+1) >= 0:
        return False, "引文无法唯一定位，请补充原文"
    passage, offset = _passage(items, location, raw)
    rows = amounts(passage, label)
    start += offset
    if spans is not None:
        spans = [(a+offset, b+offset) for a, b in spans]
    candidates = [r for r in rows if start <= r.start and r.end <= start+len(quote)
                  and (spans is None or any(r.start <= a < r.end <= b for a, b in spans))
                  and (key is None or numeric_key(r.parsed) == key)]
    if len(candidates) != 1:
        return False, "未能唯一定位目标数值、单位和币种，请人工复核"
    row = candidates[0]
    complete_rate = spans and any(row.start <= a < row.end < b and passage[row.end:b].lstrip().startswith(("/", "／", "·"))
                                  for a, b in spans)
    if row.reason and not (complete_rate and row.reason == "单价或复合单位不能作为总额"):
        return False, row.reason
    if key is not None:
        after = raw[row.end-offset:].lstrip()
        if after and not re.match(r"[，,。；;、：:！!？?）)\]】（(]|人民币(?:$|[，,。；;])|(?:和|与|及|以及)\s*\d", after):
            return False, "金额后还有单位、条件或未核实说明"
    if row.old:
        return False, "该金额为调整前的历史值，请引用现值"
    if not wanted.accepts(row.owner):
        return False, f"原文金额属于「{row.owner.label() or '未明确的科目'}」，无法核实「{wanted.label()}」"
    unqualified_total = wanted.name == "总投资" and not wanted.phase
    if unqualified_total and row.owner.phase:
        return False, "分期投资不能直接作为项目总投资"
    active = [r for r in rows if not r.old and wanted.accepts(r.owner)
              and not (unqualified_total and r.owner.phase)]
    if len({(r.owner, numeric_key(r.parsed)) for r in active}) != 1:
        return False, "同一位置存在多项口径或不同现值，请人工裁决"
    if any(r.reason and (wanted.accepts(r.owner) or not r.owner.name) and r is not row for r in rows):
        return False, "原文存在未能归属的金额，请人工裁决"
    if key is not None and wanted.name not in quote and not _CURRENT.search(quote):
        return False, "请引用包含科目或变更依据的完整原文"
    return True, ""

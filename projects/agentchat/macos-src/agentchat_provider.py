"""Local diagnosis of model client failures. Never send provider text to a room."""
import json
import math
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

# Titles and advice are rendered from this table on the server. Client text,
# billing links, credentials and traces are not trusted presentation data.
CAUSES = {
    "provider_balance": ("模型账户余额不足", "服务返回余额或预付点数不足。请核对当前密钥所属账户的余额或改用有额度的接入。"),
    "provider_quota": ("模型可用额度不足", "服务返回配额不足。请检查当前项目的用量上限、账单和重置周期。"),
    "provider_key": ("密钥支出已达上限", "服务提示当前 API 密钥的支出已达上限。请核对这把密钥的限额与周期，或联系项目管理员。"),
    "provider_org_usage": ("组织用量已达上限", "请联系组织管理员核对用量上限、当前用量和重置周期。"),
    "provider_spend": ("支出已达上限", "请核对当前组织、工作区或项目的支出限额与重置周期。"),
    "provider_request": ("模型服务拒绝请求参数", "请检查模型是否支持所选强度、工具和输入格式，再核对客户端与接口是否匹配。"),
    "provider_size": ("请求内容过大", "请检查文件大小和请求体限制，减少附件或分批处理。服务未说明是否超出模型上下文。"),
    "provider_not_found": ("模型或接口未找到", "请核对服务地址、模型名称和当前账户的访问范围。"),
    "provider_project": ("项目支出已达上限", "请核对当前项目的支出限额和本期用量。需要调整时请联系项目管理员。"),
    "provider_org": ("组织支出已达上限", "请联系组织管理员核对本期用量和组织支出限额。"),
    "provider_daily": ("每日用量已达上限", "今天可用的请求次数或 Token 已用完。请核对服务的日限额、时区和重置时间。"),
    "provider_plan": ("套餐用量已达上限", "本周期可用次数或用量已用完。请查看套餐重置时间，或改用其他可用接入。"),
    "provider_payment": ("模型服务要求检查计费", "请检查账户付款状态、计费设置和可用余额。"),
    "provider_rate": ("模型请求暂时受限", "请求过密或单位时间用量过高。请稍后再试，或降低并发。"),
    "provider_429": ("模型服务限制请求（429）", "服务未说明是临时限流还是额度不足。请稍后再试，若持续出现再查配额。"),
    "provider_auth": ("模型身份验证失败", "登录可能过期，或密钥与接口不匹配。请在原客户端重新登录或检查密钥配置。"),
    "provider_access": ("模型访问被拒绝", "请核对账户的模型权限、项目授权及接入地址。"),
    "provider_context": ("输入超出模型窗口", "请在「强度与上下文」精简旧回复、指定所需消息，或换用更大窗口。"),
    "provider_busy": ("模型服务暂不可用", "服务拥堵或上游网关出错。请稍后再试，持续失败时检查服务状态。"),
    "provider_network": ("无法连接模型服务", "请求超时或连接中断。请检查网络、代理和接口地址。"),
}

# A bare 429 is ambiguous. Look for an explicit subtype before interpreting
# generic HTTP status. Check structured error fields, never a full transcript.
_SIGNALS = [
    ("key", r"api_key_spend_limit_exceeded"),
    ("org_usage", r"organization_usage_limit_exceeded"),
    ("project", r"project_spend_limit_exceeded"),
    ("org", r"organization_spend_limit_exceeded"),
    ("spend", r"(?:spend|spending) limit (?:has been )?(?:reached|exceeded)|(?:hit|reached|exceeded) (?:your |the )?(?:monthly )?(?:spend|spending) limit"),
    ("balance", r"credit_balance_exhausted|requires more credits|insufficient[ _-](?:account[ _-])?(?:balance|credits?|funds)|credit balance (?:is )?too low|(?:out of|ran out of|not enough) credits|(?:余额|点数|积分)(?:已)?(?:不足|用尽|耗尽|用完)"),
    ("daily", r"(?:requests?|tokens?) (?:per day|a day)[^\n]{0,80}(?:exceeded|reached|exhausted)|(?:quota exceeded|rate limit (?:reached|exceeded))[^\n]{0,130}(?:per[ _]day|\b(?:rpd|tpd)\b)|(?:daily (?:request |token |usage )?(?:quota|limit)|(?:requests?|tokens?)_per_day)[ _-](?:exceeded|reached|exhausted)|(?:已达到|超过)(?:每日|今日)(?:请求次数|用量|配额|调用次数|额度)上限|(?:每日|今日)(?:请求次数|配额|调用次数|额度)(?:已)?(?:用完|超限|耗尽|达上限)"),
    ("plan", r"usage[ _-]limit[ _-](?:reached|exceeded)|(?:hit|reached|exceeded) (?:your |the )?(?:\w+[ -]){0,3}(?:usage|session|weekly|daily|plan) limit|(?:weekly|session|plan) limit reached|(?:you(?:’|\x27)ve hit your limit|您已达到(?:本周|今日|本月)(?:用量|使用次数)上限)|(?:每周|每月|本周|套餐|会话|本周期|本日)(?:的)?(?:用量|使用次数|额度)(?:已)?(?:到达上限|达上限|用完|耗尽|超限)"),
    ("rate", r"(?:quota exceeded|exceeded (?:the |your )?quota)[^\n]{0,130}(?:per[ _](?:minute|second)|\b(?:rpm|tpm|qps)\b)"),
    ("quota", r"insufficient[ _-](?:user[ _-])?quota|billing[ _-]hard[ _-]limit[ _-]reached|exceeded (?:your |the )?(?:current )?quota|quota[ _-](?:exceeded|exhausted|depleted)|(?:配额|额度)(?:已)?(?:不足|用完|耗尽|用尽|超限|达(?:到)?上限)"),
    ("context", r"输入(?:内容|文本)?过长|超过(?:模型)?(?:最大)?上下文(?:长度|窗口)|context[ _-](?:length[ _-]exceeded|window[ _-]exceeded)|maximum context length|prompt (?:is )?too long|input (?:is )?too long|上下文(?:长度)?(?:过长|超限|超出)"),
    ("auth", r"invalid[ _-](?:x[ _-])?api[ _-]key|incorrect api key|authentication[ _-]error|(?:access[ _-])?token[ _-](?:has[ _-])?expired|not logged in|please run /login|(?:登录|密钥|凭证)(?:状态)?(?:已)?(?:过期|失效|无效)"),
    ("access", r"cors requests are not allowed|ip not authorized|(?:must be|not) a member of an organization|permission_denied_error|permission_error|model_access_denied|not (?:authorized|allowed) to (?:use|access) (?:the |this )?model|无权访问(?:此|该)?模型"),
    ("rate", r"slow_down|rate[ _-]limit(?:ed|ing|[ _-](?:error|exceeded|reached))?\b|too many requests|requests? per minute|tokens? per minute|请求(?:过于|太)?频繁|触发限流"),
    ("payment", r"payment[ _-]required|billing[ _-](?:error|not[ _-]active)"),
    ("busy", r"overloaded_error|service[ _]unavailable|server[ _](?:is[ _])?overloaded|bad gateway|服务(?:过载|繁忙)"),
    ("network", r"\b(?:econnrefused|econnreset|enotfound|etimedout|eai_again)\b|connection (?:reset|refused|timed out)|connect(?:ion)? error|request[ _](?:timed out|timeout)|gateway timeout|network (?:error|unreachable)|failed to connect|连接(?:超时|中断|失败)"),
]
_SIGNALS = [(k, re.compile(v, re.I)) for k,v in _SIGNALS]
_STATUS = re.compile(r"""(?:^|http(?:/\d(?:\.\d)?)?\s+|(?:status(?: code)?|error|code)[\s:'"=：_-]+)(400|401|402|403|404|408|413|429|500|502|503|504|529)\b""", re.I)
_HTTP = {
    "400":"request", "401":"auth", "402":"payment", "403":"access",
    "404":"not_found", "408":"network", "413":"size", "429":"429", "504":"network",
}
_DIAGNOSTIC = re.compile(
    r"^(?:(?:api|http|client|provider|authentication|billing|request|server|openai|anthropic) )?error(?: code)?(?:\s*[\[:：]|\s+\d{3}\b)|"
    r"^http(?:/\d(?:\.\d)?)?\s+\d{3}\b|^unexpected status \d{3}\b|^(?:接口|服务|请求|调用|认证|API)(?:返回)?(?:错误|失败)[：:]",
    re.I)
_PLAN_LINE = re.compile(
    r"^(?:you(?:'|’)ve (?:hit|reached) (?:your |the )?(?:\w+ ){0,3}limit|(?:you are )?out of credits|"
    r"(?:claude (?:ai |code )?)?(?:usage|weekly|session) limit reached|credit balance is too low)"
    r"(?:[.!。·,，:： —–-]+(?:please |try again|resets?|check |to continue|upgrade |visit |your |buy |add |for |use ).{0,500})?[.!。 ]*$",re.I)
_AUTO_WINDOW = 7 * 86400
_MAX_ADVICE = 365 * 86400 + 1
_RETRY = re.compile(
    r"""(?:retry[-_ ]?after(?:_seconds)?|(?:try again|retry) in|retryDelay|请在)\s*["':= ]*""", re.I)
_NUMBER = r"[0-9]{1,18}(?:\.[0-9]{1,12})?"
_SPAN = re.compile(
    r"(" + _NUMBER + r")\s*(milliseconds?|ms|seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d|"
    r"毫秒|秒钟?|分钟|小时|[天日])(?![a-z])", re.I)
_SCALE = {"d":86400, "天":86400, "日":86400, "h":3600, "小时":3600,
          "m":60, "分钟":60, "s":1, "秒":1, "秒钟":1, "毫秒":.001}
_PLAIN_SECONDS = re.compile(_NUMBER + r"(?![0-9:/-]|\.\d|[a-z])", re.I)


def _read_duration(text):
    """Parse compound units in descending order, e.g. 1m20.5s or 1 天 3 小时."""
    offset = 0
    previous = float("inf")
    total = 0
    for _ in range(5):
        pos = offset
        if pos:
            pos += re.match(r"\s*(?:and\s+|[,，]\s*)?", text[pos:], re.I).end()
        span = _SPAN.match(text, pos)
        if not span:
            break
        unit = span[2].lower()
        factor = .001 if unit == "ms" or unit.startswith("millisecond") else _SCALE.get(unit, _SCALE.get(unit[0]))
        if factor is None or factor >= previous:
            break
        total += float(span[1]) * factor
        offset, previous = span.end(), factor
    if offset:
        return math.ceil(total), offset
    number = _PLAIN_SECONDS.match(text)
    return (math.ceil(float(number[0])), number.end()) if number else (0, 0)


_HTTP_DATE = r"[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT"
_RETRY_DATE = re.compile(r"""retry[-_ ]?after["':= ]+(""" + _HTTP_DATE + ")", re.I)


def _reset_delay(value):
    """Use only explicit Unix seconds/milliseconds or offset-aware ISO timestamps."""
    try:
        text = str(value)
        if re.fullmatch(r"[0-9]{10}|[0-9]{13}", text):
            epoch = int(text) / (1000 if len(text)==13 else 1)
        else:
            mark = datetime.fromisoformat(text.replace("Z","+00:00"))
            if not mark.tzinfo:
                return 0
            epoch = mark.timestamp()
        return max(0, math.ceil(epoch-time.time()))
    except (OverflowError, ValueError, OSError):
        return 0


def _retry_delay(raw):
    """Honor the longest explicit delay, ignoring ambiguous reset text."""
    delays = [0]
    for match in _RETRY_DATE.finditer(raw):
        try:
            date = parsedate_to_datetime(match[1])
            if date.tzinfo:
                delays.append(math.ceil(date.timestamp()-time.time()))
        except (ValueError, OverflowError, OSError):
            pass
    for hit in _RETRY.finditer(raw):
        seconds, _ = _read_duration(raw[hit.end():hit.end()+180])
        delays.append(seconds)
    return min(_MAX_ADVICE, max(delays))


def event_error(obj):
    """Read a bounded error envelope, retaining outer status and retry headers.

    Do not flatten arbitrary JSON, assistant answers, request payloads or tools.
    Only error nodes, diagnostics and explicit retry metadata are relevant here.
    """
    if not isinstance(obj, dict):
        return str(obj or "")[:4096]
    sources = [obj]
    metadata, prose = [], []
    for item in sources:
        for key in ("error", "details"):
            value = item.get(key)
            if isinstance(value, dict) and len(sources) < 12:
                sources.append(value)
            elif key == "details" and isinstance(value, list):
                sources.extend(x for x in value[:12-len(sources)] if isinstance(x, dict))
        for key in ("code", "type", "status", "status_code", "statusCode"):
            value = item.get(key)
            if type(value) in (str, int):
                prefix = "status " if key.startswith("status") or str(value).isdigit() else ""
                metadata.append(prefix + str(value)[:120])
        headers = item.get("headers")
        if isinstance(headers, dict):
            for key, value in headers.items():
                if str(key).lower() == "retry-after" and type(value) in (int, str):
                    metadata.append("retry-after: " + str(value)[:64])
        for key in ("retry_after_ms", "retryAfterMs"):
            if key in item and re.fullmatch(_NUMBER, str(item[key])):
                metadata.append("retry-after: " + str(item[key]) + "ms")
        for key in ("retry_after","retry_after_seconds","retryAfter","retryDelay","resets_in_seconds"):
            if isinstance(item.get(key),(int,float,str)):
                metadata.append("retry-after: " + str(item[key])[:40])
        for key in ("resets_at","reset_at"):
            seconds = _reset_delay(item.get(key)) if key in item else 0
            if seconds:
                metadata.append("retry-after: %d" % seconds)
        for key in ("error", "message", "error_description", "result", "subtype"):
            value = item.get(key)
            if type(value) in (str, int):
                prose.append(str(value)[:2048])
    return " ".join(metadata + prose)[:4096]


def _envelope(line):
    if not line.startswith("{") or len(line)>8192:
        return ""
    try:
        obj=json.loads(line)
    except (ValueError,RecursionError):
        return ""
    if not isinstance(obj,dict) or {"choices","output","data","example","examples","sample","answer","explanation","content"} & obj.keys():
        return ""
    error=obj.get("error")
    if isinstance(error,(dict,str)) and error:
        return event_error(obj)
    if obj.get("type") in ("error","turn.failed") or obj.get("is_error") is True:
        return event_error(obj)
    return ""


# Whole stand-alone responses from CLIs that return a successful process code.
# Do not treat arbitrary paragraphs about API failures as terminal errors.
_STANDALONE = re.compile(
    r"(?:(?:401 unauthorized|402 payment required|403 forbidden|429 too many requests|"
    r"50[0234] (?:internal server error|bad gateway|service unavailable|gateway timeout))"
    r"|insufficient (?:balance|credits|quota)|(?:your )?credit balance is too low(?: to (?:use|access) [^.!?\n]{1,100})?"
    r"|you (?:have )?exceeded your (?:current )?quota"
    r"|(?:(?:错误|请求出错)[：:] *)?(?:账户|账号|当前账户|用户)(?:可用)?(?:余额|额度|配额)(?:不足|已耗尽|已用完)"
    r"|余额不足[，, ]+请(?:先)?充值(?:后再试)?"
    r"|(?:今日|每日)(?:请求次数|调用次数|额度)(?:已)?(?:用完|超限|耗尽|达上限)"
    r"|您已达到(?:本周|今日|本月)(?:用量|使用次数)上限)"
    r"(?:[,.!，。！ :：-]+(?:please |try again |retry |check |visit |请|建议|可在)[^\n]{1,450})?[.!。！ ]*", re.I)
_EXPLAINS = re.compile(
    r"示例|举例|例如|意思|错误码说明|并非|不代表|解决办法|可以通过|表明|意味着|表示|是指|代表了|"
    r"常见原因|处理步骤|对比说明|可通过|发生在|排查方法|通常是|具体是|如何处理|原因分析|"
    r"用来说明|^HTTP [0-9]+ 是|^HTTP[ /0-9.]+\s+(?:is|was|would|can|occurs?|happens?|refers?|will|vs)\b|(?:\bmeans?\b|\bexamples?\b|\bindicates?\b|\be\.g\.)",re.I)
def _only_retry_hint(line):
    """Accept an isolated retry line, never trailing commentary."""
    raw = re.sub(r"^please\s+", "", line, flags=re.I)
    if _RETRY_DATE.fullmatch(raw):
        return True
    prefix = _RETRY.match(raw)
    if not prefix:
        return False
    rest = raw[prefix.end():]
    _, end = _read_duration(rest)
    return bool(end) and rest[end:].strip(" .!。！") in ("", "后重试", "后再试")


_MACHINE = re.compile(
    r"\b(?:project_spend_limit_exceeded|organization_spend_limit_exceeded|credit_balance_exhausted|"
    r"api_key_spend_limit_exceeded|organization_usage_limit_exceeded|server_is_overloaded|"
    r"insufficient_(?:user_)?quota|billing_hard_limit_reached|usage_limit_reached|rate_limit_exceeded|"
    r"context_length_exceeded|invalid_api_key|authentication_error|model_access_denied|slow_down)\b", re.I)


def _whole_diagnostic(raw):
    if len(raw)>4096 or chr(96)*3 in raw:
        return ""
    raw=re.sub(r"^(?:❌|⚠️?|✖)\s*","",raw)
    if raw.startswith("{"):
        return _envelope(raw)
    lines=raw.splitlines()
    first=lines[0].strip() if lines else ""
    explicit=bool(_DIAGNOSTIC.match(first))
    standalone=bool(_STANDALONE.fullmatch(first) or _PLAN_LINE.fullmatch(first))
    if not (explicit or standalone):
        return ""
    # Accept JSON details or a retry header on a separate line, never prose.
    if len(lines)>1:
        extra="\n".join(lines[1:]).strip()
        envelope=_envelope(extra) if explicit else ""
        if not envelope and not _only_retry_hint(extra):
            return ""
        raw=first+" "+(envelope or extra)
    if _EXPLAINS.search(first.split("{",1)[0]):
        return ""
    return raw


def diagnose(text, *, successful_output=False):
    """Exit 0 is only an error for a complete, recognizable CLI diagnostic."""
    raw=str(text or "").strip()
    if successful_output and raw:
        raw=_whole_diagnostic(raw)
    if not raw:
        return None
    raw=raw[:8192]
    start_json = raw.find("{")
    if start_json >= 0:
        envelope = _envelope(raw[start_json:])
        if envelope:
            raw = raw[:start_json]+" "+envelope
    status=_STATUS.search(raw)
    # For example a machine quota denial and a generic rate-limit type can
    # coexist. Prefer specific codes over the HTTP status or translated prose.
    # Some proxies include a generic error type ahead of the specific billing code.
    generic = {"rate_limit_exceeded", "slow_down", "server_is_overloaded"}
    tokens = [hit[0].lower() for hit in _MACHINE.finditer(raw)]
    specific = next((token for token in tokens if token not in generic), "")
    kind = next((name for name, pattern in _SIGNALS if pattern.search(specific)), None) if specific else None
    if not kind:
        kind = next((name for name,pattern in _SIGNALS if pattern.search(raw)), None)
    if not kind and status:
        if status[1] in ("400","404") and re.search(
                r"model(?:[_ ]not[_ ]found| .*service info not found)|invalid[_ ]model", raw, re.I):
            return None  # Preserve model-specific rejection handling.
        kind=_HTTP.get(status[1],"busy")
    if not kind:
        return None
    code="provider_"+kind
    retry = _retry_delay(raw) if kind in ("rate","429","plan","quota","busy","network","daily") else 0
    return code,retry


def description(code, seconds=0):
    title,advice=CAUSES[code]
    if type(seconds) is int and seconds > _AUTO_WINDOW:
        advice += " 服务提示等待%s，超过 7 天，请核实重置时间后手动恢复队列。" % duration(seconds)
    elif type(seconds) is int and seconds > 0:
        advice += " 服务建议 %s后再试。" % duration(seconds)
    return {"code":code,"title":title,"advice":advice}


def marker(text, code):
    """Return only a status and/or a known service code, never a raw message."""
    if not isinstance(text,str) or code not in CAUSES:
        return ""
    raw = text[:8192]
    status = _STATUS.search(raw)
    fields = ["HTTP "+status[1]] if status else []
    for hit in _MACHINE.finditer(raw):
        if any("provider_"+k==code and pattern.search(hit[0]) for k,pattern in _SIGNALS):
            fields.append(hit[0].lower())
            break
    return " · ".join(fields)


def failure(code, seconds, source, text=""):
    d=description(code,seconds)
    proof = marker(text, code)
    if proof:
        d["advice"] = proof + "。" + d["advice"]
    return dict(terminal="failed", errorCode=code, failureKind=code, providerSignal=proof,
                failureSource=source, detail=d["advice"], summary=d["title"]+"。"+d["advice"],
                retryAfterSec=seconds, releaseBudget=False, hintModels=[])


_CREDENTIAL = re.compile(
    r"""(?i)(?:(?:authorization|x-api-key|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)["']?\s*[:=]\s*["']?(?:bearer\s+)?[^\s,"'}&]+|(?:sk-|rtok_)[a-z0-9_-]{8,}|bearer\s+[a-z0-9._~+/-]+)""")


def redact(text):
    return _CREDENTIAL.sub("[REDACTED]",str(text or ""))


def safe_status(line):
    # Keep ordinary CLI progress. Never relay a billing error's raw response.
    signal=diagnose(str(line)[-8192:])
    if signal:
        return CAUSES[signal[0]][0]+"，等待客户端最终结果"
    return redact(line)[:600]


def retry_seconds(data):
    v=data.get("retryAfterSec") if isinstance(data,dict) else None
    return min(v, _MAX_ADVICE) if type(v) is int and v > 0 else 0


def notice(code, agent, seq, receipt, unknown=False):
    d=description(code,retry_seconds(receipt))
    proof = marker(receipt.get("providerSignal"), code) if isinstance(receipt,dict) else ""
    if proof:
        d["title"] += "（"+proof+"）"
    outcome="结果待核实，请先检查原客户端及已生成的文件，避免重复执行。" if unknown else "本次未交付，请核实后再派。"
    return "⚠ %s%s · %s。%s %s"%(agent,seq,d["title"],d["advice"],outcome)


# This state is scoped to one member in one space. It never edits a user's
# pause, spending limits, CLI command, model selection or account credentials.
_MANUAL = {"provider_project", "provider_org", "provider_balance", "provider_payment", "provider_auth", "provider_plan", "provider_quota",
           "provider_key", "provider_org_usage", "provider_spend", "provider_daily"}
_COOLDOWN = {"provider_rate":60, "provider_429":60, "provider_busy":30, "provider_network":30}


def _schedule(code, advised, previous, now, started):
    """Select a safe deadline. Parallel failures never shorten an active hold.

    Count only subsequent attempts started after a cooldown ended. A member
    with no recovery guidance should not consume an entire backlog during
    one outage. Successful calls, a manual resume or ten quiet minutes
    after expiry reset the count.
    """
    delay = _COOLDOWN.get(code, 0)
    if delay or code in ("provider_plan", "provider_quota", "provider_daily"):
        delay = 0 if advised > _AUTO_WINDOW else advised or delay
    count = 1
    if previous:
        last_code, last_until, last_count = previous
        if last_until == 0 or last_until > now:
            if delay and (not last_until or now + delay * 1000 <= last_until):
                return None
            if last_code in _COOLDOWN and code in _COOLDOWN:
                count = last_count
        elif (last_code in _COOLDOWN and code in _COOLDOWN
              and last_until <= started <= last_until + 600_000):
            count = min(3, last_count + 1)
            if not advised:
                delay = delay * 2 if count == 2 else 0
    return delay, count


def set_hold(c, rid, aid, job, attempt, code, receipt, now):
    """Run in the same transaction as the final attempt status and receipt."""
    if code not in _MANUAL and code not in _COOLDOWN:
        return None
    row = c.execute("""SELECT x.member_config_ver,x.started_at FROM dispatch_attempts x
        JOIN room_members m ON m.room_id=x.room_id AND m.agent_id=x.agent_id
        WHERE x.attempt_id=? AND x.job_id=? AND x.room_id=? AND x.agent_id=?
          AND x.mode='headless_cli' AND m.listen_mode=x.mode
          AND x.member_config_ver=m.member_config_ver AND x.started_at>0""",
        (attempt, job, rid, aid)).fetchone()
    if not row:
        return None
    version, started = row
    previous = c.execute("""SELECT code,until_at,failures FROM provider_holds
        WHERE room_id=? AND agent_id=? AND member_ver=?""", (rid, aid, version)).fetchone()
    schedule = _schedule(code, retry_seconds(receipt), previous, now, started)
    if schedule is None:
        why, until, count = previous
        return dict(delay=max(0, (until-now+999)//1000), until=until, preserved=why, failures=count)
    delay, count = schedule
    until = now + delay*1000 if delay else 0
    c.execute("""INSERT OR REPLACE INTO provider_holds
        (room_id,agent_id,member_ver,job_id,attempt_id,code,created_at,until_at,failures)
        VALUES(?,?,?,?,?,?,?,?,?)""", (rid, aid, version, job, attempt, code, now, until, count))
    return dict(delay=delay, until=until, failures=count)


def note_success(c, rid, aid, attempt):
    # A late success of a concurrent attempt cannot dismiss a current alarm.
    c.execute("""DELETE FROM provider_holds WHERE room_id=? AND agent_id=? AND until_at>0
        AND EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.attempt_id=?
            AND x.member_config_ver=provider_holds.member_ver AND x.started_at>=provider_holds.until_at
            AND x.room_id=provider_holds.room_id AND x.agent_id=provider_holds.agent_id)""",
        (rid, aid, attempt))


def active(c,rid,aid,version,now):
    row=c.execute("""SELECT code,until_at FROM provider_holds WHERE room_id=? AND agent_id=?
        AND member_ver=? AND (until_at=0 OR until_at>?)""",(rid,aid,version,now)).fetchone()
    return row if row and row[0] in CAUSES else None


def holds(c,rid,now):
    """Bounded by room membership, not history. No provider payloads exposed."""
    rows=c.execute("""SELECT h.agent_id,COALESCE(NULLIF(m.display_name,''),a.name,h.agent_id),
        h.job_id,h.attempt_id,h.member_ver,h.code,h.created_at,h.until_at,h.failures,
        j.trigger_seq,j.status,
        (SELECT count(*) FROM dispatch_jobs q WHERE q.room_id=h.room_id AND q.agent_id=h.agent_id
         AND q.status='pending' AND q.mode='headless_cli' AND q.round_id=r.round_id)
        FROM provider_holds h JOIN rooms r ON r.id=h.room_id
        JOIN room_members m ON m.room_id=h.room_id AND m.agent_id=h.agent_id
        LEFT JOIN agents a ON a.id=h.agent_id
        LEFT JOIN dispatch_jobs j ON j.job_id=h.job_id
        WHERE h.room_id=? AND h.member_ver=m.member_config_ver AND m.listen_mode='headless_cli'
          AND (h.until_at=0 OR h.until_at>?) ORDER BY h.created_at DESC""",(rid,now))
    return [dict(description(code),agentId=aid,agentName=name,jobId=job,attemptId=att,
                 version=ver,createdAt=ts,until=until,failures=count,triggerSeq=seq,status=status,queued=queued)
            for aid,name,job,att,ver,code,ts,until,count,seq,status,queued in rows if code in CAUSES]


def add_attention(c, inbox):
    """Surface manual holds across rooms. A pending verification stays one item."""
    by_job = {it["jobId"]: it for it in inbox if it.get("action")=="核实发送状态"}
    rows = c.execute("""SELECT h.room_id,r.name,h.job_id,
        COALESCE(NULLIF(m.display_name,''),a.name,h.agent_id),h.code,j.trigger_seq,
        (SELECT count(*) FROM dispatch_jobs q WHERE q.room_id=h.room_id AND q.agent_id=h.agent_id
          AND q.round_id=r.round_id AND q.status='pending' AND q.mode='headless_cli')
        FROM provider_holds h JOIN rooms r ON r.id=h.room_id
        JOIN room_members m ON m.room_id=h.room_id AND m.agent_id=h.agent_id
        LEFT JOIN agents a ON a.id=h.agent_id
        LEFT JOIN dispatch_jobs j ON j.job_id=h.job_id AND j.room_id=h.room_id
        WHERE h.until_at=0 AND h.member_ver=m.member_config_ver AND m.listen_mode='headless_cli'
          AND COALESCE(r.archived,0)=0 ORDER BY h.created_at DESC,h.agent_id""")
    for rid, name, job, agent, code, seq, count in rows:
        if code not in CAUSES:
            continue
        item = by_job.get(job)
        if not item:
            item = dict(roomId=rid, roomName=name, jobId=job, agentName=agent,
                        triggerSeq=seq, title="需核对接入", action="检查接入")
            inbox.append(item)
        item["providerAttention"] = dict(title=CAUSES[code][0], queued=count)
    return inbox


def queue_stamp(c, rid, aid, attempt):
    """Bind confirmation to the exact waiting set, including same-count replacements.

    This is only a freshness check. The caller must also check permissions
    and the identity of the hold in the same transaction.
    """
    import hashlib
    h = hashlib.sha256()
    identity = c.execute("""SELECT r.round_id,h.attempt_id,h.member_ver,h.until_at
        FROM provider_holds h JOIN rooms r ON r.id=h.room_id
        WHERE h.room_id=? AND h.agent_id=? AND h.attempt_id=?""", (rid, aid, attempt)).fetchone()
    if not identity:
        return ""
    h.update(json.dumps([rid, aid, *identity]).encode())
    for job in c.execute("""SELECT job_id, dispatch_gen, updated_at FROM dispatch_jobs
        WHERE room_id=? AND agent_id=? AND round_id=? AND mode='headless_cli'
          AND status='pending' ORDER BY rowid""",(rid, aid, identity[0])):
        h.update(json.dumps(list(job)).encode())
    return h.hexdigest()


def resume_in_tx(c, rid, aid, attempt, now, stamp=None, *, request_id=""):
    """Release future work only. Leave original attempts and local guards intact.

    Supports idempotent request_id (AC-07) so simultaneous clicks across desktop
    and mobile execute at most once while stale operations fail cleanly with 409.
    """
    from agentchat_recovery import ensure_recovery_ops_schema, _req_hash
    op_id = str(request_id or "").strip()[:100]
    req_sig = _req_hash({"action": "provider_resume", "roomId": rid, "agentId": aid,
                         "attemptId": attempt, "stamp": stamp or ""}) if op_id else ""
    if op_id:
        ensure_recovery_ops_schema(c)
        prev = c.execute(
            "SELECT request_hash, result_json FROM recovery_operations WHERE room_id=? AND operation_id=?",
            (rid, op_id),
        ).fetchone()
        if prev:
            if prev[0] != req_sig:
                return 409, {"error": "同一恢复操作编号已用于其他请求，请刷新后核对。"}
            res = json.loads(prev[1])
            res["idempotent"] = True
            return 200, res
    if stamp is not None and (not stamp or queue_stamp(c, rid, aid, attempt) != stamp):
        return 409, {"error": "暂存任务已变化，请刷新核对后再恢复。"}
    changed = c.execute("""DELETE FROM provider_holds
        WHERE room_id=? AND agent_id=? AND attempt_id=? AND (until_at=0 OR until_at>?)
          AND EXISTS (SELECT 1 FROM room_members m WHERE m.room_id=provider_holds.room_id
            AND m.agent_id=provider_holds.agent_id AND m.member_config_ver=provider_holds.member_ver
            AND m.listen_mode='headless_cli')""", (rid, aid, attempt, now)).rowcount
    if not changed:
        return 409, {"error": "该提醒已更新或已解除，请刷新后核对。"}
    res = {"ok": True, "idempotent": False, "message": "已解除本次接入限制。待办按原规则领取，原单不会自动重发。"}
    if op_id:
        c.execute(
            "INSERT INTO recovery_operations(room_id,operation_id,action,request_hash,result_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, op_id, "provider_resume", req_sig, json.dumps(res, ensure_ascii=False), now),
        )
    return 200, res


def resume(store, rid, aid, attempt, now, stamp=None, *, request_id=""):
    with store.write_transaction() as c:
        return resume_in_tx(c, rid, aid, attempt, now, stamp, request_id=request_id)


def hold_notice(hold):
    if not hold:
        return ""
    delay = hold["delay"]
    if hold.get("preserved") in CAUSES:
        intro = " 本群该成员仍因「%s」暂存后续任务。" % CAUSES[hold["preserved"]][0]
    elif hold.get("failures", 1) > 1:
        intro = " 本群该成员连续 %d 次接入异常，后续任务暂存。" % hold["failures"]
    else:
        intro = " 本群该成员已暂停领取后续任务。"
    if delay:
        return intro + "%s 后自动恢复排队。原单不自动重发。" % duration(delay)
    return intro + "处理后请手动恢复队列。原单不自动重发。"


def duration(seconds):
    if seconds >= _MAX_ADVICE:
        return "一年以上"
    if seconds >= 86400:
        days, extra = divmod(seconds, 86400)
        return "%d 天" % days + (duration(extra) if extra else "")
    if seconds >= 3600:
        hours, extra = divmod(seconds, 3600)
        return "%d 小时" % hours + (duration(extra) if extra else "")
    if seconds >= 60:
        minutes, extra = divmod(seconds, 60)
        return "%d 分钟" % minutes + (duration(extra) if extra else "")
    return "%d 秒" % seconds

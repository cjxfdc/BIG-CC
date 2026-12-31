"""Client-reported token counts. Keep separate from budget estimates and bills."""
_LIMIT = 1_000_000_000
_FIELDS = ("input", "output", "cacheRead", "cacheWrite")
_SOURCES = {"codex_json", "claude_stream_json"}


def _counter(value):
    return type(value) is int and 0 <= value <= _LIMIT


def validate(data):
    """Return a limited numeric record, never an arbitrary client object."""
    if not isinstance(data, dict) or not isinstance(data.get("source"), str) or data["source"] not in _SOURCES:
        return None
    if not (_counter(data.get("input")) and _counter(data.get("output"))):
        return None
    if any(data.get(k) is not None and not _counter(data[k]) for k in _FIELDS[2:]):
        return None
    if (data.get("cacheRead") or 0) + (data.get("cacheWrite") or 0) > data["input"]:
        return None
    return {**{k: data.get(k) for k in _FIELDS}, "source": data["source"],
            "total": data["input"] + data["output"]}


def final_usage(mode, obj):
    """Read terminal events only. Never count incremental events twice."""
    if not isinstance(obj, dict) or not isinstance(obj.get("usage"), dict):
        return None
    raw = obj["usage"]
    data = dict(source=mode, input=raw.get("input_tokens"), output=raw.get("output_tokens"))
    if mode == "codex_json" and obj.get("type") == "turn.completed":
        # cached_input_tokens is a subset of the Codex total.
        data["cacheRead"] = raw.get("cached_input_tokens")
    elif mode == "claude_stream_json" and obj.get("type") == "result":
        # Claude separates uncached input, cache reads and cache writes.
        data["cacheRead"] = raw.get("cache_read_input_tokens")
        data["cacheWrite"] = raw.get("cache_creation_input_tokens")
        if not _counter(data["input"]) or any(v is not None and not _counter(v) for v in
                                              (data["cacheRead"], data["cacheWrite"])):
            return None
        data["input"] += (data["cacheRead"] or 0) + (data["cacheWrite"] or 0)
    else:
        return None
    return validate(data)


def schema(c):
    # Side table avoids touching historical estimates or the existing budget model.
    c.execute("""CREATE TABLE IF NOT EXISTS attempt_usage(
        attempt TEXT PRIMARY KEY, log_id INTEGER NOT NULL UNIQUE, source TEXT,
        tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER)""")


def details(c, attempt):
    if not attempt:
        return None
    row = c.execute("""SELECT source,tokens_in,tokens_out,cache_read,cache_write
                        FROM attempt_usage WHERE attempt=?""", (attempt,)).fetchone()
    return validate(dict(zip(("source", *_FIELDS), row))) if row else None


def summary(count, tokens_in, tokens_out, cache_read, cache_write):
    if not count:
        return None
    return dict(calls=count, input=tokens_in, output=tokens_out, total=tokens_in+tokens_out,
                cacheRead=cache_read, cacheWrite=cache_write)


def _total(samples):
    """Only add recorded counters. A missing cache counter is not a known zero."""
    if not samples:
        return None
    def add(key):
        values = [s[key] for s in samples]
        return sum(values) if None not in values else None
    return summary(len(samples), add("input"), add("output"), add("cacheRead"), add("cacheWrite"))


def trigger_usage(c, rid, jid):
    """Direct human instruction only. Never attribute an unbound legacy log by sequence.

    Each member has at most one job per trigger ID. A lease retry is an attempt, not
    necessarily another CLI invocation. Count a repeated call only after a recorded call.
    """
    records = c.execute("""
        SELECT j.job_id, COALESCE(NULLIF(m.display_name,''),a.name,'已退出成员'),
               j.mode, j.status, x.attempt_id, l.status, u.source,
               u.tokens_in, u.tokens_out, u.cache_read, u.cache_write
        FROM dispatch_jobs b
        JOIN messages s ON s.room_id=b.room_id AND s.msg_id=b.trigger_msg_id
            AND s.seq=b.trigger_seq AND s.author_type='human' AND COALESCE(s.simulated,0)=0
        JOIN dispatch_jobs j ON j.room_id=b.room_id AND j.trigger_msg_id=b.trigger_msg_id
            AND j.round_id=b.round_id AND j.trigger_seq=b.trigger_seq
        LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
        LEFT JOIN agents a ON a.id=j.agent_id
        LEFT JOIN dispatch_attempts x ON x.job_id=j.job_id AND x.room_id=j.room_id AND x.agent_id=j.agent_id
        LEFT JOIN attempt_usage u ON u.attempt=x.attempt_id AND x.mode='headless_cli'
        LEFT JOIN usage_log l ON l.id=u.log_id AND l.room_id=j.room_id AND l.agent_id=j.agent_id
            AND l.msg_seq=j.trigger_seq AND l.status IN ('ok','pass','error','timeout')
        WHERE b.room_id=? AND b.job_id=? AND b.trigger_msg_id!=''
        ORDER BY j.created_at,j.rowid,x.created_at,x.rowid
    """, (rid, jid))
    members = {}
    samples, repeated = [], []
    for job, name, mode, status, attempt, outcome, source, n_in, n_out, read, write in records:
        if job not in members:
            members[job] = dict(name=name, mode=mode, status=status, attempts=0, calls=0,
                                failedCalls=0, samples=[])
        item = members[job]
        item["attempts"] += int(bool(attempt))
        if not outcome:
            continue
        item["calls"] += 1
        item["failedCalls"] += int(outcome in ("error", "timeout"))
        usage = validate(dict(source=source, input=n_in, output=n_out, cacheRead=read, cacheWrite=write))
        if usage:
            samples.append(usage)
            item["samples"].append(usage)
            if item["calls"] > 1:
                repeated.append(usage)

    if not members or (len(members) == 1 and members[jid]["attempts"] <= 1):
        return None
    by_member = list(members.values())
    if not any(item["mode"] == "headless_cli" for item in by_member):
        return None
    for item in by_member:
        item["reportedUsage"] = _total(item.pop("samples"))
    return dict(members=by_member, calls=sum(m["calls"] for m in by_member),
                attempts=sum(m["attempts"] for m in by_member),
                retryAttempts=sum(max(0, m["attempts"]-1) for m in by_member),
                retryCalls=sum(max(0, m["calls"]-1) for m in by_member),
                failedCalls=sum(m["failedCalls"] for m in by_member),
                reportedUsage=_total(samples), retryUsage=_total(repeated))

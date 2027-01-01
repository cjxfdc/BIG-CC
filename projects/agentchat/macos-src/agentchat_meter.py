"""Client-reported token counts and project-level usage attribution. Keep separate from budget estimates and bills."""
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
    return dict(calls=count, input=tokens_in, output=tokens_out, total=tokens_in + tokens_out,
                cacheRead=cache_read, cacheWrite=cache_write)


def _total(samples):
    """Only add recorded counters. A missing cache counter is not a known zero."""
    if not samples:
        return None

    def add(key):
        values = [s[key] for s in samples]
        return sum(values) if None not in values else None

    return summary(len(samples), add("input"), add("output"), add("cacheRead"), add("cacheWrite"))


def _cache_partial(samples):
    """Report recorded cache counters even if only a subset of calls included cache fields."""
    reads = [s["cacheRead"] for s in samples if s.get("cacheRead") is not None]
    writes = [s["cacheWrite"] for s in samples if s.get("cacheWrite") is not None]
    return {
        "cacheRead": sum(reads) if reads else None,
        "cacheReadCalls": len(reads),
        "cacheWrite": sum(writes) if writes else None,
        "cacheWriteCalls": len(writes),
    }


def trigger_usage(c, rid, jid):
    """Direct human instruction only. Never attribute an unbound legacy log by sequence.

    Each member has at most one job per trigger ID. A lease retry is an attempt, not
    necessarily another CLI invocation. Count a repeated call only after a recorded call.
    Retries are already included in knownTotal / reportedUsage and listed separately
    under retryUsage without ever being double-counted.
    """
    records = c.execute("""
        SELECT j.job_id, COALESCE(NULLIF(m.display_name,''),a.name,'已退出成员'),
               j.mode, j.status, x.attempt_id, l.status, u.source,
               u.tokens_in, u.tokens_out, u.cache_read, u.cache_write,
               COALESCE(x.started_at,0), COALESCE(x.status,''), COALESCE(x.error_code,'')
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
    samples, repeated, raw_calls = [], [], []
    seen_attempts = set()
    for job, name, mode, status, attempt, outcome, source, n_in, n_out, read, write, started_at, att_status, err_code in records:
        if job not in members:
            members[job] = dict(jobId=job, name=name, mode=mode, status=status, attempts=0,
                                startedAttempts=0, calls=0, reportedCalls=0, unreportedCalls=0,
                                failedCalls=0, samples=[], rawCalls=[])
        item = members[job]
        if attempt and attempt not in seen_attempts:
            seen_attempts.add(attempt)
            item["attempts"] += 1
            if started_at > 0 or att_status in ("completed", "sent_unknown", "started"):
                item["startedAttempts"] += 1
        usage = validate(dict(source=source, input=n_in, output=n_out, cacheRead=read, cacheWrite=write)) if outcome else None
        if outcome:
            item["calls"] += 1
            item["failedCalls"] += int(outcome in ("error", "timeout"))
            is_retry = item["calls"] > 1
            if usage:
                item["reportedCalls"] += 1
                samples.append(usage)
                item["samples"].append(usage)
                if is_retry:
                    repeated.append(usage)
            else:
                item["unreportedCalls"] += 1
            call_rec = dict(jobId=job, memberName=name, attemptId=attempt or "", status=outcome,
                            isRetry=is_retry, reported=bool(usage), usage=usage)
            raw_calls.append(call_rec)
            item["rawCalls"].append(call_rec)
        elif (attempt and mode == "headless_cli" and started_at > 0
              and (att_status in ("completed", "sent_unknown")
                   or (att_status == "failed" and (err_code.startswith("provider_") or err_code in ("timeout", "cli_error", "error"))))):
            # Executed headless attempt with no usage_log/attempt_usage row => unreported call (never treated as free).
            item["calls"] += 1
            item["unreportedCalls"] += 1
            item["failedCalls"] += int(att_status == "failed")
            is_retry = item["calls"] > 1
            call_rec = dict(jobId=job, memberName=name, attemptId=attempt, status=att_status,
                            isRetry=is_retry, reported=False, usage=None)
            raw_calls.append(call_rec)
            item["rawCalls"].append(call_rec)

    if not members or (len(members) == 1 and members[jid]["attempts"] <= 1):
        return None
    by_member = list(members.values())
    if not any(item["mode"] == "headless_cli" for item in by_member):
        return None
    for item in by_member:
        item["reportedUsage"] = _total(item.pop("samples"))
        item["notStarted"] = item["startedAttempts"] == 0 and item["calls"] == 0
        item["unreported"] = item["unreportedCalls"] > 0
    total_calls = sum(m["calls"] for m in by_member)
    reported_calls = sum(m["reportedCalls"] for m in by_member)
    unreported_calls = sum(m["unreportedCalls"] for m in by_member)
    not_started_members = sum(1 for m in by_member if m["notStarted"])
    reported_members = sum(1 for m in by_member if m["reportedCalls"] > 0)
    rep_usage = _total(samples)
    retry_usage = _total(repeated)
    return dict(
        members=by_member,
        calls=total_calls,
        reportedCalls=reported_calls,
        unreportedCalls=unreported_calls,
        unreportedNotFree=unreported_calls > 0,
        reportedRatio=f"{reported_calls}/{total_calls}" if total_calls else "0/0",
        totalMembers=len(by_member),
        reportedMembers=reported_members,
        notStartedMembers=not_started_members,
        attempts=sum(m["attempts"] for m in by_member),
        retryAttempts=sum(max(0, m["attempts"] - 1) for m in by_member),
        retryCalls=sum(max(0, m["calls"] - 1) for m in by_member),
        failedCalls=sum(m["failedCalls"] for m in by_member),
        knownTotal=rep_usage["total"] if rep_usage else 0,
        reportedUsage=rep_usage,
        retryUsage=retry_usage,
        retryIncludedInTotal=bool(retry_usage),
        cacheBreakdown=_cache_partial(samples),
        rawCalls=raw_calls,
    )


def project_usage(store, rid):
    """AC-24: Room-scoped project usage attribution.

    Separates direct human instructions, agent/workflow follow-ups, and manually
    initiated independent tasks, tracks retries without double-counting, isolates
    same-named rooms by room_id, and allows expanding every aggregate to raw calls.
    """
    with store.lock:
        room = store.room(rid)
        if not room:
            return None
        c = store.conn
        rows = c.execute("""
            SELECT j.job_id, j.trigger_msg_id, j.trigger_seq, j.round_id,
                   j.agent_id, COALESCE(NULLIF(m.display_name,''), a.name, '已退出成员'),
                   j.mode, j.status, COALESCE(j.collaboration_kind,''),
                   COALESCE(j.result_msg_id,''), j.created_at,
                   COALESCE(s.author_type,''), COALESCE(s.human_origin,''), COALESCE(s.text,''),
                   x.attempt_id, COALESCE(x.status,''), COALESCE(x.started_at,0), COALESCE(x.error_code,''),
                   l.status, u.source, u.tokens_in, u.tokens_out, u.cache_read, u.cache_write
            FROM dispatch_jobs j
            LEFT JOIN messages s ON s.room_id=j.room_id AND s.msg_id=j.trigger_msg_id
            LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
            LEFT JOIN agents a ON a.id=j.agent_id
            LEFT JOIN dispatch_attempts x ON x.job_id=j.job_id AND x.room_id=j.room_id AND x.agent_id=j.agent_id
            LEFT JOIN attempt_usage u ON u.attempt=x.attempt_id AND x.mode='headless_cli'
            LEFT JOIN usage_log l ON l.id=u.log_id AND l.room_id=j.room_id AND l.agent_id=j.agent_id
                AND l.msg_seq=j.trigger_seq AND l.status IN ('ok','pass','error','timeout')
            WHERE j.room_id=?
            ORDER BY j.created_at, j.rowid, x.created_at, x.rowid
        """, (rid,)).fetchall()

    jobs = {}
    result_to_job = {}
    seen_att = set()
    for (jid, trig_msg, trig_seq, round_id, aid, aname, mode, jstatus, ckind, res_msg,
         created_at, author_type, human_origin, trig_text,
         att_id, att_status, started_at, err_code, log_status, source, n_in, n_out, cread, cwrite) in rows:
        if jid not in jobs:
            jobs[jid] = {
                "jobId": jid,
                "triggerMsgId": trig_msg or "",
                "triggerSeq": int(trig_seq or 0),
                "roundId": int(round_id or 0),
                "agentId": aid,
                "agentName": aname,
                "mode": mode,
                "status": jstatus,
                "collaborationKind": ckind,
                "resultMsgId": res_msg or "",
                "createdAt": created_at,
                "triggerAuthorType": author_type,
                "triggerOrigin": human_origin,
                "triggerPreview": (trig_text or "").strip()[:80],
                "attempts": 0,
                "startedAttempts": 0,
                "calls": 0,
                "reportedCalls": 0,
                "unreportedCalls": 0,
                "failedCalls": 0,
                "samples": [],
                "retrySamples": [],
                "rawCalls": [],
            }
            if res_msg:
                result_to_job[res_msg] = jid
        job = jobs[jid]
        if not att_id or att_id in seen_att:
            continue
        seen_att.add(att_id)
        job["attempts"] += 1
        if started_at > 0 or att_status in ("completed", "sent_unknown", "started"):
            job["startedAttempts"] += 1
        usage = validate(dict(source=source, input=n_in, output=n_out, cacheRead=cread, cacheWrite=cwrite)) if log_status else None
        executed = bool(log_status) or (
            mode == "headless_cli" and started_at > 0 and (
                att_status in ("completed", "sent_unknown")
                or (att_status == "failed" and (err_code.startswith("provider_") or err_code in ("timeout", "cli_error", "error")))
            )
        )
        if not executed:
            continue
        job["calls"] += 1
        is_retry = job["calls"] > 1
        st = log_status or att_status
        if st in ("error", "timeout", "failed"):
            job["failedCalls"] += 1
        if usage:
            job["reportedCalls"] += 1
            job["samples"].append(usage)
            if is_retry:
                job["retrySamples"].append(usage)
        else:
            job["unreportedCalls"] += 1
        job["rawCalls"].append({
            "jobId": jid,
            "attemptId": att_id,
            "agentId": aid,
            "agentName": aname,
            "triggerSeq": int(trig_seq or 0),
            "status": st,
            "isRetry": is_retry,
            "reported": bool(usage),
            "usage": usage,
        })

    # Trace parent-child chains by trigger_msg_id -> parent job's result_msg_id
    def root_of(jid):
        cur = jid
        visited = {cur}
        parent = None
        while True:
            tmsg = jobs[cur]["triggerMsgId"]
            pj = result_to_job.get(tmsg) if tmsg else None
            if not pj or pj not in jobs or pj in visited:
                break
            visited.add(pj)
            parent = pj
            cur = pj
        return cur, parent is not None

    # First direct human trigger message in the room acts as primary root if linked;
    # subsequent distinct human-authored triggers are classified as manual independent tasks
    # unless they are part of the same root trigger message.
    primary_trigger = next((job["triggerMsgId"] for job in jobs.values()
                            if job["triggerAuthorType"] == "human" and job["triggerOrigin"] in ("authored", "")
                            and job["triggerMsgId"]), "")

    buckets = {"direct": [], "followup": [], "manual": []}
    chains = {}

    for jid, job in jobs.items():
        root_jid, has_parent = root_of(jid)
        root_job = jobs[root_jid]
        if has_parent or job["triggerAuthorType"] == "agent" or job["collaborationKind"] in ("plan", "remediation", "review", "pipeline"):
            category = "followup"
        elif job["triggerMsgId"] and job["triggerMsgId"] == primary_trigger:
            category = "direct"
        elif job["triggerAuthorType"] == "human":
            category = "manual"
        else:
            category = "manual"

        job["category"] = category
        job["rootJobId"] = root_jid
        job["rootTriggerSeq"] = root_job["triggerSeq"]
        job["explicitAttributionRequired"] = category == "manual"
        buckets[category].append(job)

        chain_key = root_job["triggerMsgId"] or root_jid
        if chain_key not in chains:
            chains[chain_key] = {
                "chainId": chain_key,
                "rootTriggerSeq": root_job["triggerSeq"],
                "rootPreview": root_job["triggerPreview"],
                "category": "direct" if chain_key == primary_trigger else ("manual" if root_job["triggerAuthorType"] == "human" else "followup"),
                "jobs": [],
                "rawCalls": [],
                "samples": [],
                "retrySamples": [],
                "calls": 0,
                "reportedCalls": 0,
                "unreportedCalls": 0,
            }
        ch = chains[chain_key]
        ch["jobs"].append({
            "jobId": jid,
            "agentName": job["agentName"],
            "category": category,
            "status": job["status"],
            "triggerSeq": job["triggerSeq"],
            "calls": job["calls"],
            "reportedCalls": job["reportedCalls"],
            "unreportedCalls": job["unreportedCalls"],
            "reportedUsage": _total(job["samples"]),
            "retryUsage": _total(job["retrySamples"]),
            "rawCalls": job["rawCalls"],
        })
        ch["rawCalls"].extend(job["rawCalls"])
        ch["samples"].extend(job["samples"])
        ch["retrySamples"].extend(job["retrySamples"])
        ch["calls"] += job["calls"]
        ch["reportedCalls"] += job["reportedCalls"]
        ch["unreportedCalls"] += job["unreportedCalls"]

    def pack_bucket(items):
        b_samples = [s for j in items for s in j["samples"]]
        b_retries = [s for j in items for s in j["retrySamples"]]
        b_calls = sum(j["calls"] for j in items)
        b_rep = sum(j["reportedCalls"] for j in items)
        b_unrep = sum(j["unreportedCalls"] for j in items)
        b_not_started = sum(1 for j in items if j["startedAttempts"] == 0 and j["calls"] == 0)
        return {
            "jobCount": len(items),
            "calls": b_calls,
            "reportedCalls": b_rep,
            "unreportedCalls": b_unrep,
            "notStartedJobs": b_not_started,
            "reportedUsage": _total(b_samples),
            "retryUsage": _total(b_retries),
            "cacheBreakdown": _cache_partial(b_samples),
            "items": [
                {
                    "jobId": j["jobId"],
                    "agentName": j["agentName"],
                    "triggerSeq": j["triggerSeq"],
                    "triggerPreview": j["triggerPreview"],
                    "status": j["status"],
                    "rootJobId": j["rootJobId"],
                    "explicitAttributionRequired": j["explicitAttributionRequired"],
                    "calls": j["calls"],
                    "reportedCalls": j["reportedCalls"],
                    "unreportedCalls": j["unreportedCalls"],
                    "reportedUsage": _total(j["samples"]),
                    "retryUsage": _total(j["retrySamples"]),
                    "rawCalls": j["rawCalls"],
                }
                for j in items
            ],
        }

    all_samples = [s for j in jobs.values() for s in j["samples"]]
    all_retries = [s for j in jobs.values() for s in j["retrySamples"]]
    all_calls = sum(j["calls"] for j in jobs.values())
    all_rep = sum(j["reportedCalls"] for j in jobs.values())
    all_unrep = sum(j["unreportedCalls"] for j in jobs.values())
    all_not_started = sum(1 for j in jobs.values() if j["startedAttempts"] == 0 and j["calls"] == 0)
    rep_total = _total(all_samples)
    retry_total = _total(all_retries)

    chain_list = []
    for ch in chains.values():
        chain_list.append({
            "chainId": ch["chainId"],
            "rootTriggerSeq": ch["rootTriggerSeq"],
            "rootPreview": ch["rootPreview"],
            "category": ch["category"],
            "jobCount": len(ch["jobs"]),
            "calls": ch["calls"],
            "reportedCalls": ch["reportedCalls"],
            "unreportedCalls": ch["unreportedCalls"],
            "reportedUsage": _total(ch["samples"]),
            "retryUsage": _total(ch["retrySamples"]),
            "jobs": ch["jobs"],
            "rawCalls": ch["rawCalls"],
        })

    return {
        "roomId": rid,
        "roomName": room.get("name", ""),
        "jobCount": len(jobs),
        "calls": all_calls,
        "reportedCalls": all_rep,
        "unreportedCalls": all_unrep,
        "unreportedNotFree": all_unrep > 0,
        "reportedRatio": f"{all_rep}/{all_calls}" if all_calls else "0/0",
        "notStartedJobs": all_not_started,
        "knownTotal": rep_total["total"] if rep_total else 0,
        "reportedUsage": rep_total,
        "retryUsage": retry_total,
        "retryIncludedInTotal": bool(retry_total),
        "cacheBreakdown": _cache_partial(all_samples),
        "breakdown": {k: pack_bucket(v) for k, v in buckets.items()},
        "chains": chain_list,
        "pricingNote": "仅汇总客户端已回报词元；未回报调用单列且不算免费，缺单价时不输出确定金额。",
    }

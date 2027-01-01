"""Describe comparable, already-graded reviews, stratified comparisons and advisory collaboration guidance.

No model calls, automatic routing, or grade writes.
"""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import json
import secrets
from time import time
import unicodedata

from agentchat_artifacts import ArtifactError
from agentchat_evidence_review import _hash
from agentchat_review_trials import GROUPS, _analysis, _load, _rounded

_LIMIT = 100
_MIN_RECOMMEND_SAMPLES = 3


def ensure_trial_override_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS collaboration_choice_overrides(
          id TEXT PRIMARY KEY,
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          task_category TEXT NOT NULL DEFAULT '',
          rubric_version TEXT NOT NULL DEFAULT 'v1',
          recommended TEXT NOT NULL DEFAULT '',
          chosen TEXT NOT NULL,
          reason TEXT NOT NULL DEFAULT '',
          evidence_json TEXT NOT NULL DEFAULT '{}',
          created_at INTEGER NOT NULL)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_collab_override_room
          ON collaboration_choice_overrides(room_id, created_at DESC)
    """)


def _pct(num, den):
    if not den:
        return None
    val = (Decimal(num) * Decimal(100)) / Decimal(den)
    return format(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _matching(store, rid, tid):
    """Protocol, category, rubric version and grading state must match before a round can influence the report."""
    with store.lock:
        events = _load(store.conn, rid, tid)
        if "grade" not in events:
            raise ArtifactError("请先完成本轮三份评分，再查看同条件对照", 409)
        anchor = events["create"][0]
        cat = anchor.get("taskCategory") or ""
        rubric = anchor.get("rubricVersion") or "v1"
        # Never materialize the rest of the room, or expose ungraded records.
        return store.conn.execute("""
            SELECT a.trial_id,a.data,g.data,g.created_at
              FROM review_trial_events g JOIN review_trial_events a
                ON a.room_id=g.room_id AND a.trial_id=g.trial_id AND a.action='create'
             WHERE g.room_id=? AND g.action='grade'
               AND json_extract(a.data,'$.prompt')=?
               AND json_extract(a.data,'$.limitMinutes')=?
               AND json_extract(a.data,'$.billing')=?
               AND COALESCE(json_extract(a.data,'$.taskCategory'),'')=?
               AND COALESCE(json_extract(a.data,'$.rubricVersion'),'v1')=?
               AND (COALESCE(json_array_length(a.data,'$.critical'),0)>0)=?
             ORDER BY g.seq DESC LIMIT ?
        """, (rid, anchor["prompt"], anchor["limitMinutes"], anchor["billing"],
              cat, rubric, int(bool(anchor.get("critical"))), _LIMIT + 1)).fetchall()


def _unique(rows):
    """One latest score per connected set of corrected files and repeated evidence.

    A file can be copied under a different name and then revised. Simply retaining
    the first unseen digest would still count the original twice in such a chain.
    """
    parent = {}

    def root(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_origin = {}
    samples = []
    for i, (tid, raw, grade, at) in enumerate(rows):
        trial = json.loads(raw)
        source = trial["source"]
        parent[i] = i
        keys = (("file", source["meta"]["artifactId"]),
                ("body", _hash(unicodedata.normalize("NFC", source["text"]))))
        for key in keys:
            earlier = by_origin.setdefault(key, i)
            a, b = root(earlier), root(i)
            parent[max(a, b)] = min(a, b)
        samples.append((tid, trial, grade, at))
    for i, (tid, trial, grade, at) in enumerate(samples):
        if root(i) == i:
            yield tid, _analysis(trial, json.loads(grade)), at


def _aggregate(analyses, index, round_ids=None):
    group = list(GROUPS)[index]
    values = [r["groups"][index] for r in analyses]
    # Either all three groups are comparable on a round, or none enters the
    # monetary comparison. Do not use known charges to price missing calls.
    priced = [r["groups"][index] for r in analyses if not r["unknownCosts"]]
    gains = sum(len(v["additional"]) for v in values)
    losses = sum(len(v["missed"]) for v in values)
    priced_gains = sum(len(v["additional"]) for v in priced)
    delta = sum(v["deltaSeconds"] for v in values)
    cost = sum(Decimal(v["cost"]) for v in priced)
    fees = sum(Decimal(v["deltaCost"]) for v in priced)

    # AC-18: Distinguish item-weighted hit rate ("找出多少问题") from
    # round-averaged hit rate ("平均每份材料做得怎样") and preserve denominators.
    crit_found = 0
    crit_den = 0
    round_rates = []
    per_round_crit = []
    for idx, (a, v) in enumerate(zip(analyses, values)):
        den = int(a.get("criticalCount") or 0)
        if den > 0:
            found = int(v.get("criticalFound") or 0)
            crit_found += found
            crit_den += den
            rate = (Decimal(found) * Decimal(100)) / Decimal(den)
            round_rates.append(rate)
            per_round_crit.append({
                "roundId": round_ids[idx] if round_ids and idx < len(round_ids) else "",
                "found": found,
                "denominator": den,
                "rate": format(rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f"),
            })
    item_hit_rate = _pct(crit_found, crit_den) if crit_den > 0 else None
    round_avg_rate = (
        format((sum(round_rates) / Decimal(len(round_rates))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        if round_rates else None
    )

    return dict(
        group=group, name=GROUPS[group], valid=sum(v["valid"] for v in values),
        additional=gains, missed=losses, net=gains - losses,
        addedRounds=sum(bool(v["additional"]) for v in values),
        lostRounds=sum(bool(v["missed"]) for v in values),
        criticalFound=crit_found,
        criticalDenominator=crit_den,
        criticalItemHitRate=item_hit_rate,
        criticalRoundAvgRate=round_avg_rate,
        criticalPerRound=per_round_crit,
        criticalAdditional=sum(len(v.get("criticalAdditional", [])) for v in values),
        criticalLost=sum(len(v.get("criticalLost", [])) for v in values),
        criticalMissed=sum(len(v.get("criticalMissed", [])) for v in values),
        repeats=sum(v["repeats"] for v in values), invalid=sum(v["invalid"] for v in values),
        seconds=sum(v["seconds"] for v in values), deltaSeconds=delta,
        secondsPerAdditional=_rounded(Decimal(delta) / gains) if gains else None,
        totalCost=_rounded(cost) if priced else None,
        deltaCost=_rounded(fees) if priced else None, pricedGains=priced_gains,
        costPerAdditional=_rounded(fees / priced_gains) if priced_gains else None,
    )


def _summarize_chosen(chosen, *, matched_count=None, truncated=False, task_category="", rubric_version="v1"):
    round_ids = [tid for tid, _, _ in chosen]
    analyses = [analysis for _, analysis, _ in chosen]
    groups = [_aggregate(analyses, i, round_ids) for i in range(len(GROUPS))]
    missing = sum(len(v.get("allMissed", [])) for v in analyses)
    crit_den = sum(int(a.get("criticalCount") or 0) for a in analyses)
    priced_count = sum(not a["unknownCosts"] for a in analyses)
    included = len(chosen)
    matched = matched_count if matched_count is not None else included

    if missing:
        guidance = "有三组共同漏掉的关键项，请先复核原材料和评分。"
    elif any(g["criticalMissed"] for g in groups):
        guidance = "关键项覆盖不同，请先核对各组的漏项。"
    elif not any(g["valid"] for g in groups):
        guidance = "三组都没有有效发现，请先检查材料和问题编号。"
    elif not any(g["additional"] for g in groups):
        guidance = "这些样本中，多人未发现单助手以外的有效问题。"
    elif any(g["missed"] for g in groups):
        guidance = "多人有新增发现，也有单助手已发现的漏项。建议先核对具体差异。"
    else:
        guidance = "多人补充了有效问题，请结合额外的人工时间和完整费用判断。"

    return dict(
        groups=groups,
        matched=min(_LIMIT, matched),
        truncated=truncated,
        included=included,
        repeated=min(_LIMIT, matched) - included,
        priced=priced_count,
        pricingCoverage=dict(
            priced=priced_count,
            total=included,
            rate=_pct(priced_count, included) if included else "0.00",
        ),
        allMissed=missing,
        allMissedRate=_pct(missing, crit_den) if crit_den else None,
        criticalDenominator=crit_den,
        critical=any(a.get("criticalCount") for a in analyses),
        taskCategory=task_category,
        rubricVersion=rubric_version,
        guidance=guidance,
        rounds=[
            dict(
                id=key,
                gradedAt=at,
                priced=not a["unknownCosts"],
                allMissed=len(a.get("allMissed", [])),
                criticalCount=int(a.get("criticalCount") or 0),
                criticalNames=list(a.get("criticalNames") or []),
                criticalFound=[int(v.get("criticalFound") or 0) for v in a["groups"]],
                criticalRates=[v.get("criticalRate") for v in a["groups"]],
                taskCategory=a.get("taskCategory") or "",
                rubricVersion=a.get("rubricVersion") or "v1",
                valid=[v["valid"] for v in a["groups"]],
            )
            for key, a, at in chosen
        ],
    )


def compare(store, rid, tid):
    rows = _matching(store, rid, tid)
    if not rows:
        raise ArtifactError("找不到可核对的已评分记录，请刷新", 409)
    anchor_data = json.loads(rows[0][1])
    chosen = list(_unique(rows[:_LIMIT]))
    return _summarize_chosen(
        chosen,
        matched_count=len(rows),
        truncated=len(rows) > _LIMIT,
        task_category=anchor_data.get("taskCategory") or "",
        rubric_version=anchor_data.get("rubricVersion") or "v1",
    )


def stratified_summary(store, rid, *, all_rooms=False):
    """AC-29: Stratify all graded blind trials by (taskCategory, rubricVersion, hasCritical) with dedup."""
    with store.lock:
        if all_rooms:
            rows = store.conn.execute("""
                SELECT a.trial_id, a.data, g.data, g.created_at
                  FROM review_trial_events g JOIN review_trial_events a
                    ON a.room_id=g.room_id AND a.trial_id=g.trial_id AND a.action='create'
                  JOIN rooms r ON r.id=g.room_id AND COALESCE(r.archived,0)=0
                 WHERE g.action='grade'
                 ORDER BY g.seq DESC LIMIT ?
            """, (_LIMIT * 5,)).fetchall()
        else:
            rows = store.conn.execute("""
                SELECT a.trial_id, a.data, g.data, g.created_at
                  FROM review_trial_events g JOIN review_trial_events a
                    ON a.room_id=g.room_id AND a.trial_id=g.trial_id AND a.action='create'
                 WHERE g.room_id=? AND g.action='grade'
                 ORDER BY g.seq DESC LIMIT ?
            """, (rid, _LIMIT * 3)).fetchall()

    buckets = defaultdict(list)
    for row in rows:
        trial = json.loads(row[1])
        key = (
            trial.get("taskCategory") or "未分类",
            trial.get("rubricVersion") or "v1",
            bool(trial.get("critical")),
        )
        buckets[key].append(row)

    strata = []
    for (cat, rubric, has_crit), b_rows in sorted(buckets.items()):
        chosen = list(_unique(b_rows[:_LIMIT]))
        if not chosen:
            continue
        summary = _summarize_chosen(
            chosen,
            matched_count=len(b_rows),
            truncated=len(b_rows) > _LIMIT,
            task_category=cat,
            rubric_version=rubric,
        )
        strata.append(summary)
    return {
        "roomId": "" if all_rooms else rid,
        "scope": "all_rooms" if all_rooms else "room",
        "strataCount": len(strata),
        "totalIncluded": sum(s["included"] for s in strata),
        "strata": strata,
    }


def recommend_collaboration(store, rid, task_category="", *, rubric_version="", all_rooms=False, min_samples=_MIN_RECOMMEND_SAMPLES):
    """AC-30: Recommend collaboration mode from existing blind trials with explicit evidence boundaries.

    Never triggers any model call or automatic dispatch. Always preserves human override.
    """
    cat = (task_category or "").strip()
    rubric = (rubric_version or "").strip()
    with store.lock:
        params = []
        where = ["g.action='grade'"]
        if not all_rooms:
            where.append("g.room_id=?")
            params.append(rid)
        else:
            where.append("COALESCE(r.archived,0)=0")
        if cat:
            where.append("COALESCE(json_extract(a.data,'$.taskCategory'),'')=?")
            params.append(cat)
        if rubric:
            where.append("COALESCE(json_extract(a.data,'$.rubricVersion'),'v1')=?")
            params.append(rubric)
        sql = f"""
            SELECT a.trial_id, a.data, g.data, g.created_at
              FROM review_trial_events g JOIN review_trial_events a
                ON a.room_id=g.room_id AND a.trial_id=g.trial_id AND a.action='create'
              JOIN rooms r ON r.id=g.room_id
             WHERE {' AND '.join(where)}
             ORDER BY g.seq DESC LIMIT ?
        """
        params.append(_LIMIT + 1)
        rows = store.conn.execute(sql, params).fetchall()

    chosen = list(_unique(rows[:_LIMIT]))
    if not chosen:
        return {
            "taskCategory": cat,
            "rubricVersion": rubric or "v1",
            "sampleCount": 0,
            "minSamples": min_samples,
            "recommended": None,
            "recommendedLabel": "",
            "strength": "insufficient_evidence",
            "autoDispatch": False,
            "humanOverrideRequired": True,
            "reason": "暂无该任务类型的已评分盲评记录，不作强推荐，请由人工根据材料风险自行选择协作方式。",
            "limitations": ["当前样本量为 0，无法比较单助手、主笔加独立复核与多人并行的真实效果差异。"],
            "pricingCoverage": {"priced": 0, "total": 0, "rate": "0.00"},
            "summary": None,
        }

    summary = _summarize_chosen(
        chosen,
        matched_count=len(rows),
        truncated=len(rows) > _LIMIT,
        task_category=cat,
        rubric_version=rubric or "v1",
    )
    included = summary["included"]
    priced = summary["priced"]
    pricing_complete = priced == included and included > 0
    groups = {g["group"]: g for g in summary["groups"]}
    single, pair, parallel = groups["single"], groups["pair"], groups["parallel"]

    limitations = []
    if included < min_samples:
        limitations.append(f"当前仅纳入 {included} 份去重样本（建议至少 {min_samples} 份再作参考）。")
    if not pricing_complete:
        limitations.append(f"费用完整率为 {priced}/{included}（{summary['pricingCoverage']['rate']}%），缺报费用不能视为免费，费用差异暂不可完全比较。")
    if summary["allMissed"] > 0:
        limitations.append(f"存在 {summary['allMissed']} 项三组共同漏掉的关键问题，须先复核材料与提示词。")

    # Case 1: Insufficient samples
    if included < min_samples:
        return {
            "taskCategory": cat,
            "rubricVersion": rubric or "v1",
            "sampleCount": included,
            "minSamples": min_samples,
            "recommended": None,
            "recommendedLabel": "",
            "strength": "insufficient_evidence",
            "autoDispatch": False,
            "humanOverrideRequired": True,
            "reason": f"已有 {included} 份样本，少于建议下限（{min_samples} 份），证据不足，不作强推荐，保留人工选择。",
            "limitations": limitations,
            "pricingCoverage": summary["pricingCoverage"],
            "summary": summary,
        }

    # Case 2: All-missed or multi-agent critical loss
    multi_has_crit_loss = (pair["criticalLost"] > 0 or parallel["criticalLost"] > 0)
    if summary["allMissed"] > 0 or multi_has_crit_loss:
        return {
            "taskCategory": cat,
            "rubricVersion": rubric or "v1",
            "sampleCount": included,
            "minSamples": min_samples,
            "recommended": None,
            "recommendedLabel": "",
            "strength": "caution_missed_items",
            "autoDispatch": False,
            "humanOverrideRequired": True,
            "reason": "历史盲评中存在关键项漏检或多人组漏掉单助手已发现的问题，不建议直接按历史结果自动切换，请先核查漏项再由人工选定方案。",
            "limitations": limitations + ["多人协作存在漏项风险，增加人数不能替代人工关键项复核。"],
            "pricingCoverage": summary["pricingCoverage"],
            "summary": summary,
        }

    # Case 3: Missing pricing data -> advisory only, no strong cost-based recommendation
    if not pricing_complete:
        best_multi = None
        for cand in (pair, parallel):
            if cand["criticalAdditional"] > 0 or (cand["net"] > 0 and cand["missed"] == 0):
                if not best_multi or (cand["criticalAdditional"], cand["net"]) > (best_multi["criticalAdditional"], best_multi["net"]):
                    best_multi = cand
        return {
            "taskCategory": cat,
            "rubricVersion": rubric or "v1",
            "sampleCount": included,
            "minSamples": min_samples,
            "recommended": best_multi["group"] if best_multi else None,
            "recommendedLabel": best_multi["name"] if best_multi else "",
            "strength": "partial_cost_advisory",
            "autoDispatch": False,
            "humanOverrideRequired": True,
            "reason": (
                f"基于 {included} 份样本，{best_multi['name']}在发现率上有增量，但费用仅完整记录 {priced}/{included} 份，无法可靠比较成本，仅作弱提示，请人工确认。"
                if best_multi
                else f"基于 {included} 份样本，费用仅完整记录 {priced}/{included} 份且多人未稳定优于单助手，不作强推荐，请人工选择。"
            ),
            "limitations": limitations,
            "pricingCoverage": summary["pricingCoverage"],
            "summary": summary,
        }

    # Case 4: Sufficient samples + complete pricing + clean comparison
    # Prefer pair over parallel when gains are equal (simpler / lower coordination overhead).
    best = single
    for cand in (pair, parallel):
        has_gain = cand["criticalAdditional"] > 0 or (cand["net"] > 0 and cand["missed"] == 0)
        if has_gain and cand["criticalLost"] == 0 and cand["missed"] == 0:
            if best is single:
                best = cand
            elif (cand["criticalAdditional"], cand["net"]) > (best["criticalAdditional"], best["net"]):
                best = cand

    if best is single:
        reason = f"基于 {included} 份去重样本（费用完整 {priced}/{included}），多人协作未稳定带来单助手之外的无漏项净增，可优先考虑单助手，仍可由您改选。"
    else:
        reason = (
            f"基于 {included} 份去重样本（费用完整 {priced}/{included}），{best['name']}累计新增 {best['additional']} 项有效问题"
            + (f"（含关键项新增 {best['criticalAdditional']} 项）" if summary["critical"] else "")
            + f"且无关键漏项，建议优先参考「{best['name']}」并由您最终确认。"
        )
    return {
        "taskCategory": cat,
        "rubricVersion": rubric or "v1",
        "sampleCount": included,
        "minSamples": min_samples,
        "recommended": best["group"],
        "recommendedLabel": best["name"],
        "strength": "evidence_supported",
        "autoDispatch": False,
        "humanOverrideRequired": True,
        "reason": reason,
        "limitations": limitations + ["历史盲评仅反映过往样本，不代表当前材料必然一致；不会自动派单。"],
        "pricingCoverage": summary["pricingCoverage"],
        "summary": summary,
    }


def record_override(store, rid, body):
    """Persist user's manual selection/override against a collaboration recommendation. Never dispatches."""
    chosen = str(body.get("chosen") or "").strip()
    if chosen not in GROUPS:
        raise ArtifactError("请选择有效的协作方式：single / pair / parallel")
    recommended = str(body.get("recommended") or "").strip()
    if recommended and recommended not in GROUPS:
        raise ArtifactError("推荐方式字段无效")
    cat = str(body.get("taskCategory") or "").strip()[:40]
    rubric = (str(body.get("rubricVersion") or "").strip() or "v1")[:40]
    reason = str(body.get("reason") or "").strip()[:300]
    evidence = body.get("evidence") if isinstance(body.get("evidence"), dict) else {}
    oid = "cov_" + secrets.token_hex(8)
    now = int(time() * 1000)
    with store.write_transaction() as conn:
        ensure_trial_override_schema(conn)
        conn.execute(
            "INSERT INTO collaboration_choice_overrides(id,room_id,task_category,rubric_version,"
            "recommended,chosen,reason,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (oid, rid, cat, rubric, recommended, chosen, reason, json.dumps(evidence, ensure_ascii=False), now),
        )
    return {
        "id": oid,
        "roomId": rid,
        "taskCategory": cat,
        "rubricVersion": rubric,
        "recommended": recommended,
        "chosen": chosen,
        "chosenLabel": GROUPS[chosen],
        "overridden": bool(recommended and recommended != chosen),
        "reason": reason,
        "createdAt": now,
        "dispatched": False,
    }


def list_overrides(store, rid, limit=30):
    with store.lock:
        ensure_trial_override_schema(store.conn)
        rows = store.conn.execute(
            "SELECT id,task_category,rubric_version,recommended,chosen,reason,evidence_json,created_at "
            "FROM collaboration_choice_overrides WHERE room_id=? ORDER BY created_at DESC LIMIT ?",
            (rid, max(1, min(int(limit), 100))),
        ).fetchall()
    return [
        {
            "id": r[0], "taskCategory": r[1], "rubricVersion": r[2],
            "recommended": r[3], "chosen": r[4], "chosenLabel": GROUPS.get(r[4], r[4]),
            "overridden": bool(r[3] and r[3] != r[4]), "reason": r[5],
            "evidence": json.loads(r[6] or "{}"), "createdAt": r[7],
        }
        for r in rows
    ]

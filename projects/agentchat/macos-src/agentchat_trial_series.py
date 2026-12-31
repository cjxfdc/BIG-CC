"""Describe comparable, already-graded reviews. No model, routing, or grade writes."""
from decimal import Decimal
import json
import unicodedata

from agentchat_artifacts import ArtifactError
from agentchat_evidence_review import _hash
from agentchat_review_trials import GROUPS, _analysis, _load, _rounded

_LIMIT = 100


def _matching(store, rid, tid):
    """Protocol and grading state must match before a round can influence the report."""
    with store.lock:
        events = _load(store.conn, rid, tid)
        if "grade" not in events:
            raise ArtifactError("请先完成本轮三份评分，再查看同条件对照",409)
        anchor = events["create"][0]
        # Never materialize the rest of the room, or expose ungraded records.
        return store.conn.execute("""
            SELECT a.trial_id,a.data,g.data,g.created_at
              FROM review_trial_events g JOIN review_trial_events a
                ON a.room_id=g.room_id AND a.trial_id=g.trial_id AND a.action='create'
             WHERE g.room_id=? AND g.action='grade'
               AND json_extract(a.data,'$.prompt')=?
               AND json_extract(a.data,'$.limitMinutes')=?
               AND json_extract(a.data,'$.billing')=?
               AND (COALESCE(json_array_length(a.data,'$.critical'),0)>0)=?
             ORDER BY g.seq DESC LIMIT ?
        """,(rid,anchor["prompt"],anchor["limitMinutes"],anchor["billing"],
             int(bool(anchor.get("critical"))),_LIMIT+1)).fetchall()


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
    for i,(tid,raw,grade,at) in enumerate(rows):
        trial = json.loads(raw)
        source = trial["source"]
        parent[i] = i
        keys = (("file",source["meta"]["artifactId"]),
                ("body",_hash(unicodedata.normalize("NFC",source["text"]))))
        for key in keys:
            earlier = by_origin.setdefault(key,i)
            a,b = root(earlier),root(i)
            parent[max(a,b)] = min(a,b)
        samples.append((tid,trial,grade,at))
    for i,(tid,trial,grade,at) in enumerate(samples):
        if root(i)==i:
            yield tid,_analysis(trial,json.loads(grade)),at


def _aggregate(analyses, index):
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
    return dict(group=group,name=GROUPS[group],valid=sum(v["valid"] for v in values),
                additional=gains,missed=losses,net=gains-losses,
                addedRounds=sum(bool(v["additional"]) for v in values),
                lostRounds=sum(bool(v["missed"]) for v in values),
                criticalAdditional=sum(len(v.get("criticalAdditional",[])) for v in values),
                criticalLost=sum(len(v.get("criticalLost",[])) for v in values),
                criticalMissed=sum(len(v.get("criticalMissed",[])) for v in values),
                repeats=sum(v["repeats"] for v in values), invalid=sum(v["invalid"] for v in values),
                seconds=sum(v["seconds"] for v in values), deltaSeconds=delta,
                secondsPerAdditional=_rounded(Decimal(delta)/gains) if gains else None,
                totalCost=_rounded(cost) if priced else None,
                deltaCost=_rounded(fees) if priced else None, pricedGains=priced_gains,
                costPerAdditional=_rounded(fees/priced_gains) if priced_gains else None)


def compare(store, rid, tid):
    rows = _matching(store, rid, tid)
    if not rows:
        raise ArtifactError("找不到可核对的已评分记录，请刷新",409)
    chosen = list(_unique(rows[:_LIMIT]))
    analyses = [analysis for _,analysis,_ in chosen]
    groups = [_aggregate(analyses,i) for i in range(len(GROUPS))]
    missing = sum(len(v.get("allMissed",[])) for v in analyses)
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
    return dict(groups=groups,matched=min(_LIMIT,len(rows)),truncated=len(rows)>_LIMIT,
                included=len(chosen),repeated=min(_LIMIT,len(rows))-len(chosen),
                priced=sum(not a["unknownCosts"] for a in analyses),allMissed=missing,
                critical=any(a.get("criticalCount") for a in analyses),guidance=guidance,
                rounds=[dict(id=key,gradedAt=at,priced=not a["unknownCosts"],allMissed=len(a.get("allMissed",[])),
                             valid=[v["valid"] for v in a["groups"]]) for key,a,at in chosen])

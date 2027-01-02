"""Read-only, version-bound material scans. Pages never create review links."""
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import combinations, islice
from pathlib import Path
from time import time

from agentchat_artifacts import ArtifactError, revision_of
from agentchat_evidence_review import Documents, _active, _edge, _enabled, _hash, _latest

QUICK = 120
PAGE = 80
MAX_POSITIONS = 20000  # Same upper bound as the document readers.
STALE = "材料、权限或关联已变化，请重新扫描"


def _integer(value, low, high):
    raw = str(value)
    if len(raw) > 12 or not raw.isascii() or not raw.isdigit() or not low <= int(raw) <= high:
        raise ArtifactError("扫描范围或分页参数无效")
    return int(raw)


def _inventory(store, rid):
    rows = store.conn.execute("""
        SELECT a.id, c.version_id, a.rel_path, v.suffix, c.registered_at
          FROM work_artifacts a JOIN work_current_versions c ON c.artifact_id=a.id
          JOIN work_versions v ON v.id=c.version_id
         WHERE a.room_id=? AND a.dir_id<>'@delivery'
         ORDER BY (v.suffix='.xlsx') DESC,
                  (SELECT MIN(seq) FROM work_artifact_revisions WHERE artifact_id=a.id), a.rel_path, a.id
    """, (rid,)).fetchall()
    return {aid: dict(artifactId=aid, versionId=vid, file=Path(rel).name, suffix=suffix,
                      registeredAt=at, revision=revision_of(store.conn, vid))
            for aid, vid, rel, suffix, at in rows}


def _excluded(store, rid, inventory):
    edges = {_edge(s) for s in _latest(store, rid) if _active(s)}
    for a, k, b, t, revisions, at in store.conn.execute(
            "SELECT source_aid,source_key,target_aid,target_key,revision_pair,created_at "
            "FROM evidence_suggestion_rejections WHERE room_id=?", (rid,)):
        if a not in inventory or b not in inventory:
            continue
        left, right = inventory[a], inventory[b]
        # Older clients saved only a timestamp. Never carry an ignore across a new registration.
        if revisions == f"{left['revision']}/{right['revision']}" or (
                not revisions and at >= max(left["registeredAt"], right["registeredAt"])):
            edges.add(((a, k), (b, t)))
    return edges | {(b, a) for a, b in edges}


def _scan(docs, doc, limit):
    vid = doc["versionId"]
    coverage = dict(doc, scanned=0, total=None, remaining=None, skipped=0, skipReasons=[],
                    firstKey="", lastKey="", nextKey="", status="unreadable", reason="")
    if doc["suffix"] not in (".docx", ".xlsx", ".md", ".txt"):
        coverage.update(status="unsupported", reason="暂不支持自动核对该格式，请人工查看原件")
        return coverage, []
    try:
        _, items, cells = docs.load(vid)
    except (ArtifactError, OSError) as exc:
        coverage["reason"] = str(exc) if isinstance(exc, ArtifactError) else "文件无法读取，请检查权限和路径"
        return coverage, []
    n = min(limit, len(items))
    keys = list(islice(items, n + 1))
    coverage.update(scanned=n, total=len(items), remaining=len(items)-n,
                    firstKey=keys[0] if n else "", lastKey=keys[n-1] if n else "",
                    nextKey=keys[n] if n < len(items) else "", status="partial" if n < len(items) else "scanned")
    if not items:
        coverage.update(status="empty", reason="未提取到可核对的文字或单元格，请人工检查原件")
    reasons, points = {}, []

    def skip(reason):
        coverage["skipped"] += 1
        entry = reasons.setdefault(reason, dict(reason=reason, count=0, examples=[]))
        entry["count"] += 1
        if len(entry["examples"]) < 3:
            entry["examples"].append(key)

    for key in keys[:n]:
        text = items[key][1]
        cell = cells.get(key, {})
        if len(text) > 2000:
            skip("原文超过 2000 字，请人工定位或拆分")
            continue
        if cell.get("unverifiedReason"):
            skip(cell["unverifiedReason"])
            continue
        if cell.get("hasFormula"):
            skip("公式仅有缓存值，须在原表复算")
            continue
        if not text.strip():
            continue
        try:
            point = docs.point(vid, key, "", "", scan_only=True)
        except ArtifactError as exc:
            skip(str(exc))
            continue
        if point["problem"]:
            skip(point["problem"])
            continue
        if not point["numeric"]:
            continue
        point["subjectName"] = point["axis"][0]
        points.append(point)
    if coverage["skipped"] and not coverage["remaining"]:
        coverage["status"] = "gaps"
    coverage["skipReasons"] = list(reasons.values())
    coverage["pointCount"] = len(points)
    return coverage, points


def _index(points):
    amounts, fields = defaultdict(list), defaultdict(list)
    for p in points:
        value, unit, currency = p["numeric"]
        amounts[Decimal(value)].append(p)
        if p["subjectName"] and "?" not in p["axis"] and unit:
            fields[(*p["axis"], unit, currency)].append(p)
    return amounts, fields


def _residual(left, right):
    # Cancel shared amounts one occurrence at a time. Comparing every value with every
    # other value would invent 6480 differences in two identical 81-line schedules.
    available = Counter(Decimal(p["numeric"][0]) for p in right)
    result = []
    for p in left:
        amount = Decimal(p["numeric"][0])
        if available[amount]:
            available[amount] -= 1
        else:
            result.append(p)
    return result


def _blocks(indexes, focus, differences):
    for a, b in combinations(indexes, 2):
        if focus and focus not in (a, b):
            continue
        first, second = indexes[a][differences], indexes[b][differences]
        for key, left in first.items():
            right = second.get(key)
            if not right:
                continue
            if differences:
                left, right = _residual(left, right), _residual(right, left)
            if left and right:
                yield a, left, b, right


def _candidate(src, tgt, different, sources, targets):
    reasons, conflicts = [], []
    score = 0
    if different:
        conflicts.append(f"金额不同（{src['value']} {src['unit']} 与 {tgt['value']} {tgt['unit']}）")
    elif src["numeric"][1:] == tgt["numeric"][1:]:
        reasons.append("按单位换算后数值相同" if src["unit"] != tgt["unit"] else "数值与单位相同")
        score = 3
    else:
        conflicts.append("单位或币种不同，不能判为相同金额")
    for label, x, y in zip(("科目", "税额口径", "分期", "时点"), src["axis"], tgt["axis"]):
        if "?" in (x, y):
            conflicts.append(f"{label}无法唯一定位")
        elif x and y:
            if x != y:
                conflicts.append(f"{label}不同（{x} 与 {y}）")
            else:
                reasons.append(f"{label}一致（{x}）")
                score += 3 if label == "科目" else 2
        elif x or y:
            reasons.append(f"仅单侧标明{label}（{x or y}），须人工确认口径")
    if src["header"] and tgt["header"] and src["header"] != tgt["header"]:
        conflicts.append(f"表头不同（{src['header']} 与 {tgt['header']}）")
    multi = sources > 1 or targets > 1
    if multi:
        reasons.append(f"存在多个候选（{sources} 处依据、{targets} 处成果），须人工选择")
    ambiguous = multi or bool(conflicts)
    identity = [(p["artifactId"], p["revision"], p["key"]) for p in (src, tgt)]
    return dict(id="sug_" + _hash(identity)[:20], score=score, source=src, target=tgt,
                field=src["subjectName"] or tgt["subjectName"] or src["rowLabel"] or tgt["rowLabel"] or "金额项",
                matchReasons=reasons, conflicts=conflicts, multiCandidate=multi, candidateCountForTarget=sources,
                ambiguous=ambiguous, autoBound=False, requiresConfirmation=True,
                status="difference" if different else "needs_selection" if ambiguous else "suggested")


def _page(indexes, excluded, focus, differences, offset, take):
    # Count whole rectangular groups without constructing their Cartesian product.
    # Only the requested page needs quotes, match reasons and ambiguity flags.
    total, selected = 0, []
    hits = Counter()
    blocked = defaultdict(set)
    for source, target in excluded:
        blocked[source].add(target)
    for a, left, b, right in _blocks(indexes, focus, differences):
        keys = {p["key"] for p in right}
        for t in right:
            hits[b, t["key"]] += len(left)
        for s in left:
            sk = a, s["key"]
            omit = {k for doc, k in blocked.get(sk, ()) if doc == b and k in keys}
            size = len(right) - len(omit)
            hits[sk] += size
            for key in omit:
                hits[b, key] -= 1
            if take and total + size > offset and len(selected) < PAGE:
                start = max(0, offset - total)
                stop = start + PAGE - len(selected)
                page = (islice((p for p in right if p["key"] not in omit), start, stop)
                        if omit else right[start:stop])
                selected.extend((s, t) for t in page)
            total += size
    return total, [_candidate(s, t, differences, hits[t["artifactId"], t["key"]], hits[s["artifactId"], s["key"]])
                   for s, t in selected]


def suggest_evidence_links(store, rid, *, snapshot="", scanLimit=QUICK, offset=0, artifactId="", kind="matches"):
    limit, offset = _integer(scanLimit, QUICK, MAX_POSITIONS), _integer(offset, 0, 999999999999)
    if kind not in ("matches", "differences"):
        raise ArtifactError("请选择关联候选或金额差异")
    if (limit > QUICK or offset) and not snapshot:
        raise ArtifactError("请先获取本次扫描的首页")
    with store.lock:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        _enabled(store)
        inventory = _inventory(store, rid)
        if artifactId and artifactId not in inventory:
            raise ArtifactError(STALE if snapshot else "未找到筛选材料", 409 if snapshot else 404)
        excluded = _excluded(store, rid, inventory)
        coverage, indexes = [], {}
        for aid, doc in inventory.items():
            # Re-read both the retained and working digests on every request. Keep
            # only one parsed file in memory. No shared cache of private quotes.
            row, points = _scan(Documents(store, rid), doc, limit)
            coverage.append(row)
            if points:
                indexes[aid] = _index(points)
        stamp = _hash([rid, inventory, sorted(excluded), [(c["total"], c["reason"]) for c in coverage]])
        if snapshot and stamp != snapshot:
            raise ArtifactError(STALE, 409)
    total, matches = _page(indexes, excluded, artifactId, False, offset, kind == "matches")
    diff_total, differences = _page(indexes, excluded, artifactId, True, offset, kind == "differences")
    count = total if kind == "matches" else diff_total
    remaining = sum(c["remaining"] or 0 for c in coverage)
    skipped = [c for c in coverage if c["reason"]]
    gaps = sum(c["skipped"] for c in coverage)
    return dict(roomId=rid, suggestions=matches, suggestionCount=len(matches), totalSuggestions=total,
                ambiguousCount=sum(s["ambiguous"] for s in matches), autoBound=False,
                differences=differences, differenceCount=diff_total, coverage=coverage, skippedFiles=skipped,
                remaining=remaining, hasUnscanned=bool(remaining or skipped),
                skippedPositions=gaps, coverageComplete=bool(coverage) and not (remaining or skipped or gaps),
                snapshot=stamp, scanLimit=limit, nextScanLimit=min(MAX_POSITIONS, max(600, limit*2)) if remaining else None,
                kind=kind, artifactId=artifactId, offset=offset, pageSize=PAGE,
                nextOffset=offset + PAGE if offset + PAGE < count else None)


def reject_evidence_suggestion(store, rid, body):
    a, k, b, t = [str(body.get(key) or "").strip()
                  for key in ("sourceArtifactId", "sourceKey", "targetArtifactId", "targetKey")]
    if not all((a, k, b, t)) or a == b:
        raise ArtifactError("请提供完整的来源与目标位置标识")
    with store.write_transaction() as conn:
        _enabled(store)
        inventory = _inventory(store, rid)
        if a not in inventory or b not in inventory:
            raise ArtifactError(STALE, 409)
        revisions = [inventory[aid]["revision"] for aid in (a, b)]
        if body.get("suggestionRevisions", revisions) != revisions:
            raise ArtifactError(STALE, 409)
        docs = Documents(store, rid)
        for aid, key in ((a, k), (b, t)):
            if key not in docs.load(inventory[aid]["versionId"])[1]:
                raise ArtifactError(STALE, 409)
        conn.execute(
            "INSERT OR REPLACE INTO evidence_suggestion_rejections"
            "(room_id,source_aid,source_key,target_aid,target_key,reason,created_at,revision_pair) VALUES(?,?,?,?,?,?,?,?)",
            (rid, a, k, b, t, str(body.get("reason") or "").strip()[:300], int(time()*1000),
             f"{revisions[0]}/{revisions[1]}"))
    return {"ok": True, "manualLinkAllowed": True}


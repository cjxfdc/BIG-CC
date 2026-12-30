"""Independent submissions, evidence comparison and scoped re-execution under the dispatch lock."""
import hashlib
import json
import re
import secrets

from agentchat_artifacts import ArtifactError
from agentchat_comparison import extract
from agentchat_matrix import CollaborationError, dump, limit
from agentchat_dispatch import now_ms


def ensure_checks(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS evidence_rounds(
            batch_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS evidence_room ON evidence_rounds(room_id);
        CREATE TABLE IF NOT EXISTS change_requests(
            room_id TEXT NOT NULL, token TEXT PRIMARY KEY, batch_id TEXT NOT NULL);
    """)


def require(ok, reason, status=409):
    if not ok:
        raise CollaborationError(reason, status)


def validate_check(spec, tasks):
    if not spec:
        return {}
    require(isinstance(spec, dict), "独立核对格式无效", 400)
    ids, fields, version = (spec.get(k) for k in ("tasks", "fields", "versionId"))
    require(isinstance(ids, list) and 2 <= len(ids) <= 8 and all(isinstance(i, str) and i in tasks for i in ids)
            and len({tasks[i]["agentId"] for i in ids}) == len(ids), "请指定 2 到 8 位不同成员的核对任务", 400)
    require(isinstance(fields, list) and 1 <= len(fields) <= 12 and all(
        isinstance(f, str) and re.fullmatch(r"[^｜|\r\n]{1,60}", f) and f == f.strip() and f for f in fields)
        and len(set(fields)) == len(fields), "请填写不重复的核对字段", 400)
    require(isinstance(version, str) and version, "请选择共同输入版本", 400)
    for i in ids:
        t = tasks[i]
        require(not (t["dependsOn"] or t.get("nodes") or t.get("auditorId") or t["inputs"]),
                "首轮独立核对只使用共同版本。请移除该行的单独输入、前置、预设拍板和审计", 400)
    return dict(versionId=version, fields=fields, tasks=ids)


_VALUE = re.compile(r"[+\-−]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")
_UNSIGNED = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")
_UNIT = re.compile(r"[A-Za-z\u4e00-\u9fff%‰㎡²³]+(?:[/／·][A-Za-z\u4e00-\u9fff㎡²³]+)*")
_CURRENCY_TAIL = re.compile(
    r"(?i)(?:(?:US|HK|NT|CN)\s*[$￥¥]|[$￥¥€£₩₽฿]|(?<![A-Za-z])(?:RMB|CNY|USD|EUR|GBP|JPY|HKD))\s*$"
)
_SIGN_CHARS = set("+-−﹣－＋")
_NEG_CHARS = set("-−﹣－")
_POS_CHARS = set("+＋")
_AMBIGUOUS_LEFT = set("±负亏减扣.,，．/／(（eE~～–—'’[【")
_OPEN_PARENS = set("(（")
_CLOSE_PARENS = set(")）")


def supports_amount(evidence, quote, value, unit):
    return next(supported_spans(evidence, quote, value, unit), None) is not None


def supported_spans(evidence, quote, value, unit):
    """Yield only original offsets that passed all sign, unit and quotation checks."""
    from agentchat_amount_context import normalize
    evidence, quote, value = map(normalize, (evidence, quote, value))
    if not quote or not _VALUE.fullmatch(value) or not _UNIT.fullmatch(unit):
        return
    start = evidence.find(quote)
    if start < 0 or evidence.find(quote, start + 1) != -1:
        return  # A repeated snippet can refer to an entirely different number.
    end = start + len(quote)
    norm_val = value.replace(",", "").replace("−", "-")
    want_neg = norm_val.startswith("-")
    want_pos = norm_val.startswith("+")
    want_abs = norm_val.lstrip("+-")

    for match in _UNSIGNED.finditer(evidence):
        if match.start() < start or match.end() > end:
            continue
        if match.group().replace(",", "") != want_abs:
            continue
        # Reject adjacent digits or malformed grouping/decimal fragments immediately around digits.
        raw_left = evidence[:match.start()]
        # A comma between two complete labelled amounts is not a thousands separator.
        sep = re.search(r"(?:亿元|万元|千元|元)(?:[（(](?:不含税|含税|未税|除税)[）)])?\s*[,，]\s*$", raw_left)
        if raw_left and (raw_left[-1].isdigit() or (raw_left[-1] in ".,，．'’eE" and not sep)):
            continue
        if match.end() < len(evidence) and (evidence[match.end()].isdigit() or evidence[match.end()] in ".,，．'’"):
            continue

        # Inspect prefix leftward across spaces and at most one currency symbol/code.
        pos = len(raw_left.rstrip())
        sign_char = ""
        sign_pos = -1
        saw_currency = False
        ambiguous = False

        # Case 1: sign directly before digits (e.g. ￥-2650 or -2650)
        if pos > 0 and raw_left[pos - 1] in _SIGN_CHARS:
            sign_char = raw_left[pos - 1]
            sign_pos = pos - 1
            # Reject detached sign separated by whitespace for positive/unsigned mismatch or ambiguous spacing
            pos = len(raw_left[:pos - 1].rstrip())

        # Optional currency symbol/code before digits or before sign (e.g. -￥2650, −¥2,650, -$2,650, ￥-2650)
        cm = _CURRENCY_TAIL.search(raw_left[:pos])
        if cm:
            saw_currency = True
            pos = len(raw_left[:cm.start()].rstrip())
            # Check for a sign BEFORE the currency symbol (e.g. -￥2650, -$2,650.00)
            if pos > 0 and raw_left[pos - 1] in _SIGN_CHARS:
                if sign_char:
                    ambiguous = True  # double sign like -￥-2650
                else:
                    sign_char = raw_left[pos - 1]
                    sign_pos = pos - 1
                    pos = len(raw_left[:pos - 1].rstrip())

        if ambiguous:
            continue
        # Anything immediately left of the expression must not be another sign, digit, paren, or negator.
        if pos > 0 and (raw_left[pos - 1].isdigit() or raw_left[pos - 1] in _SIGN_CHARS or (raw_left[pos - 1] in _AMBIGUOUS_LEFT and not sep)):
            continue

        # Enforce sign consistency AND require any sign present in evidence to lie inside the cited quote.
        if sign_char:
            if sign_pos < start:
                continue  # Sign was truncated outside the cited excerpt!
            # Reject detached sign separated by space from number when no currency sits between (e.g. "- 2650")
            if not saw_currency and evidence[sign_pos + 1:match.start()].strip() == "" and (match.start() - sign_pos) > 1:
                continue
            if sign_char in _NEG_CHARS:
                if not want_neg:
                    continue
            elif sign_char in _POS_CHARS:
                if want_neg:
                    continue
                if not want_pos and not saw_currency:
                    continue
        else:
            if want_neg or want_pos:
                continue

        suffix = re.compile(r"\s*" + re.escape(unit)).match(evidence, match.end())
        if not suffix or suffix.end() > end:
            continue
        right = evidence[suffix.end():].lstrip()
        if (right and right[0] not in "，,。；;、：:！!？?）)]】"
                and not re.match(r"(?:和|与|及|以及)\s*[-+−￥¥]?\d|[（(](?:(?:不?含(?:增值)?税|未税|除税)[）)]|其中[^()（）]{1,120}[）)])", right)):
            continue
        # Conservatively reject closing parenthesis if an unmatched opening paren preceded earlier in the same clause
        if right and right[0] in _CLOSE_PARENS:
            clause = raw_left[:pos]
            last_open = max(clause.rfind("("), clause.rfind("（"))
            last_close = max(clause.rfind(")"), clause.rfind("）"))
            if last_open > last_close:
                continue
        yield match.start(), suffix.end()


def read_fields(answer, fields, source):
    result = {}
    for field in fields:
        lines = [[s.strip() for s in re.split("[|｜]", line)] for line in answer.splitlines()]
        matches = [v for v in lines if v[0] == field]
        parts = matches[0][1:] if len(matches) == 1 and len(matches[0]) == 6 else [""]*5
        value, unit, basis, location, quote = parts
        evidence = source.get(location, ("", ""))[1]
        ok = (all(v and len(v) <= 500 and v not in ("未找到", "无", "-", "未知") for v in parts)
              and supports_amount(evidence, quote, value, unit))
        result[field] = dict(value=value, unit=unit, basis=basis, location=location, quote=quote, supported=bool(ok))
    return result


class VerificationMixin:
    def _round(self, batch):
        row = self.conn.execute("SELECT data FROM evidence_rounds WHERE batch_id=?", (batch,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _save_round(self, data):
        self.conn.execute("INSERT OR REPLACE INTO evidence_rounds VALUES(?,?,?)",
                          (data["batchId"], data["roomId"], dump(data)))

    def _round_item(self, jid):
        return self.conn.execute("SELECT batch_id,item_id FROM collaboration_assignments WHERE job_id=?",
                                 (jid,)).fetchone() or ("", "")

    def _content(self, rid, version):
        try:
            return extract(self.store.artifacts.file(rid, version))
        except (ArtifactError, OSError) as exc:
            raise CollaborationError("输入版本不属于本空间或留存校验失败", 409) from exc

    def _material(self, rid, version):
        items, _, warnings = self._content(rid, version)
        text = "\n".join(f"{key} {value}" for key, (_, value) in items.items() if value.strip())
        require(text and not warnings and len(text) <= 30000,
                "请选用可完整提取的普通 Word 或文本，最多 30000 字。复杂材料请登记摘录版本")
        return "留存版本 " + version + " · 仅取正文和普通表格文字\n" + text

    def _init_check(self, rid, batch, spec):
        from agentchat_adjudication import build_excerpt_pack
        mat = self._material(rid, spec["versionId"])
        items = self._content(rid, spec["versionId"])[0]
        sha = self.conn.execute(
            "SELECT digest FROM work_versions WHERE id=?", (spec["versionId"],)
        ).fetchone()
        pack = build_excerpt_pack(rid, spec["versionId"], sha[0] if sha else "", items, mat)
        self._save_round(dict(**spec, roomId=rid, batchId=batch, kind="check",
                              collaborationMode="independent_check",
                              answers={}, disputes=[], excerptPack=pack,
                              material=mat, state="sealed"))

    def sealed_member(self, rid, aid):
        return bool(self.conn.execute("""SELECT 1 FROM evidence_rounds e JOIN collaboration_assignments a
            ON a.batch_id=e.batch_id WHERE e.room_id=? AND a.agent_id=? AND json_extract(e.data,'$.state')='sealed'
            AND a.item_id IN (SELECT value FROM json_each(e.data,'$.tasks'))""", (rid,aid)).fetchone())

    def sealed(self, jid):
        batch, item = self._round_item(jid)
        data = self._round(batch)
        return data.get("state") == "sealed" and item in data["tasks"]

    def verification_detail(self, jid):
        batch, item = self._round_item(jid)
        data = self._round(batch)
        if not data:
            return None
        data.pop("material", None)
        data.pop("frozen", None)
        if data["state"] == "sealed":
            submitted = list(data.pop("answers"))
            data["submitted"] = submitted
            data["missingTasks"] = [t for t in (data.get("tasks") or []) if t not in submitted]
            data["awaitingCount"] = len(data["missingTasks"])
            data.pop("firstAnswers", None)
        if data["kind"]=="redo" and data["state"]=="review":
            data["eligibleVersions"] = self._review_versions(data)
        data["item"] = item
        return data

    def _check_complete(self, data, item, jid, msg, text):
        batch, rid = data["batchId"], data["roomId"]
        task = self.conn.execute("SELECT agent_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()[0]
        people = self._members(rid)
        runtime = self.conn.execute("SELECT runtime_model FROM dispatch_attempts WHERE job_id=? AND result_msg_id=?",
                                    (jid,msg["id"])).fetchone()
        data["answers"][item] = dict(text=text, agent=task, name=people[task]["name"], jobId=jid,
                                     model=runtime[0] if runtime else "", preference=people[task].get("model",""),
                                     mode=people[task]["listenMode"],
                                     messageId=msg["id"], seq=msg["seq"], relay=msg.get("humanOrigin")=="relay"
                                     or msg.get("authorType")=="human")
        if len(data["answers"]) < len(data["tasks"]):
            self._save_round(data)
            return []
        try:
            items = self._content(rid, data["versionId"])[0]
        except CollaborationError:
            items = {}  # Missing proof must become a human question, never a match.
        for ident in data["tasks"]:
            a = data["answers"][ident]
            a["fields"] = read_fields(a["text"], data["fields"], items)
            display = (f"[人工代传 · {a['name']}]\n" if a["relay"] else "") + a["text"]
            self.conn.execute("UPDATE messages SET text=? WHERE room_id=? AND msg_id=?",
                              (display, rid, a["messageId"]))
            a["delivery"], _ = self.store.artifacts.submit_text_in_tx(
                rid, a["jobId"], a["jobId"], a["agent"], {"id": a["messageId"]}, a["text"])
        first = data["answers"][data["tasks"][0]]
        import copy as _copy
        from agentchat_adjudication import build_evidence_matrix
        # 71-04: 永久冻结首次独立提交意见为只读，后续分歧讨论与补证另存不覆盖初答
        data["firstAnswers"] = _copy.deepcopy(data["answers"])
        matrix = build_evidence_matrix(data, items)
        data["matrix"] = matrix
        matrix_by_field = {m["field"]: m for m in matrix}
        for field in data["fields"]:
            values = [data["answers"][i]["fields"][field] for i in data["tasks"]]
            m_info = matrix_by_field.get(field) or {}
            header_bad = any(not e.get("headerMatched", True) for e in m_info.get("entries") or [])
            if (
                m_info.get("status") == "matched"
                and all(v["supported"] for v in values)
                and all(v == values[0] for v in values)
                and not header_bad
            ):
                continue
            question = f"核对「{field}」依据不足或有分歧，请选择汇总口径"
            choices = [f"{i} · {v['value'][:50]}{v['unit'][:20]} · {v['basis'][:80] or '依据待核'}"
                       for i, v in zip(data["tasks"], values)]
            did = "dec_" + secrets.token_hex(10)
            self.conn.execute("INSERT INTO task_decisions(id,room_id,job_id,question,options,target) VALUES(?,?,?,?,?,?)",
                              (did, rid, first["jobId"], question, dump(choices), ""))
            data["disputes"].append(dict(id=did, field=field, status=m_info.get("status", "disputed")))
            try:
                import agentchat_resilience as _res_sw
                if _res_sw.is_feature_enabled(self.store, "scheduler"):
                    import agentchat_scheduler as _sched
                    _sched.enqueue_notification_in_tx(
                        self.store, rid,
                        item_type="decision", item_id=did, revision=1,
                        urgency="high", title=f"待裁决：{question[:60]}", body_text=question,
                    )
            except Exception:
                pass
        data["state"] = "disputed" if data["disputes"] else "matched"
        self._save_round(data)
        self.store._insert_message_in_tx(rid, "system", "system", "系统",
            f"独立核对已交齐 · {data['versionId']} · {len(data['disputes'])} 项需人拍板。分别提交，外部上下文未核实。",
            reply_to=first["messageId"], create_jobs=False)
        return self._release_ready(rid, batch)

    def check_decision(self, jid, did):
        data = self._round(self._round_item(jid)[0])
        if any(d["id"] == did for d in data.get("disputes", [])):
            require(not data.get("supplementPending"), "补证尚未逐项复审")
            return data

    def _check_sources(self, data, deps, ident):
        if data.get("kind") != "check" or not set(deps).intersection(data["tasks"]):
            return []
        if data["state"] in ("sealed", "terminated_incomplete") or data.get("supplementPending"):
            return None
        if (data.get("disputeRound") or {}).get("state") == "active":
            return None
        first = data["tasks"][0]
        job = data["answers"][first]["jobId"]
        extra = [] if first in deps else self.decision_sources(job, ident)
        return extra + data.get("supplements", [])

    def _notes(self, rid, version, notes):
        require(isinstance(notes, list) and 1 <= len(notes) <= 20, "请填写 1 至 20 条批注", 400)
        items, _, warnings = self._content(rid, version)
        result = []
        for n, note in enumerate(notes, 1):
            require(isinstance(note, dict) and isinstance(note.get("key"), str), "批注格式错误", 400)
            key, comment = note["key"], note.get("comment")
            require(key in items and items[key][1] == note.get("quote"), "原文与位置不符，请重新定位")
            require(isinstance(comment, str) and 0 < len(comment.strip()) <= 600 and len(items[key][1]) <= 2000,
                    "批注须为 1 至 600 字，原文不超过 2000 字", 400)
            result.append(dict(id=f"P{n}", key=key, location=items[key][0], quote=items[key][1],
                               comment=comment.strip(), version=version, manual=bool(warnings)))
        return result


    def _lineage(self, rid, batch):
        """Scheduling edges are local. Resolve each prerequisite from its nearest ancestor."""
        seen, latest = set(), {}
        while True:
            require(batch and batch not in seen, "无法追溯完整分工，请核对原批次")
            seen.add(batch)
            plan = self._workflow_plan(rid, batch)
            data = self._round(batch)
            require(plan.get("tasks") and (not data or data["roomId"] == rid), "找不到原批次依据")
            assignments = dict(self.conn.execute(
                "SELECT item_id,job_id FROM collaboration_assignments WHERE room_id=? AND batch_id=?", (rid,batch)))
            for t in plan["tasks"]:
                require(t["id"] in assignments, "原分工记录不完整")
                latest.setdefault(t["id"], (assignments[t["id"]], data))
            if data.get("kind") != "redo":
                graph = {t["id"]: t["dependsOn"] for t in plan["tasks"]}
                require(set(latest) <= graph.keys(), "原任务编号不匹配")
                return graph, latest, data
            batch = data.get("parent")

    def _frozen_result(self, rid, dep, job, data):
        flow = self.review_for(job) if job else None
        if flow and flow["state"] != "archived":
            return None
        delivery = flow["delivery"] if flow else ""
        row = self.conn.execute(
            "SELECT m.msg_id,m.seq,m.text FROM dispatch_jobs j JOIN messages m ON m.room_id=j.room_id "
            "AND m.msg_id=coalesce(nullif(?,''),j.result_msg_id) WHERE j.room_id=? AND j.job_id=? AND j.status='completed'",
            (delivery, rid, job)).fetchone()
        if not row:
            return None
        answer = data.get("answers", {}).get(dep)
        if answer and (answer["jobId"] != job or answer["messageId"] != row[0]):
            return None
        version = flow["version"] if flow else (answer or {}).get("delivery")
        if data.get("kind") == "redo":
            saved = self.conn.execute(
                "SELECT s.version_id FROM work_submissions s JOIN work_versions v ON v.id=s.version_id "
                "JOIN work_artifacts a ON a.id=v.artifact_id WHERE a.room_id=? AND a.dir_id='@delivery' AND s.msg_id=?",
                (rid,row[0])).fetchone()
            if not saved or (version and version != saved[0]):
                return None
            version = saved[0]
        return dict(taskId=dep, messageId=row[0], seq=row[1], text=row[2], frozenJob=job, frozenVersion=version)

    def _valid_frozen(self, rid, source):
        row = self.conn.execute(
            "SELECT text,human_origin FROM messages WHERE room_id=? AND msg_id=? AND seq=?",
            (rid, source["messageId"], source["seq"])).fetchone()
        if not row or row[0] != source["text"]:
            return False
        version = source.get("frozenVersion")
        if not self.conn.execute(
                "SELECT 1 FROM dispatch_jobs j LEFT JOIN review_runs r ON j.job_id=r.root WHERE j.room_id=? "
                "AND j.job_id=? AND coalesce(json_extract(r.data,'$.delivery'),j.result_msg_id)=?",
                (rid,source["frozenJob"],source["messageId"])).fetchone():
            return False
        if not version:
            return True
        if not self.conn.execute("SELECT 1 FROM work_submissions WHERE version_id=? AND msg_id=?",
                                 (version,source["messageId"])).fetchone():
            return False
        try:
            retained = self.store.artifacts.file(rid,version).read_text("utf-8")
        except (OSError, ArtifactError, UnicodeError):
            return False
        body = row[0].partition("\n")[2] if row[1]=="relay" else row[0]
        return retained == body.replace("\r\n","\n").replace("\r","\n")

    def _inherit(self, rid, ident, deps, selected, latest, check, supplement):
        sources = []
        if not supplement and check.get("kind")=="check" and set(deps).intersection(check["tasks"]):
            owner = check["tasks"][0]
            require(owner in check["answers"], "独立核对未完成")
            decisions = self.decision_sources(check["answers"][owner]["jobId"], ident)
            require({d["id"] for d in check["disputes"]} <= {d["decisionId"] for d in decisions},
                    "原核对决定不完整")
            sources.extend(decisions)
            keep = False
            for source in check.get("supplements", []):
                if not source.get("acceptanceId"):
                    keep = source["taskId"] not in {"补证 "+i for i in selected}
                if keep:
                    sources.append(source)
        for dep in deps:
            if dep in selected:
                continue
            require(dep in latest, "缺少原分工依赖")
            job, data = latest[dep]
            result = self._frozen_result(rid,dep,job,data)
            require(result, dep+" 缺少可引用的交付或决定")
            sources.append(result)
            sources.extend(self._workflow_sources(job,ident))
            if data.get("kind")=="redo" and dep==data["root"]:
                require(data.get("acceptance"), "缺少补证复审决定")
                sources.append(self._acceptance(data))
        require(self.valid_evidence(rid,sources), "原文、版本或拍板依据已失效")
        return list({s["messageId"]:s for s in sources}.values())

    def _eligible_files(self, rid, baseline, job):
        # Version rows are immutable and deduplicated. Re-registering an old digest
        # adds a submission, never a new version. Use insertion order to break ms ties.
        return [vid for vid, in self.conn.execute("""
            SELECT DISTINCT v.id FROM work_versions base
            JOIN work_versions v ON v.artifact_id=base.artifact_id AND v.rowid>base.rowid
            JOIN work_artifacts a ON a.id=v.artifact_id AND a.room_id=? AND a.dir_id!='@delivery'
            JOIN work_submissions s ON s.version_id=v.id
            JOIN dispatch_jobs j ON j.job_id=s.job_id AND j.room_id=a.room_id
            WHERE base.id=? AND j.job_id=? AND v.created_at>=base.created_at
            AND v.created_at>=j.created_at AND s.created_at>=j.created_at
            AND (s.msg_id='' OR s.msg_id=j.result_msg_id)""", (rid,baseline,job))]

    def _annotation_versions(self, flow, point):
        for entry in reversed(flow["history"]):
            if entry["kind"] == "revision" and entry["version"] == point["revised"]:
                return self._eligible_files(flow["room"], point["version"], entry["jobId"])
        return []

    def _review_versions(self, data):
        job = data["jobId"]
        flow = self.review_for(job)
        if flow:
            row = self.conn.execute("SELECT job_id FROM dispatch_jobs WHERE room_id=? AND result_msg_id=?",
                                    (data["roomId"],data["result"])).fetchone()
            if not row:
                return []
            job = row[0]
        versions = self._eligible_files(data["roomId"],data["versionId"],job)
        if not data["notes"] or data["delivery"] != data["versionId"]:
            versions.insert(0, data["delivery"])
        return versions

    def _impact(self, rid, body):
        batch, version = body.get("batchId"), body.get("versionId")
        require(isinstance(batch, str) and isinstance(version, str), "请选择分工和版本", 400)
        plan = self._workflow_plan(rid, batch)
        require(plan.get("tasks"), "没有该空间的原分工")
        material = self._material(rid, version)
        origin = self._round(batch)
        graph, latest, check = self._lineage(rid,batch)
        tasks = {t["id"]: t for t in plan["tasks"]}
        for i, t in tasks.items():
            t["originalDependencies"] = graph[i]
        root = body.get("root")
        require(isinstance(root, str) and root in tasks, "请选择退回的原任务", 400)
        jobs = dict(self.conn.execute("SELECT item_id,job_id FROM collaboration_assignments WHERE room_id=? AND batch_id=?",
                                      (rid, batch)))
        changed = {root}
        while True:
            found = {i for i, t in tasks.items() if changed.intersection(t["dependsOn"])}
            if found <= changed:
                break
            changed |= found
        selected = body.get("selected", [i for i in tasks if i in changed])
        require(isinstance(selected, list) and root in selected and all(isinstance(i, str) and i in tasks for i in selected)
                and len(set(selected)) == len(selected), "请勾选退回项及本轮需重做的任务", 400)
        selected = [i for i in tasks if i in selected]
        cost = sum(1 + int(bool(tasks[i].get("auditorId"))) for i in selected)
        budget = limit(body.get("budget", cost), 100)
        people = self._members(rid)
        preview, blocks, frozen, identity = [], [], {}, []
        if origin.get("state") == "sealed":
            blocks.append("请等待独立核对首轮交齐")
        if cost > budget:
            blocks.append("本轮派单额度不足")
        if self.store.is_room_ended(rid) or self.discussing(rid):
            blocks.append("空间未在执行阶段")
        if self.conn.execute("""SELECT 1 FROM evidence_rounds WHERE room_id=? AND json_extract(data,'$.parent')=?
                AND json_extract(data,'$.state') IN ('running','review','paused')""",(rid,batch)).fetchone():
            blocks.append("本批次已有进行中的补证或复审")
        if origin.get("supplementPending") or origin.get("state") in ("review", "running", "paused"):
            blocks.append("上一轮复审尚未完成")
        supplement = origin.get("kind") == "check" and any(
            not d["answer"] for d in self.decisions(jobs[origin["tasks"][0]]))
        if supplement and (selected != [root] or root not in origin["tasks"]):
            blocks.append("核对分歧未决定，仅可单独退回一名核对成员补证")
        for i, t in tasks.items():
            aid, jid = t["agentId"], jobs.get(i, "")
            member = people.get(aid, {})
            guard = self.store.check_guard(rid, aid) if member else {"allowed": False, "reason": "成员已移除"}
            status = self.conn.execute("SELECT status,result_msg_id FROM dispatch_jobs WHERE job_id=?", (jid,)).fetchone()
            state, mid = status or ("waiting", "")
            flow = self.review_for(jid) if jid else None
            if flow and flow["state"] == "archived":
                mid = flow["delivery"]
            version_jobs = [x[0] for x in self.conn.execute(
                "SELECT version_id FROM work_submissions WHERE job_id=?", (jid,))]
            linked = version in version_jobs or (origin.get("versionId") == version and i in origin.get("tasks", []))
            reason = "指定退回" if i == root else ("依赖 " + "、".join(k for k in t["dependsOn"] if k in changed)
                      if i in changed else "无已知依赖，请人工判断")
            if linked:
                reason += " · 引用该版本"
            remaining = guard.get("maxCallsHour", 0)
            preview.append(dict(id=i, jobId=jid, agent=member.get("name", "已移除"), reason=reason, state=state,
                                selected=i in selected, remaining=remaining-guard["callsHour"] if remaining else None,
                                tokens=guard["maxTokensRoom"]-guard["tokensRoom"] if guard.get("maxTokensRoom") else None,
                                blocked=guard["reason"], audit=bool(t.get("auditorId"))))
            identity.append([jid, state, mid, member.get("memberConfigVer"), flow and flow["revision"],
                             self.decisions(jid) if jid else []])
            if i not in selected:
                continue
            if state == "sent_unknown":
                blocks.append(i+" 发送状态未知，须先核实")
            elif not jid or state != "completed" or (flow and flow["state"] != "archived"):
                blocks.append(i+" 请先完成原任务和验收")
            if member.get("listenMode")=="unconfirmed":
                blocks.append(i+" 尚未确认接入方式")
            if not guard["allowed"]:
                blocks.append(i+" "+guard["reason"])
            if t.get("auditorId") and (t["auditorId"] not in people or not self.store.check_guard(rid,t["auditorId"])["allowed"]):
                blocks.append(i+" 审计成员不可用")
            if not supplement and any(not d["answer"] for d in self.decisions(jid)):
                blocks.append(i+" 原决定尚未齐备")
            try:
                frozen[i] = self._inherit(rid,i,graph[i],selected,latest,check,supplement)
            except CollaborationError as exc:
                blocks.append(i+" · "+str(exc))
        notes = self._notes(rid, version, body["notes"]) if body.get("notes") else []
        if not all(self.valid_evidence(rid, refs) for refs in frozen.values()):
            blocks.append("历史决定或验收依据无效")
        token = hashlib.sha256(dump([rid,batch,identity,version,root,selected,notes,budget,frozen,origin.get("supplements"),
                                     self._signature(people)]).encode()).hexdigest()
        return (dict(items=preview, count=cost, budget=budget, selected=selected, blocked=blocks, token=token,
                     supplement=supplement, notes=notes), plan, material, frozen)

    def _redo(self, rid, row, body):
        require(isinstance(body.get("token"),str),"请先预览重做范围",400)
        existing = self.conn.execute("SELECT batch_id FROM change_requests WHERE room_id=? AND token=?",
                                     (rid, body.get("token", ""))).fetchone()
        preview, plan, material, frozen = self._impact(rid, body)
        require(body.get("token") == preview["token"], "预览已变化，请重新核对")
        if existing:
            return dict(batchId=existing[0], idempotent=True, jobIds=[])
        require(not preview["blocked"], "；".join(preview["blocked"]))
        parent, root = body["batchId"], body["root"]
        batch = "batch_"+secrets.token_hex(8)
        selected = preview["selected"]
        people = self._members(rid)
        tasks = [t for t in plan["tasks"] if t["id"] in selected]
        original = self._round(parent)
        extra_budget = preview["budget"] - preview["count"]
        data = dict(kind="redo", batchId=batch, roomId=rid, parent=parent, root=root, tasks=selected,
                    state="running", notes=preview["notes"], versionId=body["versionId"], material=material,
                    frozen=frozen, budget=preview["budget"], supplement=preview["supplement"], reviews=[])
        if preview["supplement"]:
            original["supplementPending"] = batch
            self._save_round(original)
        for t in tasks:
            ident, aid = t["id"], t["agentId"]
            t["dependsOn"] = [d for d in t["originalDependencies"] if d in selected]
            if t.get("nodes"):
                t["nodes"] = [g for g in t["nodes"] if not g["target"] or g["target"] in selected]
            if t.get("auditorId"):
                # Reserve one execution and one independent audit for each selected audited task.
                # Additional rounds may only use the explicitly confirmed spare allocation.
                additional = min(extra_budget, max(0, t["budget"]-2))
                t["budget"] = min(t["budget"], 2+additional)
                extra_budget -= additional
                t["configs"] = {a: people[a]["memberConfigVer"] for a in (aid, t["auditorId"])}
            old, prompt, refs = self.conn.execute(
                "SELECT job_id,prompt,sources FROM collaboration_assignments WHERE batch_id=? AND item_id=?",
                (parent, ident)).fetchone()
            t["deliveryRoot"] = t.get("deliveryRoot") or old
            if original.get("kind") == "check" and ident in original["tasks"]:
                prompt = t["prompt"] + "\n请补证，按字段给出数值、单位、口径、来源位置和原文。"
            self.conn.execute("INSERT INTO collaboration_assignments(batch_id,item_id,room_id,agent_id,prompt,"
                "inputs,deliverable,dependencies,sources,member_version,nodes) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (batch, ident, rid, aid, prompt, "", t["deliverable"], dump(t["dependsOn"]), refs,
                 people[aid]["memberConfigVer"], dump(t.get("nodes", []))))
        self.conn.execute("INSERT INTO workflow_plans VALUES(?,?,?)", (batch, rid, dump(dict(plan,tasks=tasks))))
        self.conn.execute("INSERT INTO change_requests VALUES(?,?,?)", (rid,preview["token"],batch))
        self._save_round(data)
        return dict(batchId=batch, jobIds=self._release_ready(rid,batch))

    def _redo_complete(self, data, item, jid, msg, text):
        rid, batch = data["roomId"], data["batchId"]
        t = next(t for t in self._workflow_plan(rid, batch)["tasks"] if t["id"] == item)
        vid, _ = self.store.artifacts.submit_text_in_tx(rid,t["deliveryRoot"],jid,t["agentId"],msg,text)
        if item == data["root"]:
            data.update(state="review", delivery=vid, jobId=jid, result=msg["id"], seq=msg["seq"], text=text)
        self._save_round(data)

    def _recheck(self, rid, row, body):
        require(isinstance(body.get("batchId"),str),"请选择本轮记录",400)
        data = self._round(body.get("batchId",""))
        require(data.get("roomId")==rid and data.get("state")=="review" and data.get("delivery")==body.get("delivery"),
                "本轮交付已变化或尚未完成")
        require(not self.store.is_room_ended(rid) and not self.store.global_paused() and not self.store.is_room_paused(rid),
                "请先恢复空间运行",423)
        new = body.get("versionId") or data["delivery"]
        require(isinstance(new, str), "请选择复核版本", 400)
        require(new in self._review_versions(data), "请选择本轮交付正文或晚于批注基准且关联本轮整改的同一文件新版")
        graph, latest, check = self._lineage(rid,data["parent"])
        for item in data["tasks"]:
            require(item in graph,"原分工已变化")
            sources = self._inherit(rid,item,graph[item],data["tasks"],latest,check,data["supplement"])
            if any("frozenJob" in s for s in data["frozen"][item]):
                require(data["frozen"][item]==sources, "任务依据已变化，请重新核对")
            data["frozen"][item] = sources
        delivery = self._frozen_result(rid, data["root"], data["jobId"], data)
        require(delivery and delivery["frozenVersion"] == data["delivery"]
                and delivery["messageId"] == data["result"] and self._valid_frozen(rid, delivery),
                "本轮交付原文或版本已失效")
        _, shape, warnings = self._content(rid,data["versionId"])
        after, new_shape, other = self._content(rid,new)
        check = self.store.artifacts.working_status(rid,new)
        if check["state"] in ("changed","unreadable"):
            require(body.get("acknowledgment")==check, "工作原件变化，请刷新并确认仅复核留存版")
        data["working"] = check
        require(new != data["versionId"] or not data["notes"], "批注整改请提交新版")
        reviews = body.get("reviews", [])
        require(isinstance(reviews,list) and len(reviews)==len(data["notes"]), "须逐条复审全部批注")
        for note, answer in zip(data["notes"], reviews):
            require(isinstance(answer,dict) and answer.get("id")==note["id"] and answer.get("confirmed") is True,
                    "请逐条确认已核实")
            key = answer.get("key")
            require(isinstance(key,str) and key in after and after[key][1].strip() and answer.get("quote")==after[key][1],
                    "新稿位置或证据不匹配")
            drift = bool(warnings or other or shape != new_shape or key != note["key"] or
                         after[key][0]!=note["location"] or new != data["delivery"])
            require(not drift or answer.get("relocated") is True, "位置或版本发生变化，请人工重新定位并确认")
            data["reviews"].append(dict(id=note["id"], key=key, location=after[key][0], after=after[key][1],
                                        before=note["quote"], version=new, relocated=drift))
        self._ensure_live(rid, data)
        msg = self.store._insert_message_in_tx(rid,"human","human","我",
            "【补证复审通过】"+data["root"]+" · "+data["delivery"]+" · 复核版本 "+new+"\n"+dump(data["reviews"]),
            reply_to=data["result"],create_jobs=False)
        data.update(state="approved", acceptance=msg["id"], acceptedSeq=msg["seq"], checked=new)
        self._save_round(data)
        jobs = self._release_ready(rid,data["batchId"])
        if data["supplement"]:
            origin = self._round(data["parent"])
            require(origin.pop("supplementPending",None)==data["batchId"],"补证轮次已变化")
            origin.setdefault("supplements",[]).extend([
                dict(taskId="补证 "+data["root"], messageId=data["result"], seq=data["seq"], text=data["text"]),
                self._acceptance(data)])
            self._save_round(origin)
            jobs += self._release_ready(rid,data["parent"])
        return dict(jobIds=jobs, messageId=msg["id"])

    def _ensure_live(self, rid, data):
        require(self.conn.execute("SELECT 1 FROM messages WHERE room_id=? AND msg_id=?",
                                  (rid, data["result"])).fetchone(), "原始交付已撤回")

    @staticmethod
    def _acceptance(data):
        return dict(taskId="补证复审", acceptanceId=data["acceptance"], messageId=data["acceptance"],
                    seq=data["acceptedSeq"], text="已复核 "+data["checked"]+" · 交付 "+data["delivery"])

    def _redo_inbox(self):
        rows = self.conn.execute("""SELECT r.id,r.name,j.job_id,j.trigger_seq,json_extract(e.data,'$.root'),
            coalesce(nullif(m.display_name,''),a.name,j.agent_id),json_extract(e.data,'$.state')
            FROM evidence_rounds e JOIN rooms r ON r.id=e.room_id
            JOIN dispatch_jobs j ON j.job_id=json_extract(e.data,'$.jobId')
            LEFT JOIN room_members m ON m.room_id=r.id AND m.agent_id=j.agent_id
            LEFT JOIN agents a ON a.id=j.agent_id WHERE json_extract(e.data,'$.state') IN ('review','paused')""")
        return [dict(roomId=r,roomName=name,jobId=j,triggerSeq=seq,agentName=agent,
                     title=item+" · 局部重新执行",action="逐项复审" if state=="review" else "核对额度")
                for r,name,j,seq,item,agent,state in rows]


    def _extra_inputs(self, data, deps, ident):
        if data.get("kind") != "redo":
            return self._check_sources(data, deps, ident)
        sources = list(data["frozen"][ident])
        if data["root"] in deps:
            if not data.get("acceptance"):
                return None
            sources.append(self._acceptance(data))
        return sources

    def _round_prompt(self, data, ident, prompt):
        if data.get("kind") == "check" and ident in data["tasks"]:
            return ("【独立核对】分别提交，外部上下文未核实。只根据下列共同版本逐项核对。\n"
                    +prompt+"\n核对字段："+"、".join(data["fields"])+"\n"
                    "每行填写 字段｜数值｜单位｜口径｜位置编号｜原文摘录。找不到请填未找到。不要附待拍板指令。\n"
                    +data["material"])
        if data.get("kind") == "redo":
            notes = "\n批量整改，请逐条回应并交完整正文\n"+dump(data["notes"]) if data["notes"] and ident==data["root"] else ""
            return "【局部重做】"+data["batchId"]+" · 来源 "+data["parent"]+"\n"+prompt+notes+"\n"+data["material"]
        return prompt

    def _resume_redo(self, rid, row, body):
        data = self._round(body.get("batchId",""))
        require(data.get("roomId")==rid and data.get("state")=="paused","当前无等待额度的任务")
        require(not self.store.is_room_ended(rid) and not self.store.global_paused() and not self.store.is_room_paused(rid),
                "请先恢复空间运行", 423)
        # Rebuild and verify frozen lineage inputs for any not-yet-dispatched task in this redo batch
        # (fixes 2.6.26.0 -> 2.6.26.1 upgrade of approved+paused batches without mutating dispatched history).
        dispatched = {
            item for item, jid in self.conn.execute(
                "SELECT item_id, job_id FROM collaboration_assignments WHERE room_id=? AND batch_id=?",
                (rid, data["batchId"])
            ) if jid
        }
        pending_items = [i for i in data.get("tasks", []) if i not in dispatched]
        if pending_items:
            graph, latest, check = self._lineage(rid, data["parent"])
            frozen = dict(data.get("frozen") or {})
            for item in pending_items:
                require(item in graph, "原分工已变化")
                sources = self._inherit(rid, item, graph[item], data["tasks"], latest, check, data.get("supplement"))
                existing = frozen.get(item) or []
                if any("frozenJob" in s for s in existing):
                    require(existing == sources, "任务依据已变化，请重新核对")
                frozen[item] = sources
            data["frozen"] = frozen
        data["state"] = "approved" if data.get("acceptance") else "running"
        self._save_round(data)
        jobs = self._release_ready(rid,data["batchId"])
        require(jobs, "仍未满足派单额度、成员配置或前置条件")
        return dict(jobIds=jobs)

    def _release_budget(self, data, aid, jid):
        if data.get("kind") != "redo":
            return True
        guard = self.store.check_guard(data["roomId"], aid)
        if guard["allowed"]:
            return True
        data.update(state="paused", reason=guard["reason"], jobId=data.get("jobId") or jid)
        self._save_round(data)
        return False

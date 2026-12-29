"""Workflow templates and review transitions. All mutations share the dispatch transaction."""
import json
import re
import secrets

from agentchat_artifacts import ArtifactError
from agentchat_dispatch import now_ms


class CollaborationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def ensure_matrix_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS workflow_templates(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, blueprint TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workflow_plans(
            batch_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, plan TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS review_runs(
            root TEXT PRIMARY KEY, room_id TEXT NOT NULL, batch_id TEXT NOT NULL,
            state TEXT NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS review_pending ON review_runs(state,room_id);
        CREATE TABLE IF NOT EXISTS review_jobs(
            job_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, root TEXT NOT NULL, sources TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS review_history ON review_jobs(root);
        CREATE TRIGGER IF NOT EXISTS stop_cancelled_review AFTER UPDATE OF status ON dispatch_jobs
        WHEN NEW.status IN ('cancelled','failed') AND OLD.status<>NEW.status
        BEGIN
            UPDATE review_runs SET state='stopped',
                data=json_set(data,'$.state','stopped','$.reason','派单取消或失败，后继未放行',
                              '$.revision',json_extract(data,'$.revision')+1)
            WHERE root=(SELECT root FROM review_jobs WHERE job_id=NEW.job_id)
              AND json_extract(data,'$.current')=NEW.job_id AND state IN ('execution','revision','review');
        END;
    """)
    restore_human_issues(conn)
    enforce_revision_barriers(conn)


def limit(value, high):
    if isinstance(value, str) and re.fullmatch("[0-9]{1,3}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= high:
        raise CollaborationError(f"请填写 1 到 {high} 之间的整数")
    return value


def workflow_options(task, members):
    extra = {}
    auditor = task.get("auditorId")
    if auditor:
        if not isinstance(auditor, str) or auditor not in members or auditor == task["agentId"]:
            raise CollaborationError("请指定另一名独立审计成员，不能自审")
        extra.update(auditorId=auditor, maxRounds=limit(task.get("maxRounds", 2), 10),
                     budget=limit(task.get("budget", 6), 50))
    nodes = task.get("gates", "")
    if not isinstance(nodes, str) or len(nodes) > 5000:
        raise CollaborationError("拍板节点须为文本，最多 5000 字")
    if nodes.strip():
        gates = []
        for line in nodes.strip().splitlines():
            parts = [s.strip() for s in re.split("[|｜]", line)]
            target, question = "", parts[0]
            if question.startswith("@"):
                target, _, question = question[1:].partition(" ")
                question = question.strip()
            options = parts[1:]
            if (not question or len(question) > 300 or not 2 <= len(options) <= 6
                    or any(not x or len(x) > 100 for x in options) or len(set(options)) != len(options)
                    or len(gates) >= 5 or any(g["question"] == question and g["target"] == target for g in gates)):
                raise CollaborationError("每项最多 5 个拍板节点，每行填问题和 2 至 6 个不同选项，用｜分隔")
            gates.append(dict(question=question, target=target, options=options))
        extra.update(gates=nodes.strip(), nodes=gates)
    return extra


def parse_report(text, version, issues):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError()
        return dict(pairs)
    content = "\n".join(x for x in text.splitlines() if not x.strip().startswith("【待拍板")).strip()
    match = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", content, re.S)
    try:
        r = json.loads(match[1] if match else content, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(r, dict) or set(r) - {"version", "verdict", "closed", "open", "issues", "note"}
            or r.get("version") != version or r.get("verdict") not in ("pass", "return", "human")
            or not isinstance(r.get("note", ""), str)):
        return None
    for field in ("closed", "open", "issues"):
        values = r.get(field)
        if (not isinstance(values, list) or len(values) > 50 or
                not all(isinstance(x, str) and x.strip() and len(x) <= 1000 for x in values)
                or len(set(values)) != len(values)):
            return None
    checklist = r["closed"] + r["open"]
    if set(checklist) != set(issues) or len(checklist) != len(issues):
        return None
    if r["verdict"] != "human" and (r["verdict"] == "pass") == bool(r["open"] or r["issues"]):
        return None
    return r


def record_report(flow, entry, report):
    entry.update(report)
    flow["issues"] = {k: flow["issues"][k] for k in report["open"]}
    for issue in report["issues"]:
        flow["serial"] += 1
        flow["issues"]["P" + str(flow["serial"])] = issue
    entry["remaining"] = flow["issues"].copy()


def restore_human_issues(conn):
    """2.6.25.0 omitted human checklists. Recover from the bound reply once, never infer a waiver."""
    for root, raw in conn.execute(
            "SELECT root,data FROM review_runs WHERE state NOT IN ('archived','stopped') "
            "AND EXISTS(SELECT 1 FROM json_each(data,'$.history') "
            "WHERE json_extract(value,'$.verdict')='human' AND json_type(value,'$.issues') IS NULL)").fetchall():
        flow = json.loads(raw)
        for entry in flow["history"]:
            if entry.get("verdict") != "human" or "issues" in entry:
                continue
            original = conn.execute("SELECT text,human_origin FROM messages WHERE room_id=? AND msg_id=?",
                                    (flow["room"], entry["messageId"])).fetchone()
            text = original[0] if original else ""
            if original and original[1] == "relay":
                text = text.partition("\n")[2]
            report = parse_report(text, entry["version"], entry["checklist"])
            if not report or report["verdict"] != "human":
                report = dict(verdict="human", closed=[], open=list(entry["checklist"]),
                              issues=["旧版转人工报告原文不可核对，请重新核查交付及问题清单"])
            # Keep any newer issues and never close them using an older report.
            if entry is flow["history"][-1] and flow["issues"] == entry["checklist"]:
                record_report(flow, entry, report)
            else:
                entry.update(report)
                for issue in report["issues"]:
                    flow["serial"] += 1
                    flow["issues"]["P" + str(flow["serial"])] = issue
                entry["remaining"] = flow["issues"].copy()
            entry["recovered"] = True
        if flow["issues"] and flow["state"] in ("paused", "accept", "decision"):
            flow.update(state="paused", next="revision", reason="已恢复旧版转人工问题，继续后先整改")
        flow["revision"] += 1
        conn.execute("UPDATE review_runs SET data=?,state=? WHERE root=?", (dump(flow), flow["state"], root))


def enforce_revision_barriers(conn):
    """Reconcile both unrecorded 25.0 reports and 25.1 recoveries followed by premature reviews."""
    rows = conn.execute("SELECT root,data FROM review_runs WHERE state NOT IN ('archived','stopped') "
                        "AND json_type(data,'$.revisionRequired') IS NULL").fetchall()
    for root, raw in rows:
        flow = json.loads(raw)
        # Only another executor submission after a finding satisfies that finding.
        pending = {}
        for entry in flow["history"]:
            if entry["kind"] == "revision":
                pending.clear()
            if entry.get("verdict") == "human":
                pending.update(entry.get("remaining", {}))
        if not pending:
            continue
        flow["issues"].update(pending)
        flow["revisionRequired"] = True
        flow["next"] = "revision"
        flow["revision"] += 1
        stale = flow["current"] if flow["state"] == "review" else None
        if flow["state"] != "revision":
            flow.update(state="paused", reason="已恢复转人工问题，继续后须由执行人重新交付")
            if stale:
                flow["current"] = flow["history"][-1]["jobId"]
        # Move the run first so the normal job-cancellation trigger won't end the entire flow.
        conn.execute("UPDATE review_runs SET data=?,state=? WHERE root=?", (dump(flow), flow["state"], root))
        if stale:
            now = now_ms()
            conn.execute("UPDATE dispatch_attempts SET status='cancelled',invalidated_at=?,updated_at=?,"
                         "invalidation_reason='revision_required',budget_reserved=0,attempt_token='' "
                         "WHERE job_id=? AND status IN ('claimed','started','sent_unknown')", (now, now, stale))
            conn.execute("UPDATE dispatch_jobs SET status='cancelled',cancel_reason=?,updated_at=? "
                         "WHERE job_id=? AND collaboration_kind='review' AND status IN ('pending','active','sent_unknown')",
                         ("先由执行人整改，旧复审已失效", now, stale))


LEGACY_WARNING = "旧模板来源不明的拍板节点已停用，如需启用请在草稿中重新填写。"
OPTIONS_WARNING = "脱敏后无法区分的拍板节点已停用，请在草稿中重新填写问题和选项。"


def gate_key(gate):
    return gate["question"], tuple(gate["options"])


def validate_template_nodes(template):
    """Cleaning can collapse two options or two questions. Omit only unusable nodes."""
    for step in template["tasks"]:
        usable, seen = [], set()
        for node in step["gates"]:
            q, options = gate_key(node)
            key = node.get("target"), q
            if (key in seen or not 1 <= len(q) <= 300 or not 2 <= len(options) <= 6 or
                    len(set(options)) != len(options) or any(not 1 <= len(x) <= 100 for x in options)):
                step["gateWarning"] = OPTIONS_WARNING
                continue
            seen.add(key)
            usable.append(node)
        step["gates"] = usable
    return template


def migrate_applied_gates(conn):
    from agentchat_gate_migration import migrate
    migrate(conn, LEGACY_WARNING)


class MatrixMixin:
    def review_for(self, jid):
        row = self.conn.execute("SELECT data FROM review_runs WHERE root="
                                "(SELECT root FROM review_jobs WHERE job_id=?)", (jid,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save_review(self, flow, state, reason=""):
        flow.update(state=state, reason=reason, revision=flow["revision"] + 1)
        self.conn.execute("UPDATE review_runs SET state=?,data=? WHERE root=?",
                          (state, dump(flow), flow["root"]))

    def _start_review(self, rid, batch, item, jid, executor, settings):
        people = self._members(rid)
        flow = dict(executorName=people[executor]["name"], auditorName=people.get(settings["auditorId"], {}).get("name", "原审计成员"),
                    root=jid, room=rid, batch=batch, item=item, executor=executor,
                    auditor=settings["auditorId"], maxRounds=settings["maxRounds"],
                    budget=settings["budget"], spent=1, round=0, current=jid, revision=0,
                    state="execution", revisionRequired=False, issues={}, history=[], version="", serial=0, reason="",
                    configs=settings["configs"])
        self.conn.execute("INSERT INTO review_runs VALUES(?,?,?,?,?)",
                          (jid, rid, batch, "execution", dump(flow)))
        self.conn.execute("INSERT INTO review_jobs VALUES(?,?,?,?)", (jid, rid, jid, "[]"))

    def _review_complete(self, f, msg, text):
        jid, rid = f["current"], f["room"]
        entry = dict(jobId=jid, messageId=msg["id"], seq=msg["seq"], round=f["round"], kind=f["state"])
        f["history"].append(entry)
        if f["state"] == "review":
            if f.get("revisionRequired"):
                raise CollaborationError("须由执行人先完成整改交付", 409)
            entry.update(version=f["version"], delivery=f["delivery"], checklist=f["issues"].copy())
            report = parse_report(text, f["version"], f["issues"])
            if not report:
                entry["verdict"] = "unclear"
                f["next"] = "review"
                self._save_review(f, "paused", "结论、版本或逐项复审记录不明确")
                return []
            record_report(f, entry, report)
            pending = [p["id"] for p in f.get("annotations", []) if p.get("drift") and p["id"] in entry["closed"]]
            if pending:
                entry["pendingLocations"] = pending
                entry["closed"] = [k for k in entry["closed"] if k not in pending]
            if report["verdict"] == "human":
                f["revisionRequired"] = bool(f["issues"])
                f["next"] = "revision" if f["issues"] else "review"
                reason = "审计请求人工决定" + ("，继续后先整改" if f["issues"] else "，继续后重新审计")
                if report.get("note"):
                    reason += " · " + report["note"][:200]
                self._save_review(f, "paused", reason)
                return []
            f["next"] = "revision" if f["issues"] else "accept"
        else:
            vid, digest = self.store.artifacts.submit_text_in_tx(rid, f["root"], jid, f["executor"], msg, text)
            entry.update(version=vid, sha256=digest)
            if f["state"] == "revision":
                f["revisionRequired"] = False
            for point in f.get("annotations", []):
                if point["id"] not in f["issues"]:
                    continue
                if point.get("file"):
                    point.update(drift=True, revised=vid, after="")
                    continue
                _, shape, _ = self._content(rid, point["version"])
                fresh, layout, _ = self._content(rid, vid)
                point.update(after=fresh.get(point["key"], ("", ""))[1], revised=vid,
                             drift=shape!=layout or point["key"] not in fresh)
            f.update(version=vid, delivery=msg["id"], next="review")
        return self._advance_review(f)

    def _review_evidence_valid(self, f):
        rid = f["room"]
        return self.valid_job_inputs(rid, f["root"]) and all(
            self.valid_evidence(rid, self.decision_sources(h["jobId"])) for h in f["history"])

    def _advance_review(self, f):
        if f.get("revisionRequired"):
            f["next"] = "revision"
        rid, jid, stage = f["room"], f["current"], f["next"]
        if any(not d["answer"] and not d["target"] for d in self.decisions(jid)):
            self._save_review(f, "decision", "等待本轮拍板")
            return []
        if not self._review_evidence_valid(f):
            self._save_review(f, "paused", "拍板或验收依据已缺失，请终止并重新安排任务")
            return []
        if stage == "accept":
            self._save_review(f, "accept", "审计通过，等待人工验收归档")
            self.store._insert_message_in_tx(rid, "system", "system", "系统",
                f"【待验收】{f['item']} 已通过独立审计，请核对交付版本 {f['version']} 后在待我处理中验收。",
                reply_to=f["delivery"], create_jobs=False)
            return []
        review = stage == "review"
        aid = f["auditor"] if review else f["executor"]
        members = self._members(rid)
        guard = self.store.check_guard(rid, aid)
        reason = ""
        if not review and f["round"] >= f["maxRounds"]:
            reason = "达到最大整改轮次"
        elif f["spent"] >= f["budget"]:
            reason = "派单预算已用完"
        elif not guard["allowed"]:
            reason = guard["reason"]
        elif self.store.is_room_ended(rid) or self.discussing(rid):
            reason = "空间不在执行阶段"
        elif any(members.get(a, {}).get("memberConfigVer") != v for a, v in f["configs"].items()):
            reason = "成员配置已变化，请核对后再继续"
        try:
            self.store.artifacts.file(rid, f["version"])
        except (ArtifactError, OSError):
            reason = "留存版本校验失败"
        if reason:
            self._save_review(f, "paused", reason)
            return []
        root = f["root"]
        original, = self.conn.execute(
            "SELECT trigger_msg_id FROM dispatch_jobs WHERE job_id=?", (root,)).fetchone()
        sources = []
        for mid, title in [(original, "原任务"), (f["delivery"], "交付正文"),
                           (f["history"][-1]["messageId"], "最新回帖")]:
            if any(s["messageId"] == mid for s in sources):
                continue
            row = self.conn.execute("SELECT seq,text FROM messages WHERE room_id=? AND msg_id=?", (rid, mid)).fetchone()
            if not row:
                self._save_review(f, "paused", "原任务或回帖已不可用")
                return []
            sources.append(dict(taskId=title, messageId=mid, seq=row[0], text=row[1]))
        initial = self.dependency_input(root)
        if initial:
            sources.extend(initial["sources"])
        for h in f["history"]:
            sources.extend(d for d in self.decision_sources(h["jobId"]) if d["messageId"])
        if not review:
            f["round"] += 1
        title = "独立审计" if review else "整改重交"
        prompt = (f"【{title}】{f['item']} · 整改第 {f['round']} 轮 · 原任务 {root}\n"
                  f"交付版本 {f['version']}\n待核清单 {dump(f['issues'])}\n")
        if review:
            prompt += ('请按原任务标准独立核对交付正文。只返回 JSON，verdict 可为 pass、return、human。'
                       '每个已有编号必须恰好列入 closed 或 open 一次。新增问题用 issues 字符串数组。'
                       '有遗留或新增问题用 return，需人介入用 human。无问题时示例：\n' +
                       dump(dict(version=f["version"], verdict="pass", closed=list(f["issues"]), open=[], issues=[])))
        else:
            prompt += "请逐项整改后重交完整正文。"
        msg = self.store._insert_message_in_tx(rid, "system", "system", "系统", prompt,
                                               reply_to=f["delivery"], create_jobs=False)
        job = self._enqueue(rid, aid, msg, stage, prompt, requires_body=True)
        self.conn.execute("INSERT INTO review_jobs VALUES(?,?,?,?)", (job, rid, root, dump(sources)))
        f.update(current=job, spent=f["spent"] + 1)
        self._save_review(f, stage)
        return [job]

    def _associated_checks(self, f):
        records = self.conn.execute("""SELECT DISTINCT v.id,a.rel_path
            FROM work_submissions s JOIN work_versions v ON v.id=s.version_id
            JOIN work_artifacts a ON a.id=v.artifact_id JOIN review_jobs j ON j.job_id=s.job_id
            WHERE a.room_id=? AND a.dir_id!='@delivery' AND j.root=? ORDER BY v.id""", (f["room"], f["root"]))
        cache = {}
        return [dict(versionId=vid, name=name, **self.store.artifacts.working_status(f["room"],vid,cache))
                for vid,name in records]

    def _review_action(self, rid, row, body):
        f = self.review_for(body.get("jobId", ""))
        if (not f or f["room"] != rid or f["revision"] != body.get("revision")
                or f["version"] != body.get("version") or f["current"] != body.get("jobId")):
            raise CollaborationError("审计进度已更新，请重新核对", 409)
        decision = body.get("decision")
        if f["state"] not in ("accept", "paused") or decision not in ("accept", "stop", "resume", "return"):
            raise CollaborationError("当前阶段不可执行该操作", 409)
        if decision == "stop":
            self._save_review(f, "stopped", "人工终止，后继任务未放行")
            self.store._insert_message_in_tx(rid, "human", "human", "我", "终止审计：" + f["item"],
                                             reply_to=f["delivery"], create_jobs=False)
            return {"jobIds": []}
        if self.store.global_paused() or self.store.is_room_paused(rid) or self.store.is_room_ended(rid):
            raise CollaborationError("请先恢复空间运行", 423)
        if decision == "accept":
            if not self._review_evidence_valid(f):
                raise CollaborationError("拍板或验收依据已缺失，不能验收", 409)
            if f["state"] != "accept" or f["issues"] or f.get("revisionRequired"):
                raise CollaborationError("须先通过审计", 409)
            try:
                self.store.artifacts.file(rid, f["version"])
            except (ArtifactError, OSError) as exc:
                raise CollaborationError("交付版本不可用", 409) from exc
            checks = self._associated_checks(f)
            if any(c["state"] != "same" for c in checks) and body.get("checks") != checks:
                raise CollaborationError("另行登记的文件已变化或不可读，请刷新并确认只验收交付正文", 409)
            f["fileChecks"] = checks
            for point in f.get("annotations", []):
                if point.get("drift"):
                    key = body.get("locations", {}).get(point["id"])
                    if point.get("file"):
                        candidate = body.get("files", {}).get(point["id"])
                        if not isinstance(candidate,str) or candidate not in self._annotation_versions(f,point) or not any(
                                c["versionId"]==candidate and c["state"]=="same" for c in checks):
                            raise CollaborationError("批注文件须登记新版本、关联本次审计并确认原件一致", 409)
                        point.update(revised=candidate)
                    new = self._content(rid, point["revised"])[0]
                    if not isinstance(key, str) or key not in new or not new[key][1].strip():
                        raise CollaborationError("位置变化，须人工确认新版行号", 409)
                    point.update(relocated=key, after=new[key][1])
                    for entry in f["history"]:
                        if point["id"] in entry.get("pendingLocations", []):
                            entry["pendingLocations"].remove(point["id"])
                            entry.setdefault("manuallyClosed", []).append(point["id"])
            evidence = [f["delivery"], f["history"][-1]["messageId"]]
            if any(not self.conn.execute("SELECT 1 FROM messages WHERE room_id=? AND msg_id=?",
                                         (rid, mid)).fetchone() for mid in evidence):
                raise CollaborationError("交付原文或审计结论不可用", 409)
            text = f"【已验收归档】{f['item']} · {f['version']} · 原任务 {f['root']}"
            if checks:
                text += " · 仅验收交付正文，另行登记文件须单独确认"
            msg = self.store._insert_message_in_tx(rid, "human", "human", "我", text,
                                                   reply_to=f["delivery"], create_jobs=False)
            f.update(acceptance=msg["id"], acceptedSeq=msg["seq"])
            self.conn.execute("INSERT INTO work_decisions VALUES(?,?,?,?,?,?,?,?,?)",
                              ("dec_" + secrets.token_hex(10), rid, f["version"], msg["id"], "我",
                               text, "", now_ms(), text))
            self._save_review(f, "archived", "人工已验收归档")
            data = self._round(f["batch"])
            if data.get("kind")=="redo" and data["root"]==f["item"]:
                seq, content = self.conn.execute("SELECT seq,text FROM messages WHERE msg_id=?", (f["delivery"],)).fetchone()
                data.update(state="review",delivery=f["version"],jobId=f["root"],result=f["delivery"],seq=seq,text=content)
                self._save_round(data)
            return {"jobIds": self._release_ready(rid, f["batch"]), "messageId": msg["id"]}
        if decision == "return":
            note = body.get("note")
            if not isinstance(note, str) or not 0 < len(note.strip()) <= 1000:
                raise CollaborationError("请填写需整改的问题，最多 1000 字")
            annotated = body.get("annotationVersion", f["version"])
            if annotated != f["version"] and not any(c["versionId"]==annotated for c in self._associated_checks(f)):
                raise CollaborationError("请先把登记文件关联到该审计的实际派单", 409)
            notes = self._notes(rid, annotated, body["notes"]) if body.get("notes") else []
            for point in notes or [None]:
                f["serial"] += 1
                key = "P" + str(f["serial"])
                f["issues"][key] = note.strip()
                if point:
                    point.update(id=key, file=annotated!=f["version"])
                    f.setdefault("annotations", []).append(point)
                    f["issues"][key] = dump(point)
            f["next"] = "revision"
            f["revisionRequired"] = True
        elif f["state"] != "paused":
            raise CollaborationError("审计未暂停", 409)
        f["budget"] = limit(body.get("budget", f["budget"]), 50)
        f["maxRounds"] = limit(body.get("maxRounds", f["maxRounds"]), 10)
        if f["spent"] >= f["budget"] or (f["next"] == "revision" and f["round"] >= f["maxRounds"]):
            raise CollaborationError("请先明确增加所需的派单预算或整改轮次", 409)
        members = self._members(rid)
        if not f["configs"].keys() <= members.keys():
            raise CollaborationError("原成员已不可用", 409)
        f["configs"] = {a: members[a]["memberConfigVer"] for a in f["configs"]}
        notice = f"【人工继续】{f['item']} · 最多整改 {f['maxRounds']} 轮 · 预算 {f['budget']} 单"
        if decision == "return":
            notice += "\n" + note.strip()
        self.store._insert_message_in_tx(rid, "human", "human", "我", notice,
                                         reply_to=f["delivery"], create_jobs=False)
        return {"jobIds": self._advance_review(f)}

    def _review_inbox(self):
        rows = self.conn.execute("""
            SELECT r.id,r.name,j.job_id,j.trigger_seq,x.state,json_extract(x.data,'$.item'),
                   json_extract(x.data,'$.reason'),coalesce(nullif(m.display_name,''),a.name,j.agent_id)
              FROM review_runs x JOIN rooms r ON x.room_id=r.id
              JOIN dispatch_jobs j ON j.job_id=json_extract(x.data,'$.current')
              LEFT JOIN room_members m ON m.room_id=r.id AND m.agent_id=j.agent_id
              LEFT JOIN agents a ON a.id=j.agent_id
             WHERE x.state IN ('paused','accept')""")
        return [dict(roomId=rid, roomName=name, jobId=jid, triggerSeq=seq, agentName=agent,
                     title=item + " · " + reason, action="验收归档" if state == "accept" else "处理审计")
                for rid, name, jid, seq, state, item, reason, agent in rows]

    def _approved_inputs(self, by_id):
        # Dependency IDs remain stable. Only an accepted delivery replaces the original reply.
        for key, row in list(by_id.items()):
            flow = self.review_for(row[6]) if row[6] else None
            if not flow:
                continue
            delivery = None
            if flow["state"] == "archived":
                delivery = self.conn.execute("SELECT msg_id,seq,text FROM messages WHERE room_id=? AND msg_id=?",
                                             (flow["room"], flow["delivery"])).fetchone()
            mid, seq, text = delivery or ("", 0, "")
            by_id[key] = (*row[:7], mid, row[8], seq, text)

    def _workflow_sources(self, jid, ident):
        sources = self.decision_sources(jid, ident)
        f = self.review_for(jid)
        if f and f["state"] == "archived":
            for h in f["history"][1:]:
                sources.extend(self.decision_sources(h["jobId"], ident))
            sources.append(dict(taskId="人工验收", acceptanceId=f["acceptance"],
                                messageId=f["acceptance"], seq=f["acceptedSeq"],
                                text="已验收版本 " + f["version"]))
        return sources

    def _workflow_plan(self, rid, batch):
        data = self.conn.execute("SELECT plan FROM workflow_plans WHERE batch_id=? AND room_id=?",
                                 (batch, rid)).fetchone()
        if data:
            return json.loads(data[0])
        # Older signed builds keep their most recent confirmed draft in room_collaboration.
        row = self._row(rid)
        latest = self.conn.execute("SELECT batch_id FROM collaboration_assignments "
                                   "WHERE room_id=? ORDER BY rowid DESC LIMIT 1", (rid,)).fetchone()
        if row and row[0] == "assigned" and latest == (batch,):
            return {**json.loads(row[7]), "lead": row[1]}
        return {}

    def _gates(self, jid):
        row = self.conn.execute("SELECT nodes FROM collaboration_assignments WHERE job_id=?", (jid,)).fetchone()
        return json.loads(row[0]) if row else []

    @staticmethod
    def _read_template(raw):
        # Older blueprints mixed temporary questions with presets without storing provenance.
        template = json.loads(raw)
        if template.get("gatePolicy") != "planned":
            template["legacyGatesDisabled"] = any(step["gates"] for step in template["tasks"])
            for step in template["tasks"]:
                if step["gates"]:
                    step["gateWarning"] = LEGACY_WARNING
                step["gates"] = []
        return validate_template_nodes(template)

    def templates(self, rid):
        with self.store.lock:
            templates = [dict(id=i, name=n, **self._read_template(s)) for i, n, s in self.conn.execute(
                "SELECT id,name,blueprint FROM workflow_templates ORDER BY rowid DESC")]
            batches = [b for b, in self.conn.execute(
                "SELECT batch_id FROM collaboration_assignments WHERE room_id=? GROUP BY batch_id "
                "ORDER BY max(rowid) DESC", (rid,))]
            return dict(templates=templates, batches=batches)

    def _save_template(self, rid, row, body):
        batch = body.get("batchId")
        plan = self._workflow_plan(rid, batch)
        if not plan.get("tasks"):
            raise CollaborationError("没有对应的已确认分工", 409)
        jobs = dict(self.conn.execute(
            "SELECT a.item_id,a.job_id FROM collaboration_assignments a JOIN dispatch_jobs j ON j.job_id=a.job_id "
            "LEFT JOIN review_runs r ON r.root=a.job_id WHERE a.batch_id=? AND a.room_id=? "
            "AND j.status='completed' AND coalesce(r.state,'archived')='archived' "
            "AND NOT EXISTS(SELECT 1 FROM task_decisions d WHERE d.job_id=a.job_id AND d.answer='')", (batch, rid)))
        tasks = plan["tasks"]
        if self._round(batch).get("state") in ("review", "running", "paused", "sealed"):
            raise CollaborationError("请先完成补证或复审", 409)
        if set(jobs) != {t["id"] for t in tasks}:
            raise CollaborationError("请先完成全部任务、拍板及验收", 409)
        team = plan.get("team") or list(self._members(rid).values())
        slots = {m["id"]: i for i, m in enumerate(team)}
        indices = {t["id"]: i for i, t in enumerate(tasks)}
        if plan["lead"] not in slots or any(t["agentId"] not in slots or
                t.get("auditorId", plan["lead"]) not in slots for t in tasks):
            raise CollaborationError("原分工成员不完整", 409)
        # Keep only reusable fields. No input, chat, files, answers, command line or access metadata.
        private = [t["inputs"] for t in tasks if t.get("inputs")]
        private.extend(plan[k] for k in ("goal", "scope") if plan.get(k))
        for text, origin in self.conn.execute(
                "SELECT text,human_origin FROM messages WHERE room_id=? AND author_type!='system'", (rid,)):
            if origin == "relay":
                text = text.partition("\n")[2]
            if text:
                private.append(text)
                private.extend(x.strip() for x in text.splitlines() if len(x.strip()) >= 6)
        private += [v for pair in self.conn.execute(
            "SELECT room_token,conv_title FROM room_members WHERE room_id=?", (rid,)) for v in pair if v]
        from agentchat_auth import reveal
        private.extend(reveal(self.conn,t[0]) for t in self.conn.execute(
            "SELECT room_token FROM room_members WHERE room_id=? AND room_token<>''",(rid,)))
        for material in [plan.get("goal", ""), plan.get("scope", ""), *(t["inputs"] for t in tasks)]:
            private.extend(s.strip() for s in material.splitlines() if len(s.strip()) >= 4)
            private.extend(re.findall(r"(?<![0-9])[0-9]{4,}(?:\.[0-9]+)?(?![0-9])", material))
        private = sorted(set(private), key=len, reverse=True)
        task_ids = re.compile(r"(?<![a-zA-Z0-9_])(?:" +
                              "|".join(re.escape(t["id"]) for t in tasks) + r")(?![a-zA-Z0-9_])")

        def clean(value):
            if not value:
                return ""
            for s in private:
                if s in value and (len(s) >= 4 or s == value):
                    value = value.replace(s, "〔新材料〕")
            value = task_ids.sub("〔任务〕", value)
            return re.sub(r"(?i)(?:(?:rtok_|atok_|job_|batch_|room_|agt_|sk-|ghp_|msg_|av_)[\w.-]+"
                          r"|(?:bearer\s+|(?:token|password|api[_-]?key|secret|密钥|密码)[\"']?\s*[:=：]\s*)\S+"
                          r"|[a-z]:[\\/]\S+|https?://\S+|[a-f0-9]{32,})", "〔新材料〕", value)
        name = clean(str(body.get("name", "")).strip()[:80])
        if not name:
            raise CollaborationError("请填写模板名")
        blueprint = dict(gatePolicy="planned", team=[dict(
            {k: clean(m.get(k)) for k in ("role", "name", "model", "clientType")},
            listenMode=m["listenMode"], pushHandoff=m["pushHandoff"]) for m in team],
            lead=slots[plan["lead"]], acceptance=clean(plan.get("acceptance")), tasks=[])
        excluded = set(self.conn.execute(
            "SELECT task_index,node_index FROM workflow_gate_exclusions WHERE batch_id=?", (batch,)))
        for index, t in enumerate(tasks):
            step = dict(member=slots[t["agentId"]], prompt=clean(t["prompt"]), deliverable=clean(t["deliverable"]),
                        depends=[indices[x] for x in t["dependsOn"]], gates=[])
            if t.get("auditorId"):
                step.update(auditor=slots[t["auditorId"]], maxRounds=t["maxRounds"], budget=t["budget"])
            if t.get("gateWarning"):
                step["gateWarning"] = t["gateWarning"]
            for position, gate in enumerate(t.get("nodes", [])):
                if (index, position) in excluded or ("reusableNodes" in t and gate not in t["reusableNodes"]):
                    step["gateWarning"] = LEGACY_WARNING
                    continue
                step["gates"].append(dict(question=clean(gate["question"]), options=list(map(clean, gate["options"])),
                                          target=indices.get(gate["target"])))
            blueprint["tasks"].append(step)
        validate_template_nodes(blueprint)
        key = "tpl_" + secrets.token_hex(8)
        self.conn.execute("INSERT INTO workflow_templates VALUES(?,?,?)", (key, name, dump(blueprint)))
        return {"templateId": key}

    def _apply_template(self, rid, row, body):
        if row[0] != "setup" or self.conn.execute(
                "SELECT 1 FROM dispatch_jobs WHERE room_id=? LIMIT 1", (rid,)).fetchone():
            raise CollaborationError("请在未派单的新空间套用模板", 409)
        data = self.conn.execute("SELECT blueprint FROM workflow_templates WHERE id=?",
                                 (body.get("templateId"),)).fetchone()
        if not data:
            raise CollaborationError("找不到模板", 404)
        template = self._read_template(data[0])
        members, ids = self._members(rid), body.get("members")
        if (not isinstance(ids, list) or len(ids) != len(template["team"]) or
                not all(isinstance(x, str) and x in members for x in ids) or len(set(ids)) != len(ids)):
            raise CollaborationError("请逐一核对新空间的成员与接入方式")
        material = body.get("material")
        if not isinstance(material, str) or not 0 < len(material.strip()) <= 4000:
            raise CollaborationError("请填写本次项目材料，最多 4000 字")
        keys = ["t" + secrets.token_hex(3) for _ in template["tasks"]]
        draft = dict(goal=material, scope="", acceptance=template["acceptance"], tasks=[])
        for index, step in enumerate(template["tasks"]):
            gates = [("@" + keys[g["target"]] + " " if g["target"] is not None else "") +
                     "｜".join([g["question"], *g["options"]]) for g in step["gates"]]
            task = dict(id=keys[index], agentId=ids[step["member"]], prompt=step["prompt"],
                        deliverable=step["deliverable"], dependsOn=[keys[i] for i in step["depends"]],
                        gates="\n".join(gates))
            if "auditor" in step:
                task.update(auditorId=ids[step["auditor"]], maxRounds=step["maxRounds"], budget=step["budget"])
            draft["tasks"].append(task)
        draft = self._validate_plan(draft, members)
        for t, step in zip(draft["tasks"], template["tasks"]):
            if step.get("gateWarning"):
                t["gateWarning"] = step["gateWarning"]
        self.conn.execute("UPDATE room_collaboration SET phase='discussion',lead_id=?,epoch=epoch+1,first_seq=? "
                          "WHERE room_id=?", (ids[template["lead"]], self.store.max_seq(rid) + 1, rid))
        self._store_plan(rid, draft, members)
        return {"revision": row[4] + 1, "draft": draft}

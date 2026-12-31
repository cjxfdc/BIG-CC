"""User-authored space cards, explicit text handoffs and job result reading state.

No CLI, agent, template export or ambient chat history receives a saved draft.
Only the ordinary human message path can consume one. The return index stores
identifiers, never another copy of an answer. All *_in_tx calls use the
caller's transaction and must not commit.
"""
import hashlib
import json
import re
import secrets
import time

PAGE = 24
CARD_LIMIT = 32
_REQUEST = re.compile(r"[-A-Za-z0-9_]{12,100}")
_VERSION = re.compile(r"[a-f0-9]{32}")
_ATTACHMENT = re.compile(r"\[已上传文件[：:]|file:/{1,3}|/api/(?:human/)?attachment|(?:^|\s)[A-Za-z]:[\\/]|(?:^|\s)\\\\", re.I)


class ComposeError(ValueError):
    def __init__(self, message, status=400, code="bad_input"):
        super().__init__(message)
        self.status, self.code = status, code


def _stale(message="内容已在另一端变更，请刷新核对。当前文字仍保留。"):
    raise ComposeError(message, 409, "compose_conflict")


def _now():
    return time.time_ns() // 1000000


def schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS compose_notes(
        room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE, note TEXT NOT NULL,
        version TEXT NOT NULL, label TEXT NOT NULL, body TEXT NOT NULL,
        source TEXT NOT NULL, updated INTEGER NOT NULL, round_id INTEGER NOT NULL,
        PRIMARY KEY(room_id,note));
    CREATE TABLE IF NOT EXISTS compose_receipts(
        room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE, actor TEXT NOT NULL,
        operation TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(room_id,actor,operation));
    CREATE TABLE IF NOT EXISTS result_reads(
        position INTEGER PRIMARY KEY,
        room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
        msg_id TEXT UNIQUE REFERENCES messages(msg_id) ON DELETE CASCADE,
        job_id TEXT REFERENCES dispatch_jobs(job_id) ON DELETE CASCADE,
        seen INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1);
    CREATE INDEX IF NOT EXISTS result_reads_unseen ON result_reads(room_id,position) WHERE seen=0;
    CREATE INDEX IF NOT EXISTS result_reads_room ON result_reads(room_id,position);
    CREATE INDEX IF NOT EXISTS result_reads_job ON result_reads(job_id);
    CREATE INDEX IF NOT EXISTS compose_authored ON messages(room_id,seq DESC)
        WHERE author_type='human' AND human_origin='authored' AND simulated=0;
    """)
    # Prior versions had no read receipts. Keep those entries in 'all'
    # without inventing unread badges or pretending the user has read them.
    if not c.execute("SELECT 1 FROM meta WHERE key='result_reads_34'").fetchone():
        c.execute("""INSERT OR IGNORE INTO result_reads(position,room_id,msg_id,job_id,seen)
            SELECT m.id,m.room_id,m.msg_id,j.job_id,2 FROM dispatch_jobs j
            JOIN messages m ON m.room_id=j.room_id AND m.msg_id=j.result_msg_id
            WHERE j.status='completed' AND m.simulated=0
            AND (m.author_type='agent' OR m.human_origin='relay')""")
        c.execute("INSERT INTO meta(key,value) VALUES('result_reads_34','1')")
    for name, event in (("new", "INSERT"), ("done", "UPDATE OF status,result_msg_id")):
        c.executescript(f"""CREATE TRIGGER IF NOT EXISTS result_reads_{name} AFTER {event} ON dispatch_jobs
            WHEN NEW.status='completed' AND COALESCE(NEW.result_msg_id,'')<>''
            BEGIN
              INSERT INTO result_reads(position,room_id,msg_id,job_id,seen)
              SELECT id,room_id,msg_id,NEW.job_id,0 FROM messages
              WHERE room_id=NEW.room_id AND msg_id=NEW.result_msg_id AND simulated=0
                AND (author_type='agent' OR human_origin='relay')
              ON CONFLICT DO NOTHING;
            END;""")
    c.executescript("""CREATE TRIGGER IF NOT EXISTS result_reads_invalid
        AFTER UPDATE OF status,result_msg_id ON dispatch_jobs
        WHEN OLD.status='completed' AND COALESCE(OLD.result_msg_id,'')<>''
          AND (NEW.status<>'completed' OR COALESCE(NEW.result_msg_id,'')<>OLD.result_msg_id)
        BEGIN
          DELETE FROM result_reads WHERE job_id=OLD.job_id AND msg_id=OLD.result_msg_id;
        END;""")


def badges(store):
    with store.lock:
        c = store.conn
        return (dict(c.execute("SELECT room_id,COUNT(*) FROM result_reads WHERE seen=0 GROUP BY room_id")),
                {rid for rid, in c.execute("SELECT room_id FROM compose_notes WHERE note='draft'")})


def _field(value, limit, name):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ComposeError(f"{name}不能为空，最多 {limit} 字")
    try:
        value.encode("utf8")
    except UnicodeError:
        raise ComposeError(f"{name}包含无效字符") from None
    return value.strip()


def _room(store, rid):
    if not isinstance(rid, str) or not rid:
        raise ComposeError("请先选择空间")
    room = store.room(rid)
    if not room or room["archived"]:
        raise ComposeError("空间已归档或不存在", 404, "no_room")
    return room


def read(store, rid):
    with store.lock:
        _room(store, rid)
        c = store.conn
        items = [dict(zip(("id", "version", "title", "text", "source", "ts", "round"), row))
                 for row in c.execute(
                     "SELECT note,version,label,body,source,updated,round_id FROM compose_notes "
                     "WHERE room_id=? ORDER BY updated DESC,note", (rid,))]
        # Actual authored prompts only. Never offer relayed answers, decisions,
        # generated bot text or old file paths as fresh instructions.
        recent = []
        for mid, seq, ts, body in c.execute(
                "SELECT msg_id,seq,ts,substr(text,1,4001) FROM messages WHERE room_id=? "
                "AND author_type='human' AND human_origin='authored' AND simulated=0 "
                "ORDER BY seq DESC LIMIT 36", (rid,)):
            if not body or len(body) > 4000 or _ATTACHMENT.search(body):
                continue
            if any(x["text"] == body for x in recent):
                continue
            recent.append(dict(id=mid, seq=seq, ts=ts, text=body))
            if len(recent) == 12:
                break
        return dict(roomId=rid, cards=[i for i in items if i["id"] != "draft"], recent=recent,
                    draft=next((i for i in items if i["id"] == "draft"), None),
                    round=store.dispatch.room_round_info(rid)["roundId"])


def preview(store, rid, payload, *, mobile=False):
    """Read-only forecast for the currently edited text. Never enqueue or modify a note."""
    from agentchat_core import HUMAN_ID, parse_mentions_detailed
    with store.lock:
        _room(store, rid)
        text = _field(payload.get("text"), 20000, "发言")
        members = store.members(rid)
        parsed = parse_mentions_detailed(text, members)
        recipients = store.dispatch.authored_targets_in_tx(rid, parsed)
        effects = store.dispatch.preview_message_effects_in_tx(rid, "human", HUMAN_ID, recipients)
        choices = {m["id"]: m for m in members}
        direct = {m["agentId"]: m for m in parsed["matched"]}
        targets = set(effects["targets"])
        from agentchat_provider import holds
        held={h["agentId"]:h for h in holds(store.conn,rid,int(time.time()*1000))}
        rows, missed, warnings = [], [], []
        turn = store.dispatch.room_round_info(rid)["roundId"]
        stage = store.collaboration.discussing(rid)
        if effects["reason"] == "paused":
            warnings.append("空间或全局已暂停。请先恢复再发。" if mobile or payload.get("handoffVersion")
                            else "已暂停。电脑普通发言只保存消息，恢复后不会自动补派。")
        if effects["reason"] == "closed":
            warnings.append("本轮已收尾。重开后请重新检查派单。" if mobile or payload.get("handoffVersion")
                            else "本轮已收尾。电脑普通发言可能会重开一轮，建议先重开再检查。")
        if payload.get("handoffVersion"):
            version = _version(payload["handoffVersion"])
            if not store.conn.execute(
                    "SELECT 1 FROM compose_notes WHERE room_id=? AND note='draft' AND version=? AND round_id=?",
                    (rid, version, turn)).fetchone():
                warnings.append("接力草稿已变更或跨轮。本机文字仍在，请先核对共享稿。")
        lead = "" if direct or parsed["unmatched"] else store.dispatch.default_lead_in_tx(rid)
        if not direct and not parsed["unmatched"]:
            if lead not in choices and not targets:
                warnings.append("未指定唯一可用的牵头人。请先指定牵头或直接 @ 成员。")
            elif lead and lead not in recipients:
                warnings.append("牵头人已暂停，本条不会自动派给牵头人。")
        labels = {"all": "点名全体", "role": "按角色点名", "unique_alias": "唯一简称",
                  "index": "按序号点名", "exact_name": "完整姓名"}
        for aid, m in choices.items():
            match = direct.get(aid)
            reason = (labels.get(match["matchType"], "点名") if match else
                      (("讨论默认牵头" if stage else "未点名，牵头人接单") if aid == lead else "监听全部发言"))
            mode = m.get("drainingToMode") or m["listenMode"]
            if aid in targets:
                guard = store.check_guard(rid, aid)
                hold=held.get(aid)
                waits=[] if guard["allowed"] else [guard["reason"]]
                if hold:
                    waits.append(hold["title"]+"。"+("冷却结束后继续排队" if hold["until"] else "处理后请在电脑端恢复队列"))
                rows.append(dict(id=aid, name=m["name"], mode=mode, reason=reason,
                                 onHold=bool(hold),waits="。".join(waits)))
            elif (match or (aid == lead and aid in recipients)) and mode == "unconfirmed":
                missed.append(dict(name=m["name"], reason="尚未确认接入，请在电脑上配置监听"))
        issues = []
        for part in parsed["unmatched"][:24]:
            token = part["token"]
            options = []
            if text.count(token) == 1 and len(token) <= 180:
                for cand in part["candidates"][:8]:
                    name = cand.get("name", "").strip()
                    if not name:
                        continue
                    suffix = ""
                    if part["reasonCode"] == "tight_chinese_boundary":
                        prefix = next((p for p in (name, cand.get("role", ""))
                                       if p and token[1:].lower().startswith(p.lower())), "")
                        if not prefix:
                            continue
                        suffix = token[1+len(prefix):]
                    replacement = "@" + name + " " + suffix
                    options.append(dict(name=name, replacement=replacement))
            issues.append(dict(token=token[:180], reason=part["reason"], options=options))
        # The comparison covers the text, stage, effective recipients, modes,
        # member configurations and mapped directories. It is a freshness check, never authorization.
        dirs = store.dirs(rid)
        dir_sig = [(d["id"], d.get("path", "")) for d in dirs]
        routing = [
            (t["id"], t["name"], t["mode"], choices[t["id"]]["memberConfigVer"],
             bool(choices[t["id"]].get("cliAllowEdit")), bool(choices[t["id"]].get("cliAllowExec")))
            for t in rows
        ]
        solo = []
        broadcast = re.match(r"^[@＠](?:all|全体|所有人)(?=[\s，,。:：、!?！？]|$)", text, re.I)
        # Only suggest changing a single leading broadcast. Never rewrite an embedded
        # quote, a mixed instruction, a discussion, or another automatic listener.
        if (broadcast and len(rows) > 1 and not (stage or warnings or issues or missed)
                and not re.search(r"[@＠]", text[broadcast.end():])
                and all(m["matchType"] == "all" for m in direct.values())):
            listeners = set(store.dispatch.preview_message_effects_in_tx(
                rid, "human", HUMAN_ID, [])["targets"])
            owner = store.dispatch.default_lead_in_tx(rid)
            for target in rows:
                if target["waits"] or listeners - {target["id"]}:
                    continue
                name = target["name"]
                if not name or re.search(r"[@＠\r\n]",name):
                    continue
                if len(text) - broadcast.end() + len(name) + 1 > 20000:
                    continue
                solo.append(dict(id=target["id"],name=name,lead=target["id"]==owner))
            solo.sort(key=lambda t: not t["lead"])
        held_targets=[(t["id"],held[t["id"]]["attemptId"]) for t in rows if t["onHold"]]
        stamp = _fingerprint([rid, turn, stage, text, routing, missed, parsed["unmatched"], dir_sig, held_targets])

        # 37-05: First-order confirmation summary (least privilege by default, explicit manual steps & file destination).
        from agentchat_config import WORKSPACE_OUTPUT_DIRS
        materials = []
        for m_att in re.finditer(r"\[已上传文件[：:]\s*([^\]]+)\]", text):
            materials.append(m_att.group(1).strip())
        if not materials and _ATTACHMENT.search(text):
            materials.append("正文包含文件或附件引用")
        editable_members = [choices[t["id"]]["name"] for t in rows if choices[t["id"]].get("cliAllowEdit")]
        exec_members = [choices[t["id"]]["name"] for t in rows if choices[t["id"]].get("cliAllowExec")]
        external_targets = [
            f"{t['name']}（{'外部窗口代传' if t['mode']=='window_push' else '本机托管CLI' if t['mode']=='headless_cli' else '外部长轮询'}）"
            for t in rows
        ]
        manual_steps = []
        if any(t["mode"] == "window_push" for t in rows):
            manual_steps.append("存在外部窗口代传成员：发送后需复制提示词到对应窗口，再回到本任务点「补交正文」回传结果。")
            manual_steps.append("注意：只有【待拍板】问题的代传不算正式交稿，须补交完整正文后才可结单或放行下游。")
        if any(t["mode"] == "long_poll" for t in rows):
            manual_steps.append("若外部轮询成员未在线，请在对应客户端启动监听或查看群内任务卡提醒。")
        if dirs:
            d_label = (dirs[0].get("label") or "").strip()
            if not d_label or "/" in d_label or "\\" in d_label or ":" in d_label:
                d_label = "主目录"
            out_dest = f"{d_label} / {WORKSPACE_OUTPUT_DIRS['deliverables']}"
        else:
            out_dest = "仅群内正文留存（尚未绑定工作目录，不写入本机磁盘）"
        safe_dirs = []
        for idx_d, d in enumerate(dirs):
            lbl = (d.get("label") or "").strip()
            if not lbl or "/" in lbl or "\\" in lbl or ":" in lbl:
                lbl = "主目录" if idx_d == 0 else f"目录 {idx_d + 1}"
            safe_dirs.append({"id": d["id"], "label": lbl})
        first_order_confirm = {
            "recipients": [dict(id=t["id"], name=t["name"], mode=t["mode"], reason=t["reason"]) for t in rows],
            "materials": materials,
            "externalNotice": (
                "本次将发给外部处理对象：" + "、".join(external_targets)
                if external_targets else "本次仅保存为群聊记录，不会调用外部客户端。"
            ),
            "permissions": {
                "defaultReadOnly": not editable_members and not exec_members,
                "canEditFiles": bool(editable_members),
                "editableMembers": editable_members,
                "execMembers": exec_members,
                "label": (
                    "仅读取/回复（默认最少权限，不改写工作目录）"
                    if not editable_members and not exec_members
                    else f"允许改写目录：{ '、'.join(editable_members) }" + (f"；允许执行：{ '、'.join(exec_members) }" if exec_members else "")
                ),
            },
            "manualSteps": manual_steps,
            "outputDestination": out_dest,
            "directories": safe_dirs,
            "routeStamp": stamp,
        }
        return dict(roomId=rid, round=turn, discussion=stage, targets=rows, missed=missed, singleOptions=solo,
                    issues=issues, issueCount=len(parsed["unmatched"]), warnings=warnings,
                    routeStamp=stamp, firstOrderConfirm=first_order_confirm)


def check_evidence(store, rid, refs, parsed, members):
    """Run under the send lock, after duplicate detection and before side effects.

    Only managed CLI workers can guarantee inclusion. A second check in the
    worker catches withdrawals between submission and execution.
    """
    if not refs:
        return
    placeholders = ",".join("?" for _ in refs)
    records = store.conn.execute(
        f"SELECT seq,msg_id FROM messages WHERE room_id=? AND seq IN ({placeholders}) "
        "AND author_type IN ('human','agent')", [rid, *(ref["seq"] for ref in refs)])
    seen = dict(records)
    missing = [ref for ref in refs if seen.get(ref["seq"]) != ref["id"]]
    if missing:
        numbers = "、".join("#%s" % x["seq"] for x in missing[:5])
        raise ComposeError("本次依据 %s 已失效，请移除或重新选择。" % numbers, 409, "stale_evidence")
    recipients = store.dispatch.authored_targets_in_tx(rid, parsed)
    targets = store.dispatch.preview_message_effects_in_tx(
        rid, "human", "human", recipients)["targets"]
    modes = {m["id"]: m.get("drainingToMode") or m["listenMode"] for m in members}
    if not targets or any(modes.get(aid) != "headless_cli" for aid in targets):
        raise ComposeError("本次依据仅供托管命令行成员使用。请检查接收人及暂停状态，或移除依据后发送。",
                           409, "unsupported_evidence")


def check_submission(store, rid, payload, parsed, members):
    """On supported clients, leave an ambiguous @ or unconfirmed lead in the composer before any side effect."""
    if not payload.get("checkMentions"):
        return
    stamp = payload.get("routeStamp")
    if stamp:
        if stamp == preview(store, rid, payload)["routeStamp"]:
            return
        raise ComposeError("派单对象或配置已变化，请重新确认。", 409, "review_mentions")
    targets = store.dispatch.authored_targets_in_tx(rid, parsed)
    from agentchat_provider import holds
    with store.lock:
        held = holds(store.conn,rid,int(time.time()*1000))
    if held and any(t["onHold"] for t in preview(store,rid,payload)["targets"]):
        raise ComposeError("接入暂缓，发送后将排队。请先确认派单对象。",409,"review_mentions")
    if parsed["unmatched"] or any(m["id"] in targets and m["listenMode"] == "unconfirmed"
                                  for m in members):
        raise ComposeError("有点名未识别或成员未接入，请先确认派单对象。", 409, "review_mentions")


def _request(value):
    if not isinstance(value, str) or not _REQUEST.fullmatch(value):
        raise ComposeError("操作编号无效")
    return value


def _fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def message_request_id(value):
    if value is None:
        return ""
    if not isinstance(value,str) or len(value.strip())>120 or "\0" in value:
        raise ComposeError("发送编号无效，最多 120 字",400,"bad_request_id")
    return value.strip()


def request_digest(text,reply_to,simulated,settings,hop,thought,handoff):
    # Transport hints (preview, routing stamp) may change, but the authored
    # payload, quoted message, mode and requested model settings must agree.
    return _fingerprint([text,reply_to or "",bool(simulated),settings or {},hop,thought or "",handoff])


def _receipt(c, rid, actor, op, fingerprint):
    old = c.execute("SELECT fingerprint,result FROM compose_receipts "
                    "WHERE room_id=? AND actor=? AND operation=?", (rid, actor, op)).fetchone()
    if old:
        if old[0] != fingerprint:
            _stale("同一操作编号已用于其他内容，请刷新后再试")
        return json.loads(old[1])


def _remember(c, rid, actor, op, fingerprint, result):
    c.execute("INSERT INTO compose_receipts VALUES(?,?,?,?,?)",
              (rid, actor, op, fingerprint, json.dumps(result)))
    return result


def _version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ComposeError("缺少有效版本，请重新打开")
    return value


def change_in_tx(store, rid, data, actor):
    _room(store, rid)
    c = store.conn
    op = _request(data.get("operationId"))
    fp = _fingerprint(data)
    previous = _receipt(c, rid, actor, op, fp)
    if previous:
        return {**previous, "replayed": True}
    action = data.get("action")
    if action == "mark":
        items = data.get("items")
        if (not isinstance(items, list) or not 1 <= len(items) <= PAGE
                or type(data.get("seen")) is not bool):
            raise ComposeError("请选择本页的交付")
        for entry in items:
            if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                    or not re.fullmatch(r"msg_[a-zA-Z0-9_-]{1,100}", entry["id"])
                    or type(entry.get("revision")) is not int or not 0 < entry["revision"] < 2**53):
                raise ComposeError("无效的交付记录")
            if not c.execute("UPDATE result_reads SET seen=?,revision=revision+1 "
                             "WHERE room_id=? AND msg_id=? AND revision=?",
                             (int(data["seen"]), rid, entry["id"], entry["revision"])).rowcount:
                _stale("页面中的交付已变更，请刷新后再标记")
        return _remember(c, rid, actor, op, fp, {"marked": len(items)})
    if action not in ("saveDraft", "deleteDraft", "saveCard", "deleteCard"):
        raise ComposeError("未知操作")
    draft = action.endswith("Draft")
    note = "draft" if draft else data.get("id", "")
    if not draft and (not isinstance(note, str) or (note and not re.fullmatch(r"card_[a-f0-9]{24}", note))):
        raise ComposeError("指令编号无效")
    prior = c.execute("SELECT version FROM compose_notes WHERE room_id=? AND note=?", (rid, note)).fetchone()
    version = data.get("version", "")
    if version != (prior[0] if prior else "") or (not draft and note and not prior):
        _stale()
    if action.startswith("delete"):
        if not prior:
            _stale()
        c.execute("DELETE FROM compose_notes WHERE room_id=? AND note=?", (rid, note))
        return _remember(c, rid, actor, op, fp, {"removed": note})
    if not note:
        count = c.execute("SELECT COUNT(*) FROM compose_notes WHERE room_id=? AND note<>'draft'", (rid,)).fetchone()[0]
        if count >= CARD_LIMIT:
            raise ComposeError(f"每个空间最多 {CARD_LIMIT} 条指令，请先清理不用的指令", 409)
        note = "card_" + secrets.token_hex(12)
    title = "接力草稿" if draft else _field(data.get("title"), 32, "名称")
    body = _field(data.get("text"), 20000 if draft else 4000, "正文")
    if _ATTACHMENT.search(body):
        raise ComposeError("仅接力文字，请移除本机路径和附件链接，再在接手端重新选择附件")
    version = secrets.token_hex(16)
    round_id = store.dispatch.room_round_info(rid)["roundId"]
    if not draft and c.execute(
            "SELECT 1 FROM compose_notes WHERE room_id=? AND note NOT IN ('draft',?) "
            "AND (label=? OR body=?)", (rid, note, title, body)).fetchone():
        raise ComposeError("本空间已有同名或相同内容的指令，请直接选用或编辑", 409)
    c.execute("""INSERT INTO compose_notes VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(room_id,note) DO UPDATE SET version=excluded.version,label=excluded.label,
        body=excluded.body,source=excluded.source,updated=excluded.updated,round_id=excluded.round_id""",
              (rid, note, version, title, body, "电脑" if actor == "desktop" else "手机", _now(), round_id))
    return _remember(c, rid, actor, op, fp, {"id": note, "version": version, "round": round_id})


def consume_in_tx(store, rid, version):
    """A single compare-and-delete is rolled back with the message and jobs on any failure."""
    rm = _room(store, rid)
    state = store.dispatch.room_round_info(rid)
    if rm["paused"] or store.global_paused() or rm["status"] == "ended" or state["finalDeliverySeq"]:
        _stale("空间已暂停或已收尾，请先恢复或重开，再核对接力草稿")
    if not store.conn.execute(
            "DELETE FROM compose_notes WHERE room_id=? AND note='draft' AND version=? AND round_id=?",
            (rid, _version(version), state["roundId"])).rowcount:
        _stale("这份接力草稿已被发送、修改、删除或跨轮，未再次发送。请先核对本空间。")


def begin_desktop_in_tx(store, rid, request, payload):
    _room(store, rid)
    op = _request(request)
    fp = _fingerprint(payload)
    old = _receipt(store.conn, rid, "desktop-send", op, fp)
    match = store.conn.execute("SELECT msg_id FROM message_requests WHERE room_id=? AND author_id='human' "
                               "AND client_request_id=?", (rid, op)).fetchone()
    if old:
        if not match or old["id"] != match[0] or not store.conn.execute(
                "SELECT 1 FROM messages WHERE room_id=? AND msg_id=?", (rid, match[0])).fetchone():
            _stale("原消息已撤回，不会重复派单")
        return True
    if match:
        _stale("同一发言编号已用于其他消息")
    consume_in_tx(store, rid, payload["handoffVersion"])
    return False


def finish_desktop_in_tx(store, rid, request, payload, message_id):
    _remember(store.conn, rid, "desktop-send", request, _fingerprint(payload), {"id": message_id})


def returns(store, spaces, before="", only_new=False, room=""):
    """Filter by current room grants before applying the page limit or returning a cursor."""
    with store.lock:
        c = store.conn
        if room:
            if room not in spaces:
                raise ComposeError("空间不可见", 403, "no_access")
            spaces = {room: spaces[room]}
        if not spaces:
            return {"items": [], "next": ""}
        cursor = 2**63 - 1
        if before:
            if not isinstance(before, str) or len(before) > 120:
                raise ComposeError("翻页位置无效")
            row = c.execute("SELECT position,room_id FROM result_reads WHERE msg_id=?", (before,)).fetchone()
            if not row or row[1] not in spaces:
                _stale("交付列表已更新，请从第一页重新查看")
            cursor = row[0]
        condition = "AND x.seen=0" if only_new else ""
        rows = c.execute(f"""
            SELECT x.room_id,x.msg_id,x.job_id,x.seen,x.revision,m.seq,m.ts,m.author_name,
                m.human_origin,substr(m.text,1,181),j.mode,j.round_id,a.name
            FROM result_reads x JOIN messages m ON m.msg_id=x.msg_id AND m.room_id=x.room_id
            JOIN dispatch_jobs j ON j.job_id=x.job_id AND j.room_id=x.room_id
            LEFT JOIN agents a ON a.id=j.agent_id
            WHERE x.position<? AND x.room_id IN (SELECT value FROM json_each(?))
                AND j.status='completed' AND j.result_msg_id=x.msg_id {condition}
            ORDER BY x.position DESC LIMIT ?""", (cursor, json.dumps(list(spaces)), PAGE + 1)).fetchall()
        items = []
        for rid, mid, jid, seen, rev, seq, ts, author, origin, body, mode, turn, name in rows[:PAGE]:
            room_name, writable = spaces[rid]
            items.append(dict(roomId=rid, roomName=room_name, id=mid, jobId=jid,
                              seen=bool(seen), historical=seen == 2, revision=rev,
                              seq=seq, ts=ts, author=(name or "成员") if origin == "relay" else author,
                              relay=origin == "relay", mode=mode, round=turn,
                              preview=(body or "")[:180], clipped=len(body or "") > 180, canMark=writable))
        return {"items": items, "next": items[-1]["id"] if len(rows) > PAGE else ""}

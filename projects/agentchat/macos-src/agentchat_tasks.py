"""Room-scoped dynamic to-dos shared by desktop and mobile.

The caller owns the transaction, including transport receipts and any mobile
quota. A named task must not implicitly expand to listeners or the whole room.
"""
import agentchat_compose as compose
import agentchat_delivery as delivery
from agentchat_compose import ComposeError


def _reject(text, code="task_member"):
    raise ComposeError(text, 409, code)


def _targets(store, room, text, assignee, team, roster, expected):
    from agentchat_core import parse_mentions_detailed

    rid = room["id"]
    stage = store.dispatch.room_round_info(rid)
    if room["paused"] or store.global_paused():
        _reject("空间已暂停，请先恢复，或只记待办。", "paused")
    if room["status"] == "ended" or stage["finalDeliverySeq"] or store.collaboration.discussing(rid):
        _reject("请先结束讨论或重开本轮，也可只记待办。", "task_stage")
    if expected is not None and expected != stage["roundId"]:
        _reject("该空间已经换轮，请核实当前轮次后再派单。", "task_changed")
    members = store.members(rid)
    if roster is not None:
        current = [[m["id"], m["name"], m["listenMode"]] for m in members]
        # Order also matters: @1 and @2 depend on it.
        if roster != current:
            _reject("成员或接入模式已变化，请重新选择。", "task_changed")
    parsed = parse_mentions_detailed(text, members)
    if not team and any(m.get("matchType") == "all" for m in parsed["matched"]):
        _reject("全体任务需要明确选择发给全部成员。")
    if parsed["unmatched"]:
        _reject("有未识别的点名，请选用完整姓名，并在姓名后留空格。")
    named = set(parsed["ids"])
    if assignee:
        chosen = [m for m in members if assignee in (m["id"], m["name"])]
        if team or len(chosen) != 1 or (named and {chosen[0]["id"]} != named):
            _reject("所选成员已变更或与文字点名不符，请重新选择。")
    elif team:
        chosen = members
        if named and named != {m["id"] for m in chosen}:
            _reject("文字只点名了部分成员，未发给全体。")
    else:
        chosen = [m for m in members if m["id"] in named]
    if not chosen or any(m["listenMode"] == "unconfirmed" for m in chosen):
        _reject("请选择已接入的成员，或在正文中 @完整姓名。")
    return members, chosen


def _name_for_note(store, rid, assignee):
    if not assignee:
        return ""
    for m in store.members(rid):
        if assignee == m["id"]:
            return m["name"]
    return assignee


def apply_in_tx(store, rid, text, author, dispatch, assignee="", team=False,
                roster=None, expected=None, existing=None, desktop=False):
    from agentchat_core import HUMAN_ID, SYSTEM_ID, now_ms

    c = store.conn
    room = compose._room(store, rid)
    if not isinstance(text, str) or not text.strip() or len(text) > 20000:
        raise ComposeError("请填写任务内容，最多 20000 字")
    if not isinstance(assignee, str) or not isinstance(author, str):
        raise ComposeError("任务负责人或来源无效")
    text, assignee = text.strip(), assignee.strip()
    if existing:
        tid = existing["id"]
        if existing["roomId"] != rid or existing["done"]:
            _reject("任务已完成或不在当前空间，请先刷新。", "task_changed")
        active = c.execute(
            "SELECT 1 FROM tasks t JOIN dispatch_jobs j ON j.room_id=t.room_id "
            "AND j.trigger_msg_id=t.last_dispatch_msg_id WHERE t.id=? AND t.room_id=? "
            "AND j.status IN ('pending','active','sent_unknown','failed') LIMIT 1",
            (tid, rid)).fetchone()
        if active or existing["status"] == "doing":
            _reject("这项任务已派发，请到分工详情查看进度或核实原单。", "task_already_sent")
    if dispatch:
        members, targets = _targets(store, room, text, assignee, team, roster, expected)
        ids = [m["id"] for m in targets]
        label = "、".join(m["name"] for m in targets)
    else:
        label = _name_for_note(store, rid, assignee)
    if not existing:
        tid = c.execute(
            "INSERT INTO tasks(room_id,text,done,created_by,created_at,assignee,status) "
            "VALUES(?,?,0,?,?,?,?)",
            (rid, text, author, now_ms(), label, "doing" if dispatch else "todo")).lastrowid
        if desktop and not dispatch:
            who = (" · 负责：@" + label) if label else ""
            store._insert_message_in_tx(rid, "system", SYSTEM_ID, "系统",
                                        f"📋 新任务 #{tid}：{text}{who}", create_jobs=False)
    msg, jobs = None, []
    if dispatch:
        if desktop:
            target = " ".join("@" + m["name"] for m in targets)
            content = (f"{target} 📋 请处理动态任务 #{tid}：{text}\n"
                       "（如需协作请显式 @同事；需人类拍板或交付完整成果时 @我）")
        else:
            content = f"[动态任务 #{tid}] {text}"
        msg = store._insert_message_in_tx(rid, "human", HUMAN_ID, "我", content,
                                          mentions=ids, create_jobs=False, human_origin="task")
        jobs = store.dispatch._create_jobs_in_tx(
            rid, msg["id"], msg["seq"], "human", HUMAN_ID, ids, named_only=True)
        if len(jobs) != len(ids):
            _reject("未能完整派单，请刷新成员后重试。", "task_changed")
        delivery.authored_receipt_in_tx(store, rid, msg, members, dict(ids=ids, unmatched=[]))
        c.execute("UPDATE tasks SET status='doing',assignee=?,last_dispatch_msg_id=? "
                  "WHERE room_id=? AND id=?", (label, msg["id"], rid, tid))
    return tid, msg, jobs


def desktop(store, body, *, existing=False):
    """Bind an optional desktop request id to the operation; keep only IDs."""
    with store.write_transaction() as c:
        if existing and type(body.get("taskId")) is not int:
            raise ComposeError("任务编号无效")
        task = store.task_by_id(body["taskId"]) if existing else None
        if existing and not task:
            raise ComposeError("任务不存在", 404, "no_task")
        rid = body.get("roomId") or (task or {}).get("roomId")
        compose._room(store, rid)
        if task and rid != task["roomId"]:
            _reject("任务不在当前空间。", "task_changed")
        req = body.get("operationId")
        actor = "desktop-task"
        if req is not None:
            compose._request(req)
            fp = compose._fingerprint([existing, body])
            receipt = compose._receipt(c, rid, actor, req, fp)
            if receipt:
                item = store.task_by_id(receipt["taskId"])
                if not item or item["roomId"] != rid:
                    _reject("该操作已受理，原任务已删除。", "task_removed")
                return dict(receipt, task=item, replayed=True)
        assignee = body.get("assignee", body.get("agentName", ""))
        team = body.get("team") is True
        if task and not assignee and not team:
            assignee = task["assignee"]
        tid, msg, jobs = apply_in_tx(
            store, rid, task["text"] if task else body.get("text"), body.get("createdBy", "human"),
            existing or body.get("dispatch") is True, assignee, team, body.get("taskRoster"),
            body.get("taskRound"), task, desktop=True)
        out = dict(ok=True, taskId=tid, jobIds=jobs, messageId=msg["id"] if msg else "")
        if req is not None:
            compose._remember(c, rid, actor, req, fp, out)
        return dict(out, task=store.task_by_id(tid), message=msg)


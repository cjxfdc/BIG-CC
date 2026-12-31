"""Room-local routing, retained submissions and execution preferences."""
import agentchat_log as _diagnostics
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import time


def schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS route_notes(room TEXT, job TEXT PRIMARY KEY, note TEXT);
    CREATE TABLE IF NOT EXISTS message_routing(room_id TEXT NOT NULL, msg_id TEXT NOT NULL, data TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(room_id, msg_id));
    CREATE TABLE IF NOT EXISTS run_options(room TEXT, scope TEXT, data TEXT, PRIMARY KEY(room,scope));
    CREATE TABLE IF NOT EXISTS run_receipts(attempt TEXT PRIMARY KEY,job TEXT,details TEXT);
    CREATE INDEX IF NOT EXISTS by_result27 ON dispatch_jobs(room_id,result_msg_id);
    CREATE INDEX IF NOT EXISTS by_submission27 ON work_submissions(job_id,msg_id);
    """)
    if "dispatch_suspended" not in {r[1] for r in c.execute("PRAGMA table_info(messages)")}:
        c.execute("ALTER TABLE messages ADD COLUMN dispatch_suspended INTEGER NOT NULL DEFAULT 0")
    cols = {r[1] for r in c.execute("PRAGMA table_info(dispatch_jobs)").fetchall()}
    if cols and "human_released" not in cols:
        c.execute("ALTER TABLE dispatch_jobs ADD COLUMN human_released INTEGER NOT NULL DEFAULT 0")


def _parse_detailed(text, members, parse):
    try:
        from agentchat_core import parse_mentions_detailed, parse_mentions
        if parse is None or parse is parse_mentions:
            return parse_mentions_detailed(text, members)
    except Exception:
        _diagnostics.failure()
    ids = parse(text, members) if parse else []
    by_id = {m["id"]: m for m in members}
    return {
        "ids": ids,
        "matched": [{"agentId": aid, "name": by_id.get(aid, {}).get("name", aid), "token": "", "matchType": "custom"} for aid in ids],
        "unmatched": [],
    }


DEFAULT_DISCUSSION_HOP_LIMIT = 6


def route_detailed(store, rid, jid, aid, text, parse, kind, step):
    """Use the server's trigger chain, not caller-controlled replyTo or hop.
    Respect per-member hopLimit (default 0 = unlimited in free mode; discussion mode
    uses a safe default cap of 6 hops unless a member sets a custom hopLimit; human
    release resets depth), and preserve full matched / blocked / unmatched diagnostics
    for UI & supplement dispatch."""
    c = store.conn
    members = store.members(rid)
    by_id = {m["id"]: m for m in members}
    parsed = _parse_detailed(text, members, parse)
    targets = parsed["ids"]
    unmatched = list(parsed.get("unmatched") or [])

    is_discussion = (kind == "discussion" and store.collaboration.discussing(rid))
    cfgs = store.get_bridge_cfgs(rid) or {}

    def _effective_hl(target):
        hl = max(0, int((cfgs.get(target) or {}).get("hopLimit") or 0))
        if hl > 0:
            return hl
        return DEFAULT_DISCUSSION_HOP_LIMIT if is_discussion else 0

    max_hl = max(
        (_effective_hl(t) for t in targets if t != aid),
        default=0,
    )
    depth = 0
    if max_hl > 0:
        visited_jobs = {jid}
        parent = jid
        while parent and depth < max_hl + 2:
            p_rel = c.execute(
                "SELECT COALESCE(human_released,0) FROM dispatch_jobs WHERE job_id=? AND room_id=?",
                (parent, rid)).fetchone()
            if p_rel and int(p_rel[0] or 0) > 0:
                break
            depth += 1
            row = c.execute("""SELECT b.job_id,b.agent_id FROM dispatch_jobs j JOIN dispatch_jobs b
                ON b.room_id=j.room_id AND b.result_msg_id=j.trigger_msg_id
                WHERE j.job_id=? AND j.room_id=?""", (parent, rid)).fetchone()
            if not row or row[0] in visited_jobs:
                break
            parent = row[0]
            visited_jobs.add(parent)

    if store.collaboration.sealed(jid):
        return {"targets": [], "dispatched": [], "blocked": [], "unmatched": [], "note": "", "depth": depth}

    if step or (kind and not is_discussion):
        why = ("讨论中，须先确认分工" if kind in ("discussion", "plan")
               else "按已确认的分工或接力执行，请另行确认新增任务")
        blocked = [
            {"agentId": t, "name": by_id.get(t, {}).get("name", t), "reason": why}
            for t in targets if t != aid
        ]
        note = ("未另派点名任务 · " + why) if (blocked or unmatched) else ""
        return {"targets": [], "dispatched": [], "blocked": blocked, "unmatched": unmatched, "note": note, "depth": depth}

    room_paused = is_discussion and (store.global_paused() or store.is_room_paused(rid))
    valid, dispatched, blocked, notes = [], [], [], []
    for target in targets:
        if target == aid:
            continue
        tname = by_id.get(target, {}).get("name", target)
        cfg = store.dispatch.member_config(rid, target)
        target_hl = _effective_hl(target)
        if room_paused:
            r = "空间已暂停，讨论互 @ 已停止"
            notes.append(r)
            blocked.append({"agentId": target, "name": tname, "reason": r})
        elif is_discussion and store.get_agent_guard(rid, target).get("paused"):
            r = "成员已暂停值守"
            notes.append(r)
            blocked.append({"agentId": target, "name": tname, "reason": r})
        elif target_hl > 0 and depth >= target_hl:
            r = (f"讨论互 @ 已达 {target_hl} 跳上限，请人工收口或点下方放行继续" if is_discussion
                 else f"已达接力上限（{target_hl} 跳），可点下方放行继续")
            notes.append(r)
            blocked.append({"agentId": target, "name": tname, "reason": r, "canRelease": True})
        elif not cfg or cfg.get("listenMode") == "unconfirmed":
            r = "成员未确认接入，请先配置监听"
            notes.append(r)
            blocked.append({"agentId": target, "name": tname, "reason": r})
        else:
            valid.append(target)
            dispatched.append({"agentId": target, "name": tname})

    if unmatched:
        u_desc = "、".join(f"{u['token']}（{u['reason']}）" for u in unmatched[:4])
        notes.append("未匹配点名：" + u_desc)
    return {
        "targets": valid,
        "dispatched": dispatched,
        "blocked": blocked,
        "unmatched": unmatched,
        "note": " · ".join(dict.fromkeys(notes)),
        "depth": depth,
    }


def route(store, rid, jid, aid, text, parse, kind, step):
    res = route_detailed(store, rid, jid, aid, text, parse, kind, step)
    return res["targets"], res["note"], res["depth"]


def authored_receipt_in_tx(store, rid, msg, members, parsed):
    """Record the actual human-triggered jobs including listeners and discussion defaults."""
    if msg.get("_dedup"):
        return
    mid = msg["id"]
    names = {m["id"]: m["name"] for m in members}
    created = [{"agentId": aid, "name": names.get(aid, aid), "jobId": jid, "status": status, "mode": mode}
               for aid, jid, status, mode in store.conn.execute(
                   "SELECT agent_id,job_id,status,mode FROM dispatch_jobs WHERE room_id=? AND trigger_msg_id=? "
                   "ORDER BY rowid", (rid, mid))]
    actual = {i["agentId"] for i in created}
    paused = store.global_paused() or store.is_room_paused(rid)
    wanted = list(parsed["ids"])
    if not wanted and not parsed["unmatched"]:
        lead = store.dispatch.default_lead_in_tx(rid)
        if lead in names:
            wanted.append(lead)
    blocked = []
    for aid in wanted:
        if aid in actual:
            continue
        cfg = store.dispatch.member_config(rid, aid)
        reason = ("已暂停，消息已保存，恢复后如有需要请手动补派" if paused else
                  "牵头人已暂停，恢复后如有需要请手动补派" if store.get_agent_guard(rid, aid).get("paused") else
                  "成员未确认接入，请先配置监听" if not cfg or cfg.get("listenMode") == "unconfirmed"
                  else "没有生成任务，请核对空间状态")
        blocked.append({"agentId": aid, "name": names.get(aid, aid), "reason": reason,
                        "canRelease": True})
    missing_lead = names and not (created or blocked or parsed["unmatched"] or wanted or paused)
    save_message_routing(store, rid, mid, dispatched=created, blocked=blocked,
                         unmatched=parsed["unmatched"], note="no_default_lead" if missing_lead else "")


def save_message_routing(store, rid, msg_id, dispatched=None, blocked=None, unmatched=None,
                         note="", final_intent="", is_lead=False):
    if not rid or not msg_id:
        return
    c = store.conn
    d_list = list(dispatched or [])
    # 回填已生成的 jobId（同事务内可见）
    if d_list:
        jmap = {
            r[0]: {"jobId": r[1], "status": r[2]}
            for r in c.execute(
                "SELECT agent_id, job_id, status FROM dispatch_jobs WHERE room_id=? AND trigger_msg_id=?",
                (rid, msg_id)).fetchall()
        }
        for item in d_list:
            jinfo = jmap.get(item.get("agentId"))
            if jinfo:
                item["jobId"] = jinfo["jobId"]
                item["status"] = jinfo["status"]
    payload = {
        "dispatched": d_list,
        "blocked": list(blocked or []),
        "unmatched": list(unmatched or []),
        "note": str(note or ""),
        "finalIntent": str(final_intent or ""),
        "isLead": bool(is_lead),
    }
    if not (payload["dispatched"] or payload["blocked"] or payload["unmatched"]
            or payload["note"] or payload["finalIntent"] in ("final_candidate", "decision_request", "final_confirmed")):
        return
    c.execute(
        "INSERT OR REPLACE INTO message_routing(room_id, msg_id, data, updated_at) VALUES(?,?,?,?)",
        (rid, msg_id, json.dumps(payload, ensure_ascii=False), int(time.time() * 1000)))


def get_message_routing_map(store, rid, msg_ids):
    if not rid or not msg_ids:
        return {}
    out = {}
    with store.lock:
        c = store.conn
        placeholders = ",".join("?" for _ in msg_ids)
        rows = c.execute(
            f"SELECT msg_id, data FROM message_routing WHERE room_id=? AND msg_id IN ({placeholders})",
            [rid] + list(msg_ids)).fetchall()
        jrows = c.execute(
            "SELECT j.trigger_msg_id,j.agent_id,j.job_id,j.status,j.mode,"
            "COALESCE(NULLIF(rm.display_name,''),a.name,j.agent_id),m.human_origin "
            "FROM dispatch_jobs j JOIN messages m ON m.room_id=j.room_id AND m.msg_id=j.trigger_msg_id "
            "LEFT JOIN room_members rm ON rm.room_id=j.room_id AND rm.agent_id=j.agent_id "
            "LEFT JOIN agents a ON a.id=j.agent_id "
            f"WHERE j.room_id=? AND j.trigger_msg_id IN ({placeholders}) ORDER BY j.rowid",
            [rid] + list(msg_ids)).fetchall()
    jobs_by_msg = {}
    authored = set()
    for mid, aid, jid, st, mode, name, origin in jrows:
        if origin == "authored":
            authored.add(mid)
        jobs_by_msg.setdefault(mid, {})[aid] = {"agentId": aid, "name": name, "jobId": jid, "status": st, "mode": mode}
    for mid, raw in rows:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        jmap = jobs_by_msg.get(mid, {})
        # Legacy receipts sometimes named an agent with no corresponding job.
        # Repair the projection without rewriting historical messages or receipts.
        old = {x.get("agentId"): x for x in obj.get("dispatched") or []}
        blocked = [i for i in obj.get("blocked") or [] if i.get("agentId") not in jmap]
        for aid, item in old.items():
            if aid not in jmap and not any(i.get("agentId") == aid for i in blocked):
                blocked.append({"agentId": aid, "name": item.get("name") or aid, "reason": "未查到对应任务记录"})
        obj["blocked"] = blocked
        obj["dispatched"] = [{**ji, "name": old.get(aid, {}).get("name") or ji["name"]}
                             for aid, ji in jmap.items()]
        out[mid] = obj
    for mid in authored - out.keys():
        out[mid] = {"dispatched": list(jobs_by_msg[mid].values()), "blocked": [], "unmatched": []}
    return out


def supplement_dispatch_in_tx(store, c, rid, msg_id, agent_ids):
    """事务内幂等补派原语（桌面与手机共用）：按 (room_id, agent_id, trigger_msg_id) 仅补缺项。"""
    if not isinstance(agent_ids, list) or not agent_ids:
        return 400, {"error": "请选择至少一位要补派的目标成员"}
    clean_ids = list(dict.fromkeys(str(x or "").strip() for x in agent_ids if str(x or "").strip()))
    now = int(time.time() * 1000)
    rm = c.execute(
        "SELECT COALESCE(round_id,1), COALESCE(final_delivery_seq,0), COALESCE(status,'') "
        "FROM rooms WHERE id=?", (rid,)).fetchone()
    if not rm:
        return 404, {"error": "空间不存在"}
    if rm[2] == "ended":
        return 423, {"error": "本轮对话已结束，无法补派"}
    if int(rm[1] or 0) > 0:
        return 409, {"error": "终稿已锁定，请先开启新一轮后再派单"}
    if store.global_paused() or store.is_room_paused(rid):
        return 409, {"error": "已暂停，恢复后才能补派"}
    in_disc = store.collaboration.discussing(rid)
    mrow = c.execute(
        "SELECT msg_id, seq, author_id, author_type FROM messages WHERE room_id=? AND msg_id=?",
        (rid, msg_id)).fetchone()
    if not mrow:
        return 404, {"error": "来源消息不存在或已撤回"}
    if in_disc and mrow[3] not in ("human", "agent"):
        return 409, {"error": "当前处于讨论阶段，仅支持补充人类或成员发起的讨论点名"}
    round_id = int(rm[0] or 1)
    msg_seq = int(mrow[1] or 0)
    members = {m["id"]: m for m in store.members(rid)}
    created, skipped_existing, rejected = [], [], []
    for aid in clean_ids:
        m = members.get(aid)
        if not m:
            rejected.append({"agentId": aid, "reason": "成员不在本空间"})
            continue
        cfg = store.dispatch.member_config(rid, aid)
        if not cfg or cfg.get("listenMode") == "unconfirmed":
            rejected.append({"agentId": aid, "name": m.get("name", aid), "reason": "成员未确认接入，请先配置监听"})
            continue
        existing = c.execute(
            "SELECT job_id, status FROM dispatch_jobs WHERE room_id=? AND agent_id=? AND trigger_msg_id=?",
            (rid, aid, msg_id)).fetchone()
        if existing and not (in_disc and existing[1] == "cancelled"):
            skipped_existing.append({
                "agentId": aid, "name": m.get("name", aid),
                "jobId": existing[0], "status": existing[1],
            })
            continue
        if in_disc:
            jids = store.collaboration.route_discussion(
                rid, msg_id, msg_seq, mentions=[aid],
                author_type=mrow[3], author_id=mrow[2], human_released=1)
            if jids:
                created.append({"agentId": aid, "name": m.get("name", aid), "jobId": jids[0], "status": "pending"})
            continue
        target_mode = cfg.get("drainingToMode") or cfg.get("listenMode")
        jid = "job_" + secrets.token_hex(6)
        c.execute(
            "INSERT OR IGNORE INTO dispatch_jobs("
            "job_id,room_id,agent_id,trigger_msg_id,trigger_seq,round_id,"
            "pipeline_step_id,allow_final_delivery,mode,status,created_at,updated_at,human_released) "
            "VALUES(?,?,?,?,?,?,?,0,?,'pending',?,?,1)",
            (jid, rid, aid, msg_id, msg_seq, round_id, "", target_mode, now, now))
        if c.execute("SELECT changes()").fetchone()[0] > 0:
            created.append({"agentId": aid, "name": m.get("name", aid), "jobId": jid, "status": "pending"})
        else:
            ex2 = c.execute(
                "SELECT job_id, status FROM dispatch_jobs WHERE room_id=? AND agent_id=? AND trigger_msg_id=?",
                (rid, aid, msg_id)).fetchone()
            skipped_existing.append({
                "agentId": aid, "name": m.get("name", aid),
                "jobId": ex2[0] if ex2 else "", "status": ex2[1] if ex2 else "",
            })

    rrow = c.execute(
        "SELECT data FROM message_routing WHERE room_id=? AND msg_id=?", (rid, msg_id)).fetchone()
    routing = json.loads(rrow[0]) if rrow else {"dispatched": [], "blocked": [], "unmatched": [], "note": ""}
    disp_ids = {x["agentId"] for x in routing.get("dispatched") or []}
    for item in created + skipped_existing:
        if item["agentId"] not in disp_ids:
            routing.setdefault("dispatched", []).append(item)
            disp_ids.add(item["agentId"])
    new_unmatched = []
    for u in routing.get("unmatched") or []:
        cands = u.get("candidates") or []
        if cands and any(cand.get("agentId") in disp_ids for cand in cands):
            continue
        new_unmatched.append(u)
    routing["unmatched"] = new_unmatched
    routing["blocked"] = [b for b in (routing.get("blocked") or []) if b.get("agentId") not in disp_ids]
    c.execute(
        "INSERT OR REPLACE INTO message_routing(room_id, msg_id, data, updated_at) VALUES(?,?,?,?)",
        (rid, msg_id, json.dumps(routing, ensure_ascii=False), now))
    return 200, {
        "ok": True,
        "created": created,
        "skippedExisting": skipped_existing,
        "rejected": rejected,
        "routing": get_message_routing_map(store, rid, [msg_id]).get(msg_id, routing),
    }


def supplement_dispatch(store, rid, msg_id, agent_ids):
    """基于原消息按 (room_id, agent_id, trigger_msg_id) 幂等补派缺项，已存在的有效任务绝不重复生成。"""
    with store.lock:
        try:
            code, resp = supplement_dispatch_in_tx(store, store.conn, rid, msg_id, agent_ids)
            if code == 200:
                store.conn.commit()
            return code, resp
        except Exception:
            store.conn.rollback()
            raise


def retain(store, rid, job, agent, msg, text):
    if not msg or not text.strip() or text.strip().upper() == "PASS":
        return
    kind,_,_ = store.collaboration.job_context(job)
    if kind in ("discussion","plan","review") or store.collaboration.sealed(job):
        return
    if not store.conn.execute("SELECT 1 FROM work_submissions WHERE job_id=? AND msg_id=?",
                              (job,msg["id"])).fetchone():
        store.artifacts.submit_text_in_tx(rid,job,job,agent,msg,text)


_EXT_GROUP = r"(?:docx?|xlsx?|pdf|pptx?|md|txt|csv|wps|png|jpe?g|zip)"
_CUE_PREFIX_RE = re.compile(
    r"(?:详见|查收|附件为|见文件|文件名为|已写入|已生成|请看|位于|路径为|输出至|保存至|保存为|提交了|提交)[：:\s]*",
    re.I,
)


def _norm_path_key(rel):
    p = str(rel or "").replace("\\", "/").lstrip("./")
    return p.casefold() if os.name == "nt" else p


def _extract_file_refs(text):
    """提取消息中提及的成果文件引用，完整保留相对子目录、反斜杠与含空格路径。"""
    s = str(text or "")
    refs = []
    seen = set()

    def _add(raw):
        p = str(raw or "").strip().strip("`'\"<>《》「」『』“”")
        if not p:
            return
        if p.lower().startswith("file://"):
            from urllib.parse import unquote
            p = unquote(p[7:])
            if re.match(r"^/[A-Za-z]:", p):
                p = p[1:]
        # 去除前缀提示词（仅作用于开头，绝不破坏子目录）
        parts = _CUE_PREFIX_RE.split(p)
        if len(parts) > 1 and parts[-1].strip():
            p = parts[-1].strip()
        p = p.strip().strip("`'\"<>《》「」『』“”")
        if p.startswith("./") or p.startswith(".\\"):
            p = p[2:]
        if not p or p in seen:
            return
        seen.add(p)
        refs.append(p)

    # 1) 定界路径（Markdown 链接、反引号、书名号、引号）：天然支持含空格路径
    for pat in (
        r"\[[^\]]*\]\(([^)\r\n]+?\." + _EXT_GROUP + r")\)",
        r"`([^`\r\n]+?\." + _EXT_GROUP + r")`",
        r"[《\"“「『]([^》\"”」』\r\n]+?\." + _EXT_GROUP + r")[》\"”」』]",
    ):
        for m in re.finditer(pat, s, re.I):
            _add(m.group(1))

    # 2) 正文裸路径：支持子目录 / 与 \ 以及最多 3 段内部空格
    scrub = re.sub(r"\[[^\]]*\]\([^)\r\n]+\)|`[^`\r\n]+`|[《\"“「『][^》\"”」』\r\n]+[》\"”」』]", " ", s)
    inline_rx = re.compile(
        r"(?:[A-Za-z]:[/\\])?(?:[^\s，。！？,;:；：()（）\[\]【】《》<>`'\"“”「」『』]+(?:[ \t]+[^\s，。！？,;:；：()（）\[\]【】《》<>`'\"“”「」『』]+){0,3})\."
        + _EXT_GROUP + r"(?=$|[\s，。！？,;:；：)\]）】（(【》\"”」』'`])",
        re.I,
    )
    for m in inline_rx.finditer(scrub):
        _add(m.group(0))

    return refs


def _inspect_rel_in_dir(store, rid, d, rel, cache=None):
    key = (d["id"], rel)
    if cache is not None:
        ic = cache["inspect"]
        if key in ic:
            return ic[key]
    try:
        info = store.artifacts.inspect(rid, d["id"], rel)
    except Exception:
        info = None
    if cache is not None:
        cache["inspect"][key] = info
    return info


def _build_dir_basename_index(d):
    """扫描单个映射目录（禁止穿越符号链接或越界，最多 4 层），建立 basename -> [rel_p] 索引。"""
    index = {}
    root_s = str(d.get("path") or "").strip()
    if not root_s or not os.path.isdir(root_s):
        return index
    try:
        root = Path(root_s).resolve(strict=True)
    except OSError:
        return index
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(root)
            depth = 0 if str(rel_dir) == "." else len(rel_dir.parts)
            safe_dirs = []
            if depth < 4:
                for dn in dirnames:
                    sub = cur / dn
                    try:
                        st = sub.lstat()
                        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 1024:
                            continue
                        safe_dirs.append(dn)
                    except OSError:
                        continue
            dirnames[:] = safe_dirs
            for fn in filenames:
                key = fn.casefold() if os.name == "nt" else fn
                rel_p = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
                index.setdefault(key, []).append(rel_p)
    except OSError:
        pass
    return index


def _find_basename_matches(store, rid, d, basename, cache=None):
    """在单个映射目录内查找同名文件（禁止穿越符号链接或越界），最多扫 4 层。"""
    target_low = basename.casefold() if os.name == "nt" else basename
    if cache is not None:
        wc = cache["walk"]
        did = d["id"]
        if did not in wc:
            wc[did] = _build_dir_basename_index(d)
        rel_list = wc[did].get(target_low) or ()
    else:
        rel_list = _build_dir_basename_index(d).get(target_low) or ()
    matches = []
    for rel_p in rel_list:
        info = _inspect_rel_in_dir(store, rid, d, rel_p, cache=cache)
        if info:
            matches.append(info)
    return matches


def _resolve_candidate_ref(store, rid, dirs, raw_ref, cache=None):
    """按空间映射目录解析引用路径：
    - 保留经校验的相对路径（支持 / 与 \\、含空格路径、多映射目录）；
    - 若存在子目录则严格按该子目录匹配，绝不静默退回同名根文件；
    - 若裸文件名在目录中匹配多个不同路径，或同路径存在于多个映射目录，返回 status='ambiguous' 待人工确认。
    """
    ref = str(raw_ref or "").strip()
    if not ref:
        return None
    if cache is not None and ref in cache["ref"]:
        cached = cache["ref"][ref]
        return dict(cached) if isinstance(cached, dict) else cached

    def _finish(res):
        if cache is not None:
            cache["ref"][ref] = res
        return dict(res) if isinstance(res, dict) else res

    # A) 绝对路径：仅允许落在空间映射目录内，转换成规范相对路径（兼容 Agent 误将路径内中文弯引号 “...” 写成英文直引号 "..."）
    if re.match(r"^[A-Za-z]:[/\\]", ref) or ref.startswith("/"):
        cand_abs = None
        for try_p in (ref, re.sub(r'"([^"\\/\r\n]+)"', r'“\1”', ref)):
            try:
                cand_abs = Path(try_p).resolve(strict=True)
                break
            except OSError:
                continue
        if cand_abs is None:
            return _finish(None)
        for d in dirs:
            try:
                root = Path(d["path"]).resolve(strict=True)
                if cand_abs.is_relative_to(root):
                    rel = cand_abs.relative_to(root).as_posix()
                    info = _inspect_rel_in_dir(store, rid, d, rel, cache=cache)
                    if info:
                        return _finish({"status": "matched", **info, "fullPath": str(cand_abs), "matches": [info]})
            except Exception:
                continue
        return _finish(None)  # 越界绝对路径，严格隔离不暴露

    # 校验相对路径（允许带空格的前缀修剪，但不允许破坏子目录或 .. 越界）
    try_refs = [ref]
    if " " in ref:
        has_sep = ("/" in ref or "\\" in ref)
        toks = ref.split()
        for idx in range(1, len(toks)):
            sub = " ".join(toks[idx:])
            if has_sep and ("/" not in sub and "\\" not in sub):
                break
            try_refs.append(sub)

    best_norm_rel = ""
    for cand_ref in try_refs:
        try:
            wd = PureWindowsPath(cand_ref)
            if not wd.parts or wd.anchor or ".." in wd.parts or any(":" in p or p.endswith((".", " ")) for p in wd.parts):
                continue
            rel_posix = wd.as_posix()
        except Exception:
            continue
        if not best_norm_rel:
            best_norm_rel = rel_posix
        has_subdir = len(wd.parts) > 1
        matches = []
        if has_subdir:
            for d in dirs:
                info = _inspect_rel_in_dir(store, rid, d, rel_posix, cache=cache)
                if info:
                    matches.append(info)
        else:
            # 裸文件名：扫描所有映射目录，若存在多处同名文件必须标为 ambiguous，绝不静默退回根文件
            for d in dirs:
                matches.extend(_find_basename_matches(store, rid, d, wd.name, cache=cache))
        if len(matches) == 1:
            return _finish({"status": "matched", **matches[0], "matches": matches})
        if len(matches) > 1:
            return _finish({
                "status": "ambiguous",
                "dirId": "",
                "dirLabel": "",
                "path": rel_posix,
                "size": 0,
                "mtimeMs": 0,
                "sha256": "",
                "matches": matches,
                "reason": "检测到多处同名或跨目录文件，请核对后选择具体路径",
            })
        # 若有子目录且当前候选项未命中，不退回裸文件名，继续尝试仅去前导词的下一候选项

    if not best_norm_rel:
        return _finish(None)
    return _finish({
        "status": "missing",
        "dirId": "",
        "dirLabel": "",
        "path": best_norm_rel,
        "size": 0,
        "mtimeMs": 0,
        "sha256": "",
        "matches": [],
        "reason": "映射目录中未找到该相对路径文件",
    })


def catalog(store, rid):
    result = store.artifacts.list(rid)
    with store.lock:
        c = store.conn
        dirs = store.dirs(rid)
        history = c.execute("""SELECT j.job_id,m.msg_id,m.seq,m.text,a.name,m.ts,j.agent_id,j.collaboration_kind
            FROM dispatch_jobs j JOIN messages m ON m.room_id=j.room_id AND m.msg_id=j.result_msg_id
            LEFT JOIN agents a ON a.id=j.agent_id
            WHERE j.room_id=? AND j.status='completed' AND j.collaboration_kind NOT IN ('discussion','plan','review')
            ORDER BY m.seq DESC""", (rid,)).fetchall()
    arts = result['artifacts']
    known = {s['jobId'] for a in arts if a['dirId'] == '@delivery'
             for v in a['versions'] for s in v['submissions']}
    # 按 (dirId, 规范化完整相对路径) + (来源消息/版本摘要) 去重，严禁按裸文件名去重！
    registered_by_key = {}
    for a in arts:
        if a['dirId'] == '@delivery':
            continue
        key = (a['dirId'], _norm_path_key(a['path']))
        entry = registered_by_key.setdefault(key, {"digests": set(), "messages": set(), "jobs": set()})
        for v in a.get('versions') or []:
            if v.get('sha256'):
                entry['digests'].add(v['sha256'])
            for s in v.get('submissions') or []:
                if s.get('messageId'):
                    entry['messages'].add(s['messageId'])
                if s.get('jobId'):
                    entry['jobs'].add(s['jobId'])

    dir_paths = {d["id"]: d.get("path", "") for d in dirs}
    history_by_job = {job: (mid, seq, text, name, ts) for job, mid, seq, text, name, ts, aid, kind in history}
    for a in arts:
        if a['dirId'] == '@delivery':
            sub_job = next((s.get('jobId') for v in a.get('versions') or [] for s in v.get('submissions') or [] if s.get('jobId')), '')
            h_info = history_by_job.get(sub_job)
            if h_info:
                _, h_seq, h_text, h_name, _ = h_info
                clean_sum = re.sub(r'\s+', ' ', re.sub(r'[*_`#]+', '', h_text or '')).strip()[:90]
                a['sourceSeq'] = h_seq
                a['sourceAuthor'] = h_name or ''
                a['summary'] = clean_sum
                a['displayTitle'] = f"#{h_seq} {h_name or '成员'} 交付正文"

    prior, files, seen, rounds = [], [], set(), []
    resolve_cache = {"walk": {}, "inspect": {}, "ref": {}}
    for job, mid, seq, text, name, ts, aid, kind in history:
        if text.strip().upper() == 'PASS' or text.startswith('独立核对已交，等待其他成员'):
            continue
        src = dict(job=job, message=mid, seq=seq, name=name, ts=ts)
        clean_sum = re.sub(r'\s+', ' ', re.sub(r'[*_`#]+', '', text or '')).strip()[:130]
        if job not in known:
            prior.append(dict(src, summary=text[:130]))
        round_files = []
        round_seen = set()
        for raw_ref in _extract_file_refs(text):
            resolved = _resolve_candidate_ref(store, rid, dirs, raw_ref, cache=resolve_cache)
            if not resolved:
                continue
            status = resolved["status"]
            is_registered = False
            full_path = resolved.get("fullPath") or ""
            if status == "matched":
                if not full_path and resolved.get("dirId") in dir_paths:
                    full_path = os.path.normpath(os.path.join(dir_paths[resolved["dirId"]], resolved["path"]))
                reg_key = (resolved["dirId"], _norm_path_key(resolved["path"]))
                reg_info = registered_by_key.get(reg_key)
                is_registered = bool(reg_info and (mid in reg_info["messages"] or resolved["sha256"] in reg_info["digests"]))
                r_key = (resolved["dirId"], _norm_path_key(resolved["path"]))
                if r_key not in round_seen:
                    round_seen.add(r_key)
                    round_files.append({**src, **resolved, "fullPath": full_path, "registered": is_registered})
                if is_registered:
                    continue
                dedup_key = (resolved["dirId"], _norm_path_key(resolved["path"]), resolved["sha256"])
            else:
                # ambiguous / missing：按来源消息去重；若本条消息尚未登记，完整保留所有待确认路径（标注已登记状态），绝不静默丢弃或退回根文件
                if status == "ambiguous":
                    msg_already_linked = False
                    annotated = []
                    for m_item in resolved.get("matches") or []:
                        rk = (m_item["dirId"], _norm_path_key(m_item["path"]))
                        ri = registered_by_key.get(rk)
                        if ri and mid in ri["messages"]:
                            msg_already_linked = True
                        m_full = os.path.normpath(os.path.join(dir_paths.get(m_item["dirId"], ""), m_item["path"])) if m_item.get("dirId") in dir_paths else ""
                        annotated.append({
                            **m_item,
                            "fullPath": m_full,
                            "alreadyRegistered": bool(ri and m_item["sha256"] in ri["digests"]),
                        })
                    resolved["matches"] = annotated
                    r_key = (status, _norm_path_key(resolved["path"]))
                    if r_key not in round_seen:
                        round_seen.add(r_key)
                        round_files.append({**src, **resolved, "registered": msg_already_linked})
                    if msg_already_linked:
                        continue
                else:
                    r_key = (status, _norm_path_key(resolved["path"]))
                    if r_key not in round_seen:
                        round_seen.add(r_key)
                        round_files.append({**src, **resolved, "registered": False})
                dedup_key = (status, _norm_path_key(resolved["path"]), mid)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            files.append({**src, **resolved, "fullPath": full_path})
        rounds.append({
            "seq": seq,
            "messageId": mid,
            "jobId": job,
            "agentName": name or "成员",
            "ts": ts,
            "summary": clean_sum,
            "files": round_files,
        })
    return dict(result, prior=prior, candidates=files, rounds=rounds)


def history_copy(store,rid,jid):
    with store.lock, store.conn:
        row=store.conn.execute("""SELECT j.agent_id,m.msg_id,m.text,m.human_origin FROM dispatch_jobs j
            JOIN messages m ON m.room_id=j.room_id AND m.msg_id=j.result_msg_id
            WHERE j.room_id=? AND j.job_id=? AND j.status='completed'""",(rid,jid)).fetchone()
        if not row or store.collaboration.sealed(jid):
            raise ValueError("没有可补录的公开交付")
        aid,mid,text,origin=row
        retain(store,rid,jid,aid,dict(id=mid),text.partition('\n')[2] if origin=='relay' else text)


def options(c,rid,*scopes):
    out={}
    for scope in scopes:
        row=c.execute("SELECT data FROM run_options WHERE room=? AND scope=?",(rid,scope)).fetchone()
        if row:
            out.update(json.loads(row[0]))
    return out


def save(c,rid,scope,data):
    c.execute("INSERT OR REPLACE INTO run_options VALUES(?,?,?)",(rid,scope,json.dumps(data,ensure_ascii=False)))


def selection_numbers(raw):
    """A range denotes every message; never infer two IDs from arbitrary digits."""
    invalid = "请用正整数消息号，例如 1,5,8-12。最多选 50 条"
    if isinstance(raw,str):
        if not raw.strip():
            return []
        if len(raw)>2048:
            raise ValueError(invalid)
        text = raw.translate(str.maketrans("０１２３４５６７８９＃","0123456789#")).strip()
        text = re.sub(r"#\s+", "#", text)
        text = re.sub(r"\s*[-－–—~～至到]\s*", "-", text)
        parts = re.split(r"[,，;；、\s]+",text)
    elif isinstance(raw,list):
        if len(raw)>2048 or any(type(x) not in (int,str) or not re.fullmatch("[0-9]{1,16}",str(x))
                                for x in raw):
            raise ValueError(invalid)
        parts = [str(x) for x in raw]
    else:
        raise ValueError(invalid)
    numbers = {}
    for part in parts:
        match = re.fullmatch(r"#?([0-9]{1,16})(?:-#?([0-9]{1,16}))?",part)
        if not match:
            raise ValueError(invalid)
        first,last = match.groups()
        lo,hi = sorted((int(first),int(last or first)))
        if lo<1 or hi>=2**53 or hi-lo>=50:
            raise ValueError(invalid)
        numbers.update(dict.fromkeys(range(lo,hi+1)))
        if len(numbers)>50:
            raise ValueError(invalid)
    return list(numbers)


def validate(raw):
    if not isinstance(raw, dict):
        raise ValueError("设置格式无效")
    allowed = ('model', 'effort', 'context', 'contextWindow', 'output',
               'historyMode', 'selectedSeqs', 'historyLimit', 'evidenceRefs')
    data = {k: v for k, v in raw.items() if k in allowed and v not in (None, '')}
    cw = str(data.get('contextWindow', '')).strip().lower()
    cw_ok = (not cw or cw in ('auto', 'default', 'max')
             or (cw.isdigit() and 4096 <= int(cw) <= 2000000))
    hm = str(data.get('historyMode', 'auto')).strip().lower()
    hm_ok = hm in ('auto', 'focus', 'recent', 'stage', 'all', 'selected')
    hl_raw = data.get('historyLimit')
    hl_ok = hl_raw is None or (str(hl_raw).isdigit() and 1 <= int(hl_raw) <= 500)
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+:/@-]{0,79}', str(data.get('model', 'default')))
            or data.get('effort', 'default') not in ('default', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
            or data.get('output', 'full') not in ('short', 'full', 'summary')
            or not str(data.get('context', 32000)).isdigit() or not 1024 <= int(data.get('context', 32000)) <= 500000
            or not cw_ok or not hm_ok or not hl_ok):
        raise ValueError("请检查模型、思考强度、上下文、历史范围或输出")
    if 'context' in data:
        data['context'] = int(data['context'])
    if cw:
        data['contextWindow'] = cw
    if 'historyMode' in data:
        data['historyMode'] = hm
    if hl_raw is not None:
        data['historyLimit'] = int(hl_raw)
    if 'selectedSeqs' in data:
        uniq_seqs = selection_numbers(data["selectedSeqs"])
        if uniq_seqs:
            data['selectedSeqs'] = uniq_seqs
        else:
            data.pop('selectedSeqs', None)
    if 'evidenceRefs' in data:
        refs=data['evidenceRefs']
        if not isinstance(refs,list) or len(refs)>50:
            raise ValueError("本次依据最多 50 条")
        seen={}
        for ref in refs:
            if (not isinstance(ref,dict) or type(ref.get('seq')) is not int or not 0<ref['seq']<2**53
                    or not isinstance(ref.get('id'),str) or not re.fullmatch(r'msg_[a-zA-Z0-9_-]{1,80}',ref['id'])
                    or seen.setdefault(ref['seq'],ref['id'])!=ref['id']):
                raise ValueError("本次依据有误，请重新选择消息")
        if len(set(data.get('selectedSeqs',[])) | set(seen))>50:
            raise ValueError("本次依据和指定消息合计最多 50 条")
        data['evidenceRefs']=[dict(seq=n,id=k) for n,k in seen.items()]
    return data


def snapshot_queued(store, rid, aid, job, override=None):
    """派单入队时即快照空间/成员默认设置与本条覆写，防止排队期间改默认模型悄悄改变旧单。"""
    c = store.conn
    scope = 'queued:' + job
    prev = options(c, rid, scope)
    if prev and not override:
        return
    setting = dict(prev) if prev else {'output': 'full', 'context': 32000, 'effort': 'default'}
    if not prev:
        setting.update(options(c, rid, 'room'))
        source = c.execute("SELECT rowid,data FROM run_options WHERE room=? AND scope=?",
                           (rid, aid)).fetchone()
        if source:
            member = json.loads(source[1])
            setting.update(member)
            if member.get("model") and not (override or {}).get("model"):
                # Retain local provenance, not another copy of the prompt. Each
                # replacement of a run-options row has a new SQLite rowid.
                save(c, rid, "inherited:" + job, {"member":aid, "revision":source[0],
                                                  "model":member["model"]})
    if override:
        if prev and override.get("model"):
            c.execute("DELETE FROM run_options WHERE room=? AND scope=?", (rid, "inherited:"+job))
        setting.update(override)
    save(c, rid, scope, setting)


def freeze(store, rid, aid, job):
    c = store.conn
    scope = 'fixed:' + job
    fixed = options(c, rid, scope)
    if fixed:
        return fixed
    queued = options(c, rid, 'queued:' + job)
    if queued:
        setting = dict(queued)
        setting.update(options(c, rid, job))
    else:
        setting = {'output': 'full', 'context': 32000, 'effort': 'default'}
        setting.update(options(c, rid, 'room', aid, job))
    if not store.collaboration.sealed(job):
        setting['pins'] = [{'id':p['id'], 'seq': p['seq'], 'text': p['text']} for p in store.pinned_messages(rid)
                           if p.get("authorType") == 'human' and p.get('humanOrigin') != 'relay']
    save(c, rid, scope, setting)
    return setting


def check_input_refs_in_tx(c, rid, job, refs):
    """Validate this lease's message identities again immediately before launch.

    An explicit reference and a pin are mandatory even when an older bridge
    omitted its input list. Never infer a message's identity from a reused number.
    """
    fixed = options(c,rid,"fixed:"+job)
    pins = fixed.get("pins") or []
    picked = fixed.get("evidenceRefs") or []
    numbers = set(fixed.get("selectedSeqs") or [])
    if refs is None:
        refs = []
    # A bounded history window, a small forward window and up to 50 explicit sources.
    if not isinstance(refs,list) or len(refs) > 600:
        return False
    for ref in [*refs,*pins,*picked]:
        if not isinstance(ref,dict) or type(ref.get("seq")) is not int:
            return False
        numbers.add(ref["seq"])
    if any(type(n) is not int or not 0 < n < 2**53 for n in numbers):
        return False
    if not numbers:
        return True
    marks = ",".join("?" for _ in numbers)
    live = {n:(mid,text,bool(pin),author,origin) for n,mid,text,pin,author,origin in c.execute(
        "SELECT seq,msg_id,text,pinned,author_type,human_origin FROM messages "
        f"WHERE room_id=? AND seq IN ({marks})", (rid,*numbers))}
    if len(live) != len(numbers):
        return False
    for ref in [*picked,*refs]:
        mid,text,_,_,_ = live[ref["seq"]]
        if ref.get("id") != mid:
            return False
        if "sha256" in ref and ref["sha256"] != hashlib.sha256(text.encode("utf8")).hexdigest():
            return False
    for ref in pins:
        mid,text,pinned,author,origin = live[ref["seq"]]
        if (not pinned or author!="human" or origin=="relay" or ref.get("id",mid)!=mid
                or ref.get("text")!=text):
            return False
    return True


def _normalize_receipt_payload(body):
    short_keys = (
        'reportedModel', 'reportedEffort', 'window', 'sent', 'inputChars',
        'omitted', 'materials', 'capabilities', 'failure',
        'historyRange', 'inputBudget', 'modelWindow', 'windowStatus',
        'failureKind', 'failureSource', 'requestedModel', 'errorCode',
    )
    info = {k: str(body[k])[:300] for k in short_keys if k in body and body[k] not in (None, "")}
    if body.get("inputStatus") in ("prepared","blocked","written"):
        info["inputStatus"] = body["inputStatus"]
    from agentchat_provider import CAUSES, failure, retry_seconds
    if retry_seconds(body):
        info["retryAfterSec"] = retry_seconds(body)
    if info.get("errorCode") in CAUSES:
        # Only render the trusted title, numeric retry window and allowlisted
        # evidence. Never persist arbitrary provider response text as a cause.
        f = failure(info["errorCode"], retry_seconds(body), info.get("failureSource",""),
                    body.get("providerSignal",""))
        info.update(failure=f["summary"], errorDetail=f["detail"], providerSignal=f["providerSignal"])
        return info
    if body.get("errorDetail"):
        info["errorDetail"] = str(body["errorDetail"])[:1000]
    if isinstance(body.get("hintModels"), list):
        clean_hints = [str(x).strip()[:80] for x in body["hintModels"][:30] if str(x).strip()]
        if clean_hints:
            info["hintModels"] = clean_hints
    return info


def save_receipt_in_tx(c, jid, att, body):
    if not jid or not att or not isinstance(body, dict):
        return False
    prev_row = c.execute("SELECT details FROM run_receipts WHERE attempt=?", (att,)).fetchone()
    merged = json.loads(prev_row[0]) if prev_row and prev_row[0] else {}
    merged.update(_normalize_receipt_payload(body))
    if not merged:
        return False
    c.execute("INSERT OR REPLACE INTO run_receipts VALUES(?,?,?)", (att, jid, json.dumps(merged, ensure_ascii=False)))
    return True


def receipt(store, rid, aid, body):
    jid, att = body.get("jobId"), body.get("attemptId")
    with store.lock, store.conn:
        c = store.conn
        if not c.execute("""SELECT 1 FROM dispatch_attempts WHERE job_id=? AND attempt_id=?
           AND room_id=? AND agent_id=? AND status IN ('claimed','started')""", (jid, att, rid, aid)).fetchone():
            return False
        if body.get("memoryLogId"):
            row = c.execute("""SELECT l.included_json FROM context_assembly_logs l
                JOIN dispatch_attempts a ON a.attempt_id=l.attempt_id AND a.job_id=l.job_id
                WHERE l.id=? AND l.room_id=? AND l.job_id=? AND l.attempt_id=?
                AND a.consumer_id=? AND a.status='started' AND a.invalidated_at=0
                AND l.surface='dispatch_start' AND l.delivery_kind IN ('bridge_prepared','bridge_stdin')""",
                (body["memoryLogId"], rid, jid, att, body.get("consumerId"))).fetchone()
            if not row or not any(x.get("kind") == "memory" for x in json.loads(row[0])):
                return False
            c.execute("UPDATE context_assembly_logs SET delivery_kind='bridge_stdin' WHERE id=?",
                      (body["memoryLogId"],))
        save_receipt_in_tx(c, jid, att, body)
        return True


def explain(store, row):
    c = store.conn
    rid, aid, jid = row['roomId'], row['agentId'], row['jobId']
    setting = options(c, rid, 'fixed:' + jid)
    if not setting:
        q = options(c, rid, 'queued:' + jid)
        if q:
            setting = dict(q)
            setting.update(options(c, rid, jid))
        else:
            setting = options(c, rid, 'room', aid, jid)
    row['preferences'] = {k: v for k, v in setting.items() if k != 'pins'}
    receipt_row=c.execute("SELECT details FROM run_receipts WHERE attempt=?",(row['attemptId'],)).fetchone()
    row['report']=json.loads(receipt_row[0]) if receipt_row else {}
    if row["attemptId"] and row["status"] != "pending":
        memory_log = c.execute("""SELECT included_json,delivery_kind FROM context_assembly_logs
            WHERE room_id=? AND job_id=? AND attempt_id=? AND surface='dispatch_start'
            AND delivery_kind IN ('bridge_prepared','bridge_stdin')
            ORDER BY delivery_kind='bridge_stdin' DESC, created_at DESC LIMIT 1""",
            (rid, jid, row["attemptId"])).fetchone()
        if memory_log:
            count = sum(x.get("kind") == "memory" for x in json.loads(memory_log[0]))
            if count:
                row["report"]["memoryDelivery"] = {
                    "count": count, "written": memory_log[1] == "bridge_stdin", "modelUseVerified": False}
    from agentchat_meter import details, trigger_usage
    if not store.collaboration.sealed(jid):
        group = trigger_usage(c, rid, jid)
        if group:
            row["triggerUsage"] = group
    measured = details(c,row["attemptId"]) if row["status"]!="pending" else None
    if measured:
        row["report"]["reportedUsage"]=measured
    note=c.execute("SELECT note FROM route_notes WHERE job=?",(jid,)).fetchone()
    row["followups"]=[x[0] for x in c.execute("""SELECT job_id FROM dispatch_jobs
        WHERE room_id=? AND trigger_msg_id<>'' AND trigger_msg_id=(SELECT result_msg_id FROM dispatch_jobs WHERE job_id=?)""",(rid,jid))]
    reason=note[0] if note else ''
    if row['status']=='pending':
        guard=store.check_guard(rid,aid)
        if not guard['allowed']:
            reason=guard['reason']+'，恢复权限或额度后继续'
        elif c.execute("SELECT 1 FROM dispatch_jobs WHERE room_id=? AND agent_id=? AND status='active'",(rid,aid)).fetchone():
            reason='成员忙，前一单完成后按顺序领取'
        else:
            reason={'long_poll':'等待客户端连接并领取，检查监听','headless_cli':'等待托管进程领取，请检查成员启动状态',
                    'window_push':'等待发送，请打开派单处理'}.get(row['mode'],'请核对接入方式')
    elif row['status']=='sent_unknown':
        reason='未确认执行结果，请先核实，禁止直接重复发送'
    elif row['attemptStatus']=='claimed':
        reason='已领单，等待启动回执，租约到期后可安全重领'
    row['routing']=reason


def activity(server,inbox):
    rooms={}
    def group(r):
        return rooms.setdefault(r,dict(executing=[],queued=0,manual=0,exceptions=0,artifacts=0))
    now=int(time.time()*1000)
    with server.store.lock:
        c=server.store.conn
        for rid,count in c.execute("SELECT room_id,count(*) FROM work_artifacts GROUP BY room_id"):
            group(rid)['artifacts']=count
        inbox_jobs = {item.get('jobId') for item in inbox if item.get('jobId')}
        for item in inbox:
            group(item['roomId'])['manual']+=1
        # Only live attempts need names and heartbeat checks. Avoid resolving
        # every member/attempt for a queued or failed job at each UI refresh.
        for rid,queued,manual,exceptions in c.execute("""
            SELECT room_id,
              sum(CASE WHEN status='pending' AND mode!='window_push' THEN 1 ELSE 0 END),
              sum(CASE WHEN status='pending' AND mode='window_push' AND
                  job_id NOT IN (SELECT value FROM json_each(?)) THEN 1 ELSE 0 END),
              sum(CASE WHEN status IN ('sent_unknown','failed') THEN 1 ELSE 0 END)
            FROM dispatch_jobs INDEXED BY board_activity34
            WHERE status IN ('pending','active','sent_unknown','failed') AND status!='active'
            GROUP BY room_id""", (json.dumps(list(inbox_jobs)),)):
            d=group(rid)
            d.update(queued=queued,manual=d['manual']+manual,exceptions=exceptions)
        for rid,jid,mode,name,aid,att,sub,ts,guard,fix in c.execute("""
            SELECT j.room_id,j.job_id,j.mode,coalesce(nullif(m.display_name,''),a.name),j.agent_id,
              x.status,x.sub_state,coalesce(x.updated_at,j.updated_at),g.paused,x.correction_required
            FROM dispatch_jobs j LEFT JOIN agents a ON j.agent_id=a.id
            LEFT JOIN room_members m ON m.room_id=j.room_id AND m.agent_id=j.agent_id
            LEFT JOIN agent_guards g ON g.room_id=j.room_id AND g.agent_id=j.agent_id
            LEFT JOIN dispatch_attempts x ON x.job_id=j.job_id AND x.status IN ('claimed','started')
            WHERE j.status IN ('active','sent_unknown') AND j.status='active'"""):
            d=group(rid)
            if mode=='window_push' and sub in ('','payload_issued','copied_waiting_human','copy_failed','awaiting_human_body'):
                if jid not in inbox_jobs:
                    d['manual']+=1
            elif att=='claimed':
                d['queued']+=1
            elif att=='started' and not guard and not fix and sub!='awaiting_human_body' and mode!='window_push':
                if now-ts>120000 and not server.is_online(aid,rid):
                    d['exceptions']+=1
                else:
                    d['executing'].append(name or '成员')
    return rooms

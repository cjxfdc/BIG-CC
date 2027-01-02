"""Local-only, read-only project checks. No model, auto-approval or automatic retry."""
import json
import secrets
import agentchat_log
from pathlib import Path
import stat

from agentchat_artifacts import ArtifactError, SUPPORTED
from agentchat_evidence_review import _hash, _text, review_list
from agentchat_review360 import config, config_before_plan, encode, now, table
from agentchat_suggestions import _inventory

HOUR = 3600000
GRACE = 90000
PERIODS = (HOUR, 24*HOUR, 7*24*HOUR)


def number(body,key,lo=0,hi=10**10):
    n = body.get(key)
    if type(n) is not int or not lo <= n <= hi:
        raise ArtifactError("请检查时间或预算数值")
    return n


def budget(c, rid):
    config_row = c.execute("SELECT cap,amount FROM review360_limits WHERE room=?", (rid,)).fetchone()
    cap, amount = config_row or (0, 0)
    result = dict(cap=cap, amount=amount, reported=0, manual=0, reserved=0, pending=0, entries=[])
    for att, reserved, manual, status, inp, out, agent in c.execute("""
        SELECT h.attempt,h.reserved,h.manual,a.status,u.tokens_in,u.tokens_out,a.agent_id
          FROM review360_holds h LEFT JOIN dispatch_attempts a ON a.attempt_id=h.attempt AND a.room_id=h.room
          LEFT JOIN attempt_usage u ON u.attempt=h.attempt WHERE h.room=?""", (rid,)):
        if inp is not None and out is not None:
            result["reported"] += inp+out
            if status=="started":
                result["reserved"] += max(0, reserved-inp-out)
        elif manual is not None:
            result["manual"] += manual
        else:
            state = "reserved" if status=="started" else "pending"
            result[state] += reserved
            result["entries"].append(dict(attempt=att,state=state,status=status,amount=reserved,agent=agent))
    used = sum(result[k] for k in ("reported","manual","reserved","pending"))
    return dict(result,used=used,available=max(0,cap-used) if cap else None)


def reserve(c,rid,attempt):
    """Called after the dispatch writer has acquired its transaction, before commit."""
    if not c.execute("SELECT 1 FROM review360_limits WHERE room=? AND cap>0",(rid,)).fetchone():
        return True
    if c.execute("SELECT 1 FROM review360_holds WHERE attempt=?",(attempt,)).fetchone():
        return True
    b = budget(c,rid)
    if b["available"] < b["amount"]:
        return False
    c.execute("INSERT INTO review360_holds(room,attempt,reserved) VALUES(?,?,?)",(rid,attempt,b["amount"]))
    return True


def assign(store,rid,iid,body):
    due = number(body,"due",0,10**14) if body.get("due") is not None else 0
    backup = _text(body,"backup",80,False)
    if backup and (backup == body.get("owner") or backup not in {m["id"] for m in store.members(rid)}):
        raise ArtifactError("请选择不同的本项目转交成员")
    if backup and not due or due and due <= now():
        raise ArtifactError("请指定未来的复核期限")
    if due:
        store.conn.execute("INSERT INTO review360_assignments(room,issue,backup,due) VALUES(?,?,?,?)",
                           (rid,iid,backup,due))


def _overdue(c,rid,ts):
    return [dict(id=i,no=n,backup=b,due=d,handled=bool(done)) for i,n,b,d,done in c.execute("""
        SELECT a.issue,i.issue_no,a.backup,a.due,a.notified FROM review360_assignments a
        JOIN remediation_issues i ON i.id=a.issue AND i.room_id=a.room
        WHERE a.room=? AND a.due<=? AND i.status NOT IN ('confirmed','closed','waived')""",(rid,ts))]


def _escalate(store,rid,ts):
    from agentchat_scheduler import enqueue_notification_in_tx
    c = store.conn
    for entry in _overdue(c,rid,ts):
        if entry["handled"]:
            continue
        iid, backup = entry["id"], entry["backup"]
        if not c.execute("UPDATE review360_assignments SET notified=1 WHERE issue=? AND notified=0",(iid,)).rowcount:
            continue
        transfer = backup and backup in {m["id"] for m in store.members(rid)}
        if transfer:
            owner, history = c.execute("SELECT owner_id,history_json FROM remediation_issues WHERE id=? AND room_id=?",
                                       (iid,rid)).fetchone()
            log = json.loads(history)
            log.append(dict(action="timeout_transfer", at=ts, previous=owner, ownerId=backup))
            c.execute("UPDATE remediation_issues SET owner_id=?,history_json=?,updated_at=? WHERE id=? AND room_id=?",
                      (backup,encode(log),ts,iid,rid))
        title = "整改逾期已转交复核" if transfer else "整改逾期待处理"
        enqueue_notification_in_tx(store,rid,item_type="review_due",item_id=iid,revision=ts,
                                   urgency="important",title=title,body_text=entry["no"]+" "+title)


def _dirs(store,rid):
    return {x["id"]:_hash(x["path"]) for x in store.dirs(rid)}


def _snapshot(store,rid,plan,ts):
    """Do not follow symlinks, read arbitrary directories, or register new files."""
    current_dirs = store.dirs(rid)
    if not current_dirs or _dirs(store,rid) != plan["dirs"]:
        raise ArtifactError("映射目录已变更或撤权，请重新预览计划",409)
    if config(store.conn,rid) != plan["scope"]:
        raise ArtifactError("核对范围已变化，请重新保存计划",409)
    entries = {}
    for d in current_dirs:
        root = Path(d["path"])
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            raise ArtifactError("目录不可读取或已经移走",409)
        for i,f in enumerate(root.iterdir()):
            if i>=3000:
                raise ArtifactError("目录超过 3000 项，请缩小巡检范围",409)
            if f.suffix.lower() not in SUPPORTED or f.name.startswith(("~$",".")):
                continue
            meta=f.lstat()
            if stat.S_ISREG(meta.st_mode) and not getattr(meta,"st_file_attributes",0)&1024:
                entries[d["id"]+"/"+f.name] = [meta.st_size,meta.st_mtime_ns]
    inv = _inventory(store,rid)
    versions = {}
    for aid in plan["scope"]["files"]:
        if aid not in inv:
            raise ArtifactError("登记材料已缺失",409)
        doc=inv[aid]
        state=store.artifacts.working_status(rid,doc["versionId"])["state"]
        if state!="same":
            raise ArtifactError(doc["file"]+(" 工作稿已变化，请登记新稿" if state=="changed" else " 原件不可读取"),409)
        versions[aid] = [doc["file"], doc["revision"]]
    matrix=table(store,rid)
    errors=sorted({x["file"]+" "+x["problem"] for row in matrix["rows"] for x in row["cells"] if x["problem"]})
    if not errors:
        errors=[x["field"]+" 无法完整比对" for x in matrix["rows"] if x["state"]=="未覆盖"]
    if errors:
        raise ArtifactError("存在未覆盖位置，"+errors[0],409)
    links = review_list(store,rid)
    stale = sorted({r["previous"]["field"] for r in links["items"] if r["status"] in ("review","blocked")})
    return dict(entries=entries,versions=versions,stale=stale,
                overdue=[x["no"] for x in _overdue(store.conn,rid,ts)],
                fields={x["field"]: [x["content"],x["state"]] for x in matrix["rows"]})


def _diff(prev,cur):
    changes = []
    for key, info in cur["entries"].items():
        old=prev["entries"].get(key)
        if old!=info:
            changes.append(("材料变化 " if old else "新增材料 ")+key.split("/",1)[1])
    changes.extend("材料移走 "+k.split("/",1)[1] for k in sorted(set(prev["entries"])-set(cur["entries"])))
    for k,v in cur["versions"].items():
        if v!=prev["versions"].get(k):
            changes.append("登记换版 "+v[0])
    for f,v in cur["fields"].items():
        if prev["fields"].get(f)!=v:
            changes.append(f+" → "+v[1])
    for key,label in (("stale","失效依据"),("overdue","逾期整改")):
        changes.extend(label+" "+x for x in sorted(set(cur[key])-set(prev[key])))
        changes.extend(label+"已处理 "+x for x in sorted(set(prev[key])-set(cur[key])))
    return changes


def _plan(c,rid):
    row=c.execute("SELECT config,due,paused,baseline FROM review360_plans WHERE room=?",(rid,)).fetchone()
    if row:
        return dict(json.loads(row[0]), due=row[1], paused=bool(row[2]), baseline=json.loads(row[3]))


def _log(c,rid,slot,ts,data):
    if slot is not None:
        # After a clock rollback a replacement plan can reuse a historical slot.
        # Keep its predecessor's time and receipt, and reserve the slot for this plan.
        c.execute("""UPDATE review360_runs SET data=json_set(data,'$.priorSlot',slot),slot=NULL
                     WHERE room=? AND slot=? AND json_extract(data,'$.planId') IS NOT ?""",
                  (rid,slot,data["planId"]))
    seq=c.execute("INSERT INTO review360_runs(room,slot,at,data) VALUES(?,?,?,?)",
                  (rid,slot,ts,encode(data))).lastrowid
    check=json.loads(c.execute("SELECT data FROM review360_runs WHERE seq=?",(seq,)).fetchone()[0])
    if check != data:
        raise ArtifactError("回执无法复读",409)
    return dict(data,seq=seq,at=ts,slot=slot)


def _run(store,rid,plan,ts,slot=None,catchup=None):
    c=store.conn
    result=dict(planId=plan.get("planId"),started=True,read=False,checked=False,changes=[],catchup=catchup,modelCalls=0)
    try:
        snap=_snapshot(store,rid,plan,ts)
        delta=_diff(plan["baseline"],snap)
        result.update(read=True,checked=True,changes=delta,status="有变化" if delta else "没有新变化",
                      overdue=snap["overdue"],stale=snap["stale"],states={k:v[1] for k,v in snap["fields"].items()},
                      fileCount=len(snap["entries"]))
        c.execute("UPDATE review360_plans SET baseline=? WHERE room=?",(encode(snap),rid))
    except (ArtifactError,OSError) as exc:
        result.update(status="检查未完成",error=str(exc) if isinstance(exc,ArtifactError) else "目录或材料不可读取，请检查授权")
    except Exception:
        agentchat_log.failure()
        result.update(status="检查未完成",error="本地检查出错，请检查材料和日志")
    return _log(c,rid,slot,ts,result)


def tick(store, ts=None):
    ts=now() if ts is None else ts
    with store.lock:
        pending=store.conn.execute("""SELECT room FROM review360_plans WHERE paused=0 AND due<=?
            UNION SELECT room FROM review360_assignments WHERE notified=0 AND due<=?""",(ts,ts)).fetchall()
    for (rid,) in pending:
        try:
            with store.write_transaction() as c:
                room=store.room(rid)
                if not room or room.get("archived") or room.get("status")=="ended":
                    continue
                if store.global_paused() or store.is_room_paused(rid):
                    continue
                _escalate(store,rid,ts)
                p=_plan(c,rid)
                if not p or p["paused"] or p["due"]>ts:
                    continue
                due, period=p["due"], p["period"]
                if not p.get("planId"):
                    p["planId"]=secrets.token_hex(16)
                    c.execute("UPDATE review360_plans SET config=json_set(config,'$.planId',?) WHERE room=?",
                              (p["planId"],rid))
                if ts-due>GRACE:
                    missed=(ts-due-1-GRACE)//period+1
                    _log(c,rid,due,ts,dict(planId=p.get("planId"),status="漏跑",started=False,read=False,checked=False,changes=[],
                                          modelCalls=0,count=missed,period=period,last=due+(missed-1)*period))
                    due += missed*period
                if due<=ts:
                    _run(store,rid,p,ts,due)
                    due+=period
                c.execute("UPDATE review360_plans SET due=? WHERE room=?",(due,rid))
        except Exception:
            agentchat_log.failure()


def worker(store,stop):
    try:
        while not stop.is_set():
            try:
                tick(store)
            except Exception:
                agentchat_log.failure()
            stop.wait(15)
    finally:
        store.release_thread()


def _runs(c,rid):
    return [dict(json.loads(data),seq=seq,slot=slot,at=at) for seq,slot,at,data in c.execute(
        "SELECT seq,coalesce(slot,json_extract(data,'$.priorSlot')),at,data FROM review360_runs "
        "WHERE room=? ORDER BY seq DESC LIMIT 50",(rid,))]


def reminders(store,rid):
    with store.lock:
        c=store.conn
        rows=[x["no"]+" 已逾期，请复核" for x in _overdue(c,rid,now())]
        last=_runs(c,rid)
        if last and last[0]["status"]!="没有新变化":
            rows.append("巡检"+last[0]["status"]+"，请查阅回执")
        return rows


def dashboard(store,rid):
    c=store.conn
    p=_plan(c,rid)
    if p:
        p.pop("baseline")
    return dict(plan=p,runs=_runs(c,rid),budget=budget(c,rid),overdue=_overdue(c,rid,now()),
                configured=bool(config(c,rid)))


def control(store,rid,body):
    c=store.conn
    ts=now()
    action=body["action"]
    if action=="setBudget":
        cap=number(body,"cap")
        amount=number(body,"amount",1 if cap else 0)
        if cap and amount>cap:
            raise ArtifactError("每次预留不能超过项目额度")
        c.execute("INSERT OR REPLACE INTO review360_limits VALUES(?,?,?)",(rid,cap,amount))
        return budget(c,rid)
    if action=="settle":
        att=_text(body,"attempt",100)
        if not any(x["attempt"]==att and x["state"]=="pending" for x in budget(c,rid)["entries"]):
            raise ArtifactError("该任务仍在执行或已对账",409)
        c.execute("UPDATE review360_holds SET manual=?,note=? WHERE room=? AND attempt=?",
                  (number(body,"actual"),_text(body,"note",300),rid,att))
        return budget(c,rid)
    if action in ("previewPlan","savePlan"):
        period=number(body,"period")
        due=number(body,"due",ts+1,ts+366*24*HOUR)
        scope=config(c,rid)
        if not scope or period not in PERIODS:
            raise ArtifactError("请先保存核对表并选择有效周期")
        settings=dict(period=period,scope=scope,dirs=_dirs(store,rid))
        baseline=_snapshot(store,rid,settings,ts)
        stamp=_hash([rid,settings,due,baseline,_plan(c,rid)])
        if action=="previewPlan":
            return dict(stamp=stamp,due=due,fields=scope["fields"],files=list(baseline["versions"].values()),
                        folderCount=len(settings["dirs"]),modelCalls=0,states={k:v[1] for k,v in baseline["fields"].items()})
        if body.get("stamp")!=stamp or body.get("reviewed") is not True:
            raise ArtifactError("计划或材料已变化，请重新预览",409)
        settings["planId"]=secrets.token_hex(16)
        c.execute("INSERT OR REPLACE INTO review360_plans VALUES(?,?,?,0,?)",
                  (rid,encode(settings),due,encode(baseline)))
        return {"saved":True}
    p=_plan(c,rid)
    if not p:
        raise ArtifactError("请先保存巡检计划")
    if action=="pause":
        if type(body.get("paused")) is not bool:
            raise ArtifactError("暂停状态无效")
        paused=body["paused"]
        if not paused and config_before_plan(c,rid)!=config(c,rid):
            raise ArtifactError("范围已变化，请重新预览计划",409)
        due=p["due"]
        if not paused and p["paused"] and due<=ts:
            due+=((ts-due)//p["period"]+1)*p["period"]
        c.execute("UPDATE review360_plans SET paused=?,due=? WHERE room=?",(int(paused),due,rid))
        return {"paused":paused}
    if action=="run":
        if (p["paused"] or store.room(rid).get("archived") or store.room(rid).get("status")=="ended"
                or store.global_paused() or store.is_room_paused(rid)):
            raise ArtifactError("计划已暂停或空间已归档",409)
        catchup=body.get("catchup")
        if catchup is not None:
            number(body,"catchup",1)
            target=c.execute("SELECT data FROM review360_runs WHERE room=? AND seq=?",(rid,catchup)).fetchone()
            receipt=json.loads(target[0]) if target else {}
            if not p.get("planId") or receipt.get("planId")!=p["planId"]:
                raise ArtifactError("这条漏跑记录与当前计划不匹配，请使用当前计划立即检查",409)
            if receipt.get("status")!="漏跑" or c.execute(
                "SELECT 1 FROM review360_runs WHERE room=? AND json_extract(data,'$.catchup')=? "
                "AND json_extract(data,'$.checked')=1",
                (rid,catchup)).fetchone():
                raise ArtifactError("漏跑记录不存在或已补查",409)
        return _run(store,rid,p,ts,catchup=catchup)
    raise ArtifactError("未知巡检操作")


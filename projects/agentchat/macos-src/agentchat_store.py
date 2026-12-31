"""Desktop SQLite persistence and schema migrations."""


import agentchat_auth as vault
import agentchat_compose as compose
import agentchat_board_index as board_index
import json
import os
import secrets
from agentchat_db import ThreadDatabase
from agentchat_dispatch import (
    DispatchEngine,
    VALID_POLL_TIMEOUTS,
    _is_default_lead_role,
    ensure_dispatch_schema,
)
from agentchat_artifacts import Artifacts, ArtifactError, ensure_artifacts_schema
from agentchat_config import ensure_workspace_output_dirs
from agentchat_mobile import MobileError, MobileGateway, ensure_mobile_schema
import agentchat_delivery as delivery
from agentchat_collaboration import Collaboration, CollaborationError, ensure_collaboration_schema
from agentchat_config import CLI_CLIENT_PRESETS, PAGE_SIZE, PRESET_ROLES, SYSTEM_ID, __copyright__, __owner_enc__, __owner_sig__, now_ms


class Store(ThreadDatabase):
    """按线程持有连接，跨表状态变更仍按原顺序串行化。"""

    def __init__(self, db_path):
        import agentchat_log
        agentchat_log.configure(os.path.dirname(os.path.abspath(db_path)))
        if os.path.isfile(db_path) and os.path.getsize(db_path) > 0:
            from agentchat_resilience import check_db_compat_for_reader
            from agentchat_update_trust import app_version
            here = os.path.dirname(os.path.abspath(__file__))
            compat = check_db_compat_for_reader(db_path, app_version(here))
            if not compat["compatible"]:
                raise RuntimeError(compat["reason"])
        super().__init__(db_path)
        try:
            self._init_schema()
        except BaseException:
            self.close()
            raise
        self.dispatch = DispatchEngine(self)
        self.collaboration = Collaboration(self)
        self.artifacts = Artifacts(self)

    def _init_schema(self):
        with self.write_transaction() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta(
                  key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS rooms(
                  id TEXT PRIMARY KEY, name TEXT NOT NULL,
                  topic TEXT DEFAULT '', invite_code TEXT NOT NULL,
                  dir TEXT DEFAULT '', created_at INTEGER);
                CREATE TABLE IF NOT EXISTS agents(
                  id TEXT PRIMARY KEY, name TEXT NOT NULL,
                  token TEXT NOT NULL, token_disabled INTEGER DEFAULT 0,
                  created_at INTEGER);
                CREATE TABLE IF NOT EXISTS room_members(
                  room_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                  role TEXT DEFAULT '', last_read INTEGER DEFAULT 0,
                  room_token TEXT DEFAULT '',
                  PRIMARY KEY(room_id, agent_id));
                CREATE TABLE IF NOT EXISTS messages(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  msg_id TEXT UNIQUE NOT NULL, room_id TEXT NOT NULL,
                  seq INTEGER NOT NULL, author_type TEXT, author_id TEXT,
                  author_name TEXT, text TEXT, mentions TEXT DEFAULT '[]',
                  reply_to TEXT, ts INTEGER, UNIQUE(room_id, seq));
                CREATE TABLE IF NOT EXISTS notified(
                  msg_id TEXT PRIMARY KEY, at INTEGER);
                CREATE TABLE IF NOT EXISTS tasks(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  room_id TEXT NOT NULL, text TEXT NOT NULL,
                  done INTEGER DEFAULT 0, created_by TEXT DEFAULT 'human',
                  created_at INTEGER, done_at INTEGER);
                CREATE TABLE IF NOT EXISTS room_dirs(
                  id TEXT PRIMARY KEY, room_id TEXT NOT NULL,
                  path TEXT NOT NULL, label TEXT DEFAULT '',
                  sort INTEGER DEFAULT 0, created_at INTEGER);
                CREATE TABLE IF NOT EXISTS usage_log(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  room_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                  msg_seq INTEGER DEFAULT 0, prompt_chars INTEGER DEFAULT 0,
                  reply_chars INTEGER DEFAULT 0, est_tokens INTEGER DEFAULT 0,
                  duration_ms INTEGER DEFAULT 0, status TEXT DEFAULT 'ok',
                  ts INTEGER);
                CREATE TABLE IF NOT EXISTS agent_guards(
                  room_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                  paused INTEGER DEFAULT 0,
                  max_calls_hour INTEGER DEFAULT 0,
                  max_tokens_room INTEGER DEFAULT 0,
                  PRIMARY KEY(room_id, agent_id));
                CREATE INDEX IF NOT EXISTS idx_msg_room_seq
                  ON messages(room_id, seq);
                CREATE INDEX IF NOT EXISTS idx_task_room
                  ON tasks(room_id, id);
                CREATE INDEX IF NOT EXISTS idx_dir_room
                  ON room_dirs(room_id, sort);
                CREATE INDEX IF NOT EXISTS idx_usage_room_agent_ts
                  ON usage_log(room_id, agent_id, ts);
                """
            )
            from agentchat_meter import schema as meter_schema
            meter_schema(c)
            # 旧库升级：messages 补 simulated 列（模拟发言标记需落库）
            cols = [r[1] for r in c.execute(
                "PRAGMA table_info(messages)").fetchall()]
            if "simulated" not in cols:
                c.execute("ALTER TABLE messages "
                          "ADD COLUMN simulated INTEGER DEFAULT 0")
            # 旧库升级：hop = Agent 间接力深度（防乒乓，人类发言恒为 0）
            if "hop" not in cols:
                c.execute("ALTER TABLE messages ADD COLUMN hop INTEGER "
                          "DEFAULT 0")
            # 旧库升级：pinned = 关键结论置顶标记；thought = 思考/工作过程折叠记录（不计入其他 Agent 上下文）
            if "pinned" not in cols:
                c.execute("ALTER TABLE messages ADD COLUMN pinned INTEGER "
                          "DEFAULT 0")
            if "thought" not in cols:
                c.execute("ALTER TABLE messages ADD COLUMN thought TEXT "
                          "DEFAULT ''")
            if "human_origin" not in cols:
                c.execute("ALTER TABLE messages ADD COLUMN human_origin TEXT NOT NULL DEFAULT ''")
            # 旧库升级：tasks 补 assignee / status 列（动态任务指派与进度）
            tcols = [r[1] for r in c.execute(
                "PRAGMA table_info(tasks)").fetchall()]
            if "assignee" not in tcols:
                c.execute("ALTER TABLE tasks ADD COLUMN assignee TEXT DEFAULT ''")
            if "status" not in tcols:
                c.execute("ALTER TABLE tasks ADD COLUMN status TEXT DEFAULT ''")
            if "last_dispatch_msg_id" not in tcols:
                c.execute("ALTER TABLE tasks ADD COLUMN last_dispatch_msg_id TEXT NOT NULL DEFAULT ''")
                # 2.6.33 mobile operations used display labels in the status column.
                c.execute("UPDATE tasks SET status=CASE WHEN done=1 THEN 'done' ELSE 'todo' END "
                          "WHERE status IN ('已完成','待办')")
            # 旧库升级：rooms 补 checkpoint_seq / checkpoint_summary / mode / archived / group_name
            rcols = [r[1] for r in c.execute(
                "PRAGMA table_info(rooms)").fetchall()]
            if "checkpoint_seq" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN checkpoint_seq INTEGER DEFAULT 0")
            if "checkpoint_summary" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN checkpoint_summary TEXT DEFAULT ''")
            if "mode" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN mode TEXT DEFAULT ''")
            if "archived" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN archived INTEGER DEFAULT 0")
            if "group_name" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN group_name TEXT DEFAULT ''")
            if "paused" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN paused INTEGER DEFAULT 0")
            if "draft_prompt" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN draft_prompt TEXT DEFAULT ''")
            if "pinned" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN pinned INTEGER DEFAULT 0")
            if "pinned_at" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN pinned_at INTEGER DEFAULT 0")
            if "status" not in rcols:
                c.execute("ALTER TABLE rooms ADD COLUMN status TEXT DEFAULT ''")
            # 旧库升级：agents 去掉 name 全局 UNIQUE 约束（允许跨空间同名独立身份）并补 token_disabled
            ag_sql_row = c.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='agents'"
            ).fetchone()
            ag_sql = (ag_sql_row[0] if ag_sql_row else "") or ""
            if "UNIQUE" in ag_sql.upper():
                acols_old = [r[1] for r in c.execute(
                    "PRAGMA table_info(agents)").fetchall()]
                has_td = "token_disabled" in acols_old
                c.execute(
                    "CREATE TABLE agents_v2("
                    "id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                    "token TEXT NOT NULL, token_disabled INTEGER DEFAULT 0, "
                    "created_at INTEGER)")
                if has_td:
                    c.execute(
                        "INSERT INTO agents_v2(id,name,token,token_disabled,created_at) "
                        "SELECT id,name,token,COALESCE(token_disabled,0),created_at FROM agents")
                else:
                    c.execute(
                        "INSERT INTO agents_v2(id,name,token,token_disabled,created_at) "
                        "SELECT id,name,token,0,created_at FROM agents")
                c.execute("DROP TABLE agents")
                c.execute("ALTER TABLE agents_v2 RENAME TO agents")
            else:
                acols = [r[1] for r in c.execute(
                    "PRAGMA table_info(agents)").fetchall()]
                if "token_disabled" not in acols:
                    c.execute(
                        "ALTER TABLE agents ADD COLUMN token_disabled INTEGER DEFAULT 0")
            # 旧库升级：room_members 补 client_type / conv_title / model / room_token（空间级独立凭据）
            mcols = [r[1] for r in c.execute(
                "PRAGMA table_info(room_members)").fetchall()]
            if "client_type" not in mcols:
                c.execute("ALTER TABLE room_members ADD COLUMN client_type TEXT DEFAULT ''")
            if "conv_title" not in mcols:
                c.execute("ALTER TABLE room_members ADD COLUMN conv_title TEXT DEFAULT ''")
            if "model" not in mcols:
                c.execute("ALTER TABLE room_members ADD COLUMN model TEXT DEFAULT ''")
            if "room_token" not in mcols:
                c.execute("ALTER TABLE room_members ADD COLUMN room_token TEXT DEFAULT ''")
            vault.migrate(c)
            for r_id, a_id in c.execute(
                    "SELECT room_id, agent_id FROM room_members "
                    "WHERE COALESCE(room_token, '') = ''").fetchall():
                c.execute(
                    "UPDATE room_members SET room_token=? "
                    "WHERE room_id=? AND agent_id=?",
                    (vault.protect(c,"rtok_" + secrets.token_hex(24)), r_id, a_id))
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_rm_token "
                "ON room_members(room_token)")
            # 旧库升级：把 rooms.dir（单目录）迁移成 room_dirs 首条记录
            for rid, d in c.execute(
                    "SELECT id,dir FROM rooms WHERE dir<>''").fetchall():
                n = c.execute("SELECT COUNT(*) FROM room_dirs WHERE "
                              "room_id=?", (rid,)).fetchone()[0]
                if n == 0:
                    c.execute("INSERT INTO room_dirs(id,room_id,path,label,"
                              "sort,created_at) VALUES(?,?,?,?,0,?)",
                              ("dir_" + secrets.token_hex(4), rid, d,
                               "主目录", now_ms()))
            # 写入隐藏权属与加密签名标识（不影响任何业务功能）
            c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('_ac_copyright',?)",
                      (__copyright__,))
            c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('_ac_owner_sig',?)",
                      (__owner_sig__,))
            c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('_ac_owner_enc',?)",
                      (__owner_enc__,))
            ensure_dispatch_schema(c)
            vault.migrate_tokens(c)
            ensure_collaboration_schema(c)
            c.execute(
                "UPDATE messages SET human_origin='relay' WHERE author_type='human' "
                "AND human_origin='' AND msg_id IN (SELECT result_msg_id FROM dispatch_attempts "
                "WHERE outcome_type='human_confirmed' AND COALESCE(result_msg_id,'')<>'')")
            ensure_artifacts_schema(c)
            rcols_m = {r[1] for r in c.execute("PRAGMA table_info(rooms)").fetchall()}
            if "mobile_private" not in rcols_m:
                c.execute("ALTER TABLE rooms ADD COLUMN mobile_private INTEGER NOT NULL DEFAULT 0")
            ensure_mobile_schema(c)
            delivery.schema(c)
            compose.schema(c)
            board_index.schema(c)
            from agentchat_lead_patrol import ensure_patrol_schema
            ensure_patrol_schema(c)
            if not c.execute(
                "SELECT 1 FROM meta WHERE key='guard_default_unlimited_v26272'"
            ).fetchone():
                c.execute(
                    "UPDATE agent_guards SET max_calls_hour=0, max_tokens_room=0 "
                    "WHERE max_calls_hour=30 AND max_tokens_room=120000")
                c.execute(
                    "INSERT OR REPLACE INTO meta(key,value) "
                    "VALUES('guard_default_unlimited_v26272','1')")
            if not c.execute(
                "SELECT 1 FROM meta WHERE key='bridge_limits_default_unlimited_v26290'"
            ).fetchone():
                bc_row = c.execute(
                    "SELECT value FROM meta WHERE key='bridge_cfgs'").fetchone()
                if bc_row and bc_row[0]:
                    try:
                        all_bc = json.loads(bc_row[0])
                    except ValueError:
                        all_bc = None
                    if isinstance(all_bc, dict):
                        changed_bc = False
                        for item in all_bc.values():
                            if not isinstance(item, dict):
                                continue
                            if item.get("hopLimit") == 8:
                                item["hopLimit"] = 0
                                changed_bc = True
                            if item.get("maxReply") == 1500:
                                item["maxReply"] = 0
                                changed_bc = True
                        if changed_bc:
                            c.execute(
                                "INSERT OR REPLACE INTO meta(key,value) VALUES('bridge_cfgs',?)",
                                (json.dumps(all_bc, ensure_ascii=False),))
                c.execute(
                    "INSERT OR REPLACE INTO meta(key,value) "
                    "VALUES('bridge_limits_default_unlimited_v26290','1')")

    # ---------- 迁移（幂等） ----------
    def migrate_legacy(self, legacy_dir):
        """只读读取旧 db.json 与 messages/*.jsonl，事务写入，幂等。"""
        if not legacy_dir or not os.path.isdir(legacy_dir):
            return {"migrated": False, "reason": "no legacy dir"}
        with self.lock:
            done = self.conn.execute(
                "SELECT value FROM meta WHERE key='legacy_migrated'"
            ).fetchone()
            if done:
                return {"migrated": False, "reason": "already migrated"}
            try:
                stats = {"rooms": 0, "agents": 0, "members": 0, "messages": 0}
                dbj_path = os.path.join(legacy_dir, "db.json")
                if os.path.isfile(dbj_path):
                    with open(dbj_path, "r", encoding="utf-8") as f:
                        old = json.load(f)
                    for r in old.get("rooms", []):
                        self.conn.execute(
                            "INSERT OR IGNORE INTO rooms(id,name,topic,"
                            "invite_code,dir,created_at) VALUES(?,?,?,?,?,?)",
                            (r.get("id"), r.get("name", ""), r.get("topic", ""),
                             r.get("inviteCode", ""), "",
                             r.get("createdAt", now_ms())))
                        stats["rooms"] += 1
                    for a in old.get("agents", []):
                        self.conn.execute(
                            "INSERT OR IGNORE INTO agents(id,name,token,"
                            "created_at) VALUES(?,?,?,?)",
                            (a.get("id"), a.get("name", ""),
                             vault.protect(self.conn, a.get("token", "")), a.get("createdAt", now_ms())))
                        stats["agents"] += 1
                        for rid in a.get("rooms", []):
                            self.conn.execute(
                                "INSERT OR IGNORE INTO room_members"
                                "(room_id,agent_id,role,last_read,room_token) "
                                "VALUES(?,?,?,0,?)",
                                (rid, a.get("id"), a.get("role", ""),
                                 vault.protect(self.conn,"rtok_" + secrets.token_hex(24))))
                            stats["members"] += 1
                        lr = a.get("lastRead", {}) or {}
                        for rid, seq in lr.items():
                            self.conn.execute(
                                "UPDATE room_members SET last_read=? "
                                "WHERE room_id=? AND agent_id=?",
                                (seq, rid, a.get("id")))
                msg_dir = os.path.join(legacy_dir, "messages")
                if os.path.isdir(msg_dir):
                    for fn in sorted(os.listdir(msg_dir)):
                        if not fn.endswith(".jsonl"):
                            continue
                        rid = fn[:-6]
                        with open(os.path.join(msg_dir, fn), "r",
                                  encoding="utf-8") as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    m = json.loads(line)
                                except ValueError:
                                    continue
                                self.conn.execute(
                                    "INSERT OR IGNORE INTO messages(msg_id,"
                                    "room_id,seq,author_type,author_id,"
                                    "author_name,text,mentions,reply_to,ts,"
                                    "simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                    (m.get("id"), m.get("roomId", rid),
                                     m.get("seq", 0), m.get("authorType", ""),
                                     m.get("authorId", ""),
                                     m.get("authorName", ""),
                                     m.get("text", ""),
                                     json.dumps(m.get("mentions", []),
                                                ensure_ascii=False),
                                     m.get("replyTo"), m.get("ts", 0),
                                     1 if m.get("simulated") else 0))
                                stats["messages"] += 1
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) "
                    "VALUES('legacy_migrated','1')")
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) "
                    "VALUES('legacy_migrated_at',?)", (str(now_ms()),))
                self.conn.commit()
                stats["migrated"] = True
                return stats
            except Exception as e:
                self.conn.rollback()
                raise

    # ---------- 房间 ----------
    def rooms(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id,name,topic,invite_code,dir,created_at,"
                "COALESCE(mode,''),COALESCE(archived,0),COALESCE(group_name,''),"
                "COALESCE(paused,0),COALESCE(draft_prompt,''),"
                "COALESCE(pinned,0),COALESCE(pinned_at,0),COALESCE(status,''),custom_mode,"
                "COALESCE(mobile_private,0) "
                "FROM rooms ORDER BY COALESCE(pinned,0) DESC, "
                "COALESCE(pinned_at,0) DESC, created_at").fetchall()
            counts = dict(self.conn.execute(
                "SELECT room_id,COUNT(*) FROM room_members "
                "GROUP BY room_id").fetchall())
        out = []
        for r in rows:
            d = dict(zip(("id", "name", "topic", "inviteCode", "dir",
                          "createdAt", "mode", "archived", "groupName",
                          "paused", "draftPrompt", "pinned", "pinnedAt",
                          "status"), r))
            d["archived"] = bool(d["archived"])
            d["paused"] = bool(d["paused"])
            d["pinned"] = bool(d["pinned"])
            d["count"] = counts.get(d["id"], 0)
            d["customMode"] = json.loads(r[14]) if r[14] else None
            d["mobilePrivate"] = bool(r[15])
            out.append(d)
        return out

    def room(self, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT id,name,topic,invite_code,dir,created_at,"
                "COALESCE(mode,''),COALESCE(archived,0),COALESCE(group_name,''),"
                "COALESCE(paused,0),COALESCE(draft_prompt,''),"
                "COALESCE(pinned,0),COALESCE(pinned_at,0),COALESCE(status,''),custom_mode,"
                "COALESCE(mobile_private,0) "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not r:
            return None
        d = dict(zip(("id", "name", "topic", "inviteCode", "dir",
                      "createdAt", "mode", "archived", "groupName",
                      "paused", "draftPrompt", "pinned", "pinnedAt",
                      "status"), r))
        d["archived"] = bool(d["archived"])
        d["paused"] = bool(d["paused"])
        d["pinned"] = bool(d["pinned"])
        d["customMode"] = json.loads(r[14]) if r[14] else None
        d["mobilePrivate"] = bool(r[15])
        return d

    def create_room(self, name, topic="", directory="", mode="", group_name="",
                    draft_prompt="", custom_mode=None, mobile_private=False):
        rid = "room_" + secrets.token_hex(6)
        code = secrets.token_hex(4).upper()
        mode = (mode or "").strip()[:30]
        group_name = (group_name or "").strip()[:40]
        draft_prompt = (draft_prompt or "").strip()[:20000]
        with self.lock:
            self.conn.execute(
                "INSERT INTO rooms(id,name,topic,invite_code,dir,created_at,"
                "mode,archived,group_name,paused,draft_prompt,custom_mode,mobile_private) "
                "VALUES(?,?,?,?,?,?,?,0,?,0,?,?,?)",
                (rid, name, topic, code, directory, now_ms(), mode, group_name,
                 draft_prompt, json.dumps(custom_mode, ensure_ascii=False) if custom_mode else "",
                 1 if mobile_private else 0))
            if (directory or "").strip():
                self.conn.execute(
                    "INSERT INTO room_dirs(id,room_id,path,label,sort,"
                    "created_at) VALUES(?,?,?,?,0,?)",
                    ("dir_" + secrets.token_hex(4), rid, directory.strip(),
                     "主目录", now_ms()))
            self.conn.commit()
        if (directory or "").strip():
            ensure_workspace_output_dirs(directory.strip())
        return self.room(rid)

    def set_room_mobile_private(self, rid, mobile_private):
        with self.lock:
            self.conn.execute(
                "UPDATE rooms SET mobile_private=? WHERE id=?",
                (1 if mobile_private else 0, rid))
            self.conn.commit()
        return self.room(rid)

    def is_room_paused(self, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT COALESCE(paused,0) FROM rooms WHERE id=?",
                (rid,)).fetchone()
        return bool(r and r[0])

    def _set_room_paused_in_tx(self, rid, paused):
        self.conn.execute(
            "UPDATE rooms SET paused=? WHERE id=?",
            (1 if paused else 0, rid))
        if paused and hasattr(self, "dispatch"):
            self.dispatch._invalidate_in_tx("room", rid=rid, reason="room_paused")
        return bool(paused)

    def set_room_paused(self, rid, paused):
        with self.lock:
            res = self._set_room_paused_in_tx(rid, paused)
            self.conn.commit()
        return res

    def set_room_draft(self, rid, draft):
        with self.lock:
            self.conn.execute(
                "UPDATE rooms SET draft_prompt=? WHERE id=?",
                ((draft or "").strip()[:20000], rid))
            self.conn.commit()
        return self.room(rid)

    def set_room_dir(self, rid, directory):
        with self.lock:
            self.conn.execute("UPDATE rooms SET dir=? WHERE id=?",
                              (directory, rid))
            self.conn.commit()
        if (directory or "").strip():
            ensure_workspace_output_dirs(directory.strip())

    # ---------- 目录结构（多目录，可增删改；变更即同步 primary 到 rooms.dir） ----------
    def dirs(self, rid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id,path,label,sort,created_at FROM room_dirs "
                "WHERE room_id=? ORDER BY sort,created_at", (rid,)).fetchall()
        return [{"id": r[0], "path": r[1], "label": r[2], "sort": r[3],
                 "createdAt": r[4]} for r in rows]

    def _sync_primary_dir(self, rid):
        """目录变更后，把第一个目录同步到 rooms.dir（bridge cwd 兼容旧契约）。"""
        first = self.conn.execute(
            "SELECT path FROM room_dirs WHERE room_id=? "
            "ORDER BY sort,created_at LIMIT 1", (rid,)).fetchone()
        self.conn.execute("UPDATE rooms SET dir=? WHERE id=?",
                          (first[0] if first else "", rid))

    def add_dir(self, rid, path, label="", *, commit=True):
        path = (path or "").strip()
        if not path:
            return None
        with self.lock:
            n = self.conn.execute(
                "SELECT COUNT(*) FROM room_dirs WHERE room_id=? AND path=?",
                (rid, path)).fetchone()[0]
            if n:
                return None  # 同目录不重复加
            did = "dir_" + secrets.token_hex(4)
            sort = (self.conn.execute(
                "SELECT COALESCE(MAX(sort),0) FROM room_dirs WHERE room_id=?",
                (rid,)).fetchone()[0] or 0) + 1
            self.conn.execute(
                "INSERT INTO room_dirs(id,room_id,path,label,sort,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (did, rid, path, (label or "").strip(), sort, now_ms()))
            self._sync_primary_dir(rid)
            if commit:
                self.conn.commit()
        ensure_workspace_output_dirs(path)
        return {"id": did, "path": path, "label": (label or "").strip()}

    def remove_dir(self, rid, dir_id):
        with self.lock:
            cur = self.conn.execute(
                "DELETE FROM room_dirs WHERE id=? AND room_id=?",
                (dir_id, rid))
            self._sync_primary_dir(rid)
            self.conn.commit()
        return cur.rowcount > 0

    def update_dir(self, dir_id, path=None, label=None):
        with self.lock:
            row = self.conn.execute(
                "SELECT room_id FROM room_dirs WHERE id=?",
                (dir_id,)).fetchone()
            if not row:
                return False
            if path is not None and path.strip():
                self.conn.execute("UPDATE room_dirs SET path=? WHERE id=?",
                                  (path.strip(), dir_id))
            if label is not None:
                self.conn.execute("UPDATE room_dirs SET label=? WHERE id=?",
                                  (label.strip(), dir_id))
            self._sync_primary_dir(row[0])
            self.conn.commit()
        if path is not None and path.strip():
            ensure_workspace_output_dirs(path.strip())
        return True

    # ---------- 任务列表（不限数量，持续追加，支持指派与状态） ----------
    def tasks(self, rid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id,text,done,created_by,created_at,done_at,"
                "COALESCE(assignee,''),COALESCE(status,'') "
                "FROM tasks WHERE room_id=? ORDER BY done,id DESC",
                (rid,)).fetchall()
        out = []
        for r in rows:
            done = bool(r[2])
            st = r[7] or ("done" if done else "todo")
            out.append({"id": r[0], "text": r[1], "done": done,
                        "createdBy": r[3], "createdAt": r[4], "doneAt": r[5],
                        "assignee": r[6] or "", "status": st})
        return out

    def task_by_id(self, task_id):
        with self.lock:
            r = self.conn.execute(
                "SELECT id,room_id,text,done,created_by,created_at,done_at,"
                "COALESCE(assignee,''),COALESCE(status,'') "
                "FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            return None
        done = bool(r[3])
        return {"id": r[0], "roomId": r[1], "text": r[2], "done": done,
                "createdBy": r[4], "createdAt": r[5], "doneAt": r[6],
                "assignee": r[7] or "",
                "status": r[8] or ("done" if done else "todo")}

    def add_task(self, rid, text, created_by="human", assignee=""):
        text = (text or "").strip()
        assignee = (assignee or "").strip()
        if not text:
            return None
        with self.lock:
            ts = now_ms()
            cur = self.conn.execute(
                "INSERT INTO tasks(room_id,text,done,created_by,created_at,"
                "assignee,status) VALUES(?,?,0,?,?,?,'todo')",
                (rid, text, created_by, ts, assignee))
            self.conn.commit()
        return {"id": cur.lastrowid, "roomId": rid, "text": text, "done": False,
                "createdBy": created_by, "createdAt": ts, "doneAt": None,
                "assignee": assignee, "status": "todo"}

    def toggle_task(self, task_id):
        with self.lock:
            r = self.conn.execute(
                "SELECT id,room_id,done FROM tasks WHERE id=?",
                (task_id,)).fetchone()
            if not r:
                return None
            new_done = 0 if r[2] else 1
            new_st = "done" if new_done else "todo"
            self.conn.execute(
                "UPDATE tasks SET done=?, done_at=?, status=? WHERE id=?",
                (new_done, now_ms() if new_done else None, new_st, task_id))
            self.conn.commit()
        return {"id": r[0], "roomId": r[1], "done": bool(new_done),
                "status": new_st}

    def update_task(self, task_id, assignee=None, status=None):
        with self.lock:
            r = self.conn.execute(
                "SELECT id,room_id,done,COALESCE(assignee,''),COALESCE(status,'') "
                "FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not r:
                return None
            new_assignee = r[3] if assignee is None else (assignee or "").strip()
            new_status = r[4] or ("done" if r[2] else "todo")
            new_done = r[2]
            if status in ("todo", "doing", "done"):
                new_status = status
                new_done = 1 if status == "done" else 0
            self.conn.execute(
                "UPDATE tasks SET assignee=?, status=?, done=?, done_at=? "
                "WHERE id=?",
                (new_assignee, new_status, new_done,
                 now_ms() if new_done else None, task_id))
            self.conn.commit()
        return {"id": r[0], "roomId": r[1], "done": bool(new_done),
                "assignee": new_assignee, "status": new_status}

    def delete_task(self, task_id):
        with self.lock:
            cur = self.conn.execute("DELETE FROM tasks WHERE id=?",
                                    (task_id,))
            self.conn.commit()
        return cur.rowcount > 0

    def clear_done_tasks(self, rid):
        with self.lock:
            cur = self.conn.execute(
                "DELETE FROM tasks WHERE room_id=? AND done=1", (rid,))
            self.conn.commit()
        return cur.rowcount

    # ---------- Token 监控、预算与防失控熔断 ----------
    def global_paused(self):
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='global_paused'").fetchone()
        return bool(r and r[0] == "1")

    def set_global_paused(self, paused):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) "
                "VALUES('global_paused',?)", ("1" if paused else "0",))
            if paused and hasattr(self, "dispatch"):
                self.dispatch._invalidate_in_tx("global", reason="global_paused")
            self.conn.commit()
        return bool(paused)

    def get_agent_guard(self, rid, aid):
        with self.lock:
            r = self.conn.execute(
                "SELECT paused,max_calls_hour,max_tokens_room "
                "FROM agent_guards WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
        if not r:
            return {"paused": False, "maxCallsHour": 0,
                    "maxTokensRoom": 0}
        return {"paused": bool(r[0]), "maxCallsHour": int(r[1]),
                "maxTokensRoom": int(r[2])}

    def set_agent_guard(self, rid, aid, paused=None, max_calls_hour=None,
                        max_tokens_room=None):
        cur = self.get_agent_guard(rid, aid)
        p = cur["paused"] if paused is None else bool(paused)
        mc = cur["maxCallsHour"] if max_calls_hour is None else max(0, int(max_calls_hour))
        mt = cur["maxTokensRoom"] if max_tokens_room is None else max(0, int(max_tokens_room))
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO agent_guards("
                "room_id,agent_id,paused,max_calls_hour,max_tokens_room) "
                "VALUES(?,?,?,?,?)", (rid, aid, 1 if p else 0, mc, mt))
            if p and hasattr(self, "dispatch"):
                self.dispatch._invalidate_in_tx("member", rid=rid, aid=aid, reason="agent_paused")
            self.conn.commit()
        return {"paused": p, "maxCallsHour": mc, "maxTokensRoom": mt}

    def record_usage(self, rid, aid, msg_seq=0, prompt_chars=0,
                     reply_chars=0, duration_ms=0, status="ok", *,
                     job="", attempt="", counters=None):
        from agentchat_meter import validate
        pc = max(0, int(prompt_chars or 0))
        rc = max(0, int(reply_chars or 0))
        # Original room cap uses a stable character estimate, even when
        # coverage changes. A client-supplied value cannot lower this guard.
        called = status in ("ok", "pass", "error", "timeout")
        est = int(round((pc + rc) * 0.7)) if called else 0
        with self.write_transaction() as c:
            if job or attempt:
                if not c.execute("""SELECT 1 FROM dispatch_attempts x JOIN dispatch_jobs j ON j.job_id=x.job_id
                        WHERE x.room_id=? AND x.agent_id=? AND x.job_id=? AND x.attempt_id=?
                        AND x.mode='headless_cli' AND x.started_at>0 AND j.trigger_seq=?""",
                        (rid,aid,job,attempt,int(msg_seq or 0))).fetchone():
                    raise ValueError("unknown_usage_attempt")
                old = c.execute("""SELECT l.est_tokens FROM attempt_usage u
                    JOIN usage_log l ON l.id=u.log_id WHERE u.attempt=?""",(attempt,)).fetchone()
                if old:
                    return old[0]
                if not called:
                    raise ValueError("invalid_usage_status")
            row = c.execute(
                "INSERT INTO usage_log(room_id,agent_id,msg_seq,prompt_chars,"
                "reply_chars,est_tokens,duration_ms,status,ts) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, aid, int(msg_seq or 0), pc, rc, est,
                 max(0, int(duration_ms or 0)), (status or "ok")[:32], now_ms()))
            if attempt:
                info = validate(counters) or {}
                c.execute("""INSERT INTO attempt_usage(attempt,log_id,source,tokens_in,tokens_out,cache_read,cache_write)
                       VALUES(?,?,?,?,?,?,?)""",(attempt,row.lastrowid,info.get("source"),info.get("input"),
                        info.get("output"),info.get("cacheRead"),info.get("cacheWrite")))
        return est

    def check_guard(self, rid, aid):
        gp = self.global_paused()
        rp = self.is_room_paused(rid) if rid else False
        g = self.get_agent_guard(rid, aid)
        since_1h = now_ms() - 3600 * 1000
        with self.lock:
            calls_1h = self.conn.execute(
                "SELECT COUNT(*) FROM usage_log WHERE room_id=? AND agent_id=? "
                "AND ts>=? AND status IN ('ok','pass','error','timeout')",
                (rid, aid, since_1h)).fetchone()[0] or 0
            tok_room = self.conn.execute(
                "SELECT COALESCE(SUM(est_tokens),0) FROM usage_log "
                "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()[0] or 0
        allowed = True
        reason = ""
        if gp:
            allowed, reason = False, "全局已熔断暂停（保护 token）"
        elif rp:
            allowed, reason = False, "当前对话已熔断暂停"
        elif g["paused"]:
            allowed, reason = False, "该 Agent 已手动暂停"
        elif g["maxCallsHour"] > 0 and calls_1h >= g["maxCallsHour"]:
            allowed, reason = False, "近1小时调用已达上限（%d/%d）" % (
                calls_1h, g["maxCallsHour"])
        elif g["maxTokensRoom"] > 0 and tok_room >= g["maxTokensRoom"]:
            allowed, reason = False, "本群估算 token 已达上限（%d/%d）" % (
                tok_room, g["maxTokensRoom"])
        return {
            "allowed": allowed, "reason": reason,
            "globalPaused": gp, "roomPaused": rp, "paused": g["paused"],
            "callsHour": calls_1h, "maxCallsHour": g["maxCallsHour"],
            "tokensRoom": tok_room, "maxTokensRoom": g["maxTokensRoom"],
        }

    def room_usage_summary(self, rid, members):
        since_1h = now_ms() - 3600 * 1000
        by_agent = {}
        alerts = []
        from agentchat_meter import summary
        room_tok = room_calls = room_pass = room_blocked = 0
        departed_calls = departed_tokens = 0
        metered = input_sum = output_sum = 0
        read_sum = write_sum = 0
        with self.lock:
            agg_rows = self.conn.execute(
                "SELECT agent_id, "
                "COALESCE(SUM(est_tokens),0), "
                "SUM(CASE WHEN status IN ('ok','pass','error','timeout') THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN status IN ('ok','pass','error','timeout') AND ts>=? THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN status LIKE 'blocked_%' THEN 1 ELSE 0 END), "
                "COUNT(u.tokens_in), SUM(u.tokens_in), SUM(u.tokens_out), "
                "CASE WHEN COUNT(u.tokens_in)=COUNT(u.cache_read) THEN SUM(u.cache_read) END, "
                "CASE WHEN COUNT(u.tokens_in)=COUNT(u.cache_write) THEN SUM(u.cache_write) END "
                "FROM usage_log l LEFT JOIN attempt_usage u ON u.log_id=l.id WHERE l.room_id=? GROUP BY l.agent_id",
                (since_1h, rid)).fetchall()
            last_rows = self.conn.execute(
                "SELECT agent_id, duration_ms FROM usage_log "
                "WHERE id IN (SELECT MAX(id) FROM usage_log "
                "WHERE room_id=? AND status IN ('ok','pass','error','timeout') AND duration_ms>0 "
                "GROUP BY agent_id)", (rid,)).fetchall()
            guard_rows = self.conn.execute(
                "SELECT agent_id,paused,max_calls_hour,max_tokens_room "
                "FROM agent_guards WHERE room_id=?", (rid,)).fetchall()
        agg_map = {r[0]: r[1:] for r in agg_rows}
        last_map = {r[0]: (r[1] or 0) for r in last_rows}
        g_map = {r[0]: {"paused": bool(r[1]), "maxCallsHour": int(r[2]),
                        "maxTokensRoom": int(r[3])} for r in guard_rows}
        # Historical spend belongs to the room even after a temporary
        # member leaves. Only the live roster can have controls or alerts.
        current = {m["id"] for m in members}
        for aid, totals in agg_map.items():
            tok, calls, _, pass_n, blocked_n, counted, tin, tout, read, write = totals
            room_tok += tok
            room_calls += calls
            room_pass += pass_n
            room_blocked += blocked_n
            if aid not in current:
                departed_calls += calls
                departed_tokens += tok
            if counted:
                metered += counted
                input_sum += tin
                output_sum += tout
                read_sum = read_sum + read if read_sum is not None and read is not None else None
                write_sum = write_sum + write if write_sum is not None and write is not None else None
        for m in members:
            aid = m["id"]
            g = g_map.get(aid) or {"paused": False, "maxCallsHour": 0,
                                   "maxTokensRoom": 0}
            tok, calls, calls_1h, pass_n, blocked_n, counted, tin, tout, read, write = (
                agg_map.get(aid) or (0, 0, 0, 0, 0, 0, None, None, None, None))
            tok = int(tok or 0)
            calls = int(calls or 0)
            calls_1h = int(calls_1h or 0)
            pass_n = int(pass_n or 0)
            blocked_n = int(blocked_n or 0)
            last_ms = int(last_map.get(aid) or 0)
            over_calls = g["maxCallsHour"] > 0 and calls_1h >= g["maxCallsHour"]
            over_tok = g["maxTokensRoom"] > 0 and tok >= g["maxTokensRoom"]
            over = over_calls or over_tok
            by_agent[aid] = {
                "calls": calls, "callsHour": calls_1h, "tokens": tok,
                "reportedUsage": summary(counted,tin,tout,read,write),
                "passCount": pass_n, "blockedCount": blocked_n,
                "lastMs": last_ms, "paused": g["paused"],
                "maxCallsHour": g["maxCallsHour"],
                "maxTokensRoom": g["maxTokensRoom"],
                "overBudget": over,
            }
            if over_calls:
                alerts.append("%s 近1小时调用达上限（%d/%d），已自动拦截" % (
                    m["name"], calls_1h, g["maxCallsHour"]))
            elif over_tok:
                alerts.append("%s 本群估算 token 达上限（%d/%d），已自动拦截" % (
                    m["name"], tok, g["maxTokensRoom"]))
        return {
            "roomTokens": room_tok, "roomCalls": room_calls,
            "reportedUsage": summary(metered,input_sum,output_sum,read_sum,write_sum),
            "roomPass": room_pass, "roomBlocked": room_blocked,
            "departedCalls": departed_calls, "departedTokens": departed_tokens,
            "byAgent": by_agent, "alerts": alerts,
        }

    def save_bridge_cfg(self, aid, cfg, rid=None, *, commit=True):
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='bridge_cfgs'").fetchone()
            try:
                all_cfg = json.loads(r[0]) if r else {}
            except ValueError:
                all_cfg = {}
            key = ("%s:%s" % (rid, aid)) if rid else aid
            all_cfg[key] = cfg
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) "
                "VALUES('bridge_cfgs',?)",
                (json.dumps(all_cfg, ensure_ascii=False),))
            if commit:
                self.conn.commit()

    def disable_bridge_wake(self, rid=None, aid=None):
        """Mirror a manual stop in the auto-wake policy, including global stops."""
        with self.write_transaction() as c:
            settings = self.get_bridge_cfgs()
            changed = False
            for key, cfg in settings.items():
                space, _, agent = key.rpartition(":")
                if (rid and space!=rid) or (aid and agent!=aid):
                    continue
                if isinstance(cfg, dict) and cfg.get("autoStart"):
                    cfg["autoStart"] = False
                    changed = True
            if changed:
                c.execute("UPDATE meta SET value=? WHERE key='bridge_cfgs'",
                          (json.dumps(settings,ensure_ascii=False),))

    def get_bridge_cfgs(self, rid=None):
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='bridge_cfgs'").fetchone()
        try:
            all_cfg = json.loads(r[0]) if r else {}
        except ValueError:
            all_cfg = {}
        if not rid:
            return all_cfg
        out = {}
        for m in self.members(rid):
            aid = m["id"]
            scoped = all_cfg.get("%s:%s" % (rid, aid))
            if scoped is not None:
                out[aid] = scoped
            elif aid in all_cfg:
                out[aid] = all_cfg[aid]
        return out

    def remove_member(self, rid, aid, *, wait_for_tasks=False):
        with self.lock, self.conn:
            if wait_for_tasks:
                if self.collaboration.waiting_for_member(rid, aid) or self.conn.execute(
                        "SELECT 1 FROM dispatch_jobs WHERE room_id=? AND agent_id=? "
                        "AND collaboration_kind NOT IN ('discussion','plan') "
                        "AND status IN ('pending','active','sent_unknown') LIMIT 1", (rid, aid)).fetchone():
                    return False
            self.collaboration.before_remove(rid, aid)
            self.conn.execute("DELETE FROM provider_holds WHERE room_id=? AND agent_id=?", (rid,aid))
            self.conn.execute("DELETE FROM member_connections WHERE room_id=? AND agent_id=?", (rid, aid))
            cur = self.conn.execute(
                "DELETE FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid))
        return cur.rowcount > 0

    def edit_wizard_member(self, rid, aid, body):
        def field(name, maximum):
            value = body.get(name)
            return value.strip()[:maximum] if isinstance(value, str) else ""

        name, role = field("name", 80), field("role", 80)
        client, model = field("clientType", 40), field("model", 80)
        mode, handoff = body.get("listenMode"), body.get("pushHandoff")
        if not name or not role or mode not in ("headless_cli", "window_push", "long_poll"):
            raise CollaborationError("请填写名称、角色并选择接入模式")
        if mode == "window_push" and handoff not in ("text", "terminal"):
            raise CollaborationError("请选择模式 B 的接入能力")
        with self.lock, self.conn:
            member = next((m for m in self.members(rid) if m["id"] == aid), None)
            if not member:
                raise CollaborationError("成员已移除", 404)
            if body.get("memberConfigVer") != member["memberConfigVer"]:
                raise CollaborationError("成员配置有更新，请刷新后再改", 409)
            if self.collaboration.waiting_for_member(rid, aid) or self.conn.execute(
                    "SELECT 1 FROM dispatch_jobs WHERE room_id=? AND agent_id=? "
                    "AND (status IN ('active','sent_unknown') OR (status='pending' "
                    "AND collaboration_kind NOT IN ('discussion','plan'))) LIMIT 1", (rid, aid)).fetchone():
                raise CollaborationError("成员有在途或待核实的任务，请先处理", 409)
            old_cli = self.get_bridge_cfgs(rid).get(aid) or {}
            self.conn.execute(
                "UPDATE room_members SET display_name=?,role=?,client_type=?,model=?,conv_title=?,"
                "member_config_ver=member_config_ver+1 WHERE room_id=? AND agent_id=?",
                (name, role, client, model, field("convTitle", 120), rid, aid))
            code, resp = self.dispatch.configure_member_listen(
                rid, aid, listen_mode=mode, push_handoff=handoff if mode == "window_push" else None,
                strategy="force_abort_switch", poll_timeout=body.get("pollTimeout"),
                rotate_token=(client != member["clientType"] or handoff != member["pushHandoff"]),
                commit=False)
            if code != 200:
                raise CollaborationError(resp.get("error") or "成员配置无法保存", code)
            if client != member["clientType"]:
                self.conn.execute(
                    "UPDATE room_members SET target_hwnd=0,target_pid=0,target_proc_ctime=0,"
                    "target_process='',target_title_hint='' WHERE room_id=? AND agent_id=?", (rid, aid))
                preset, cmd = CLI_CLIENT_PRESETS.get(client, ("", ""))
                self.save_bridge_cfg(aid, {**old_cli, "preset": preset, "cmd": cmd}, rid=rid, commit=False)
            return next(m for m in self.members(rid) if m["id"] == aid)

    def update_room(self, rid, name=None, topic=None, mode=None, group_name=None,
                    status=None, pinned=None, custom_mode=None):
        with self.lock:
            r = self.conn.execute(
                "SELECT name,topic,COALESCE(mode,''),COALESCE(group_name,''),"
                "COALESCE(status,''),COALESCE(pinned,0),COALESCE(pinned_at,0) "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
            if not r:
                return None
            n = (name.strip()[:60] if isinstance(name, str) and name.strip() else r[0])
            t = (topic.strip()[:200] if isinstance(topic, str) else r[1])
            m = (mode.strip()[:30] if isinstance(mode, str) else r[2])
            g = (group_name.strip()[:40] if isinstance(group_name, str) else r[3])
            st = (status.strip()[:20] if isinstance(status, str) else r[4])
            pin = r[5] if pinned is None else (1 if pinned else 0)
            pat = r[6] if pinned is None else (now_ms() if pinned else 0)
            self.conn.execute(
                "UPDATE rooms SET name=?, topic=?, mode=?, group_name=?, "
                "status=?, pinned=?, pinned_at=? WHERE id=?",
                (n, t, m, g, st, pin, pat, rid))
            if custom_mode is not None:
                self.conn.execute("UPDATE rooms SET custom_mode=? WHERE id=?",
                                  (json.dumps(custom_mode, ensure_ascii=False), rid))
            self.conn.commit()
        return self.room(rid)

    def set_room_pinned(self, rid, pinned):
        with self.lock:
            cur = self.conn.execute(
                "UPDATE rooms SET pinned=?, pinned_at=? WHERE id=?",
                (1 if pinned else 0, now_ms() if pinned else 0, rid))
            self.conn.commit()
        return cur.rowcount > 0

    def set_room_status(self, rid, status):
        st = (status or "").strip()[:20]
        if st not in ("", "done", "ended", "active"):
            st = ""
        with self.lock:
            cur = self.conn.execute(
                "UPDATE rooms SET status=? WHERE id=?", (st, rid))
            self.conn.commit()
        return cur.rowcount > 0

    def ended_room_ids(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id FROM rooms WHERE COALESCE(status,'')='ended'"
            ).fetchall()
        return {r[0] for r in rows}

    def is_room_ended(self, rid):
        if not rid:
            return False
        with self.lock:
            r = self.conn.execute(
                "SELECT COALESCE(status,'') FROM rooms WHERE id=?",
                (rid,)).fetchone()
        return bool(r and r[0] == "ended")

    def room_stats_map(self, *, exact_messages=True):
        """一次性查出所有房间的消息数（或是否有消息）、任务数/未完成数、成员ID列表（供侧栏状态徽章使用）。"""
        with self.lock:
            if exact_messages:
                msg_cnt = dict(self.conn.execute(
                    "SELECT room_id, COUNT(*) FROM messages GROUP BY room_id"
                ).fetchall())
            else:
                # 侧栏状态仅需判断 msg_count > 0；按空间用索引点查首条记录，避免海量消息全表扫描
                msg_cnt = dict(self.conn.execute(
                    "SELECT id, EXISTS(SELECT 1 FROM messages m WHERE m.room_id=rooms.id) FROM rooms"
                ).fetchall())
            task_tot = {}
            task_undone = {}
            for rid, tot, und in self.conn.execute(
                "SELECT room_id, COUNT(*), SUM(CASE WHEN done=0 THEN 1 ELSE 0 END) "
                "FROM tasks GROUP BY room_id"
            ).fetchall():
                task_tot[rid] = tot or 0
                task_undone[rid] = und or 0
            mem_ids = {}
            for rid, aid in self.conn.execute(
                "SELECT room_id, agent_id FROM room_members"
            ).fetchall():
                mem_ids.setdefault(rid, []).append(aid)
        return msg_cnt, task_tot, task_undone, mem_ids

    def set_room_archived(self, rid, archived):
        with self.lock:
            cur = self.conn.execute(
                "UPDATE rooms SET archived=? WHERE id=?",
                (1 if archived else 0, rid))
            self.conn.commit()
        return cur.rowcount > 0

    def get_prefs(self):
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='ui_prefs'").fetchone()
        try:
            return json.loads(r[0]) if r else {}
        except ValueError:
            return {}

    def save_prefs(self, patch):
        with self.lock:
            cur = self.get_prefs()
            if isinstance(patch, dict):
                cur.update(patch)
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('ui_prefs',?)",
                (json.dumps(cur, ensure_ascii=False),))
            self.conn.commit()
        return cur

    def delete_room(self, rid):
        with self.write_transaction():
            exists = self.conn.execute("SELECT 1 FROM rooms WHERE id=?", (rid,)).fetchone()
            if not exists:
                return False
            # Delete child tables before parent rows so PRAGMA foreign_keys=ON never fails
            # and no orphan records remain across dispatch, artifacts, collaboration, or mobile.
            self.conn.execute(
                "DELETE FROM work_checks WHERE decision_id IN "
                "(SELECT id FROM work_decisions WHERE room_id=?)", (rid,))
            self.conn.execute("DELETE FROM work_decisions WHERE room_id=?", (rid,))
            self.conn.execute(
                "DELETE FROM work_submissions WHERE version_id IN "
                "(SELECT id FROM work_versions WHERE artifact_id IN "
                "(SELECT id FROM work_artifacts WHERE room_id=?))", (rid,))
            self.conn.execute(
                "DELETE FROM work_current_versions WHERE artifact_id IN "
                "(SELECT id FROM work_artifacts WHERE room_id=?)", (rid,))
            self.conn.execute(
                "DELETE FROM work_versions WHERE artifact_id IN "
                "(SELECT id FROM work_artifacts WHERE room_id=?)", (rid,))
            self.conn.execute("DELETE FROM work_registration_requests WHERE room_id=?", (rid,))
            self.conn.execute("DELETE FROM work_artifacts WHERE room_id=?", (rid,))
            self.conn.execute(
                "DELETE FROM pipeline_steps WHERE pipeline_id IN "
                "(SELECT pipeline_id FROM room_pipelines WHERE room_id=?)", (rid,))
            self.conn.execute("DELETE FROM room_pipelines WHERE room_id=?", (rid,))
            self.conn.execute(
                "DELETE FROM run_receipts WHERE job IN "
                "(SELECT job_id FROM dispatch_jobs WHERE room_id=?)", (rid,))
            self.conn.execute("DELETE FROM attempt_usage WHERE log_id IN (SELECT id FROM usage_log WHERE room_id=?)", (rid,))
            self.conn.execute("DELETE FROM provider_holds WHERE room_id=?", (rid,))
            self.conn.execute("DELETE FROM dispatch_attempts WHERE room_id=?", (rid,))
            self.conn.execute("DELETE FROM dispatch_jobs WHERE room_id=?", (rid,))
            self.conn.execute("DELETE FROM final_delivery_records WHERE room_id=?", (rid,))
            self.conn.execute(
                "DELETE FROM notified WHERE msg_id IN "
                "(SELECT msg_id FROM messages WHERE room_id=?)", (rid,))
            for table in (
                "room_collaboration", "collaboration_receipts", "collaboration_assignments",
                "evidence_rounds", "change_requests", "workflow_gate_exclusions",
                "workflow_plans", "review_jobs", "review_runs", "message_routing",
                "message_requests", "task_decisions", "member_connections",
                "mobile_operations", "mobile_audit",
                "mobile_preview_reads", "mobile_uploads",
                "memory_entries", "context_assembly_logs", "job_memory_choices",
                "room_members", "messages", "tasks", "room_dirs",
                # Deleting messages/tasks/directories can bump the mobile version triggers.
                "agent_guards", "usage_log", "mobile_room_versions",
            ):
                self.conn.execute(f"DELETE FROM {table} WHERE room_id=?", (rid,))
            self.conn.execute("DELETE FROM route_notes WHERE room=?", (rid,))
            self.conn.execute("DELETE FROM run_options WHERE room=?", (rid,))
            cur = self.conn.execute("DELETE FROM rooms WHERE id=?", (rid,))
            return cur.rowcount > 0

    def get_checkpoint(self, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT COALESCE(checkpoint_seq,0),COALESCE(checkpoint_summary,'') "
                "FROM rooms WHERE id=?", (rid,)).fetchone()
        if not r:
            return {"seq": 0, "summary": ""}
        return {"seq": int(r[0] or 0), "summary": r[1] or ""}

    def set_checkpoint(self, rid, seq, summary):
        with self.lock:
            self.conn.execute(
                "UPDATE rooms SET checkpoint_seq=?, checkpoint_summary=? WHERE id=?",
                (int(seq or 0), (summary or "").strip()[:2000], rid))
            self.conn.commit()
        return self.get_checkpoint(rid)

    def search_messages(self, rid, query, limit=80):
        q = (query or "").strip()
        if not q:
            return []
        from agentchat_adjudication import sealed_message_ids
        with self.lock:
            sealed_mids = sealed_message_ids(self.conn, rid)
            rows = self.conn.execute(
                "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),'',human_origin FROM messages "
                "WHERE room_id=? AND text LIKE ? ORDER BY seq DESC LIMIT ?",
                (rid, "%" + q + "%", min(200, int(limit or 80)))).fetchall()
        return [self._row2msg(r) for r in rows if r[0] not in sealed_mids]

    def rooms_with_dirs(self):
        """rooms 列表带 dirs（供 human/state 使用）。"""
        with self.lock:
            all_dirs = {}
            for row in self.conn.execute(
                    "SELECT id,room_id,path,label,sort,created_at "
                    "FROM room_dirs ORDER BY sort,created_at").fetchall():
                all_dirs.setdefault(row[1], []).append(
                    {"id": row[0], "path": row[2], "label": row[3],
                     "sort": row[4], "createdAt": row[5]})
        return all_dirs



    def rotate_invite_code(self, rid):
        code = secrets.token_hex(4).upper()
        with self.lock:
            self.conn.execute("UPDATE rooms SET invite_code=? WHERE id=?",
                              (code, rid))
            self.conn.commit()
        return self.room(rid)

    def room_id_by_code(self, code):
        with self.lock:
            r = self.conn.execute(
                "SELECT id FROM rooms WHERE invite_code=?",
                (code,)).fetchone()
        return r[0] if r else None

    # ---------- 成员 ----------
    def members(self, rid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT a.id,COALESCE(NULLIF(m.display_name,''),a.name),m.role,m.last_read,"
                "COALESCE(m.client_type,''),COALESCE(m.conv_title,''),"
                "COALESCE(m.model,''),"
                "COALESCE(m.listen_mode,'unconfirmed'),COALESCE(m.draining_to_mode,''),"
                "COALESCE(m.drain_deadline_at,0),COALESCE(m.member_config_ver,1),"
                "COALESCE(m.token_ver,1),COALESCE(m.trigger_policy,'mention'),"
                "COALESCE(m.is_lead,0),COALESCE(m.push_policy,'manual_alert'),"
                "COALESCE(m.poll_timeout,55),COALESCE(m.cli_allow_edit,0),"
                "COALESCE(m.cli_allow_exec,0),m.push_handoff,COALESCE(m.target_title_hint,'') "
                "FROM room_members m JOIN agents a ON a.id=m.agent_id "
                "WHERE m.room_id=? ORDER BY a.created_at", (rid,)).fetchall()
        return [{"id": r[0], "name": r[1], "role": r[2], "lastRead": r[3],
                 "clientType": r[4] or "", "convTitle": r[5] or "",
                 "model": r[6] or "",
                 "listenMode": r[7] or "unconfirmed",
                 "drainingToMode": r[8] or "",
                 "drainDeadlineAt": int(r[9] or 0),
                 "memberConfigVer": int(r[10] or 1),
                 "tokenVer": int(r[11] or 1),
                 "triggerPolicy": r[12] or "mention",
                 "isLead": bool(r[13]),
                 "pushPolicy": r[14] or "manual_alert",
                 "pollTimeout": int(r[15] or 55),
                 "cliAllowEdit": bool(r[16]),
                 "cliAllowExec": bool(r[17]), "pushHandoff": r[18] or "",
                 "targetTitleHint": r[19] or ""}
                for r in rows]

    def set_member_client(self, rid, aid, client_type=None, conv_title=None,
                          model=None, *, commit=True):
        with self.lock:
            r = self.conn.execute(
                "SELECT COALESCE(client_type,''),COALESCE(conv_title,''),"
                "COALESCE(model,'') "
                "FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
            if not r:
                return False
            ct = r[0] if client_type is None else (client_type or "").strip()[:40]
            cv = r[1] if conv_title is None else (conv_title or "").strip()[:120]
            md = r[2] if model is None else (model or "").strip()[:80]
            self.conn.execute(
                "UPDATE room_members SET client_type=?, conv_title=?, model=? "
                "WHERE room_id=? AND agent_id=?", (ct, cv, md, rid, aid))
            if commit:
                self.conn.commit()
        return True

    def agents(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id,name,created_at FROM agents "
                "ORDER BY created_at").fetchall()
            members = self.conn.execute(
                "SELECT agent_id,room_id,role FROM room_members").fetchall()
        rooms_of = {}
        for aid, rid, role in members:
            rooms_of.setdefault(aid, []).append({"roomId": rid, "role": role})
        return [{"id": r[0], "name": r[1], "createdAt": r[2],
                 "rooms": rooms_of.get(r[0], [])} for r in rows]

    def upsert_agent(self, name, role=None, rid=None, claim_token=None,
                     from_pair=False, *, commit=True):
        """空间级独立身份与凭据签发：
        - 默认不同空间同名成员拥有独立 agentId 与独立 room_token，禁止仅凭 name 跨群复用或回传旧 token；
        - 如需跨空间（或同空间重连）复用同一 Agent 身份，必须提供有效的 claim_token 证明持有权；
        - 人类端在本空间内编辑/重复邀请同名成员（from_pair=False）时仅复用本空间既有成员槽位。
        返回 (agent, created, member_created)。
        """
        claim_token = (claim_token or "").strip()
        with self.lock:
            created = False
            member_created = False
            aid = None
            if claim_token:
                claimed, code, err = self.resolve_token(claim_token)
                if not claimed or code != 200:
                    raise PermissionError(err or "claimToken 无效")
                aid = claimed["id"]
                if rid:
                    conflict = self.conn.execute(
                        "SELECT a.id FROM room_members m "
                        "JOIN agents a ON a.id=m.agent_id "
                        "WHERE m.room_id=? AND LOWER(a.name)=LOWER(?) AND a.id<>?",
                        (rid, name, aid)).fetchone()
                    if conflict:
                        raise ValueError("该空间已存在同名成员，请更换显示名称")
            elif rid:
                same_room = self.conn.execute(
                    "SELECT a.id FROM room_members m "
                    "JOIN agents a ON a.id=m.agent_id "
                    "WHERE m.room_id=? AND LOWER(a.name)=LOWER(?)",
                    (rid, name)).fetchone()
                if same_room:
                    if from_pair:
                        raise ValueError(
                            "该空间已存在同名成员，请更换名称或携带 claimToken 证明身份持有权")
                    aid = same_room[0]

            if not aid:
                aid = "agt_" + secrets.token_hex(6)
                legacy_tok = vault.fingerprint(secrets.token_hex(24))
                # 新创建的身份默认禁用全局 legacy token（仅使用空间级 room_token），且不留明文
                self.conn.execute(
                    "INSERT INTO agents(id,name,token,token_disabled,created_at) "
                    "VALUES(?,?,?,1,?)", (aid, name, legacy_tok, now_ms()))
                created = True

            out_token = None
            if rid:
                cur_rm = self.conn.execute(
                    "SELECT COALESCE(room_token,'') FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if cur_rm is None:
                    out_token = "rtok_" + secrets.token_hex(24)
                    lead_flag = 1 if _is_default_lead_role(role) else 0
                    self.conn.execute(
                        "INSERT INTO room_members("
                        "room_id,agent_id,role,last_read,room_token,listen_mode,is_lead) "
                        "VALUES(?,?,?,0,?,'long_poll',?)",
                        (rid, aid, role or "", vault.protect(self.conn,out_token), lead_flag))
                    member_created = True
                else:
                    out_token = vault.reveal(self.conn,cur_rm[0])
                    if not out_token:
                        out_token = "rtok_" + secrets.token_hex(24)
                        self.conn.execute(
                            "UPDATE room_members SET room_token=? "
                            "WHERE room_id=? AND agent_id=?",
                            (vault.protect(self.conn,out_token), rid, aid))
                    if role:
                        self.conn.execute(
                            "UPDATE room_members SET role=? "
                            "WHERE room_id=? AND agent_id=?",
                            (role, rid, aid))
            else:
                # 兼容无房间的极少数旧接口：启用一个单实例 token
                out_token = secrets.token_hex(24)
                self.conn.execute(
                    "UPDATE agents SET token=?, token_disabled=0 WHERE id=?",
                    (vault.protect(self.conn, out_token), aid))
            if commit:
                self.conn.commit()
        return {"id": aid, "token": out_token}, created, member_created

    def resolve_token(self, token, rid=None):
        """校验空间级 room_token 或未禁用的历史旧 token。
        返回 (agent_dict_or_None, http_status, error_msg)。
        """
        tok = (token or "").strip()
        if not tok:
            return None, 401, "token 无效"
        with self.lock:
            rm = self.conn.execute(
                "SELECT m.room_id,a.id,a.name,m.listen_mode,m.push_handoff "
                "FROM room_members m JOIN agents a ON a.id=m.agent_id "
                "WHERE m.room_token=? AND m.room_token<>''",
                (vault.fingerprint(tok),)).fetchone()
            if rm:
                scoped_rid, aid, name, mode, handoff = rm
                if mode == "window_push" and handoff == "text":
                    return None, 403, "本成员仅接受人工转交"
                if rid and rid != scoped_rid:
                    return None, 403, "该空间凭据无权访问其他空间"
                return {
                    "id": aid, "name": name,
                    "scopedRoom": scoped_rid, "tokenKind": "room",
                }, 200, ""
            leg = self.conn.execute(
                "SELECT id, name FROM agents "
                "WHERE token=? AND token<>'' AND COALESCE(token_disabled,0)=0",
                (vault.fingerprint(tok),)).fetchone()
            if leg:
                if rid and self.conn.execute(
                        "SELECT 1 FROM room_members WHERE room_id=? AND agent_id=? "
                        "AND listen_mode='window_push' AND push_handoff='text'", (rid, leg[0])).fetchone():
                    return None, 403, "本成员仅接受人工转交"
                return {
                    "id": leg[0], "name": leg[1],
                    "scopedRoom": None, "tokenKind": "legacy",
                }, 200, ""
        return None, 401, "token 无效"

    def agent_by_token(self, token, rid=None):
        ag, code, _ = self.resolve_token(token, rid=rid)
        return ag if code == 200 else None

    def agent_token(self, aid, rid=None):
        """取 agent 在指定空间的 room_token（桌面端托管 bridge 与唤醒引导词使用）。"""
        with self.lock:
            if rid:
                r = self.conn.execute(
                    "SELECT COALESCE(room_token,''),listen_mode,push_handoff FROM room_members "
                    "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
                if r is not None:
                    if r[1] == "window_push" and r[2] == "text":
                        return ""
                    if r[0]:
                        return vault.reveal(self.conn,r[0])
                    nt = "rtok_" + secrets.token_hex(24)
                    self.conn.execute(
                        "UPDATE room_members SET room_token=? "
                        "WHERE room_id=? AND agent_id=?", (vault.protect(self.conn,nt), rid, aid))
                    self.conn.commit()
                    return nt
                return None  # Never substitute a credential from a different space.
            r2 = self.conn.execute(
                "SELECT m.room_token FROM room_members m "
                "WHERE m.agent_id=? AND COALESCE(m.room_token,'')<>'' "
                "LIMIT 1", (aid,)).fetchone()
            if r2 and r2[0]:
                return vault.reveal(self.conn,r2[0])
            r = self.conn.execute(
                "SELECT token FROM agents WHERE id=? AND COALESCE(token_disabled,0)=0",
                (aid,)).fetchone()
            return vault.reveal(self.conn, r[0]) if r else None

    def rotate_member_token(self, rid, aid, disable_global=False):
        """轮换单个空间成员的空间级凭据并递增 token_ver。
        默认不静默禁用 agents.token 历史全局凭据，避免伤及同一成员所在的其他空间。"""
        with self.lock:
            r = self.conn.execute(
                "SELECT 1 FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
            if not r:
                return None
            new_rtok = "rtok_" + secrets.token_hex(24)
            self.conn.execute(
                "UPDATE room_members SET room_token=?, token_ver=COALESCE(token_ver,1)+1 "
                "WHERE room_id=? AND agent_id=?", (vault.protect(self.conn,new_rtok), rid, aid))
            if disable_global:
                self.conn.execute(
                    "UPDATE agents SET token=?, token_disabled=1 WHERE id=?",
                    (vault.fingerprint(secrets.token_hex(24)), aid))
            self.conn.commit()
        return new_rtok

    def rotate_all_legacy_tokens(self, rid=None):
        """一键轮换已迁移旧库凭据：为目标空间（或全库）重新签发空间级凭据并禁用旧全局 token。"""
        rotated = []
        with self.lock:
            if rid:
                rows = self.conn.execute(
                    "SELECT room_id, agent_id FROM room_members WHERE room_id=?",
                    (rid,)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT room_id, agent_id FROM room_members").fetchall()
            for r_id, a_id in rows:
                nt = "rtok_" + secrets.token_hex(24)
                self.conn.execute(
                    "UPDATE room_members SET room_token=? "
                    "WHERE room_id=? AND agent_id=?", (vault.protect(self.conn,nt), r_id, a_id))
                self.conn.execute(
                    "UPDATE agents SET token=?, token_disabled=1 WHERE id=?",
                    (vault.fingerprint(secrets.token_hex(24)), a_id))
                rotated.append({"roomId": r_id, "agentId": a_id, "token": nt})
            if not rid:
                self.conn.execute(
                    "UPDATE agents SET token=?, token_disabled=1 "
                    "WHERE COALESCE(token_disabled,0)=0",
                    (vault.fingerprint(secrets.token_hex(24)),))
            self.conn.commit()
        return rotated

    def agent_room_ids(self, aid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT room_id FROM room_members WHERE agent_id=?",
                (aid,)).fetchall()
        return [r[0] for r in rows]

    # ---------- 预设角色（可保存自定义，持久化） ----------
    def preset_roles(self):
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='preset_roles'").fetchone()
        try:
            extra = json.loads(r[0]) if r else []
        except ValueError:
            extra = []
        out = list(PRESET_ROLES)
        for x in extra:
            if x and x not in out:
                out.append(x)
        return out

    def add_preset_role(self, role):
        role = (role or "").strip()
        if not role or role in PRESET_ROLES:
            return
        with self.lock:
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key='preset_roles'").fetchone()
            try:
                extra = json.loads(r[0]) if r else []
            except ValueError:
                extra = []
            if role not in extra:
                extra.append(role)
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) "
                    "VALUES('preset_roles',?)",
                    (json.dumps(extra, ensure_ascii=False),))
                self.conn.commit()

    def agent_room_role(self, aid, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT role FROM room_members WHERE room_id=? AND agent_id=?",
                (rid, aid)).fetchone()
            member = r is not None
        return member, (r[0] if r else "")

    def agent_room_last_read(self, aid, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT last_read FROM room_members "
                "WHERE room_id=? AND agent_id=?", (rid, aid)).fetchone()
        return (r[0] or 0) if r else 0

    def touch_last_read(self, aid, rid, seq):
        if seq:
            with self.lock:
                self.conn.execute(
                    "UPDATE room_members SET last_read=MAX(last_read,?) "
                    "WHERE room_id=? AND agent_id=?", (seq, rid, aid))
                self.conn.commit()

    # ---------- 消息 ----------
    def max_seq(self, rid):
        with self.lock:
            r = self.conn.execute(
                "SELECT MAX(seq) FROM messages WHERE room_id=?",
                (rid,)).fetchone()
        return r[0] or 0

    def messages_after(self, rid, after=0, limit=PAGE_SIZE):
        with self.lock:
            rows = self.conn.execute(
                "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),"
                "COALESCE(thought,''),human_origin "
                "FROM messages WHERE room_id=? AND seq>? ORDER BY seq LIMIT ?",
                (rid, after, limit)).fetchall()
        return [self._row2msg(r) for r in rows]

    def messages_before(self, rid, before, limit=100):
        with self.lock:
            rows = self.conn.execute(
                "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),"
                "COALESCE(thought,''),human_origin "
                "FROM messages WHERE room_id=? AND seq<? ORDER BY seq DESC LIMIT ?",
                (rid, before, limit)).fetchall()
        return [self._row2msg(r) for r in reversed(rows)]

    def pinned_messages(self, rid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),"
                "COALESCE(thought,''),human_origin "
                "FROM messages WHERE room_id=? AND pinned=1 ORDER BY seq DESC LIMIT 20",
                (rid,)).fetchall()
        return [self._row2msg(r) for r in rows]

    def toggle_pin(self, rid, msg_id):
        with self.lock:
            r = self.conn.execute(
                "SELECT COALESCE(pinned,0) FROM messages WHERE room_id=? AND msg_id=?",
                (rid, msg_id)).fetchone()
            if not r:
                return None
            nv = 0 if r[0] else 1
            self.conn.execute(
                "UPDATE messages SET pinned=? WHERE room_id=? AND msg_id=?",
                (nv, rid, msg_id))
            self.conn.commit()
        return bool(nv)

    def delete_message(self, rid, msg_id):
        with self.lock:
            r = self.conn.execute(
                "SELECT msg_id, seq, author_type, text FROM messages WHERE room_id=? AND msg_id=?",
                (rid, msg_id)).fetchone()
            if not r:
                return None
            self.collaboration.protect_evidence(rid, msg_id)
            self.conn.execute(
                "DELETE FROM messages WHERE room_id=? AND msg_id=?",
                (rid, msg_id))
            self.conn.execute(
                "UPDATE messages SET reply_to='' WHERE room_id=? AND reply_to=?",
                (rid, msg_id))
            if hasattr(self, "dispatch"):
                self.dispatch._invalidate_in_tx("message", trigger_msg_id=msg_id, reason="msg_recalled")
            self.conn.commit()
        return {"id": r[0], "seq": r[1], "authorType": r[2], "text": r[3]}

    @staticmethod
    def _row2msg(r):
        try:
            mentions = json.loads(r[7] or "[]")
        except ValueError:
            mentions = []
        thought_raw = r[13] if len(r) > 13 else ""
        thought_val = None
        if thought_raw:
            try:
                thought_val = json.loads(thought_raw)
            except ValueError:
                thought_val = {"summary": str(thought_raw), "steps": [], "durationSec": 0}
        human_origin = r[14] if len(r) > 14 else ""
        if not human_origin and r[3] == "human" and r[4] == "human" and not r[10]:
            human_origin = "authored"
        return {"id": r[0], "roomId": r[1], "seq": r[2],
                "authorType": r[3], "authorId": r[4], "authorName": r[5],
                "text": r[6], "mentions": mentions, "replyTo": r[8],
                "ts": r[9], "simulated": bool(r[10]), "hop": r[11] or 0,
                "pinned": bool(r[12]) if len(r) > 12 else False,
                "thought": thought_val, "humanOrigin": human_origin}

    def _hop_for(self, rid, reply_to, author_type, hop):
        """计算一条消息的接力深度：人类/系统发言恒为 0；
        Agent 回复某条消息时 = 被回复消息 hop + 1（找不到则 0）。"""
        if hop is not None:
            try:
                return max(0, int(hop))
            except (TypeError, ValueError):
                return 0
        if author_type != "agent" or not reply_to:
            return 0
        r = self.conn.execute(
            "SELECT hop FROM messages WHERE msg_id=? AND room_id=?",
            (reply_to, rid)).fetchone()
        return (r[0] or 0) + 1 if r else 0

    def _normalize_thought(self, thought):
        thought_str = ""
        thought_obj = None
        if thought:
            if isinstance(thought, dict):
                t_obj = dict(thought)
                if isinstance(t_obj.get("text"), str) and len(t_obj["text"]) > 50000:
                    t_obj["text"] = t_obj["text"][-50000:]
                if isinstance(t_obj.get("steps"), list):
                    t_obj["steps"] = t_obj["steps"][-120:]
                thought_obj = t_obj
                thought_str = json.dumps(thought_obj, ensure_ascii=False)
            elif isinstance(thought, list):
                steps = [str(x)[:400] for x in thought[:120] if str(x).strip()]
                if steps:
                    thought_obj = {"summary": steps[-1], "steps": [{"text": s} for s in steps], "text": "", "durationSec": 0}
                    thought_str = json.dumps(thought_obj, ensure_ascii=False)
            elif isinstance(thought, str) and thought.strip():
                t_clean = thought.strip()[-50000:]
                thought_obj = {"summary": t_clean.splitlines()[0][:120], "text": t_clean, "steps": [], "durationSec": 0}
                thought_str = json.dumps(thought_obj, ensure_ascii=False)
        return thought_str, thought_obj

    def _insert_message_in_tx(self, rid, author_type, author_id, author_name, text,
                              reply_to=None, mentions=None, simulated=False,
                              hop=None, thought=None, client_request_id=None,
                              pipeline_step_id="", pipeline_target_agent=None,
                              create_jobs=True, human_origin="", request_hash="", dispatch_targets=None):
        """事务内写消息 + 普通请求去重 + 同事务建派单（调用方须已持 self.lock）。"""
        mentions = mentions or []
        req_id = compose.message_request_id(client_request_id)
        if req_id:
            prev = self.conn.execute(
                "SELECT msg_id,payload_hash FROM message_requests "
                "WHERE room_id=? AND author_id=? AND client_request_id=?",
                (rid, author_id, req_id)).fetchone()
            if prev:
                mrow = self.conn.execute(
                    "SELECT msg_id,room_id,seq,author_type,author_id,author_name,"
                    "text,mentions,reply_to,ts,simulated,hop,COALESCE(pinned,0),thought,human_origin "
                    "FROM messages WHERE msg_id=?", (prev[0],)).fetchone()
                if not mrow:
                    raise compose.ComposeError("原消息已撤回，未重复派单",409,"request_recalled")
                if ((prev[1] and prev[1]!=request_hash) or mrow[6]!=text or
                        (mrow[8] or "")!=(reply_to or "") or bool(mrow[10])!=bool(simulated)):
                    raise compose.ComposeError("该发送编号已提交过其他内容，请核对原消息。",409,"idempotency_conflict")
                m_obj = self._row2msg(mrow)
                m_obj["_dedup"] = True
                return m_obj
        thought_str, thought_obj = self._normalize_thought(thought)
        seq = (self.conn.execute(
            "SELECT MAX(seq) FROM messages WHERE room_id=?",
            (rid,)).fetchone()[0] or 0) + 1
        mid = "msg_" + secrets.token_hex(6)
        ts = now_ms()
        hop_n = self._hop_for(rid, reply_to, author_type, hop)
        if not human_origin and author_type == "human" and author_id == "human" and not simulated:
            human_origin = "authored"
        if hasattr(self, "collaboration") and self.collaboration.discussing(rid):
            if author_type not in ("human", "agent") or simulated:
                mentions = []
        self.conn.execute(
            "INSERT INTO messages(msg_id,room_id,seq,author_type,"
            "author_id,author_name,text,mentions,reply_to,ts,simulated,"
            "hop,thought,human_origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, rid, seq, author_type, author_id, author_name, text,
             json.dumps(mentions, ensure_ascii=False), reply_to, ts,
             1 if simulated else 0, hop_n, thought_str, human_origin))
        if req_id:
            self.conn.execute(
                "INSERT INTO message_requests(room_id,author_id,client_request_id,msg_id,created_at,payload_hash) "
                "VALUES(?,?,?,?,?,?)", (rid, author_id, req_id, mid, ts, request_hash))
        if create_jobs and hasattr(self, "dispatch"):
            if dispatch_targets == [] and self.collaboration.discussing(rid):
                # Do not let an unresolved @ or a paused lead become a replay on lead change.
                self.conn.execute("UPDATE messages SET dispatch_suspended=1 WHERE msg_id=?", (mid,))
            else:
                self.dispatch._create_jobs_in_tx(
                    rid, mid, seq, author_type, author_id,
                    mentions if dispatch_targets is None else dispatch_targets,
                    simulated=simulated, hop=hop_n,
                    pipeline_step_id=pipeline_step_id,
                    pipeline_target_agent=pipeline_target_agent)
        return {"id": mid, "roomId": rid, "seq": seq,
                "authorType": author_type, "authorId": author_id,
                "authorName": author_name, "text": text,
                "mentions": mentions, "replyTo": reply_to, "ts": ts,
                "simulated": bool(simulated), "hop": hop_n,
                "thought": thought_obj, "humanOrigin": human_origin}

    def append_message(self, rid, author_type, author_id, author_name, text,
                       reply_to=None, mentions=None, simulated=False,
                       hop=None, thought=None, client_request_id=None,
                       pipeline_step_id="", pipeline_target_agent=None,
                       create_jobs=True, settings=None, handoff="", dispatch_targets=None):
        with self.write_transaction():
            msg = self._insert_message_in_tx(
                rid, author_type, author_id, author_name, text,
                reply_to=reply_to, mentions=mentions, simulated=simulated,
                hop=hop, thought=thought, client_request_id=client_request_id,
                pipeline_step_id=pipeline_step_id,
                pipeline_target_agent=pipeline_target_agent,
                create_jobs=create_jobs, dispatch_targets=dispatch_targets,
                request_hash=compose.request_digest(text,reply_to,simulated,settings,hop,thought,handoff)
                    if client_request_id else "")
            if settings and not msg.get("_dedup"):
                for job, j_aid in self.conn.execute(
                        "SELECT job_id, agent_id FROM dispatch_jobs WHERE room_id=? AND trigger_msg_id=?",
                        (rid, msg["id"])):
                    delivery.save(self.conn, rid, job, settings)
                    delivery.snapshot_queued(self, rid, j_aid, job, override=settings)
            return msg

    def add_system_message(self, rid, text):
        return self.append_message(rid, "system", SYSTEM_ID, "系统", text,
                                   mentions=[])

    def mark_notified(self, mid):
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO notified(msg_id,at) VALUES(?,?)",
                (mid, now_ms()))
            self.conn.commit()

    def was_notified(self, mid):
        with self.lock:
            r = self.conn.execute(
                "SELECT 1 FROM notified WHERE msg_id=?", (mid,)).fetchone()
        return r is not None

"""Local, owner-managed channel controls. No paths, request text or secrets in the event feed."""
from collections import deque
from http.server import ThreadingHTTPServer
from socketserver import TCPServer
import json
import secrets
import sqlite3
import threading
import time


DEFAULTS = dict(headersOnly=False, pairingClosed=False, cliLimit="member",
                mobileReadOnly=False, mobileIdleHours=720, tailnetOnly=False)
RESTRICTED = dict(headersOnly=True, pairingClosed=True, cliLimit="read",
                  mobileReadOnly=True, mobileIdleHours=720, tailnetOnly=True)
OPTIONS = {"cliLimit": ("member", "edit", "read"), "mobileIdleHours": (1, 8, 24, 168, 720)}
EVENTS = {
    "desktop": {"session", "denied", "request", "settings", "export", "rotated", "invalid_policy"},
    "agent": {"denied", "request", "legacy", "joined", "rotation", "pair_blocked", "limited", "permission"},
    "mobile": {"denied", "request", "enabled", "disabled", "paired", "expired", "revoked", "suspended",
               "resumed", "rights", "invite", "rejected", "budget", "rollback", "limited", "origin", "pair_blocked"},
    "update": {"denied", "verified", "current", "failed", "downloaded", "apk_verified", "apk_blocked"},
}
BAD = frozenset({"denied", "request", "pair_blocked", "limited", "invalid_policy", "rollback",
                 "origin", "failed", "apk_blocked"})
SENSITIVE_HEADERS = ("Host", "Origin", "Authorization", "X-AgentChat-Token", "Content-Length",
                     "Content-Type", "Sec-Fetch-Site", "Cookie", "X-AgentChat-Native", "X-AgentChat-Mobile",
                     "X-AgentChat-Pair", "X-Upload-Offset", "X-Forwarded-Proto", "Tailscale-User-Login")


class LocalServer(ThreadingHTTPServer):
    """Separate bounded pools keep desktop controls independent of phone load."""
    request_queue_size = 64

    def __init__(self, address, handler, *, capacity=192):
        self.capacity = threading.BoundedSemaphore(capacity)
        super().__init__(address, handler)

    def server_bind(self):
        # HTTPServer normally blocks on getfqdn() after binding and before listen().
        # Desktop and mobile use only the numeric IPv4 loopback address.
        if self.server_address[0] != "127.0.0.1":
            return super().server_bind()
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            try:
                request.settimeout(0.3)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 2\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.capacity.release()


def clean_headers(headers):
    return ("Transfer-Encoding" not in headers and not any(
        len(fields) != 1 or "\n" in fields[0] or "\r" in fields[0]
        for name in SENSITIVE_HEADERS if (fields := headers.get_all(name))))


def parse_body(raw):
    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("请求中有重复字段")
        return obj

    def reject(_):
        raise ValueError("数值无效")

    value = json.loads(raw.decode("utf8"), object_pairs_hook=unique, parse_constant=reject)
    if not isinstance(value, dict):
        raise ValueError("请求必须是对象")
    return value


def valid_policy(raw):
    if not isinstance(raw, dict) or set(raw) != set(DEFAULTS):
        return False
    return all(type(v) is type(DEFAULTS[k]) and (k not in OPTIONS or v in OPTIONS[k])
               for k, v in raw.items())


class Channels:
    """Owner API only. The cached policy is replaced as a unit under the store lock."""
    def __init__(self, server):
        self.server = server
        self.store = server.store
        self.invalid = False
        self._hits = deque()
        self._limit_lock = threading.Lock()
        self._last = {}
        self._delayed = {}
        self._event_lock = threading.Lock()
        self._degraded = False
        with self.store.write_transaction() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS channel_activity(
                id INTEGER PRIMARY KEY, at INTEGER NOT NULL,
                channel TEXT NOT NULL, action TEXT NOT NULL, hits INTEGER NOT NULL)""")
            row = c.execute("SELECT value FROM meta WHERE key='channel_policy35'").fetchone()
            self.revision = 0
            self.policy = DEFAULTS.copy()
            if row:
                try:
                    record = json.loads(row[0])
                    if (not valid_policy(record["policy"]) or type(record["revision"]) is not int
                            or record["revision"] < 0):
                        raise ValueError()
                    self.policy = record["policy"]
                    self.revision = record["revision"]
                except (KeyError, ValueError, TypeError, RecursionError):
                    self.invalid = True
                    self.policy = RESTRICTED.copy()
            self._prune(c)
        if self.invalid:
            self.note("desktop", "invalid_policy")

    @staticmethod
    def _prune(c):
        c.execute("DELETE FROM channel_activity WHERE at<? OR id<=(SELECT max(id)-512 FROM channel_activity)",
                  (int(time.time() * 1000) - 30 * 86400000,))

    def note(self, channel, action):
        # Constant vocabulary; never accept request values or exception strings.
        if action not in EVENTS.get(channel, ()):
            return
        key = channel, action
        now = int(time.time() * 1000)
        with self._event_lock:
            if action in BAD or action == "legacy":
                if 0 <= now - self._last.get(key, 0) < 15000:
                    self._delayed[key] = self._delayed.get(key, 0) + 1
                    return
            self._last[key] = now
            count = 1 + self._delayed.pop(key, 0)
        self._append(channel, action, now, count)

    def _append(self, channel, action, now, count):
        try:
            with self.store.write_transaction() as c:
                c.execute("INSERT INTO channel_activity(at,channel,action,hits) VALUES (?,?,?,?)",
                          (now, channel, action, count))
                self._prune(c)
        except sqlite3.Error:
            # Logging must never decide whether a request is authorized.
            self._degraded = True

    def flush(self):
        with self._event_lock:
            delayed, self._delayed = self._delayed, {}
        for key, count in delayed.items():
            self._append(*key, self._last[key], count)

    def allow_pair(self):
        # Bounded process-wide window on the loopback endpoint. No forwarded
        # address can create another bucket. This does not affect active tasks.
        with self._limit_lock:
            now = time.monotonic()
            while self._hits and self._hits[0] <= now - 60:
                self._hits.popleft()
            if len(self._hits) >= 24:
                return False
            self._hits.append(now)
            return True

    def update(self, data):
        if (type(data.get("revision")) is not int or not valid_policy(data.get("policy"))):
            return 400, {"error": "安全选项无效，请重新打开安全中心"}
        new = data["policy"].copy()
        gateway = self.server.mobile
        with self.store.lock:
            if data["revision"] != self.revision:
                return 409, {"error": "安全设置已变化，请刷新后再试"}
            if new["tailnetOnly"] and gateway.listener and not gateway.serve_verified:
                return 409, {"error": "当前入口尚未通过本机 Serve 核验。请先暂停手机入口或核对映射后重开。"}
            revision = self.revision + 1
            with self.store.write_transaction() as c:
                c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('channel_policy35',?)",
                          (json.dumps(dict(policy=new, revision=revision)),))
                gateway._bump_catalog_version_in_tx()
            self.policy, self.revision, self.invalid = new, revision, False
        self.note("desktop", "settings")
        gateway.publish_event("rights_changed", force=True)
        return 200, self.overview()

    def activity(self):
        self.flush()
        with self.store.lock:
            rows = self.store.conn.execute(
                "SELECT at,channel,action,hits FROM channel_activity WHERE at>=? ORDER BY id DESC LIMIT 512",
                (int(time.time() * 1000) - 30 * 86400000,)).fetchall()
        return [{"at": t, "channel": ch, "action": action, "count": cnt, "attention": action in BAD}
                for t, ch, action, cnt in rows if action in EVENTS.get(ch, ())
                and type(t) is int and type(cnt) is int and cnt > 0]

    def overview(self):
        store = self.store
        mobile = self.server.mobile
        with store.lock:
            devices = mobile._active_devices_in_tx()
            store.conn.commit()
            rows = store.conn.execute("""
                SELECT r.id, r.name, a.id, a.name, m.cli_allow_edit, m.cli_allow_exec
                FROM room_members m JOIN rooms r ON r.id=m.room_id JOIN agents a ON a.id=m.agent_id
                WHERE (m.cli_allow_edit=1 OR m.cli_allow_exec=1) AND m.listen_mode='headless_cli'
                ORDER BY r.name,a.name""").fetchall()
            legacy = store.conn.execute("""SELECT count(*) FROM agents
                WHERE COALESCE(token_disabled,0)=0 AND token<>''""").fetchone()[0]
            policy, revision = self.policy.copy(), self.revision
            gateway = {"serveVerified": mobile.serve_verified, "guard": mobile._remote_guard_status(), "active": bool(mobile.listener), "tailnet": mobile.is_tailnet(mobile.origin),
                       "auto": mobile._auto_start_enabled_in_tx(), "devices": len(devices),
                       "suspended": sum(1 for d in devices if d.get("suspended")),
                       "pending": sum(1 for p in mobile.pairs.values() if not p.issued_token),
                       "rollback": bool(mobile.auth_guard.rollback_detected)}
            gateway["online"] = sum(1 for d in devices if d.get("inUse") and not d.get("suspended"))
        updater = self.server.updates
        update = updater.status() if updater else {}
        activity = self.activity()
        return {"revision": revision, "policy": policy, "needsReview": self.invalid,
                "logDegraded": self._degraded, "activity": activity, "mobile": gateway,
                "elevated": [{"room": r, "roomName": rn, "agent": a, "name": n,
                              "edit": bool(ed), "execute": bool(ex)} for r,rn,a,n,ed,ex in rows],
                "legacy": legacy,
                "update": {k: update.get(k) for k in ("installed", "status", "verified", "lastChecked",
                                                     "automatic", "availableVersion", "signedInstallAvailable")}}


def get_security(self, server, store, p, q, body):
    return self._send(200, server.security.overview())


def post_security(self, server, store, p, q, body):
    code, value = server.security.update(body)
    return self._send(code, value)


def rotate_session(self, server, store, p, q, body):
    with server.cond:
        if not self._valid_session():
            return self._send(401, {"error": "桌面凭据已失效"})
        server.launch_code = None
        token = secrets.token_hex(24)
        if getattr(server, "session_file", None):
            from agentchat_auth import write_owner_file
            write_owner_file(server.session_file, token.encode("ascii"))
        server.session_token = token
        server.events.disconnect()
    server.security.note("desktop", "rotated")
    return self._send(200, {"token": token})


def restrict_member(self, server, store, p, q, body):
    rid, aid = body.get("room"), body.get("agent")
    if not all(isinstance(k, str) and 0 < len(k) <= 128 for k in (rid, aid)):
        return self._send(400, {"error": "请指定空间和成员"})
    with store.write_transaction() as c:
        updated = c.execute("""UPDATE room_members SET cli_allow_edit=0, cli_allow_exec=0
                               WHERE room_id=? AND agent_id=? AND listen_mode='headless_cli'""", (rid, aid))
    if not updated.rowcount:
        return self._send(409, {"error": "成员已变更，请刷新"})
    server.security.note("agent", "permission")
    server.events.publish(rid, {"type": "refresh"})
    return self._send(200, server.security.overview())


def export_activity(self, server, store, p, q, body):
    server.security.note("desktop", "export")
    return self._send(200, {"format": 1, "events": server.security.activity()})


GET = {"/api/human/security": get_security}
POST = {"/api/human/security/rotate": rotate_session, "/api/human/security/restrict": restrict_member,
        "/api/human/security": post_security, "/api/human/security/export": export_activity}


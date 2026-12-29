"""Bounded dashboard snapshots. A missing, expired or foreign cursor always gets a reset."""
from collections import OrderedDict
from hashlib import blake2s
import json
import secrets
import threading
import time
import agentchat_log as diagnostics


def _digest(value):
    return blake2s(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode(),
                   digest_size=16).digest()


class Snapshots:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.db_cache = OrderedDict()

    def get_db_bundle(self, room_key, db_stamp):
        with self.lock:
            hit = self.db_cache.get(room_key)
            if not hit or hit[0] != db_stamp:
                return None
            self.db_cache.move_to_end(room_key)
            return hit[1]

    def put_db_bundle(self, room_key, db_stamp, bundle):
        with self.lock:
            self.db_cache[room_key] = (db_stamp, bundle)
            self.db_cache.move_to_end(room_key)
            while len(self.db_cache) > 16:
                self.db_cache.popitem(last=False)

    def unchanged(self, room, cursor, fast_key):
        if not cursor or fast_key is None:
            return None
        with self.lock:
            base = self.cache.get(cursor)
            if not base or base[0] != room or base[3] != fast_key:
                return None
            self.cache.move_to_end(cursor)
            return dict(cursor=cursor, state={})

    def encode(self, room, cursor, state, fast_key=None, pre_digests=None, pre_msg_ids=None):
        pre = pre_digests or {}
        fields = {k: (pre[k] if k in pre else _digest(v)) for k, v in state.items() if k != 'messages'}
        messages = state['messages']
        ids = pre_msg_ids if pre_msg_ids is not None else [(m['id'], _digest(m)) for m in messages]
        current = secrets.token_hex(12)
        with self.lock:
            base = self.cache.get(cursor)
            self.cache[current] = (room, fields, ids, fast_key)
            while len(self.cache) > 32:
                self.cache.popitem(last=False)
        if not base or base[0] != room:
            return dict(cursor=current, reset=True, state=state)
        _, old, prev, _ = base
        changes = {k: state[k] for k, v in fields.items() if old.get(k) != v}
        result = dict(cursor=current, state=changes)
        if ids != prev:
            # Only append when the complete overlap, including routing and pins, is intact.
            if prev and ids and ids[0] in prev:
                drop = prev.index(ids[0])
                overlap = len(prev)-drop
                if ids[:overlap] == prev[drop:]:
                    return dict(result, drop=drop, append=messages[overlap:])
            changes['messages'] = messages
        return result


def pending_mentions(store, room, members, cutoff):
    """Only alert on an actual job awaiting pickup in the current room/round.

    A mention can be a quote, a paused message, or a job already handled via
    B relay or C polling. A member's chat read position cannot tell these apart.
    """
    if not room or not members:
        return []
    with store.lock:
        discussion = int(store.collaboration.discussing(room))
        waiting = {aid for aid, in store.conn.execute("""
            SELECT m.agent_id FROM room_members m JOIN rooms r ON r.id=m.room_id
            WHERE m.room_id=? AND COALESCE(r.archived,0)=0 AND COALESCE(r.paused,0)=0
              AND COALESCE(r.final_delivery_seq,0)=0 AND COALESCE(r.status,'')!='ended'
              AND EXISTS (SELECT 1 FROM dispatch_jobs j
                   WHERE j.room_id=m.room_id AND j.agent_id=m.agent_id AND j.mode=m.listen_mode
                     AND j.round_id=r.round_id AND j.status='pending' AND j.created_at<?
                     AND (j.collaboration_kind IN ('discussion','plan'))=?)""",(room,cutoff,discussion))}
    return [dict(id=m["id"],name=m["name"],mode=m.get("listenMode")) for m in members if m["id"] in waiting]


class Diagnostics:
    """Async, demand-driven probes. A new process or fresh poll invalidates an old result."""
    def __init__(self, server):
        self.server = server
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.wanted = OrderedDict()
        self.results = {}
        self.local = []
        self.monitor = {}
        self.version = 0
        self.thread = None

    def request(self):
        with self.lock:
            if self.thread is None and not self.stop.is_set():
                self.thread = threading.Thread(target=self.run, daemon=True, name='desktop-probes')
                self.thread.start()
        return self.local, self.monitor

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread and self.thread != threading.current_thread():
            self.thread.join(timeout=1)

    def lookup(self, rid, m):
        b = m['bridge']
        key = (rid, m['id'], m.get('clientType', ''))
        signature = (b.get('pid'), b.get('busy'), b.get('running'), b.get('stopping'),
                     b.get('exitCode'), m['pollActive'])
        with self.lock:
            old = self.wanted.get(key)
            self.wanted[key] = (signature, time.monotonic())
            self.wanted.move_to_end(key)
            if not old or old[0] != signature:
                self.wake.set()
            while len(self.wanted) > 256:
                self.wanted.popitem(last=False)
            cached = self.results.get(key)
        if cached and cached[0] == signature:
            return cached[1]
        online = m['pollActive'] or 0 <= m['lastSeenSec'] < 45
        return dict(state='online' if online else 'checking', label='在线' if online else '检测中',
                    detail='正在刷新接入状态', pid=b.get('pid'), children=0)

    def run(self):
        from agentchat_integrations import discover_local_agents, read_token_monitor, probe_agent_liveness
        try:
            due = 0
            while not self.stop.is_set():
                self.wake.clear()
                now = time.monotonic()
                if now >= due:
                    due = now + 5
                    try:
                        self.local = discover_local_agents()
                        self.monitor = read_token_monitor()
                    except Exception:
                        diagnostics.failure()
                with self.lock:
                    jobs = list(self.wanted.items())
                updated = {}
                for key, (signature, last) in jobs:
                    if self.stop.is_set():
                        return
                    if now-last > 60:
                        continue
                    rid, aid, client = key
                    try:
                        result = probe_agent_liveness(aid, rid, self.server, self.server.store, client)
                        updated[key] = (signature, result)
                    except Exception:
                        diagnostics.failure()
                with self.lock:
                    self.results = updated
                    self.version += 1
                self.wake.wait(max(.2, due-time.monotonic()))
        finally:
            self.server.store.release_thread()

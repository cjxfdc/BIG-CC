"""Thread-owned SQLite handles and transaction boundaries for DesktopStore."""
from contextlib import contextmanager
import logging
import os
import sqlite3
import threading
import time
import uuid

_log = logging.getLogger(__name__)


class _Connection(sqlite3.Connection):
    _on_commit = None

    def commit(self):
        # The connection is also used for read-only lookups (e.g. mobile
        # authentication). A no-op commit must not evict idle desktop snapshots.
        pending = self.in_transaction
        super().commit()
        cb = self._on_commit
        if pending and cb is not None:
            cb()

    def __exit__(self, exc_type, exc_val, exc_tb):
        pending = self.in_transaction
        res = super().__exit__(exc_type, exc_val, exc_tb)
        if pending and exc_type is None:
            cb = self._on_commit
            if cb is not None:
                cb()
        return res

    def executescript(self, sql):
        # The sqlite3 implementation commits an existing transaction *before*
        # executing a script. Keep all of a schema upgrade, including triggers,
        # inside one transaction. Only trusted application DDL uses this path.
        if not self.in_transaction:
            return super().executescript(sql)
        cur = self.cursor()
        start = 0
        for end, char in enumerate(sql, 1):
            if char == ";" and sqlite3.complete_statement(sql[start:end]):
                cur.execute(sql[start:end])
                start = end
        if sql[start:].strip():
            cur.execute(sql[start:])
        return cur


def _ensure_wal(conn):
    # Two first-open processes may both hold read locks while upgrading a
    # fresh DB to WAL. SQLite can fail that upgrade without invoking its
    # busy handler. Only retry SQLITE_BUSY here, never replay user writes.
    deadline = time.monotonic() + 5
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise sqlite3.OperationalError("无法启用数据库 WAL 模式")
            return
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.025)


class _Owner:
    """The thread-local value dies on thread exit, even for a short-lived worker."""

    def __init__(self, target, memory, on_commit=None):
        # Keep sqlite3's same-thread check enabled. Legacy explicit commit()
        # callers acquire their write reservation on the first DML statement.
        conn = sqlite3.connect(target, timeout=5, isolation_level="IMMEDIATE",
                               factory=_Connection, uri=memory)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if not memory:
                _ensure_wal(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            conn.close()
            raise
        conn._on_commit = on_commit
        self.conn = conn
        self.creator = threading.get_ident()

    def close(self):
        conn = getattr(self, "conn", None)
        if conn is not None:
            conn.close()  # Rolls back any uncommitted changes.
            self.conn = None

    def __del__(self):
        # threading.local can itself be finalized by another thread during teardown.
        # In that case let sqlite3 finalize the object without cross-thread methods.
        if getattr(self, "creator", None) == threading.get_ident():
            self.close()


class _Boundary:
    """Retain the original reentrant lock for compound state transitions.

    A legacy method may return or raise after a write, without a rollback.
    Never hand the writer reservation to a different request in that case.
    """

    def __init__(self, local):
        self._local = local
        self._mutex = threading.RLock()
        self._depth = 0

    def __enter__(self):
        self._mutex.acquire()
        try:
            if not self._depth:
                owner = getattr(self._local, "owner", None)
                self._inherited = bool(owner and owner.conn.in_transaction)
            self._depth += 1
            return self
        except BaseException:
            self._mutex.release()
            raise

    def __exit__(self, kind, error, traceback):
        try:
            self._depth -= 1
            if not self._depth and not self._inherited:
                owner = getattr(self._local, "owner", None)
                if owner and owner.conn.in_transaction:
                    owner.conn.rollback()
                    if kind is None:
                        _log.warning("Rolled back unfinished SQLite write at lock boundary")
        finally:
            self._mutex.release()


class ThreadDatabase:
    def __init__(self, db_path):
        self.db_path = db_path
        self._memory = os.fspath(db_path) == ":memory:"
        self._target = ("file:agentchat-" + uuid.uuid4().hex + "?mode=memory&cache=shared"
                        if self._memory else os.path.abspath(db_path))
        if not self._memory:
            os.makedirs(os.path.dirname(self._target), exist_ok=True)
        self._local = threading.local()
        self._closed = False
        self.write_rev = 0
        self.lock = _Boundary(self._local)

    def _bump_rev(self):
        self.write_rev += 1

    @property
    def conn(self):
        if self._closed:
            raise sqlite3.ProgrammingError("数据库已关闭")
        owner = getattr(self._local, "owner", None)
        if owner is None:
            self._local.owner = owner = _Owner(self._target, self._memory, self._bump_rev)
        return owner.conn

    def release_thread(self):
        owner = getattr(self._local, "owner", None)
        if owner is not None:
            owner.close()
            del self._local.owner

    def close(self):
        # Stop ingress first. Active workers close their own handles at teardown.
        if not self._closed:
            with self.lock:
                self._closed = True
                self.release_thread()

    @contextmanager
    def write_transaction(self):
        """Reserve the writer before read/modify/write. Use *_in_tx helpers inside."""
        with self.lock:
            conn = self.conn
            if not conn.in_transaction:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                return
            # Recursive use must not commit or abort the caller's work.
            conn.execute("SAVEPOINT agentchat_nested")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK TO agentchat_nested")
                raise
            finally:
                conn.execute("RELEASE agentchat_nested")

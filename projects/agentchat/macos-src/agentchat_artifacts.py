"""空间成果、不可变快照及与来源消息绑定的人工拍板。"""
from agentchat_comparison import compare
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shutil
import stat
import tempfile

from agentchat_dispatch import now_ms


SUPPORTED = {".docx", ".doc", ".xlsx", ".xls", ".pptx", ".pdf", ".md", ".txt",
             ".csv", ".png", ".jpg", ".jpeg"}
MAX_BYTES = 64 * 1024 * 1024


class ArtifactError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ensure_artifacts_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS work_checks(
          decision_id TEXT PRIMARY KEY REFERENCES work_decisions(id) ON DELETE CASCADE,
          room_id TEXT NOT NULL, check_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS work_artifacts(
          id TEXT PRIMARY KEY, room_id TEXT NOT NULL, dir_id TEXT NOT NULL,
          rel_path TEXT NOT NULL, path_key TEXT NOT NULL,
          UNIQUE(room_id,dir_id,path_key));
        CREATE TABLE IF NOT EXISTS work_versions(
          id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, digest TEXT NOT NULL,
          suffix TEXT NOT NULL, size INTEGER NOT NULL, created_at INTEGER NOT NULL,
          UNIQUE(artifact_id,digest));
        CREATE TABLE IF NOT EXISTS work_submissions(
          id TEXT PRIMARY KEY, version_id TEXT NOT NULL, origin TEXT NOT NULL,
          source_key TEXT NOT NULL, job_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
          msg_id TEXT NOT NULL, agent_id TEXT NOT NULL, created_at INTEGER NOT NULL,
          UNIQUE(version_id,origin,source_key));
        CREATE TABLE IF NOT EXISTS work_decisions(
          id TEXT PRIMARY KEY, room_id TEXT NOT NULL, version_id TEXT NOT NULL,
          msg_id TEXT NOT NULL, actor TEXT NOT NULL, text TEXT NOT NULL,
          supersedes TEXT NOT NULL, created_at INTEGER NOT NULL,
          UNIQUE(room_id,version_id,msg_id,text,supersedes));
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_decision_successor
          ON work_decisions(supersedes) WHERE supersedes<>'';
        CREATE INDEX IF NOT EXISTS idx_work_decisions_version ON work_decisions(version_id);
        CREATE TABLE IF NOT EXISTS work_current_versions(
          artifact_id TEXT PRIMARY KEY, version_id TEXT NOT NULL, registered_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS work_registration_requests(
          room_id TEXT NOT NULL, origin TEXT NOT NULL, request_id TEXT NOT NULL,
          signature TEXT NOT NULL, version_id TEXT NOT NULL,
          PRIMARY KEY(room_id,origin,request_id));
    """)
    if "source_text" not in {column[1] for column in conn.execute("PRAGMA table_info(work_decisions)")}:
        conn.execute("ALTER TABLE work_decisions ADD COLUMN source_text TEXT NOT NULL DEFAULT ''")
    conn.execute("""
        INSERT INTO work_current_versions(artifact_id,version_id,registered_at)
        SELECT a.id,s.version_id,s.created_at FROM work_artifacts a
        JOIN work_submissions s ON s.rowid=(
          SELECT previous.rowid FROM work_submissions previous
          JOIN work_versions v ON v.id=previous.version_id
          WHERE v.artifact_id=a.id ORDER BY previous.created_at DESC,previous.rowid DESC LIMIT 1)
        WHERE 1
        ON CONFLICT(artifact_id) DO UPDATE SET version_id=excluded.version_id,registered_at=excluded.registered_at
        WHERE excluded.registered_at>work_current_versions.registered_at
    """)


def _key(prefix):
    return prefix + "_" + secrets.token_hex(10)


class Artifacts:
    def __init__(self, store):
        self.store = store
        self.root = Path(store.db_path).resolve().parent / "work-artifacts"
        self._cleanup_stale_review_copies()

    @staticmethod
    def _cleanup_stale_review_copies():
        try:
            cutoff = now_ms() / 1000.0 - 86400
            tmp_root = Path(tempfile.gettempdir())
            for entry in tmp_root.glob("agentchat-review-*"):
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    for sub in entry.rglob("*"):
                        try:
                            sub.chmod(stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass

    @staticmethod
    def _relative_path(raw):
        wd = PureWindowsPath(str(raw or ""))
        if not wd.parts or wd.anchor or ".." in wd.parts or any(
                ":" in part or part.endswith((".", " ")) for part in wd.parts):
            raise ArtifactError("需要映射目录内的相对文件路径")
        return wd

    def _workspace_file(self, rid, did, raw):
        wd = self._relative_path(raw)
        directory = next((d for d in self.store.dirs(rid) if d["id"] == did), None)
        if directory is None:
            raise ArtifactError("映射目录不存在或已解绑", 404)
        try:
            root = Path(directory["path"]).resolve(strict=True)
            candidate = root.joinpath(*wd.parts)
            current = root
            for part in wd.parts:
                current /= part
                info = current.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                    raise ArtifactError("成果路径不能经过链接或重解析点", 403)
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise ArtifactError("成果文件超出空间目录", 403)
            if not resolved.is_file() or resolved.suffix.lower() not in SUPPORTED:
                raise ArtifactError("请选择支持的文档或图片")
            return resolved, candidate.relative_to(root).as_posix()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ArtifactError("工作文件已移走或不可用", 404) from exc

    @staticmethod
    def _signature(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def _digest_copy(self, path, target=None):
        sha = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
                raise ArtifactError("成果文件超出 64 MiB 上限或不是普通文件", 413)
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ArtifactError("成果文件超出 64 MiB 上限", 413)
                sha.update(chunk)
                if target:
                    target.write(chunk)
            try:
                unchanged = self._signature(before) == self._signature(os.fstat(source.fileno())) == self._signature(path.stat())
            except FileNotFoundError:
                unchanged = False
            if not unchanged or size != before.st_size:
                raise ArtifactError("读取期间文件发生变化，请保存后重试", 409)
        return sha.hexdigest(), size

    def _snapshot(self, source):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as out:
                tmp = Path(out.name)
                digest, size = self._digest_copy(source, out)
                out.flush()
                os.fsync(out.fileno())
            suffix = source.suffix.lower()
            dest = self.root / (digest + suffix)
            with self.store.lock:
                if dest.exists():
                    if dest.is_symlink() or self._digest_copy(dest) != (digest, size):
                        raise ArtifactError("已有成果快照校验失败", 409)
                else:
                    os.replace(tmp, dest)
            return digest, suffix, size
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def inspect(self, rid, did, raw):
        """登记前核查工作原件：校验映射目录边界与相对路径，返回规范化相对路径、大小、修改时间与 SHA-256。"""
        with self.store.lock:
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            directory = next((d for d in self.store.dirs(rid) if d["id"] == did), None)
            if directory is None:
                raise ArtifactError("映射目录不存在或已解绑", 404)
            dir_label = directory.get("label") or directory.get("path") or did
        source, rel = self._workspace_file(rid, did, raw)
        digest, size = self._digest_copy(source)
        st = source.stat()
        return {
            "dirId": did,
            "dirLabel": dir_label,
            "path": rel,
            "size": size,
            "mtimeMs": int(st.st_mtime * 1000),
            "mtimeNs": int(st.st_mtime_ns),
            "sha256": digest,
        }

    def register(self, rid, data, origin="human", agent="", job="", attempt="", message="",
                 *, check_access=None, on_registered=None):
        def verify_source():
            # Invoked before reading the file and again under the transaction lock.
            if check_access:
                check_access()
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            msg = self.store.conn.execute(
                "SELECT author_type,author_id,simulated FROM messages WHERE room_id=? AND msg_id=?",
                (rid, message)).fetchone() if message else None
            if message and not msg:
                raise ArtifactError("来源消息不存在", 404)
            if origin == "agent":
                settled = self.store.conn.execute(
                    "SELECT 1 FROM dispatch_attempts WHERE attempt_id=? AND job_id=? AND room_id=? "
                    "AND agent_id=? AND result_msg_id=? AND status='completed' AND outcome_type='reply'",
                    (attempt, job, rid, agent, message)).fetchone()
                if not settled or not msg or msg[0] != "agent" or msg[1] != agent:
                    raise ArtifactError("需要同一有效尝试的正式回帖", 403)
            elif origin == "human_relay" and (not job or not message):
                raise ArtifactError("人工代传成果须关联任务和代传正文", 403)
            elif job:
                j = self.store.conn.execute(
                    "SELECT j.agent_id,j.result_msg_id,COALESCE(x.attempt_id,''),COALESCE(x.outcome_type,'') "
                    "FROM dispatch_jobs j LEFT JOIN dispatch_attempts x ON x.job_id=j.job_id "
                    "AND x.result_msg_id=j.result_msg_id AND x.status='completed' "
                    "WHERE j.room_id=? AND j.job_id=?",
                    (rid, job)).fetchone()
                if not j or (origin == "human_relay" and
                             (j[1] != message or not msg or msg[0] != "human"
                              or not j[2] or j[3] != "human_confirmed")):
                    raise ArtifactError("任务与代传回帖归属不符", 403)
                return j[0], j[2] if message and j[1] == message else ""
            return agent, attempt

        did = str(data.get("dirId") or "")
        rel = self._relative_path(data.get("path")).as_posix()
        path_key = rel.casefold() if os.name == "nt" else rel
        expected_sha = str(data.get("expectedSha256") or "").strip().lower()
        if expected_sha and not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise ArtifactError("预期文件摘要格式无效")
        request_id = data.get("registrationId", "")
        if origin == "agent":
            request_id = hashlib.sha256(json.dumps([attempt, did, path_key]).encode()).hexdigest()
        if not isinstance(request_id, str) or request_id and not re.fullmatch(r"[a-zA-Z0-9._-]{1,120}", request_id):
            raise ArtifactError("成果登记请求编号无效")

        def prior_registration(signature):
            if not request_id:
                return None
            row = self.store.conn.execute(
                "SELECT q.signature,v.artifact_id,v.id,v.digest FROM work_registration_requests q "
                "JOIN work_versions v ON v.id=q.version_id WHERE q.room_id=? AND q.origin=? AND q.request_id=?",
                (rid, origin, request_id)).fetchone()
            if row and row[0] != signature:
                raise ArtifactError("登记请求编号已用于另一份提交", 409)
            return dict(zip(("artifactId", "versionId", "sha256"), row[1:])) if row else None

        with self.store.lock:
            owner, linked_attempt = verify_source()
            signature = json.dumps([did, path_key, job, linked_attempt, message, owner, expected_sha], ensure_ascii=False)
            prior = prior_registration(signature)
            if prior:
                return prior
        source, rel = self._workspace_file(rid, did, rel)
        digest, suffix, size = self._snapshot(source)
        if expected_sha and digest != expected_sha:
            raise ArtifactError("工作原件内容已变动（摘要不一致），请重新核对后再登记", 409)
        with self.store.lock, self.store.conn:
            owner, linked_attempt = verify_source()
            signature = json.dumps([did, path_key, job, linked_attempt, message, owner, expected_sha], ensure_ascii=False)
            prior = prior_registration(signature)
            if prior:
                return prior
            live_source, live_rel = self._workspace_file(rid, did, rel)
            if live_source != source:
                raise ArtifactError("登记期间空间映射已变化", 409)
            if expected_sha:
                live_digest, _ = self._digest_copy(live_source)
                if live_digest != expected_sha:
                    raise ArtifactError("工作原件内容已变动（摘要不一致），请重新核对后再登记", 409)
            rel = live_rel
            c = self.store.conn
            registered_at = now_ms()
            c.execute("INSERT OR IGNORE INTO work_artifacts VALUES(?,?,?,?,?)",
                      (_key("art"), rid, did, rel, path_key))
            aid = c.execute("SELECT id FROM work_artifacts WHERE room_id=? AND dir_id=? AND path_key=?",
                            (rid, did, path_key)).fetchone()[0]
            c.execute("INSERT OR IGNORE INTO work_versions VALUES(?,?,?,?,?,?)",
                      (_key("av"), aid, digest, suffix, size, registered_at))
            vid = c.execute("SELECT id FROM work_versions WHERE artifact_id=? AND digest=?",
                            (aid, digest)).fetchone()[0]
            source_key = json.dumps([job, linked_attempt, message, owner], ensure_ascii=False)
            c.execute("INSERT OR IGNORE INTO work_submissions VALUES(?,?,?,?,?,?,?,?,?)",
                      (_key("sub"), vid, origin, source_key, job, linked_attempt, message, owner, registered_at))
            c.execute("INSERT INTO work_current_versions VALUES(?,?,?) ON CONFLICT(artifact_id) "
                      "DO UPDATE SET version_id=excluded.version_id,registered_at=excluded.registered_at",
                      (aid, vid, registered_at))
            if request_id:
                c.execute("INSERT INTO work_registration_requests VALUES(?,?,?,?,?)",
                          (rid, origin, request_id, signature, vid))
            if on_registered:
                on_registered(vid)
        return {"artifactId": aid, "versionId": vid, "sha256": digest}

    def submit_text_in_tx(self, rid, root, job, owner, msg, text):
        """The dispatch transaction owns the receipt, version and review transition."""
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp) / "delivery.txt"
            path.write_bytes(text.encode("utf-8"))
            digest, suffix, size = self._snapshot(path)
        c, when = self.store.conn, now_ms()
        artifact = "delivery_" + root
        c.execute("INSERT OR IGNORE INTO work_artifacts VALUES(?,?,?,?,?)",
                  (artifact, rid, "@delivery", "交付正文-" + root + ".txt", root))
        c.execute("INSERT OR IGNORE INTO work_versions VALUES(?,?,?,?,?,?)",
                  (_key("av"), artifact, digest, suffix, size, when))
        vid = c.execute("SELECT id FROM work_versions WHERE artifact_id=? AND digest=?",
                        (artifact, digest)).fetchone()[0]
        attempt, outcome = c.execute(
            "SELECT attempt_id,outcome_type FROM dispatch_attempts WHERE job_id=? AND result_msg_id=?",
            (job, msg["id"])).fetchone()
        origin = "human_relay" if outcome == "human_confirmed" else "agent"
        c.execute("INSERT INTO work_submissions VALUES(?,?,?,?,?,?,?,?,?)",
                  (_key("sub"), vid, origin, job, job, attempt, msg["id"], owner, when))
        c.execute("INSERT INTO work_current_versions VALUES(?,?,?) ON CONFLICT(artifact_id) "
                  "DO UPDATE SET version_id=excluded.version_id,registered_at=excluded.registered_at",
                  (artifact, vid, when))
        return vid, digest

    def _version(self, rid, vid):
        row = self.store.conn.execute(
            "SELECT a.id,a.dir_id,a.rel_path,v.digest,v.suffix,v.size FROM work_versions v "
            "JOIN work_artifacts a ON a.id=v.artifact_id WHERE v.id=? AND a.room_id=?",
            (vid, rid)).fetchone()
        if not row:
            raise ArtifactError("成果版本不存在", 404)
        return row

    def file(self, rid, vid, working=False):
        with self.store.lock:
            _, did, rel, digest, suffix, size = self._version(rid, vid)
        if working:
            return self._workspace_file(rid, did, rel)[0]
        path = self.root / (digest + suffix)
        if not path.is_file() or path.is_symlink() or self._digest_copy(path) != (digest, size):
            raise ArtifactError("成果版本校验失败", 409)
        return path

    def review_copy(self, rid, vid):
        source = self.file(rid, vid)
        with self.store.lock:
            name = Path(self._version(rid, vid)[2]).name
        folder = Path(tempfile.mkdtemp(prefix="agentchat-review-"))
        copy = folder / name
        try:
            shutil.copyfile(source, copy)
            copy.chmod(stat.S_IREAD)
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return copy

    def decide_in_tx(self, rid, vid, mid, text="", supersedes="", acknowledgment=None, decision_kind="approve"):
        """事务内落库成果决定（调用方须已持 self.store.lock 并统一提交/回滚）。"""
        c = self.store.conn
        artifact = self._version(rid, vid)[0]
        source = c.execute(
            "SELECT m.text,m.author_name,m.human_origin='relay' OR EXISTS("
            "SELECT 1 FROM dispatch_attempts x WHERE x.room_id=m.room_id "
            "AND x.result_msg_id=m.msg_id AND x.outcome_type='human_confirmed') "
            "FROM messages m WHERE m.room_id=? AND m.msg_id=? "
            "AND m.author_type='human' AND m.author_id='human' AND COALESCE(m.simulated,0)=0", (rid, mid)).fetchone()
        if not source:
            raise ArtifactError("拍板须关联本空间的人类原话")
        if source[2]:
            raise ArtifactError("人工代传可作为依据。请关联你独立发送的确认意见后拍板。")
        body = (str(text or "").strip() or source[0])[:4000]
        known = c.execute(
            "SELECT id FROM work_decisions WHERE room_id=? AND version_id=? "
            "AND msg_id=? AND text=? AND supersedes=?", (rid, vid, mid, body, supersedes)).fetchone()
        if known:
            return {"decisionId": known[0], "idempotent": True}
        if supersedes:
            prior = c.execute(
                "SELECT 1 FROM work_decisions d JOIN work_versions v ON v.id=d.version_id "
                "WHERE d.id=? AND d.room_id=? AND v.artifact_id=? AND NOT EXISTS "
                "(SELECT 1 FROM work_decisions next WHERE next.supersedes=d.id)",
                (supersedes, rid, artifact)).fetchone()
            if not prior:
                raise ArtifactError("被替代决定已变化，请刷新", 409)
        self.file(rid, vid)
        check = self.working_status(rid, vid)
        if check["state"] in ("changed", "unreadable") and acknowledgment != check:
            raise ArtifactError(check["label"] + "。如仅确认留存版，请刷新并明确勾选", 409)
        decision = _key("dec")
        c.execute("INSERT INTO work_decisions VALUES(?,?,?,?,?,?,?,?,?)",
                  (decision, rid, vid, mid, source[1], body, supersedes, now_ms(), source[0]))
        c.execute("INSERT INTO work_checks VALUES(?,?,?)",
                  (decision, rid, json.dumps({**check, "decisionKind": decision_kind}, ensure_ascii=False)))
        return {"decisionId": decision, "working": check, "decisionKind": decision_kind}

    def decide(self, rid, vid, mid, text="", supersedes="", acknowledgment=None, decision_kind="approve"):
        with self.store.lock, self.store.conn:
            return self.decide_in_tx(rid, vid, mid, text, supersedes, acknowledgment, decision_kind=decision_kind)

    def list(self, rid):
        with self.store.lock:
            c = self.store.conn
            rows = c.execute(
                "SELECT a.id,a.dir_id,a.rel_path,v.id,v.digest,v.size,v.created_at,"
                "current.version_id,current.registered_at "
                "FROM work_artifacts a JOIN work_versions v ON v.artifact_id=a.id "
                "LEFT JOIN work_current_versions current ON current.artifact_id=a.id "
                "WHERE a.room_id=? ORDER BY current.registered_at DESC,a.id,"
                "v.id=current.version_id DESC,v.created_at DESC,v.rowid DESC", (rid,)).fetchall()
            submissions = c.execute(
                "SELECT s.version_id,s.origin,s.job_id,s.attempt_id,s.msg_id,s.agent_id,s.created_at "
                "FROM work_submissions s JOIN work_versions v ON v.id=s.version_id "
                "JOIN work_artifacts a ON a.id=v.artifact_id WHERE a.room_id=? "
                "ORDER BY s.created_at DESC,s.rowid DESC", (rid,)).fetchall()
            decisions = c.execute(
                "SELECT d.id,d.version_id,d.msg_id,d.actor,d.text,d.supersedes,d.created_at,d.source_text,"
                "EXISTS(SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id),"
                "COALESCE(m.human_origin='relay',0) OR EXISTS(SELECT 1 FROM dispatch_attempts x "
                "WHERE x.room_id=d.room_id AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
                "FROM work_decisions d LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
                "WHERE d.room_id=? ORDER BY d.created_at DESC,d.rowid DESC", (rid,)).fetchall()
            checks = dict(c.execute("SELECT decision_id,check_json FROM work_checks WHERE room_id=?", (rid,)))
        cache = {}
        versions = {}
        results = {}
        for aid, did, path, vid, digest, size, when, current, registered_at in rows:
            art = results.setdefault(aid, {"id": aid, "dirId": did, "path": path, "versions": [],
                                           "currentVersionId": current or vid, "registeredAt": registered_at or when})
            ver = {"id": vid, "working": self.working_status(rid, vid, cache), "sha256": digest, "size": size, "at": when,
                   "submissions": [], "decisions": []}
            art["versions"].append(ver)
            versions[vid] = ver
        for vid, *fields in submissions:
            versions[vid]["submissions"].append(dict(zip(
                ("origin", "jobId", "attemptId", "messageId", "agentId", "at"), fields)))
        for did, vid, *fields in decisions:
            versions[vid]["decisions"].append({"id": did, "working": json.loads(checks.get(did, "null")), **dict(zip(
                ("messageId", "actor", "text", "supersedes", "at", "sourceText", "superseded",
                 "requiresConfirmation"), fields))})
        return {"artifacts": list(results.values())}

    def compare(self, rid, first, second):
        with self.store.lock:
            if self._version(rid, first)[0] != self._version(rid, second)[0]:
                raise ArtifactError("请选择同一成果的两个版本")
            delivery = self._version(rid, first)[1] == "@delivery"
        return compare([self.file(rid, first), self.file(rid, second)], delivery)

    def working_status(self, rid, vid, cached=None):
        with self.store.lock:
            aid, did, rel, digest, _, _ = self._version(rid, vid)
        if did == "@delivery":
            return dict(state="delivery", label="群内交付正文 · 不含另行登记的文件", digest="")
        cached = {} if cached is None else cached
        if aid not in cached:
            try:
                cached[aid] = self._digest_copy(self._workspace_file(rid, did, rel)[0])[0]
            except (ArtifactError, OSError):
                cached[aid] = ""
        actual = cached[aid]
        if not actual:
            return dict(state="unreadable", label="工作原件不可读取 · 请核对授权及路径", digest="")
        if actual != digest:
            return dict(state="changed", label="工作原件已改动 · 原决定仅适用于留存版，请登记新版", digest=actual)
        return dict(state="same", label="工作原件与留存版一致", digest=actual)

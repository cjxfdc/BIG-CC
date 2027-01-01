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


def _publish_files(outputs, destination):
    """Publish without replacing existing paths. The manifest is always last."""
    published = []
    try:
        for src in outputs:
            dest = destination / src.name
            identity = src.stat()
            if os.name == "nt":
                # Windows rename is exclusive, including on volumes without hard links.
                os.rename(src, dest)
            else:
                os.link(src, dest)
            published.append((dest, identity))
    except BaseException as error:
        failed = []
        for path, identity in reversed(published):
            try:
                if os.path.samestat(path.lstat(), identity):
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                failed.append(path.name)
        if failed:
            raise ArtifactError("交付已中止，部分暂存文件无法撤回，请检查：" + "、".join(failed), 409) from error
        if isinstance(error, FileExistsError):
            raise ArtifactError("目标目录已有同名文件，请换新目录后重试", 409) from error
        raise


def ensure_artifacts_schema(conn):
    from agentchat_evidence_review import schema as review_schema
    from agentchat_review_trials import schema as trial_schema
    review_schema(conn)
    trial_schema(conn)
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
        CREATE TABLE IF NOT EXISTS work_artifact_revisions(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          artifact_id TEXT NOT NULL REFERENCES work_artifacts(id) ON DELETE CASCADE,
          version_id TEXT NOT NULL, registered_at INTEGER NOT NULL, origin TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_work_revision_version
          ON work_artifact_revisions(version_id,seq);
        CREATE INDEX IF NOT EXISTS idx_work_revision_artifact
          ON work_artifact_revisions(artifact_id,seq);
        CREATE TABLE IF NOT EXISTS work_registration_requests(
          room_id TEXT NOT NULL, origin TEXT NOT NULL, request_id TEXT NOT NULL,
          signature TEXT NOT NULL, version_id TEXT NOT NULL,
          PRIMARY KEY(room_id,origin,request_id));
        CREATE TABLE IF NOT EXISTS work_delivery_items(
          id TEXT PRIMARY KEY,
          room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          job_id TEXT NOT NULL DEFAULT '',
          title TEXT NOT NULL,
          required INTEGER NOT NULL DEFAULT 1,
          artifact_id TEXT NOT NULL DEFAULT '',
          version_id TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_wdi_room ON work_delivery_items(room_id, job_id);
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
          AND NOT EXISTS(SELECT 1 FROM work_artifact_revisions r
                         WHERE r.artifact_id=work_current_versions.artifact_id)
    """)
    # Existing databases know only the current snapshot, never infer an order between
    # different legacy files from timestamps or the first creation of a deduplicated blob.
    conn.execute("""
        INSERT INTO work_artifact_revisions(artifact_id,version_id,registered_at,origin)
        SELECT c.artifact_id,c.version_id,c.registered_at,'baseline' FROM work_current_versions c
        JOIN work_artifacts a ON a.id=c.artifact_id
        WHERE NOT EXISTS(SELECT 1 FROM work_artifact_revisions r
                         WHERE r.artifact_id=c.artifact_id)
    """)


def _record_revision(conn, artifact, version, when, origin):
    """Keep the immutable blob ID, but give each actual change (including A→B→A) its own order."""
    conn.execute("""
        INSERT INTO work_artifact_revisions(artifact_id,version_id,registered_at,origin)
        SELECT ?,?,?,? WHERE NOT EXISTS(
            SELECT 1 FROM work_current_versions WHERE artifact_id=? AND version_id=?)
    """, (artifact, version, when, origin, artifact, version))
    conn.execute("INSERT INTO work_current_versions VALUES(?,?,?) ON CONFLICT(artifact_id) "
                 "DO UPDATE SET version_id=excluded.version_id,registered_at=excluded.registered_at",
                 (artifact, version, when))


def revision_of(conn, vid):
    row = conn.execute("SELECT MAX(seq) FROM work_artifact_revisions WHERE version_id=?", (vid,)).fetchone()
    return row[0] or 0


def _key(prefix):
    return prefix + "_" + secrets.token_hex(10)


VALID_DECISION_KINDS = ("approve", "comment", "return")
PENDING_DECISION_KIND = "pending_review"


def normalize_decision_kind(raw):
    """显式区分 approve / return / comment；缺失、无效或无法确认的类型一律归为待核 (pending_review)。"""
    if raw is None:
        return PENDING_DECISION_KIND
    val = str(raw).strip().lower()
    return val if val in VALID_DECISION_KINDS else PENDING_DECISION_KIND


def decision_kind_from_check(check_obj_or_json):
    """从 work_checks 字典、JSON 或类型字符串读取决定类型；缺失/损坏/无效/未带显式 v3 来源的旧 approve 一律归为 pending_review。"""
    if isinstance(check_obj_or_json, dict):
        dk = normalize_decision_kind(check_obj_or_json.get("decisionKind"))
        if dk == "approve" and check_obj_or_json.get("decisionSource") != "explicit_v3":
            return PENDING_DECISION_KIND
        return dk
    if isinstance(check_obj_or_json, str) and check_obj_or_json.strip():
        s = check_obj_or_json.strip()
        if s.lower() in VALID_DECISION_KINDS or s.lower() == PENDING_DECISION_KIND:
            return normalize_decision_kind(s)
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                dk = normalize_decision_kind(parsed.get("decisionKind"))
                if dk == "approve" and parsed.get("decisionSource") != "explicit_v3":
                    return PENDING_DECISION_KIND
                return dk
        except Exception:
            return PENDING_DECISION_KIND
    return PENDING_DECISION_KIND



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
            _record_revision(c, aid, vid, registered_at, origin)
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
        _record_revision(c, artifact, vid, when, origin)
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

    def decide_in_tx(self, rid, vid, mid, text="", supersedes="", acknowledgment=None,
                     decision_kind=None, expected_sha256=""):
        """事务内落库成果决定（38-04/38-T3 单一当前有效决定链，调用方须已持 self.store.lock）。"""
        c = self.store.conn
        dk = normalize_decision_kind(decision_kind)
        vrow = self._version(rid, vid)
        artifact, v_sha = vrow[0], str(vrow[3] or "").lower()
        exp_sha = str(expected_sha256 or "").strip().lower()
        if exp_sha and exp_sha != v_sha:
            raise ArtifactError("成果版本摘要不匹配，请刷新后核对", 409)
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
            "SELECT d.id, COALESCE(wc.check_json,'') FROM work_decisions d "
            "LEFT JOIN work_checks wc ON wc.decision_id=d.id "
            "WHERE d.room_id=? AND d.version_id=? "
            "AND d.msg_id=? AND d.text=? AND d.supersedes=?", (rid, vid, mid, body, supersedes)).fetchone()
        if known:
            prev_dk = decision_kind_from_check(known[1])
            if prev_dk != dk:
                raise ArtifactError(
                    f"重复请求的决定类型（{dk}）与已记录决定类型（{prev_dk}）不一致，请刷新后以替代方式更正", 409
                )
            return {"decisionId": known[0], "idempotent": True, "decisionKind": prev_dk}
        # 38-04 & 38-T3: 对同一版本严格维持唯一当前有效决定（排除 2.6.19.0 遗留未确认代传记录）
        active_on_ver = [
            r[0] for r in c.execute(
                "SELECT d.id FROM work_decisions d "
                "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
                "WHERE d.room_id=? AND d.version_id=? "
                "AND COALESCE(m.human_origin,'authored')!='relay' "
                "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
                "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
                "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
                "ORDER BY d.created_at DESC, d.rowid DESC",
                (rid, vid)).fetchall()
        ]
        if supersedes:
            prior = c.execute(
                "SELECT 1 FROM work_decisions d JOIN work_versions v ON v.id=d.version_id "
                "WHERE d.id=? AND d.room_id=? AND v.artifact_id=? AND NOT EXISTS "
                "(SELECT 1 FROM work_decisions next WHERE next.supersedes=d.id)",
                (supersedes, rid, artifact)).fetchone()
            if not prior:
                raise ArtifactError("被替代决定已变化，请刷新", 409)
            if active_on_ver and supersedes not in active_on_ver:
                raise ArtifactError("该版本已有更新的有效决定，失效预览不得覆盖，请刷新后重试", 409)
        elif active_on_ver:
            raise ArtifactError("该版本已有当前有效决定，请刷新后基于最新决定更正或替代", 409)
        self.file(rid, vid)
        check = self.working_status(rid, vid)
        if check["state"] in ("changed", "unreadable") and acknowledgment != check:
            raise ArtifactError(check["label"] + "。如仅确认留存版，请刷新并明确勾选", 409)
        decision = _key("dec")
        c.execute("INSERT INTO work_decisions VALUES(?,?,?,?,?,?,?,?,?)",
                  (decision, rid, vid, mid, source[1], body, supersedes, now_ms(), source[0]))
        explicit_v3 = str(decision_kind or "").strip().lower() in VALID_DECISION_KINDS
        c.execute("INSERT INTO work_checks VALUES(?,?,?)",
                  (decision, rid, json.dumps({
                      **check,
                      "decisionKind": dk,
                      "decisionSource": "explicit_v3" if explicit_v3 else "unspecified",
                  }, ensure_ascii=False)))
        return {"decisionId": decision, "working": check, "decisionKind": dk}

    def decide(self, rid, vid, mid, text="", supersedes="", acknowledgment=None,
               decision_kind=None, expected_sha256=""):
        with self.store.lock, self.store.conn:
            return self.decide_in_tx(
                rid, vid, mid, text, supersedes, acknowledgment,
                decision_kind=decision_kind, expected_sha256=expected_sha256,
            )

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
            raw_chk = checks.get(did, "")
            parsed_chk = None
            if raw_chk:
                try:
                    parsed_chk = json.loads(raw_chk)
                except Exception:
                    parsed_chk = None
            dk = decision_kind_from_check(parsed_chk)
            versions[vid]["decisions"].append({"id": did, "working": parsed_chk, "decisionKind": dk, **dict(zip(
                ("messageId", "actor", "text", "supersedes", "at", "sourceText", "superseded",
                 "requiresConfirmation"), fields))})
        # 38-02: 为每份成果附加并排视图（工作文件 / 当前留存版 / 上次验收版 / 最近变动）
        for art in results.values():
            vers = art["versions"]
            cur_v = next((v for v in vers if v["id"] == art["currentVersionId"]), vers[0] if vers else None)
            last_acc = None
            for v in vers:
                for dec in v["decisions"]:
                    if dec.get("superseded") or dec.get("requiresConfirmation"):
                        continue
                    dk = decision_kind_from_check(dec.get("decisionKind") or dec.get("working"))
                    if dk == "approve":
                        last_acc = {
                            "versionId": v["id"], "sha256": v["sha256"],
                            "decisionId": dec["id"], "actor": dec["actor"],
                            "at": dec["at"], "text": dec["text"],
                        }
                        break
                if last_acc:
                    break
            wk = (cur_v or {}).get("working") or {"state": "unregistered", "label": "未登记", "digest": ""}
            if wk.get("state") == "changed":
                recent_change = "工作原件相对留存版已发生变化"
            elif wk.get("state") == "unreadable":
                recent_change = "工作原件已移走或不可读"
            elif last_acc and cur_v and last_acc["versionId"] != cur_v["id"]:
                recent_change = f"留存版已更新（上次验收版为 {last_acc['versionId']}）"
            elif last_acc:
                recent_change = "工作原件、留存版与验收版一致"
            else:
                recent_change = "已留存，尚未正式验收"
            art["sideBySide"] = {
                "working": wk,
                "retained": ({
                    "versionId": cur_v["id"], "sha256": cur_v["sha256"],
                    "size": cur_v["size"], "at": cur_v["at"],
                } if cur_v else None),
                "lastAccepted": last_acc,
                "recentChange": recent_change,
            }
        return {"artifacts": list(results.values())}

    # ---------- 38-01 交付清单 ----------
    def create_delivery_item(self, rid, title, *, required=True, job_id="", version_id=""):
        title_s = str(title or "").strip()[:160]
        if not title_s:
            raise ArtifactError("交付清单项名称不能为空")
        with self.store.lock:
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            aid = ""
            vid = str(version_id or "").strip()
            if vid:
                aid = self._version(rid, vid)[0]
                self.file(rid, vid)
            now = now_ms()
            item_id = _key("dlv")
            with self.store.conn:
                self.store.conn.execute(
                    "INSERT INTO work_delivery_items(id,room_id,job_id,title,required,artifact_id,version_id,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (item_id, rid, str(job_id or "").strip(), title_s, 1 if required else 0, aid, vid, now, now),
                )
        return {"id": item_id, "roomId": rid, "jobId": str(job_id or "").strip(),
                "title": title_s, "required": bool(required), "artifactId": aid, "versionId": vid}

    def update_delivery_item(self, rid, item_id, *, version_id=None, required=None, title=None):
        """R10: 按清单项编号持久化必交属性、标题及留存版本绑定（绝不因同名文件自动认领，亦不丢弃 required 更新）。"""
        if version_id is None and required is None and title is None:
            raise ArtifactError("请提供要更新的清单项字段")
        has_ver_arg = version_id is not None
        vid_arg = str(version_id or "").strip() if has_ver_arg else ""
        # 纯绑定调用（未修改 required/title）时必须指定非空 versionId
        if has_ver_arg and not vid_arg and required is None and title is None:
            raise ArtifactError("请指定要绑定的留存版本标识")
        if vid_arg:
            self.file(rid, vid_arg)
        with self.store.lock, self.store.conn:
            row = self.store.conn.execute(
                "SELECT id, title, required, artifact_id, version_id FROM work_delivery_items WHERE id=? AND room_id=?",
                (item_id, rid),
            ).fetchone()
            if not row:
                raise ArtifactError("交付清单项不存在", 404)
            new_title = str(title).strip()[:120] if (title is not None and str(title).strip()) else row[1]
            new_required = (1 if bool(required) else 0) if required is not None else int(row[2])
            new_aid, new_vid = row[3], row[4]
            digest = ""
            if has_ver_arg:
                if vid_arg:
                    aid, dir_id, _, digest, _, _ = self._version(rid, vid_arg)
                    if dir_id == "@delivery":
                        raise ArtifactError("群内正文不能代替必交文件附件，请绑定已登记的文件留存版本", 409)
                    new_aid, new_vid = aid, vid_arg
                elif required is None and title is None:
                    raise ArtifactError("请指定要绑定的留存版本标识")
                elif not row[4]:
                    new_aid, new_vid = "", ""
            if new_vid and not digest:
                try:
                    digest = self._version(rid, new_vid)[3]
                except ArtifactError:
                    digest = ""
            self.store.conn.execute(
                "UPDATE work_delivery_items SET title=?, required=?, artifact_id=?, version_id=?, updated_at=? "
                "WHERE id=? AND room_id=?",
                (new_title, new_required, new_aid, new_vid, now_ms(), item_id, rid),
            )
        return {
            "id": item_id,
            "roomId": rid,
            "title": new_title,
            "required": bool(new_required),
            "artifactId": new_aid,
            "versionId": new_vid,
            "sha256": digest,
        }

    def bind_delivery_item(self, rid, item_id, version_id):
        """显式绑定清单项到指定留存版本（绝不因同名文件自动认领）。"""
        return self.update_delivery_item(rid, item_id, version_id=str(version_id or ""))

    def list_delivery_items(self, rid, job_id=""):
        with self.store.lock:
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            c = self.store.conn
            sql = ("SELECT id,room_id,job_id,title,required,artifact_id,version_id,created_at,updated_at "
                   "FROM work_delivery_items WHERE room_id=?")
            args = [rid]
            if job_id:
                sql += " AND job_id=?"
                args.append(job_id)
            sql += " ORDER BY required DESC, created_at ASC"
            rows = c.execute(sql, args).fetchall()
            out = []
            for iid, r_id, jid, title, req, aid, vid, cat, uat in rows:
                sha = ""
                active_dec = None
                working = None
                accepted = False
                if vid:
                    vrow = c.execute(
                        "SELECT v.digest, a.rel_path FROM work_versions v JOIN work_artifacts a ON a.id=v.artifact_id "
                        "WHERE v.id=? AND a.room_id=?", (vid, rid)
                    ).fetchone()
                    if vrow:
                        sha = vrow[0]
                    drow = c.execute(
                        "SELECT d.id, d.actor, d.text, d.created_at, COALESCE(wc.check_json,'') "
                        "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
                        "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
                        "WHERE d.room_id=? AND d.version_id=? "
                        "AND COALESCE(m.human_origin,'authored')!='relay' "
                        "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
                        "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
                        "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
                        "ORDER BY d.created_at DESC, d.rowid DESC LIMIT 1",
                        (rid, vid),
                    ).fetchone()
                    if drow:
                        dk = decision_kind_from_check(drow[4])
                        active_dec = {"id": drow[0], "actor": drow[1], "text": drow[2], "at": drow[3], "decisionKind": dk}
                        accepted = (dk == "approve")
                out.append({
                    "id": iid, "roomId": r_id, "jobId": jid, "title": title,
                    "required": bool(req), "artifactId": aid, "versionId": vid,
                    "sha256": sha, "accepted": accepted, "activeDecision": active_dec,
                    "deliverableReady": bool(vid and accepted) if req else True,
                    "createdAt": cat, "updatedAt": uat,
                })
        for it in out:
            if it["versionId"]:
                try:
                    it["working"] = self.working_status(rid, it["versionId"])
                except ArtifactError:
                    it["working"] = {"state": "unreadable", "label": "留存版本不可读", "digest": ""}
        return {"roomId": rid, "items": out}

    # ---------- 38-05 / AC-09 / AC-23 正式交付预检与原子导出 ----------
    def _preflight_state_fingerprint(self, rid, candidate_vids, include_evidence=False):
        """Compute deterministic stamp over versions, approvals, checklist, evidence links and open items."""
        c = self.store.conn
        current_vers = sorted(
            (r[0], r[1], r[2])
            for r in c.execute(
                "SELECT c.artifact_id, c.version_id, COALESCE((SELECT MAX(seq) FROM work_artifact_revisions r "
                "WHERE r.artifact_id=c.artifact_id),0) "
                "FROM work_current_versions c JOIN work_artifacts a ON a.id=c.artifact_id "
                "WHERE a.room_id=? AND a.dir_id<>'@delivery'",
                (rid,),
            ).fetchall()
        )
        checklist = sorted(
            (r[0], r[1], int(r[2] or 0), r[3] or "")
            for r in c.execute(
                "SELECT id, title, required, version_id FROM work_delivery_items WHERE room_id=?",
                (rid,),
            ).fetchall()
        )
        decisions = sorted(
            (r[0], r[1], r[2] or "")
            for r in c.execute(
                "SELECT d.id, d.version_id, COALESCE(wc.check_json,'') "
                "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
                "WHERE d.room_id=? AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id)",
                (rid,),
            ).fetchall()
        )
        ev_max = c.execute(
            "SELECT COALESCE(MAX(seq),0), COUNT(*) FROM evidence_review_events WHERE room_id=?",
            (rid,),
        ).fetchone()
        td_open = c.execute(
            "SELECT COUNT(*) FROM task_decisions WHERE room_id=? AND answer=''",
            (rid,),
        ).fetchone()[0]
        # Include working digests for candidate versions so an external file edit invalidates stale previews.
        working_digests = []
        cached = {}
        for vid in sorted(set(candidate_vids)):
            try:
                ws = self.working_status(rid, vid, cached=cached)
                working_digests.append((vid, ws.get("state", ""), ws.get("digest", "")))
            except Exception:
                working_digests.append((vid, "error", ""))
        raw = json.dumps(
            {
                "room": rid,
                "candidates": sorted(set(candidate_vids)),
                "current": current_vers,
                "checklist": checklist,
                "decisions": decisions,
                "evidenceMax": [ev_max[0], ev_max[1]],
                "openTaskDecisions": td_open,
                "includeEvidence": bool(include_evidence),
                "remediation": c.execute(
                    "SELECT id,status,version_id,location_key,updated_at,close_evidence_json,history_json "
                    "FROM remediation_issues WHERE room_id=? ORDER BY id", (rid,)
                ).fetchall(),
                "working": working_digests,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def delivery_preflight(self, rid, *, version_ids=None, include_evidence=False):
        """AC-09 / AC-23: Enumerate versions, approvals, required status, pending reviews, waivers,
        uncovered attachments, and blockers before formal export, returning a binding preflightStamp.
        Internal review notes and mobile feedback are kept strictly out of the formal package.
        """
        with self.store.lock:
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            c = self.store.conn
            blockers = []
            files_out = []

            unanswered = c.execute(
                "SELECT id, question FROM task_decisions WHERE room_id=? AND answer=''", (rid,)
            ).fetchall()
            for td_id, q in unanswered:
                blockers.append({
                    "kind": "pending_task_decision",
                    "id": td_id,
                    "title": f"待答复拍板：{str(q or '')[:80]}",
                    "reason": "本空间仍有未答复的必答拍板问题",
                    "jump": {"panel": "decisions", "id": td_id},
                })

            checklist = c.execute(
                "SELECT id, title, required, version_id FROM work_delivery_items WHERE room_id=? ORDER BY created_at ASC",
                (rid,),
            ).fetchall()
            req_by_vid = {}
            req_vids = []
            for iid, title, req, vid in checklist:
                if req:
                    if not vid:
                        blockers.append({
                            "kind": "missing_required_file",
                            "id": iid,
                            "title": f"必交项缺件：{title}",
                            "reason": f"必交项「{title}」尚未绑定留存版本",
                            "jump": {"panel": "checklist", "id": iid},
                        })
                    else:
                        req_vids.append((iid, title, vid))
                        req_by_vid.setdefault(vid, []).append(title)

            candidate_vids = []
            if version_ids:
                candidate_vids = list(dict.fromkeys(str(v) for v in version_ids if v))
                for iid, title, rvid in req_vids:
                    if rvid not in candidate_vids:
                        blockers.append({
                            "kind": "missing_required_selection",
                            "id": iid,
                            "versionId": rvid,
                            "title": f"未选必交项：{title}",
                            "reason": f"正式导出必须包含必交项「{title}」",
                            "jump": {"panel": "checklist", "id": iid, "versionId": rvid},
                        })
            elif req_vids:
                candidate_vids = list(dict.fromkeys(v for _, _, v in req_vids))
            else:
                for v_id, chk_j in c.execute("""
                    SELECT d.version_id, COALESCE(wc.check_json,'')
                    FROM work_decisions d
                    JOIN work_versions v ON v.id=d.version_id
                    JOIN work_artifacts a ON a.id=v.artifact_id
                    LEFT JOIN work_checks wc ON wc.decision_id=d.id
                    LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id
                    WHERE d.room_id=? AND a.dir_id<>'@delivery'
                      AND COALESCE(m.human_origin,'authored')!='relay'
                      AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id
                        AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed')
                      AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id)
                    ORDER BY d.created_at DESC
                """, (rid,)):
                    if decision_kind_from_check(chk_j) == "approve" and v_id not in candidate_vids:
                        candidate_vids.append(v_id)

            if not candidate_vids:
                blockers.append({
                    "kind": "no_approved_files",
                    "id": "",
                    "title": "暂无可导出的已批准文件",
                    "reason": "没有已通过正式人工验收的文件版本可导出（群内正文不代替附件）",
                    "jump": {"panel": "artifacts"},
                })

            from agentchat_evidence_review import review_list
            ev_data = review_list(self.store, rid)
            ev_items = ev_data.get("items") or []
            linked_aids = set()
            pending_by_aid = {}
            for row in ev_items:
                prev = row["previous"]
                src_aid = (prev.get("replacement") or prev["source"]).get("artifactId")
                tgt_aid = prev["target"]["artifactId"]
                linked_aids.add(src_aid)
                linked_aids.add(tgt_aid)
                if row["status"] in ("review", "blocked"):
                    pending_by_aid.setdefault(tgt_aid, []).append({
                        "linkId": prev["id"],
                        "field": prev["field"],
                        "status": row["status"],
                        "reasons": row["reasons"],
                        "targetKey": prev["target"]["key"],
                        "sourceKey": prev["source"]["key"],
                    })

            cached_work = {}
            selected_aids = set()
            for vid in candidate_vids:
                try:
                    aid, did, rel_path, digest, suffix, size = self._version(rid, vid)
                except ArtifactError as exc:
                    blockers.append({
                        "kind": "invalid_version",
                        "versionId": vid,
                        "title": f"无效版本：{vid}",
                        "reason": str(exc),
                        "jump": {"panel": "artifacts", "versionId": vid},
                    })
                    continue
                selected_aids.add(aid)
                if did == "@delivery":
                    blockers.append({
                        "kind": "delivery_body_not_file",
                        "versionId": vid,
                        "title": Path(rel_path).name,
                        "reason": "正文留存不代替正式文件附件导出",
                        "jump": {"panel": "artifacts", "versionId": vid},
                    })
                drow = c.execute(
                    "SELECT d.id, d.actor, d.text, d.created_at, COALESCE(wc.check_json,'') "
                    "FROM work_decisions d LEFT JOIN work_checks wc ON wc.decision_id=d.id "
                    "LEFT JOIN messages m ON m.room_id=d.room_id AND m.msg_id=d.msg_id "
                    "WHERE d.room_id=? AND d.version_id=? "
                    "AND COALESCE(m.human_origin,'authored')!='relay' "
                    "AND NOT EXISTS (SELECT 1 FROM dispatch_attempts x WHERE x.room_id=d.room_id "
                    "AND x.result_msg_id=d.msg_id AND x.outcome_type='human_confirmed') "
                    "AND NOT EXISTS (SELECT 1 FROM work_decisions nx WHERE nx.supersedes=d.id) "
                    "ORDER BY d.created_at DESC, d.rowid DESC LIMIT 1",
                    (rid, vid),
                ).fetchone()
                dk = decision_kind_from_check(drow[4]) if drow else "none"
                cur_row = c.execute(
                    "SELECT version_id FROM work_current_versions WHERE artifact_id=?", (aid,)
                ).fetchone()
                cur_vid = cur_row[0] if cur_row else ""
                is_current = cur_vid == vid
                ws = self.working_status(rid, vid, cached=cached_work)
                pend_links = pending_by_aid.get(aid, [])

                if dk != "approve":
                    blockers.append({
                        "kind": "unapproved_version",
                        "artifactId": aid,
                        "versionId": vid,
                        "title": Path(rel_path).name,
                        "reason": f"版本 {vid}（{rel_path}）尚未获得当前有效批准决定（当前状态：{dk}）",
                        "jump": {"panel": "artifacts", "artifactId": aid, "versionId": vid},
                    })
                if not is_current:
                    blockers.append({
                        "kind": "stale_version",
                        "artifactId": aid,
                        "versionId": vid,
                        "currentVersionId": cur_vid,
                        "title": Path(rel_path).name,
                        "reason": f"文件已有更新的当前留存版本（{cur_vid}），请核对并确认导出版本",
                        "jump": {"panel": "artifacts", "artifactId": aid, "versionId": cur_vid},
                    })
                if ws.get("state") == "unreadable":
                    blockers.append({
                        "kind": "working_unreadable", "artifactId": aid, "versionId": vid,
                        "title": Path(rel_path).name, "reason": "工作原件无法读取，请核对路径和授权后再导出",
                        "jump": {"panel": "artifacts", "artifactId": aid, "versionId": vid},
                    })
                if ws.get("state") == "changed":
                    blockers.append({
                        "kind": "working_changed",
                        "artifactId": aid,
                        "versionId": vid,
                        "title": Path(rel_path).name,
                        "reason": "工作原件已改动，原批准仅适用于留存版，请先登记新版并复核",
                        "jump": {"panel": "artifacts", "artifactId": aid, "versionId": vid},
                    })
                for pl in pend_links:
                    blockers.append({
                        "kind": "pending_evidence_review",
                        "id": pl["linkId"],
                        "artifactId": aid,
                        "versionId": vid,
                        "locationKey": pl["targetKey"],
                        "title": f"{Path(rel_path).name} · {pl['field']}",
                        "reason": "依据待复核，" + ("，".join(pl["reasons"]) or "请完成材料回查"),
                        "jump": {"panel": "evidence", "linkId": pl["linkId"], "versionId": vid, "locationKey": pl["targetKey"]},
                    })

                files_out.append({
                    "artifactId": aid,
                    "versionId": vid,
                    "currentVersionId": cur_vid,
                    "isCurrent": is_current,
                    "path": rel_path,
                    "fileName": Path(rel_path).name,
                    "sha256": digest,
                    "size": size,
                    "suffix": suffix,
                    "required": vid in req_by_vid,
                    "requiredTitles": req_by_vid.get(vid, []),
                    "approvalStatus": dk,
                    "decisionId": drow[0] if drow else "",
                    "acceptedBy": drow[1] if drow else "",
                    "acceptedAt": drow[3] if drow else 0,
                    "working": ws,
                    "pendingReviewPositions": pend_links,
                    "hasEvidenceLinks": aid in linked_aids,
                })

            # Uncovered attachments registered in this room without any evidence link
            uncovered = []
            for aid, rel_path, cur_vid in c.execute("""
                SELECT a.id, a.rel_path, c.version_id
                  FROM work_artifacts a
                  JOIN work_current_versions c ON c.artifact_id=a.id
                 WHERE a.room_id=? AND a.dir_id<>'@delivery'
                 ORDER BY c.registered_at DESC
            """, (rid,)).fetchall():
                if aid not in linked_aids:
                    uncovered.append({
                        "artifactId": aid,
                        "versionId": cur_vid,
                        "path": rel_path,
                        "fileName": Path(rel_path).name,
                        "selectedForExport": aid in selected_aids,
                        "status": "uncovered",
                        "label": "尚未核对（未建立依据关联）",
                    })

            # Follow only retained upstream positions used by the selected files.
            from agentchat_evidence_review import _edge
            upstream = {}
            for row in ev_items:
                src, dest = _edge(row["previous"])
                upstream.setdefault(dest, []).append(src)
            needed = set()
            pending = [key for key in upstream if key[0] in selected_aids]
            while pending:
                point = pending.pop()
                if point not in needed:
                    needed.add(point)
                    pending.extend(upstream.get(point, ()))
            for iid, ino, status, aid, vid, loc, history in c.execute("""
                    SELECT i.id,i.issue_no,i.status,v.artifact_id,i.version_id,i.location_key,i.history_json
                      FROM remediation_issues i LEFT JOIN work_versions v ON v.id=i.version_id
                     WHERE i.room_id=? AND i.status NOT IN ('waived','closed','confirmed')""", (rid,)):
                positions = {(aid, loc)}
                for event in json.loads(history or "[]"):
                    ref = event.get("original")
                    if ref:
                        positions.add((ref.get("artifactId"), ref.get("key")))
                if any(a in selected_aids for a, _ in positions) or positions.intersection(needed):
                    blockers.append({
                        "kind":"pending_remediation", "id":iid, "title":ino, "versionId":vid,
                        "reason":f"整改项 {ino} 尚未确认解决或记录豁免，请先完成复核",
                        "jump":{"panel":"remediation", "issueId":iid, "versionId":vid, "locationKey":loc},
                    })

            # Explicit waivers (from remediation_issues if table exists)
            waivers = []
            has_rem = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remediation_issues'"
            ).fetchone()
            if has_rem:
                for iid, ino, req_txt, ver, loc, ce_json, upd in c.execute(
                    "SELECT id, issue_no, requirement, version_id, location_key, close_evidence_json, updated_at "
                    "FROM remediation_issues WHERE room_id=? AND status='waived' ORDER BY updated_at DESC",
                    (rid,),
                ).fetchall():
                    ce = json.loads(ce_json or "{}")
                    waivers.append({
                        "issueId": iid,
                        "issueNo": ino,
                        "requirement": req_txt,
                        "versionId": ver,
                        "locationKey": loc,
                        "reason": ce.get("reason") or "",
                        "waivedBy": ce.get("waivedBy") or ce.get("reviewer") or "",
                        "waivedAt": upd,
                    })

            if include_evidence and not any(r["status"] in ("confirmed", "retained") for r in ev_items
                                           if r["previous"]["target"]["artifactId"] in selected_aids):
                blockers.append({
                    "kind": "no_confirmed_evidence",
                    "id": "",
                    "title": "尚无已确认的依据关联",
                    "reason": "已勾选附带离线依据索引，但所选文件尚无已确认的依据关联",
                    "jump": {"panel": "evidence"},
                })

            stamp = self._preflight_state_fingerprint(rid, candidate_vids, include_evidence)
            return {
                "roomId": rid,
                "canExport": len(blockers) == 0,
                "preflightStamp": stamp,
                "files": files_out,
                "blockers": blockers,
                "blockerCount": len(blockers),
                "waivers": waivers,
                "uncoveredFiles": uncovered,
                "formalPackageIsolation": {
                    "containsInternalNotes": False,
                    "containsMobileFeedback": False,
                    "containsBlindTrialDetails": False,
                    "note": "正式交付包仅包含获准交付文件与可选离线依据索引；内部查证记录、手机意见与盲评材料均与正式包隔离。",
                },
            }

    def export_accepted(self, rid, target_dir, *, version_ids=None, interrupt_after=0,
                        include_evidence=False, preflight_stamp=""):
        """从已验收快照导出至新目录；缺件、损坏、尚有必答问题、预览后变动或中断时绝不产生成功记录。"""
        import agentchat_files as files
        dest_root = Path(str(target_dir or "").strip())
        if not dest_root.is_absolute() or not files.local(dest_root):
            raise ArtifactError("导出目标必须为有效的本机绝对目录路径")
        with self.store.lock:
            if not self.store.room(rid):
                raise ArtifactError("空间不存在", 404)
            c = self.store.conn
            # A preview stamp detects changes. It is never a permission to export.
            prepared = self.delivery_preflight(rid, version_ids=version_ids, include_evidence=include_evidence)
            initial_stamp = prepared["preflightStamp"]
            if preflight_stamp and preflight_stamp != initial_stamp:
                raise ArtifactError("交付预检已失效，文件、附件、批准或整改状态已变化，请刷新并核对", 409)
            if not prepared["canExport"]:
                raise ArtifactError("已阻止正式导出，" + "；".join(
                    row["reason"] for row in prepared["blockers"][:4]), 409)
            export_specs = prepared["files"]
            candidate_vids = [f["versionId"] for f in export_specs]
            unverified_scope = []
            optional = c.execute("SELECT COUNT(*) FROM work_delivery_items "
                                 "WHERE room_id=? AND required=0 AND COALESCE(version_id,'')=''", (rid,)).fetchone()[0]
            if optional:
                unverified_scope.append(f"{optional} 项可选交付件未绑定文件")

        from agentchat_evidence_review import delivery_evidence, evidence_html
        evidence = delivery_evidence(self.store, rid, export_specs)
        if include_evidence and not evidence:
            raise ArtifactError("当前交付尚无已确认的依据关联，请先建立关联或取消附带索引", 409)

        # 3) 逐份核对快照完整性（损坏立刻阻断，零落盘）
        verified_sources = []
        for spec in export_specs:
            src_path = self.file(rid, spec["versionId"], working=False)
            verified_sources.append((spec, src_path))

        # 4) 暂存目录复制 + 同名重命名 + 落盘后二次 SHA-256 校验，最后原子落盘成功清单
        manifest_final = dest_root / "formal-delivery-manifest.json"
        if os.path.lexists(manifest_final):
            raise ArtifactError("该目录已有正式交付清单，请选择新目录，避免混入上次交付", 409)
        dest_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".export-staging-", dir=dest_root))
        exported_files = []
        used_names = {manifest_final.name.casefold()}
        copied_count = 0
        try:
            for spec, src_path in verified_sources:
                base_name = spec["fileName"]
                stem, suf = Path(base_name).stem, Path(base_name).suffix
                out_name = base_name
                seq_n = 2
                while out_name.casefold() in used_names or (dest_root / out_name).exists():
                    out_name = f"{stem} ({seq_n}){suf}"
                    seq_n += 1
                used_names.add(out_name.casefold())
                stage_file = staging / out_name
                shutil.copyfile(src_path, stage_file)
                copied_count += 1
                if interrupt_after and copied_count >= int(interrupt_after):
                    raise OSError("模拟导出过程意外中断")
                # 校验复制结果字节摘要与快照完全一致
                actual_sha, actual_size = self._digest_copy(stage_file)
                if actual_sha != spec["sha256"] or actual_size != spec["size"]:
                    raise ArtifactError(f"导出文件 {out_name} 校验不一致，已中止导出", 409)
                exported_files.append({
                    "exportName": out_name,
                    "originalPath": spec["fileName"],
                    "artifactId": spec["artifactId"],
                    "versionId": spec["versionId"],
                    "sha256": actual_sha,
                    "size": actual_size,
                    "acceptedAt": spec["acceptedAt"],
                    "acceptedBy": spec["acceptedBy"],
                    "decisionId": spec["decisionId"],
                    "decisionKind": "approve",
                })

            unverified_scope.append("外部编辑工具自行写入或未登记至本系统的工作副本不在本次正式验收范围内。")
            manifest = {
                "formalDelivery": True,
                "roomId": rid,
                "exportedAt": now_ms(),
                "fileCount": len(exported_files),
                "files": exported_files,
                "unverifiedScope": unverified_scope,
            }
            if include_evidence:
                name = "交付依据索引.html"
                n = 1
                while name.casefold() in used_names or os.path.lexists(dest_root / name):
                    n += 1
                    name = f"交付依据索引 ({n}).html"
                page = staging / name
                page.write_text(evidence_html(evidence), encoding="utf-8")
                manifest["evidenceIndex"] = dict(exportName=name, sha256=self._digest_copy(page)[0],
                                                 count=len(evidence), links=evidence)
            manifest_stage = staging / "formal-delivery-manifest.json"
            manifest_stage.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

            # 全部校验通过后依次移入最终目录，最后放清单文件（清单存在才代表正式导出成功！）
            with self.store.write_transaction() as conn:
                if self._preflight_state_fingerprint(rid, candidate_vids, include_evidence) != initial_stamp:
                    raise ArtifactError("导出前检测到文件版本、附件、关联或批准状态发生变化，已中止混版导出，请刷新预检", 409)
                if evidence != delivery_evidence(self.store, rid, export_specs):
                    raise ArtifactError("回查记录已更新，请刷新后重新导出", 409)
                if conn.execute("SELECT 1 FROM task_decisions WHERE room_id=? AND answer='' LIMIT 1", (rid,)).fetchone():
                    raise ArtifactError("有新的待办拍板，请处理后再导出", 409)
                if any(v not in candidate_vids for (v,) in conn.execute(
                        "SELECT version_id FROM work_delivery_items WHERE room_id=? AND required=1", (rid,))):
                    raise ArtifactError("必交清单已变化，请重新核对", 409)
                for spec in export_specs:
                    if conn.execute("SELECT 1 FROM work_decisions WHERE supersedes=?", (spec["decisionId"],)).fetchone():
                        raise ArtifactError("批准决定已变更，请刷新后重新导出", 409)
                outputs = [staging / item["exportName"] for item in exported_files]
                if include_evidence:
                    outputs.append(page)
                outputs.append(manifest_stage)
                _publish_files(outputs, dest_root)
            return {"ok": True, "exportDir": str(dest_root), "manifestPath": str(manifest_final), "manifest": manifest}
        except Exception:
            # 中断或异常时清理暂存，绝不留下 formal-delivery-manifest.json 假成功记录
            shutil.rmtree(staging, ignore_errors=True)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    def compare(self, rid, first, second):
        with self.store.lock:
            if self._version(rid, first)[0] != self._version(rid, second)[0]:
                raise ArtifactError("请选择同一成果的两个版本")
            delivery = self._version(rid, first)[1] == "@delivery"
        res = compare([self.file(rid, first), self.file(rid, second)], delivery)
        res["firstVersionId"] = first
        res["secondVersionId"] = second
        return res

    def extract_evidence(self, rid, vid, *, sheet=None, cell_range=None, header_row=1, key_fields=None):
        """39-01/39-03/R13: 从留存版本只读提取统一证据记录（严禁改动原件或编造页码）；受 office_evidence 开关控制。"""
        from agentchat_office_evidence import (
            EXTRACTOR_VERSION, extract_docx_extra_parts, extract_xlsx_evidence,
            infer_basis_hints, make_evidence_record, parse_number_and_unit,
        )
        from agentchat_comparison import extract as comp_extract
        path = self.file(rid, vid)
        suf = path.suffix.lower()
        if suf in (".docx", ".xlsx"):
            import agentchat_resilience as _res_sw
            if not _res_sw.is_feature_enabled(self.store, "office_evidence"):
                raise ArtifactError(
                    "Word / Excel 只读证据核对开关已停用，已停止新建结构化解析与跨文件对照（历史留存快照仍可只读查看）",
                    503,
                )
        working = self.working_status(rid, vid)
        if suf == ".xlsx":
            res = extract_xlsx_evidence(
                path, sheet=sheet, cell_range=cell_range, header_row=header_row,
                key_fields=key_fields, version_id=vid,
            )
            return {
                "versionId": vid, "kind": "xlsx", "extractorVersion": EXTRACTOR_VERSION,
                "sheets": res.get("sheets") or [], "sheetNames": res.get("sheetNames") or [],
                "evidence": res.get("evidence") or [], "warnings": res.get("warnings") or [],
                "unverifiedItems": res.get("unverifiedItems") or [],
                "downgradeGuidance": res.get("downgradeGuidance") or "",
                "limits": res.get("limits") or {}, "working": working,
            }
        items, _, warnings = comp_extract(path)
        extra = extract_docx_extra_parts(path, version_id=vid) if suf == ".docx" else {}
        records = []
        for k, (loc, txt) in items.items():
            parsed = parse_number_and_unit(txt)
            hints = infer_basis_hints(txt)
            part_name = ("word/header" if k.startswith("H") else "word/footer" if k.startswith("F")
                         else "word/comments.xml" if k.startswith("CM") else ("word/document.xml" if suf == ".docx" else "text"))
            records.append(make_evidence_record(
                version_id=vid, part=part_name, key=k, location=loc, raw_text=txt,
                value=parsed["value"] if parsed else "", unit=parsed["unit"] if parsed else "",
                basis=hints.get("scope") or "",
                extract_method="docx_xml" if suf == ".docx" else "utf8_line",
                confidence="verified_location",
            ))
        return {
            "versionId": vid, "kind": "docx" if suf == ".docx" else "text",
            "extractorVersion": EXTRACTOR_VERSION,
            "evidence": records, "revisions": extra.get("revisions") or [],
            "warnings": warnings, "unverifiedItems": extra.get("unverifiedItems") or [],
            "downgradeGuidance": extra.get("downgradeGuidance") or "",
            "limits": extra.get("limits") or {}, "working": working,
        }

    def cross_compare(self, rid, first_vid, second_vid, mappings):
        """39-04/R13: 对本空间内两个留存版本执行只读跨文件对照（受 office_evidence 开关控制）。"""
        import agentchat_resilience as _res_sw
        if not _res_sw.is_feature_enabled(self.store, "office_evidence"):
            raise ArtifactError(
                "Word / Excel 只读证据核对开关已停用，已停止新建结构化解析与跨文件对照（历史留存快照仍可只读查看）",
                503,
            )
        from agentchat_office_evidence import cross_file_compare
        if not isinstance(mappings, list) or not mappings or len(mappings) > 60:
            raise ArtifactError("请提供 1 至 60 项跨文件对照映射")
        left_p = self.file(rid, first_vid)
        right_p = self.file(rid, second_vid)
        return cross_file_compare(
            left_p, right_p, mappings,
            left_version_id=first_vid, right_version_id=second_vid,
        )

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

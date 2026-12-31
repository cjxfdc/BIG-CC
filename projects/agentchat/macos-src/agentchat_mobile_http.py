"""Same-origin HTTP + SSE transport for the independent AgentChat mobile gateway."""
import agentchat_log as _diagnostics
from agentchat_security import clean_headers, parse_body
import gzip
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
import json
import logging
import mimetypes
import re
import tempfile
from urllib.parse import parse_qs, quote, urlsplit

from agentchat_artifacts import ArtifactError
from agentchat_compose import ComposeError
from agentchat_mobile import (
    MAX_SSE_PER_DEVICE,
    MobileError,
    PAIR_TTL_MS,
    SESSION_TTL_MS,
    field,
    number,
)

PREFIX = "/api/mobile/v1"
PAIR_COOKIE = "__Host-agentchat-pair"
SESSION_COOKIE = "__Host-agentchat-mobile"
MOBILE_FILES = {
    "/": ("mobile.html", "text/html; charset=utf-8"),
    "/mobile.css": ("mobile.css", "text/css; charset=utf-8"),
    "/mobile.js": ("mobile.js", "text/javascript; charset=utf-8"),
    "/workspace-tools.js": ("workspace-tools.js", "text/javascript; charset=utf-8"),
    "/workspace-tools.css": ("workspace-tools.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": ("mobile-manifest.json", "application/manifest+json; charset=utf-8"),
}
logger = logging.getLogger(__name__)


NATIVE_ORIGINS = frozenset(("https://localhost", "capacitor://localhost"))


def mobile_handler(gateway, origin):
    host = urlsplit(origin).netloc.lower()

    class MobileHandler(BaseHTTPRequestHandler):
        server_version = "AgentChat-Mobile"
        sys_version = ""

        def setup(self):
            self.request.settimeout(45)
            super().setup()

        def finish(self):
            try:
                super().finish()
            finally:
                gateway.store.release_thread()

        def log_message(self, format, *args):
            pass

        def _cookie(self, key):
            try:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                return cookies[key].value[:130] if key in cookies else ""
            except CookieError:
                return ""

        def _bearer_token(self):
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()[:160]
            return ""

        def _is_native(self):
            return self.headers.get("X-AgentChat-Native") == "1"

        def _allowed_origin(self):
            req_orig = (self.headers.get("Origin") or "").strip()
            if req_orig == origin:
                return req_orig
            if self._is_native() and req_orig in NATIVE_ORIGINS:
                return req_orig
            return ""

        def _pair_secret(self):
            header = (self.headers.get("X-AgentChat-Pair") or "").strip()
            browser = self._cookie(PAIR_COOKIE)
            if len(header)>130 or (header and not self._is_native()) or (browser and self._is_native()):
                raise MobileError(400, "auth_conflict", "配对凭据与通道不一致，请重新配对")
            return header if self._is_native() else browser

        def _auth_token(self):
            # 审计 §五.3：严格区分原生 App（Bearer + X-AgentChat-Native: 1）与浏览器（__Host- Cookie），拒绝凭据冲突
            bt = self._bearer_token()
            ck = self._cookie(SESSION_COOKIE)
            if self._is_native():
                if ck:
                    raise MobileError(400, "auth_conflict", "客户端鉴权凭据冲突，请重新配对")
                return bt
            if bt and ck and bt != ck:
                raise MobileError(400, "auth_conflict", "浏览器鉴权凭据冲突")
            if bt:
                raise MobileError(401, "native_header_required", "请使用对应的客户端鉴权方式")
            return ck

        def _headers(self, code, media, length=None, *, inline_media=False, **extra):
            self.send_response(code)
            self.send_header("Content-Type", media)
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Permissions-Policy", "geolocation=(), microphone=(), payment=(), usb=()")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if not inline_media:
                self.send_header("X-Frame-Options", "DENY")
            if self.headers.get("Host", "").lower() == host and not host.startswith("127."):
                self.send_header("Strict-Transport-Security", "max-age=2592000")
            req_orig = (self.headers.get("Origin") or "").strip()
            vary_parts = []
            if req_orig in NATIVE_ORIGINS and self._is_native():
                self.send_header("Access-Control-Allow-Origin", req_orig)
                self.send_header("Access-Control-Expose-Headers", "Content-Disposition, ETag, Content-Range, X-AgentChat-APK-SHA256, X-AgentChat-Version-Id, X-AgentChat-Sha256")
                vary_parts.append("Origin")
            if extra.get("Content_Encoding"):
                vary_parts.append("Accept-Encoding")
            if vary_parts:
                self.send_header("Vary", ", ".join(vary_parts))
            if inline_media:
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; img-src 'self'; object-src 'self'; "
                                 "frame-ancestors 'self'; base-uri 'none'")
            else:
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'self'; style-src 'self'; "
                                 "img-src 'self' data: blob:; frame-src 'self' blob:; connect-src 'self'; "
                                 "manifest-src 'self'; frame-ancestors 'none'; "
                                 "base-uri 'none'; form-action 'self'")
            for key, value in extra.items():
                self.send_header(key.replace("_", "-"), str(value))
            self.end_headers()

        def _json(self, value, code=200, cookie=None, clear_cookie=None):
            body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {}
            if len(body) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                body = gzip.compress(body, compresslevel=6)
                headers["Content_Encoding"] = "gzip"
            if cookie:
                name, token = cookie
                ttl = (PAIR_TTL_MS if name == PAIR_COOKIE else SESSION_TTL_MS) // 1000
                headers["Set_Cookie"] = (
                    f"{name}={token}; Max-Age={ttl}; Path=/; Secure; HttpOnly; SameSite=Strict")
            elif clear_cookie:
                headers["Set_Cookie"] = (
                    f"{clear_cookie}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict")
            try:
                self._headers(code, "application/json; charset=utf-8", len(body), **headers)
                self.wfile.write(body)
            except (ConnectionError, TimeoutError):
                self.close_connection = True

        def _check_origin_csrf(self):
            if not self._allowed_origin() or self.headers.get("X-AgentChat-Mobile") != "1":
                raise MobileError(403, "bad_origin", "请求来源无效")

        def _body(self):
            self._check_origin_csrf()
            if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
                raise MobileError(415, "bad_media", "仅接受 JSON 请求")
            length = number(self.headers.get("Content-Length"), 0)
            if not 0 < length <= 150_000:
                raise MobileError(413, "body_size", "请求内容超出限制")
            try:
                value = parse_body(self._read_exact(length))
            except (UnicodeError, ValueError, RecursionError) as err:
                raise MobileError(400, "bad_input", "请求内容无法读取") from err
            if not isinstance(value, dict):
                raise MobileError(400, "bad_input", "请求内容无效")
            return value

        def _binary_chunk(self):
            self._check_origin_csrf()
            if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/octet-stream":
                raise MobileError(415, "bad_media", "上传分片须使用 application/octet-stream")
            length = number(self.headers.get("Content-Length"), 0)
            if not 0 < length <= 2 * 1024 * 1024:
                raise MobileError(413, "body_size", "单分片大小超出限制（上限 2 MB）")
            return self._read_exact(length)

        def _read_exact(self, length):
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise MobileError(400, "incomplete", "请求未接收完整")
            return raw

        def _download(self, token, rid, vid, inline=False, expected_sha=""):
            with gateway.store.lock:
                dev, _, _ = gateway._access_in_tx(token, rid, "download")
                _, _, rel_path, fingerprint, suffix, size = gateway.store.artifacts._version(rid, vid)
            exp = str(expected_sha or "").strip().lower()
            if exp and exp != str(fingerprint or "").lower():
                raise MobileError(409, "sha_mismatch", "下载版本摘要与预览不一致，请刷新核对")
            path = gateway.store.artifacts.file(rid, vid)
            filename = rel_path.replace("\\", "/").rsplit("/", 1)[-1]
            suf = (suffix or path.suffix).lower()
            allow_inline = inline and suf in (".pdf", ".png", ".jpg", ".jpeg")
            media = "application/octet-stream"
            if allow_inline:
                media = "application/pdf" if suf == ".pdf" else (mimetypes.guess_type(filename)[0] or "image/png")
            begin, end = 0, max(0, size - 1)
            disp = "inline" if allow_inline else "attachment"
            headers = {
                "Content_Disposition": f"{disp}; filename*=UTF-8''" + quote(filename, safe=""),
                "ETag": f'"{fingerprint}"',
                "Accept_Ranges": "bytes",
                "X_AgentChat_Version_Id": vid,
                "X_AgentChat_Sha256": fingerprint,
            }
            byte_range = self.headers.get("Range")
            if byte_range and self.headers.get("If-Range", headers["ETag"]) != headers["ETag"]:
                byte_range = None
            if byte_range and size > 0:
                match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", byte_range)
                if match and match[1]:
                    begin = int(match[1])
                    end = min(end, int(match[2])) if match[2] else end
                elif match and match[2]:
                    begin = max(0, size - int(match[2]))
                if not match or not (match[1] or match[2]) or not 0 <= begin <= end < size:
                    self._headers(416, "application/octet-stream", 0, Content_Range=f"bytes */{size}")
                    return
                headers["Content_Range"] = f"bytes {begin}-{end}/{size}"
            with gateway.store.lock:
                dev, _, _ = gateway._access_in_tx(token, rid, "download")
                gateway._audit_in_tx(dev["id"], rid, "preview_stream" if allow_inline else "download_started", vid)
                gateway.store.conn.commit()
                checked_rev = getattr(gateway.store, "write_rev", -1)
            with path.open("rb") as stream:
                length = (end - begin + 1) if size > 0 else 0
                stream.seek(begin)
                self._headers(206 if (byte_range and size > 0) else 200, media, length,
                              inline_media=allow_inline, **headers)
                try:
                    chunks_since_check = 0
                    while length:
                        cur_rev = getattr(gateway.store, "write_rev", -1)
                        if cur_rev != checked_rev or chunks_since_check >= 16:
                            with gateway.store.lock:
                                gateway._access_in_tx(token, rid, "download")
                                checked_rev = getattr(gateway.store, "write_rev", -1)
                            chunks_since_check = 0
                        chunk = stream.read(min(length, 65536))
                        if not chunk:
                            self.close_connection = True
                            return
                        self.wfile.write(chunk)
                        length -= len(chunk)
                        chunks_since_check += 1
                except (MobileError, OSError):
                    self.close_connection = True

        def _download_workspace_file(self, token, rid, dir_id, rel_path, expected_sha=""):
            did = str(dir_id or "").strip()
            raw_rel = str(rel_path or "").strip()
            if not did or not raw_rel:
                raise MobileError(400, "bad_path", "缺少目录或相对路径参数")
            with gateway.store.lock:
                dev, _, _ = gateway._access_in_tx(token, rid, "download")
            path, rel = gateway.store.artifacts._workspace_file(rid, did, raw_rel)
            # Keep the ETag, length and actual streamed bytes tied to a single read.
            with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b") as stream:
                fingerprint, size = gateway.store.artifacts._digest_copy(path, stream)
                gateway._match_workspace_digest(expected_sha, fingerprint)
                stream.seek(0)
                filename = rel.replace("\\", "/").rsplit("/", 1)[-1]
                media = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                headers = {
                    "Content_Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe=""),
                    "ETag": f'"{fingerprint}"',
                }
                with gateway.store.lock, gateway.store.conn:
                    dev, _, _ = gateway._access_in_tx(token, rid, "download")
                    if gateway.store.artifacts._workspace_file(rid, did, raw_rel)[0] != path:
                        raise MobileError(409, "workspace_changed", "目录映射已变化，请刷新成果")
                    gateway._audit_in_tx(dev["id"], rid, "workspace_download", rel[:120])
                    checked_rev = getattr(gateway.store, "write_rev", -1)
                length = size
                self._headers(200, media, length, **headers)
                try:
                    chunks_since_check = 0
                    while length:
                        cur_rev = getattr(gateway.store, "write_rev", -1)
                        if cur_rev != checked_rev or chunks_since_check >= 16:
                            with gateway.store.lock:
                                gateway._access_in_tx(token, rid, "download")
                                checked_rev = getattr(gateway.store, "write_rev", -1)
                            chunks_since_check = 0
                        chunk = stream.read(min(length, 65536))
                        if not chunk:
                            self.close_connection = True
                            return
                        self.wfile.write(chunk)
                        length -= len(chunk)
                        chunks_since_check += 1
                except (MobileError, OSError):
                    self.close_connection = True

        def _stream(self, token, query):
            """脱敏 SSE 事件流：支持 Last-Event-ID 续接，缺口/换代发 resync，撤权立即断开。"""
            with gateway.store.lock:
                dev = gateway._load_device_in_tx(token)
                self.store_commit_safe()
                did = dev["id"]
                allowed_rids = {
                    r["id"] for r in gateway.store.rooms()
                    if "view" in gateway._effective_caps_in_tx(dev, r)
                }
            with gateway.ev_cond:
                cur_cnt = gateway.sse_counts.get(did, 0)
                if sum(gateway.sse_counts.values()) >= 32 or cur_cnt >= MAX_SSE_PER_DEVICE:
                    raise MobileError(429, "too_many_streams", "当前设备已达最大实时连接数")
                gateway.sse_counts[did] = cur_cnt + 1
            try:
                self.request.settimeout(30)
                self._headers(200, "text/event-stream; charset=utf-8", None,
                              X_Accel_Buffering="no", Connection="keep-alive")
                raw_last = self.headers.get("Last-Event-ID") or (parse_qs(query).get("lastEventId") or [""])[0]
                last_id = int(raw_last) if re.fullmatch("[0-9]{1,18}", raw_last) else 0
                req_epoch = (parse_qs(query).get("epoch") or [""])[0]
                need_resync = bool((req_epoch and req_epoch != gateway.epoch)
                                   or last_id > gateway.ev_seq
                                   or (last_id > 0 and (not gateway.ev_ring or last_id < gateway.ev_ring[0]["id"] - 1)))
                if need_resync:
                    payload = json.dumps({"epoch": gateway.epoch, "reason": "gap_or_epoch"}, ensure_ascii=False)
                    self.wfile.write(f"id: {gateway.ev_seq}\nevent: resync\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_id = gateway.ev_seq
                else:
                    hello = json.dumps({"epoch": gateway.epoch, "eventId": gateway.ev_seq}, ensure_ascii=False)
                    self.wfile.write(f"id: {gateway.ev_seq}\nevent: hello\ndata: {hello}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if last_id == 0:
                        last_id = gateway.ev_seq

                while True:
                    # 等待前先检查监听与设备有效性
                    with gateway.store.lock:
                        if gateway.listener is not self.server:
                            return
                        try:
                            gateway._load_device_in_tx(token)
                        except MobileError as exc:
                            event = "suspended" if exc.code == "device_suspended" else "revoked"
                        else:
                            event = ""
                    if event:
                        self.wfile.write(("event: " + event + "\ndata: {}\n\n").encode())
                        self.wfile.flush()
                        return
                    pending = []
                    with gateway.ev_cond:
                        if gateway.ev_seq <= last_id:
                            gateway.ev_cond.wait(timeout=12.0)
                        for ev in gateway.ev_ring:
                            if ev["id"] > last_id:
                                pending.append(ev)
                    if not pending:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    # 审计 §五.1：唤醒后、发送前重新计算当前设备可见空间与权限，绝不遗漏新建空间！
                    with gateway.store.lock:
                        if gateway.listener is not self.server:
                            return
                        try:
                            dev = gateway._load_device_in_tx(token)
                            allowed_rids = {
                                r["id"] for r in gateway.store.rooms()
                                if "view" in gateway._effective_caps_in_tx(dev, r)
                            }
                            cat_ver = gateway._catalog_version_in_tx()
                        except MobileError as exc:
                            event = "suspended" if exc.code == "device_suspended" else "revoked"
                        else:
                            event = ""
                    if event:
                        self.wfile.write(("event: " + event + "\ndata: {}\n\n").encode())
                        self.wfile.flush()
                        return
                    wrote_any = False
                    for ev in pending:
                        last_id = ev["id"]
                        ev_rid = ev.get("roomId") or ""
                        if ev_rid and ev_rid not in allowed_rids:
                            continue
                        out_ev = dict(ev)
                        if out_ev.get("type") == "catalog_changed":
                            out_ev["roomId"] = ""
                            out_ev["catalogVersion"] = cat_ver
                        data_s = json.dumps(out_ev, ensure_ascii=False)
                        self.wfile.write(f"id: {ev['id']}\nevent: update\ndata: {data_s}\n\n".encode("utf-8"))
                        wrote_any = True
                    if wrote_any:
                        self.wfile.flush()
            except (ConnectionError, BrokenPipeError, TimeoutError, OSError):
                self.close_connection = True
            finally:
                with gateway.ev_cond:
                    rem = gateway.sse_counts.get(did, 1) - 1
                    if rem <= 0:
                        gateway.sse_counts.pop(did, None)
                    else:
                        gateway.sse_counts[did] = rem

        def store_commit_safe(self):
            try:
                gateway.store.conn.commit()
            except Exception:
                _diagnostics.failure()

        def _get(self, path, query, token):
            if path in MOBILE_FILES:
                name, media = MOBILE_FILES[path]
                body = (gateway.ui_dir / name).read_bytes()
                self._headers(200, media, len(body))
                self.wfile.write(body)
                return
            if path == PREFIX + "/health":
                return self._json({"ok": True, "service": "agentchat-mobile"})
            if path == PREFIX + "/device":
                return self._json(gateway.device_info(token))
            if path == PREFIX + "/spaces":
                return self._json(gateway.spaces(token))
            if path == PREFIX + "/returns":
                qs = {k: v[0] for k, v in parse_qs(query, max_num_fields=8).items()}
                return self._json(gateway.list_returns(token, qs))
            if path == PREFIX + "/inbox":
                return self._json(gateway.inbox(token))
            if path == PREFIX + "/workboard":
                return self._json(gateway.workboard(token))
            if path == PREFIX + "/workbench/global":
                qs_g = {k: v[0] for k, v in parse_qs(query, max_num_fields=12).items()}
                return self._json(gateway.global_workbench(
                    token, owner=qs_g.get("owner", ""), urgency=qs_g.get("urgency", ""),
                ))
            if path == PREFIX + "/notifications":
                qs_n = {k: v[0] for k, v in parse_qs(query, max_num_fields=12).items()}
                return self._json(gateway.notifications(token, lock_screen=(qs_n.get("lockScreen") == "1")))
            if path == PREFIX + "/stream":
                return self._stream(token, query)
            if path == PREFIX + "/app-update/check":
                with gateway.store.lock:
                    gateway._load_device_in_tx(token)
                    gateway.store.conn.commit()
                qs_upd = {k: v[0] for k, v in parse_qs(query, max_num_fields=8).items()}
                try:
                    info = gateway.apk_updater.check(
                        current_version=qs_upd.get("currentVersion", ""),
                        force=(qs_upd.get("force") == "1"),
                    )
                except Exception as exc:
                    gateway.server.security.note("update", "apk_blocked")
                    message = str(exc)[:220] if isinstance(exc, RuntimeError) else "安卓更新检查未通过，请检查电脑端版本与网络"
                    raise MobileError(502, "update_check_failed", message) from exc
                with gateway.store.lock:
                    gateway._load_device_in_tx(token)
                gateway.server.security.note("update", "apk_verified")
                return self._json(info)
            if path == PREFIX + "/app-update/apk":
                with gateway.store.lock:
                    dev = gateway._load_device_in_tx(token)
                    gateway._audit_in_tx(dev["id"], "", "app_update_download", "android_apk", "")
                    gateway.store.conn.commit()
                qs_upd = {k: v[0] for k, v in parse_qs(query, max_num_fields=8).items()}
                try:
                    apk_path, meta = gateway.apk_updater.ensure_verified_apk(force=(qs_upd.get("force") == "1"))
                except Exception as exc:
                    gateway.server.security.note("update", "apk_blocked")
                    raise MobileError(502, "update_download_failed", "未取得已验证的安卓安装包，请重新检查更新") from exc
                with gateway.store.lock:
                    gateway._load_device_in_tx(token)
                size = apk_path.stat().st_size
                if size != meta["size"]:
                    raise MobileError(502, "update_download_failed", "安装包大小发生改变")
                gateway.server.security.note("update", "downloaded")
                self._headers(
                    200,
                    "application/vnd.android.package-archive",
                    size,
                    Content_Disposition=f"attachment; filename*=UTF-8''{quote(meta['assetName'], safe='')}",
                    X_AgentChat_APK_SHA256=meta["sha256"],
                )
                try:
                    with apk_path.open("rb") as fh:
                        for i, blk in enumerate(iter(lambda: fh.read(65536), b"")):
                            if i % 8 == 0:
                                with gateway.store.lock:
                                    gateway._load_device_in_tx(token)
                            self.wfile.write(blk)
                except (MobileError, ConnectionError, TimeoutError, OSError):
                    self.close_connection = True
                return
            if not path.startswith(PREFIX + "/spaces/"):
                raise MobileError(404, "not_found", "页面或接口不存在")
            sub = path.removeprefix(PREFIX)
            qs = {k: v[0] for k, v in parse_qs(query, max_num_fields=12).items()}

            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/compose", sub)
            if m:
                return self._json(gateway.read_compose(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/sync", sub)
            if m:
                return self._json(gateway.sync(token, m[1], qs))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/jobs/(job_[a-f0-9]+)", sub)
            if m:
                return self._json(gateway.job_detail(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts", sub)
            if m:
                return self._json(gateway.list_artifacts(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/review-links", sub)
            if m:
                return self._json(gateway.review_links(
                    token, m[1], offset=number(qs.get("offset"), 0),
                    link=qs.get("link", ""), expected=qs.get("stamp", "")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/outputs", sub)
            if m:
                return self._json(gateway.list_outputs(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/compare", sub)
            if m:
                return self._json(gateway.compare_artifacts(token, m[1], qs.get("first", ""), qs.get("second", "")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/(av_[a-f0-9]+)/evidence", sub)
            if m:
                return self._json(gateway.artifact_evidence(
                    token, m[1], m[2],
                    offset=number(qs.get("offset"), 0),
                    limit=number(qs.get("limit"), 40),
                    sheet=qs.get("sheet", "") or None,
                    cell_range=qs.get("range", "") or None,
                ))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/(av_[a-f0-9]+)/preview", sub)
            if m:
                return self._json(gateway.preview_artifact(
                    token, m[1], m[2],
                    offset=number(qs.get("offset"), 0),
                    limit=number(qs.get("limit"), 200),
                    sheet=number(qs.get("sheet"), 0),
                ))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/workspace-file/preview", sub)
            if m:
                return self._json(gateway.preview_workspace_file(
                    token, m[1], qs.get("dirId", ""), qs.get("path", ""),
                    offset=number(qs.get("offset"), 0),
                    limit=number(qs.get("limit"), 200),
                    sheet=number(qs.get("sheet"), 0),
                    expected_sha=qs.get("expectedSha256", ""),
                ))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/workspace-file/download", sub)
            if m:
                return self._download_workspace_file(token, m[1], qs.get("dirId", ""), qs.get("path", ""),
                                                     qs.get("expectedSha256", ""))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/(av_[a-f0-9]+)", sub)
            if m:
                return self._download(token, m[1], m[2], inline=(qs.get("disposition") == "inline"),
                                      expected_sha=qs.get("expectedSha256", ""))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/operations", sub)
            if m:
                return self._json(gateway.list_operations(token, m[1], number(qs.get("limit"), 20)))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/operations/([-A-Za-z0-9_]{12,100})", sub)
            if m:
                return self._json(gateway.get_operation(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/final-delivery/preview", sub)
            if m:
                return self._json(gateway.final_delivery_preview(token, m[1], qs.get("msgId", "")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/final-delivery/audit", sub)
            if m:
                return self._json(gateway.final_delivery_audit(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/search", sub)
            if m:
                return self._json(gateway.search_messages(token, m[1], qs.get("q", "")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/guard", sub)
            if m:
                return self._json(gateway.room_guard(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/quota", sub)
            if m:
                return self._json(gateway.room_quota(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/memory", sub)
            if m:
                return self._json(gateway.room_memory(token, m[1], qs.get("q", "")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/decision-cards", sub)
            if m:
                return self._json(gateway.decision_cards(token, m[1]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/members/(agt_[a-f0-9]+)/log", sub)
            if m:
                return self._json(gateway.member_bridge_log(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/messages/(msg_[a-f0-9]+)/thought", sub)
            if m:
                return self._json(gateway.message_thought(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/export", sub)
            if m:
                fname, payload = gateway.export_markdown(token, m[1])
                self._headers(
                    200, "text/markdown; charset=utf-8", len(payload),
                    Content_Disposition=f"attachment; filename*=UTF-8''{quote(fname, safe='')}",
                )
                try:
                    self.wfile.write(payload)
                except (ConnectionError, BrokenPipeError, TimeoutError):
                    self.close_connection = True
                return
            raise MobileError(404, "not_found", "页面或接口不存在")

        def _post(self, path, token):
            # 分片二进制上传单独解析，其余走 JSON _body()
            if path.startswith(PREFIX + "/spaces/"):
                sub_chk = path.removeprefix(PREFIX)
                m_up = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/uploads/(up_[a-f0-9]+)/chunk", sub_chk)
                if m_up:
                    chunk = self._binary_chunk()
                    off = number(self.headers.get("X-Upload-Offset"), 0)
                    return self._json(gateway.upload_chunk(token, m_up[1], m_up[2], off, chunk))

            body = self._body()
            if path == PREFIX + "/pair":
                prev_sec = self._pair_secret()
                info, secret = gateway.begin_pair(
                    field(body, "code", 100), field(body, "label", 48), prev_sec)
                if self._is_native():
                    info = {**info, "pairSecret": secret}
                    return self._json(info)
                return self._json(info, cookie=(PAIR_COOKIE, secret))
            if path == PREFIX + "/pair/finish":
                p_sec = self._pair_secret()
                info, secret = gateway.finish_pair(p_sec)
                if self._is_native():
                    return self._json(info)
                # 浏览器端绝不在 JSON 中返回明文 token，仅下发 HttpOnly __Host- Cookie
                clean_info = {k: v for k, v in info.items() if k != "token"}
                return self._json(clean_info, cookie=(SESSION_COOKIE, secret) if secret else None)
            if path == PREFIX + "/activity":
                return self._json(gateway.device_info(token, active=True))
            if path == PREFIX + "/logout":
                return self._json(gateway.logout_device(token), clear_cookie=SESSION_COOKIE)
            if path == PREFIX + "/global-pause":
                return self._json(gateway.set_global_pause(token, body.get("paused")))
            if path == PREFIX + "/notifications/verify-open":
                return self._json(gateway.verify_notification_open(token, body))
            if path == PREFIX + "/spaces/create":
                return self._json(gateway.create_space(token, body))
            if not path.startswith(PREFIX + "/spaces/"):
                raise MobileError(404, "not_found", "页面或接口不存在")
            sub = path.removeprefix(PREFIX)

            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/compose", sub)
            if m:
                return self._json(gateway.change_compose(token, m[1], body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/compose/preview", sub)
            if m:
                return self._json(gateway.preview_compose(token, m[1], body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/(messages|pause|resume|reopen|discussion|supplement|review|task)", sub)
            if m:
                return self._json(gateway.submit(token, m[1], m[2], body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/operations/([-A-Za-z0-9_]{12,100})/cancel", sub)
            if m:
                return self._json(gateway.cancel_operation(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/uploads/init", sub)
            if m:
                return self._json(gateway.upload_init(token, m[1], body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/uploads/(up_[a-f0-9]+)/commit", sub)
            if m:
                return self._json(gateway.upload_commit(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/decisions/([-A-Za-z0-9_]{4,100})", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "decision", body, target_id=m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/review-links/(link_[a-f0-9]{20})/feedback", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "review_feedback", body, target_id=m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/decide", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "artifact_decide", body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/final-delivery/confirm", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "final_confirm", body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/final-delivery/restore", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "final_restore", body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/jobs/(job_[a-f0-9]+)/resume-provider", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "provider_resume", body, target_id=m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/jobs/(job_[a-f0-9]+)/resolve", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "job_resolve", body, target_id=m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/jobs/(job_[a-f0-9]+)/submit-body", sub)
            if m:
                return self._json(gateway.submit(token, m[1], "job_submit_body", body, target_id=m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/room-meta", sub)
            if m:
                return self._json(gateway.update_room_meta(token, m[1], body))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/members/bridge", sub)
            if m:
                return self._json(gateway.member_bridge_action(
                    token, m[1], field(body, "action", 20), field(body, "agentId", 64, required=False)))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/members/(agt_[a-f0-9]+)/guard", sub)
            if m:
                return self._json(gateway.member_guard(token, m[1], m[2], body.get("paused")))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/messages/(msg_[a-f0-9]+)/pin", sub)
            if m:
                return self._json(gateway.message_pin(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/messages/(msg_[a-f0-9]+)/recall", sub)
            if m:
                return self._json(gateway.message_recall(token, m[1], m[2]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/tasks/([0-9]+)/(toggle|delete)", sub)
            if m:
                return self._json(gateway.task_action(token, m[1], int(m[2]), m[3]))
            m = re.fullmatch(r"/spaces/(room_[a-f0-9]+)/artifacts/register", sub)
            if m:
                return self._json(gateway.register_workspace_artifact(token, m[1], body))
            raise MobileError(404, "not_found", "页面或接口不存在")

        def _check_transport(self, preflight=False):
            if not clean_headers(self.headers) or not self.path.startswith("/"):
                raise MobileError(400, "headers", "请求头或地址无效")
            if "Tailscale-Funnel-Request" in self.headers:
                gateway._note("origin")
                raise MobileError(403, "public_funnel", "此入口仅接受私网连接")
            if self.command != "POST" and self.headers.get("Content-Length", "0") != "0":
                raise MobileError(400, "headers", "仅写入请求允许请求体")
            if self.client_address[0] != "127.0.0.1" or gateway.listener is not self.server:
                raise MobileError(503, "disabled", "此连接已经停用")
            expected = (host, f"127.0.0.1:{self.server.server_port}", f"{host}:443" if ":" not in host else host)
            if self.headers.get("Host", "").lower() not in expected:
                raise MobileError(403, "bad_host", "移动入口地址不匹配")
            if self.headers.get("X-Forwarded-Proto", "https").strip().lower() != "https":
                raise MobileError(403, "bad_origin", "仅允许 HTTPS 私网转发")
            if not preflight and "Origin" in self.headers and not self._allowed_origin():
                raise MobileError(403, "bad_origin", "请求来源无效")
            if not self._is_native() and not preflight and self.path.startswith(PREFIX + "/"):
                if self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
                    raise MobileError(403, "bad_origin", "不接受跨站浏览器请求")
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment:
                raise MobileError(400, "bad_path", "请求地址无效")
            params = parse_qs(url.query, keep_blank_values=True, max_num_fields=32)
            if any(k.lower() in {"token", "pairsecret", "access_token", "authorization"}
                   or len(v) != 1 for k,v in params.items()):
                raise MobileError(400, "query", "请勿在网址中传递凭据或重复参数")
            return url

        def _serve(self, post=False):
            try:
                url = self._check_transport()
                token = self._auth_token()
                if post:
                    self._post(url.path, token)
                else:
                    self._get(url.path, url.query, token)
            except (ConnectionError, TimeoutError):
                self.close_connection = True
            except MobileError as err:
                if err.status in (400, 401, 403, 429):
                    action = ("origin" if err.code in ("bad_origin", "bad_host") else "limited"
                              if err.status == 429 else "request" if err.status == 400 else "denied")
                    gateway._note(action)
                payload = {"error": str(err), "code": err.code}
                if err.extra:
                    payload.update({k: v for k, v in err.extra.items() if k not in ("error", "code")})
                self._json(payload, err.status)
            except ComposeError as err:
                self._json({"error": str(err), "code": err.code}, err.status)
            except ArtifactError as err:
                self._json({"error": str(err), "code": "artifact_unavailable"}, err.status)
            except ValueError as err:
                self._json({"error": "请求格式无效", "code": "bad_request"}, 400)
            except Exception:
                _diagnostics.failure()
                self._json({"error": "电脑端暂时无法完成此请求", "code": "internal"}, 500)

        def do_OPTIONS(self):
            try:
                url = self._check_transport(preflight=True)
            except (ValueError, MobileError):
                self.send_response(403)
                self.end_headers()
                return
            req_orig = (self.headers.get("Origin") or "").strip()
            if (req_orig in NATIVE_ORIGINS and url.path.startswith(PREFIX + "/")
                    and self.headers.get("Access-Control-Request-Method", "GET") in ("GET","POST")):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", req_orig)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers",
                                 "Authorization, Content-Type, X-AgentChat-Mobile, X-AgentChat-Native, "
                                 "X-AgentChat-Pair, X-Upload-Offset, Last-Event-ID, Range")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
                self.end_headers()
            else:
                self.send_response(403)
                self.end_headers()

        def do_GET(self):
            self._serve()

        def do_POST(self):
            self._serve(post=True)

    return MobileHandler

# -*- coding: utf-8 -*-
"""Release selection and the offline-verifiable AgentChat update format."""

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

PRODUCT = "AgentChat Desktop"
RELEASE_API = "https://api.github.com/repos/cjxfdc/BIG-CC/releases"
RELEASE_PAGE = "https://github.com/cjxfdc/BIG-CC/releases"
PRODUCTION_ROOT = "40be637bd25d75cf24849ea965b93c34f9e0475682416134fb26f04abf6e0c81"
MAX_PACKAGE = 256 * 1024 * 1024
MAX_EXTRACTED = 768 * 1024 * 1024
MAX_METADATA = 1024 * 1024
PROTOCOL = 1


class UpdateError(Exception):
    pass


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){3}", value):
        raise UpdateError("无效的四段版本号")
    parts = tuple(int(part) for part in value.split("."))
    if any(part > 65535 for part in parts):
        raise UpdateError("版本号超出 Windows 文件版本范围")
    return parts


def app_version(directory):
    text = (Path(directory) / "version_info.txt").read_text(encoding="utf-8")
    match = re.search(r"StringStruct\('ProductVersion', '([^']+)'\)", text)
    if not match:
        raise UpdateError("程序缺少版本信息")
    version(match[1])
    return match[1]


def json_record(raw):
    def unique(pairs):
        values = {}
        for key, value in pairs:
            if key in values:
                raise UpdateError("更新清单包含重复字段")
            values[key] = value
        return values

    return json.loads(raw, object_pairs_hook=unique)


def json_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as file:
        pending = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        except Exception:
            file.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def stored(path):
    return json_record(path.read_bytes()) if path.is_file() else {}


def verify_signature(key, raw, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(key))
        public.verify(base64.b64decode(signature.strip(), validate=True), raw)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise UpdateError("无法验证更新签名") from exc


def validate_keyring(policy, raw, signature, minimum_epoch, now):
    verify_signature(policy.root, raw, signature)
    keyring = json_record(raw)
    if (not isinstance(keyring, dict)
            or keyring.get("schema") != PROTOCOL or keyring.get("environment") != policy.environment
            or type(keyring.get("epoch")) is not int or keyring["epoch"] < max(1, minimum_epoch)
            or type(keyring.get("expires")) is not int or keyring["expires"] <= now
            or not isinstance(keyring.get("keys"), dict)):
        raise UpdateError("更新密钥清单已失效或属于其他通道")
    return keyring


def validate_manifest(policy, raw, signature, keyring, installed, now, ledger=None, *, bootstrap=False):
    manifest = json_record(raw)
    key_id = manifest.get("keyId")
    key = keyring["keys"].get(key_id) if isinstance(key_id, str) else None
    if (not isinstance(key, dict) or key.get("revoked") is not False
            or type(key.get("notBefore")) is not int or type(key.get("expires")) is not int
            or not key["notBefore"] <= now < key["expires"]):
        raise UpdateError("更新签名密钥无效、过期或已撤销")
    verify_signature(key.get("public"), raw, signature)
    candidate = version(manifest.get("version"))
    if (manifest.get("schema") != PROTOCOL or manifest.get("product") != PRODUCT
            or manifest.get("environment") != policy.environment or manifest.get("channel") != "stable"
            or manifest.get("platform") != "win-x64" or manifest.get("protocol") != PROTOCOL
            or manifest.get("dataFormat") != 1 or not isinstance(manifest.get("bootstrap"), bool)
            or (bootstrap and not manifest["bootstrap"])
            or not version(manifest.get("minInstalled")) <= version(installed) <= version(manifest.get("maxInstalled"))
            or candidate <= version(installed)
            or type(manifest.get("issued")) is not int or type(manifest.get("expires")) is not int
            or not manifest["issued"] <= now + 300 or not now < manifest["expires"]
            or type(manifest.get("sequence")) is not int or manifest["sequence"] < 1
            or manifest.get("asset") != f"AgentChat-{manifest['version']}-Windows-x64.zip"
            or type(manifest.get("size")) is not int or not 0 < manifest["size"] <= MAX_PACKAGE
            or not isinstance(manifest.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", manifest["sha256"])):
        raise UpdateError("更新产品、版本、通道、架构、有效期或兼容范围不匹配")
    if ledger:
        old_ver = version(ledger["version"])
        same = candidate == old_ver
        if (candidate < old_ver or manifest["sequence"] < ledger["sequence"]
                or (not same and manifest["sequence"] == ledger["sequence"])
                or (same and (ledger["sequence"] != manifest["sequence"]
                              or ledger["sha256"] != manifest["sha256"]))):
            raise UpdateError("拒绝回放或同版本不同安装包")
    return manifest


class Policy:
    def __init__(self, *, config=None, install=None):
        self.environment = "production"
        self.root = PRODUCTION_ROOT
        self.source = RELEASE_API
        self.config = None
        self._working_proxy = None
        if config is not None:
            self.config = Path(config).resolve(strict=True)
            value = stored(self.config)
            sandbox = self.config.parent
            target = Path(install).resolve() if install is not None else None
            if (not (sandbox / ".agentchat-update-test").is_file()
                    or target is not None and (target.parent != sandbox
                        or not (target / "_internal" / "agentchat-test-build.txt").is_file()
                        or not (target / "app-data" / ".agentchat-test-profile").is_file())
                    or value.get("environment") != "test"):
                raise UpdateError("测试更新源只能在显式标记的隔离目录使用")
            self.environment = "test"
            self.root = value["root"]
            self.source = value["source"]
            parsed = urlsplit(self.source)
            if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
                    or parsed.username or parsed.password):
                raise UpdateError("测试更新源必须使用本机环回地址")

    def allowed(self, url, *, asset):
        parsed = urlsplit(url)
        if parsed.username or parsed.password or parsed.fragment:
            raise UpdateError("更新地址不受信任")
        if self.environment == "test":
            source = urlsplit(self.source)
            accepted = (parsed.scheme, parsed.netloc) == (source.scheme, source.netloc)
        elif asset:
            accepted = parsed.scheme == "https" and parsed.port in (None, 443) and (
                parsed.hostname in ("release-assets.githubusercontent.com", "objects.githubusercontent.com")
                or (parsed.hostname == "github.com" and
                    parsed.path.startswith("/cjxfdc/BIG-CC/releases/download/")))
        else:
            accepted = (parsed.scheme == "https" and parsed.netloc == "api.github.com"
                        and parsed.path == "/repos/cjxfdc/BIG-CC/releases")
        if not accepted:
            raise UpdateError("更新地址不在允许范围")

    def open(self, url, *, asset):
        self.allowed(url, asset=asset)
        policy = self

        class Redirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                policy.allowed(newurl, asset=asset)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        headers = {
            "User-Agent": "AgentChat-Desktop-Update",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        if not asset:
            headers["Accept"] = "application/vnd.github+json"
        req = Request(url, headers=headers)
        if self.environment == "production" and self._working_proxy:
            from urllib.request import ProxyHandler
            try:
                return build_opener(ProxyHandler({"http": self._working_proxy, "https": self._working_proxy}), Redirect).open(req, timeout=10)
            except OSError:
                self._working_proxy = None
        try:
            return build_opener(Redirect).open(req, timeout=8)
        except OSError as first_exc:
            if self.environment != "production":
                raise
            import socket
            from urllib.request import ProxyHandler, getproxies
            tried = set()
            sys_proxies = getproxies()
            for p_url in (sys_proxies.get("https"), sys_proxies.get("http")):
                if p_url and p_url not in tried:
                    tried.add(p_url)
                    try:
                        resp = build_opener(ProxyHandler({"http": p_url, "https": p_url}), Redirect).open(req, timeout=10)
                        self._working_proxy = p_url
                        return resp
                    except OSError:
                        continue
            for port in (7890, 7897, 10809, 10808, 20171):
                p_url = f"http://127.0.0.1:{port}"
                if p_url in tried:
                    continue
                tried.add(p_url)
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        pass
                    resp = build_opener(ProxyHandler({"http": p_url, "https": p_url}), Redirect).open(req, timeout=10)
                    self._working_proxy = p_url
                    return resp
                except OSError:
                    continue
            raise first_exc

    def bytes(self, url, *, asset=False):
        with self.open(url, asset=asset) as response:
            raw = response.read(MAX_METADATA + 1)
        if len(raw) > MAX_METADATA:
            raise UpdateError("更新清单过大")
        return raw


def release_records(policy):
    pages = 1 if policy.environment == "test" else 3
    for page in range(1, pages + 1):
        url = policy.source if pages == 1 else f"{policy.source}?per_page=20&page={page}"
        releases = json_record(policy.bytes(url))
        if not isinstance(releases, list):
            raise UpdateError("更新发布列表格式无效")
        for release in releases:
            if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
                continue
            tag = release.get("tag_name")
            if not isinstance(tag, str):
                continue
            tag = tag.removeprefix("v")
            try:
                version(tag)
            except UpdateError:
                continue
            yield tag, release
        if len(releases) < 20:
            break


def resolve_keyring(policy, releases, state, persist, now):
    epoch = state.get("keyEpoch", 0)
    digest = state.get("keyDigest")
    conflict = state.get("keyConflict", False)
    cached_raw = state.get("keyringRaw")
    cached_sig = state.get("keyringSignature")
    ring = None
    unavailable = None
    if cached_raw and cached_sig and not conflict:
        try:
            raw = base64.b64decode(cached_raw, validate=True)
            signature = cached_sig.encode("ascii")
            cached = validate_keyring(policy, raw, signature, epoch, now)
            if cached["epoch"] == epoch and hashlib.sha256(raw).hexdigest() == digest:
                ring = cached
        except (UpdateError, ValueError, TypeError, AttributeError):
            pass

    for _, _, assets in releases:
        if "agentchat-keyring.json" not in assets and "agentchat-keyring.sig" not in assets:
            continue
        try:
            raw = policy.bytes(assets["agentchat-keyring.json"], asset=True)
            signature = policy.bytes(assets["agentchat-keyring.sig"], asset=True)
            candidate = validate_keyring(policy, raw, signature, epoch, now)
        except (OSError, KeyError) as exc:
            unavailable = exc
            continue
        except (UpdateError, ValueError, TypeError):
            continue
        candidate_digest = hashlib.sha256(raw).hexdigest()
        if candidate["epoch"] > epoch:
            epoch = candidate["epoch"]
            digest = candidate_digest
            conflict = False
        elif candidate_digest != digest:
            conflict = True
        if conflict:
            ring = cached_raw = cached_sig = None
        else:
            ring = candidate
            cached_raw = base64.b64encode(raw).decode("ascii")
            cached_sig = signature.strip().decode("ascii")

    fields = dict(keyEpoch=epoch, keyDigest=digest, keyConflict=conflict,
                  keyringRaw=cached_raw, keyringSignature=cached_sig)
    if epoch and any(state.get(key) != value for key, value in fields.items()):
        state.update(fields)
        if persist:
            persist(state)
    if unavailable:
        raise UpdateError("无法读取发布中的密钥清单") from unavailable
    return ring


def select_release(policy, installed, state, *, persist=None):
    releases = [
        (tag, release, {asset["name"]: asset["browser_download_url"] for asset in release.get("assets", [])
                        if isinstance(asset, dict) and isinstance(asset.get("name"), str)
                        and isinstance(asset.get("browser_download_url"), str)})
        for tag, release in release_records(policy)
    ]
    installed_version = version(installed)
    newer = sorted((entry for entry in releases if version(entry[0]) > installed_version),
                   key=lambda entry: version(entry[0]), reverse=True)
    if not policy.root:
        newer = [entry for entry in newer if f"AgentChat-{entry[0]}-Windows-x64.zip" in entry[2]]
        return {"status": "notice" if newer else "current", "version": newer[0][0] if newer else "",
                "verified": False, "reason": "正式签名根尚未配置"}
    now = int(time.time())
    ring = resolve_keyring(policy, releases, state, persist, now)
    for tag, release, assets in newer if ring else ():
        try:
            raw = policy.bytes(assets["agentchat-update.json"], asset=True)
            sig = policy.bytes(assets["agentchat-update.sig"], asset=True)
            manifest = validate_manifest(policy, raw, sig, ring, installed, now, state.get("accepted"))
            if manifest["version"] != tag:
                raise UpdateError("发布标签与签名版本不一致")
            package_url = assets[manifest["asset"]]
            policy.allowed(package_url, asset=True)
        except (UpdateError, OSError, ValueError, TypeError, KeyError):
            continue
        accepted = {field: manifest[field] for field in ("version", "sequence", "sha256")}
        if state.get("accepted") != accepted:
            state["accepted"] = accepted
            if persist:
                persist(state)
        return {"status": "available", "verified": True, "version": tag, "releaseId": release.get("id"),
                "manifest": manifest, "packageUrl": package_url}
    return {"status": "unverified" if newer else "current", "version": "", "verified": False,
            "reason": "没有可验证的稳定安装包" if newer else ""}


def check_package(path, manifest):
    with path.open("rb") as file:
        if path.stat().st_size != manifest["size"] or hashlib.file_digest(file, "sha256").hexdigest() != manifest["sha256"]:
            raise UpdateError("更新包长度或 SHA-256 校验失败")


def download(policy, url, destination, manifest, on_progress=None):
    part = destination.with_suffix(".part")
    try:
        total = int(manifest["size"])
        downloaded = 0
        if on_progress:
            on_progress(0, total)
        with policy.open(url, asset=True) as source, part.open("wb") as output:
            remaining = total
            while block := source.read(min(256 * 1024, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    raise UpdateError("更新包超出清单长度")
                output.write(block)
                downloaded += len(block)
                if on_progress:
                    on_progress(downloaded, total)
        check_package(part, manifest)
        os.replace(part, destination)
    finally:
        part.unlink(missing_ok=True)


def unpack(path, destination):
    with ZipFile(path) as archive:
        files = archive.infolist()
        if len(files) > 12000 or sum(info.file_size for info in files) > MAX_EXTRACTED:
            raise UpdateError("更新包解压大小超限")
        seen = set()
        for info in files:
            name = PurePosixPath(info.filename)
            parts = name.parts
            unsafe = (not parts or parts[0] != "AgentChat" or "\\" in info.filename or
                      len(parts) < 2 and not info.is_dir() or
                      any(part in (".", "..") or re.search(r'[<>:"|?*\x00-\x1f]', part)
                          or part.endswith((" ", ".")) or
                          re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)
                          for part in parts)
                      or any(part.lower() == "app-data" for part in parts)
                      or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR))
            key = tuple(part.casefold() for part in parts)
            if unsafe or key in seen:
                raise UpdateError("更新包含不安全或重复的路径")
            seen.add(key)
        if ("agentchat", "agentchat.exe") not in seen or ("agentchat", "_internal", "version_info.txt") not in seen:
            raise UpdateError("更新包缺少程序或版本文件")
        extracted = 0
        for info in files:
            target = destination.joinpath(*PurePosixPath(info.filename).parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("xb") as target_file:
                    while chunk := source.read(1024 * 1024):
                        extracted += len(chunk)
                        if extracted > MAX_EXTRACTED:
                            raise UpdateError("更新包实际解压大小超限")
                        target_file.write(chunk)

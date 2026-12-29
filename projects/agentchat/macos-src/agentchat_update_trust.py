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
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import ZipFile

PRODUCT = "AgentChat Desktop"
RELEASE_API = "https://api.github.com/repos/cjxfdc/BIG-CC/releases"
RELEASE_PAGE = "https://github.com/cjxfdc/BIG-CC/releases"
PRODUCTION_ROOT = "40be637bd25d75cf24849ea965b93c34f9e0475682416134fb26f04abf6e0c81"
MAX_PACKAGE = 256 * 1024 * 1024
MAX_EXTRACTED = 768 * 1024 * 1024
MAX_METADATA = 1024 * 1024
MAX_APK_BYTES = 80 * 1024 * 1024
ANDROID_APP = "com.cc.agentchat.mobile"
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

    def invalid(_):
        raise UpdateError("更新清单数值无效")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError) as exc:
        raise UpdateError("更新清单不是有效的 JSON") from exc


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
    if not path.is_file():
        return {}
    item = json_record(path.read_bytes())
    if not isinstance(item, dict):
        raise UpdateError("更新状态文件格式无效")
    return item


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
            or type(keyring.get("schema")) is not int or keyring["schema"] != PROTOCOL or keyring.get("environment") != policy.environment
            or type(keyring.get("epoch")) is not int or keyring["epoch"] < max(1, minimum_epoch)
            or type(keyring.get("expires")) is not int or keyring["expires"] <= now
            or not isinstance(keyring.get("keys"), dict)):
        raise UpdateError("更新密钥清单已失效或属于其他通道")
    return keyring


def validate_manifest(policy, raw, signature, keyring, installed, now, ledger=None, *, bootstrap=False):
    manifest = json_record(raw)
    if not isinstance(manifest, dict):
        raise UpdateError("发布清单格式无效")
    key_id = manifest.get("keyId")
    key = keyring["keys"].get(key_id) if isinstance(key_id, str) else None
    if (not isinstance(key, dict) or key.get("revoked") is not False
            or type(key.get("notBefore")) is not int or type(key.get("expires")) is not int
            or not key["notBefore"] <= now < key["expires"]):
        raise UpdateError("更新签名密钥无效、过期或已撤销")
    verify_signature(key.get("public"), raw, signature)
    candidate = version(manifest.get("version"))
    if (any(type(manifest.get(k)) is not int for k in ("schema", "protocol", "dataFormat"))
            or manifest["schema"] != PROTOCOL or manifest.get("product") != PRODUCT
            or manifest.get("environment") != policy.environment or manifest.get("channel") != "stable"
            or manifest.get("platform") != "win-x64" or manifest.get("protocol") != PROTOCOL
            or manifest.get("dataFormat") != 1 or not isinstance(manifest.get("bootstrap"), bool)
            or (bootstrap and not manifest["bootstrap"])
            or not version(manifest.get("minInstalled")) <= version(installed) <= version(manifest.get("maxInstalled"))
            or candidate <= version(installed)
            or type(manifest.get("issued")) is not int or type(manifest.get("expires")) is not int
            or not manifest["issued"] <= now + 300 or not now < manifest["expires"]
            or manifest["expires"] <= manifest["issued"]
            or type(manifest.get("sequence")) is not int or manifest["sequence"] < 1
            or manifest.get("asset") != f"AgentChat-{manifest['version']}-Windows-x64.zip"
            or type(manifest.get("size")) is not int or not 0 < manifest["size"] <= MAX_PACKAGE
            or not isinstance(manifest.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", manifest["sha256"])):
        raise UpdateError("更新产品、版本、通道、架构、有效期或兼容范围不匹配")
    if "android" in manifest:
        validate_android(manifest)
    if ledger is not None:
        if (not isinstance(ledger, dict) or type(ledger.get("sequence")) is not int
                or not isinstance(ledger.get("sha256"), str) or not isinstance(ledger.get("version"), str)):
            raise UpdateError("更新版本记录格式无效")
        old_ver = version(ledger["version"])
        same = candidate == old_ver
        if (candidate < old_ver or manifest["sequence"] < ledger["sequence"]
                or (not same and manifest["sequence"] == ledger["sequence"])
                or (same and (ledger["sequence"] != manifest["sequence"]
                              or ledger["sha256"] != manifest["sha256"]))):
            raise UpdateError("拒绝回放或同版本不同安装包")
    return manifest


def validate_android(manifest):
    tag = manifest["version"]
    parts = version(tag)
    android = manifest.get("android")
    code = sum(piece * 100**(3-index) for index, piece in enumerate(parts))
    if (not 0 < parts[0] <= 999 or any(p > 99 for p in parts[1:])
            or not isinstance(android, dict)
            or android.get("package") != ANDROID_APP
            or type(android.get("versionCode")) is not int or android["versionCode"] != code
            or android.get("asset") != f"AgentChat-{tag}-android-release.apk"
            or type(android.get("size")) is not int or not 0 < android["size"] <= MAX_APK_BYTES
            or not isinstance(android.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", android["sha256"])):
        raise UpdateError("签名清单中的安卓包名、版本、大小或摘要无效")
    return android


class Policy:
    def __init__(self, *, config=None, install=None):
        self.environment = "production"
        self.root = PRODUCTION_ROOT
        self.source = RELEASE_API
        self.config = None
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
        if not isinstance(url, str) or len(url) > 16384 or not re.fullmatch(r"[!-~]+", url) or "\\" in url:
            raise UpdateError("更新地址格式无效")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise UpdateError("更新地址格式无效") from exc
        if ("@" in parsed.netloc or "#" in url or parsed.netloc.endswith(":")
                or any(p in (".", "..") for p in parsed.path.split("/"))):
            raise UpdateError("更新地址不受信任")
        if self.environment == "test":
            source = urlsplit(self.source)
            accepted = (parsed.scheme, parsed.netloc) == (source.scheme, source.netloc)
        elif asset:
            accepted = parsed.scheme == "https" and port in (None, 443) and (
                parsed.hostname in ("release-assets.githubusercontent.com", "objects.githubusercontent.com")
                or (parsed.hostname == "github.com" and
                    re.fullmatch(r"/cjxfdc/BIG-CC/releases/download/v[0-9.]+/[A-Za-z0-9._-]+", parsed.path)
                    and not parsed.query))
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
        # Follow only the user's configured proxy settings. Never scan local ports
        # or silently retry a corporate proxy failure using another transport.
        proxy = ProxyHandler({}) if self.environment == "test" else ProxyHandler()
        timeout = 45 if asset and urlsplit(url).path.lower().endswith((".zip", ".apk")) else 12
        response = build_opener(proxy, Redirect).open(req, timeout=timeout)
        try:
            self.allowed(response.geturl(), asset=asset)
            if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise UpdateError("更新服务器返回了不完整或不支持的响应")
            return response
        except Exception:
            response.close()
            raise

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


def release_assets(policy, tag, release):
    """Bind release names to the canonical tag path before any asset request."""
    assets = {}
    entries = release.get("assets", [])
    if not isinstance(entries, list):
        raise UpdateError("更新资源列表格式无效")
    expected = {"agentchat-keyring.json", "agentchat-keyring.sig", "agentchat-update.json",
                "agentchat-update.sig", f"AgentChat-{tag}-Windows-x64.zip",
                f"AgentChat-{tag}-android-release.apk"}
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        name = item["name"]
        if name not in expected:
            continue
        url = item.get("browser_download_url")
        if name in assets or not isinstance(url, str):
            raise UpdateError("发布资源缺失地址或名称重复")
        policy.allowed(url, asset=True)
        if policy.environment == "production" and url != f"{RELEASE_PAGE}/download/v{tag}/{name}":
            raise UpdateError("更新来源与官方版本路径不匹配")
        assets[name] = url
    return assets


def verify_asset(release, spec):
    item = next((x for x in release["assets"] if isinstance(x, dict) and x.get("name") == spec["asset"]), None)
    if not item or item.get("state", "uploaded") != "uploaded":
        raise UpdateError("未找到已发布的安装包")
    if "size" in item and (type(item["size"]) is not int or item["size"] != spec["size"]):
        raise UpdateError("发布文件长度与签名清单不符")
    if item.get("digest") is not None and item.get("digest") != "sha256:" + spec["sha256"]:
        raise UpdateError("发布文件摘要与签名清单不符")


def resolve_keyring(policy, releases, state, persist, now):
    epoch = state.get("keyEpoch", 0)
    if type(epoch) is not int or epoch < 0:
        raise UpdateError("更新密钥代次记录无效")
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

    # Many releases carry byte-identical copies. Only reuse bytes already
    # downloaded during this check when both GitHub digests match exactly.
    seen_pairs = set()
    for _, release, assets in releases:
        if "agentchat-keyring.json" not in assets and "agentchat-keyring.sig" not in assets:
            continue
        hints = {a["name"]: a.get("digest") for a in release.get("assets", [])
                 if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("digest"), str)}
        pair = (hints.get("agentchat-keyring.json"), hints.get("agentchat-keyring.sig"))
        if pair in seen_pairs:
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
        seen_pairs.add(("sha256:" + candidate_digest, "sha256:" + hashlib.sha256(signature).hexdigest()))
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
    releases = [(tag, release, release_assets(policy, tag, release))
                for tag, release in release_records(policy)]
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
            verify_asset(release, manifest)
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


def select_mobile_release(policy, state, *, persist=None):
    """Validate the latest Android binary with the same root as the desktop release.

    Windows minInstalled is checked for internal consistency only. The installed
    Android version and signing identity are independently checked by Android.
    """
    releases = [(tag, r, release_assets(policy, tag, r)) for tag, r in release_records(policy)]
    if not releases:
        raise UpdateError("未找到正式发布的安卓更新")
    now = int(time.time())
    ring = resolve_keyring(policy, releases, state, persist, now)
    if not ring:
        raise UpdateError("安卓更新缺少可用的签名密钥清单")
    tag, release, assets = max(releases, key=lambda record: version(record[0]))
    if sum(item[0] == tag for item in releases) != 1:
        raise UpdateError("最新稳定版本存在歧义")
    if "agentchat-update.json" not in assets or "agentchat-update.sig" not in assets:
        raise UpdateError("最新发布缺少签名清单")
    raw = policy.bytes(assets["agentchat-update.json"], asset=True)
    sig = policy.bytes(assets["agentchat-update.sig"], asset=True)
    header = json_record(raw)
    if not isinstance(header, dict):
        raise UpdateError("更新清单格式无效")
    manifest = validate_manifest(policy, raw, sig, ring, header.get("minInstalled"), now, state.get("accepted"))
    if manifest["version"] != tag:
        raise UpdateError("安卓版本与发布标签不匹配")
    android = validate_android(manifest)
    if android["asset"] not in assets:
        raise UpdateError("最新发布尚未附带签名清单指定的安卓包")
    verify_asset(release, android)
    accepted = {k: manifest[k] for k in ("version", "sequence", "sha256")}
    accepted["androidDigest"] = android["sha256"]
    old = state.get("accepted")
    if old and old["version"] == tag and old.get("androidDigest") != android["sha256"]:
        raise UpdateError("拒绝同版本不同安卓安装包")
    if old != accepted:
        state["accepted"] = accepted
        if persist:
            persist(state)
    key = ring["keys"][manifest["keyId"]]
    return {
        "verified": True, "latestVersion": tag, "tagName": "v" + tag, "assetName": android["asset"],
        "versionCode": android["versionCode"], "size": android["size"], "sha256": android["sha256"],
        "downloadUrl": assets[android["asset"]], "releaseUrl": RELEASE_PAGE + "/tag/v" + tag,
        "releaseNotes": str(release.get("body") or "").strip()[:4000],
        "publishedAt": str(release.get("published_at") or "")[:80],
        "expires": min(manifest["expires"], ring["expires"], key["expires"]),
        "sequence": manifest["sequence"],
    }


def check_package(path, manifest):
    with path.open("rb") as file:
        if path.stat().st_size != manifest["size"] or hashlib.file_digest(file, "sha256").hexdigest() != manifest["sha256"]:
            raise UpdateError("更新包长度或 SHA-256 校验失败")


def download(policy, url, destination, manifest, on_progress=None):
    fd, filename = tempfile.mkstemp(prefix=".ac-download-", suffix=".part", dir=destination.parent)
    part = Path(filename)
    try:
        os.close(fd)
        total = int(manifest["size"])
        downloaded = 0
        if on_progress:
            on_progress(0, total)
        with policy.open(url, asset=True) as source, part.open("wb") as output:
            length = source.headers.get("Content-Length")
            if length is not None and length != str(total):
                raise UpdateError("服务器声明的文件大小与签名清单不匹配")
            remaining = total
            while block := source.read(min(256 * 1024, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    raise UpdateError("更新包超出清单长度")
                output.write(block)
                downloaded += len(block)
                if on_progress:
                    on_progress(downloaded, total)
            output.flush()
            os.fsync(output.fileno())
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
            unsafe = (info.orig_filename != info.filename or info.flag_bits & 1
                      or info.filename.rstrip("/") != "/".join(parts)
                      or not parts or parts[0] != "AgentChat" or "\\" in info.filename or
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

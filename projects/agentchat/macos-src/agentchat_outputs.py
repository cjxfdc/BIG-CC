"""Bounded, read-only inventory of the configured deliverables folders.

Only an explicit visit to a room's results requests this metadata. No full
workspace scan, hashing, automatic registration, or attribution to a message.
"""
from collections import deque
import os
from pathlib import Path
import stat
import time

from agentchat_artifacts import ArtifactError, MAX_BYTES, SUPPORTED
from agentchat_config import WORKSPACE_OUTPUT_DIRS

_FOLDER = WORKSPACE_OUTPUT_DIRS["deliverables"]
_MAX_ITEMS = 300
_MAX_ENTRIES = 4096
_MAX_DEPTH = 8
_MAX_SECONDS = 3.0


def _safe_directory(root, parts):
    """Reject symbolic links, Windows junctions and entries outside the chosen output tree."""
    current = root
    for part in ("", *parts):
        current = current / part
        info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 1024):
            raise NotADirectoryError
    return current


def _path_key(path):
    return os.path.normcase(os.path.abspath(os.path.normpath(path)))


def _overlaps(path, other):
    try:
        return os.path.commonpath((path, other)) in (path, other)
    except ValueError:
        return False


def _scope(store, rid):
    with store.lock:
        if not store.room(rid):
            raise ArtifactError("空间不存在", 404)
        roots = [(d["id"], d["path"], d["label"]) for d in store.dirs(rid)]
        other_paths = {p for (p,) in store.conn.execute("SELECT path FROM room_dirs WHERE room_id<>?", (rid,)) if p}
    # Do not touch unrelated rooms on disk. Only compare configured paths.
    other = {_path_key(path) for path in other_paths}
    other_outputs = {_path_key(os.path.join(path, _FOLDER)) for path in other_paths}
    result = []
    for did, path, label in roots:
        base = _path_key(os.path.join(path, _FOLDER))
        shared = any(_overlaps(base, out) for out in other_outputs)
        if not shared:
            shared = any(_overlaps(base, folder) and not base.startswith(folder + os.sep) for folder in other)
        result.append((did, path, label, shared))
    return result


def _skip(name, info):
    return (name.startswith((".", "~", "$")) or name.endswith((" ", ".")) or ":" in name
            or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & (2 | 4 | 1024))


def list_outputs(store, rid, *, include_shared=False):
    scope = _scope(store, rid)
    with store.lock:
        retained = {(did, key): vid for did, key, vid in store.conn.execute(
            "SELECT a.dir_id,a.path_key,c.version_id FROM work_artifacts a "
            "JOIN work_current_versions c ON c.artifact_id=a.id WHERE a.room_id=? AND a.dir_id<>'@delivery'",
            (rid,))}
    queue = deque()
    roots, matches = [], []
    visited = skipped = too_large = 0
    limited = False
    started = time.monotonic()
    for idx, (did, path, label, shared) in enumerate(scope):
        label = (label or "").strip()
        # Directory labels may be absolute paths in migrated spaces.
        if not label or "/" in label or "\\" in label or ":" in label:
            label = "主目录" if idx == 0 else f"目录 {idx+1}"
        entry = {"dirId": did, "dirLabel": label, "shared": shared,
                 "state": "shared" if shared and not include_shared else "ok", "count": 0}
        roots.append(entry)
        if entry["state"] != "ok":
            continue
        if not path or not Path(path).is_absolute():
            entry["state"] = "unavailable"
            continue
        queue.append((Path(path), entry, ()))

    prefix = Path(_FOLDER).parts
    while queue:
        if visited >= _MAX_ENTRIES or time.monotonic() - started >= _MAX_SECONDS:
            limited = True
            break
        root, entry, subdir = queue.popleft()
        try:
            folder = _safe_directory(root, (*prefix, *subdir))
            with os.scandir(folder) as listing:
                for item in listing:
                    if visited >= _MAX_ENTRIES or time.monotonic() - started >= _MAX_SECONDS:
                        limited = True
                        break
                    visited += 1
                    try:
                        info = item.stat(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue
                    if _skip(item.name, info):
                        continue
                    parts = (*subdir, item.name)
                    if stat.S_ISDIR(info.st_mode):
                        if len(parts) <= _MAX_DEPTH:
                            queue.append((root, entry, parts))
                        else:
                            limited = True
                        continue
                    if not stat.S_ISREG(info.st_mode) or Path(item.name).suffix.lower() not in SUPPORTED:
                        continue
                    if info.st_size > MAX_BYTES:
                        too_large += 1
                        continue
                    rel = "/".join((*prefix, *parts))
                    if len(rel) > 400:
                        skipped += 1
                        continue
                    entry["count"] += 1
                    key = rel.casefold() if os.name == "nt" else rel
                    matches.append({
                        "dirId": entry["dirId"], "dirLabel": entry["dirLabel"],
                        "path": rel, "displayPath": "/".join(parts),
                        "shared": entry["shared"], "size": int(info.st_size),
                        "mtimeMs": int(info.st_mtime_ns // 1_000_000),
                        # A path match is not a content match. Bytes are checked on preview/registration.
                        "retainedVersionId": retained.get((entry["dirId"], key), ""),
                    })
        except (OSError, ValueError):
            if not subdir:
                entry["state"] = "unavailable"
            else:
                skipped += 1
    if _scope(store, rid) != scope:
        raise ArtifactError("映射目录已改变，请刷新本空间成果", 409)
    matches.sort(key=lambda item: (-item["mtimeMs"], item["dirLabel"], item["path"], item["dirId"]))
    return {
        "roomId": rid, "folder": _FOLDER, "roots": roots,
        "files": matches[:_MAX_ITEMS], "found": len(matches),
        "truncated": limited or len(matches) > _MAX_ITEMS,
        "skipped": skipped, "tooLarge": too_large, "limit": _MAX_ITEMS,
    }

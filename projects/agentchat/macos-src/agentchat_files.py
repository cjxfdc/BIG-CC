"""Desktop file access is scoped to a specific workspace, including uploads."""
import base64
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, unquote, urlsplit

IMAGES={'.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg','.gif':'image/gif',
        '.webp':'image/webp','.bmp':'image/bmp'}
OPENABLE=set(IMAGES)|{'.pdf','.txt','.log','.md','.doc','.docx','.xls','.xlsx','.ppt','.pptx',
                      '.csv','.wps','.et','.dps','.odt','.ods','.rtf','.mp4','.mov','.wav','.mp3'}
MAX_FILE=24*1024*1024


def local(path):
    text=str(path).replace('/','\\')
    if not text or text.startswith('\\\\') or '\x00' in text or '..' in text.split('\\'):
        return False
    if re.match('^[A-Za-z]:',text):
        if not text[2:].startswith('\\'):
            return False
        if sys.platform=='win32':
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(text[:3])==4:
                return False
        text=text[2:]
    elif sys.platform=='win32' and text.startswith('\\'):
        return False
    return ':' not in text and not any(s.endswith((' ','.')) or PureWindowsPath(s).is_reserved()
                                       for s in text.split('\\') if s and s!='.')


def roots(store,rid):
    if not rid or not re.fullmatch('[A-Za-z0-9_-]+',rid) or not store.room(rid):
        return []
    private=Path(store.db_path).absolute().parent/'attachments'/rid
    return [*store.dirs(rid),dict(path=str(private),private=True)]


def safe_root(d):
    path=Path(d['path'])
    if not path.is_absolute() or not local(path):
        return None
    try:
        actual=path.resolve()
        if d.get('private') and (path.is_symlink() or actual!=path.absolute()):
            return None
        return actual if local(actual) else None
    except (ValueError,RuntimeError,OSError):
        return None


def resolve(raw_path,dirs=None):
    p=str(raw_path or '').strip().strip("\x60'\"<>《》")
    if p.lower().startswith('file:'):
        try:
            u=urlsplit(p)
        except ValueError:
            return ''
        if u.netloc:
            return ''
        p=unquote(u.path)
        if re.match(r'^/[A-Za-z]:',p):
            p=p[1:]
    p=p.replace('/',os.sep)
    if not local(p):
        return ''
    for d in dirs or ():
        root=safe_root(d)
        if not root:
            continue
        def checked(candidate):
            try:
                if not candidate.is_relative_to(root):
                    return ''
                real=candidate.resolve(strict=True)
                if real.is_relative_to(root) and local(real) and (real.is_file() or real.is_dir()):
                    return str(real)
            except (ValueError,OSError,RuntimeError):
                return ''
            return ''
        for candidate in dict.fromkeys((p,re.sub(r'"([^"\\/\r\n]+)"',r'“\1”',p))):
            found=checked(root/candidate)
            if found:
                return found
        if Path(p).name!=p or d.get('private'):
            continue
        for folder,sub,files in os.walk(root,followlinks=False):
            safe_sub = []
            for name in sub:
                cand_d = Path(folder) / name
                try:
                    st_d = cand_d.lstat()
                    if stat.S_ISLNK(st_d.st_mode) or (getattr(st_d, "st_file_attributes", 0) & 1024):
                        continue
                except OSError:
                    continue
                if checked(cand_d):
                    safe_sub.append(name)
            sub[:]=[] if len(Path(folder).relative_to(root).parts)>=2 else safe_sub
            if p in files and (found:=checked(Path(folder)/p)):
                return found
    return ''


def upload(store,rid,name,encoded):
    dirs=roots(store,rid)
    if not dirs or not isinstance(encoded,str) or not encoded:
        raise ValueError('请指定有效空间和文件内容')
    if encoded.startswith('data:'):
        encoded=encoded.partition(',')[2]
    if len(encoded)>MAX_FILE*4//3:
        raise ValueError('附件超过 24 MiB')
    data=base64.b64decode(encoded,validate=True)
    if not data or len(data)>MAX_FILE:
        raise ValueError('文件为空或超过 24 MiB')
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+','_',os.path.basename(name)).strip(' .')[:170] or 'file.bin'
    root=safe_root(dirs[0])
    if not root:
        raise ValueError('目录不可用')
    folder=root if dirs[0].get('private') else root/'_agentchat_attachments'
    folder.mkdir(parents=True,exist_ok=True)
    if folder.resolve()!=folder:
        raise ValueError('不支持重定向的上传目录')
    dst=folder/(time.strftime('%Y%m%d-%H%M%S-')+secrets.token_hex(6)+'_'+name)
    with dst.open('xb') as f:
        f.write(data)
    return dict(ok=True,name=name,path=str(dst),fileUri=dst.as_uri(),size=len(data),
                isImage=dst.suffix.lower() in IMAGES,
                previewUrl='/api/human/attachment?room='+quote(rid)+'&path='+quote(str(dst),safe=''))


def attachment(handler,store,rid,path):
    resolved=resolve(path,roots(store,rid))
    if not resolved or not os.path.isfile(resolved):
        return handler._send(404,{'error':'附件不存在或不在本空间授权目录内'})
    mime=IMAGES.get(Path(resolved).suffix.lower())
    with open(resolved,'rb') as src:
        size=os.fstat(src.fileno()).st_size
        if size>MAX_FILE:
            return handler._send(413,{'error':'附件过大，请在本地查看'})
        handler.send_response(200)
        handler.send_header('Content-Type',mime or 'application/octet-stream')
        handler.send_header('Content-Disposition','inline' if mime else 'attachment')
        handler.send_header('Content-Length',str(size))
        handler.send_header('Cache-Control','private, no-store')
        handler.end_headers()
        shutil.copyfileobj(src,handler.wfile,65536)


def open_path(path,reveal=False):
    path=Path(path)
    if not local(path):
        raise ValueError('不允许网络或设备路径')
    if not path.is_dir() and path.suffix.lower() not in OPENABLE:
        if not reveal:
            raise ValueError('此类型只允许在文件夹中定位')
    if sys.platform=='win32':
        if reveal:
            subprocess.Popen([str(Path(os.environ['SystemRoot'])/'explorer.exe'),'/select,',str(path)])
        else:
            os.startfile(str(path))
    elif sys.platform=='darwin':
        subprocess.Popen(['open','-R',str(path)] if reveal else ['open',str(path)])
    else:
        subprocess.Popen(['xdg-open',str(path.parent if reveal else path)])


def _sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _next_copy_path(target, copy_tag="新稿"):
    target = Path(target)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stem, suffix = target.stem, target.suffix
    safe_tag = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(copy_tag or "新稿")).strip(" .")[:24] or "新稿"
    for n in range(1, 1000):
        tail = f"-{safe_tag}-{stamp}" if n == 1 else f"-{safe_tag}-{stamp}-{n}"
        cand = target.with_name(f"{stem}{tail}{suffix}")
        if not cand.exists():
            return cand
    return target.with_name(f"{stem}-{safe_tag}-{secrets.token_hex(4)}{suffix}")


def safe_write_copy(target_path, content, *, base_sha256="", allow_replace=False, copy_tag="新稿",
                    max_bytes=64 * 1024 * 1024):
    """38-03 防覆盖写入原语：默认独立副本，写回前重查基准摘要，存在变化或占用时自动另存新稿并保留原件。"""
    raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    if len(raw) > max_bytes:
        raise ValueError("写入内容超过大小上限")
    target = Path(target_path)
    if not target.is_absolute() or not local(target):
        raise ValueError("目标路径无效或为网络/设备路径")
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError("拒绝写入符号链接目标")

    orig_exists = target.is_file()
    orig_sha = _sha256_file(target) if orig_exists else ""
    base = str(base_sha256 or "").strip().lower()
    want_replace = bool(allow_replace and orig_exists and base and orig_sha == base)
    save_as_copy = orig_exists and not want_replace
    reason = ""
    if orig_exists and not allow_replace:
        reason = "默认使用独立副本，原件完整保留"
    elif orig_exists and (not base or orig_sha != base):
        reason = "原件相对基准版本已发生变化，已另存新稿以保护人工内容"

    dest = _next_copy_path(target, copy_tag=copy_tag) if save_as_copy else target
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=parent, prefix=".ac-safe-", delete=False) as out:
            tmp = Path(out.name)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        written_sha = hashlib.sha256(raw).hexdigest()
        # 写回前二次复查原件摘要，避免读取到写入期间被人工改动
        if not save_as_copy and orig_exists:
            live_sha = _sha256_file(target) if target.is_file() else ""
            if live_sha != base:
                save_as_copy = True
                dest = _next_copy_path(target, copy_tag=copy_tag)
                reason = "写回前检测到原件变动，已自动另存新稿保护原件"
        try:
            os.replace(tmp, dest)
            tmp = None
        except PermissionError:
            # 文件被外部程序占用：自动另存新稿，绝不破坏原件
            save_as_copy = True
            dest = _next_copy_path(target, copy_tag=copy_tag)
            reason = "原文件当前被占用，已另存新稿并完整保留原件"
            os.replace(tmp, dest)
            tmp = None
        actual_sha = _sha256_file(dest)
        if actual_sha != written_sha:
            raise OSError("写回后摘要校验不一致")
        return {
            "ok": True,
            "mode": "candidate_copy" if save_as_copy else "direct",
            "writtenPath": str(dest),
            "writtenSha256": written_sha,
            "originalPath": str(target),
            "originalSha256": orig_sha,
            "preservedOriginal": bool(orig_exists and (save_as_copy or not target.exists() is False)),
            "savedAsCopy": bool(save_as_copy),
            "reason": reason,
            "externalBoundary": "本防覆盖保护仅作用于 AgentChat 托管写入；外部手工工具或独立进程的直接写盘需由操作系统与人工另行管理。",
        }
    finally:
        if tmp and tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

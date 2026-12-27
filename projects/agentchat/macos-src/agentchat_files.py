"""Desktop file access is scoped to a specific workspace, including uploads."""
import base64
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shutil
import subprocess
import sys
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
            sub[:]=[] if len(Path(folder).relative_to(root).parts)>=2 else [
                name for name in sub if checked(Path(folder)/name)]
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

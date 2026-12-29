"""Desktop owner session and per-room credentials. No credential data in diagnostics."""
import re
import ctypes
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from functools import lru_cache


@lru_cache(maxsize=1)
def _account_sid():
    # SID is locale independent. Do not rely on the interactive-users group
    # or on a mutable owner record when applying permissions to secrets.
    tool = os.path.join(os.environ["SystemRoot"], "System32", "whoami.exe")
    info = subprocess.run([tool, "/user", "/fo", "csv", "/nh"], check=True,
                          capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                          timeout=8).stdout
    match = re.search(rb'"(S-1-[0-9]+(?:-[0-9]+)+)"\s*$', info)
    if not match:
        raise OSError("无法识别当前用户，已停止创建凭据文件")
    return match[1].decode("ascii")


def write_owner_file(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
    try:
        if sys.platform=='win32':
            subprocess.run([os.path.join(os.environ['SystemRoot'],'System32','icacls.exe'),
                            str(tmp),'/inheritance:r','/grant:r','*' + _account_sid() + ':F'], check=True,
                           capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=8)
        else:
            tmp.chmod(0o600)
        with tmp.open('wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def fingerprint(token):
    return 'sha256:'+hashlib.sha256(token.encode('utf-8')).hexdigest()


def _crypt(c,data,protect):
    if sys.platform!='win32':
        from cryptography.fernet import Fernet
        key=Path(c.execute('PRAGMA database_list').fetchone()[2]).with_suffix('.room-key')
        if not key.exists() and protect:
            write_owner_file(key,Fernet.generate_key())
        box=Fernet(key.read_bytes())
        return box.encrypt(data) if protect else box.decrypt(data)
    class Blob(ctypes.Structure):
        _fields_=[('size',ctypes.c_ulong),('data',ctypes.c_void_p)]
    src=Blob(len(data),ctypes.cast(ctypes.c_char_p(data),ctypes.c_void_p))
    dst=Blob()
    fn=ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src),None,None,None,None,1,ctypes.byref(dst)):
        raise OSError('当前 Windows 用户无法访问空间凭据，请核实账户或轮换凭据')
    try:
        return ctypes.string_at(dst.data,dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def protect(c,token):
    if not token:
        return ''
    digest=fingerprint(token)
    c.execute('INSERT OR REPLACE INTO room_secrets VALUES(?,?)',(digest,_crypt(c,token.encode(),True)))
    return digest


def reveal(c,value):
    if not value or not value.startswith('sha256:'):
        return value
    row=c.execute('SELECT sealed FROM room_secrets WHERE digest=?',(value,)).fetchone()
    if not row:
        raise ValueError('缺少本机凭据，请轮换空间凭据')
    token=_crypt(c,row[0],False).decode()
    if not secrets.compare_digest(fingerprint(token),value):
        raise ValueError('本机凭据校验失败，请轮换空间凭据')
    return token


def migrate(c):
    c.execute('CREATE TABLE IF NOT EXISTS room_secrets(digest TEXT PRIMARY KEY,sealed BLOB NOT NULL)')
    for event,name in [('UPDATE OF room_token','rotate'),('DELETE','drop')]:
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS room_secret_{name} AFTER {event} ON room_members
            BEGIN DELETE FROM room_secrets WHERE digest=OLD.room_token
                AND NOT EXISTS(SELECT 1 FROM room_members WHERE room_token=OLD.room_token); END""")
    for rid,aid,tok in c.execute("""SELECT room_id,agent_id,room_token FROM room_members
            WHERE room_token<>'' AND room_token NOT LIKE 'sha256:%'""").fetchall():
        c.execute("UPDATE room_members SET room_token=? WHERE room_id=? AND agent_id=?",
                  (protect(c,tok),rid,aid))


def migrate_tokens(c):
    """Only live window tasks need a retrievable secret for a repeat copy.

    Completed tasks retain a lookup fingerprint during receipt reconciliation.
    The legacy credential is sealed separately from the room token lifecycle.
    """
    c.execute("CREATE TABLE IF NOT EXISTS task_secrets(digest TEXT PRIMARY KEY,sealed BLOB NOT NULL)")
    for event, name in (("UPDATE OF attempt_token,status,invalidated_at", "change"), ("DELETE", "drop")):
        condition = ("WHEN OLD.attempt_token<>NEW.attempt_token OR NEW.status<>'started' "
                     "OR NEW.invalidated_at<>0") if name == "change" else ""
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS task_secret_{name} AFTER {event} ON dispatch_attempts
            {condition}
            BEGIN DELETE FROM task_secrets WHERE digest=OLD.attempt_token; END""")
    for aid, value, status, invalid in c.execute(
            """SELECT attempt_id,attempt_token,status,invalidated_at FROM dispatch_attempts
               WHERE attempt_token<>'' AND attempt_token NOT LIKE 'sha256:%'""").fetchall():
        ref = seal_task(c, value) if status == "started" and not invalid else fingerprint(value)
        c.execute("UPDATE dispatch_attempts SET attempt_token=? WHERE attempt_id=?", (ref, aid))
    c.execute("""CREATE TRIGGER IF NOT EXISTS agent_secret_change AFTER UPDATE OF token,token_disabled ON agents
                 WHEN OLD.token<>NEW.token OR NEW.token_disabled=1
                 BEGIN DELETE FROM room_secrets WHERE digest=OLD.token
                     AND NOT EXISTS(SELECT 1 FROM room_members WHERE room_token=OLD.token); END""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS agent_secret_drop AFTER DELETE ON agents
                 BEGIN DELETE FROM room_secrets WHERE digest=OLD.token
                     AND NOT EXISTS(SELECT 1 FROM room_members WHERE room_token=OLD.token); END""")
    for aid, value, disabled in c.execute(
            "SELECT id,token,token_disabled FROM agents WHERE token<>'' AND token NOT LIKE 'sha256:%'").fetchall():
        c.execute("UPDATE agents SET token=? WHERE id=?",
                  (fingerprint(value) if disabled else protect(c, value), aid))


def seal_task(c, token):
    if not token:
        return ""
    ref = fingerprint(token)
    c.execute("INSERT INTO task_secrets VALUES(?,?)", (ref, _crypt(c, token.encode(), True)))
    return ref


def reveal_task(c, ref):
    if not ref:
        return ""
    row = c.execute("SELECT sealed FROM task_secrets WHERE digest=?", (ref,)).fetchone()
    if row:
        token = _crypt(c, row[0], False).decode()
        if secrets.compare_digest(fingerprint(token), ref):
            return token
    raise ValueError("任务凭据失效，请重新签发")

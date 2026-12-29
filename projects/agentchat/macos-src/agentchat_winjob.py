# -*- coding: utf-8 -*-
"""Windows 嵌套 Job Object 进程树托管 + 本机 CLI 自动寻路与白名单启动（纯标准库）。

设计要点（v5 审计定稿）：
- 主进程 BridgeRunner 持有 root_job（KILL_ON_JOB_CLOSE，句柄不继承），以 CREATE_SUSPENDED
  启动每个 Bridge，确认 AssignProcessToJobObject 成功后才 ResumeThread；
- Bridge 进程为单次 CLI 执行持有 attempt_job（KILL_ON_JOB_CLOSE，句柄不继承），同样以
  CREATE_SUSPENDED 启动 CLI，确认纳管成功后才 ResumeThread 并写入 stdin；
- 纳管失败立即 TerminateProcess 并抛出 JobAttachError，绝不放任未纳管进程运行；
- 彻底废弃 shell=True：.cmd 包装器显式走 [cmd.exe, "/d", "/c", verified_path, ...]。
"""
import agentchat_log as _diagnostics
import ctypes
from ctypes import wintypes
import os
import re
import shlex
import shutil
import subprocess
import sys

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
CREATE_SUSPENDED = 0x00000004 if sys.platform == "win32" else 0

# 可选额外 CLI 目录（通过环境变量 AGENTCHAT_CLI_DIRS 配置，不硬编码个人本机路径）
KNOWN_LOCAL_CLI_DIRS = []

_ENV_PATH_CACHE = {"key": None, "at": 0.0, "path": ""}
_EXE_RESOLVE_CACHE = {}


def clear_cli_env_cache():
    """清空本机 CLI PATH 与可执行文件定位缓存（手动刷新本机 Agent 时调用）。"""
    _ENV_PATH_CACHE["key"] = None
    _ENV_PATH_CACHE["at"] = 0.0
    _ENV_PATH_CACHE["path"] = ""
    _EXE_RESOLVE_CACHE.clear()


class JobAttachError(RuntimeError):
    """子进程未能成功纳入 Job Object 时抛出。"""


def _read_windows_registry_path():
    """实时读取 Windows 注册表用户/系统最新 Path（即使安装新 CLI 后未重启 AgentChat 也能立即可见）。"""
    if sys.platform != "win32":
        return []
    dirs = []
    try:
        import winreg
        targets = (
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        )
        for hive, sub in targets:
            try:
                with winreg.OpenKey(hive, sub) as key:
                    val, _ = winreg.QueryValueEx(key, "Path")
                    if isinstance(val, str) and val.strip():
                        for entry in val.split(os.pathsep):
                            expanded = os.path.expandvars(entry.strip().strip('"'))
                            if expanded:
                                dirs.append(expanded)
            except OSError:
                continue
    except Exception:
        _diagnostics.failure()
    return dirs


def build_child_env(extra_env=None):
    """构造注入受控 CLI 目录的子进程环境变量（带 15s PATH 轻量缓存，避免高频轮询重复扫注册表与磁盘）。"""
    import time
    env = dict(os.environ)
    cur_path = env.get("PATH", "")
    custom_dirs = env.get("AGENTCHAT_CLI_DIRS", "").strip()
    cache_key = (cur_path, custom_dirs)
    now = time.monotonic()
    if _ENV_PATH_CACHE["key"] == cache_key and (now - _ENV_PATH_CACHE["at"]) < 15.0 and _ENV_PATH_CACHE["path"]:
        env["PATH"] = _ENV_PATH_CACHE["path"]
        if extra_env:
            env.update(extra_env)
        return env
    parts = [p for p in cur_path.split(os.pathsep) if p]
    low_set = {p.lower().rstrip("\\/") for p in parts}
    candidates = list(KNOWN_LOCAL_CLI_DIRS)
    if custom_dirs:
        candidates.extend([p.strip() for p in custom_dirs.split(os.pathsep) if p.strip()])
    if sys.platform == "win32":
        candidates.extend(_read_windows_registry_path())
        home = os.path.expanduser("~")
        local_app = os.environ.get("LOCALAPPDATA", "")
        app_data = os.environ.get("APPDATA", "")
        prog_files = os.environ.get("ProgramFiles", "")
        nvm_sym = os.environ.get("NVM_SYMLINK", "")
        for p in (
            os.path.join(local_app, "codebuddy", "bin") if local_app else "",
            os.path.join(app_data, "npm") if app_data else "",
            os.path.join(local_app, "pnpm") if local_app else "",
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".volta", "bin"),
            os.path.join(home, "scoop", "shims"),
            nvm_sym,
            os.path.join(local_app, "Programs", "nodejs") if local_app else "",
            os.path.join(prog_files, "nodejs") if prog_files else "",
            os.path.join(home, ".bun", "bin"),
            os.path.join(home, ".cargo", "bin"),
        ):
            if p:
                candidates.append(p)
    if sys.platform == "darwin":
        home = os.path.expanduser("~")
        candidates.extend([
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
            os.path.join(home, ".local", "bin"),
            os.path.join(home, "bin"),
            os.path.join(home, ".npm-global", "bin"),
            os.path.join(home, ".bun", "bin"),
            os.path.join(home, ".cargo", "bin"),
            "/Applications/Tailscale.app/Contents/MacOS",
        ])
        nvm_root = os.path.join(home, ".nvm", "versions", "node")
        if os.path.isdir(nvm_root):
            try:
                vers = sorted(os.listdir(nvm_root), reverse=True)
                for v in vers[:3]:
                    candidates.append(os.path.join(nvm_root, v, "bin"))
            except OSError:
                pass
    suffix = []
    for d in candidates:
        if os.path.isdir(d) and d.lower().rstrip("\\/") not in low_set:
            suffix.append(d)
            low_set.add(d.lower().rstrip("\\/"))
    if suffix:
        env["PATH"] = os.pathsep.join(parts + suffix)
    _ENV_PATH_CACHE["key"] = cache_key
    _ENV_PATH_CACHE["at"] = now
    _ENV_PATH_CACHE["path"] = env.get("PATH", "")
    if extra_env:
        env.update(extra_env)
    return env


def wrap_cli_argv(exe_path, *args):
    """在 Windows 下对 .cmd/.bat 包装脚本自动使用 cmd.exe /d /c，避免直接执行失败。"""
    exe = str(exe_path or "")
    extra = [str(a) for a in args]
    if sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        return [comspec, "/d", "/c", exe] + extra
    return [exe] + extra


def resolve_cli_executable(exe_name, env=None):
    """在受控 PATH 与已知目录中解析 CLI 可执行文件绝对路径（默认环境带 15s 缓存）。"""
    if not exe_name:
        return ""
    if os.path.isabs(exe_name):
        return os.path.normpath(exe_name) if os.path.isfile(exe_name) else ""
    import time
    now = time.monotonic()
    cache_key = None
    if env is None:
        cache_key = (os.environ.get("PATH", ""), os.environ.get("AGENTCHAT_CLI_DIRS", ""), exe_name)
        hit = _EXE_RESOLVE_CACHE.get(cache_key)
        if hit and (now - hit[0]) < 15.0:
            if not hit[1] or os.path.isfile(hit[1]):
                return hit[1]
    search_env = env or build_child_env()
    found = shutil.which(exe_name, path=search_env.get("PATH", ""))
    res = os.path.normpath(found) if (found and os.path.isfile(found)) else ""
    if cache_key is not None:
        if len(_EXE_RESOLVE_CACHE) > 128:
            _EXE_RESOLVE_CACHE.clear()
        _EXE_RESOLVE_CACHE[cache_key] = (now, res)
    return res


CLI_MODEL_FLAGS = {
    "codex": ("--model", "-m"),
    "claude": ("--model",),
    "codebuddy": ("--model",),
    "grok": ("--model", "-m"),
    "gemini": ("--model", "-m"),
}


def split_cli_command(cmd_str):
    raw = (cmd_str or "").strip()
    if not raw:
        raise ValueError("空命令")
    if sys.platform != "win32":
        return shlex.split(raw)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    split = shell.CommandLineToArgvW
    split.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    argc = ctypes.c_int()
    argv = split(raw, ctypes.byref(argc))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        _k32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


def cli_tool(exe):
    return os.path.splitext(os.path.basename(exe))[0].lower()


def cli_model(tool, args):
    flags = CLI_MODEL_FLAGS.get(tool, ())
    for i, token in enumerate(args):
        if token == "--":
            break
        name, sep, value = token.partition("=")
        if name in flags:
            return value if sep else (args[i + 1] if i + 1 < len(args) else "")
    return ""


def configured_cli_model(tool, model, known_models=()):
    model = (model or "").strip()
    if tool == "codebuddy":
        model = {"hy4 flash": "hy4flash",
                 "deepseek v4.1 flash": "deepseek-v4.1-flash"}.get(model.lower(), model)
    if model and known_models:
        low = model.lower()
        matches = list(dict.fromkeys(
            str(m).strip() for m in known_models
            if isinstance(m, str) and m.strip().lower() == low
        ))
        if len(matches) == 1:
            model = matches[0]
    if tool in CLI_MODEL_FLAGS and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@+-]{0,79}", model):
        return model
    return ""


def parse_cmd_to_argv(cmd_str, env=None, allow_edit=False, allow_exec=False,
                      *, model="", write_dirs=(), apply_policy=False):
    """构造子进程参数，将托管授权转换为各 CLI 支持的权限模式。"""
    exe_raw, *rest = split_cli_command(cmd_str)
    tool = cli_tool(exe_raw)
    both = allow_edit and allow_exec
    sandbox_set = False
    permission_set = False
    filtered = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            filtered.extend(rest[i:])
            break
        name, sep, value = tok.lower().partition("=")
        size = 1
        keep = True
        if name in ("--permission-mode", "--approval-mode") or (
                tool == "codex" and name in ("-s", "--sandbox")):
            size = 1 if sep or i + 1 >= len(rest) else 2
            if size == 2:
                value = rest[i + 1].lower()
            if tool == "codex" and name in ("-s", "--sandbox"):
                keep = (value == "read-only" or value == "workspace-write" and allow_edit
                        or value == "danger-full-access" and both)
                # 编辑授权应能修复旧命令里留下的只读设置。
                if apply_policy and allow_edit and value == "read-only":
                    keep = False
                sandbox_set |= keep
            else:
                if value in ("acceptedits", "auto_edit"):
                    keep = allow_edit
                elif value in ("bypasspermissions", "dontask", "auto", "yolo"):
                    keep = both
                # 有授权时用统一配置修复历史命令中的 plan / acceptEdits 等低权限模式。
                if apply_policy and allow_edit and tool in ("claude", "codebuddy", "grok", "gemini"):
                    keep = False
        elif name in ("--always-approve", "--dangerously-skip-permissions",
                       "--dangerously-bypass-approvals-and-sandbox", "--yolo") or (
                tool in ("codebuddy", "gemini") and name == "-y"):
            keep = both
            permission_set |= keep
            sandbox_set |= keep and tool == "codex"
        elif name == "--full-auto":
            keep = allow_edit and allow_exec and not (apply_policy and tool == "codex")
        if keep:
            filtered.extend(rest[i:i + size])
        i += size

    if apply_policy:
        extra = []
        model = configured_cli_model(tool, model)
        if model and not cli_model(tool, filtered):
            extra.extend(["--model", model])
        if tool == "codex":
            if not sandbox_set:
                extra.extend(["--sandbox", "workspace-write" if allow_edit else "read-only"])
            if not permission_set:
                extra.extend(["--ask-for-approval", "never"])
            if allow_edit:
                for path in write_dirs:
                    extra.extend(["--add-dir", path])
        elif allow_edit and not permission_set:
            if tool == "codebuddy":
                if both:
                    extra.append("--dangerously-skip-permissions")
                else:
                    extra.extend(["--permission-mode", "acceptEdits", "--allowedTools=Edit,Write,MultiEdit"])
            elif tool in ("claude", "grok"):
                extra.extend(["--permission-mode", "bypassPermissions" if both else "acceptEdits"])
            elif tool == "gemini":
                extra.extend(["--approval-mode", "yolo" if both else "auto_edit"])
        if tool == "dsh" and not filtered:
            filtered = ["headless", "-"]
        filtered = extra + filtered

    resolved = resolve_cli_executable(exe_raw, env=env)
    exe_final = resolved or exe_raw

    if sys.platform == "win32" and exe_final.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        return [comspec, "/d", "/c", exe_final] + filtered
    return [exe_final] + filtered


if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _JobObjectExtendedLimitInformation = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_ALL_ACCESS = 0x001F0FFF
    _THREAD_SUSPEND_RESUME = 0x0002

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenThread.restype = wintypes.HANDLE
    _k32.ResumeThread.argtypes = [wintypes.HANDLE]
    _k32.ResumeThread.restype = wintypes.DWORD
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    _k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _k32.Thread32First.restype = wintypes.BOOL
    _k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _k32.Thread32Next.restype = wintypes.BOOL


def _resume_process_threads(pid):
    """恢复以 CREATE_SUSPENDED 启动的子进程主线程。"""
    if sys.platform != "win32":
        return
    snap = _k32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise JobAttachError("无法枚举挂起线程以恢复进程")
    try:
        te = _THREADENTRY32()
        te.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = _k32.Thread32First(snap, ctypes.byref(te))
        resumed = 0
        while ok:
            if te.th32OwnerProcessID == pid:
                ht = _k32.OpenThread(_THREAD_SUSPEND_RESUME, False, te.th32ThreadID)
                if ht:
                    try:
                        _k32.ResumeThread(ht)
                        resumed += 1
                    finally:
                        _k32.CloseHandle(ht)
            ok = _k32.Thread32Next(snap, ctypes.byref(te))
        if resumed == 0:
            raise JobAttachError("未找到目标进程的主线程")
    finally:
        _k32.CloseHandle(snap)


class WinJobObject:
    """Windows Job Object 封装（KILL_ON_JOB_CLOSE，非继承唯一句柄）。"""

    def __init__(self, name=None):
        self.handle = None
        if sys.platform != "win32":
            return
        h = _k32.CreateJobObjectW(None, name)
        if not h:
            raise JobAttachError("CreateJobObjectW 失败: %d" % ctypes.get_last_error())
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _k32.SetInformationJobObject(
            h, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            err = ctypes.get_last_error()
            _k32.CloseHandle(h)
            raise JobAttachError("SetInformationJobObject 失败: %d" % err)
        self.handle = h

    def assign_popen(self, popen_obj):
        if sys.platform != "win32":
            return
        if not self.handle:
            raise JobAttachError("Job Object 未初始化")
        proc_handle = int(popen_obj._handle)
        ok = _k32.AssignProcessToJobObject(self.handle, proc_handle)
        if not ok:
            err = ctypes.get_last_error()
            raise JobAttachError("AssignProcessToJobObject 失败: %d" % err)

    def close(self):
        if sys.platform == "win32" and self.handle:
            try:
                _k32.CloseHandle(self.handle)
            finally:
                self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def spawn_in_job(argv, job_obj=None, **popen_kw):
    """以 CREATE_SUSPENDED 启动子进程 → 确认纳管 Job Object → 再 ResumeThread。

    若纳管失败，立即 TerminateProcess 并抛出 JobAttachError，确保零逃逸子进程。
    """
    kw = dict(popen_kw)
    kw["shell"] = False
    if sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        kw.setdefault("startupinfo", startup)
    if sys.platform == "win32" and job_obj is not None:
        flags = kw.get("creationflags", 0) | CREATE_NO_WINDOW | CREATE_SUSPENDED
        kw["creationflags"] = flags
        p = subprocess.Popen(argv, **kw)
        try:
            job_obj.assign_popen(p)
            _resume_process_threads(p.pid)
        except Exception:
            try:
                p.kill()
            except Exception:
                _diagnostics.failure()
            try:
                p.wait(timeout=3)
            except Exception:
                _diagnostics.failure()
            raise
        return p
    if sys.platform == "win32":
        kw["creationflags"] = kw.get("creationflags", 0) | CREATE_NO_WINDOW
    else:
        kw.setdefault("start_new_session", True)
    return subprocess.Popen(argv, **kw)

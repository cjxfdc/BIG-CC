#!/usr/bin/env python3
"""
AgentChat Desktop · 模式 B 桌面窗口枚举与安全切窗定位模块（v5 第二阶段）

设计红线（严格审计约束）：
1. 纯 Python 3.12 标准库 ctypes 调用 Win32 API，零外部依赖。
2. 二期应用自动合成按键次数 auto_synth_keys == 0：本模块绝对不调用
   SendInput / keybd_event / PostMessage(WM_KEYDOWN/WM_CHAR) 等任何模拟按键 API。
3. 防 HWND 复用：通过 GetProcessTimes 读取进程创建时间 procCreateTime，
   必须 hwnd + pid + procCreateTime + processName 四项一致才直接复用句柄。
"""
import agentchat_log as _diagnostics
import ctypes
import ctypes.wintypes as wt
import os
import sys

IS_WIN = (sys.platform == "win32")

if IS_WIN:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SW_RESTORE = 9
    _SW_SHOW = 5

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
    _user32.EnumWindows.restype = wt.BOOL
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = wt.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wt.HWND

    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.CloseHandle.restype = wt.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wt.HANDLE,
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wt.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL


def _filetime_to_int(ft):
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def get_process_identity(pid):
    """读取进程创建时间 (procCreateTime) 与可执行文件名 (processName)。"""
    if not IS_WIN or not pid:
        return 0, ""
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return 0, ""
    try:
        ct = wt.FILETIME()
        et = wt.FILETIME()
        kt = wt.FILETIME()
        ut = wt.FILETIME()
        ctime = 0
        if _kernel32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            ctime = _filetime_to_int(ct)
        buf = ctypes.create_unicode_buffer(512)
        sz = wt.DWORD(512)
        pname = ""
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            pname = os.path.basename(buf.value)
        return ctime, pname
    finally:
        _kernel32.CloseHandle(h)


def get_window_info(hwnd):
    """读取单个窗口的实时信息；无效窗口返回 None。"""
    if not IS_WIN or not hwnd:
        return None
    h = wt.HWND(int(hwnd))
    if not _user32.IsWindow(h):
        return None
    n = _user32.GetWindowTextLengthW(h)
    title = ""
    if n > 0:
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(h, buf, n + 1)
        title = buf.value.strip()
    pid = wt.DWORD(0)
    _user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    pid_val = int(pid.value)
    ctime, pname = get_process_identity(pid_val)
    return {
        "hwnd": int(hwnd),
        "pid": pid_val,
        "procCreateTime": ctime,
        "processName": pname,
        "title": title[:200],
    }


def enum_visible_windows(exclude_pid=None):
    """枚举本机可见且有标题的顶层窗口（脱敏列表）。"""
    if not IS_WIN:
        return []
    my_pid = int(exclude_pid) if exclude_pid is not None else os.getpid()
    results = []

    def _cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            n = _user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if not title:
                return True
            pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid_val = int(pid.value)
            if pid_val == my_pid:
                return True
            ctime, pname = get_process_identity(pid_val)
            if not pname:
                return True
            results.append({
                "hwnd": int(hwnd),
                "pid": pid_val,
                "procCreateTime": ctime,
                "processName": pname,
                "title": title[:200],
            })
        except Exception:
            _diagnostics.failure()
        return True

    cb = _WNDENUMPROC(_cb)
    _user32.EnumWindows(cb, 0)
    results.sort(key=lambda x: (x["processName"].lower(), x["title"].lower()))
    return results


def _activate_hwnd(hwnd):
    """仅做窗口激活/置顶，绝不发送任何模拟按键（auto_synth_keys == 0）。"""
    if not IS_WIN:
        return False, "not_windows"
    h = wt.HWND(int(hwnd))
    if not _user32.IsWindow(h):
        return False, "window_not_found"
    try:
        if _user32.IsIconic(h):
            _user32.ShowWindow(h, _SW_RESTORE)
        else:
            _user32.ShowWindow(h, _SW_SHOW)
        _user32.BringWindowToTop(h)
        ok = bool(_user32.SetForegroundWindow(h))
        fg = int(_user32.GetForegroundWindow() or 0)
        if ok or fg == int(hwnd):
            return True, "focused"
        return False, "focus_blocked"
    except Exception:
        return False, "focus_blocked"


def focus_bound_window(
    target_hwnd=0,
    target_pid=0,
    target_proc_ctime=0,
    target_process="",
    target_title_hint="",
    windows_provider=None,
    window_info_provider=None,
    activate_fn=None,
):
    """
    安全定位并激活已绑定窗口（零模拟按键）：
    1) 仅当 hwnd + pid + procCreateTime + processName 四项完全一致时直接复用句柄；
    2) 句柄或进程实例变化时：
       - target_title_hint 为空 -> 409 window_rebind_required；
       - 非空按 processName + target_title_hint 匹配：仅唯一命中 1 窗才激活，
         0 命中返 404 window_not_found，>=2 歧义返 409 window_ambiguous。
    """
    get_info = window_info_provider or get_window_info
    list_wins = windows_provider or enum_visible_windows
    do_activate = activate_fn or _activate_hwnd

    t_hwnd = int(target_hwnd or 0)
    t_pid = int(target_pid or 0)
    t_ctime = int(target_proc_ctime or 0)
    t_proc = (target_process or "").strip()
    t_hint = (target_title_hint or "").strip()

    # 1. 四要素严格匹配（防 HWND 复用给不同进程实例）
    if t_hwnd > 0 and t_pid > 0 and t_ctime > 0 and t_proc:
        cur = get_info(t_hwnd)
        if (
            cur
            and int(cur.get("pid") or 0) == t_pid
            and int(cur.get("procCreateTime") or 0) == t_ctime
            and (cur.get("processName") or "").lower() == t_proc.lower()
        ):
            ok, code = do_activate(t_hwnd)
            return (200 if ok else 200), {
                "ok": ok,
                "code": code,
                "matchedBy": "exact_instance",
                "window": cur,
                "autoSynthKeys": 0,
                "notice": "已定位目标窗口，请核对已处于正确对话标签页后再手动粘贴。" if ok
                else "系统拦截了前台切换（可能受权限隔离限制），请手动切到该窗口后粘贴。",
            }

    # 2. 句柄或进程实例已变化：空标题线索直接要求重绑
    if not t_hint:
        return 409, {
            "ok": False,
            "error": "window_rebind_required",
            "code": "window_rebind_required",
            "autoSynthKeys": 0,
            "notice": "原绑定窗口已关闭或进程实例变化，且未配置标题线索，请重新选择目标窗口。",
        }

    wins = list_wins()
    low_hint = t_hint.lower()
    low_proc = t_proc.lower()
    cands = []
    for w in wins:
        if low_proc and (w.get("processName") or "").lower() != low_proc:
            continue
        if low_hint in (w.get("title") or "").lower():
            cands.append(w)

    if len(cands) == 0:
        return 404, {
            "ok": False,
            "error": "window_not_found",
            "code": "window_not_found",
            "autoSynthKeys": 0,
            "notice": f"未找到匹配的窗口（进程：{t_proc or '任意'}，标题含：{t_hint}），请先打开目标应用。",
        }
    if len(cands) > 1:
        return 409, {
            "ok": False,
            "error": "window_ambiguous",
            "code": "window_ambiguous",
            "autoSynthKeys": 0,
            "candidates": cands[:10],
            "notice": f"匹配到 {len(cands)} 个候选窗口，存在歧义，请手动重新绑定唯一窗口。",
        }

    hit = cands[0]
    ok, code = do_activate(hit["hwnd"])
    return 200, {
        "ok": ok,
        "code": code,
        "matchedBy": "title_hint",
        "window": hit,
        "autoSynthKeys": 0,
        "notice": "已按标题线索定位唯一窗口，请核对已处于正确对话标签页后再手动粘贴。" if ok
        else "系统拦截了前台切换（可能受权限隔离限制），请手动切到该窗口后粘贴。",
    }

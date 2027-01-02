# -*- coding: utf-8 -*-
"""AgentChat 桌面版入口。

职责：
- 单实例：CreateMutexW 命名互斥量（名字含数据目录哈希），无锁文件、
  无 os.kill(pid,0) 探活；异常终止后立刻重开可正常启动；
  重复启动时尝试激活已有窗口并退出（退出码 2）；
- 端口择位：默认 7300；被占时先探测是否本桌面服务（/api/desktop/ping），
  若是旧服务或其它程序则改用 7301+ 的空闲端口，绝不杀已有进程；
- 首次运行把旧 JSON/JSONL 幂等迁移进 SQLite（原文件只读、不改）；
- 启动内嵌 API 服务线程，再拉起界面：
  方案 A（优先）：pywebview（EdgeChromium/WebView2）独立原生窗口；
  方案 B（pywebview 不可用）：系统 Edge 的应用模式窗口
  msedge --app=http://127.0.0.1:<端口>。
命令行：
  agentchat_main.py [--server-only] [--data-dir DIR] [--legacy-dir DIR]
                    [--port N]
"""
import agentchat_log as _diagnostics
import argparse
import atexit
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
import platform

__author__ = "AgentChat"
__copyright__ = "Copyright (c) 2026 AgentChat. All Rights Reserved."
__owner_sig__ = ""
__owner_enc__ = ""

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from agentchat_core import AgentChatServer, Store, find_port  # noqa: E402

DEFAULT_PORT = 7300


def _exe_dir():
    """冻结（PyInstaller）模式下取 exe 所在目录，否则取源码目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return HERE


def _default_data_dir():
    """Windows 便携目录使用同级 app-data；macOS .app 包使用标准用户数据目录避免写入只读 Bundle。"""
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        return os.path.join(
            os.path.expanduser("~"), "Library", "Application Support", "AgentChat", "app-data"
        )
    return os.path.join(_exe_dir(), "app-data")


DEFAULT_DATA_DIR = _default_data_dir()


# ---------------- 单实例（Windows 命名互斥量 / macOS & Linux flock 文件锁） ----------------
def _mutex_name(data_dir):
    key = os.path.normcase(os.path.abspath(data_dir))
    return "Local\\AgentChatDesktop-" + hashlib.sha256(
        key.encode("utf-8")).hexdigest()[:16]


class SingleInstance:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.handle = None
        self._lock_file = None

    def acquire(self):
        if sys.platform != "win32":
            try:
                import fcntl
                os.makedirs(self.data_dir, exist_ok=True)
                lock_path = os.path.join(self.data_dir, ".instance.lock")
                f = open(lock_path, "a+b")
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    f.close()
                    return False
                self._lock_file = f
                atexit.register(self.release)
                return True
            except Exception:
                return True
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.restype = ctypes.c_void_p
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                         ctypes.c_wchar_p]
            h = k32.CreateMutexW(None, 0, _mutex_name(self.data_dir))
            if not h:
                return False
            if ctypes.get_last_error() == 0xB7:   # ERROR_ALREADY_EXISTS
                k32.CloseHandle(ctypes.c_void_p(h))
                return False
            self.handle = h
            atexit.register(self.release)
            return True
        except Exception:
            # 非 Windows 或 ctypes 不可用：退化为允许运行，不因此卡死
            return True

    def release(self):
        if self._lock_file is not None:
            try:
                self._lock_file.close()
            except Exception:
                _diagnostics.failure()
            self._lock_file = None
        if self.handle:
            try:
                ctypes.windll.kernel32.CloseHandle(
                    ctypes.c_void_p(self.handle))
            except Exception:
                _diagnostics.failure()
            self.handle = None


def activate_existing_window(data_dir=None):
    """尽力把已运行的 AgentChat 窗口（含托盘隐藏态）拉回前台。"""
    if data_dir:
        pj = os.path.join(data_dir, "port.json")
        if os.path.isfile(pj):
            try:
                with open(pj, encoding="utf-8") as f:
                    port = int((json.load(f) or {}).get("port") or 0)
                if port:
                    import urllib.request
                    op = urllib.request.build_opener(
                        urllib.request.ProxyHandler({}))
                    with op.open("http://127.0.0.1:%d/api/desktop/show" % port,
                                 timeout=1.5) as resp:
                        if resp.status == 200:
                            return True
            except Exception:
                _diagnostics.failure()
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "AgentChat" to activate'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
            )
            return True
        except Exception:
            return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, "AgentChat")
        if hwnd:
            user32.ShowWindow(hwnd, 5)          # SW_SHOW
            user32.ShowWindow(hwnd, 9)          # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        _diagnostics.failure()
    return False


def flash_taskbar_window():
    """Windows 下闪烁任务栏图标提醒用户（仅当窗口不在前台时持续闪到用户切回）。"""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, "AgentChat")
        if not hwnd:
            return False
        if user32.GetForegroundWindow() == hwnd:
            return True  # 已在前台，无需闪烁

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint),
                ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint),
            ]

        # FLASHW_ALL (3) | FLASHW_TIMERNOFG (12) = 15
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 15, 0, 0)
        user32.FlashWindowEx(ctypes.byref(info))
        return True
    except Exception:
        return False


def write_port_info(data_dir, port):
    try:
        with open(os.path.join(data_dir, "port.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"port": port, "pid": os.getpid()}, f)
    except OSError:
        pass


# ---------------- 界面层 ----------------
def choose_directory(win=None):
    """系统目录选择器，供 UI 的「选择文件夹」用（macOS 原生 NSOpenPanel / osascript，Windows tkinter）。"""
    if sys.platform == "darwin":
        if win is not None:
            try:
                import webview
                dlg_type = getattr(webview, "FOLDER_DIALOG", None)
                if dlg_type is None and hasattr(webview, "FileDialog"):
                    dlg_type = webview.FileDialog.FOLDER
                if dlg_type is not None:
                    res = win.create_file_dialog(dlg_type)
                    if res:
                        return str(res[0]).rstrip("/") or "/"
                    return ""
            except Exception:
                _diagnostics.failure()
        try:
            p = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择本机目录")'],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
            )
            if p.returncode == 0:
                chosen = p.stdout.decode("utf-8", "replace").strip()
                return chosen.rstrip("/") or ("/" if chosen else "")
        except Exception:
            _diagnostics.failure()
        return ""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            _diagnostics.failure()
        path = filedialog.askdirectory(title="选择本机目录", parent=root)
        root.destroy()
        if sys.platform == "win32":
            return (path or "").replace("/", "\\")
        return path or ""
    except Exception:
        return ""


def find_app_browser():
    """查找支持 --app= 独立窗口模式的 Chromium 系浏览器（兼容 Windows/macOS/Linux）。"""
    import shutil
    if sys.platform == "win32":
        cands = [
            os.path.join(os.environ.get("ProgramFiles(x86)", ""),
                         r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("ProgramFiles", ""),
                         r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("ProgramFiles", ""),
                         r"Google\Chrome\Application\chrome.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", ""),
                         r"Google\Chrome\Application\chrome.exe"),
        ]
        for c in cands:
            if c and os.path.isfile(c):
                return c
        return None
    if sys.platform == "darwin":
        cands = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        ]
        for c in cands:
            if os.path.isfile(c):
                return c
        return None
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "microsoft-edge", "microsoft-edge-stable"):
        p = shutil.which(name)
        if p:
            return p
    return None


def enable_hidpi_awareness():
    """Windows 下启用 Per-Monitor v2 高分屏感知，避免多屏缩放导致字体笔画粗细不均或模糊。"""
    if sys.platform != "win32":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                _diagnostics.failure()


def launch_ui(port, data_dir, server=None):
    """返回所用方案：A=pywebview 原生窗口，B=Chrome/Edge 应用模式，C=默认浏览器兜底。"""
    enable_hidpi_awareness()
    url = "http://127.0.0.1:%d/" % port
    if server:
        url += "#launch=" + server.renew_launch()
    try:
        import webview  # pywebview
    except Exception:
        webview = None
    if webview is not None:
        tray_state = {"icon": None, "real_exit": False, "hinted": False,
                      "win": None}

        def _invoke_ui(fn):
            w = tray_state.get("win")
            form = getattr(w, "native", None) if w is not None else None
            if form is None or getattr(form, "IsDisposed", False):
                return
            try:
                from System import Action
                if form.InvokeRequired:
                    form.Invoke(Action(fn))
                else:
                    fn()
            except Exception:
                try:
                    if not getattr(form, "IsDisposed", False):
                        fn()
                except Exception:
                    _diagnostics.failure()

        def _show_from_tray():
            def _do():
                w = tray_state.get("win")
                form = getattr(w, "native", None) if w is not None else None
                if form is None:
                    return
                import System.Windows.Forms as WinForms
                form.ShowInTaskbar = True
                form.Show()
                if form.WindowState == WinForms.FormWindowState.Minimized:
                    form.WindowState = WinForms.FormWindowState.Normal
                form.Activate()
                try:
                    hwnd = form.Handle.ToInt64()
                    ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                except Exception:
                    _diagnostics.failure()
            _invoke_ui(_do)
            _workbench_visibility(True)

        def _workbench_visibility(visible):
            script = "window.setWorkbenchHostVisible?.(%s)" % ("true" if visible else "false")

            def _update():
                try:
                    win.evaluate_js(script)
                except Exception:
                    _diagnostics.failure()

            threading.Thread(target=_update, daemon=True).start()

        def _show_panel_from_tray(script):
            _show_from_tray()

            def _open():
                try:
                    win.evaluate_js(script)
                except Exception as exc:
                    print("[Tray] 打开快捷入口失败：%s" % exc, flush=True)

            threading.Thread(target=_open, daemon=True).start()

        def _open_tray_logs():
            try:
                from agentchat_files import open_path
                path = os.path.join(data_dir, "bridge-logs")
                os.makedirs(path, exist_ok=True)
                open_path(path)
            except OSError:
                _balloon("AgentChat", "无法打开值守日志目录。")

        def _cleanup_tray():
            ni = tray_state.get("icon")
            if ni is None:
                return
            def _do():
                ni_cur = tray_state.get("icon")
                if ni_cur is not None:
                    try:
                        menu = ni_cur.ContextMenuStrip
                        ni_cur.Visible = False
                        ni_cur.ContextMenuStrip = None
                        ni_cur.Dispose()
                        if menu is not None:
                            menu.Dispose()
                    except Exception:
                        _diagnostics.failure()
                    tray_state["icon"] = None
            w = tray_state.get("win")
            form = getattr(w, "native", None) if w is not None else None
            if form is None or getattr(form, "IsDisposed", False):
                _do()
            else:
                _invoke_ui(_do)

        def _finish_window_exit():
            tray_state["real_exit"] = True
            _cleanup_tray()

            def _do():
                w = tray_state.get("win")
                form = getattr(w, "native", None) if w is not None else None
                if form is not None:
                    form.Close()
            _invoke_ui(_do)

        def _exit_from_tray():
            if server and server.updates:
                server.updates.request_exit(
                    _finish_window_exit,
                    lambda msg: _balloon("AgentChat 更新", msg),
                )
            else:
                _finish_window_exit()

        if server is not None:
            server.desktop_exit_fn = _exit_from_tray

        def _balloon(title, text):
            def _do():
                ni = tray_state.get("icon")
                if ni is not None:
                    try:
                        import System.Windows.Forms as WinForms
                        ni.ShowBalloonTip(3500, title, text,
                                          WinForms.ToolTipIcon.Info)
                    except Exception:
                        _diagnostics.failure()
            _invoke_ui(_do)

        class Api:
            def choose_directory(self):
                return choose_directory(tray_state.get("win"))

            def voice_input(self):
                from agentchat_voice import send_win_h
                return send_win_h()

            def voice_start(self):
                from agentchat_voice import voice_start
                return voice_start()

            def voice_stop(self):
                from agentchat_voice import voice_stop
                return voice_stop()

            def flash_window(self):
                if sys.platform == "darwin":
                    try:
                        subprocess.Popen(
                            ["osascript", "-e", 'display notification "有 Agent 完成了回复或 @了你" with title "AgentChat"'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                        return True
                    except Exception:
                        return False
                w = tray_state.get("win")
                form = getattr(w, "native", None) if w is not None else None
                if form is not None and tray_state.get("icon") is not None:
                    try:
                        if not form.Visible:
                            _balloon("AgentChat 新消息提醒",
                                     "有 Agent 完成了回复或 @了你，单击右下角托盘图标查看。")
                            return True
                    except Exception:
                        _diagnostics.failure()
                return flash_taskbar_window()
        try:
            init_w, init_h = 1120, 740
            if sys.platform == "win32":
                try:
                    sw = ctypes.windll.user32.GetSystemMetrics(0)
                    sh = ctypes.windll.user32.GetSystemMetrics(1)
                    if sw > 0 and sh > 0:
                        init_w = max(720, min(1140, int(sw * 0.78)))
                        init_h = max(520, min(760, int(sh * 0.78)))
                except Exception:
                    _diagnostics.failure()
            win = webview.create_window("AgentChat", url, js_api=Api(),
                                        width=init_w, height=init_h,
                                        min_size=(400, 340),
                                        resizable=True,
                                        zoomable=True)
            tray_state["win"] = win
            if sys.platform == "darwin" and server is not None:
                def _show_mac_window():
                    try:
                        win.show()
                    except Exception:
                        _diagnostics.failure()
                    try:
                        subprocess.Popen(
                            ["osascript", "-e", 'tell application "AgentChat" to activate'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        _diagnostics.failure()
                server.show_window_cb = _show_mac_window
            if sys.platform == "win32":
                if server is not None:
                    server.show_window_cb = _show_from_tray

                def _init_tray():
                    def _do():
                        try:
                            import clr
                            clr.AddReference("System.Windows.Forms")
                            clr.AddReference("System.Drawing")
                            import System.Windows.Forms as WinForms
                            import System.Drawing as Drawing
                            form = getattr(win, "native", None)
                            if form is None or tray_state.get("icon") is not None:
                                return
                            ni = WinForms.NotifyIcon()
                            icon_obj = getattr(form, "Icon", None)
                            if icon_obj is None:
                                ico_path = os.path.normpath(
                                    os.path.join(HERE, "..", "assets", "agentchat.ico"))
                                if os.path.isfile(ico_path):
                                    icon_obj = Drawing.Icon(ico_path)
                                else:
                                    icon_obj = Drawing.Icon.ExtractAssociatedIcon(
                                        sys.executable)
                            ni.Icon = icon_obj
                            ni.Text = "AgentChat — 多 Agent 协作"

                            try:
                                from agentchat_tray import create_menu
                                ni.ContextMenuStrip = create_menu(
                                    form, _show_from_tray, _show_panel_from_tray,
                                    _open_tray_logs, _exit_from_tray)
                            except Exception as exc:
                                print("[Tray] 自定义菜单初始化失败：%s" % exc, flush=True)
                                menu = WinForms.ContextMenuStrip()
                                menu.Items.Add("打开主窗口").Click += lambda s, a: _show_from_tray()
                                menu.Items.Add("退出 AgentChat").Click += lambda s, a: _exit_from_tray()
                                ni.ContextMenuStrip = menu
                            def _on_mouse_click(s, a):
                                if a.Button == WinForms.MouseButtons.Left:
                                    _show_from_tray()
                            ni.MouseClick += _on_mouse_click
                            ni.DoubleClick += lambda s, a: _show_from_tray()
                            ni.Visible = True
                            tray_state["icon"] = ni
                            atexit.register(_cleanup_tray)
                        except Exception as ex:
                            print("[Tray] 初始化失败：%s" % ex, flush=True)
                    _invoke_ui(_do)

                def _on_closing():
                    close_to_tray = True
                    if server is not None:
                        try:
                            close_to_tray = bool(
                                server.store.get_prefs().get("closeToTray", True))
                        except Exception:
                            close_to_tray = True
                    if tray_state["real_exit"]:
                        _cleanup_tray()
                        return True
                    if tray_state.get("icon") is None or not close_to_tray:
                        if server and server.updates and server.updates.status()["prepared"]:
                            threading.Thread(target=_exit_from_tray, daemon=True).start()
                            return False
                        _cleanup_tray()
                        return True
                    def _hide():
                        form = getattr(win, "native", None)
                        if form is not None:
                            form.Hide()
                    _invoke_ui(_hide)
                    _workbench_visibility(False)
                    if not tray_state["hinted"]:
                        tray_state["hinted"] = True
                        _balloon(
                            "AgentChat 已最小化到托盘",
                            "Agent 仍在后台运行。单击图标打开窗口，右键可查看快捷菜单。")
                    return False

                win.events.shown += _init_tray
                if server and server.updates:
                    server.updates.schedule(_balloon)
                win.events.closing += _on_closing
                win.events.closed += _cleanup_tray
            webview.start()
            _cleanup_tray()
            return "A"
        except Exception as e:
            _cleanup_tray()
            print("[UI] pywebview 启动失败，改用浏览器应用模式",
                  flush=True)
    if server:
        url = url.split('#', 1)[0] + "#launch=" + server.renew_launch()
    browser = find_app_browser()
    if browser:
        profile = os.path.join(data_dir, "browser-profile")
        p = subprocess.Popen([browser, "--app=" + url,
                              "--window-size=1180,760",
                              "--user-data-dir=" + profile,
                              "--no-first-run"])
        try:
            p.wait()
        except KeyboardInterrupt:
            pass
        return "B"
    print("[UI] 使用系统默认浏览器打开本地桌面（按 Ctrl+C 停止服务）", flush=True)
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        _diagnostics.failure()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    return "C"


def main():
    # 冻结版复用同一个 exe 跑 bridge（一键挂机时由 runner 拉起）
    if "--bridge" in sys.argv[1:]:
        sys.argv.remove("--bridge")
        from agentchat_bridge import main as bridge_main
        sys.exit(bridge_main())

    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--legacy-dir", default=None,
                    help="旧版 data 目录（db.json + messages/），只读迁移")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--server-only", action="store_true")
    ap.add_argument("--update-test-config", help=argparse.SUPPRESS)
    ap.add_argument("--update-health", nargs=3, help=argparse.SUPPRESS)
    ap.add_argument("--update-apply", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--update-recover", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--update-rollback", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--relaunch", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    from agentchat_update_install import Installer, maintain
    from agentchat_update_trust import Policy, UpdateError, app_version, json_write, stored
    from agentchat_updates import UpdateController

    if any((args.update_health, args.update_apply, args.update_recover, args.update_rollback)):
        sys.exit(maintain(HERE, args))
    data_dir = os.path.abspath(args.data_dir)
    install = Path(_exe_dir()).resolve()
    policy = Policy(config=args.update_test_config, install=install)
    installer = None
    local_portable = (sys.platform == "win32" and getattr(sys, "frozen", False)
                      and platform.machine().lower() in ("amd64", "x86_64")
                      and Path(data_dir).absolute() == install / "app-data")
    if local_portable:
        try:
            installer = Installer(install)
            if not installer.lease.acquire():
                updating = (installer.root / "apply.json").is_file() or stored(installer.journal).get("phase") in (
                    "preparing", "backed-up", "switching", "old-moved", "candidate-moved"
                )
                if updating and policy.environment != "test":
                    try:
                        import ctypes
                        ctypes.windll.user32.MessageBoxW(
                            None,
                            "AgentChat 正在后台安装更新，请稍候几秒，安装完成后会自动重新打开。",
                            "AgentChat 正在更新",
                            0x40 | 0x40000,
                        )
                    except Exception:
                        pass
                else:
                    activate_existing_window(data_dir)
                sys.exit(2)
            atexit.register(installer.lease.close)
            transaction = stored(installer.journal)
            request = stored(installer.root / "apply.json")
            recovery = installer.recovery_needed() or (transaction.get("phase") in ("preparing", "backed-up")
                and transaction.get("sha256") == (request.get("manifest") or {}).get("sha256"))
            if recovery or request:
                helper = installer.worker()
                argv = [str(helper), "--update-recover" if recovery else "--update-apply"]
                if policy.environment != "test":
                    argv.append("--relaunch")
                installer.lease.close()
                subprocess.Popen(
                    argv,
                    cwd=helper.parent, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return
            json_write(installer.root / "install.json", {"directory": str(install)})
        except PermissionError:
            if installer and installer.lease.file:
                raise
            installer = None
    if policy.environment == "test" and not installer:
        raise UpdateError("自动更新演练必须使用隔离的 Windows x64 便携安装及默认数据目录")
    os.makedirs(data_dir, exist_ok=True)

    lock = SingleInstance(data_dir)
    if not lock.acquire():
        activate_existing_window(data_dir)
        port_info = {}
        pj = os.path.join(data_dir, "port.json")
        if os.path.isfile(pj):
            try:
                with open(pj, encoding="utf-8") as f:
                    port_info = json.load(f)
            except Exception:
                _diagnostics.failure()
        print("桌面服务已在运行（PID %s，端口 %s）。本进程退出。"
              % (port_info.get("pid", "?"), port_info.get("port", "?")))
        sys.exit(2)

    from agentchat_resilience import prepare_upgrade_isolated_dir
    iso_info = prepare_upgrade_isolated_dir(data_dir)
    db_path = iso_info["dbPath"]
    store = Store(db_path)

    legacy = args.legacy_dir
    if legacy is None:
        cands = [os.path.normpath(os.path.join(HERE, "..", "data"))]
        exe_dir = _exe_dir()
        if getattr(sys, "frozen", False):
            # exe 在 dist/<名>/ 下时，逐层向上找项目 data 目录
            cands += [os.path.normpath(os.path.join(exe_dir, "..", "data")),
                      os.path.normpath(os.path.join(exe_dir, "..", "..",
                                                    "data"))]
        for cand in cands:
            if os.path.isfile(os.path.join(cand, "db.json")):
                legacy = cand
                break
    if legacy:
        mig = store.migrate_legacy(legacy)
        print("[迁移] %s -> %s : %s" % (legacy, db_path,
                                        json.dumps(mig, ensure_ascii=False)))
    else:
        print("[迁移] 未发现旧版数据目录，跳过")

    port, already_desktop = find_port("127.0.0.1", args.port)
    if already_desktop:
        print("端口 %d 已被另一 AgentChat 桌面服务占用。本进程退出。" % port)
        sys.exit(3)
    if port != args.port:
        print("[端口] %d 被占用（旧服务或其它程序，已保留不动），"
              "改用 %d" % (args.port, port))
    write_port_info(data_dir, port)

    server = AgentChatServer(store, "127.0.0.1", port)
    server.updates = UpdateController(server, app_version(HERE), policy, installer)
    exit_requested = threading.Event()
    if args.server_only and policy.environment == "test":
        server.update_test_exit = exit_requested.set
    # 一键挂机：桌面端托管 bridge 子进程（preset 列表给界面用）
    from agentchat_runner import BridgeRunner, preset_list
    runner = BridgeRunner(store, data_dir, port)
    server.runner = runner
    server.presets = preset_list()
    atexit.register(runner.shutdown)
    # 在对外开放 HTTP /health 与写入 session.token 前先完成手机网关开机自启，避免启动瞬间竞态
    try:
        if server.mobile.auto_start_on_boot(allow_tailscale_probe=(not args.server_only)):
            print("[手机网关] 已默认开启：127.0.0.1:%d (%s)" % (
                server.mobile.listener.server_port, server.mobile.origin), flush=True)
    except Exception:
        _diagnostics.failure()
    if args.server_only:
        from agentchat_auth import write_owner_file
        session_file=Path(data_dir)/'session.token'
        server.session_file = session_file
        write_owner_file(session_file,server.session_token.encode("ascii"))
        atexit.register(session_file.unlink,missing_ok=True)
    handler = server.make_handler()
    from agentchat_security import LocalServer
    server.httpd = LocalServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.httpd.serve_forever,
                     daemon=True).start()
    print("[服务] http://127.0.0.1:%d （数据：%s）" % (port, db_path))
    # Only after HTTP is listening can a managed worker claim queued work.
    server.wake_pending_rooms()
    from agentchat_inspections import worker
    inspection_stop = threading.Event()
    inspection_thread = threading.Thread(target=worker, args=(store,inspection_stop),
                                         name="local-inspections",daemon=True)
    inspection_thread.start()

    try:
        if args.server_only:
            try:
                exit_requested.wait()
            except KeyboardInterrupt:
                pass
            return
        scheme = launch_ui(port, data_dir, server=server)
        print("[UI] 窗口已关闭（方案 %s）。" % scheme)
    finally:
        inspection_stop.set()
        inspection_thread.join(timeout=5)
        # 先唤醒所有长轮询并返回 stop:true，再停止托管 bridge 和 HTTP 服务
        try:
            server.mark_closing()
            time.sleep(0.35)
        except Exception:
            _diagnostics.failure()
        try:
            runner.shutdown()
        except Exception:
            _diagnostics.failure()
        try:
            server.httpd.shutdown()
        except Exception:
            _diagnostics.failure()
        with runner.lock:
            clean_exit = not runner.procs and not runner.stopping
        store.close()
        if server.updates.apply and clean_exit:
            installer.log(f"实例 {os.getpid()} 已收口，字库与托管进程已关闭")
            installer.lease.close()
            server.updates.launch_worker(relaunch=(policy.environment != "test"))
        elif server.updates.apply:
            installer.log("待退出的托管进程尚未回收，更新已推迟")
            (installer.root / "apply.json").unlink(missing_ok=True)


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""语音输入：接入微信输入法（Windows 2.1.0+）的语音识别。

官方交互：在任何输入框里「长按 Ctrl+Win」开始说话，松开即识别上屏
（自动加标点、分段、去口水词）。本模块用 SendInput 模拟按住/松开
这对组合键，把触发权交给微信输入法，替换原 Win+H 系统语音键入方案。

要点：64 位下 INPUT 结构体必须为 40 字节 —— union 里要放完整的
MOUSEINPUT，否则 SendInput 拒收。任一次 SendInput 返回值 != 1
一律如实返回 False，不谎报成功（尤其要保证按下的键最终被释放，
避免 Ctrl+Win 卡住）。

保留 send_win_h()（原系统 Win+H 方案）作为兜底，便于极端情况下
手动对比；UI 默认只走微信输入法方案。
"""
import ctypes


def _make_input_factory():
    """构造 INPUT 结构体（含完整 MOUSEINPUT union）。返回 (INPUT类, 尺寸校验)。"""
    PUL = ctypes.POINTER(ctypes.c_ulong)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long),
                    ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_ulong),
                    ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong),
                    ("dwExtraInfo", PUL)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort),
                    ("wScan", ctypes.c_ushort),
                    ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong),
                    ("dwExtraInfo", PUL)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_ulong),
                    ("wParamL", ctypes.c_short),
                    ("wParamH", ctypes.c_ushort)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT),
                    ("ki", KEYBDINPUT),
                    ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong),
                    ("ii", _INPUTUNION)]

    import sys
    need = 40 if sys.maxsize > 2 ** 32 else 28
    return INPUT, need


def _send_key(user32, INPUT, vk, up=False):
    i = INPUT()
    i.type = 1  # INPUT_KEYBOARD
    i.ii.ki.wVk = vk
    i.ii.ki.dwFlags = 2 if up else 0  # KEYEVENTF_KEYUP
    return user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT)) == 1


# 微信输入法语音：按住 Ctrl+Win
VK_CONTROL = 0x11
VK_LWIN = 0x5B


def voice_start():
    """按下（按住）Ctrl+Win —— 触发微信输入法开始收音。成功返回 True。"""
    import sys
    if sys.platform != "win32":
        return False
    try:
        INPUT, need = _make_input_factory()
        if ctypes.sizeof(INPUT) != need:
            return False
        user32 = ctypes.windll.user32
        if not _send_key(user32, INPUT, VK_CONTROL):
            return False
        if not _send_key(user32, INPUT, VK_LWIN):
            # Win 没按下去，必须把已按下的 Ctrl 释放掉
            _send_key(user32, INPUT, VK_CONTROL, up=True)
            return False
        return True
    except Exception:
        return False


def voice_stop():
    """松开 Ctrl+Win —— 结束收音，微信输入法识别上屏。成功返回 True。"""
    import sys
    if sys.platform != "win32":
        return False
    try:
        INPUT, need = _make_input_factory()
        if ctypes.sizeof(INPUT) != need:
            return False
        user32 = ctypes.windll.user32
        ok1 = _send_key(user32, INPUT, VK_LWIN, up=True)
        ok2 = _send_key(user32, INPUT, VK_CONTROL, up=True)
        return ok1 and ok2
    except Exception:
        return False


def send_win_h():
    """（兜底，保留）触发 Windows 系统语音键入（Win+H）。成功返回 True。"""
    import sys
    if sys.platform != "win32":
        return False
    try:
        INPUT, need = _make_input_factory()
        if ctypes.sizeof(INPUT) != need:
            return False
        user32 = ctypes.windll.user32
        VK_H = 0x48
        if not _send_key(user32, INPUT, VK_LWIN):
            return False
        if not _send_key(user32, INPUT, VK_H):
            _send_key(user32, INPUT, VK_LWIN, up=True)
            return False
        if not _send_key(user32, INPUT, VK_H, up=True):
            return False
        if not _send_key(user32, INPUT, VK_LWIN, up=True):
            return False
        return True
    except Exception:
        return False

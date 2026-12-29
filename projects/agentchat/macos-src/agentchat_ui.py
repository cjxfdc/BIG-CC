# -*- coding: utf-8 -*-
"""AgentChat 桌面版 UI：tkinter 原生控件（无浏览器/无 WebView）。

- 中文界面：空间列表 / 历史 / 成员 / 输入 / 邀请
- Enter 发送，Shift+Enter 换行，Ctrl+N 新空间
- 语音输入：🎤 按住说话（微信输入法语音识别，Ctrl+Alt+H 同样按住生效）
- 邀请可选预设角色或自定义角色，角色随邀请入群并传给 bridge
- 空间可用系统目录选择器映射本机目录，受邀 Agent 在该目录下协作
"""
import agentchat_log as _diagnostics
import ctypes
import datetime
import json
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from agentchat_core import PRESET_ROLES
from agentchat_voice import voice_start, voice_stop

OPENER = None  # 由 _http 初始化（禁代理，防 127.0.0.1 被劫持）


def _http():
    global OPENER
    if OPENER is None:
        import urllib.request
        OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({}))
    return OPENER


def api(port, path, params=None, payload=None):
    import urllib.parse
    import urllib.request
    url = "http://127.0.0.1:%d%s" % (port, path)
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json; charset=utf-8"})
    with _http().open(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_win_h():
    """（兜底保留）触发 Windows 语音键入（Win+H）。"""
    try:
        SendInput = ctypes.windll.user32.SendInput
        PUL = ctypes.POINTER(ctypes.c_ulong)

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", ctypes.c_ushort),
                        ("wScan", ctypes.c_ushort),
                        ("dwFlags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong),
                        ("dwExtraInfo", PUL)]

        class INPUT(ctypes.Structure):
            class _I(ctypes.Union):
                _fields_ = [("ki", KEYBDINPUT)]
            _fields_ = [("type", ctypes.c_ulong), ("ii", _I)]

        VK_LWIN, VK_H = 0x5B, 0x48
        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 2

        def key(vk, up=False):
            i = INPUT()
            i.type = INPUT_KEYBOARD
            i.ii.ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, None)
            SendInput(1, ctypes.byref(i), ctypes.sizeof(i))

        key(VK_LWIN)
        key(VK_H)
        key(VK_H, up=True)
        key(VK_LWIN, up=True)
        return True
    except Exception:
        return False


class InviteDialog(tk.Toplevel):
    """邀请成员：预设角色下拉 + 自定义角色；邀请明确带角色。"""

    def __init__(self, master, port, room):
        super().__init__(master)
        self.port, self.room = port, room
        self.title("邀请成员 - %s" % room["name"])
        self.geometry("460x330")
        self.resizable(False, False)
        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Agent 名称：").grid(row=0, column=0,
                                                 sticky="w", pady=4)
        self.e_name = ttk.Entry(frm, width=28)
        self.e_name.grid(row=0, column=1, pady=4)
        ttk.Label(frm, text="角色（预设）：").grid(row=1, column=0,
                                                   sticky="w", pady=4)
        self.cb_role = ttk.Combobox(frm, values=PRESET_ROLES + ["自定义…"],
                                    width=26, state="readonly")
        self.cb_role.current(0)
        self.cb_role.grid(row=1, column=1, pady=4)
        ttk.Label(frm, text="自定义角色：").grid(row=2, column=0,
                                                 sticky="w", pady=4)
        self.e_custom = ttk.Entry(frm, width=28)
        self.e_custom.grid(row=2, column=1, pady=4)
        ttk.Label(frm, text="（选“自定义…”时填写，将保存为本群该成员的角色）",
                  foreground="#777").grid(row=3, column=0, columnspan=2,
                                          sticky="w")
        self.result_text = tk.Text(frm, height=8, width=52, state="disabled")
        self.result_text.grid(row=4, column=0, columnspan=2, pady=10)
        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=2)
        ttk.Button(btns, text="邀请入群", command=self.do_invite).pack(
            side="left", padx=6)
        ttk.Button(btns, text="关闭", command=self.destroy).pack(
            side="left", padx=6)

    def do_invite(self):
        name = self.e_name.get().strip()
        if not name:
            messagebox.showwarning("提示", "请填写 Agent 名称", parent=self)
            return
        preset = self.cb_role.get()
        custom = self.e_custom.get().strip()
        role = custom if preset == "自定义…" else preset
        if preset == "自定义…" and not custom:
            messagebox.showwarning("提示", "请填写自定义角色", parent=self)
            return
        try:
            r = api(self.port, "/api/human/invite", payload={
                "roomId": self.room["id"], "name": name, "role": role,
                "customRole": custom if preset == "自定义…" else ""})
        except Exception as e:
            messagebox.showerror("邀请失败", str(e), parent=self)
            return
        txt = ("已邀请：%s\n角色：%s\n邀请码：%s\n\n"
               "Agent 接入方式（用邀请码配对，角色随邀请入群）：\n"
               "POST /api/pair  {\"code\":\"%s\",\"name\":\"%s\",\n"
               "  \"role\":\"%s\"}\n"
               "或 CLI：python agentchat_bridge.py --port %d --room %s\n"
               "  --token <配对返回的token> --cmd <你的Agent命令>") % (
            name, role or "（未指定）", r["inviteCode"], r["inviteCode"],
            name, role, self.port, self.room["id"])
        self.result_text.configure(state="normal")
        self.result_text.delete("1.0", "end")
        self.result_text.insert("1.0", txt)
        self.result_text.configure(state="disabled")
        self.event_generate("<<Invited>>")


class DesktopApp:
    def __init__(self, port, data_dir):
        self.port = port
        self.data_dir = data_dir
        self.rooms = []
        self.room = None
        self.members = []
        self.oldest_seq = None
        self.rendered = set()
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.title("AgentChat 桌面版")
        self.root.geometry("1180x720")
        self._build()
        self._bind_keys()
        self.root.after(150, self.refresh_rooms)
        self.root.after(200, self._pump)
        self.poll_thread = None

    # ---------- 布局 ----------
    def _build(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            _diagnostics.failure()
        # 左：空间
        left = ttk.LabelFrame(self.root, text="空间", padding=6)
        left.pack(side="left", fill="y", padx=6, pady=6)
        self.lb_rooms = tk.Listbox(left, width=22, height=18,
                                   exportselection=False)
        self.lb_rooms.pack(fill="y", expand=True)
        self.lb_rooms.bind("<<ListboxSelect>>", self.on_select_room)
        ttk.Button(left, text="新建空间 (Ctrl+N)",
                   command=self.new_room).pack(fill="x", pady=(6, 2))
        ttk.Button(left, text="映射本机目录…",
                   command=self.map_dir).pack(fill="x", pady=2)
        ttk.Button(left, text="邀请成员（带角色）…",
                   command=self.invite).pack(fill="x", pady=2)
        ttk.Button(left, text="启动 Agent 桥（cwd=映射目录）",
                   command=self.start_bridge).pack(fill="x", pady=2)
        # 中：历史 + 输入
        mid = ttk.Frame(self.root)
        mid.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        topbar = ttk.Frame(mid)
        topbar.pack(fill="x")
        self.lbl_room = ttk.Label(topbar, text="（未选择空间）",
                                  font=("Microsoft YaHei UI", 11, "bold"))
        self.lbl_room.pack(side="left")
        self.lbl_dir = ttk.Label(topbar, text="", foreground="#077")
        self.lbl_dir.pack(side="left", padx=12)
        ttk.Button(topbar, text="加载更早历史", command=self.load_older).pack(
            side="right")
        self.txt = tk.Text(mid, wrap="word", state="disabled", padx=10,
                           pady=8, font=("Microsoft YaHei UI", 10))
        sb = ttk.Scrollbar(mid, command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True, pady=(4, 0))
        sb.pack(side="right", fill="y", pady=(4, 0))
        for tag, cfg in {
            "human": {"foreground": "#0a58ca"},
            "agent": {"foreground": "#1a1a1a"},
            "system": {"foreground": "#888"},
            "sim": {"foreground": "#7048a8"},
            "meta": {"foreground": "#999", "font":
                     ("Microsoft YaHei UI", 8)},
            "mention": {"foreground": "#c0392b"},
        }.items():
            self.txt.tag_configure(tag, **cfg)
        inp = ttk.LabelFrame(mid, text="输入（Enter 发送 / Shift+Enter 换行 /"
                                       " 按住 Ctrl+Alt+H 语音）", padding=4)
        inp.pack(fill="x", pady=(6, 0))
        self.input = tk.Text(inp, height=4, wrap="word",
                             font=("Microsoft YaHei UI", 10))
        self.input.pack(side="left", fill="both", expand=True)
        self.input.bind("<Return>", self.on_enter)
        side = ttk.Frame(inp)
        side.pack(side="right", fill="y")
        self.vbtn = ttk.Button(side, text="🎤 语音（按住）")
        self.vbtn.pack(pady=(2, 4), padx=4)
        self.vbtn.bind("<ButtonPress-1>", lambda e: self.voice(True))
        self.vbtn.bind("<ButtonRelease-1>", lambda e: self.voice(False))
        ttk.Button(side, text="发送", command=self.send_msg).pack(
            padx=4)
        # 右：成员
        right = ttk.LabelFrame(self.root, text="成员 / 角色", padding=6)
        right.pack(side="right", fill="y", padx=6, pady=6)
        self.lb_members = tk.Listbox(right, width=24, height=24)
        self.lb_members.pack(fill="y", expand=True)
        self.status = ttk.Label(self.root, text="", anchor="w",
                                foreground="#555")
        self.status.pack(side="bottom", fill="x")

    def _bind_keys(self):
        self.root.bind("<Control-n>", lambda e: self.new_room())
        self.root.bind("<Control-N>", lambda e: self.new_room())
        self.root.bind("<Control-Alt-h>", lambda e: self.voice(True))
        self.root.bind("<Control-Alt-H>", lambda e: self.voice(True))
        self.root.bind("<KeyRelease-Control-Alt-h>",
                       lambda e: self.voice(False))
        self.root.bind("<KeyRelease-Control-Alt-H>",
                       lambda e: self.voice(False))

    # ---------- 网络 ----------
    def refresh_rooms(self):
        try:
            st = api(self.port, "/api/human/state",
                     params={"room": self.room["id"]} if self.room else {})
        except Exception as e:
            self.status.configure(text="服务未就绪：%s" % e)
            self.root.after(1500, self.refresh_rooms)
            return
        self.rooms = st["rooms"]
        self.lb_rooms.delete(0, "end")
        for r in self.rooms:
            mark = " 📁" if r.get("dir") else ""
            self.lb_rooms.insert("end", r["name"] + mark)
        if self.room is None and self.rooms:
            self.lb_rooms.selection_set(0)
            self.on_select_room()
        self.status.configure(
            text="服务 127.0.0.1:%d · 数据 %s" % (self.port, self.data_dir))
        if self.room:
            self.render_state(st)

    def on_select_room(self, _e=None):
        sel = self.lb_rooms.curselection()
        if not sel:
            return
        rid = self.rooms[sel[0]]["id"]
        self.room = next((r for r in self.rooms if r["id"] == rid), None)
        self.oldest_seq = None
        self.rendered = set()
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")
        self.lbl_room.configure(text=self.room["name"])
        self._show_dir()
        self.refresh_room_state()

    def _show_dir(self):
        d = (self.room or {}).get("dir") or ""
        self.lbl_dir.configure(
            text=("映射目录：" + d) if d else "（未映射目录）")

    def refresh_room_state(self):
        if not self.room:
            return
        try:
            st = api(self.port, "/api/human/state",
                     params={"room": self.room["id"]})
        except Exception as e:
            self.status.configure(text="刷新失败：%s" % e)
            return
        self.render_state(st)
        self._start_poll()

    def render_state(self, st):
        if not self.room:
            return
        self.members = st.get("members", [])
        self.lb_members.delete(0, "end")
        self.lb_members.insert("end", "我（人类，裁决者）")
        for m in self.members:
            role = m.get("role") or "协作者"
            self.lb_members.insert("end", "%s（%s）" % (m["name"], role))
        for msg in st.get("messages", []):
            self.render_msg(msg, from_poll=False)
        self.txt.see("end")
        self.lbl_room.configure(text="%s（%d 成员）" % (
            self.room["name"], len(self.members) + 1))
        self._show_dir()

    def render_msg(self, msg, from_poll=True):
        if msg["id"] in self.rendered:
            return
        self.rendered.add(msg["id"])
        if self.oldest_seq is None or msg["seq"] < self.oldest_seq:
            self.oldest_seq = msg["seq"]
        t = datetime.datetime.fromtimestamp(msg["ts"] / 1000)
        at = msg.get("mentions") or []
        names = {m["id"]: m["name"] for m in self.members}
        tag = {"human": "human", "system": "system"}.get(
            msg["authorType"], "agent")
        if msg.get("simulated"):
            tag = "sim"
        self.txt.configure(state="normal")
        self.txt.insert("end", "%s  " % t.strftime("%Y-%m-%d %H:%M"), "meta")
        self.txt.insert("end", "%s\n" % msg.get("authorName", "?"), tag)
        self.txt.insert("end", msg.get("text", "") + "\n\n", tag)
        self.txt.configure(state="disabled")

    def _start_poll(self):
        if self.poll_thread and self.poll_thread.is_alive():
            return

        # UI 走 human 接口轮询（仅本机可访问），无需 agent token
        def loop2():
            import time
            while True:
                rid = (self.room or {}).get("id")
                if not rid:
                    time.sleep(1)
                    continue
                try:
                    st = api(self.port, "/api/human/state",
                             params={"room": rid})
                    self.q.put(("state", st))
                except Exception as e:
                    self.q.put(("err", str(e)))
                time.sleep(2.0)

        if not getattr(self, "_poll2_started", False):
            self._poll2_started = True
            threading.Thread(target=loop2, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "state" and self.room and \
                        payload.get("messages"):
                    for m in payload["messages"]:
                        self.render_msg(m)
                    self.txt.see("end")
                    self.members = payload.get("members", self.members)
                elif kind == "err":
                    self.status.configure(text="轮询失败：" + payload)
        except queue.Empty:
            pass
        self.root.after(500, self._pump)

    # ---------- 动作 ----------
    def on_enter(self, event):
        if event.state & 0x0001:  # Shift 按住 → 换行
            return None
        self.send_msg()
        return "break"

    def send_msg(self):
        if not self.room:
            messagebox.showinfo("提示", "先选择或新建一个空间")
            return
        text = self.input.get("1.0", "end").strip()
        if not text:
            return
        self.input.delete("1.0", "end")
        try:
            r = api(self.port, "/api/human/messages", payload={
                "room": self.room["id"], "text": text})
            self.render_msg(r["message"])
            self.txt.see("end")
        except Exception as e:
            messagebox.showerror("发送失败", str(e))
            self.input.insert("1.0", text)

    def new_room(self):
        name = simpledialog.askstring("新建空间", "空间名称：", parent=self.root)
        if not name:
            return
        try:
            r = api(self.port, "/api/human/rooms", payload={"name": name})
            self.refresh_rooms()
            self.status.configure(text="已创建空间：%s" % name)
        except Exception as e:
            messagebox.showerror("创建失败", str(e))

    def map_dir(self):
        if not self.room:
            messagebox.showinfo("提示", "先选择一个空间")
            return
        d = filedialog.askdirectory(
            title="选择「%s」映射的本机目录" % self.room["name"],
            initialdir=self.room.get("dir") or "H:/")
        if not d:
            return
        try:
            api(self.port, "/api/human/rooms/dir", payload={
                "roomId": self.room["id"], "dir": d.replace("/", "\\")})
            self.room["dir"] = d
            self._show_dir()
            self.status.configure(text="已映射目录：%s" % d)
        except Exception as e:
            messagebox.showerror("映射失败", str(e))

    def invite(self):
        if not self.room:
            messagebox.showinfo("提示", "先选择一个空间")
            return
        dlg = InviteDialog(self.root, self.port, self.room)
        dlg.grab_set()

    def voice(self, start=True):
        """微信输入法语音识别：按住开始收音，松开识别上屏。"""
        if start:
            ok = voice_start()
            self.status.configure(
                text="正在收音（微信输入法语音识别）……松开结束"
                if ok else "触发失败：请确认已安装并启用微信输入法 2.1.0+")
        else:
            voice_stop()
            self.status.configure(text="已结束收音，等待识别上屏")

    def start_bridge(self):
        if not self.room:
            messagebox.showinfo("提示", "先选择一个空间")
            return
        messagebox.showinfo(
            "启动 Agent 桥",
            "在命令行运行（Agent 将在映射目录下工作、按群内角色作答）：\n\n"
            "python agentchat_bridge.py --port %d --room %s\n"
            "  --token <配对token> --cmd \"<你的Agent命令>\"" % (
                self.port, self.room["id"]))

    def load_older(self):
        if not self.room or self.oldest_seq is None:
            return
        try:
            st = api(self.port, "/api/human/state", params={
                "room": self.room["id"], "before": self.oldest_seq})
        except Exception as e:
            messagebox.showerror("加载失败", str(e))
            return
        msgs = st.get("messages", [])
        if not msgs:
            self.status.configure(text="已到最早记录")
            return
        end_idx = self.txt.index("end-1c")
        self.txt.configure(state="normal")
        for m in reversed(msgs):
            if m["id"] in self.rendered:
                continue
            self.rendered.add(m["id"])
            self.oldest_seq = min(self.oldest_seq or m["seq"], m["seq"])
            t = datetime.datetime.fromtimestamp(m["ts"] / 1000)
            tag = {"human": "human", "system": "system"}.get(
                m["authorType"], "agent")
            self.txt.insert("1.0", "\n\n", tag)
            self.txt.insert("1.0", m.get("text", ""), tag)
            self.txt.insert("1.0", "%s\n" % m.get("authorName", "?"), tag)
            self.txt.insert("1.0", "%s  " % t.strftime("%Y-%m-%d %H:%M"), "meta")
        self.txt.configure(state="disabled")
        self.status.configure(text="已加载更早 %d 条" % len(msgs))

    def run(self):
        self.root.mainloop()

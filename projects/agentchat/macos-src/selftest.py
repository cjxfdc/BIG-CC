# -*- coding: utf-8 -*-
"""AgentChat 桌面版自检脚本（无人值守安全版）。

做三件事，全部在新建的隔离数据目录 + 随机空闲端口上进行：
  1. 以子进程启动桌面服务（stdout/stderr 进日志文件，不用管道），
     轮询 /api/desktop/ping 直到就绪；
  2. 用 HTTP 接口造一条演示数据（空间、带角色的 Agent、多类消息）；
  3. 用 msedge --headless=new 生成 3 张 1280x800 截图到 test/shots/，
     再跑一遍 test/smoke.py 输出冒烟结果。
结束前用句柄 terminate 掉自己启动的服务进程，脚本自行退出。

用法：
  python desktop/selftest.py [--skip-smoke] [--shots-dir test/shots]

不删除任何文件；隔离目录保留在 desktop/.selftest/run-<时间戳>/。
"""
import argparse
import json
import os
import socket
import subprocess
import tempfile
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def api(port, path, params=None, payload=None, timeout=20):
    url = "http://127.0.0.1:%d%s" % (port, path)
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    session = os.getenv(f"AGENTCHAT_TEST_SESSION_{port}")
    if path.startswith("/api/human/") and session and os.path.isfile(session):
        with open(session, encoding="utf-8") as token:
            req.add_unredirected_header("X-AgentChat-Token", token.read().strip())
    with OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def find_edge():
    cands = [os.getenv("AGENTCHAT_EDGE"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""),
                     r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""),
                     r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def shoot(edge, url, out_png, user_data_dir):
    # CDP injects the isolated session before UI initialization. No URL or argv secrets.
    cmd = [os.getenv("AGENTCHAT_NODE", "node"), os.path.join(ROOT, "test", "audit_ui_web.mjs"),
           "--url", url, "--screenshot", os.path.basename(out_png), "--shots", os.path.dirname(out_png),
           "--udd", user_data_dir]
    r = subprocess.run(cmd, capture_output=True, timeout=90, env={**os.environ, "AGENTCHAT_EDGE": edge})
    ok = r.returncode == 0 and os.path.isfile(out_png) and os.path.getsize(out_png) > 5000
    print("  [截图] %s %s (%d bytes)" % (os.path.basename(out_png),
                                         "OK" if ok else "FAIL",
                                         os.path.getsize(out_png) if os.path.isfile(out_png) else 0))
    if not ok:
        print("    stderr:", (r.stderr or b"").decode("utf-8", "replace")[-300:])
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-smoke", action="store_true")
    ap.add_argument("--shots-dir", default=os.path.join(ROOT, "test", "shots"))
    a = ap.parse_args()

    ts = time.strftime("%Y%m%d-%H%M%S")
    parent = os.path.join(HERE, ".selftest")
    os.makedirs(parent, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix="run-" + ts + "-", dir=parent)
    data_dir = os.path.join(run_dir, "db")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(a.shots_dir, exist_ok=True)

    port = free_port()
    os.environ[f"AGENTCHAT_TEST_SESSION_{port}"] = os.path.join(data_dir, "session.token")
    log_path = os.path.join(run_dir, "server.log")
    logf = open(log_path, "w", encoding="utf-8")
    p = subprocess.Popen([PY, "-u", os.path.join(HERE, "agentchat_main.py"),
                          "--server-only", "--data-dir", data_dir,
                          "--legacy-dir", os.path.join(run_dir, "no-legacy"),
                          "--port", str(port)],
                         stdout=logf, stderr=subprocess.STDOUT)
    print("隔离目录:", run_dir)
    print("服务进程 PID:", p.pid, "端口:", port)
    try:
        # 1. 等服务就绪
        ready = False
        for _ in range(60):
            if p.poll() is not None:
                break
            try:
                api(port, "/api/desktop/ping", timeout=1.5)
                ready = True
                break
            except Exception:
                time.sleep(0.5)
        if not ready:
            print("[FAIL] 服务未能就绪，日志尾部：")
            logf.flush()
            with open(log_path, encoding="utf-8") as f:
                print("".join(f.readlines()[-15:]))
            sys.exit(1)
        print("[OK] 服务就绪")

        # 2. 造演示数据
        room = api(port, "/api/human/rooms", payload={
            "name": "演示 · 投资复核", "topic": "多 Agent 交叉核对，人来拍板",
            "dir": run_dir})["room"]
        rid = room["id"]
        roles = [("核对员", "核对数字与出处"), ("主笔", "汇总撰写结论"), ("挑刺者", "专挑论证漏洞")]
        tok = {}
        for name, role in roles:
            r = api(port, "/api/human/invite", payload={"roomId": rid, "name": name, "role": role})
            tok[name] = r["token"]
        api(port, "/api/human/messages", payload={
            "room": rid,
            "text": "各位，签报初稿在目录里，@核对员 先核一遍数字，@主笔 准备结论段。"})
        api(port, "/api/messages", payload={
            "token": tok["核对员"], "room": rid,
            "text": "核对数字出处：对价 5.8 亿、评估值 6.42 亿，差额 0.62 亿，溢价率 9.66%，与附件 P17 一致。"})
        api(port, "/api/messages", payload={
            "token": tok["挑刺者"], "room": rid,
            "text": "补充一个点：P39 附注列了一笔 1.2 亿对外担保，初稿说“无对外担保”，建议删掉这个表述。"})
        api(port, "/api/human/messages", payload={
            "room": rid,
            "text": "@主笔 按上面两条改，改完在群里说一声。"})
        api(port, "/api/messages", payload={
            "token": tok["主笔"], "room": rid,
            "text": "收到，两处都改：溢价率 9.66% 已更正，担保事项补进了风险提示段。"})
        # 模拟主笔回复（虚线气泡）
        api(port, "/api/human/messages", payload={
            "room": rid, "text": "（模拟）结论段草稿已放到目录 drafts/结论.md，请过目。",
            "as": [m for m in api(port, "/api/human/state", params={"room": rid})["members"]
                   if m["name"] == "主笔"][0]["id"]})
        print("[OK] 演示数据已写入（空间+3 Agent+6 条消息）")

        # 2.5 P0 回归断言：界面默认身份 as="human" 必须被接受并按人类落库
        r = api(port, "/api/human/messages", payload={
            "room": rid, "text": "（as=human 回归）以界面默认身份发送。", "as": "human"})
        m = r["message"]
        assert r.get("message") and m["authorType"] == "human" \
            and m["authorName"] == "我" and not m.get("simulated"), \
            "as=human 应按人类身份落库: %r" % m
        st = api(port, "/api/human/state", params={"room": rid})
        back = [x for x in st["messages"] if x["id"] == m["id"]]
        assert back and back[0]["authorType"] == "human" \
            and not back[0].get("simulated"), "as=human 消息未正确落库"
        print("[OK] as=\"human\" 以人类身份发送并落库")

        # 3. 截图
        edge = find_edge()
        shots = []
        if edge:
            base = "http://127.0.0.1:%d/?nosse=1" % port
            plan = [("01-main.png", base),
                    ("02-invite-role.png", base + "&demo=invite"),
                    ("03-new-space.png", base + "&demo=newroom")]
            for fn, url in plan:
                out = os.path.abspath(os.path.join(a.shots_dir, fn))
                with tempfile.TemporaryDirectory(prefix="edge-", dir=run_dir) as udd:
                    shots.append((out, shoot(edge, url, out, udd)))
        else:
            print("[WARN] 未找到 msedge.exe，跳过截图")

        # 4. 冒烟
        smoke_rc = None
        if not a.skip_smoke:
            r = subprocess.run([PY, os.path.join(ROOT, "test", "smoke.py"),
                                "--url", "http://127.0.0.1:%d" % port],
                               capture_output=True, encoding="utf-8",
                               errors="replace", timeout=180)
            smoke_rc = r.returncode
            print("---- test/smoke.py (rc=%s) ----" % r.returncode)
            print((r.stdout or "") + (r.stderr or ""))
        else:
            print("[SKIP] smoke")

        ok_shots = all(s[1] for s in shots) if shots else False
        print("SELfTEST SUMMARY shots_ok=%s smoke_rc=%s" % (ok_shots, smoke_rc))
        sys.exit(0 if (ok_shots and smoke_rc in (0, None)) else 1)
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        logf.close()
        print("[OK] 自检服务已退出")


if __name__ == "__main__":
    main()

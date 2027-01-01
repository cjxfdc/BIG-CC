# -*- coding: utf-8 -*-
"""Isolated smoke & functional verification for built macOS AgentChat.app binary."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def api(opener, base, path, token, payload=None):
    headers = {"X-AgentChat-Token": token}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with opener.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python macos_smoke_test.py <path/to/AgentChat.app/Contents/MacOS/AgentChat>")
    exe = Path(sys.argv[1]).resolve()
    assert exe.is_file(), f"Missing binary: {exe}"

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix="ac-macos-smoke-") as td:
        root = Path(td)
        data_dir = root / "app-data"
        proj_dir = root / "sample-project"
        proj_dir.mkdir()
        guard_dir = root / "mobile-guard"
        port = free_port()
        mob_port = free_port()

        env = dict(os.environ)
        env["AGENTCHAT_MOBILE_GUARD_DIR"] = str(guard_dir)
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"

        proc = subprocess.Popen(
            [str(exe), "--server-only", "--data-dir", str(data_dir), "--port", str(port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            token_file = data_dir / "session.token"
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out = proc.stdout.read().decode("utf-8", "replace")
                    raise RuntimeError(f"AgentChat exited early ({proc.returncode}):\n{out}")
                if token_file.is_file():
                    break
                time.sleep(0.2)
            assert token_file.is_file(), "session.token not created in time"
            token = token_file.read_text("ascii").strip()
            base = f"http://127.0.0.1:{port}"

            # 1. Verify UI HTML serves cleanly & ping works
            # session.token can precede the first HTTP response on a cold, mounted image.
            ready_by = time.monotonic() + 30
            while True:
                try:
                    with opener.open(base + "/api/desktop/ping", timeout=5) as r:
                        assert r.status == 200
                    break
                except urllib.error.HTTPError:
                    raise
                except (urllib.error.URLError, TimeoutError, ConnectionError):
                    if proc.poll() is not None or time.monotonic() >= ready_by:
                        raise
                    time.sleep(0.25)
            with opener.open(base + "/", timeout=5) as r:
                html = r.read().decode("utf-8")
                assert "AgentChat" in html
            print("PASS [1] macOS app HTTP server & UI boot OK")

            # 2. Verify room creation + workspace output-isolation rule (中间文件和成果)
            st, created = api(opener, base, "/api/human/rooms", token, {
                "name": "Mac 冒烟验证空间",
                "mode": "deliverable",
                "dir": str(proj_dir),
            })
            assert st == 200 and created.get("room"), created
            rid = created["room"]["id"]
            inter_dir = proj_dir / "中间文件和成果" / "中间文件"
            out_dir = proj_dir / "中间文件和成果" / "成果"
            assert inter_dir.is_dir() and out_dir.is_dir(), "Output isolation directories missing"
            (out_dir / "Mac测试报告.txt").write_text("macOS 原生版验证 2650 元", encoding="utf-8")
            print("PASS [2] Room creation & 中间文件和成果 isolation folders OK")

            # 3. Verify deliverables folder discovery (/api/human/artifacts/outputs)
            st, outs = api(opener, base, f"/api/human/artifacts/outputs?room={rid}", token)
            assert st == 200 and outs["found"] == 1 and outs["files"][0]["displayPath"] == "Mac测试报告.txt", outs
            print("PASS [3] Deliverables folder discovery OK")

            # Verify the packaged UI and real project/estimate endpoints on each native target.
            import re
            version_file = Path(__file__).with_name("version_info.txt")
            version = re.search(r"StringStruct\('ProductVersion', '([^']+)'\)",
                                version_file.read_text("utf8")).group(1)
            _, identity = api(opener, base, "/api/human/update/status", token, {})
            assert identity["runningVersion"] == version, identity.get("runningVersion")
            assert "/ui/project-review.js" in html
            with opener.open(base + "/ui/project-review.js", timeout=8) as asset:
                assert b"dispatch/compare-plans" in asset.read()
            _, plan = api(opener, base, "/api/human/dispatch/compare-plans", token,
                          {"roomId": rid, "text": "请核实总投资并最终验收", "historyMode": "compact"})
            assert plan["recommendFullHistory"] and len(plan["plans"]) == 3 and not plan["autoDispatched"]
            _, usage = api(opener, base, f"/api/human/project/usage?room={rid}", token)
            assert usage["calls"] == usage["jobCount"] == 0
            _, pending = api(opener, base, f"/api/human/project/inbox?room={rid}", token)
            assert pending["roomId"] == rid and pending["totalPending"] == 0
            print("PASS [project] version, dashboard, usage and zero-dispatch preview", version)

            # 4. Verify per-room Fernet credential protection (non-DPAPI path on macOS)
            st, inv = api(opener, base, "/api/human/invite", token, {
                "roomId": rid,
                "name": "测试员",
                "listenMode": "long_poll",
            })
            assert st == 200 and inv.get("token")
            if sys.platform != "win32":
                assert (data_dir / "agentchat.room-key").is_file(), "macOS Fernet room-key missing"
            print("PASS [4] Credential sealing OK")

            # 5. Verify remote mobile control gateway consent, health and explicit auto-start settings
            st, mob_state = api(opener, base, "/api/human/mobile", token)
            assert st == 200 and mob_state.get("autoStart") is False and mob_state.get("enabled") is False
            st, en = api(opener, base, "/api/human/mobile/enable", token, {
                "origin": "https://mac-smoke.tail.ts.net",
                "port": mob_port,
                "channel": "tailscale",
            })
            assert st == 200 and en.get("enabled") is True and en.get("autoStart") is False
            for allowed in (True, False):
                st, pref = api(opener, base, "/api/human/mobile/auto-start", token, {"enabled": allowed})
                assert st == 200 and pref.get("autoStart") is allowed
            req = urllib.request.Request(f"http://127.0.0.1:{mob_port}/api/mobile/v1/health",
                                         headers={"Host":"mac-smoke.tail.ts.net", "Origin":"https://mac-smoke.tail.ts.net"})
            with opener.open(req, timeout=5) as r:
                health = json.loads(r.read().decode("utf-8"))
                assert r.status == 200 and health.get("ok") is True, health
            print("PASS [5] Remote mobile control gateway & health probe OK")

            # 6. Verify KeepAlive (caffeinate on macOS) enable & clean disable
            st, ka1 = api(opener, base, "/api/human/mobile/keepalive", token, {"enabled": True, "hours": 1})
            ka1_obj = ka1.get("keepAlive") if isinstance(ka1.get("keepAlive"), dict) else ka1
            assert st == 200 and ka1_obj.get("enabled") is True, ka1
            st, ka0 = api(opener, base, "/api/human/mobile/keepalive", token, {"enabled": False})
            ka0_obj = ka0.get("keepAlive") if isinstance(ka0.get("keepAlive"), dict) else ka0
            assert st == 200 and ka0_obj.get("enabled") is False, ka0
            print("PASS [6] Keepalive toggle OK")

            # 7. Verify SingleInstance lock prevents duplicate instance on same data_dir
            dup = subprocess.run(
                [str(exe), "--server-only", "--data-dir", str(data_dir), "--port", str(free_port())],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
            )
            assert dup.returncode == 2, f"Expected exit code 2 for duplicate instance, got {dup.returncode}"
            print("PASS [7] macOS flock SingleInstance lock OK")

            print("ALL MACOS SMOKE & FUNCTIONAL TESTS PASSED!")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    main()

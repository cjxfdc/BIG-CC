# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for native macOS AgentChat.app (Cocoa WKWebView)."""
from PyInstaller.utils.hooks import collect_all
import os
import re

version_file = os.environ.get("AGENTCHAT_BUILD_VERSION_FILE", "version_info.txt")
app_ver = "3.6.0.0"
if os.path.isfile(version_file):
    try:
        m = re.search(r"StringStruct\('ProductVersion',\s*'([^']+)'\)", open(version_file, encoding="utf-8").read())
        if m:
            app_ver = m.group(1)
    except OSError:
        pass

icon_file = os.environ.get("AGENTCHAT_MACOS_ICON", "")
if not icon_file or not os.path.isfile(icon_file):
    cand = os.path.abspath("agentchat.icns")
    icon_file = cand if os.path.isfile(cand) else None

datas = [("ui", "ui"), (version_file, ".")]
binaries = []
hiddenimports = [
    "agentchat_adjudication", "agentchat_amount_context", "agentchat_artifacts", "agentchat_auth", "agentchat_security", "agentchat_board_index", "agentchat_bridge", "agentchat_collaboration",
    "agentchat_comparison", "agentchat_compose", "agentchat_config", "agentchat_core", "agentchat_db",
    "agentchat_delivery", "agentchat_dispatch", "agentchat_events", "agentchat_evidence_review", "agentchat_files",
    "agentchat_gate_migration", "agentchat_integrations", "agentchat_lead_patrol", "agentchat_log", "agentchat_matrix", "agentchat_memory", "agentchat_meter",
    "agentchat_mobile", "agentchat_mobile_ext", "agentchat_mobile_http", "agentchat_mobile_review", "agentchat_office_evidence", "agentchat_onboarding", "agentchat_outputs", "agentchat_planner", "agentchat_project_review", "agentchat_suggestions", "agentchat_review360", "agentchat_word360", "agentchat_inspections", "agentchat_provider", "agentchat_recovery", "agentchat_remediation",
    "agentchat_refresh", "agentchat_resilience", "agentchat_review_sheet", "agentchat_review_trials",
    "agentchat_routes_agent", "agentchat_routes_human", "agentchat_runner", "agentchat_scheduler", "agentchat_state",
    "agentchat_store", "agentchat_tasks", "agentchat_templates", "agentchat_trial_series", "agentchat_ui", "agentchat_update_install",
    "agentchat_update_trust", "agentchat_updates", "agentchat_verification", "agentchat_voice",
    "agentchat_winjob", "agentchat_winpush", "agentchat_workbench",
    "qrcode", "qrcode.image.svg",
    "cryptography", "cryptography.fernet", "cryptography.exceptions",
    "cryptography.hazmat.primitives.asymmetric.ed25519",
    "objc", "Foundation", "AppKit", "WebKit", "Cocoa", "PyObjCTools", "UniformTypeIdentifiers",
]

tmp_ret = collect_all("webview")
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]

a = Analysis(
    ["agentchat_main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["clr", "clr_loader", "pythonnet", "win32com"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AgentChat",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AgentChat",
)
app = BUNDLE(
    coll,
    name="AgentChat.app",
    icon=icon_file,
    bundle_identifier="com.cc.agentchat.desktop",
    version=app_ver,
    info_plist={
        "CFBundleName": "AgentChat",
        "CFBundleDisplayName": "AgentChat",
        "CFBundleShortVersionString": app_ver,
        "CFBundleVersion": app_ver,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        "NSPrincipalClass": "NSApplication",
        "NSLocalNetworkUsageDescription": "AgentChat 需要访问本机回环端口与 Tailscale 私有网络以提供多 Agent 协作与手机远程控制。",
    },
)

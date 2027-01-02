# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all
import os

version_file = os.environ.get('AGENTCHAT_BUILD_VERSION_FILE', 'version_info.txt')
datas = [('ui', 'ui'), (version_file, '.')]
test_marker = os.environ.get('AGENTCHAT_TEST_BUILD_MARKER')
if test_marker:
    datas.append((test_marker, '.'))
binaries = []
hiddenimports = [
    'agentchat_adjudication', 'agentchat_amount_context', 'agentchat_artifacts', 'agentchat_auth', 'agentchat_security', 'agentchat_board_index', 'agentchat_bridge', 'agentchat_collaboration',
    'agentchat_comparison', 'agentchat_compose', 'agentchat_config', 'agentchat_core', 'agentchat_db',
    'agentchat_delivery', 'agentchat_dispatch', 'agentchat_events', 'agentchat_evidence_review', 'agentchat_files',
    'agentchat_gate_migration', 'agentchat_integrations', 'agentchat_lead_patrol', 'agentchat_log', 'agentchat_matrix', 'agentchat_memory', 'agentchat_meter',
    'agentchat_mobile', 'agentchat_mobile_ext', 'agentchat_mobile_http', 'agentchat_mobile_review', 'agentchat_office_evidence', 'agentchat_onboarding', 'agentchat_outputs', 'agentchat_planner', 'agentchat_project_review', 'agentchat_suggestions', 'agentchat_review360', 'agentchat_word360', 'agentchat_inspections', 'agentchat_provider', 'agentchat_recovery', 'agentchat_remediation',
    'agentchat_refresh', 'agentchat_resilience', 'agentchat_review_sheet', 'agentchat_review_trials',
    'agentchat_routes_agent', 'agentchat_routes_human', 'agentchat_runner', 'agentchat_scheduler', 'agentchat_state',
    'agentchat_store', 'agentchat_tasks', 'agentchat_templates', 'agentchat_tray', 'agentchat_trial_series', 'agentchat_ui', 'agentchat_update_install',
    'agentchat_update_trust', 'agentchat_updates', 'agentchat_verification', 'agentchat_voice',
    'agentchat_winjob', 'agentchat_winpush', 'agentchat_workbench',
    'qrcode', 'qrcode.image.svg',
    'cryptography', 'cryptography.fernet', 'cryptography.exceptions',
    'cryptography.hazmat.primitives.asymmetric.ed25519',
]
tmp_ret = collect_all('webview')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('clr_loader')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pythonnet')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['agentchat_main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AgentChat',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=version_file,
    icon=['../assets/agentchat.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='AgentChat',
)

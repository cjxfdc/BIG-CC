let desktopUpdateRequest = false;
let desktopUpdateQueued = null;
let desktopUpdateTimer = null;

function _fmtUpdateMB(bytes) {
  return (Number(bytes || 0) / (1024 * 1024)).toFixed(1) + ' MB';
}

function _scheduleDesktopUpdatePoll(fast) {
  if (desktopUpdateTimer) clearTimeout(desktopUpdateTimer);
  desktopUpdateTimer = setTimeout(() => {
    if (!document.hidden) desktopUpdateAction('status');
    else _scheduleDesktopUpdatePoll(false);
  }, fast ? 600 : 3000);
}

async function desktopUpdateAction(action, value) {
  if (desktopUpdateRequest) {
    if (action !== 'status') desktopUpdateQueued = { action, value };
    return;
  }
  desktopUpdateRequest = true;
  let fastPoll = false;
  try {
    const info = await api('/api/human/update/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(action === 'preference' ? { automatic: value } : {}),
    });
    const running = info.runningVersion || info.installed;
    const chanLabel = info.channel === 'stable' ? '稳定通道' : (info.channel || info.environment || '稳定通道');
    const diskNote = info.versionMismatch && info.installDirVersion
      ? `（磁盘目录已为 ${info.installDirVersion}，待重启切换）` : '';
    $('#desktopUpdateVersion').textContent = `AgentChat Desktop ${running} · ${chanLabel}${diskNote}`;
    const option = $('#desktopUpdateAuto');
    option.checked = info.automatic;
    option.disabled = !info.signedInstallAvailable || info.exitStatus === 'draining';
    $('#desktopUpdateAutoNote').textContent = info.signedInstallAvailable
      ? '勾选后发现新版会自动下载；也可以直接点击「立即下载并重启安装」，弹出安装进度窗后自动重启。'
      : '此安装支持更新提醒及官方发布页。';
    $('#desktopUpdateCheck').disabled = info.checking || info.exitStatus === 'draining' || info.stage === 'installing';
    const digestHint = info.exeSha256 ? ` · 摘要 ${info.exeSha256.slice(0, 12)}` : '';
    $('#desktopUpdateRecovery').textContent = (info.recoveryFolder ? '恢复入口目录　' + info.recoveryFolder : '') + digestHint;

    const pct = Number(info.downloadPercent || 0);
    const downloading = info.stage === 'downloading';
    const installing = info.stage === 'installing' || info.exitStatus === 'draining';
    fastPoll = Boolean(info.checking || downloading || installing);

    const switchWarn = (info.lastSwitchState && ['timeout', 'failed', 'deferred', 'rolled_back', 'pending_restart'].includes(info.lastSwitchState) && info.lastSwitchReason)
      ? `（${info.lastSwitchReason}）` : '';
    const label = installing ? '正在安全退出并启动安装进度窗，完成后将自动打开新版…'
      : downloading ? `正在下载 ${info.availableVersion || '新版本'}（${_fmtUpdateMB(info.downloadBytes)} / ${_fmtUpdateMB(info.downloadTotal)}，${pct}%）`
      : info.checking ? '正在检查更新…'
      : info.stage === 'error' || info.status === 'error' ? '检查更新失败'
      : info.exitStatus === 'deferred' ? '仍有在途任务，安装已推迟（任务结束后可再次点击安装）'
      : info.pendingSwitch ? `待切换更新${switchWarn}`
      : info.prepared ? `${info.availableVersion} 已下载并校验通过，可立即重启安装`
      : info.availableVersion ? '可更新到 ' + info.availableVersion
      : info.status === 'current' ? '当前已是最新版本'
      : info.status === 'unverified' ? '稳定版签名不可验证'
      : '等待检查更新';
    $('#desktopUpdateStatus').textContent = label + (info.reason ? '。' + info.reason : '') + (!info.pendingSwitch ? switchWarn : '');

    const nowBtn = $('#desktopUpdateNow');
    if (nowBtn) {
      const canInstallNow = Boolean(info.signedInstallAvailable && info.availableVersion && info.verified);
      nowBtn.hidden = !canInstallNow;
      nowBtn.disabled = Boolean(info.checking || downloading || installing);
      nowBtn.textContent = installing ? '正在重启安装…'
        : downloading ? `下载中 ${pct}%…`
        : info.prepared ? `立即重启并安装 ${info.availableVersion}`
        : `立即下载并重启安装 ${info.availableVersion || ''}`.trim();
    }

    const pWrap = $('#desktopUpdateProgressWrap');
    if (pWrap) {
      const showProg = Boolean(downloading || installing || (info.prepared && info.installNowPending));
      pWrap.hidden = !showProg;
      if (showProg) {
        const barPct = installing ? 100 : pct;
        if ($('#desktopUpdateProgressPct')) $('#desktopUpdateProgressPct').textContent = barPct + '%';
        if ($('#desktopUpdateProgressBar')) $('#desktopUpdateProgressBar').style.width = barPct + '%';
        if ($('#desktopUpdateProgressText')) {
          $('#desktopUpdateProgressText').textContent = installing
            ? '正在退出当前进程并弹出安装进度窗，请稍候（完成后自动重新打开）…'
            : `正在下载 ${info.availableVersion || ''}：${_fmtUpdateMB(info.downloadBytes)} / ${_fmtUpdateMB(info.downloadTotal)}`;
        }
      }
    }

    $('#desktopUpdateBannerText').textContent = info.availableVersion ? 'AgentChat ' + label : '';
    $('#desktopUpdateBanner').style.display = info.availableVersion ? 'block' : 'none';
  } catch (error) {
    if (action !== 'status') toast(error.message);
    $('#desktopUpdateAuto').disabled = true;
  } finally {
    desktopUpdateRequest = false;
    const next = desktopUpdateQueued;
    desktopUpdateQueued = null;
    if (next) {
      desktopUpdateAction(next.action, next.value);
    } else {
      _scheduleDesktopUpdatePoll(fastPoll);
    }
  }
}

function openDesktopUpdates(check = false) {
  openSettingsModal(4);
  if (check) setTimeout(() => desktopUpdateAction('check'), 300);
}

_scheduleDesktopUpdatePoll(false);

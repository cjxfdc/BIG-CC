let desktopUpdateRequest = false;

async function desktopUpdateAction(action, value) {
  if (desktopUpdateRequest) return;
  desktopUpdateRequest = true;
  try {
    const info = await api('/api/human/update/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(action === 'preference' ? { automatic: value } : {}),
    });
    $('#desktopUpdateVersion').textContent = 'AgentChat Desktop ' + info.installed;
    const option = $('#desktopUpdateAuto');
    option.checked = info.automatic;
    option.disabled = !info.signedInstallAvailable || info.exitStatus === 'draining';
    $('#desktopUpdateAutoNote').textContent = info.signedInstallAvailable
      ? '任务收尾并真正退出后安装，收进托盘时继续工作。'
      : '此安装支持更新提醒及官方发布页。';
    $('#desktopUpdateCheck').disabled = info.checking;
    $('#desktopUpdateRecovery').textContent = info.recoveryFolder ? '恢复入口目录　' + info.recoveryFolder : '';
    const label = info.checking ? '正在检查或下载'
      : info.exitStatus === 'draining' ? '正在等待任务收尾'
      : info.exitStatus === 'deferred' ? '仍有在途任务，安装已推迟'
      : info.prepared ? info.availableVersion + ' 已下载，退出后安装'
      : info.availableVersion ? '可更新到 ' + info.availableVersion
      : info.status === 'current' ? '当前通道暂无更新'
      : info.status === 'unverified' ? '稳定版签名不可验证'
      : '等待检查更新';
    $('#desktopUpdateStatus').textContent = label + (info.reason ? '。' + info.reason : '');
    $('#desktopUpdateBannerText').textContent = info.availableVersion ? 'AgentChat ' + label : '';
    $('#desktopUpdateBanner').style.display = info.availableVersion ? 'block' : 'none';
  } catch (error) {
    if (action !== 'status') toast(error.message);
    $('#desktopUpdateAuto').disabled = true;
  } finally {
    desktopUpdateRequest = false;
  }
}

function openDesktopUpdates(check = false) {
  openSettingsModal(4);
  if (check) setTimeout(() => desktopUpdateAction('check'), 300);
}

setInterval(() => {
  if (!document.hidden) desktopUpdateAction('status');
}, 3000);

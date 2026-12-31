function switchRoom(id) {
  closeSideDrawer();
  const prevRoom = currentRoom;
  if (id !== prevRoom) toggleTeamPanel(false);
  if (window.workbenchHistory && window.workbenchHistory.room !== id) clearWorkbenchHistory(false);
  if (prevRoom) _saveCurrentRoomDraft(prevRoom);
  currentRoom = id;
  roomReqGen += 1;
  const reqGen = roomReqGen;
  if (typeof follow !== 'undefined') Object.assign(follow, { room: '', held: false, forcing: false, seen: 0 });
  _applyRoomDraft(id);
  renderOnceEvidence();
  es && es.close(); es = null;
  oldestSeq = null; lastSpokenSeq = 0;
  lastFeedKey = ''; lastRenderedRoom = ''; lastLiveProgKey = ''; humanAlertInitialized = false;
  try { window.getSelection()?.removeAllRanges(); } catch (_) {}
  if ($('#feedInner')) $('#feedInner').innerHTML = '';
  if ($('#liveProgressBox')) $('#liveProgressBox').innerHTML = '';
  dismissMeAlert();
  dismissDoneBar();
  window.publishDesktopFocus?.({ roomId: id, view: 'chat' });
  return refresh().then(() => {
    if (reqGen !== roomReqGen || currentRoom !== id) return;
    loadPushList();
    connectSSE();
  });
}

/* ---------- 加载更早（保留阅读位置 + 空间代次防串空间） ---------- */
async function loadEarlier() {
  if (!currentRoom || !oldestSeq) return;
  const reqRoom = currentRoom;
  const reqGen = roomReqGen;
  const feed = $('#feed');
  const oldTop = feed.scrollTop, oldH = feed.scrollHeight;
  const data = await api('/api/human/state?room=' + encodeURIComponent(reqRoom) + '&before=' + oldestSeq);
  if (reqGen !== roomReqGen || reqRoom !== currentRoom) return;
  if (data.messages && data.messages.length) {
    const seen = new Set(state.messages.map((m) => m.id));
    const older = data.messages.filter((m) => !seen.has(m.id));
    follow.held=true;
    state.messages = older.concat(state.messages);
    oldestSeq = state.messages[0].seq;
    render();
    feed.scrollTop = feed.scrollHeight - oldH + oldTop;
    if (!data.messages.some((m) => !seen.has(m.id))) toast('没有更早的消息了');
  } else toast('没有更早的消息了');
  $('#loadEarlier').style.display = (state.messages[0].seq > 1) ? 'block' : 'none';
}

/* ---------- 发送（按空间隔离失败草稿与引用重试） ---------- */
let isSending = false;
let lastSentKey = '';
let lastSentAt = 0;
async function send(routeStamp) {
  if (isSending) return;
  const input = $('#input');
  const sentRoom = currentRoom;
  if (uploadingTo(sentRoom, 'chat')) { toast('附件仍在上传，请稍候发送'); return; }
  const rawText = input.value.trim();
  const attCopy = pendingAttachments.chat.slice();
  const attLines = _formatAttachLines(attCopy);
  const text = [rawText, attLines].filter(Boolean).join('\n');
  if (!text || !sentRoom) return;
  const asVal = $('#as').value;
  const options = taskOptions.get(sentRoom);
  const selected = evidenceByRoom.get(sentRoom);
  if (selected && asVal && asVal!=='human') { toast('请以本人发送或移除本次依据'); return; }
  const handoffVersion = window.wtDesktop?.bound.get(sentRoom) || '';
  if (handoffVersion && asVal && asVal!=='human') { toast('接力稿仅供本人发送');return; }
  const now = Date.now();
  const dedupKey = `${sentRoom}|${asVal}|${text}`;
  if (dedupKey === lastSentKey && (now - lastSentAt) < 2000) return;
  isSending = true;
  lastSentKey = dedupKey;
  lastSentAt = now;
  const replySnap = replyToMsg ? { ...replyToMsg } : null;
  const curReplyId = replySnap ? replySnap.id : '';
  const prevPending = pendingSendByRoom[sentRoom] || null;
  const canReuse = !!(
    prevPending
    && prevPending.room === sentRoom
    && prevPending.as === asVal
    && prevPending.text === text
    && (prevPending.handoffVersion || '') === handoffVersion
    && (prevPending.replyTo || '') === curReplyId
  );
  const reqId = canReuse
    ? prevPending.clientRequestId
    : ('req_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8));
  const body = { room: sentRoom, text, as: asVal, clientRequestId: reqId };
  if (options || selected) body.preferences = {
    ...options,
    ...(selected ? {evidenceRefs:selected.refs} : {}),
    ...(selected?.compact ? {historyMode:'focus'} : {})
  };
  if(handoffVersion)body.handoffVersion=handoffVersion;
  if(!attCopy.length&&!curReplyId&&(!asVal||asVal==='human')&&window.wtDesktop) {
    const leadMem = typeof chatLead === 'function' ? chatLead(state.members || []) : null;
    if(/[@＠]/.test(rawText) || state.providerHolds?.length || (leadMem && leadMem.listenMode === 'unconfirmed'))body.checkMentions=true;
    const checked = wtDesktop.kit.takeCheckedRoute?.(sentRoom,rawText);
    if(typeof routeStamp==='string'&&routeStamp){body.routeStamp=routeStamp;body.checkMentions=true;}
    else if(checked&&!canReuse){body.routeStamp=checked;body.checkMentions=true;}
    else if(canReuse&&prevPending.routeStamp){body.routeStamp=prevPending.routeStamp;body.checkMentions=true;}
  }
  if (curReplyId) { body.replyTo = curReplyId; }
  pendingSendByRoom[sentRoom] = {
    clientRequestId: reqId,
    room: sentRoom,
    as: asVal,
    handoffVersion,
    routeStamp:body.routeStamp,
    text,
    rawText,
    replyTo: curReplyId,
    replySnap,
    attachments: attCopy.slice(),
  };
  // Detach one-off settings with this submission. A new draft, even in
  // the same room, must not silently inherit the previous task's material.
  evidenceByRoom.delete(sentRoom);
  taskOptions.delete(sentRoom);
  updateFollow();
  input.value = '';
  pendingAttachments.chat.length = 0;
  renderAttachBar('chat');
  autoGrow(input);
  if (replyToMsg) clearReply();
  delete roomDraftByRoom[sentRoom];
  try {
    await api('/api/human/messages', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    delete pendingSendByRoom[sentRoom];
    if(handoffVersion && window.wtDesktop?.bound.get(sentRoom)===handoffVersion) {
      wtDesktop.bound.delete(sentRoom);
      wtDesktop.update();
    }
    if (currentRoom === sentRoom) {
      try { await refresh(); } catch (_) { toast("已发送，暂未刷新。请勿重复提交。"); }
      const feed = $('#feed');
      if (feed && !follow.held && !window.workbenchHistory) feed.scrollTop = feed.scrollHeight;
    }
  } catch (e) {
    if (currentRoom === sentRoom) _saveCurrentRoomDraft(sentRoom);
    const newer = roomDraftByRoom[sentRoom];
    const occupied = !!(newer?.rawText || newer?.attachments?.length || newer?.replySnap ||
      evidenceByRoom.has(sentRoom) || taskOptions.has(sentRoom));
    const draft = {rawText, attachments:attCopy.slice(), replySnap, selected, options};
    if (occupied && window.wtDesktop) {
      wtDesktop.keep(sentRoom, draft, pendingSendByRoom[sentRoom], handoffVersion);
    } else {
      roomDraftByRoom[sentRoom] = draft;
      if (selected) evidenceByRoom.set(sentRoom,selected);
      if (options) taskOptions.set(sentRoom,options);
      if (currentRoom === sentRoom) {
        _applyRoomDraft(sentRoom);
        updateFollow();
      }
    }
    lastSentAt = 0;
    if(!occupied && e.code==='review_mentions' && currentRoom===sentRoom && input.value.trim()===rawText && !window.wtDesktop?.kit.isOpen()){
      delete pendingSendByRoom[sentRoom];
      queueMicrotask(()=>{if(currentRoom===sentRoom&&input.value.trim()===rawText)wtDesktop.kit.review();});
    }else toast(occupied?'未收到确认，原稿已单独保留。新草稿不变。':'发送失败：' + e.message);
  } finally {
    isSending = false;
  }
}

function autoGrow(el) {
  if (el.id==='input') window.wtDesktop?.updateBroadcast?.();
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight, 220) + 'px';
}

/* ---------- 语音输入：微信输入法语音识别（按住 Ctrl+Win 说话，松开上屏） ---------- */
let recording = false;
async function voiceStart() {
  if (recording) return;
  const a = await hostApi();
  if (!a || !a.voice_start) { toast('语音输入不可用：需在桌面版窗口中运行，并安装微信输入法 Windows 2.1.0+'); return; }
  const ok = await a.voice_start();
  if (!ok) { toast('语音触发失败：请确认已安装并启用微信输入法'); return; }
  recording = true;
  $('#voiceBtn').classList.add('recording');
  $('#voiceBtn').innerHTML = `${ico('mic')}正在听…`;
}
async function voiceStop() {
  if (!recording) return;
  recording = false;
  $('#voiceBtn').classList.remove('recording');
  $('#voiceBtn').innerHTML = `${ico('mic')}语音`;
  const a = await hostApi();
  if (a && a.voice_stop) await a.voice_stop();
}
(function bindVoice() {
  const btn = $('#voiceBtn');
  btn.addEventListener('pointerdown', (e) => { e.preventDefault(); voiceStart(); });
  btn.addEventListener('pointerup', () => voiceStop());
  btn.addEventListener('pointerleave', () => voiceStop());
  btn.addEventListener('pointercancel', () => voiceStop());
  document.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.altKey && (e.key === 'h' || e.key === 'H')) { e.preventDefault(); if (!recording) voiceStart(); }
  });
  document.addEventListener('keyup', (e) => {
    if (e.ctrlKey && e.altKey && (e.key === 'h' || e.key === 'H')) { e.preventDefault(); voiceStop(); }
  });
})();

/* ---------- 新建空间 ---------- */
function openNewRoom() {
  rememberModalFocus();
  $('#newName').value = '';
  $('#newTopic').value = '';
  $('#newDir').value = '';
  $('#newTeamEdit').checked = false;
  $('#newGroup').value = '';
  if ($('#newMobilePrivate')) $('#newMobilePrivate').checked = false;
  fillModeSelect('newMode', '');
  setCustomMode('new', { name: '', instructions: '' });
  $('#newModeSave').checked = false;
  $('#newMask').classList.add('show');
  setTimeout(() => { if ($('#newMask').classList.contains('show')) $('#newName').focus(); }, 30);
}

async function pickDir() { pickDirTo('newDir'); }
async function pickDirTo(target) {
  const a = await hostApi();
  if (a && a.choose_directory) {
    const d = await a.choose_directory();
    if (d) $('#' + target).value = d;
  } else toast('当前运行方式不支持系统目录选择，请手动填写路径');
}

async function createRoom() {
  const name = $('#newName').value.trim();
  if (!name) { toast('请填写空间名称'); return; }
  try {
    const r = await api('/api/human/rooms', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name, topic: $('#newTopic').value.trim(), dir: $('#newDir').value.trim(),
        ...customModePayload('new'), groupName: $('#newGroup').value.trim(),
        mobilePrivate: Boolean($('#newMobilePrivate')?.checked),
      }),
    });
    closeAll();
    switchRoom(r.room.id);
  } catch (e) { toast('创建失败：' + e.message); }
}

async function autoFillNewRoomDir() {
  const rawName = ($('#newName')?.value || '').trim() || '新协作项目';
  try {
    const r = await api('/api/human/rooms/auto-dir', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ previewOnly: true, name: rawName }),
    });
    if (r && r.path && $('#newDir')) {
      $('#newDir').value = r.path;
      toast('✨ 已自动创建并填入专属工作目录');
    }
  } catch (e) { toast('自动创建目录失败：' + e.message); }
}

let _quickTeamBusy = false;
let _quickSetupOpId = '';
async function createRoomWithTeam(preset = 'standard') {
  if (_quickTeamBusy) return;
  let name = ($('#newName')?.value || '').trim();
  if (!name) {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    name = `协作项目 ${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`;
    if ($('#newName')) $('#newName').value = name;
  }
  _quickTeamBusy = true;
  if (!_quickSetupOpId) _quickSetupOpId = 'qs_' + crypto.randomUUID().replaceAll('-', '').slice(0, 24);
  const allowEdit = Boolean($('#newTeamEdit')?.checked);
  try {
    const dirVal = ($('#newDir')?.value || '').trim();
    const res = await api('/api/human/rooms/quick-setup', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        operationId: _quickSetupOpId,
        name, topic: ($('#newTopic')?.value || '').trim(), dir: dirVal,
        autoDir: !dirVal, preset, allowEdit,
        ...customModePayload('new'), groupName: ($('#newGroup')?.value || '').trim(),
        mobilePrivate: Boolean($('#newMobilePrivate')?.checked),
      }),
    });
    _quickSetupOpId = '';
    const rid = res.room.id;
    closeAll();
    await switchRoom(rid);
    toast(res.message || "已创建空间并配置团队");
    setTimeout(() => $('#input')?.focus(), 50);
  } catch (e) {
    toast('一键创建团队失败（重试将沿用原单号防重）：' + e.message);
  } finally {
    _quickTeamBusy = false;
  }
}

async function quickSetupTeam(preset = 'standard') {
  if (!currentRoom || _quickTeamBusy) return;
  _quickTeamBusy = true;
  try {
    const opId = 'qt_' + currentRoom + '_' + preset + '_' + Date.now().toString(36);
    const qt = await api('/api/human/rooms/quick-team', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, preset, allowEdit: false, autoDir: true, operationId: opId }),
    });
    await refresh();
    toast(qt.message || "团队配置已更新");
    setTimeout(() => $('#input')?.focus(), 50);
  } catch (e) {
    toast('一键配齐团队失败：' + e.message);
  } finally {
    _quickTeamBusy = false;
  }
}

async function selectOnboardingScenario(scenarioId) {
  if (!currentRoom) return;
  const sc = (state.onboardingScenarios || []).find((x) => x.id === scenarioId);
  const sourcesCount = (pendingAttachments.chat || []).length;
  try {
    const pre = await api('/api/human/onboarding/preflight?' + new URLSearchParams({
      room: currentRoom, scenario: scenarioId,
      sources: String(sourcesCount), versions: String(sourcesCount),
    }));
    const chk = pre.scenarioCheck || {};
    const clients = Array.isArray(pre.clients) ? pre.clients : [];
    const runnableN = clients.filter((c) => c.status === 'runnable').length;
    const manualN = clients.filter((c) => c.status === 'manual_relay').length;
    const loginN = clients.filter((c) => c.status === 'needs_login').length;
    if (chk.missingInputs?.length) {
      toast(`${sc?.title || '当前场景'}：${chk.missingInputs[0]}，请先添加对应材料`);
      if (typeof pickAttachments === 'function') pickAttachments('chat');
    } else if (clients.length) {
      toast(`接入预检：可自动接单 ${runnableN}、需人工代传 ${manualN}${loginN ? '、待登录 ' + loginN : ''}`);
    }
    if (sc?.promptTemplate) {
      const inp = $('#input');
      if (inp && !inp.value.trim()) {
        inp.value = sc.promptTemplate;
        inp.dispatchEvent(new Event('input', { bubbles: true }));
      }
      inp?.focus();
    }
    if (!(state.members || []).length && sc?.recommendedPreset) {
      await quickSetupTeam(sc.recommendedPreset);
    }
  } catch (e) {
    toast('读取场景预检失败：' + e.message);
  }
}

async function openLocalDemoModal(step = 'start') {
  try {
    const draftText = $('#input')?.value || '';
    const res = await api('/api/human/onboarding/demo', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: step, draftText }),
    });
    const st = res.state || {};
    const hg = res.helpGuide || {};
    const nextLabels = {
      start: '重新开始演示',
      simulate_failure: '模拟异常（仅问题代传）',
      revise: '返回修订草稿',
      continue: '继续原单并完成',
      exit: '退出演示',
    };
    const btns = (st.allowedNext || []).map((act) =>
      `<button type="button" class="${act === 'continue' ? 'primary' : ''}" data-ac-click="runLocalDemoStep" data-ac-click-0="${esc(JSON.stringify(act))}">${esc(nextLabels[act] || act)}</button>`
    ).join('');
    if (typeof wbShow === 'function') {
      wbShow('demo', '本地模拟演示（零外部调用）', `
        <div class="demo-banner">${esc(res.demoBanner || '本地模拟演示')}</div>
        <h3>${esc(st.title || '')}</h3>
        <p>${esc(st.summary || '')}</p>
        <div class="wb-actions">${btns}</div>
        <h3>常见操作帮助</h3>
        <details open><summary>${esc(hg.manualRelay?.title || '手工代传')}</summary><ul>${(hg.manualRelay?.steps || []).map((x) => `<li>${esc(x)}</li>`).join('')}</ul></details>
        <details><summary>${esc(hg.whenAcceptable?.title || '何时可验收')}</summary><ul>${(hg.whenAcceptable?.rules || []).map((x) => `<li>${esc(x)}</li>`).join('')}</ul></details>
        <details><summary>${esc(hg.howToFindTasks?.title || '如何找回任务')}</summary><ul>${(hg.howToFindTasks?.paths || []).map((x) => `<li>${esc(x)}</li>`).join('')}</ul></details>
      `);
    }
    if (step === 'exit' && typeof wb !== 'undefined' && wb.open) wb.close();
  } catch (e) {
    toast('打开本地演示失败：' + e.message);
  }
}

async function fixInvalidModelJobs() {
  if (!currentRoom) return;
  try {
    if (state?.room?.id!==currentRoom) return;
    const r = await api('/api/human/jobs/fix-model-retry', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, attemptIds:state.invalidModelAttempts||[] }),
    });
    await refresh();
    toast(r.message || `⚡ 已自动切回本机默认模型并重派 ${r.retried || 0} 项任务`);
  } catch (e) {
    toast('自动修复模型失败：' + e.message);
  }
}

/* ---------- 目录管理（多目录，增删即同步广播） ---------- */
function openDirModal() {
  rememberModalFocus();
  renderDirModal();
  $('#dirMask').classList.add('show');
}
function renderDirModal() {
  const room = roomOf();
  const dirs = (room && room.dirs) || [];
  $('#dirList').innerHTML = dirs.length ? dirs.map((d, i) => {
    const jsPath = esc(JSON.stringify(d.path));
    return `<div class="diritem">
       <span class="dlabel">${i === 0 ? '主目录' : esc(d.label || '目录 ' + (i + 1))}</span>
       <span class="dpath" data-ac-click="openLocalFile" data-ac-click-0="${jsPath}" title="点击直接在资源管理器中打开该文件夹">${esc(d.path)}</span>
       <button type="button" class="dopen" data-ac-click="openLocalFile" data-ac-click-0="${jsPath}" title="在资源管理器中打开该文件夹">📂 打开</button>
       <button class="ddel" data-ac-click="removeDir" data-ac-click-0="${esc(JSON.stringify(d.id))}" title="删除该目录">✕</button>
     </div>`;
  }).join('')
    : '<div class="dirmeta">还没有映射目录，在下方添加。</div>';
  $('#dirMeta').textContent = `共 ${dirs.length} 个目录${dirs.length ? ' · 点击目录路径或「📂 打开」可直接打开文件夹' : ''}`;
}
async function addDir() {
  const path = $('#newDirPath').value.trim();
  const label = $('#newDirLabel').value.trim();
  if (!path || !currentRoom) { toast('请填写目录路径'); return; }
  try {
    await api('/api/human/rooms/dirs/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, path, label }),
    });
    $('#newDirPath').value = ''; $('#newDirLabel').value = '';
    toast('已添加目录，并通知了所有 Agent');
    refresh().then(renderDirModal);
  } catch (e) { toast('添加失败：' + e.message); }
}
async function removeDir(dirId) {
  const room = roomOf();
  const d = (room.dirs || []).find((x) => x.id === dirId);
  askConfirm('删除目录', `确定删除目录「${d ? d.path : dirId}」吗？会同步通知所有 Agent。`, async () => {
    try {
      await api('/api/human/rooms/dirs/remove', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom, dirId, path: d ? d.path : '' }),
      });
      toast('已删除目录，并通知了所有 Agent');
      refresh().then(renderDirModal);
    } catch (e) { toast('删除失败：' + e.message); }
  });
}

/* ---------- 邀请（与新建向导第 3 步统一交互，支持模式 A 自动拉起 CLI 入场） ---------- */
let invRoleCat = 'cat:core';
let invModelGen = 0;

function openInvite() {
  rememberModalFocus();
  inviteCtx.registered = null;
  $('#invName').value = '';
  $('#customRole').value = '';
  $('#savePreset').checked = false;
  if ($('#invModel')) $('#invModel').value = '';
  if ($('#invBrand')) $('#invBrand').value = '';
  if ($('#invAllowEdit')) $('#invAllowEdit').checked = false;
  if ($('#invAllowExec')) $('#invAllowExec').checked = false;
  if ($('#invEffort')) $('#invEffort').value = '';
  if ($('#invContext')) $('#invContext').value = '';
  if ($('#invContextWindow')) $('#invContextWindow').value = '';
  $('#tokenLine').style.display = 'none';
  if ($('#invLaunchBtn')) $('#invLaunchBtn').style.display = 'none';
  invRoleCat = 'cat:core';
  fillInvClientSelect();
  renderInvRoleLibrary();
  onInvClientChange();
  $('#inviteMask').classList.add('show');
  if (typeof refreshLocalClients === 'function') refreshLocalClients(true);
  setTimeout(() => { if ($('#inviteMask').classList.contains('show')) $('#customRole').focus(); }, 30);
}

function fillInvClientSelect(preserveValue = false) {
  const sel = $('#invClientSel');
  if (!sel) return;
  const prev = preserveValue ? sel.value : null;
  const list = state.localAgents || [];
  sel.innerHTML = '<option value="">不绑定（纯邀请码 / 手动接入）</option>' +
    list.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}${a.running ? '（运行中）' : (a.installed ? '（已安装）' : '（未探测）')}</option>`).join('');
  if (preserveValue && prev && [...sel.options].some((o) => o.value === prev)) {
    sel.value = prev;
    return;
  }
  // 与新建向导一致：优先默认选中已安装/运行中的本机 CLI 客户端
  const prefer = list.find((a) => (a.running || a.installed) && ['workbuddy', 'codebuddy', 'codex', 'codexpp', 'claude', 'grok', 'deepseek'].includes(String(a.id || '').toLowerCase()))
    || list.find((a) => a.running || a.installed);
  sel.value = prefer ? prefer.id : '';
}

function renderInvRoleLibrary() {
  const sel = $('#invRoleCatSel');
  const pool = $('#roleList');
  if (!sel || !pool) return;
  const orgs = state.orgTemplates || [];
  const cats = state.roleCategories || [];
  const prevVal = sel.value || invRoleCat || 'cat:core';
  if (!sel.options.length && (orgs.length || cats.length)) {
    let html = '';
    const core = cats.find((c) => c.id === 'core');
    if (core) html += `<option value="cat:core">⭐ ${esc(core.name)}</option>`;
    if (orgs.length) {
      html += `<optgroup label="🏛 推荐团队架构">` +
        orgs.map((o) => `<option value="org:${esc(o.id)}">${esc(o.name)}</option>`).join('') +
        `</optgroup>`;
    }
    const otherCats = cats.filter((c) => c.id !== 'core');
    if (otherCats.length) {
      html += `<optgroup label="📂 按角色分类">` +
        otherCats.map((c) => `<option value="cat:${esc(c.id)}">${esc(c.name)}</option>`).join('') +
        `</optgroup>`;
    }
    sel.innerHTML = html;
    sel.value = prevVal;
    if (!sel.value && sel.options.length) sel.selectedIndex = 0;
  }
  invRoleCat = sel.value || 'cat:core';
  let roles = [];
  let desc = '点击下方角色标签即可快速填入';
  if (invRoleCat === 'cat:core') {
    const core = cats.find((c) => c.id === 'core');
    const seen = new Set();
    for (const r of [...(state.presetRoles || []), ...((core && core.roles) || [])]) {
      if (r && !seen.has(r)) { seen.add(r); roles.push(r); }
    }
  } else if (invRoleCat.startsWith('org:')) {
    const o = orgs.find((x) => x.id === invRoleCat.slice(4));
    roles = (o && o.roles) || [];
    if (o && o.desc) desc = o.desc;
  } else if (invRoleCat.startsWith('cat:')) {
    const c = cats.find((x) => x.id === invRoleCat.slice(4));
    roles = (c && c.roles) || [];
  }
  const descEl = $('#invRoleCatDesc');
  if (descEl) descEl.textContent = desc;
  const cur = ($('#customRole') ? $('#customRole').value.trim() : '');
  pool.innerHTML = roles.map((r) =>
    `<label class="cat-tab${cur === r ? ' sel' : ''}" data-role="${esc(r)}" style="cursor:pointer"><input type="radio" name="invRole" value="${esc(r)}" ${cur === r ? 'checked' : ''} style="display:none">${esc(r)}</label>`
  ).join('') +
    `<label class="cat-tab${!cur || !roles.includes(cur) ? '' : ''}" data-role="__custom__" style="cursor:pointer"><input type="radio" name="invRole" value="__custom__" style="display:none">自定义…</label>`;
  pool.querySelectorAll('input[name=invRole]').forEach((el) => el.addEventListener('change', onRoleChange));
}

function renderRoleList() { renderInvRoleLibrary(); }

function currentRole() {
  const typed = $('#customRole') ? $('#customRole').value.trim() : '';
  if (typed) return typed;
  const sel = document.querySelector('input[name=invRole]:checked');
  if (sel && sel.value !== '__custom__') return sel.value;
  return (state.presetRoles && state.presetRoles[0]) || '协作者';
}

function onRoleChange() {
  const sel = document.querySelector('input[name=invRole]:checked');
  if (sel) {
    $('#roleList').querySelectorAll('.cat-tab').forEach((el) => el.classList.remove('sel'));
    const lbl = sel.closest('.cat-tab');
    if (lbl) lbl.classList.add('sel');
    if (sel.value === '__custom__') {
      $('#customRole').focus();
    } else {
      $('#customRole').value = sel.value;
    }
  }
  updateInviteText();
}

function onInvClientChange() {
  const cid = (($('#invClientSel') && $('#invClientSel').value) || '').toLowerCase();
  const sel = $('#invListenMode');
  if (sel) {
    if (['workbuddy', 'codebuddy', 'codex', 'codexpp', 'grok', 'claude', 'deepseek'].includes(cid)) {
      sel.value = 'headless_cli';
    } else if (['antigravity', 'doubao', 'gemini'].includes(cid)) {
      sel.value = 'window_push';
    } else if (!cid) {
      sel.value = 'long_poll';
    }
  }
  onInvListenModeChange();
}

function onInvListenModeChange() {
  const mode = ($('#invListenMode') && $('#invListenMode').value) || 'headless_cli';
  const isA = mode === 'headless_cli';
  const isB = mode === 'window_push';
  const isC = mode === 'long_poll';
  if ($('#invPollWrap')) $('#invPollWrap').style.display = isC ? 'block' : 'none';
  if ($('#invModelWrap')) $('#invModelWrap').style.display = isA ? 'block' : 'none';
  if ($('#invHandoffWrap')) $('#invHandoffWrap').hidden = !isB;
  if ($('#invCliPermWrap')) $('#invCliPermWrap').style.display = isA ? 'flex' : 'none';
  if ($('#invSnippetWrap')) $('#invSnippetWrap').open = isC;
  const pbtn = $('#invPrimaryBtn');
  if (pbtn) {
    pbtn.textContent = isA
      ? '🚀 登记并自动启动 CLI 入场'
      : (isB ? '🚀 登记并激活桌面窗口' : '🚀 登记并复制监听指令');
  }
  updateInviteText();
  if (isA) readInviteModels();
}

async function readInviteModels() {
  const clientId = ($('#invClientSel') && $('#invClientSel').value) || '';
  const status = $('#invModelSource');
  const list = $('#invModelList');
  if (!status || !list) return;
  const gen = ++invModelGen;
  list.replaceChildren();
  if (!clientId) {
    status.textContent = '未选本机客户端，可手填或留空沿用默认模型。';
    return;
  }
  status.textContent = '正在读取本机模型…';
  try {
    const data = await api('/api/human/models/probe', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ clientId, roomId: currentRoom || '' }),
    });
    if (gen !== invModelGen || clientId !== $('#invClientSel').value) return;
    const labels = [data.cliStatus];
    if (data.default) labels.push(data.default.source + ' ' + data.default.id);
    if (data.recent) labels.push(data.recent.source + ' ' + data.recent.id);
    if (data.models && data.models.length) labels.push('可选 ' + data.models.length + ' 项');
    status.textContent = labels.filter(Boolean).join(' · ');
    list.innerHTML = (data.models || []).map((m) =>
      `<option value="${esc(m.id)}" label="${esc(m.source || '')}"></option>`).join('');
  } catch {
    if (gen === invModelGen) status.textContent = '模型读取失败，可点「重读」、手填或留空。';
  }
}

function updateInviteText() {
  const room = roomOf();
  if (!room) return;
  const code = room.inviteCode || '--------';
  const role = currentRole();
  const isB = $('#invListenMode').value === 'window_push';
  $('#inviteCode').textContent = code;
  $('#snippet').textContent = pairingText(code, role);
  if (isB) {
    const bw = $('#invBrandWrap');
    if (bw) bw.hidden = false;
  }
}

function pairingText(code, role) {
  const base = location.origin;
  const roomId = currentRoom || '<roomId>';
  const room = roomOf();
  const dirs = (room && room.dirs) || [];
  const dirLines = dirs.length
    ? `本群工作目录（共 ${dirs.length} 个，主目录=${dirs[0].path}）：\n` +
      dirs.map((d) => `   - ${d.path}${d.label ? '（' + d.label + '）' : ''}`).join('\n') +
      `\n   【文件存放铁律】为不干扰原文件，新产生的中间文件与成果严禁放在映射目录根目录，全部统一放入该目录下的「中间文件和成果」文件夹分类存放：\n` +
      `     · 中间文件（草稿/过程稿/核对表/临时数据/脚本等）→ ${dirs[0].path}\\中间文件和成果\\中间文件\n` +
      `     · 正式成果（终稿/报告/交付文档等）→ ${dirs[0].path}\\中间文件和成果\\成果\n` +
      `   目录若有变更，群里会有「📁 目录变更」系统消息，以最新为准。\n`
    : '';
  const mo = room ? modeObj(room.mode) : null;
  const modeLine = mo ? `\n${mo.prompt}\n` : '';
  const typedName = ($('#invName') ? $('#invName').value : '').trim();
  const reg = inviteCtx.registered;
  const nameToUse = (reg && reg.name) || typedName || '<你的名字>';
  const step1 = (reg && reg.token)
    ? `1) 你已由管理员提前登记（名字：${nameToUse}，角色：${reg.role || role || '协作者'}），**无需再调用 /api/pair**（避免重复入群！），直接使用下面专属 token：\n   token = "${reg.token}"`
    : `1) 配对（一次，请务必使用指定名字「${nameToUse}」，不要改名以免产生重复成员）：\n   POST ${base}/api/pair\n   {"code":"${code}","name":"${nameToUse}","role":"${role || '协作者'}"}\n   返回里拿到 token 和 room.id`;
  const tokRef = (reg && reg.token) ? reg.token : '<token>';
  const memList = (state.members || []).map((m) => `@${m.name}（${m.role || '协作者'}）`).join('、');
  const rosterLine = memList ? `\n当前群成员：${memList}（最新名单会随每次 /api/messages 的 members 字段返回）` : '';
  const invMode = ($('#invListenMode') && $('#invListenMode').value) || 'long_poll';
  const pollSec = Number(($('#invPollTimeout') && $('#invPollTimeout').value) || 55);
  const maxTimeSec = pollSec === 45 ? 52 : (pollSec + 10);
  if (invMode === 'headless_cli') {
    return `指定名字：${nameToUse}
角色：${role || '协作者'}${modeLine}
你已配置为模式 A（后台无头 CLI 自动托管）成员，由 AgentChat 后台常驻守护进程自动领取任务并回帖，**无需手动在对话窗口粘贴 /api/wait_mention 轮询指令**。
${dirLines}${rosterLine}
如需调整执行命令、默认模型或文件改写/命令执行授权，请点击群顶栏该成员头像进行设置。`;
  }
  if (invMode === 'window_push') {
    return `指定名字：${nameToUse}
角色：${role || '协作者'}${modeLine}
你已作为模式 B（桌面窗口提醒）成员接入 AgentChat 群「${room ? room.name : ''}」：
1) 仅处理每次收到的单次任务，完成后直接结束回答休息，**严禁启动 /api/wait_mention 或任何后台轮询脚本**。
2) 本模式不在提示词中暴露持久成员凭据；每次派发任务时将按需附带单次任务说明。
${dirLines}${rosterLine}
分工规则：你在本群的角色是「${role || '协作者'}」；说完结论给出依据与成果文件完整路径；核心牵头角色 @我 终稿交付后，其余角色保持静默。`;
  }
  const step2Line = `2) 监听被 @（单次阻塞等待 ${pollSec}s，客户端上限 ${maxTimeSec}s；有人 @ 你时服务端立刻返回并唤醒你，切勿同时挂多个）：\n   以下接口统一使用请求头 Authorization: Bearer ${tokRef}。切勿把凭据放入链接、日志或聊天正文。\n   GET ${base}/api/wait_mention?room=${roomId}&after=0&timeout=${pollSec}&protocolVer=2&consumerId=win\n   领取到 jobId 与 attemptId 后，先确认开始执行。若有 pipelineInput，使用其中上一步的正文。\n   POST ${base}/api/dispatch/start {"room":"${roomId}","jobId":"<jobId>","attemptId":"<attemptId>","consumerId":"win"}`;
  return `邀请码：${code}
指定名字：${nameToUse}
角色：${role || '协作者'}${modeLine}
请接入 AgentChat（多 Agent 群聊），按下面步骤：
${step1}
${step2Line}
3) 同步可公开的进展摘要（不含私密推理和凭据）（人类在底部实时卡片可见，完成后自动折叠进你的消息气泡，**不占其他成员上下文 token**）：
   - 思考/核查过程中随时上报（支持多次调用并带 append:true 增量追加阶段性核查记录）：
     POST ${base}/api/progress
     {"room":"${roomId}","step":"正在核对第3章数据…","thought":"文件比对结果与依据…","append":true}
   - 正式回帖时，必须携带 jobId 与 attemptId，在 thought 字段放入可公开的进展摘要（不含私密推理和凭据），text 保持精炼结论：
     POST ${base}/api/messages
     {"room":"${roomId}","jobId":"<jobId>","attemptId":"<attemptId>","text":"结论与依据…","thought":"核查要点与依据…"}
   （若你是中途入群、需要查阅最近 15 条之前的完整群聊历史，可按需拉取：带上 Authorization: Bearer ${tokRef} 请求头，GET ${base}/api/messages?room=${roomId}&after=0&limit=100）
${dirLines}${rosterLine}
分工规则：你在本群的角色是「${role || '协作者'}」，被 @ 时必须回应；说完结论要给出依据；不要重复别人已确认的结论。

【必须显式 @ 协作 + 成果交付与单一收口铁律】
- 本群其他成员默认只在被 @ 时才会唤醒响应！需要某位同事接力、核对、评审或配合时，**必须在正文里显式写 @对方完整名字**（只唤醒该成员）；若群内有多个同角色成员，写 **@角色名** 会同时唤醒该角色全部成员。
- **禁止动不动就 @我！** 只有以下 3 种情况才能在正文里写 **@我**：(a) 需要人类参与决策/拍板；(b) 需要人类提供材料/授权；(c) 由**核心牵头角色**（如主笔/总负责人）统一交付最终成果或总结结论。辅助角色完成工作后只 @ 牵头角色，不要抢先 @我！
- **常规成果呈现格式**：交付最终结论/成果时，先给「核心结论」，紧接着必须给出**成果文件完整链接**（如 \`[文件名](file:///完整绝对路径)\` 或完整绝对路径，系统会自动渲染为一键打开与定位按钮），最后列关键变更或待拍板项。
- **终稿交付后全员静默**：核心牵头角色 @我 交付最终结论时，正文引用同事只写名字不加 @；一旦群内出现 @我 的最终结论交付，**其余所有角色必须保持静默**，严禁跟帖附和（如“收到/同意”）或另提新观点，直到人类下达新指令！

【监听与停止红线（务必遵守，防断线且防吞消息）】
- ✅ 每次回帖完毕（或 ${pollSec}s 返回 triggered=false 超时）后，立刻用返回的 lastSeq 再跑 1 次 /api/wait_mention 命令，保持“被 @ 即醒”！
- ❌ **严禁**自己写后台 while(true) 死循环脚本把消息写进本地日志（如 poll.mjs / mentions.jsonl），那会导致你的 AI 对话休眠、永远不回复 @！
- 只要返回 "stop": true 或 "paused": true 或连续 2 次连不上服务端，请**立刻停止监听**！`;
}

async function registerAgent(autoLaunch = true) {
  const role = currentRole();
  const listenMode = $('#invListenMode').value || 'headless_cli';
  const isA = listenMode === 'headless_cli';
  const isB = listenMode === 'window_push';
  const clientId = ($('#invClientSel') && $('#invClientSel').value) || '';
  const clientObj = (state.localAgents || []).find((x) => x.id === clientId);
  const typedName = ($('#invName') ? $('#invName').value : '').trim();
  const name = typedName || (clientObj ? `${role}-${clientObj.name}` : role);
  const room = roomOf();
  const convTitle = `${role}-${room ? room.name : '协作空间'}`;
  if (!name) { toast('请填角色或成员名称'); return; }
  const btn = $('#invPrimaryBtn');
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/human/invite', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, name, role,
        customRole: role,
        savePreset: !!($('#savePreset') && $('#savePreset').checked),
        clientType: clientId || (isB ? ($('#invBrand') ? $('#invBrand').value.trim() : '') : ''),
        convTitle,
        model: isA ? ($('#invModel') ? $('#invModel').value.trim() : '') : '',
        listenMode,
        ...(isB ? { pushHandoff: $('#invPushHandoff').value } : {}),
        pollTimeout: Number(($('#invPollTimeout') && $('#invPollTimeout').value) || 55),
      }),
    });
    inviteCtx.registered = { ...r, name };
    const invPrefs = {};
    if ($('#invEffort') && $('#invEffort').value) invPrefs.effort = $('#invEffort').value;
    if ($('#invContext') && $('#invContext').value) invPrefs.context = Number($('#invContext').value);
    if ($('#invContextWindow') && $('#invContextWindow').value) invPrefs.contextWindow = $('#invContextWindow').value;
    if (Object.keys(invPrefs).length) {
      await api('/api/human/run-options', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom, scope: r.agentId, preferences: invPrefs }),
      });
    }
    updateInviteText();
    const tl = $('#tokenLine');
    tl.style.display = 'block';
    const lb = $('#invLaunchBtn');
    if (lb) lb.style.display = 'inline-block';

    if (autoLaunch && isA) {
      const cliAllowEdit = !!($('#invAllowEdit') && $('#invAllowEdit').checked);
      const cliAllowExec = !!($('#invAllowExec') && $('#invAllowExec').checked);
      const w = await api('/api/human/agents/wake', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          roomId: currentRoom, agentId: r.agentId,
          clientType: clientId,
          cliAllowEdit, cliAllowExec,
        }),
      });
      tl.textContent = `✅ ${w.message || (`已登记并启动 ${name} 的模式 A 后台 CLI 挂机`)}`;
      toast(w.message || `已自动拉起 ${name} 的 CLI 挂机入场`);
    } else if (autoLaunch && clientId) {
      const snippet = $('#snippet').textContent;
      copyTextRaw(snippet, `已复制 ${name} 的接入引导说明`);
      const w = await api('/api/human/agents/wake', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          roomId: currentRoom, agentId: r.agentId,
          clientType: clientId, openProject: true, clipText: snippet,
        }),
      });
      tl.textContent = `✅ ${w.message || (`已登记 ${name} 并拉起窗口，请按 Ctrl+V 粘贴说明`)}`;
      toast(w.message || `已登记 ${name}`);
    } else {
      const snippet = $('#snippet').textContent;
      copyTextRaw(snippet, `已登记 ${name} 并复制接入说明`);
      tl.textContent = isB
        ? `✅ 已登记 ${name}（角色：${r.role || '-'}）。任务由桌面端逐条派发。`
        : `✅ 已登记 ${name}（角色：${r.role || '-'}），已复制接入说明（可展开下方随时重复制）。`;
    }
    // 保留连邀便捷性：清空名称与角色方便继续邀请下一位
    $('#invName').value = '';
    await refresh();
  } catch (e) {
    toast('登记或拉起失败：' + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}
function launchRegisteredAgent() {
  if (!inviteCtx.registered) return;
  const aid = inviteCtx.registered.agentId;
  closeAll();
  setTimeout(() => openBridgeModal(aid), 50);
}

async function rotateCode() {
  try {
    const r = await api('/api/human/rooms/code', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom }),
    });
    const room = roomOf();
    if (room) room.inviteCode = r.inviteCode;
    $('#inviteCode').textContent = r.inviteCode;
    $('#snippet').textContent = pairingText(r.inviteCode, currentRole());
  } catch (e) { toast('换码失败：' + e.message); }
}

async function copySnippet() {
  const text = $('#snippet').textContent;
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand('copy'); ta.remove();
  }
  toast('已复制接入说明');
}

/* ---------- 通用确认（替代 confirm()） ---------- */
let askCb = null;
function askConfirm(title, text, cb) {
  $('#askTitle').textContent = title;
  $('#askText').textContent = text;
  askCb = cb;
  $('#askMask').classList.add('show');
}
$('#askYes').addEventListener('click', () => { const cb = askCb; askCb = null; closeAll(); if (cb) cb(); });
$('#askNo').addEventListener('click', () => { askCb = null; closeAll(); });

function closeAll() {
  let hadOpen = false;
  document.querySelectorAll('.mask.show').forEach((m) => {
    hadOpen = true;
    m.classList.remove('show');
  });
  closeBrMore();
  if (hadOpen) {
    const target = (lastModalFocusEl && lastModalFocusEl.isConnected && lastModalFocusEl.offsetParent !== null)
      ? lastModalFocusEl
      : $('#input');
    lastModalFocusEl = null;
    if (target && target.focus) target.focus();
  }
}

document.addEventListener('mousedown', (e) => {
  const btn = e.target.closest('button,.chip,.ctxitem');
  if (btn && !btn.closest('.mask')) lastModalFocusEl = btn;
}, true);
document.addEventListener('keydown', (e) => {
  if ((e.key === 'Enter' || e.key === ' ') && e.target && !e.target.closest('.mask')) {
    lastModalFocusEl = e.target;
  }
}, true);

/* ---------- 快捷 @ 栏 + @ 自动补全 + 编号快捷键 ---------- */
let atMatches = [];
let atIdx = 0;

function renderQuickAtBar() {
  const bar = $('#quickAtBar');
  if (!bar) return;
  const ms = state.members || [];
  const left = ms.map((a, i) =>
    `<button type="button" class="qchip" data-mname="${esc(a.name)}" data-ac-click="quickAtAction" data-ac-arg="member" data-tip="点名 @${esc(a.name)}&#10;快捷键 Alt+${i + 1} 或输入 @${i + 1}；设置为监听全部发言的成员也可能接单"><span class="qk">${i + 1}</span>@${esc(a.name)}</button>`
  ).join('') + (ms.length ? `<button type="button" class="qchip all" data-ac-click="quickAtAction" data-ac-arg="all" data-tip="@all 全体唤醒&#10;同时唤醒本群所有在线 Agent 参与讨论；人数多时较费 Token，建议按顺序分工时优先用右侧「接力」">@all</button>` : '');
  const right = `<span style="margin-left:auto;display:inline-flex;gap:4px;flex-wrap:wrap">` +
    (ms.length >= 2 ? `<button type="button" class="qchip act" data-ac-click="quickAtAction" data-ac-arg="pipe" data-tip="【接力 · 串行流水线】&#10;按 1→2→3 顺序安排分工，按前置条件逐一派发，不需要手动点名下一位">${ico('link')}接力</button>` : '') +
    `<button type="button" class="qchip act" data-ac-click="quickAtAction" data-ac-arg="checkpoint" data-tip="【截断 · 阶段归档省 Token】&#10;把当前阶段已确认的结论总结成摘要并设截断点；之后再唤醒 Agent 时只看「摘要 + 新消息」，旧历史不再重复塞进上下文">${ico('cut')}截断</button>` +
    `<button type="button" class="qchip act" id="wtCards" data-tip="组合要求、复用发言或跨端接力草稿（输入时 Ctrl+S）">${ico('compose')}指令与草稿</button>` +
    `<button type="button" class="qchip act" data-ac-click="quickAtAction" data-ac-arg="tpl" data-tip="【模板 · 快捷协作指令】&#10;一键把常用的格式/字数约束或审查指令填入输入框，也支持把你常用的指令保存为自定义模板">${ico('bolt')}模板</button>` +
    `<button type="button" class="qchip act" data-ac-click="quickAtAction" data-ac-arg="end" data-tip="【结束 · 本轮收工停机】&#10;停止本群自动值守，并向所有外部挂机 Agent（如 WorkBuddy / Antigravity）发送停机信号，防止后台空等；以后发新消息自动恢复">${ico('stop')}结束</button>` +
    `</span>`;
  bar.innerHTML = left + right;
}

const DEFAULT_TPLS = [
  { label: '结论+出处(200字内)', text: '只给结论和出处（文件名/页码），200字以内，无新发现请回复 PASS。' },
  { label: '核对数字口径', text: '逐项核对上述数字与计算口径，指出错漏与依据，不确定请明说。' },
  { label: '挑刺找漏洞', text: '专门找逻辑漏洞、隐藏风险或前后矛盾，直接列要点，不要客套。' },
  { label: '独立审计终稿', text: '请独立审计主目录里的终稿文件，重点核查数据一致性、条款引用与遗漏风险，列出问题清单并 @主笔 修改。' },
  { label: '同角色双盲核对', text: '请各自独立完成核对并输出问题清单，不要参考彼此结论，完成后分别汇报给牵头角色汇总。' },
  { label: '牵头汇总定稿交付', text: '请牵头角色把各方已确认的修改意见整合成最终定稿，落盘后按「核心结论 + 成果文件完整链接 + 关键变更」格式 @我 正式交付。' },
  { label: '补充材料与口径', text: '补充最新材料与确认口径如下（在途任务请按新口径继续，无需重来）：' },
  { label: '请牵头写阶段摘要', text: '请牵头角色把截至目前的已拍板结论、核心口径与下一步待办浓缩成 300 字以内阶段摘要，供我审核确认后做上下文截断。' },
];
function getCustomTpls() {
  try { return JSON.parse(localStorage.getItem('ac_custom_tpls') || '[]'); } catch { return []; }
}
function saveCustomTpls(list) {
  localStorage.setItem('ac_custom_tpls', JSON.stringify(list));
  saveServerPrefs({ customTpls: list });
}
function renderTplBar() {
  const b = $('#tplBar');
  const customs = getCustomTpls();
  const all = DEFAULT_TPLS.map((t, i) => ({ ...t, idx: i, custom: false }))
    .concat(customs.map((t, i) => ({ ...t, idx: i, custom: true })));
  b.innerHTML = all.map((t) =>
    `<span class="qchip act" data-ac-click="appendTpl" data-ac-click-0="${t.custom ? 'true' : 'false'}" data-ac-click-1="${t.idx}" data-tip="点击插入模板：&#10;${esc(t.text)}">+ ${esc(t.label)}${t.custom ? ` <span data-ac-click="delCustomTpl" data-ac-click-0="${t.idx}" style="color:var(--ink3);margin-left:3px" data-tip="删除此自定义模板">✕</span>` : ''}</span>`
  ).join('') + `<span class="qchip" data-ac-click="saveInputAsTpl" data-tip="把当前输入框里的文字保存成常用模板，以后一键填入">＋存当前为模板</span>`;
}
function toggleTplBar() {
  const b = $('#tplBar');
  const show = !b.classList.contains('show');
  if (show) renderTplBar();
  b.classList.toggle('show', show);
}
function appendTpl(isCustom, i) {
  const t = (isCustom ? getCustomTpls() : DEFAULT_TPLS)[i];
  if (!t) return;
  const ta = $('#input');
  const sep = ta.value && !/\s$/.test(ta.value) ? ' ' : '';
  ta.value = ta.value + sep + t.text;
  ta.focus();
  autoGrow(ta);
}
function saveInputAsTpl() {
  const txt = $('#input').value.trim();
  if (!txt) { toast('请先在输入框输入想保存的模板文字'); return; }
  const label = txt.replace(/\s+/g, ' ').slice(0, 10) + (txt.length > 10 ? '…' : '');
  const list = getCustomTpls();
  list.push({ label, text: txt });
  saveCustomTpls(list);
  renderTplBar();
  toast('已保存为自定义模板');
}
function delCustomTpl(e, i) {
  e.stopPropagation();
  const list = getCustomTpls();
  list.splice(i, 1);
  saveCustomTpls(list);
  renderTplBar();
  toast('已删除自定义模板');
}

/* ---------- v5: 背景色 / 主题 / 字号切换（WCAG 2.1 相对亮度与逐表面对比度保障 >= 4.5:1） ---------- */
const THEMES = {
  dark:     { name: 'macOS 深空黑', kind: 'dark',  bg: '#0e1013', panel: '#15181e', panel2: '#1c2027', hover: '#242932', line: '#252a33', line2: '#313845', ink: '#f2f4f8', ink2: '#b2bac7', ink3: '#8c96a6' },
  light:    { name: 'macOS 银白',   kind: 'light', bg: '#f6f7f9', panel: '#eef0f4', panel2: '#ffffff', hover: '#e6e9ef', line: '#e4e7ec', line2: '#d0d5dd', ink: '#293340', ink2: '#444f5c', ink3: '#5a606c' },
  warm:     { name: '护眼暖纸',     kind: 'warm',  bg: '#f7f5f0', panel: '#efebe2', panel2: '#ffffff', hover: '#e7e1d5', line: '#e4ded2', line2: '#d2cab9', ink: '#37352f', ink2: '#49453d', ink3: '#5e594f' },
  midnight: { name: '午夜深蓝',     kind: 'dark',  bg: '#0b101b', panel: '#101726', panel2: '#162033', hover: '#1d2a42', line: '#202d47', line2: '#2c3e61', ink: '#edf2fb', ink2: '#aebdd6', ink3: '#889bba' },
  forest:   { name: '松石墨绿',     kind: 'dark',  bg: '#0d1412', panel: '#121c18', panel2: '#172420', hover: '#1f302a', line: '#233730', line2: '#2e483f', ink: '#eaf3ee', ink2: '#a8bfb4', ink3: '#849f92' },
};
function _hexRgb(h) {
  const m = /^#?([0-9a-f]{6})$/i.exec((h || '').trim());
  if (!m) return null;
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function _rgbHex(rgb) {
  return '#' + rgb.map((c) => Math.max(0, Math.min(255, Math.round(c))).toString(16).padStart(2, '0')).join('');
}
function _mix(rgb, target, w) {
  return _rgbHex(rgb.map((c, i) => Math.round(c * (1 - w) + target[i] * w)));
}
function _relLum(rgb) {
  const lin = rgb.map((c) => {
    const s = c / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}
function _contrast(rgb1, rgb2) {
  const l1 = _relLum(rgb1), l2 = _relLum(rgb2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}
function _ensureContrast(seedHex, surfaceHexes, darkText, minRatio) {
  let fg = _hexRgb(seedHex) || (darkText ? [24, 28, 32] : [242, 244, 248]);
  const target = darkText ? [0, 0, 0] : [255, 255, 255];
  const surfaces = surfaceHexes.map(_hexRgb).filter(Boolean);
  for (let step = 0; step < 36; step++) {
    if (surfaces.every((s) => _contrast(fg, s) >= minRatio)) break;
    fg = fg.map((c, i) => {
      const nxt = Math.round(c * 0.80 + target[i] * 0.20);
      if (nxt === c && c !== target[i]) return c < target[i] ? Math.min(target[i], c + 2) : Math.max(target[i], c - 2);
      return nxt;
    });
  }
  return _rgbHex(fg);
}
function applyVars(v, kind, isCustom) {
  const r = document.documentElement.style;
  for (const k of ['bg','panel','panel2','hover','line','line2','ink','ink2','ink3']) {
    if (v[k]) r.setProperty('--' + k, v[k]);
  }
  if (isCustom) {
    if (v.accent) r.setProperty('--accent', v.accent);
    if (v.glassTop) r.setProperty('--glass-top', v.glassTop);
    if (v.glassBot) r.setProperty('--glass-bot', v.glassBot);
    if (v.glassPop) r.setProperty('--glass-pop', v.glassPop);
    if (v.sideBg) r.setProperty('--side-bg', v.sideBg);
  } else {
    for (const k of ['--accent','--glass-top','--glass-bot','--glass-pop','--side-bg']) {
      r.removeProperty(k);
    }
  }
  document.documentElement.dataset.kind = kind || v.kind || 'dark';
}
function applyTheme(id, customHex, fromServer) {
  if (id === 'custom' && customHex) {
    const rgb = _hexRgb(customHex);
    if (!rgb) { toast('请输入合法的 6 位十六进制颜色，如 #f5f2eb'); return; }
    const lum = _relLum(rgb);
    // WCAG 中性分界线 L=0.179：高于 0.179 时黑字对比度必优于白字
    const isLight = lum > 0.179;
    const bgHex = _rgbHex(rgb);
    let panelHex, panel2Hex, hoverHex, lineHex, line2Hex;
    if (isLight) {
      // 中亮度色（如 #84948C，L=0.28）表面适度提亮，高亮度色（L>0.65）侧栏轻压暗、卡片提亮
      panelHex = lum < 0.55 ? _mix(rgb, [255, 255, 255], 0.14) : _mix(rgb, [0, 0, 0], 0.045);
      panel2Hex = lum < 0.55 ? _mix(rgb, [255, 255, 255], 0.28) : _mix(rgb, [255, 255, 255], 0.60);
      hoverHex = lum < 0.55 ? _mix(rgb, [255, 255, 255], 0.20) : _mix(rgb, [0, 0, 0], 0.08);
      lineHex = _mix(rgb, [0, 0, 0], 0.16);
      line2Hex = _mix(rgb, [0, 0, 0], 0.26);
    } else {
      // 接近中灰的暗色（0.08 < L <= 0.179）表面向暗收敛，避免卡片变亮破坏白字对比度
      panelHex = lum > 0.08 ? _mix(rgb, [0, 0, 0], 0.15) : _mix(rgb, [255, 255, 255], 0.05);
      panel2Hex = lum > 0.08 ? _mix(rgb, [0, 0, 0], 0.24) : _mix(rgb, [255, 255, 255], 0.09);
      hoverHex = lum > 0.08 ? _mix(rgb, [0, 0, 0], 0.10) : _mix(rgb, [255, 255, 255], 0.14);
      lineHex = _mix(rgb, [255, 255, 255], 0.16);
      line2Hex = _mix(rgb, [255, 255, 255], 0.25);
    }
    const surfaces = [bgHex, panelHex, panel2Hex];
    const inkHex = _ensureContrast(isLight ? '#121519' : '#f4f6fa', surfaces, isLight, 7.0);
    const ink2Hex = _ensureContrast(isLight ? '#2d333b' : '#c6ceda', surfaces, isLight, 5.4);
    const ink3Hex = _ensureContrast(isLight ? '#48505c' : '#96a0b0', surfaces, isLight, 4.55);
    const accentHex = _ensureContrast(isLight ? '#305d62' : '#9bcac8', surfaces, isLight, 4.55);
    const pRgb = _hexRgb(panelHex), p2Rgb = _hexRgb(panel2Hex);
    const t = {
      bg: bgHex, panel: panelHex, panel2: panel2Hex,
      hover: hoverHex, line: lineHex, line2: line2Hex,
      ink: inkHex, ink2: ink2Hex, ink3: ink3Hex, accent: accentHex,
      glassTop: `rgba(${pRgb[0]},${pRgb[1]},${pRgb[2]},0.84)`,
      glassBot: `rgba(${p2Rgb[0]},${p2Rgb[1]},${p2Rgb[2]},0.90)`,
      glassPop: `rgba(${p2Rgb[0]},${p2Rgb[1]},${p2Rgb[2]},0.94)`,
      sideBg: `linear-gradient(180deg,${panelHex} 0%,${_mix(pRgb, isLight ? [0,0,0] : [0,0,0], 0.04)} 100%)`,
    };
    applyVars(t, isLight ? 'light' : 'dark', true);
    localStorage.setItem('ac_theme', 'custom');
    localStorage.setItem('ac_custom_bg', t.bg);
    if (!fromServer) saveServerPrefs({ theme: 'custom', customBg: t.bg });
  } else {
    const tid = THEMES[id] ? id : 'dark';
    const t = THEMES[tid];
    applyVars(t, t.kind, false);
    localStorage.setItem('ac_theme', tid);
    if (!fromServer) saveServerPrefs({ theme: tid });
  }
  if ($('#themeMask').classList.contains('show')) renderThemeModal();
}
function applyCustomBg() {
  const hex = ($('#customBgHex').value || $('#customBgPicker').value || '').trim();
  applyTheme('custom', hex);
  toast('已应用并永久保存自定义背景色');
}
function applyFontSize(px, fromServer) {
  const n = Math.max(12, Math.min(20, Number(px) || 14));
  document.body.style.fontSize = n + 'px';
  localStorage.setItem('ac_fontsize', String(n));
  if (!fromServer) saveServerPrefs({ fontSize: n });
  if ($('#themeMask').classList.contains('show')) renderThemeModal();
}
function applyUiZoom(pct, fromServer) {
  const n = Math.max(70, Math.min(150, Math.round((Number(pct) || 100) / 5) * 5));
  document.documentElement.style.zoom = n === 100 ? '' : (n + '%');
  localStorage.setItem('ac_zoom', String(n));
  syncViewportMode();
  if (!fromServer) saveServerPrefs({ uiZoom: n });
  if ($('#themeMask').classList.contains('show')) renderThemeModal();
}
function initAppearance() {
  const t = localStorage.getItem('ac_theme');
  if (t === 'custom') {
    const h = localStorage.getItem('ac_custom_bg');
    if (h) applyTheme('custom', h);
  } else if (t && THEMES[t] && t !== 'dark') {
    applyTheme(t);
  }
  const fs = localStorage.getItem('ac_fontsize');
  if (fs && fs !== '14') applyFontSize(fs);
  const zm = localStorage.getItem('ac_zoom');
  if (zm && zm !== '100') applyUiZoom(zm, true);
}
function openSettingsModal(tab) {
  rememberModalFocus();
  renderThemeModal();
  switchSetTab(tab || 1);
  $('#themeMask').classList.add('show');
}
function openThemeModal() { openSettingsModal(1); }
function switchSetTab(n) {
  for (let i = 1; i <= 5; i++) {
    const t = $('#stTab' + i), p = $('#stPane' + i);
    if (t) t.classList.toggle('active', i === n);
    if (p) p.classList.toggle('show', i === n);
  }
  if (n === 4) desktopUpdateAction('status');
  if (n === 5) window.showSecurityCenter();
}
function applyBubbleWidth(px) {
  const n = Math.max(480, Math.min(1600, Number(px) || 660));
  setUiPref('bubbleWidth', n);
  if ($('#themeMask').classList.contains('show')) renderThemeModal();
}
function toggleTTSFromSettings(on) {
  localStorage.setItem('ac_tts', on ? '1' : '0');
  updateTTSBtn();
  if (!on && window.speechSynthesis) speechSynthesis.cancel();
  toast(on ? '已开启语音播报' : '已关闭语音播报');
}
function renderThemeModal() {
  const cur = localStorage.getItem('ac_theme') || 'dark';
  $('#themeSwatches').innerHTML = Object.entries(THEMES).map(([id, t]) =>
    `<div class="swatch ${cur === id ? 'active' : ''}" data-ac-click="applyThemePreset" data-ac-click-0="${esc(JSON.stringify(id))}"><i style="background:linear-gradient(135deg,${t.bg} 52%,${t.panel2} 52%)"></i><span>${t.name}</span></div>`
  ).join('');
  const curBg = cur === 'custom' ? (localStorage.getItem('ac_custom_bg') || '#0e1013') : (THEMES[cur] || THEMES.dark).bg;
  $('#customBgPicker').value = curBg;
  $('#customBgHex').value = curBg;
  const fs = localStorage.getItem('ac_fontsize') || '14';
  $('#fontSizeRow').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.fs === fs));
  const zm = String(Number(localStorage.getItem('ac_zoom')) || 100);
  if ($('#uiZoomRow')) $('#uiZoomRow').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.zm === zm));
  if ($('#uiZoomSlider')) $('#uiZoomSlider').value = zm;
  if ($('#uiZoomVal')) $('#uiZoomVal').textContent = zm + '%';
  const bw = String(uiPrefs.bubbleWidth || 660);
  if ($('#bubbleWidthRow')) {
    $('#bubbleWidthRow').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.bw === bw));
  }
  if ($('#setCrispFont')) $('#setCrispFont').checked = uiPrefs.crispFont !== false;
  if ($('#setFlashMention')) $('#setFlashMention').checked = uiPrefs.flashOnMention !== false;
  if ($('#setSoundMention')) $('#setSoundMention').checked = uiPrefs.soundOnMention !== false;
  if ($('#setShowDoneBar')) $('#setShowDoneBar').checked = uiPrefs.showDoneBar !== false;
  if ($('#setTtsOn')) $('#setTtsOn').checked = localStorage.getItem('ac_tts') === '1';
  if ($('#setSendKey')) $('#setSendKey').value = uiPrefs.sendKey || 'enter';
  if ($('#setCloseToTray')) $('#setCloseToTray').value = uiPrefs.closeToTray === false ? 'exit' : 'tray';
}
$('#customBgPicker').addEventListener('input', (e) => { $('#customBgHex').value = e.target.value; applyTheme('custom', e.target.value); });

function insertMention(name) {
  const ta = $('#input');
  const s = ta.selectionStart ?? ta.value.length;
  const e = ta.selectionEnd ?? ta.value.length;
  const before = ta.value.slice(0, s);
  const after = ta.value.slice(e);
  const pad = before && !/\s$/.test(before) ? ' ' : '';
  const ins = `${pad}@${name} `;
  ta.value = before + ins + after;
  const pos = before.length + ins.length;
  ta.focus();
  ta.setSelectionRange(pos, pos);
  autoGrow(ta);
  hideAtPop();
}

function hideAtPop() {
  const pop = $('#atPop');
  if (pop) pop.classList.remove('show');
  atMatches = [];
}

function updateAtPop() {
  const ta = $('#input');
  const pos = ta.selectionStart ?? ta.value.length;
  const before = ta.value.slice(0, pos);
  const m = before.match(/(?:^|\s)@([^\s@]*)$/);
  if (!m) { hideAtPop(); return; }
  const q = m[1].toLowerCase();
  const list = (state.members || []).map((a, i) => ({ num: String(i + 1), name: a.name, role: a.role || '' }));
  list.push({ num: '*', name: 'all', role: '全体（慎用）' });
  atMatches = list.filter((x) => !q || x.name.toLowerCase().includes(q) || x.num === q);
  if (!atMatches.length) { hideAtPop(); return; }
  atIdx = Math.min(atIdx, atMatches.length - 1);
  const pop = $('#atPop');
  pop.innerHTML = atMatches.map((x, i) =>
    `<div class="atitem ${i === atIdx ? 'active' : ''}" data-ac-mousedown="pickAtOnMousedown" data-ac-mousedown-0="${i}">
      <span class="an">${esc(x.num)}</span><b>@${esc(x.name)}</b><span class="ar">${esc(x.role)}</span>
    </div>`).join('');
  pop.classList.add('show');
}

function pickAt(i) {
  const item = atMatches[i];
  if (!item) return;
  const ta = $('#input');
  const pos = ta.selectionStart ?? ta.value.length;
  const before = ta.value.slice(0, pos);
  const after = ta.value.slice(pos);
  const replaced = before.replace(/@([^\s@]*)$/, `@${item.name} `);
  ta.value = replaced + after;
  ta.focus();
  ta.setSelectionRange(replaced.length, replaced.length);
  autoGrow(ta);
  hideAtPop();
}

/* ---------- 成员挂机 / 模型指挥 / Token 防失控总控台 ---------- */
let brAgentId = null;

function onChipClick(e, aid) {
  const a = state.members.find((x) => x.id === aid);
  if (!a) return;
  if (e.shiftKey) { insertMention(a.name); return; }
  const st = (a.liveness && a.liveness.state) || (a.online ? 'online' : 'offline');
  if (st === 'offline' || st === 'exited' || st === 'stalled') {
    wakeAgent(aid);
    return;
  }
  openBridgeModal(aid);
}

async function wakeAgent(aid) {
  if (!aid || !currentRoom) return;
  try {
    const r = await api('/api/human/agents/wake', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentId: aid }),
    });
    // 后端已在切换窗口前写入 Windows 系统剪贴板；若未写则前端兜底复制
    if (r.wakePrompt && !r.clipboardWritten) copyTextRaw(r.wakePrompt, r.message || '已复制唤醒指令');
    else toast(r.message || '已将唤醒指令写入剪贴板并切换窗口');
    refresh();
  } catch (e) { toast('唤醒失败：' + e.message); }
}

async function probeCurrentAgent() {
  if (!brAgentId || !currentRoom) return;
  try {
    const r = await api('/api/human/agents/probe', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentId: brAgentId }),
    });
    const lv = r.liveness || {};
    toast(`🔍 体检结果：${lv.label || '未知'}（${lv.detail || '无详情'}）`);
    refresh();
  } catch (e) { toast('体检失败：' + e.message); }
}

let roomPauseBusy = false;
async function toggleRoomPause() {
  if (!currentRoom || roomPauseBusy) return;
  roomPauseBusy = true;
  const targetPaused = !state.roomPaused;
  const rpb = $('#roomPauseBtn');
  // 乐观更新按钮状态，防止多次点击
  state.roomPaused = targetPaused;
  if (rpb) {
    rpb.dataset.paused = String(targetPaused);
    rpb.innerHTML = `${ico(targetPaused ? 'play' : 'pause')}<span class="lbl">${targetPaused ? '恢复' : '暂停'}</span>`;
    rpb.className = targetPaused ? 'danger' : 'ghost';
    rpb.disabled = true;
  }
  try {
    const r = await api('/api/human/rooms/pause', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, paused: targetPaused }),
    });
    state.roomPaused = !!r.roomPaused;
    toast(r.roomPaused ? '⏸ 已暂停当前对话参与对象' : '▶ 已恢复当前对话');
    await refresh();
  } catch (e) {
    state.roomPaused = !targetPaused;
    if (rpb) rpb.dataset.paused = '';
    toast('操作失败：' + e.message);
    refresh();
  } finally {
    roomPauseBusy = false;
    if (rpb) rpb.disabled = false;
  }
}

async function openTokenMonitorApp() {
  try {
    const r = await api('/api/human/token-monitor/open', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    toast(r.ok ? '已打开 Token Monitor' : (r.message || '未找到 Token Monitor'));
  } catch (e) { toast('打开失败：' + e.message); }
}

function shortAccessLabel(m) {
  const e = m.access || {};
  if (m.listenMode === 'window_push') return 'B · ' + (e.boundClient ? e.boundClient : (m.clientType || '桌面窗口'));
  if (m.listenMode === 'long_poll') return 'C · ' + (e.reportedModel ? e.reportedModel : '长轮询');
  if (m.listenMode !== 'headless_cli') return '待确认';
  return 'A · ' + (m.cliModel || 'CLI 自动');
}

function accessSummary(m) {
  const e = m.access || {};
  const when = ts => ts ? new Date(ts).toLocaleString() : '暂无记录';
  if (m.listenMode === 'window_push') return 'B · ' + (m.clientType || '未指定客户端') +
    ' · ' + (e.boundClient ? '绑定 ' + e.boundClient : '未绑定窗口') +
    ' · ' + (e.terminal ? '终端回帖' : '人工代传') + ' · 模型由外部客户端选择 · 最近成功代传 ' + when(e.lastRelayAt);
  if (m.listenMode === 'long_poll') return 'C · ' + (e.reportedModel ? '最近上报 ' + e.reportedModel : '模型未上报') +
    ' · 连接 ' + when(e.lastConnectedAt) + ' · 领单 ' + when(e.lastClaimAt) + ' · 成功回传 ' + when(e.lastReplyAt);
  if (m.listenMode !== 'headless_cli') return '接入方式待确认';
  return modeAModel(m) + ' · ' + (m.bridge?.running ? '桥运行中 · ' : '') +
    (e.cliStatus || (e.cliFound ? 'CLI 已定位，未试启动' : 'CLI 未找到或未配置')) + ' · ' + (e.listSource || '模型列表') + ' · 刷新 ' + when(e.checkedAt) +
    ' · 上次成功回报 ' + (e.successModel ? e.successModel + ' ' + when(e.successAt) : '暂无模型证据');
}

function modeAModel(member) {
  if (member.listenMode !== 'headless_cli') return '';
  if (!member.cliModel) return 'A · 模型由 CLI 决定';
  const source = { runtime: '调用模型', configured: '指定模型', local: '本机默认模型' };
  return `A · ${source[member.cliModelSource] || '模型'} ${member.cliModel}`;
}


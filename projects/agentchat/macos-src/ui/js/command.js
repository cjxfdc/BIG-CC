function buildCommandItems(query) {
  const q = String(query || '').trim().toLowerCase();
  const hit = (s) => !q || String(s || '').toLowerCase().includes(q);
  const out = [];
  const actions = [
    { sec: '快捷操作', icon: 'spark', label: '发起多 Agent 协作向导', sub: '新建空间并选配团队', kbd: '', run: () => openWizard() },
    { sec: '快捷操作', icon: 'bolt', label: '一键配齐本群本机 AI 团队', sub: '保留已有角色，新增只读成员按需启动', kbd: '', run: () => quickSetupTeam('standard') },
    { sec: '快捷操作', icon: 'plus', label: '新建空白空间', sub: '快速创建群聊', kbd: 'Ctrl+N', run: () => openNewRoom() },
    { sec: '快捷操作', icon: 'grid', label: '跨空间任务总览', sub: '查看全部进行中与待处理', kbd: 'Ctrl+Shift+W', run: () => openWorkboard() },
    { sec: '快捷操作', icon: 'bell', label: '待我处理', sub: '处理拍板、代传与接入提醒', kbd: 'Ctrl+Shift+I', run: () => openInbox() },
    { sec: '快捷操作', icon: 'grid', label: '协作中心 · Matrix', sub: '项目矩阵与流程模板', kbd: 'Ctrl+Shift+M', run: () => openMatrix() },
    { sec: '快捷操作', icon: 'award', label: '本空间成果与拍板', sub: '查看版本对比与审批', kbd: '', run: () => openArtifacts() },
    { sec: '快捷操作', icon: 'tasks', label: '切换动态任务侧栏', sub: '增删并派发群内任务', kbd: 'Ctrl+Shift+T', run: () => toggleDrawer() },
    { sec: '快捷操作', icon: 'userplus', label: '邀请 Agent 进群', sub: '新增本空间成员', kbd: '', run: () => openInvite() },
    { sec: '快捷操作', icon: 'link', label: '发起串行接力流水线', sub: '按顺序接棒更省 Token', kbd: '', run: () => openPipeModal() },
    { sec: '快捷操作', icon: 'cut', label: '阶段归档（上下文截断）', sub: '浓缩结论省 Token', kbd: '', run: () => openCpModal() },
    { sec: '快捷操作', icon: 'search', label: '搜索本群全部历史', sub: '检索超过 300 条消息', kbd: 'Ctrl+K', run: () => openSearchModal() },
    { sec: '快捷操作', icon: 'folder', label: '管理空间映射目录', sub: '绑定本机项目目录', kbd: '', run: () => openDirModal() },
    { sec: '快捷操作', icon: 'bolt', label: '本群 Token 与进程监控', sub: '查看用量与自动值守状态', kbd: '', run: () => openGuardModal() },
    { sec: '快捷操作', icon: 'link', label: '远程手机控制设置', sub: '扫码配对与权限管理', kbd: '', run: () => openMobileAdmin() },
    { sec: '快捷操作', icon: 'palette', label: '切换深色 / 浅色主题', sub: '立即切换明暗外观', kbd: '', run: () => { const cur = localStorage.getItem('ac_theme') || 'dark'; applyTheme(cur === 'light' ? 'dark' : 'light'); toast(cur === 'light' ? '已切换至 macOS 深空黑' : '已切换至 macOS 银白'); } },
    { sec: '快捷操作', icon: 'shield', label: '打开安全中心', sub: '桌面会话、私网设备、Agent 权限与安全记录', kbd: '', run: () => openSettingsModal(5) },
    { sec: '快捷操作', icon: 'gear', label: '打开偏好设置', sub: '主题、字体、通知与更新', kbd: '', run: () => openSettingsModal() },
  ];
  for (const r of (state.rooms || [])) {
    if (hit(r.name + ' ' + (r.groupName || '') + ' ' + (r.topic || ''))) {
      out.push({
        sec: '切换空间', icon: 'panel',
        label: r.name,
        sub: [r.groupName, r.statusInfo?.label, r.archived ? '已归档' : ''].filter(Boolean).join(' · '),
        kbd: r.id === currentRoom ? '当前' : '',
        run: () => switchRoom(r.id),
      });
    }
  }
  for (const m of (state.members || [])) {
    if (hit(m.name + ' ' + (m.role || ''))) {
      out.push({
        sec: '本群成员', icon: 'bot',
        label: `@${m.name}`,
        sub: m.role || '点名并聚焦输入框',
        kbd: '点名',
        run: () => insertMention(m.name),
      });
    }
  }
  for (const a of actions) {
    if (hit(a.label + ' ' + a.sub + ' ' + a.kbd)) out.push(a);
  }
  return out.slice(0, 24);
}

function renderCmdList() {
  const box = $('#cmdList');
  if (!box) return;
  cmdItems = buildCommandItems($('#cmdInput')?.value || '');
  if (cmdIdx >= cmdItems.length) cmdIdx = 0;
  if (!cmdItems.length) {
    box.innerHTML = '<div class="empty" style="margin:24px 0">没有匹配的空间、成员或操作</div>';
    return;
  }
  let lastSec = '', html = '';
  cmdItems.forEach((it, idx) => {
    if (it.sec !== lastSec) {
      lastSec = it.sec;
      html += `<div class="cmd-sec">${esc(it.sec)}</div>`;
    }
    html += `<div class="cmd-item${idx === cmdIdx ? ' active' : ''}" data-cmd-idx="${idx}" data-ac-mouseenter="highlightCmdItem" data-ac-mouseenter-0="${idx}" data-ac-click="runCmdItem" data-ac-click-0="${idx}">${ico(it.icon)}<span>${esc(it.label)}</span>${it.sub ? `<span class="cm-sub">${esc(it.sub)}</span>` : ''}${it.kbd ? `<kbd>${esc(it.kbd)}</kbd>` : ''}</div>`;
  });
  box.innerHTML = html;
}

function highlightCmd() {
  document.querySelectorAll('#cmdList .cmd-item').forEach((el, i) => {
    el.classList.toggle('active', i === cmdIdx);
  });
}

function openCommandPalette() {
  rememberModalFocus();
  const mask = $('#cmdMask');
  const inp = $('#cmdInput');
  if (!mask || !inp) return;
  cmdIdx = 0;
  inp.value = '';
  mask.classList.add('show');
  renderCmdList();
  setTimeout(() => inp.focus(), 20);
}

function closeCommandPalette() {
  const mask = $('#cmdMask');
  if (mask) mask.classList.remove('show');
}

function runCmdItem(idx) {
  const it = cmdItems[idx];
  closeCommandPalette();
  if (it && typeof it.run === 'function') it.run();
}

$('#cmdInput')?.addEventListener('input', () => { cmdIdx = 0; renderCmdList(); });
$('#cmdInput')?.addEventListener('keydown', (e) => {
  if (e.key === 'ArrowDown') { e.preventDefault(); cmdIdx = (cmdIdx + 1) % Math.max(1, cmdItems.length); highlightCmd(); document.querySelector('#cmdList .cmd-item.active')?.scrollIntoView({ block: 'nearest' }); }
  else if (e.key === 'ArrowUp') { e.preventDefault(); cmdIdx = (cmdIdx - 1 + Math.max(1, cmdItems.length)) % Math.max(1, cmdItems.length); highlightCmd(); document.querySelector('#cmdList .cmd-item.active')?.scrollIntoView({ block: 'nearest' }); }
  else if (e.key === 'Enter') { e.preventDefault(); runCmdItem(cmdIdx); }
});

function switchRelativeRoom(delta) {
  const list = (state.rooms || []).filter((r) => !r.archived);
  if (list.length < 2) return;
  const i = list.findIndex((r) => r.id === currentRoom);
  const next = list[(i + delta + list.length) % list.length];
  if (next) switchRoom(next.id);
}

document.addEventListener('keydown', (e) => {
  if (e.ctrlKey && !e.altKey && (e.key === 'p' || e.key === 'P')) { e.preventDefault(); openCommandPalette(); return; }
  if (e.ctrlKey && e.shiftKey && !e.altKey && (e.key === 't' || e.key === 'T')) { e.preventDefault(); toggleDrawer(); return; }
  if (e.ctrlKey && e.shiftKey && !e.altKey && (e.key === 'w' || e.key === 'W')) { e.preventDefault(); openWorkboard(); return; }
  if (e.ctrlKey && e.shiftKey && !e.altKey && (e.key === 'i' || e.key === 'I')) { e.preventDefault(); openInbox(); return; }
  if (e.ctrlKey && e.shiftKey && !e.altKey && (e.key === 'm' || e.key === 'M')) { e.preventDefault(); openMatrix(); return; }
  if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowDown') { e.preventDefault(); switchRelativeRoom(1); return; }
  if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowUp') { e.preventDefault(); switchRelativeRoom(-1); return; }
  if (!e.ctrlKey && !e.altKey && !e.metaKey && e.key === '/' && !e.target?.closest('input,textarea,select,[contenteditable]') && !document.querySelector('.mask.show,dialog[open]')) {
    e.preventDefault();
    $('#input')?.focus();
    return;
  }
  if (e.ctrlKey && !e.altKey && (e.key === 'n' || e.key === 'N')) { e.preventDefault(); openNewRoom(); }
  if (e.ctrlKey && !e.altKey && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); openSearchModal(); }
  if (e.ctrlKey && !e.altKey && (e.key === '=' || e.key === '+')) {
    e.preventDefault();
    const cur = Number(localStorage.getItem('ac_zoom')) || 100;
    const nxt = Math.min(150, cur + 5);
    applyUiZoom(nxt);
    toast(`缩放：${nxt}%`);
  }
  if (e.ctrlKey && !e.altKey && e.key === '-') {
    e.preventDefault();
    const cur = Number(localStorage.getItem('ac_zoom')) || 100;
    const nxt = Math.max(70, cur - 5);
    applyUiZoom(nxt);
    toast(`缩放：${nxt}%`);
  }
  if (e.ctrlKey && !e.altKey && e.key === '0') {
    e.preventDefault();
    applyUiZoom(100);
    toast('缩放已重置：100%');
  }
  if (e.altKey && !e.ctrlKey && !e.metaKey && e.key >= '1' && e.key <= '9') {
    const idx = Number(e.key) - 1;
    const m = (state.members || [])[idx];
    if (m) { e.preventDefault(); insertMention(m.name); }
  }
  if (e.key === 'Escape') {
    if ($('#cmdMask')?.classList.contains('show')) { closeCommandPalette(); return; }
    hideCtx();
    hideAtPop();
    closeMoreMenu();
    closeMembersPop();
    closeQuickAtPop();
    closeSideDrawer();
    if (!document.querySelector('.mask.show')) toggleTeamPanel(false);
    if (drawerOpen) toggleDrawer();
    closeAll();
  }
});

/* ---------- 二期（模式 B）桌面窗口提醒条、窗口绑定与人工操作 ---------- */
let pushCache = { roomId: '', snapshotSeq: 0, pendingItems: [], unknownItems: [] };
const lastPushSnapByRoom = {};
const pushOpIdCache = {};
let desktopWindowsCache = [];

function _pushOpIdFor(item) {
  const k = `${item.jobId}|${item.dispatchGen}|${item.memberConfigVer}`;
  if (!pushOpIdCache[k]) {
    pushOpIdCache[k] = 'op_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  }
  return pushOpIdCache[k];
}

async function loadPushList() {
  if (!currentRoom) return;
  const reqRoom = currentRoom;
  const reqGen = roomReqGen;
  try {
    const data = await api('/api/human/push/list', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: reqRoom }),
    });
    if (reqGen !== roomReqGen || reqRoom !== currentRoom || data.roomId !== currentRoom) return;
    const prevSeq = lastPushSnapByRoom[reqRoom] || 0;
    if ((data.snapshotSeq || 0) < prevSeq) return;
    lastPushSnapByRoom[reqRoom] = data.snapshotSeq || 0;
    pushCache = data;
    renderPushReminderBar();
  } catch (e) { /* 静默 */ }
}

function renderPushReminderBar() {
  const bar = $('#pushReminderBar');
  if (!bar) return;
  const items = pushCache.pendingItems || [];
  if (!items.length || pushCache.roomId !== currentRoom) {
    bar.style.display = 'none';
    bar.innerHTML = '';
    return;
  }
  const subLabel = {
    '': '待提醒',
    payload_issued: '已生成指令',
    copy_failed: '复制失败（可重试）',
    copied_waiting_human: '已复制，待贴入窗口',
    user_marked_sent: '已贴入发送，等待回传',
    awaiting_human_body: '待人工补交外部正文',
  };
  bar.style.display = 'block';
  bar.innerHTML = `<div style="display:flex;flex-direction:column;gap:6px">` +
    `<div style="font-weight:600;color:var(--accent)">🪟 模式 B 桌面窗口待办（${items.length} 条 · 零模拟按键，请核对目标对话标签页后手动粘贴）</div>` +
    items.map((it, idx) => {
      const stTxt = subLabel[it.subState || ''] || it.subState || '待处理';
      const noTermTag = !it.hasTerminal ? '<span style="color:var(--warn,#f59e0b);margin-left:4px">[无终端 · 待人工回传]</span>' : '';
      const expTag = it.tokenExpired ? '<span style="color:#ef4444;margin-left:4px">[凭据已过期]</span>' : '';
      return `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:4px 8px;border-radius:6px;background:rgba(127,127,127,.07)">
        <b>${esc(it.agentName)}</b>
        ${it.collaborationKind === 'plan' ? '<span class="roletag">牵头拟分工</span>' : (it.collaborationKind === 'discussion' ? '<span class="roletag">讨论发言</span>' : '')}
        <span style="opacity:.75">[${esc(stTxt)}]${noTermTag}${expTag}</span>
        <span style="opacity:.7;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.triggerText || '')}</span>
        <span style="margin-left:auto;display:inline-flex;gap:4px;flex-wrap:wrap">
          <button style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushCopyItem" data-ac-click-0="${idx}">📋 复制指令</button>
          <button style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushFocusItem" data-ac-click-0="${idx}">🪟 定位窗口</button>
          ${it.attemptId ? `<button style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushMarkSentItem" data-ac-click-0="${idx}">✓ 已发送</button>` : ''}
          ${(it.attemptId && it.hasTerminal) ? `<button style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushRenewItem" data-ac-click-0="${idx}">🔑 续期</button>` : ''}
          ${(it.attemptId && it.subState !== 'awaiting_human_body') ? `<button style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushConfirmExternalItem" data-ac-click-0="${idx}">✅ 确认外部完成</button>` : ''}
          ${(it.attemptId && it.subState === 'awaiting_human_body') ? `<button class="primary" style="height:24px;padding:0 8px;font-size:11px" data-ac-click="pushSubmitBodyItem" data-ac-click-0="${idx}">📝 补交外部正文</button>` : ''}
          <button class="ghost" style="height:24px;padding:0 7px;font-size:11px" data-ac-click="pushDismissItem" data-ac-click-0="${idx}">✕</button>
        </span>
      </div>`;
    }).join('') + `</div>`;
  if (typeof follow !== 'undefined' && !follow.held && !window.workbenchHistory && typeof feedNode !== 'undefined') {
    feedNode.scrollTop = feedNode.scrollHeight;
  }
}

async function pushCopyItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it) return;
  const opId = it.opId || _pushOpIdFor(it);
  try {
    const r = await api('/api/human/push/execute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId,
        expectedDispatchGen: it.dispatchGen,
        attemptId: it.attemptId || '',
        opId, memberConfigVer: it.memberConfigVer, action: 'copy',
      }),
    });
    let copyOk = false;
    let copyErr = '';
    try {
      await navigator.clipboard.writeText(r.promptText || '');
      copyOk = true;
    } catch (ce) {
      copyOk = false;
      copyErr = String(ce && ce.message || 'clipboard_denied');
    }
    await api('/api/human/push/ack-copy', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, attemptId: r.attemptId,
        opId, memberConfigVer: it.memberConfigVer, ok: copyOk, error: copyErr,
      }),
    });
    if (copyOk) {
      toast(`已复制「${it.agentName}」单次任务指令，请切到目标窗口核对对话后按 Ctrl+V 粘贴`);
    } else {
      window.prompt('剪贴板写入被占用，请手动全选复制以下指令：', r.promptText || '');
    }
    await loadPushList();
  } catch (e) { toast('复制指令失败：' + e.message); await loadPushList(); }
}

async function pushFocusItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it) return;
  try {
    const r = await api('/api/human/push/execute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, agentId: it.agentId,
        memberConfigVer: it.memberConfigVer, action: 'focus',
      }),
    });
    toast(r.notice || '已定位目标窗口，请核对正确对话后手动粘贴');
  } catch (e) { toast('定位窗口失败：' + e.message); }
}

async function pushMarkSentItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it || !it.attemptId) return;
  try {
    await api('/api/human/push/execute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, attemptId: it.attemptId,
        memberConfigVer: it.memberConfigVer, action: 'mark_sent',
      }),
    });
    toast('已标注为「已贴入发送」');
    await loadPushList();
  } catch (e) { toast('标注失败：' + e.message); }
}

async function pushRenewItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it || !it.attemptId) return;
  const renewOpId = 'rn_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  try {
    const r = await api('/api/human/push/execute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, attemptId: it.attemptId,
        expectedTokenVer: it.tokenVer || 1, renewOpId,
        memberConfigVer: it.memberConfigVer, action: 'renew_token',
      }),
    });
    try { await navigator.clipboard.writeText(r.tokenUpdateSnippet || r.promptText || ''); } catch (_) {}
    toast(`凭据已续期至 v${r.tokenVer}（旧串已作废），更新段已复制到剪贴板`);
    await loadPushList();
  } catch (e) { toast('续期失败：' + e.message); await loadPushList(); }
}

async function pushConfirmExternalItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it || !it.attemptId) return;
  try {
    const r = await api('/api/human/push/execute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, attemptId: it.attemptId,
        memberConfigVer: it.memberConfigVer, action: 'confirm_external',
        advancePipeline: !it.requiresBody,
      }),
    });
    if (r.subState === 'awaiting_human_body') {
      toast('下游接力依赖答复正文，已转「待人工补交外部正文」，请点击「补交外部正文」');
    } else {
      toast('已确认外部完成（计入人工确认，不计作 Agent 正式回复）');
    }
    await refresh();
  } catch (e) { toast('确认失败：' + e.message); await loadPushList(); }
}

async function pushSubmitBodyItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it || !it.attemptId) return;
  const txt = window.prompt(`请粘贴「${it.agentName}」在外部窗口给出的结论正文（将以人类代传名义落库并推进下一棒）：`, '');
  if (!txt || !txt.trim()) return;
  const opId = 'sb_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  try {
    const submitted = await api('/api/human/push/submit-body', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId, attemptId: it.attemptId,
        opId, memberConfigVer: it.memberConfigVer, text: txt.trim(),
      }),
    });
    toast(submitted.questionOnly ? '问题已登记，仍待正文' : '已代传外部正文');
    await refresh();
  } catch (e) { toast('补交失败：' + e.message); await loadPushList(); }
}

async function pushDismissItem(idx) {
  const it = (pushCache.pendingItems || [])[idx];
  if (!it) return;
  const opId = 'dm_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  try {
    await api('/api/human/push/dismiss', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, jobId: it.jobId,
        expectedDispatchGen: it.dispatchGen,
        attemptId: it.attemptId || '',
        opId, memberConfigVer: it.memberConfigVer,
      }),
    });
    toast('已撤销该条窗口提醒');
    await loadPushList();
  } catch (e) { toast('撤销失败：' + e.message); await loadPushList(); }
}

async function refreshWindowList() {
  try {
    const r = await api('/api/human/windows');
    desktopWindowsCache = r.windows || [];
    const sel = $('#brWinSelect');
    if (sel) {
      sel.innerHTML = `<option value="">-- 选择要绑定的本机桌面窗口（共 ${desktopWindowsCache.length} 个）--</option>` +
        desktopWindowsCache.map((w, i) => `<option value="${i}">[${esc(w.processName)}] ${esc(w.title)}</option>`).join('');
    }
  } catch (e) { toast('枚举窗口失败：' + e.message); }
}

async function bindMemberWindow() {
  if (!currentRoom || !brAgentId) return;
  const sel = $('#brWinSelect');
  const idx = sel && sel.value !== '' ? Number(sel.value) : -1;
  const w = idx >= 0 ? desktopWindowsCache[idx] : null;
  const hint = ($('#brWinHint') && $('#brWinHint').value.trim()) || (w ? w.title.slice(0, 40) : '');
  try {
    await api('/api/human/members/bind-window', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, agentId: brAgentId,
        hwnd: w ? w.hwnd : 0, pid: w ? w.pid : 0,
        procCreateTime: w ? w.procCreateTime : 0,
        processName: w ? w.processName : '',
        titleHint: hint,
      }),
    });
    toast(w ? `已绑定窗口：[${w.processName}] ${w.title.slice(0, 32)}` : '已更新窗口标题线索');
    await refresh();
  } catch (e) { toast('绑定窗口失败：' + e.message); }
}

/* ---------- 角色状态栏自由拖拽调整长短与收起 ---------- */
function applyMembersBarLayout() {
  const sub = $('#headerSub');
  const shell = $('#membersShell');
  const box = $('#members');
  const btn = $('#membersFoldBtn');
  if (!sub || !shell || !box) return;
  const folded = localStorage.getItem('ac_members_bar_fold') === '1';
  sub.classList.toggle('folded', folded);
  if (btn) btn.textContent = folded ? '▾ 展开角色栏' : '▴ 收起角色栏';
  const savedW = Number(localStorage.getItem('ac_members_bar_w') || 0);
  if (savedW >= 140) {
    shell.style.width = savedW + 'px';
  } else {
    shell.style.width = '100%';
  }
  const savedH = Number(localStorage.getItem('ac_members_bar_h') || 0);
  if (savedH >= 28) {
    box.style.maxHeight = savedH + 'px';
    box.classList.toggle('single-row', savedH <= 38);
  } else {
    box.style.maxHeight = '';
    box.classList.remove('single-row');
  }
}

function toggleMembersBarFold() {
  const next = localStorage.getItem('ac_members_bar_fold') === '1' ? '0' : '1';
  localStorage.setItem('ac_members_bar_fold', next);
  applyMembersBarLayout();
}

(function initMembersBarResize() {
  applyMembersBarLayout();
  const rx = $('#membersResizeX');
  const ry = $('#membersResizeY');
  const shell = $('#membersShell');
  const box = $('#members');
  const row = $('#membersRow');
  if (rx && shell && row) {
    rx.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      rx.classList.add('dragging');
      const startX = e.clientX;
      const startW = shell.getBoundingClientRect().width;
      const maxW = Math.max(200, row.getBoundingClientRect().width);
      const onMove = (ev) => {
        const w = Math.round(Math.min(maxW, Math.max(140, startW + (ev.clientX - startX))));
        shell.style.width = w + 'px';
        localStorage.setItem('ac_members_bar_w', String(w));
      };
      const onUp = () => {
        rx.classList.remove('dragging');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    });
    rx.addEventListener('dblclick', () => {
      localStorage.removeItem('ac_members_bar_w');
      applyMembersBarLayout();
    });
  }
  if (ry && box) {
    ry.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      if (localStorage.getItem('ac_members_bar_fold') === '1') {
        localStorage.setItem('ac_members_bar_fold', '0');
        applyMembersBarLayout();
      }
      ry.classList.add('dragging');
      const startY = e.clientY;
      const startH = box.getBoundingClientRect().height || 34;
      const onMove = (ev) => {
        const rawH = startH + (ev.clientY - startY);
        if (rawH < 18) {
          localStorage.setItem('ac_members_bar_fold', '1');
          applyMembersBarLayout();
          return;
        }
        localStorage.setItem('ac_members_bar_fold', '0');
        const h = Math.round(Math.min(260, Math.max(28, rawH)));
        localStorage.setItem('ac_members_bar_h', String(h));
        applyMembersBarLayout();
      };
      const onUp = () => {
        ry.classList.remove('dragging');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    });
    ry.addEventListener('dblclick', () => {
      localStorage.removeItem('ac_members_bar_h');
      localStorage.setItem('ac_members_bar_fold', '0');
      applyMembersBarLayout();
    });
  }
})();

/* ---------- 实时：SSE + 4s 轮询兜底 ---------- */

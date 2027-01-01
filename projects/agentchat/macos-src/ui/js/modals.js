function openBridgeModal(aid) {
  rememberModalFocus();
  const a = state.members.find((x) => x.id === aid);
  if (!a) return;
  brAgentId = aid;
  const br = a.bridge || {};
  const u = ((state.usage && state.usage.byAgent) || {})[aid] || {};
  const cfg = (state.bridgeCfgs && state.bridgeCfgs[aid]) || {};
  $('#brTitle').textContent = `${a.name} · 成员配置`;
  const stStr = br.stopping ? `进程退出中${br.pid ? ' (PID ' + br.pid + ')' : ''}`
    : (br.running ? `运行中${br.pid ? ' (PID ' + br.pid + ')' : ''}${br.busy ? ' · 处理中' : ''}`
      : (br.managed && br.pid ? `进程已退出 (rc=${br.exitCode ?? '-'})` : '未挂机'));
  const pauseNote = (u.paused || state.globalPaused || state.roomPaused) ? ' · 已暂停派发' : '';

  const modelNote = ' · ' + accessSummary(a);
  if (a.listenMode === 'headless_cli' && a.clientType && Date.now() - (a.access?.checkedAt || 0) > 60000) {
    const roomId = currentRoom;
    collaborationJson('/api/human/models/probe', {clientId:a.clientType,roomId,agentId:aid}, AbortSignal.timeout(12000))
      .then(data => {
        if (currentRoom !== roomId || brAgentId !== aid) return;
        const info = {...a.access, checkedAt:data.checkedAt,cliStatus:data.cliStatus,
          listSource:[...new Set(data.models.map(m=>m.source))].join('、') || '无列表'};
        $('#brSub').textContent = $('#brSub').textContent.replace(modelNote, ()=>' · ' + accessSummary({...a,access:info}));
        refresh();
      }).catch(()=>{});
  }
  $('#brSub').textContent = `角色：${a.role || '协作者'}${modelNote} · 状态：${stStr}${pauseNote} · 近1h调用 ${u.callsHour || 0}/${u.maxCallsHour ? u.maxCallsHour : '不限'} · 估算 ${u.tokens || 0} tok（PASS省 ${u.passCount || 0} 次）`;

  const presets = state.bridgePresets || [];
  let defPreset = presets.find((p) => p.id === cfg.preset) || null;
  if (!defPreset && !cfg.cmd) {
    const hint = ((a.clientType || '') + ' ' + (a.name || '')).toLowerCase();
    const wantId = (hint.includes('workbuddy') || hint.includes('codebuddy')) ? 'workbuddy'
      : hint.includes('claude') ? 'claude'
      : hint.includes('grok') ? 'grok'
      : hint.includes('gemini') ? 'gemini'
      : 'codex';
    defPreset = presets.find((p) => p.id === wantId) || presets[0] || null;
  }
  const activePresetId = cfg.preset || (defPreset ? defPreset.id : '');
  $('#brPresets').innerHTML = presets.map((p) =>
    `<button type="button" class="${activePresetId === p.id ? 'sel' : ''}" data-preset-id="${esc(p.id)}" title="${esc(p.note || '')}">${esc(p.name)}</button>`).join('');
  $('#brCmd').value = cfg.cmd || (defPreset ? defPreset.cmd : '');
  $('#brTrigger').value = cfg.trigger || 'mention';
  $('#brCooldown').value = cfg.cooldown ?? 0;
  $('#brHopLimit').value = cfg.hopLimit ?? 0;
  $('#brMaxReply').value = cfg.maxReply ?? 0;
  $('#brMaxCalls').value = u.maxCallsHour ?? 0;
  $('#brMaxTokens').value = u.maxTokensRoom ?? 0;
  $('#brResume').checked = !!cfg.resume;
  if ($('#brListenMode')) $('#brListenMode').value = a.listenMode || 'unconfirmed';
  if ($('#brPushHandoff')) $('#brPushHandoff').value = a.pushHandoff || '';
  if ($('#brPollTimeout')) $('#brPollTimeout').value = String(a.pollTimeout || 55);
  if ($('#brIsLead')) $('#brIsLead').checked = !!a.isLead;
  if ($('#brAllowEdit')) $('#brAllowEdit').checked = !!a.cliAllowEdit;
  if ($('#brAllowExec')) $('#brAllowExec').checked = !!a.cliAllowExec;
  const mOpt = (state.runOptions && state.runOptions[aid]) || {};
  if ($('#brEffort')) $('#brEffort').value = mOpt.effort || '';
  if ($('#brContext')) $('#brContext').value = mOpt.context ? String(mOpt.context) : '';
  if ($('#brContextWindow')) $('#brContextWindow').value = mOpt.contextWindow || '';
  if ($('#brWinHint')) $('#brWinHint').value = a.targetTitleHint || '';
  _populateBridgeModelOptions(a, mOpt.model || '', []);
  refreshBridgeModelCandidates(false);
  $('#brPauseBtn').textContent = u.paused ? '▶ 恢复此Agent' : '⏸ 暂停此Agent';
  $('#brStopBtn').style.display = br.running ? 'inline-block' : 'none';
  $('#brStartBtn').textContent = br.running ? '↻ 重启挂机' : '▶ 启动挂机';
  syncBridgeModeUI();
  switchBridgeTab('access');
  $('#brLog').classList.remove('show');
  $('#brLog').textContent = '';
  $('#bridgeMask').classList.add('show');
}

function switchBridgeTab(tab) {
  const target = tab || 'access';
  document.querySelectorAll('#brTabs [data-brtab]').forEach((btn) => {
    const active = btn.dataset.brtab === target;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.querySelectorAll('#bridgeMask [data-brpane]').forEach((pane) => {
    pane.classList.toggle('active', pane.dataset.brpane === target);
  });
}

function syncBridgeModeUI() {
  const mode = ($('#brListenMode') && $('#brListenMode').value) || 'unconfirmed';
  const show = (id, vis) => {
    const el = document.getElementById(id);
    if (el) el.hidden = !vis;
  };
  show('brModeABox', mode === 'headless_cli');
  show('brWinBindBox', mode === 'window_push');
  show('brPushWrap', mode === 'window_push');
  show('brPollWrap', mode === 'long_poll');
  show('brModeCBox', mode === 'long_poll');
  show('brModeUnconfirmedBox', mode === 'unconfirmed');
  const startBtn = $('#brStartBtn');
  if (startBtn) {
    const a = (state.members || []).find((x) => x.id === brAgentId);
    const running = !!(a && a.bridge && a.bridge.running);
    startBtn.style.display = (mode === 'headless_cli' || running) ? 'inline-flex' : 'none';
  }
}

function selectPreset(pid) {
  const p = (state.bridgePresets || []).find((x) => x.id === pid);
  if (!p) return;
  if (p.cmd) $('#brCmd').value = p.cmd;
  $('#brPresets').querySelectorAll('button').forEach((b) => b.classList.toggle('sel', b.dataset.presetId === p.id));
}
if ($('#brPresets')) {
  $('#brPresets').addEventListener('click', (e) => {
    const b = e.target.closest('[data-preset-id]');
    if (b) selectPreset(b.dataset.presetId);
  });
}

function _populateBridgeModelOptions(member, selectedModel, probedModels) {
  const sel = $('#brModelSelect');
  const cw = $('#brModelCustomWrap');
  const ci = $('#brModelCustom');
  if (!sel) return;
  const seen = new Set();
  const opts = ['<option value="">跟随空间/客户端默认</option>'];
  const addOpt = (id, label) => {
    const clean = String(id || '').trim();
    if (!clean || seen.has(clean)) return;
    seen.add(clean);
    opts.push(`<option value="${esc(clean)}">${esc(label || clean)}</option>`);
  };
  const liveProbed = (probedModels || []).filter((m) => m && m.kind !== 'reference');
  for (const m of (probedModels || [])) {
    const mid = m.id || m.name || '';
    const src = m.source ? `（${m.source}）` : '';
    addOpt(mid, `${mid}${src}`);
  }
  const la = (state.localAgents || []).find((x) => x.id === member?.clientType);
  if (la) {
    if (la.currentModel) addOpt(la.currentModel, `${la.currentModel}（本机默认）`);
    if (!liveProbed.length) {
      for (const c of (la.models || [])) addOpt(c, `${c}（本机候选）`);
    }
  }
  if (member?.model) addOpt(member.model, `${member.model}（成员接入配置）`);
  opts.push('<option value="__custom__">自定义手填模型 ID…</option>');
  sel.innerHTML = opts.join('');
  const cur = String(selectedModel || '').trim();
  if (!cur) {
    sel.value = '';
    if (cw) cw.hidden = true;
    if (ci) ci.value = '';
  } else if (seen.has(cur)) {
    sel.value = cur;
    if (cw) cw.hidden = true;
    if (ci) ci.value = cur;
  } else {
    sel.value = '__custom__';
    if (cw) cw.hidden = false;
    if (ci) ci.value = cur;
  }
  checkBridgeModelCmdConflict();
}

function _currentBridgeModelValue() {
  const sel = $('#brModelSelect');
  if (!sel) return '';
  if (sel.value === '__custom__') return ($('#brModelCustom')?.value || '').trim();
  return (sel.value || '').trim();
}

function onBridgeModelSelectChange() {
  const sel = $('#brModelSelect');
  const cw = $('#brModelCustomWrap');
  const ci = $('#brModelCustom');
  if (!sel) return;
  const isCustom = sel.value === '__custom__';
  if (cw) cw.hidden = !isCustom;
  if (!isCustom && ci) ci.value = sel.value || '';
  if (isCustom && ci) ci.focus();
  checkBridgeModelCmdConflict();
}

function checkBridgeModelCmdConflict() {
  const warn = $('#brModelWarn');
  if (!warn) return;
  const chosen = _currentBridgeModelValue();
  const cmd = ($('#brCmd')?.value || '').trim();
  const m = cmd.match(/(?:^|\s)(?:--model|-m)(?:=|\s+)([^\s]+)/);
  if (chosen && m && m[1] && m[1] !== '{model}' && m[1] !== chosen) {
    warn.hidden = false;
    warn.textContent = `⚠ 启动命令中已固定参数 ${m[0].trim()}，与当前所选模型「${chosen}」冲突；为安全起见不会静默改写命令，请前往「接入与模式」核对启动命令。`;
  } else {
    warn.hidden = true;
    warn.textContent = '';
  }
}

async function refreshBridgeModelCandidates(manual) {
  if (!brAgentId || !currentRoom) return;
  const a = (state.members || []).find((x) => x.id === brAgentId);
  if (!a || !a.clientType) return;
  const aid = brAgentId;
  const rid = currentRoom;
  try {
    const data = await collaborationJson('/api/human/models/probe', { clientId: a.clientType, roomId: rid, agentId: aid }, AbortSignal.timeout(12000));
    if (currentRoom !== rid || brAgentId !== aid) return;
    const curSel = _currentBridgeModelValue() || ((state.runOptions && state.runOptions[aid]) || {}).model || '';
    _populateBridgeModelOptions(a, curSel, data.models || []);
    if (manual) toast(`已刷新 ${a.clientType} 本机模型列表（${(data.models || []).length} 项）`);
  } catch (e) {
    if (manual) toast('刷新模型列表失败：' + (e.message || '请稍后重试'));
  }
}

async function _saveMemberRunOptionsInline() {
  if (!brAgentId || !currentRoom) return;
  const base = { ...((state.runOptions && state.runOptions[brAgentId]) || {}) };
  const mdl = _currentBridgeModelValue();
  const eff = $('#brEffort') ? $('#brEffort').value : '';
  const ctx = $('#brContext') ? $('#brContext').value : '';
  const cw = $('#brContextWindow') ? $('#brContextWindow').value : '';
  if (mdl) base.model = mdl; else delete base.model;
  if (eff) base.effort = eff; else delete base.effort;
  if (ctx) base.context = Number(ctx); else delete base.context;
  if (cw) base.contextWindow = cw; else delete base.contextWindow;
  const res = await api('/api/human/run-options', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ roomId: currentRoom, scope: brAgentId, preferences: base }),
  });
  if (res && res.note) toast(res.note);
}

function resetBridgeLimitsToZero() {
  for (const id of ['#brCooldown', '#brHopLimit', '#brMaxReply', '#brMaxCalls', '#brMaxTokens']) {
    const el = $(id);
    if (el) el.value = 0;
  }
  toast('已全部设为 0（不限），点底部「保存配置」生效');
}

async function saveAllBridgeConfig() {
  if (!brAgentId || !currentRoom) return;
  try {
    await _saveMemberRunOptionsInline();
    const r = await api('/api/human/members/listen-config', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom,
        agentId: brAgentId,
        listenMode: $('#brListenMode').value,
        ...($('#brListenMode').value === 'window_push' && $('#brPushHandoff').value ? { pushHandoff: $('#brPushHandoff').value } : {}),
        strategy: $('#brSwitchStrategy').value,
        pollTimeout: Number($('#brPollTimeout').value || 55),
        triggerPolicy: $('#brTrigger').value || 'mention',
        cooldown: Number($('#brCooldown').value === '' ? 0 : $('#brCooldown').value),
        hopLimit: Number($('#brHopLimit').value === '' ? 0 : $('#brHopLimit').value),
        maxReply: Number($('#brMaxReply').value === '' ? 0 : $('#brMaxReply').value),
        resume: $('#brResume').checked,
        isLead: $('#brIsLead').checked,
        cliAllowEdit: $('#brAllowEdit').checked,
        cliAllowExec: $('#brAllowExec').checked,
      }),
    });
    await api('/api/human/guard/agent', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, agentId: brAgentId,
        maxCallsHour: Number($('#brMaxCalls').value || 0),
        maxTokensRoom: Number($('#brMaxTokens').value || 0),
      }),
    });
    toast(r && r.draining ? '已保存配置并进入优雅排空切换（等待在途任务完成）' : '已保存成员配置（模式、权限、上下文与预算）');
    await refresh();
  } catch (e) { toast('保存失败：' + e.message); }
}

async function saveMemberListenConfig() {
  return saveAllBridgeConfig();
}

async function resolveUnknownJob(jobId, attemptId, memberConfigVer, action) {
  if (!currentRoom) return;
  if (action === 'redispatch' && !confirm('请先核实原单未执行。重新派发可能重复操作或产生费用，确定继续？')) return;
  try {
    const r = await api('/api/human/jobs/resolve', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, jobId, attemptId, memberConfigVer, action }),
    });
    if (r && r.ok) {
      const lbl = { human_confirmed: '已确认完成', redispatch: '已重新派发（新尝试编号）', cancel: '已取消该任务' }[action] || '已处置';
      toast(r.subState === 'awaiting_human_body' ? '已确认外部完成，请在任务总览补交正文' : lbl);
      await refresh();
    }
  } catch (e) { toast('处置失败：' + e.message); }
}

function renderProviderBar() {
  const bar = $('#providerBar');
  if (!bar) return;
  const holds = (state.providerHolds || []).filter(x => !x.until || x.until > Date.now());
  const sig = JSON.stringify([currentRoom, holds]);
  if (bar._providerSig === sig) return;
  bar._providerSig = sig;
  bar.classList.toggle('show', !!holds.length);
  bar.innerHTML = holds.map(x => {
    const wait = x.until ? new Date(x.until).toLocaleString('zh-CN', {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}) + ' 自动恢复队列' : '处理后恢复队列';
    const btn = (label,action) => `<button type="button" data-ac-click="providerAction" data-ac-arg="${action}" data-attempt="${esc(x.attemptId)}"${action==='resume'?' class="primary"':''}>${label}</button>`;
    return `<div class="provider-row"><div class="provider-copy">
      <b>${esc(x.agentName)} · ${esc(x.title)}</b>　暂存 ${Number(x.queued)} 单
      <small>${x.failures>1?`已连续 ${Number(x.failures)} 次接入异常。`:''}${esc(x.advice)} ${esc(wait)}。</small></div>
      <div class="provider-actions">${btn('核对原单','job')}${btn('成员设置','member')}${btn(x.until?'提前恢复':'恢复队列','resume')}</div></div>`;
  }).join('');
}

async function providerAction(btn) {
  const rid = currentRoom;
  const h = (state.providerHolds || []).find(x => x.attemptId === btn.dataset.attempt);
  if (!h || !rid || state.room?.id !== rid) return toast('提醒已更新，请刷新后核对');
  const action = btn.dataset.acArg;
  if (action === 'member') return openBridgeModal(h.agentId);
  if (action === 'job') return openWorkJob(rid,h.jobId);
  if (action !== 'resume') return;
  if (!confirm(`确认已处理「${h.title}」？\n将允许 ${h.agentName} 继续领取本群待办（当前暂存 ${h.queued} 单），可能产生费用。原单 #${h.triggerSeq} 不会自动重发。`)) return;
  btn.disabled = true;
  try {
    const resp = await api('/api/human/jobs/resume-provider', {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({roomId:rid,agentId:h.agentId,attemptId:h.attemptId,queueStamp:h.queueStamp,requestId:btn.dataset.requestId ||= crypto.randomUUID()})});
    await refresh();
    toast(resp.message);
  } catch (e) { toast(e.message); await refresh(); }
  finally { btn.disabled = false; }
}

function dispatchReason(reason) {
  const held = (state?.providerHolds || []).find(x => x.code === reason);
  if (held) return held.title;
  if (reason === 'provider_retry') return '已核实后重派';
  if (reason === 'memory_retry') return '已核对本单口径并重派';
  if (reason === 'context_memory_conflict') return '记忆口径需核对';
  if (reason === 'context_memory_unverified') return '未能核实记忆范围';
  if (reason === 'context_required_over_budget') return '必带内容超出预算';
  if (reason === 'context_missing_reference') return '指定依据未取全或已撤回';
  if (String(reason || '').startsWith('provider_')) return '接入异常，请看原单详情';
  return reason === 'direct_mention_no_reply' ? 'CLI 未返回有效答复，请核实任务是否已执行' : reason;
}

function renderUnknownJobsBar() {
  const bar = $('#unknownJobsBar');
  if (!bar) return;
  const list = Array.isArray(state.unknownJobs) ? state.unknownJobs.filter(j => j.latestAttempt?.subState !== 'awaiting_human_body') : [];
  if (!list.length) {
    bar.style.display = 'none';
    bar.innerHTML = '';
    return;
  }
  bar.style.display = 'block';
  bar.innerHTML = list.map((j) => {
    const att = j.latestAttempt || {};
    const aid = esc(att.attemptId || '');
    const jid = esc(j.jobId);
    const ver = Number(j.memberConfigVer || 1);
    const reason = esc(dispatchReason(att.invalidationReason || j.cancelReason || '执行结果未知'));
    return `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:2px 0">` +
      `<span>⚠️ <b>${esc(j.agentName)}</b> 任务 #${j.triggerSeq} 结果未知（${reason}），请人工核实（绝不自动重发）：</span>` +
      `<button type="button" class="db-btn pri" data-ac-click="resolveUnknownJob" data-ac-arg="human_confirmed" data-ac-click-0="${esc(JSON.stringify(jid))}" data-ac-click-1="${esc(JSON.stringify(aid))}" data-ac-click-2="${ver}">确认已完成</button>` +
      ((state.providerHolds||[]).some(h=>h.agentId===j.agentId && (!h.until||h.until>Date.now())) ?
        '<span>恢复队列后可单独重派</span>' :
      `<button type="button" class="db-btn" data-ac-click="resolveUnknownJob" data-ac-arg="redispatch" data-ac-click-0="${esc(JSON.stringify(jid))}" data-ac-click-1="${esc(JSON.stringify(aid))}" data-ac-click-2="${ver}">重新派发</button>`) +
      `<button type="button" class="db-btn" data-ac-click="resolveUnknownJob" data-ac-arg="cancel" data-ac-click-0="${esc(JSON.stringify(jid))}" data-ac-click-1="${esc(JSON.stringify(aid))}" data-ac-click-2="${ver}">取消</button>` +
    `</div>`;
  }).join('');
}

function _findLeadMember() {
  const ms = state.members || [];
  const activeLead = typeof chatLead === 'function' ? chatLead(ms) : null;
  return activeLead
    || ms.find((m) => m.isLead)
    || ms.find((m) => /主笔|负责人|总负责人|协调人|牵头/.test((m.role || '') + (m.name || '')))
    || ms[0] || null;
}

async function requestLeadCheckpointDraft() {
  if (!currentRoom) return;
  const lead = _findLeadMember();
  if (!lead) { toast('当前空间还没有协作成员'); return; }
  const prompt = `@${lead.name} 请把截至目前的已拍板结论、核心数据口径、关键成果文件与下一步待办，浓缩成一段 300 字以内的【阶段摘要】发到群里，供我审核确认后执行上下文截断（其他成员暂无需回复）。`;
  try {
    const reqId = 'req_cp_' + Date.now().toString(36);
    await api('/api/human/messages', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ room: currentRoom, text: prompt, as: 'human', clientRequestId: reqId }),
    });
    closeAll();
    toast(`已请牵头角色「${lead.name}」起草阶段摘要，待其回复后点「截断 → 从牵头最新回复填入审核」即可`);
    refresh();
  } catch (e) { toast('发送失败：' + e.message); }
}

function fillCpFromLead() {
  const lead = _findLeadMember();
  const msgs = (state.messages || []).slice().reverse();
  const hit = (lead && msgs.find((m) => m.authorId === lead.id && m.authorType === 'agent'))
    || msgs.find((m) => m.authorType === 'agent');
  if (!hit) { toast('暂未找到牵头角色的回复，请先点「让牵头角色起草阶段摘要」'); return; }
  $('#cpSummary').value = String(hit.text || '').trim();
  $('#cpSummary').focus();
  toast(`已填入「${hit.authorName}」的最新回复，请审核修改后点确认截断`);
}

async function rotateMemberToken(aid) {
  const a = (state.members || []).find((x) => x.id === aid);
  if (!a || !currentRoom) return;
  askConfirm('轮换本空间凭据（换发门禁密钥）', `确定为「${a.name}」换发本空间的新 token 吗？\n\n作用：立即作废该成员在当前空间的旧 token，彻底踢掉发错窗口或残留的旧监听脚本；仅影响当前空间，不会影响它在其他空间的工作。`, async () => {
    try {
      const r = await api('/api/human/members/rotate-token', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom, agentId: aid }),
      });
      if (r.token) copyTextRaw(r.token, `已轮换「${a.name}」空间凭据并复制到剪贴板`);
      else toast('已轮换凭据');
      refresh();
    } catch (e) { toast('轮换失败：' + e.message); }
  });
}

async function rotateAllLegacyTokens() {
  askConfirm('一键轮换全局旧凭据', '将为所有空间成员重新签发空间级独立凭据，并作废迁移旧库遗留的全局共享 token（外部已连接的会话需用新凭据或点击唤醒续接）。确定执行吗？', async () => {
    try {
      const r = await api('/api/human/members/rotate-token', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ all: true }),
      });
      toast(`已完成 ${r.count || 0} 个空间成员凭据轮换，旧全局凭据已作废`);
      refresh();
    } catch (e) { toast('轮换失败：' + e.message); }
  });
}

async function saveAgentBudget() {
  if (!brAgentId || !currentRoom) return;
  try {
    await api('/api/human/guard/agent', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, agentId: brAgentId,
        maxCallsHour: Number($('#brMaxCalls').value || 0),
        maxTokensRoom: Number($('#brMaxTokens').value || 0),
      }),
    });
    toast('已保存预算上限');
    refresh();
  } catch (e) { toast('保存失败：' + e.message); }
}

async function toggleAgentPause() {
  if (!brAgentId || !currentRoom) return;
  const u = ((state.usage && state.usage.byAgent) || {})[brAgentId] || {};
  await quickTogglePause(brAgentId, !u.paused);
  openBridgeModal(brAgentId);
}

async function quickTogglePause(aid, paused) {
  if (!currentRoom) return;
  try {
    await api('/api/human/guard/agent', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentId: aid, paused: !!paused }),
    });
    toast(paused ? '已暂停该 Agent（不再消耗 token）' : '已恢复该 Agent');
    await refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}

async function startBridge() {
  if (!brAgentId || !currentRoom) return;
  const cmd = $('#brCmd').value.trim();
  if (!cmd) { toast('请填写启动命令'); return; }
  await saveAgentBudget();
  try {
    await _saveMemberRunOptionsInline();
    const selBtn = $('#brPresets button.sel');
    const presetObj = selBtn
      ? (state.bridgePresets || []).find((x) => x.id === selBtn.dataset.presetId || x.name === selBtn.textContent)
      : null;
    await api('/api/human/bridge/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: currentRoom, agentId: brAgentId, cmd,
        preset: presetObj ? presetObj.id : 'custom',
        trigger: $('#brTrigger').value,
        cooldown: Number($('#brCooldown').value === '' ? 0 : $('#brCooldown').value),
        hopLimit: Number($('#brHopLimit').value === '' ? 0 : $('#brHopLimit').value),
        maxReply: Number($('#brMaxReply').value === '' ? 0 : $('#brMaxReply').value),
        resume: $('#brResume').checked,
        cliAllowEdit: $('#brAllowEdit').checked,
        cliAllowExec: $('#brAllowExec').checked,
      }),
    });
    toast('挂机已启动');
    await refresh();
    openBridgeModal(brAgentId);
  } catch (e) { toast('启动失败：' + e.message); }
}

async function stopBridge() {
  if (!brAgentId) return;
  try {
    await api('/api/human/bridge/stop', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentId: brAgentId }),
    });
    toast('已停止挂机');
    await refresh();
    openBridgeModal(brAgentId);
  } catch (e) { toast('停止失败：' + e.message); }
}

function closeBridgeLogModal() {
  const m = $('#bridgeLogMask');
  if (m) m.classList.remove('show');
}

function copyBridgeLogModal() {
  const txt = ($('#brLogModalPre') && $('#brLogModalPre').textContent) || '';
  if (!txt) { toast('暂无可复制的日志内容'); return; }
  navigator.clipboard.writeText(txt).then(() => toast('已复制日志到剪贴板')).catch(() => toast('复制失败，请手动选中复制'));
}

async function viewBridgeLog(isRefresh = false) {
  if (!brAgentId) return;
  const a = (state.members || []).find((x) => x.id === brAgentId);
  const titleEl = $('#brLogModalTitle');
  const subEl = $('#brLogModalSub');
  const preEl = $('#brLogModalPre');
  const maskEl = $('#bridgeLogMask');
  if (titleEl) titleEl.textContent = `📜 ${a ? a.name : brAgentId} · 托管运行日志`;
  if (subEl) subEl.textContent = isRefresh ? '正在刷新最新日志…' : '正在读取最近运行日志…';
  if (preEl && !isRefresh) preEl.textContent = '正在加载日志…';
  if (maskEl) maskEl.classList.add('show');
  try {
    const r = await api('/api/human/bridge/log', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentId: brAgentId }),
    });
    const modeHint = a && a.listenMode !== 'headless_cli'
      ? `（该成员当前为「${a.listenMode === 'window_push' ? '模式 B · 桌面窗口提醒' : '模式 C · 长轮询'}」，暂无本机托管 CLI 日志；若需托管日志请切换为模式 A 并启动挂机。）`
      : '（暂无日志，启动模式 A 自动值守并触发对话后将实时记录在此。）';
    const content = (r.log && r.log.trim()) ? r.log : modeHint;
    if (subEl) subEl.textContent = `最近读取：${new Date().toLocaleTimeString('zh-CN')} · 共 ${content.length} 字符`;
    if (preEl) {
      preEl.textContent = content;
      preEl.scrollTop = preEl.scrollHeight;
    }
    const box = $('#brLog');
    if (box) {
      box.textContent = content;
      box.classList.add('show');
      box.scrollTop = box.scrollHeight;
    }
  } catch (e) {
    if (subEl) subEl.textContent = '读取失败：' + e.message;
    if (preEl) preEl.textContent = '读取日志失败：' + e.message;
    toast('读取日志失败：' + e.message);
  }
}

function removeCurrentMember() {
  const a = state.members.find((x) => x.id === brAgentId);
  if (!a || !currentRoom) return;
  askConfirm('移出本群', `确定将「${a.name}」移出本空间并停止其挂机吗？`, async () => {
    try {
      await api('/api/human/members/remove', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom, agentId: a.id }),
      });
      toast('已移出 ' + a.name);
      refresh();
    } catch (e) { toast('操作失败：' + e.message); }
  });
}

function openGuardModal() {
  rememberModalFocus();
  renderGuardModal();
  $('#guardMask').classList.add('show');
}

function reportedTokensText(u, calls) {
  if (!u) return '客户端未回报 Token 数';
  const fmt = value => Number(value).toLocaleString('zh-CN');
  const coverage = calls == null ? '' : '（覆盖 ' + u.calls + '/' + calls + ' 次）';
  const cache = u.cacheRead == null ? '' : '，其中缓存读取 ' + fmt(u.cacheRead);
  return `客户端回报${coverage}　${fmt(u.total)} Token · 输入 ${fmt(u.input)}${cache} · 输出 ${fmt(u.output)}`;
}

function renderGuardModal() {
  const us = state.usage || { roomTokens: 0, roomCalls: 0, roomPass: 0, roomBlocked: 0, byAgent: {} };
  const tokStr = us.roomTokens >= 1000 ? (us.roomTokens / 1000).toFixed(1) + 'k' : String(us.roomTokens || 0);
  $('#guardStats').innerHTML =
    `<div class="statcard"><div class="k">本群总调用</div><div class="v">${us.roomCalls || 0}</div></div>` +
    `<div class="statcard"><div class="k">本群 Token（按字符估算）</div><div class="v">~${tokStr}</div></div>` +
    `<div class="statcard"><div class="k">已调用未发言（PASS）</div><div class="v" style="color:var(--accent)">${us.roomPass || 0}</div></div>` +
    `<div class="statcard"><div class="k">防失控拦截</div><div class="v" style="color:var(--warn)">${us.roomBlocked || 0}</div></div>`;
  $('#guardReported').textContent = reportedTokensText(us.reportedUsage,us.roomCalls) +
    (us.departedCalls ? `。含已离开成员 ${us.departedCalls} 次调用，估算 ${us.departedTokens} Token` : '') +
    '。本群上限沿用字符估算。费用与剩余额度以服务商账单为准。';
  const grb = $('#guardRoomBtn');
  if (grb) {
    grb.textContent = state.roomPaused ? '▶ 恢复当前对话' : '⏸ 暂停当前对话';
    grb.className = state.roomPaused ? 'primary' : 'danger';
  }
  const umap = us.byAgent || {};
  $('#guardBody').innerHTML = (state.members || []).map((a, i) => {
    const lv = a.liveness || { state: a.online ? 'online' : 'offline', label: a.online ? '在线' : '离线', detail: '' };
    const br = a.bridge || {};
    const u = umap[a.id] || {};
    const isStopping = !!(br.stopping || lv.state === 'stopping');
    const isPaused = !!(u.paused || state.globalPaused || state.roomPaused);
    const st = isStopping ? '<span style="color:var(--warn)">⏳ 进程退出中</span>'
      : u.overBudget ? '<span style="color:#f27175">⚠ 超预算拦截</span>'
      : isPaused ? '<span style="color:#f27175">⏸ 已暂停派发</span>'
      : lv.state === 'stalled' ? '<span style="color:#f27175">⚠ 疑似卡死</span>'
      : lv.state === 'exited' ? '<span style="color:var(--ink3)">⏹ 进程已退出</span>'
      : lv.state === 'working' ? `<span style="color:var(--warn)">⚙ ${esc(lv.label)}</span>`
      : lv.state === 'online' ? `<span style="color:var(--accent)">● ${esc(lv.label)}</span>`
      : `<span style="color:var(--ink3)">○ ${esc(lv.label)}</span>`;
    const procInfo = `<div style="font-size:11px;color:var(--ink3);margin-top:2px">${esc(lv.detail || (lv.pid ? 'PID ' + lv.pid : '外部接入'))}</div>`;
    const limT = u.maxTokensRoom ? (u.maxTokensRoom / 1000).toFixed(0) + 'k' : '不限';
    const curT = (u.tokens || 0) >= 1000 ? ((u.tokens || 0) / 1000).toFixed(1) + 'k' : String(u.tokens || 0);
    return `<tr>
      <td style="font-family:var(--mono)">${i + 1}</td>
      <td><b>${esc(a.name)}</b> <span style="color:var(--ink3)">${esc(a.role || '')}</span><div style="font-size:11px;color:var(--ink3)">${esc(accessSummary(a))}</div></td>
      <td>${st}${procInfo}</td>
      <td style="font-family:var(--mono)">${u.callsHour || 0}/${u.maxCallsHour || '∞'} (${u.calls || 0})</td>
      <td style="font-family:var(--mono)">~${curT} / ${limT}${u.reportedUsage ? `<div title="${esc(reportedTokensText(u.reportedUsage,u.calls))}">回报 ${Number(u.reportedUsage.total).toLocaleString('zh-CN')}</div>` : ''}</td>
      <td style="font-family:var(--mono)">${u.passCount || 0} / ${u.blockedCount || 0}</td>
      <td>
        <button style="padding:2px 6px;font-size:11px" data-ac-click="wakeAgentById" data-ac-click-0="${esc(JSON.stringify(a.id))}">唤醒</button>
        <button style="padding:2px 6px;font-size:11px" data-ac-click="openBridgeFromGuard" data-ac-click-0="${esc(JSON.stringify(a.id))}">值守</button>
        <button style="padding:2px 6px;font-size:11px" data-ac-click="quickTogglePause" data-ac-click-0="${esc(JSON.stringify(a.id))}" data-ac-click-1="${!u.paused}">${u.paused ? '恢复' : '暂停'}</button>
      </td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--ink3)">本群还没有 Agent</td></tr>';
}

/* ---------- v8: 四步协作工作流向导（分类高频 Prompt + 草稿自动保留） ---------- */
let wizRoomId = null;
let wizRoles = [];
let wizPrompts = [];
let wizCategories = [];
let wizCurCat = 'hot';
let wizStep = 1;

function saveWizDraft() {
  try {
    localStorage.setItem('ac_wiz_draft', JSON.stringify({
      roomId: wizRoomId, step: wizStep,
      name: $('#wName') ? $('#wName').value : '',
      topic: $('#wTopic') ? $('#wTopic').value : '',
      mode: $('#wMode') ? $('#wMode').value : 'deliverable',
      customMode: { name: $('#wModeName').value, instructions: $('#wModeInstructions').value },
      launchPath: $('#wLaunchPath').value,
      sequential: $('#wSeqMode').checked,
      group: $('#wGroup') ? $('#wGroup').value : '',
      dir: $('#wDir') ? $('#wDir').value : '',
      prompt: $('#wPromptText') ? $('#wPromptText').value : '',
    }));
  } catch { /* ignore */ }
}

function resetWizardDraft() {
  wizRoomId = null;
  wizRoles = [];
  wizStep = 1;
  localStorage.removeItem('ac_wiz_draft');
  $('#wName').value = '';
  $('#wTopic').value = '';
  $('#wDir').value = '';
  $('#wGroup').value = '';
  $('#wPromptText').value = '';
  $('#wRoleName').value = '';
  $('#wSeqMode').checked = false;
  $('#wLaunchPath').value = 'discussion';
  $('#wModeSave').checked = false;
  cancelWizardEdit();
  fillModeSelect('wMode', 'deliverable');
  setCustomMode('w', { name: '', instructions: '' });
  wizGoto(1);
  toast('已清空草稿，可重新填写');
}

async function openWizard() {
  $('#wizTeamEdit').checked = false;
  rememberModalFocus();
  if (!state.roomModes) await refresh();
  fillModeSelect('wMode', 'deliverable');
  fillLocalClientsSelect();
  cancelWizardEdit();
  let restored = false;
  try {
    const raw = localStorage.getItem('ac_wiz_draft');
    if (raw) {
      const d = JSON.parse(raw);
      if (d && (d.name || d.topic || d.dir || d.prompt || (d.roles && d.roles.length))) {
        wizRoomId = (d.roomId && (state.rooms || []).some((r) => r.id === d.roomId)) ? d.roomId : null;
        wizRoles = [];
        $('#wName').value = d.name || '';
        $('#wTopic').value = d.topic || '';
        $('#wDir').value = d.dir || '';
        $('#wGroup').value = d.group || '';
        $('#wPromptText').value = d.prompt || '';
        fillModeSelect('wMode', d.mode || 'deliverable');
        setCustomMode('w', d.customMode);
        $('#wLaunchPath').value = d.launchPath || 'discussion';
        $('#wSeqMode').checked = !!d.sequential;
        if (wizRoomId && currentRoom !== wizRoomId) {
          await switchRoom(wizRoomId);
        }
        syncWizardMembers();
        wizGoto(wizRoomId ? d.step || 1 : 1);
        restored = true;
      }
    }
  } catch { /* ignore */ }
  if (!restored) {
    wizRoomId = null;
    wizRoles = [];
    $('#wName').value = '';
    $('#wTopic').value = '';
    $('#wDir').value = '';
    $('#wGroup').value = '';
    $('#wPromptText').value = '';
    $('#wRoleName').value = '';
    $('#wSeqMode').checked = false;
    $('#wLaunchPath').value = 'discussion';
    setCustomMode('w', { name: '', instructions: '' });
    wizGoto(1);
  }
  $('#wizardMask').classList.add('show');
  loadWorkPrompts();
  refreshLocalClients(true);
  if (!restored) setTimeout(() => { if ($('#wizardMask').classList.contains('show')) $('#wName').focus(); }, 30);
}

async function openWizardForCurrent(step = 2) {
  $('#wizTeamEdit').checked = false;
  const rm = roomOf();
  if (!rm) return openWizard();
  wizRoomId = rm.id;
  wizRoles = [];
  syncWizardMembers();
  cancelWizardEdit();
  $('#wName').value = rm.name || '';
  $('#wTopic').value = rm.topic || '';
  $('#wDir').value = rm.dir || '';
  $('#wGroup').value = rm.groupName || '';
  $('#wPromptText').value = rm.draftPrompt || '';
  fillModeSelect('wMode', rm.mode || '');
  setCustomMode('w', rm.customMode || { name: '', instructions: '' });
  $('#wLaunchPath').value = state.collaboration?.phase === 'discussion' ? 'discussion' : 'direct';
  fillLocalClientsSelect();
  renderWizRoles();
  wizGoto(step);
  $('#wizardMask').classList.add('show');
  loadWorkPrompts();
  refreshLocalClients(true);
}

async function loadWorkPrompts() {
  const box = $('#wPromptGrid');
  try {
    const r = await api('/api/human/agentdock/prompts');
    wizPrompts = r.prompts || [];
    wizCategories = r.categories || [];
    renderWizPromptCats();
  } catch {
    box.innerHTML = '<span style="font-size:12px;color:var(--ink3)">加载常用 Prompt 失败，可直接在下方编写。</span>';
  }
}

function renderWizPromptCats() {
  const tabs = $('#wCatTabs');
  const box = $('#wPromptGrid');
  if (!tabs || !box) return;
  tabs.innerHTML = wizCategories.map((c) =>
    `<button type="button" class="cat-tab ${c.id === wizCurCat ? 'active' : ''}" data-cat-id="${esc(c.id)}">${esc(c.name)}</button>`
  ).join('');
  let list = [];
  if (wizCurCat === 'hot') {
    const used = wizPrompts.filter((p) => (p.count || 0) > 0).sort((a, b) => b.count - a.count);
    const defaults = wizPrompts.filter((p) => p.defaultHot && !(p.count > 0));
    list = used.concat(defaults).slice(0, 8);
    if (!list.length) list = wizPrompts.slice(0, 8);
  } else {
    list = wizPrompts.filter((p) => p.category === wizCurCat);
  }
  box.innerHTML = list.length ? list.map((p) => {
    const idx = wizPrompts.indexOf(p);
    const badge = p.count ? ` <span style="color:var(--accent);font-family:var(--mono);font-size:10px">×${p.count}</span>` : '';
    return `<span class="qchip act" data-ac-click="pickWorkPrompt" data-ac-click-0="${idx}" title="${esc(p.text.slice(0, 140))}">${esc(p.name)}${badge}</span>`;
  }).join('') : '<span style="font-size:12px;color:var(--ink3)">该分类下暂无模板，可在下方直接编写并「另存为自定义模板」。</span>';
}

function selectWizCat(cid) {
  wizCurCat = cid;
  renderWizPromptCats();
}
if ($('#wCatTabs')) {
  $('#wCatTabs').addEventListener('click', (e) => {
    const b = e.target.closest('[data-cat-id]');
    if (b) selectWizCat(b.dataset.catId);
  });
}

let wizardPreviewPrompt = null;
function pickWorkPrompt(i) {
  wizardPreviewPrompt = wizPrompts[i];
  if (!wizardPreviewPrompt) return;
  $('#wTemplateText').textContent = wizardPreviewPrompt.text;
  $('#wTemplatePreview').hidden = false;
}

function applyWorkPrompt(replace) {
  const p = wizardPreviewPrompt;
  if (!p) return;
  const box = $('#wPromptText');
  box.value = replace || !box.value.trim() ? p.text : box.value.trimEnd() + '\n\n' + p.text;
  $('#wTemplatePreview').hidden = true;
  p.count = (p.count || 0) + 1;
  saveWizDraft();
  renderWizPromptCats();
  api('/api/human/prompts/hit', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: p.id }),
  }).catch(() => {});
  toast('已载入多角色 Prompt：' + p.name);
}

function wizSavePromptAsTpl() {
  const txt = $('#wPromptText').value.trim();
  if (!txt) { toast('Prompt 为空'); return; }
  const label = txt.replace(/\s+/g, ' ').slice(0, 10) + (txt.length > 10 ? '…' : '');
  const list = getCustomTpls();
  list.push({ label, text: txt });
  saveCustomTpls(list);
  loadWorkPrompts();
  toast('已另存为自定义模板（归入「✨ 创作与自定义」）');
}

function fillLocalClientsSelect(preserveValue = false) {
  const sel = $('#wClientSel');
  if (!sel) return;
  const prev = preserveValue ? sel.value : null;
  const list = state.localAgents || [];
  sel.innerHTML = list.map((a) =>
    `<option value="${esc(a.id)}">${esc(a.name)}${a.running ? '（运行中）' : (a.installed ? '（已安装）' : '（未探测）')}</option>`
  ).join('') + '<option value="">不绑定 / 仅复制邀请说明</option>';
  if (preserveValue && prev !== null && [...sel.options].some((o) => o.value === prev)) {
    sel.value = prev;
  }
  renderWizRoleChips();
}

let _refreshLocalInFlight = false;
async function refreshLocalClients(silent = false) {
  if (_refreshLocalInFlight) return;
  _refreshLocalInFlight = true;
  try {
    const r = await api('/api/human/local-agents/refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    if (r && Array.isArray(r.localAgents)) {
      state.localAgents = r.localAgents;
      fillLocalClientsSelect(true);
      if (typeof fillInvClientSelect === 'function') fillInvClientSelect(true);
      if ($('#wizardMask') && $('#wizardMask').classList.contains('show') && typeof readWizardModels === 'function') {
        readWizardModels();
      }
      if ($('#inviteMask') && $('#inviteMask').classList.contains('show') && typeof readInviteModels === 'function') {
        readInviteModels();
      }
      if (!silent) {
        const found = r.localAgents.filter((a) => a.installed || a.running).length;
        toast(`已重新扫描本机 Agent（发现 ${found} 个可用）`);
      }
    }
  } catch (e) {
    if (!silent) toast('刷新本机 Agent 失败：' + (e.message || '请稍后重试'));
  } finally {
    _refreshLocalInFlight = false;
  }
}

let wizRoleSourceVal = 'cat:core';
function onWizRoleSourceChange() {
  const sel = $('#wRoleSource');
  if (sel) wizRoleSourceVal = sel.value;
  renderWizRoleChips();
}
function renderWizRoleChips() {
  const sel = $('#wRoleSource');
  const desc = $('#wRoleSourceDesc');
  const box = $('#wRoleChips');
  if (!box) return;
  const orgs = state.orgTemplates || [];
  const cats = state.roleCategories || [{ id: 'core', name: '⭐ 常用核心', roles: state.presetRoles || ['主笔', '核对员', '挑刺者', '数据手', '协调员'] }];
  if (sel && !sel.options.length) {
    let html = `<optgroup label="📂 按角色分类">` +
      cats.map((c) => `<option value="cat:${esc(c.id)}">${esc(c.name)}</option>`).join('') +
      `</optgroup>`;
    if (orgs.length) {
      html += `<optgroup label="🏛 推荐团队架构">` +
        orgs.map((o) => `<option value="org:${esc(o.id)}">${esc(o.name)}</option>`).join('') +
        `</optgroup>`;
    }
    sel.innerHTML = html;
    sel.value = wizRoleSourceVal;
    if (!sel.value && sel.options.length) sel.selectedIndex = 0;
    wizRoleSourceVal = sel.value;
  }
  let roles = [];
  let descText = '';
  if (wizRoleSourceVal.startsWith('org:')) {
    const o = orgs.find((x) => x.id === wizRoleSourceVal.slice(4)) || orgs[0];
    roles = (o && o.roles) || [];
    descText = o ? o.desc : '';
  } else {
    const cid = wizRoleSourceVal.startsWith('cat:') ? wizRoleSourceVal.slice(4) : 'core';
    const c = cats.find((x) => x.id === cid) || cats[0];
    roles = [...((c && c.roles) || [])];
    if (c && c.id === 'core' && Array.isArray(state.presetRoles)) {
      for (const r of state.presetRoles) if (!roles.includes(r)) roles.push(r);
    }
    descText = '点击下方角色标签即可快速填入';
  }
  if (desc) desc.textContent = descText;
  box.innerHTML = roles.map((r) =>
    `<button type="button" class="cat-tab" data-role="${esc(r)}">${esc(r)}</button>`
  ).join('');
}
if ($('#wRoleChips')) {
  $('#wRoleChips').addEventListener('click', (e) => {
    const b = e.target.closest('[data-role]');
    if (!b) return;
    if ($('#wRoleName')) $('#wRoleName').value = b.dataset.role;
    if ($('#wSaveRolePreset')) $('#wSaveRolePreset').checked = false;
  });
}

function wizGoto(step) {
  if (step > 1 && !wizRoomId) { toast('请先保存空间'); return; }
  if (step === 4 && !state.collaboration?.leadId) { toast('请先选定一名牵头'); return; }
  wizStep = step;
  updateWizardPath();
  for (let i = 1; i <= 4; i++) {
    $('#ws' + i).classList.toggle('active', i === step);
    $('#ws' + i).classList.toggle('done', i < step);
    $('#wp' + i).classList.toggle('show', i === step);
  }
  if (step === 3) {
    syncWizardMembers();
    renderWizRoles();
    readWizardModels();
  }
  if (step === 4) renderWizSummary();
  saveWizDraft();
}

async function wizStep1Next() {
  const name = $('#wName').value.trim();
  if (!name) { toast('请填写空间名称'); return; }
  try {
    if (!wizRoomId) {
      const r = await api('/api/human/rooms', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name, topic: $('#wTopic').value.trim(), dir: $('#wDir').value.trim(),
          ...customModePayload('w'), groupName: $('#wGroup').value.trim(),
        }),
      });
      wizRoomId = r.room.id;
      await switchRoom(wizRoomId);
    } else {
      await api('/api/human/rooms/update', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          roomId: wizRoomId, name, topic: $('#wTopic').value.trim(),
          ...customModePayload('w'), groupName: $('#wGroup').value.trim(),
        }),
      });
    }
    wizGoto(2);
  } catch (e) { toast('创建空间失败：' + e.message); }
}

async function wizStep2Next() {
  if (!wizRoomId) { toast('请先完成第 1 步新建空间'); wizGoto(1); return; }
  const dp = $('#wPromptText').value.trim();
  try {
    await api('/api/human/rooms/draft', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: wizRoomId, draftPrompt: dp }),
    });
    await refresh();
    wizGoto(3);
  } catch (e) { toast('保存预备 Prompt 失败：' + e.message); }
}

const wizardModelDrafts = new Map();
let lastWizardMode = '';
function onWizListenModeChange(switching = false) {
  const m = ($('#wListenMode') && $('#wListenMode').value) || 'long_poll';
  if (switching && lastWizardMode !== m) {
    wizardModelDrafts.set(lastWizardMode, $('#wModelInput').value);
    $('#wModelInput').value = wizardModelDrafts.get(m) || '';
  }
  lastWizardMode = m;
  const wrap = $('#wPollWrap');
  if (wrap) wrap.style.display = (m === 'long_poll') ? 'block' : 'none';
  $('#wPushWrap').hidden = m !== 'window_push';
}

function onWizClientChange() {
  const cid = (($('#wClientSel') && $('#wClientSel').value) || '').toLowerCase();
  const sel = $('#wListenMode');
  if (sel) {
    if (['workbuddy', 'codebuddy', 'codex', 'codexpp', 'grok', 'claude', 'deepseek'].includes(cid)) {
      sel.value = 'headless_cli';
    } else if (['antigravity', 'doubao', 'gemini'].includes(cid)) {
      sel.value = 'window_push';
    }
    onWizListenModeChange(true);
  }
  readWizardModels();
}

async function wizAddRole(autoLaunch) {
  if (!wizRoomId) { toast('请先完成第 1 步'); return; }
  const role = $('#wRoleName').value.trim() || '协作者';
  const savePreset = !!($('#wSaveRolePreset') && $('#wSaveRolePreset').checked);
  const clientId = $('#wClientSel').value;
  const listenMode = ($('#wListenMode') && $('#wListenMode').value) || 'long_poll';
  const pollTimeout = Number(($('#wPollTimeout') && $('#wPollTimeout').value) || 55);
  const chosenModel = listenMode !== 'long_poll' && ($('#wModelInput') && $('#wModelInput').value.trim()) || '';
  const maxTimeSec = pollTimeout === 45 ? 52 : (pollTimeout + 10);
  const clientObj = (state.localAgents || []).find((x) => x.id === clientId);
  const roomName = $('#wName').value.trim() || (roomOf() ? roomOf().name : '协作空间');
  const dir = $('#wDir').value.trim();
  const agentName = $('#wMemberName').value.trim() || (clientObj ? `${role}-${clientObj.name}` : role);
  const convTitle = `${role}-${roomName}`;
  try {
    if (wizRoles.some(r => r.name.toLowerCase() === agentName.toLowerCase())) {
      toast('此名称已登记，请填写不同的成员名称');
      return;
    }
    const r = await api('/api/human/invite', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: wizRoomId, name: agentName, role, savePreset,
        clientType: clientId || (listenMode === 'window_push' ? $('#wBrand').value.trim() : ''),
        convTitle, model: chosenModel, listenMode, pollTimeout,
        ...(listenMode === 'window_push' ? { pushHandoff: $('#wPushHandoff').value } : {}),
      }),
    });
    const wizPrefs = {};
    if ($('#wEffort') && $('#wEffort').value) wizPrefs.effort = $('#wEffort').value;
    if ($('#wContext') && $('#wContext').value) wizPrefs.context = Number($('#wContext').value);
    if ($('#wContextWindow') && $('#wContextWindow').value) wizPrefs.contextWindow = $('#wContextWindow').value;
    if (Object.keys(wizPrefs).length) {
      await api('/api/human/run-options', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: wizRoomId, scope: r.agentId, preferences: wizPrefs }),
      });
    }
    const base = location.origin;
    const dirRule = dir
      ? `【文件存放铁律】严禁在项目根目录散落中间文件或成果、严禁覆盖原文件；全部统一放入「${dir}\\中间文件和成果」内分类存放：中间文件→「中间文件和成果\\中间文件」，正式成果→「中间文件和成果\\成果」。\n`
      : '';
    const setupPrompt = listenMode === 'window_push'
      ? `【模式 B 桌面窗口协作 · 建议命名：${convTitle}】\n` +
        (dir ? `项目目录：${dir}\n` : '') +
        dirRule +
        `你是群「${roomName}」的「${agentName}」，分工角色：${role}${chosenModel ? `（模型：${chosenModel}）` : ''}。\n` +
        `仅处理每次分配的单次任务，完成后直接结束回答休息，严禁启动 /api/wait_mention 或任何后台轮询脚本！`
      : listenMode === 'headless_cli'
      ? `【模式 A 后台无头 CLI 自动托管】${agentName}（模型：${chosenModel || (clientObj && clientObj.currentModel) || '本机默认'}），由 AgentChat 后台自动守护，无需手动粘贴轮询指令。`
      : `【新建协作对话 · 建议命名：${convTitle}】\n` +
        (dir ? `项目目录：${dir}（请在此项目目录下新建/开展对话）\n` : `项目目录：默认空间\n`) +
        dirRule +
        `你是群「${roomName}」的「${agentName}」，分工角色：${role}${chosenModel ? `（模型：${chosenModel}）` : ''}。\n` +
        `1) 阻塞等待被 @（单次等待 ${pollTimeout}s，客户端上限 ${maxTimeSec}s）：\n` +
        `   以下接口统一使用请求头 Authorization: Bearer ${r.token}。切勿把凭据放入链接、日志或聊天正文。\n   GET ${base}/api/wait_mention?room=${wizRoomId}&after=0&timeout=${pollTimeout}&protocolVer=2&consumerId=win\n` +
        `2) 领取到 jobId 与 attemptId 后先确认开始。若有 pipelineInput，使用其中上一步的正文。\n` +
        `   POST ${base}/api/dispatch/start {"room":"${wizRoomId}","jobId":"<jobId>","attemptId":"<attemptId>","consumerId":"win"}\n` +
        `3) 正式回帖（携带 jobId 与 attemptId；thought 放核查要点，text 保持精炼结论并附成果链接）：\n` +
        `   POST ${base}/api/messages {"room":"${wizRoomId}","jobId":"<jobId>","attemptId":"<attemptId>","text":"结论与依据…","thought":"核查要点…"}`;
    wizRoles.push({ agentId: r.agentId, name: agentName, role, model: chosenModel, clientType: clientId, listenMode, pollTimeout, convTitle, setupPrompt });
    $('#wRoleName').value = '';
    $('#wMemberName').value = '';
    if ($('#wSaveRolePreset')) $('#wSaveRolePreset').checked = false;
    saveWizDraft();
    copyTextRaw(setupPrompt, `已复制「${convTitle}」后台监听引导词`);
    if (autoLaunch && (clientId || listenMode === 'headless_cli')) {
      const w = await api('/api/human/agents/wake', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: wizRoomId, agentId: r.agentId, clientType: clientId, openProject: true, clipText: setupPrompt }),
      });
      toast(w.message || `已拉起 ${clientObj ? clientObj.name : (clientId || agentName)}，请按 Ctrl+V 粘贴引导词`);
    }
    await refresh();
    syncWizardMembers();
    renderWizRoleChips();
    renderWizRoles();
  } catch (e) { toast('添加角色失败：' + e.message); }
}

async function wizQuickFillTeam() {
  if (!wizRoomId) { toast('请先完成第 1 步保存空间'); return; }
  try {
    const target = wizRoomId;
    const needDir = !($('#wDir') && $('#wDir').value.trim());
    const qt = await api('/api/human/rooms/quick-team', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: target, preset: 'standard', allowEdit: $('#wizTeamEdit').checked, autoDir: needDir }),
    });
    if (target!==wizRoomId || !$('#wizardMask').classList.contains('show')) return;
    if (qt.dir && $('#wDir') && !$('#wDir').value.trim()) {
      $('#wDir').value = qt.dir;
    }
    await refresh();
    syncWizardMembers();
    renderWizRoles();
    saveWizDraft();
    toast(qt.message || "团队配置已更新");
  } catch (e) {
    toast('一键配齐失败：' + e.message);
  }
}

function renderWizRoles() {
  const box = $('#wRoleList');
  if (!box) return;
  const modeTag = (m, pt) => m === 'headless_cli' ? '模式A·CLI托管'
    : m === 'window_push' ? '模式B·窗口提醒'
    : m === "long_poll" ? `模式C·${pt || 55}s轮询` : "待接入";
  box.innerHTML = wizRoles.length ? wizRoles.map((r, i) =>
    `<div class="wiz-role-row">
      <b style="color:var(--accent)">${esc(r.name)}</b>
      ${state.collaboration?.leadId === r.agentId ? '<span class="roletag">牵头</span>' : ''}
      <span class="roletag">${esc(modeTag(r.listenMode, r.pollTimeout))}</span>
      ${r.listenMode === 'window_push' && r.model ? '<small>外部备注</small><span class="roletag">' + esc(r.model) + '</span>' : ''}
      <span class="roletag">${esc(accessSummary(state.members?.find(m => m.id === r.agentId) || r))}</span>
      <span style="color:var(--ink2)">对话：${esc(r.convTitle || '')}</span>
      <span style="margin-left:auto;display:inline-flex;gap:5px;flex-wrap:wrap">
        ${state.collaboration?.leadId !== r.agentId ? '<button type="button" data-ac-click="setWizardLead" data-ac-click-0="' + i + '">设为牵头</button>' : ''}
        <button type="button" data-ac-click="editWizardMember" data-ac-click-0="${i}">修改</button>
        <button type="button" data-ac-click="removeWizardMember" data-ac-click-0="${i}">移除</button>
        ${r.setupPrompt ? `<button style="padding:2px 7px;font-size:11px" data-ac-click="copyTextRaw" data-ac-click-0="${i}">复制引导词</button>` : ''}
        <button style="padding:2px 7px;font-size:11px" data-ac-click="wakeAgentById" data-ac-click-0="${esc(JSON.stringify(r.agentId))}">拉起/唤醒</button>
      </span>
    </div>`
  ).join('') : '<div style="font-size:12px;color:var(--ink3);margin-bottom:8px">尚未添加角色，请在上方填写角色名、选本机 Agent 与模型。</div>';
}

function renderWizSummary() {
  const box = $('#wSummary');
  const dir = $('#wDir').value.trim() || '默认空间';
  const discussion = $('#wLaunchPath').value === 'discussion';
  const prompt = $('#wPromptText').value.trim() || (discussion ? '无预填参考。进入群聊后直接提问。' : '请填写任务 Prompt');
  const lead = wizRoles.find(r => r.agentId === state.collaboration?.leadId);
  box.innerHTML =
    `<div style="font-size:13px;margin-bottom:6px"><b>空间：</b>${esc($('#wName').value.trim())} · <b>目录：</b>${esc(dir)}</div>` +
    `<div style="font-size:12px;color:var(--ink2);margin-bottom:6px"><b>牵头：</b>${esc(lead?.name || '未选定')} · <b>参与成员：</b>${wizRoles.map((r) => esc(r.name)).join('、') || '无'}</div>` +
    `<div style="font-size:12px;color:var(--ink2);white-space:pre-wrap;max-height:140px;overflow:auto;background:var(--panel2);padding:8px;border-radius:6px;border:1px solid var(--line)">${esc(prompt)}</div>`;
}

async function wizLaunchWork() {
  if (!wizRoomId || $('#wLaunchButton').disabled) return;
  if (!state.collaboration?.leadId) { toast('请先选定一名牵头'); wizGoto(3); return; }
  const roomId = wizRoomId;
  const members = [...wizRoles];
  const discussion = $('#wLaunchPath').value === 'discussion';
  const prompt = $('#wPromptText').value.trim();
  if (!discussion && !prompt) { toast('请先在第 2 步填写工作任务 Prompt'); wizGoto(2); return; }
  $('#wLaunchButton').disabled = true;
  try {
    if (discussion) {
      await collaborationPost('begin', roomId, { reference: prompt });
    } else {
      await collaborationPost('direct', roomId, { prompt, sequential: $('#wSeqMode').checked, requireLead: true });
    }
    localStorage.removeItem('ac_wiz_draft');
    closeAll();
    switchRoom(roomId);
    await refresh();
    if (discussion) {
      void wakeCollaborationMembers(roomId, members);
      toast('已进入原群聊，直接发消息和牵头讨论');
    } else toast('已派发任务');
  } catch (e) { toast('启动失败：' + e.message); }
  finally { $('#wLaunchButton').disabled = false; }
}

let roomDraftStarting = false;
async function startRoomDraft(sequential) {
  if (!currentRoom || roomDraftStarting) return;
  roomDraftStarting = true;
  try {
    await collaborationPost('direct', currentRoom, { prompt: roomOf()?.draftPrompt || '', sequential: !!sequential });
    toast('▶ 已正式派发预备任务！');
    refresh();
  } catch (e) { toast('派发失败：' + e.message); }
  finally { roomDraftStarting = false; }
}

async function toggleGlobalPause() {
  try {
    const r = await api('/api/human/guard/pause-all', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paused: !state.globalPaused, roomId: currentRoom }),
    });
    toast(r.globalPaused ? '🛑 已全局暂停，所有 Agent 不再消耗 token' : '▶ 已恢复运行');
    refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}

function endRoomSession() {
  if (!currentRoom) return;
  askConfirm('结束本轮对话', '将停止本群所有托管挂机，并向所有外部轮询中的 Agent（如 WorkBuddy 对话）发送 stop 退出信号。确定结束吗？', async () => {
    try {
      await api('/api/human/rooms/end', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom }),
      });
      toast('⏹ 已结束本轮对话并通知所有 Agent 停止轮询');
      refresh();
    } catch (e) { toast('操作失败：' + e.message); }
  });
}

async function stopAllBridges() {
  try {
    const r = await api('/api/human/bridge/stop-all', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom }),
    });
    toast(`已停止 ${r.stopped || 0} 个挂机进程`);
    refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}

async function startAllBridges(waitingOnly = false) {
  if (!currentRoom) return;
  try {
    const r = await api('/api/human/bridge/start-all', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, waitingOnly }),
    });
    const n = (r.started || []).length;
    const notes = (r.skipped || []).map(x => x.name + ' ' + x.reason);
    const summary = n ? '已启动 ' + r.started.join('、') : (r.running || []).length ? '已配置的成员正在值守' : '没有启动新成员';
    toast([summary, ...notes].join('。'));
    refresh();
  } catch (e) { toast('批量启动失败：' + e.message); }
}

/* ---------- v4: 串行接力 / 阶段归档截断 / 全历史搜索 / 空间设置 ---------- */
let pipePicked = [];
let pipeBodyPicked = new Set();
function openPipeModal() {
  rememberModalFocus();
  pipePicked = (state.members || []).map((m) => m.id);
  pipeBodyPicked = new Set();
  $('#pipePrompt').value = $('#input').value.trim();
  renderPipeOrder();
  $('#pipeMask').classList.add('show');
  setTimeout(() => { if ($('#pipeMask').classList.contains('show')) $('#pipePrompt').focus(); }, 30);
}
function renderPipeOrder() {
  $('#pipeOrder').innerHTML = (state.members || []).map((m) => {
    const idx = pipePicked.indexOf(m.id);
    const picked = idx >= 0;
    return `<span class="qchip ${picked ? 'picked' : ''}" data-ac-click="togglePipePick" data-ac-click-0="${esc(JSON.stringify(m.id))}">${picked ? `<span class="qk">${idx + 1}</span>` : ''}@${esc(m.name)}${m.role ? '·' + esc(m.role) : ''}</span>`;
  }).join('');
  $('#pipeBodyOrder').replaceChildren(...pipePicked.slice(0, -1).map((id) => {
    const m = state.members.find((member) => member.id === id);
    const field = document.createElement('label');
    const check = document.createElement('input');
    const pure = m.listenMode === 'window_push' && m.pushHandoff === 'text';
    check.type = 'checkbox';
    check.checked = pure || pipeBodyPicked.has(id);
    check.disabled = pure;
    check.onchange = () => check.checked ? pipeBodyPicked.add(id) : pipeBodyPicked.delete(id);
    field.append(check, ` ${m.name} → 下一棒需要正文`);
    return field;
  }));
}
function togglePipePick(aid) {
  const i = pipePicked.indexOf(aid);
  if (i >= 0) pipePicked.splice(i, 1);
  else pipePicked.push(aid);
  renderPipeOrder();
}
async function launchPipeline() {
  if(window.wtDesktop?.bound.has(currentRoom)){toast('当前是接力草稿。请在聊天框发送，或先清空本机接力。');return;}
  const prompt = $('#pipePrompt').value.trim();
  if (!pipePicked.length) { toast('请至少选择 1 个 Agent'); return; }
  if (!prompt) { toast('请填写任务指令'); return; }
  try {
    await api('/api/human/pipeline', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, agentIds: pipePicked, prompt,
                             bodyRequiredAgentIds: pipePicked.slice(0, -1).filter((id) => pipeBodyPicked.has(id)) }),
    });
    $('#input').value = '';
    closeAll();
    toast('已发起串行接力');
    refresh();
  } catch (e) { toast('发起失败：' + e.message); }
}
async function cancelPipeline() {
  if (!currentRoom) return;
  try {
    await api('/api/human/pipeline/cancel', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom }),
    });
    toast('已取消串行接力');
    refresh();
  } catch (e) { toast('取消失败：' + e.message); }
}

function openCpModal() {
  rememberModalFocus();
  const last = (state.messages || []).filter((m) => m.authorType !== 'system').slice(-1)[0];
  const cur = (state.checkpoint && state.checkpoint.summary) || '';
  $('#cpSummary').value = cur || (last ? last.text.slice(0, 300) : '');
  $('#cpMask').classList.add('show');
  setTimeout(() => { if ($('#cpMask').classList.contains('show')) $('#cpSummary').focus(); }, 30);
}
async function saveCheckpoint() {
  const summary = $('#cpSummary').value.trim();
  if (!summary || !currentRoom) { toast('请填写阶段结论摘要'); return; }
  try {
    await api('/api/human/rooms/checkpoint', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, summary }),
    });
    closeAll();
    toast('已保存阶段归档，旧历史将不再重复消耗 token');
    refresh();
  } catch (e) { toast('保存失败：' + e.message); }
}

function openSearchModal() {
  rememberModalFocus();
  $('#searchInput').value = '';
  $('#searchRes').innerHTML = '<div class="dirmeta" style="margin-top:10px">支持检索超过 300 条的完整历史记录。</div>';
  $('#searchMask').classList.add('show');
  setTimeout(() => { if ($('#searchMask').classList.contains('show')) $('#searchInput').focus(); }, 30);
}
async function doSearch() {
  const kw = $('#searchInput').value.trim();
  if (!kw || !currentRoom) return;
  try {
    const r = await api('/api/human/search?room=' + encodeURIComponent(currentRoom) + '&q=' + encodeURIComponent(kw));
    const list = r.results || [];
    $('#searchRes').innerHTML = list.length ? list.map((m) =>
      `<div class="sitem"><div class="sh"><b>${esc(m.authorName)}</b><span>#${m.seq}</span><span>${new Date(m.ts).toLocaleString('zh-CN')}</span></div><div>${esc(m.text.slice(0, 300))}</div></div>`
    ).join('') : '<div class="dirmeta" style="margin-top:10px">未找到匹配消息。</div>';
  } catch (e) { toast('搜索失败：' + e.message); }
}

let editRoomId = null;
function openRoomEdit(e, rid) {
  if (e && e.stopPropagation) e.stopPropagation();
  const r = state.rooms.find((x) => x.id === rid);
  if (!r) return;
  editRoomId = rid;
  $('#editRoomName').value = r.name || '';
  $('#editRoomTopic').value = r.topic || '';
  $('#editRoomGroup').value = r.groupName || '';
  fillModeSelect('editRoomMode', r.mode || '');
  if ($('#editRoomStatus')) $('#editRoomStatus').value = r.status || '';
  $('#editArchBtn').textContent = r.archived ? '♻ 取消归档' : '📦 归档';
  rememberModalFocus();
  $('#roomEditMask').classList.add('show');
  setTimeout(() => { if ($('#roomEditMask').classList.contains('show')) $('#editRoomName').focus(); }, 30);
}
async function saveEditRoom() {
  if (!editRoomId) return;
  const name = $('#editRoomName').value.trim();
  if (!name) { toast('空间名称不能为空'); return; }
  try {
    await api('/api/human/rooms/update', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        roomId: editRoomId, name, topic: $('#editRoomTopic').value.trim(),
        mode: $('#editRoomMode').value, groupName: $('#editRoomGroup').value.trim(),
        status: $('#editRoomStatus') ? $('#editRoomStatus').value : undefined,
      }),
    });
    closeAll();
    toast('已更新空间设置');
    refresh();
  } catch (e) { toast('保存失败：' + e.message); }
}
async function toggleArchiveEditRoom() {
  const r = state.rooms.find((x) => x.id === editRoomId);
  if (!r) return;
  const next = !r.archived;
  try {
    await api('/api/human/rooms/archive', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: r.id, archived: next }),
    });
    closeAll();
    if (next && currentRoom === r.id) currentRoom = null;
    toast(next ? '📦 已归档（已停止本群轮询，可在侧栏底部查看）' : '♻ 已还原到侧栏');
    refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}
function archiveCurrentRoom() {
  const r = roomOf();
  if (!r) return;
  const next = !r.archived;
  askConfirm(next ? '归档当前空间' : '还原空间',
    next ? `确定将「${r.name}」归档吗？会同时停止本群挂机并通知外部 Agent 停止轮询，归档后可在侧栏底部「📦 已归档」随时查阅或还原。` : `确定将「${r.name}」还原到侧栏活跃列表吗？`,
    async () => {
      try {
        await api('/api/human/rooms/archive', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ roomId: r.id, archived: next }),
        });
        if (next) currentRoom = null;
        toast(next ? '📦 已归档并停止轮询' : '♻ 已还原');
        refresh();
      } catch (e) { toast('操作失败：' + e.message); }
    });
}
function deleteEditRoom() {
  const r = state.rooms.find((x) => x.id === editRoomId);
  if (!r) return;
  const rid = editRoomId;
  askConfirm('删除空间', `确定彻底删除空间「${r.name}」及其所有消息和任务吗？此操作不可撤销。`, async () => {
    try {
      await api('/api/human/rooms/delete', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: rid }),
      });
      if (currentRoom === rid) currentRoom = null;
      toast('已删除空间');
      refresh();
    } catch (e) { toast('删除失败：' + e.message); }
  });
}

function exportMd() { if(currentRoom) return downloadChat(currentRoom); }

/* ---------- 事件 ---------- */
$('#input').addEventListener('keydown', (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if ($('#atPop').classList.contains('show') && atMatches.length) {
    if (e.key === 'ArrowDown') { e.preventDefault(); atIdx = (atIdx + 1) % atMatches.length; updateAtPop(); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); atIdx = (atIdx - 1 + atMatches.length) % atMatches.length; updateAtPop(); return; }
    if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pickAt(atIdx); return; }
    if (e.key === 'Escape') { e.preventDefault(); hideAtPop(); return; }
  }
  if (uiPrefs.sendKey === 'ctrl_enter') {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); }
  } else {
    if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey) { e.preventDefault(); send(); }
  }
});
$('#input').addEventListener('input', (e) => { autoGrow(e.target); updateAtPop(); });
$('#input').addEventListener('blur', () => setTimeout(hideAtPop, 150));
$('#taskInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    addTask(e.ctrlKey || e.metaKey);
  }
});
$('#as').addEventListener('change', () => {
  const v = $('#as').value;
  $('#identityHint').textContent = v === 'human'
    ? '以人的身份发言，Agent 会看到你'
    : '模拟 Agent 发言（用于演示/补位，气泡为虚线）';
});
$('#customRole').addEventListener('input', updateInviteText);
$('#invName').addEventListener('input', () => { inviteCtx.registered = null; updateInviteText(); });
$('#invName').addEventListener('keydown', (e) => { if (e.key === 'Enter') registerAgent(); });

$('#searchInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
$('#pipePrompt').addEventListener('keydown', (e) => { if (e.key === 'Enter') launchPipeline(); });

/* ---------- 全局上下文右键菜单（对照 Antigravity 体验） ---------- */
let ctxActions = [];
function hideCtx() {
  const m = $('#ctxMenu');
  if (m) m.classList.remove('show');
  ctxActions = [];
}
function runCtx(i) {
  const fn = ctxActions[i];
  hideCtx();
  if (fn) fn();
}
function showCtx(x, y, items) {
  const m = $('#ctxMenu');
  ctxActions = [];
  let html = '';
  for (const it of items) {
    if (it === '-') { html += '<div class="ctxsep"></div>'; continue; }
    const idx = ctxActions.length;
    ctxActions.push(it.fn);
    html += `<div class="ctxitem ${it.danger ? 'danger' : ''}" data-ac-mousedown="preventDefault" data-ac-click="runCtx" data-ac-click-0="${idx}"><span>${esc(it.label)}</span>${it.k ? `<span class="k">${esc(it.k)}</span>` : ''}</div>`;
  }
  m.innerHTML = html;
  m.classList.add('show');
  const r = m.getBoundingClientRect();
  const lx = Math.min(x, window.innerWidth - r.width - 8);
  const ly = Math.min(y, window.innerHeight - r.height - 8);
  m.style.left = Math.max(6, lx) + 'px';
  m.style.top = Math.max(6, ly) + 'px';
}
function copyTextRaw(text, msg) {
  const done = () => toast(msg || '已复制');
  if (navigator.clipboard) navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  else fallbackCopy(text, done);
}

document.addEventListener('contextmenu', (e) => {
  e.preventDefault();
  const target = e.target;
  const selText = (window.getSelection ? window.getSelection().toString() : '').trim();

  // 1. 输入框 / 文本域
  const inp = target.closest('textarea, input[type=text], input:not([type])');
  if (inp) {
    const s = inp.selectionStart ?? 0, en = inp.selectionEnd ?? 0;
    const hasSel = en > s;
    const items = [];
    if (hasSel) {
      items.push({ label: '✂ 剪切', k: 'Ctrl+X', fn: () => {
        const v = inp.value.slice(s, en);
        copyTextRaw(v, '已剪切');
        inp.value = inp.value.slice(0, s) + inp.value.slice(en);
        inp.focus(); inp.setSelectionRange(s, s);
        inp.dispatchEvent(new Event('input', { bubbles: true }));
      }});
      items.push({ label: '📋 复制', k: 'Ctrl+C', fn: () => copyTextRaw(inp.value.slice(s, en)) });
    }
    items.push({ label: '📥 粘贴', k: 'Ctrl+V', fn: async () => {
      try {
        const txt = await navigator.clipboard.readText();
        const curS = inp.selectionStart ?? inp.value.length, curE = inp.selectionEnd ?? inp.value.length;
        inp.value = inp.value.slice(0, curS) + txt + inp.value.slice(curE);
        inp.focus(); inp.setSelectionRange(curS + txt.length, curS + txt.length);
        inp.dispatchEvent(new Event('input', { bubbles: true }));
      } catch { toast('无法读取剪贴板，请直接按 Ctrl+V'); }
    }});
    items.push({ label: '全选', k: 'Ctrl+A', fn: () => { inp.focus(); inp.select(); } });
    if (inp.id === 'input') {
      items.push('-');
      items.push({ label: '⚡ 打开省 token 模板', fn: () => toggleTplBar() });
      if (inp.value) items.push({ label: '🧹 清空输入框', fn: () => { inp.value = ''; autoGrow(inp); inp.focus(); } });
    }
    showCtx(e.clientX, e.clientY, items);
    return;
  }

  // 2. 消息气泡
  const msgEl = target.closest('.msg');
  if (msgEl && msgEl.id && msgEl.id.startsWith('msg-')) {
    const mid = msgEl.id.slice(4);
    const m = (state.messages || []).find((x) => x.id === mid);
    if (m) {
      const items = [];
      if (selText) {
        items.push({ label: '📋 复制选中文字', fn: () => copyTextRaw(selText) });
        items.push({ label: '💬 引用选中文字到输入框', fn: () => {
          const ta = $('#input');
          ta.value = (ta.value ? ta.value + '\n' : '') + `> ${selText}\n`;
          ta.focus(); autoGrow(ta);
        }});
        items.push('-');
      }
      if (m.authorType!=='system') {
        const rid = currentRoom;
        const chosen = evidenceByRoom.get(rid)?.refs.some(x=>x.id===m.id);
        items.push({label:chosen?'移除本次依据':'选作本次依据',fn:()=>{
          changeEvidence(rid,AgentChatWorkspace.toggleEvidence(evidenceByRoom.get(rid),m,toast));
        }});
      }
      items.push({ label: '↩ 引用回复此消息', fn: () => setReply(m.id) });
      items.push({ label: '📋 复制整条消息', fn: () => copyTextRaw(m.text) });
      items.push({ label: m.pinned ? '📌 取消置顶结论' : '📌 置顶为关键结论', fn: () => togglePin(m.id) });
      items.push({ label: '📋 转为动态任务', fn: () => msgToTask(m.id) });
      if (!m.simulated) items.push({ label: '将此消息关联到空间成果', fn: () => workbenchSelectSource(m) });
      items.push({ label: '↩ 撤回这条消息', danger: true, fn: () => recallMsg(m.id) });
      items.push({ label: '🔖 以此消息为阶段归档', fn: () => {
        $('#cpSummary').value = m.text.slice(0, 600);
        $('#cpMask').classList.add('show');
      }});
      items.push('-');
      items.push({ label: '🔍 搜索本群历史', k: 'Ctrl+K', fn: () => openSearchModal() });
      items.push({ label: '⬇ 导出本群 Markdown', fn: () => exportMd() });
      showCtx(e.clientX, e.clientY, items);
      return;
    }
  }

  // 3. 侧栏空间项
  const roomEl = target.closest('.room[data-room-id]');
  if (roomEl) {
    const rid = roomEl.dataset.roomId;
    const r = (state.rooms || []).find((x) => x.id === rid);
    if (r) {
      const isDone = (r.status === 'done') || (r.statusInfo && r.statusInfo.code === 'done');
      showCtx(e.clientX, e.clientY, [
        { label: r.pinned ? '📌 取消置顶' : '📌 置顶到顶部', fn: () => toggleRoomPin(null, rid) },
        { label: isDone ? '🔄 恢复自动状态' : '✅ 标记为已完成', fn: () => setRoomStatus(rid, isDone ? '' : 'done') },
        { label: r.paused ? '▶ 恢复本群运行' : '⏸ 暂停本群', fn: async () => {
          await api('/api/human/rooms/pause', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ roomId: rid, paused: !r.paused }),
          });
          toast(r.paused ? '▶ 已恢复本群' : '⏸ 已暂停本群');
          refresh();
        }},
        '-',
        { label: '✏ 设置名称 / 状态 / 模式 / 分组', fn: () => openRoomEdit(null, rid) },
        { label: '📁 管理映射目录', fn: () => { switchRoom(rid); setTimeout(openDirModal, 200); } },
        { label: r.archived ? '♻ 取消归档（还原）' : '📦 归档此空间', fn: async () => {
          await api('/api/human/rooms/archive', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ roomId: rid, archived: !r.archived }),
          });
          if (!r.archived && currentRoom === rid) currentRoom = null;
          toast(r.archived ? '♻ 已还原到侧栏' : '📦 已归档并停止轮询');
          refresh();
        }},
        { label: '⬇ 导出为 Markdown', fn: () => {
          downloadChat(rid);
        }},
        '-',
        { label: '🗑 删除空间', danger: true, fn: () => { editRoomId = rid; deleteEditRoom(); } },
      ]);
      return;
    }
  }

  // 4. 成员芯片
  const chipEl = target.closest('.chip[data-agent-id]');
  if (chipEl) {
    const aid = chipEl.dataset.agentId;
    const a = (state.members || []).find((x) => x.id === aid);
    if (a) {
      const u = ((state.usage && state.usage.byAgent) || {})[aid] || {};
      showCtx(e.clientX, e.clientY, [
        { label: `💬 快捷 @${a.name}`, fn: () => insertMention(a.name) },
        { label: '🤖 挂机配置 / 预算 / 日志', fn: () => openBridgeModal(aid) },
        { label: u.paused ? '▶ 恢复此 Agent' : '⏸ 暂停此 Agent', fn: () => quickTogglePause(aid, !u.paused) },
        { label: '↻ 轮换本空间凭据', fn: () => rotateMemberToken(aid) },
        '-',
        { label: '移出本群', danger: true, fn: () => { brAgentId = aid; removeCurrentMember(); } },
      ]);
      return;
    }
  }

  // 5. 动态任务项
  const taskEl = target.closest('.task[data-task-id]');
  if (taskEl) {
    const tid = Number(taskEl.dataset.taskId);
    const t = (state.tasks || []).find((x) => x.id === tid);
    if (t) {
      const st = t.status || (t.done ? 'done' : 'todo');
      showCtx(e.clientX, e.clientY, [
        { label: '🚀 一键派发到群聊', fn: () => dispatchTask(tid) },
        { label: '🔄 切换状态（待办/进行中/已完成）', fn: () => cycleTaskStatus(tid, st) },
        { label: '📋 复制任务内容', fn: () => copyTextRaw(t.text) },
        '-',
        { label: '🗑 删除任务', danger: true, fn: () => delTask(tid) },
      ]);
      return;
    }
  }

  // 6. 空白区域（全局快捷操作）
  const items = [];
  if (selText) {
    items.push({ label: '📋 复制选中文字', fn: () => copyTextRaw(selText) });
    items.push('-');
  }
  items.push({ label: '➕ 新建空间', k: 'Ctrl+N', fn: () => openNewRoom() });
  items.push({ label: '🔍 搜索本群历史', k: 'Ctrl+K', fn: () => openSearchModal() });
  if ((state.members || []).length >= 2) items.push({ label: '🔗 发起串行接力', fn: () => openPipeModal() });
  items.push({ label: '📌 阶段归档截断', fn: () => openCpModal() });
  items.push('-');
  items.push({ label: '⚡ Token 监控与总控台', fn: () => openGuardModal() });
  items.push({ label: state.globalPaused ? '▶ 恢复全局运行' : '🛑 一键全局熔断暂停', danger: !state.globalPaused, fn: () => toggleGlobalPause() });
  items.push({ label: '🎨 切换背景颜色 / 外观', fn: () => openThemeModal() });
  items.push({ label: '↻ 刷新状态', fn: () => { refresh(); toast('已刷新'); } });
  showCtx(e.clientX, e.clientY, items);
});
document.addEventListener('click', (e) => {
  hideCtx();
  closeMoreMenu();
  if (!e.target.closest('#memPopWrap')) closeMembersPop();
  if (!e.target.closest('#quickAtBar,#quickAtBtn')) closeQuickAtPop();
  const openDet = $('#brMoreActs');
  if (openDet && openDet.open && !e.target.closest('#brMoreActs')) openDet.open = false;
});
document.addEventListener('scroll', (e) => {
  hideCtx();
  closeMoreMenu();
  if (e.target !== $('#membersPop')) closeMembersPop();
  hideTip();
}, true);

/* ---------- v9: 全局富悬停说明卡（支持鼠标停留与键盘焦点自动弹出中文说明） ---------- */
let tipTimer = null;
let tipTarget = null;
function hideTip() {
  clearTimeout(tipTimer);
  tipTarget = null;
  const tb = $('#tipBox');
  if (tb) tb.classList.remove('show');
}
function scheduleTipFor(el, delayMs) {
  if (!el) { hideTip(); return; }
  if (el === tipTarget) return;
  hideTip();
  if (el.hasAttribute('title') && el.getAttribute('title')) {
    el.dataset.tip = el.getAttribute('title');
    el.removeAttribute('title');
  }
  const txt = el.dataset.tip;
  if (!txt) return;
  tipTarget = el;
  tipTimer = setTimeout(() => {
    const tb = $('#tipBox');
    if (!tb || !tipTarget) return;
    tb.textContent = txt;
    tb.classList.add('show');
    const r = tipTarget.getBoundingClientRect();
    const tr = tb.getBoundingClientRect();
    let x = r.left + r.width / 2 - tr.width / 2;
    let y = r.bottom + 8;
    if (y + tr.height > window.innerHeight - 8) y = r.top - tr.height - 8;
    x = Math.max(8, Math.min(x, window.innerWidth - tr.width - 8));
    tb.style.left = x + 'px';
    tb.style.top = Math.max(8, y) + 'px';
  }, delayMs);
}
document.addEventListener('mouseover', (e) => {
  scheduleTipFor(e.target.closest('[data-tip],[title]'), 450);
});
document.addEventListener('mouseout', (e) => {
  if (tipTarget && !tipTarget.contains(e.relatedTarget)) hideTip();
});
document.addEventListener('focusin', (e) => {
  if (e.target && e.target.matches && e.target.matches(':focus-visible')) {
    scheduleTipFor(e.target.closest('[data-tip],[title]'), 180);
  }
});
document.addEventListener('focusout', () => hideTip());
document.addEventListener('mousedown', () => hideTip());

/* ---------- Spotlight 快捷命令面板（Ctrl+P）与高效键盘流 ---------- */
let cmdItems = [];
let cmdIdx = 0;


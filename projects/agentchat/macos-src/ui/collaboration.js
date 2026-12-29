/* The page keeps the pending operation ID until the server acknowledges the transaction. */
async function collaborationPost(operation, roomId, payload = {}) {
  const path = operation === 'direct' ? '/api/human/rooms/start' : '/api/human/collaboration/' + operation;
  const key = 'ac_pending_collaboration:' + roomId + ':' + operation;
  const signature = JSON.stringify(payload);
  let pending;
  try { pending = JSON.parse(localStorage.getItem(key)); } catch { }
  if (!pending || pending.signature !== signature) {
    pending = { signature, id: crypto.randomUUID() };
    localStorage.setItem(key, JSON.stringify(pending));
  }
  const result = await collaborationJson(path, { roomId, ...payload, operationId: pending.id });
  if (JSON.parse(localStorage.getItem(key) || 'null')?.id === pending.id) localStorage.removeItem(key);
  return result;
}

function collaborationJson(path, body, signal) {
  return api(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });
}

function customModePayload(prefix) {
  const select = $('#' + prefix + 'Mode');
  if (!select.value.startsWith('preset:') && select.value !== 'custom') return { mode: select.value };
  const custom = {
    name: $('#' + prefix + 'ModeName').value.trim(),
    instructions: $('#' + prefix + 'ModeInstructions').value.trim(),
  };
  if (!custom.name || !custom.instructions) throw new Error('请填写自定义模式名称和工作要求');
  return { mode: 'custom', customMode: custom, saveModePreset: $('#' + prefix + 'ModeSave').checked };
}

function setCustomMode(prefix, snapshot = null) {
  const select = $('#' + prefix + 'Mode');
  let mode = snapshot;
  if (select.value.startsWith('preset:')) {
    const name = select.value.slice(7);
    mode = { name, instructions: state.prefs?.customRoomModes?.[name] || '' };
  }
  if (mode) {
    $('#' + prefix + 'ModeName').value = mode.name || '';
    $('#' + prefix + 'ModeInstructions').value = mode.instructions || '';
  }
  $('#' + prefix + 'CustomMode').hidden = select.value !== 'custom' && !select.value.startsWith('preset:');
}

function updateWizardPath() {
  const discuss = $('#wLaunchPath').value === 'discussion';
  $('#wPromptLabel').textContent = discuss ? '讨论参考（可跳过，正文可留空）' : '工作任务 Prompt（派发前填写）';
  $('#wPromptText').placeholder = discuss ? '可补充背景或附件，也可以直接进入下一步。' : '填写本次协作的任务指令。';
  $('#wSeqOption').hidden = discuss;
  $('#wLaunchButton').textContent = discuss ? '唤醒成员并开始讨论' : '开始派发';
}

let wizardModelGeneration = 0, lastModelCheck = 0;
function refreshModelsIfStale() {
  if (Date.now() - lastModelCheck > 60000) readWizardModels();
}
async function readWizardModels() {
  const clientId = $('#wClientSel').value;
  const generation = ++wizardModelGeneration;
  const status = $('#wModelSource');
  const list = $('#wModelList');
  const mode = $('#wListenMode').value;
  const local = mode === 'headless_cli';
  $('#wModelInput').hidden = mode === 'long_poll';
  $('#wModelRefresh').hidden = !local;
  const modelLabel = $('label[for="wModelInput"]');
  modelLabel.hidden = mode === 'long_poll';
  modelLabel.textContent = local ? '本次指定模型' : '外部选模备注（选填，不控制客户端）';
  $('#wModelInput').placeholder = local ? '留空沿用客户端默认' : '仅作备注';
  lastModelCheck = Date.now();
  if (!local) {
    list.replaceChildren();
    status.textContent = mode === 'window_push' ? (clientId ? '' : '未选本机客户端 · ') + '模型由外部客户端选择' : '仅显示客户端实际回报的模型';
    return;
  }
  status.textContent = clientId ? '正在读取本机模型…' : '未选本机客户端，可手填或留空。';
  list.replaceChildren();
  if (!clientId) return;
  try {
    const data = await collaborationJson('/api/human/models/probe', {
      clientId, roomId: wizRoomId, agentId: wizardMemberEdit?.agentId || '',
    }, AbortSignal.timeout(12000));
    if (generation !== wizardModelGeneration || clientId !== $('#wClientSel').value) return;
    const labels = [data.cliStatus,
      '刷新于 ' + new Date(data.checkedAt).toLocaleString(), '列表可见不代表账号调用成功'];
    if (data.lastSuccess) labels.push('该成员上次成功回报 ' + data.lastSuccess);
    if (data.runtime) labels.push(data.runtime.source + '　' + data.runtime.id);
    if (data.default) {
      labels.push(data.default.source + '　' + data.default.id);
    } else if (!data.recent) {
      labels.push('未读取到本机配置默认模型');
    }
    if (data.recent) labels.push(data.recent.source + '　' + data.recent.id);
    const live = data.models.filter(m => m.kind === 'supported' || m.kind === 'available');
    if (live.length) {
      labels.push(live[0].source + ' ' + live.length + ' 项');
    } else if (data.models.length) {
      labels.push(data.models[0].source + ' ' + data.models.length + ' 项');
    }
    if (data.notice) labels.push(data.notice);
    status.textContent = labels.join(' · ');
    if (wizardMemberEdit?.access && wizardMemberEdit.clientType === clientId) {
      Object.assign(wizardMemberEdit.access, {checkedAt:data.checkedAt, cliStatus:data.cliStatus});
      renderWizRoles();
    }
    list.innerHTML = data.models.map(m => '<option value="' + esc(m.id) + '" label="' + esc(m.source) + '"></option>').join('');
  } catch {
    if (generation === wizardModelGeneration) status.textContent = '模型读取失败，可重新读取、手填或留空。';
  }
}

let wizardMemberEdit = null;
function syncWizardMembers() {
  if (wizRoomId !== state.room?.id) return;
  const old = new Map(wizRoles.map(member => [member.agentId, member]));
  wizRoles = state.members.map(member => ({
    ...member, agentId: member.id, setupPrompt: old.get(member.id)?.setupPrompt || '',
  }));
}

function editWizardMember(index) {
  const member = wizRoles[index];
  wizardModelDrafts.clear();
  wizardMemberEdit = member;
  $('#wRoleName').value = member.role || '协作者';
  $('#wMemberName').value = member.name;
  const bound = [...$('#wClientSel').options].some(option => option.value === member.clientType);
  $('#wClientSel').value = bound ? member.clientType : '';
  $('#wBrand').value = bound ? '' : member.clientType;
  $('#wListenMode').value = member.listenMode === 'unconfirmed' ? 'long_poll' : member.listenMode;
  $('#wPushHandoff').value = member.pushHandoff || 'text';
  $('#wPollTimeout').value = member.pollTimeout || 55;
  $('#wModelInput').value = member.model || '';
  const mOpt = (state.runOptions && state.runOptions[member.agentId]) || {};
  if ($('#wEffort')) $('#wEffort').value = mOpt.effort || '';
  if ($('#wContext')) $('#wContext').value = mOpt.context ? String(mOpt.context) : '';
  if ($('#wContextWindow')) $('#wContextWindow').value = mOpt.contextWindow || '';
  onWizListenModeChange();
  readWizardModels();
  $('#wRegisterActions').hidden = true;
  $('#wEditActions').hidden = false;
  $('#wMemberName').focus();
}

function cancelWizardEdit() {
  wizardModelDrafts.clear();
  wizardMemberEdit = null;
  $('#wRegisterActions').hidden = false;
  $('#wEditActions').hidden = true;
  $('#wMemberName').value = '';
  $('#wRoleName').value = '';
}

async function saveWizardMember() {
  const member = wizardMemberEdit;
  if (!member) return;
  const mode = $('#wListenMode').value;
  try {
    await collaborationJson('/api/human/members/edit', {
      roomId: wizRoomId, agentId: member.agentId, memberConfigVer: member.memberConfigVer,
      name: $('#wMemberName').value, role: $('#wRoleName').value,
      clientType: $('#wClientSel').value || (mode === 'window_push' ? $('#wBrand').value.trim() : ''),
      convTitle: member.convTitle, model: mode === 'long_poll' ? member.model || '' : $('#wModelInput').value, listenMode: mode,
      pushHandoff: mode === 'window_push' ? $('#wPushHandoff').value : '',
      pollTimeout: Number($('#wPollTimeout').value),
    });
    const baseOpt = { ...((state.runOptions && state.runOptions[member.agentId]) || {}) };
    if ($('#wEffort') && $('#wEffort').value) baseOpt.effort = $('#wEffort').value; else delete baseOpt.effort;
    if ($('#wContext') && $('#wContext').value) baseOpt.context = Number($('#wContext').value); else delete baseOpt.context;
    if ($('#wContextWindow') && $('#wContextWindow').value) baseOpt.contextWindow = $('#wContextWindow').value; else delete baseOpt.contextWindow;
    await collaborationJson('/api/human/run-options', {
      roomId: wizRoomId, scope: member.agentId, preferences: baseOpt,
    });
    member.setupPrompt = '';
    cancelWizardEdit();
    await refresh();
    syncWizardMembers();
    renderWizRoles();
  } catch (error) { toast(error.message); }
}

async function setWizardLead(index) {
  const member = wizRoles[index];
  try {
    await collaborationPost('lead', wizRoomId, { agentId: member.agentId });
    await refresh();
    renderWizRoles();
  } catch (error) { toast(error.message); }
}

async function removeWizardMember(index) {
  const member = wizRoles[index];
  if (!confirm('将 ' + member.name + ' 从此空间移除？原有消息和任务记录会保留。')) return;
  try {
    await collaborationJson('/api/human/members/remove', {
      roomId: wizRoomId, agentId: member.agentId, waitForTasks: true,
    });
    if (wizardMemberEdit?.agentId === member.agentId) cancelWizardEdit();
    await refresh();
    syncWizardMembers();
    renderWizRoles();
    saveWizDraft();
  } catch (error) { toast(error.message); }
}

const wakeNotes = new Map();
async function wakeCollaborationMembers(roomId, members) {
  const notes = wakeNotes.get(roomId) || new Map();
  wakeNotes.set(roomId, notes);
  for (const member of members) {
    notes.set(member.agentId || member.id, 'waking');
  }
  if (currentRoom === roomId) renderCollaboration();
  for (const member of members) {
    const id = member.agentId || member.id;
    try {
      const reply = await collaborationJson('/api/human/agents/wake', {
        roomId, agentId: id, wakeOnly: true,
      });
      notes.set(id, reply.readiness || (reply.ok ? 'manual' : 'failed'));
    } catch {
      notes.set(id, 'failed');
    }
    if (currentRoom === roomId) renderCollaboration();
  }
  if (currentRoom === roomId) refresh();
}

function chatLead(members = state.members || []) {
  const collab = state.collaboration;
  if (collab?.leadId || (collab?.phase && collab.phase !== 'setup')) {
    return members.find(m => m.id === collab.leadId);
  }
  const flagged = members.filter(m => m.isLead);
  return flagged.length === 1 ? flagged[0] : null;
}

function toggleTeamPanel(open = $('#teamPanel').hidden) {
  const panel = $('#teamPanel');
  if (panel.hidden === !open) return;
  if (open && drawerOpen) toggleDrawer(false);
  panel.hidden = !open;
  $('#teamToggle').setAttribute('aria-expanded', String(open));
  if (open) {
    panel.scrollTop = 0;
    panel.querySelector('button')?.focus({preventScroll:true});
  } else if (panel.contains(document.activeElement)) {
    $('#teamToggle').focus({preventScroll:true});
  }
}
document.addEventListener('pointerdown', event => {
  if (!$('#teamPanel').hidden && !event.target.closest('#teamPanel,#teamToggle,.mask,.ctx,.modal')) {
    toggleTeamPanel(false);
  }
});

function renderCollaboration() {
  const container = $('#collaborationBar');
  const details = $('#collaborationAssignmentsMask');
  if (details.classList.contains('show') && details.dataset.roomId !== currentRoom) closeAll();
  const collab = state.collaboration;
  const phase = collab?.phase;
  const discussing = phase === 'discussion';
  const isFree = phase === 'free';
  container.hidden = !discussing && !isFree && !(collab?.assignments?.length);
  const members = state.members || [];
  const lead = chatLead(members);
  const title = lead ? '未点名时由 ' + lead.name + ' 接单' : '尚未指定唯一牵头人';
  if ($('#teamLead').textContent !== title) $('#teamLead').textContent = title;
  $('#teamSetup').hidden = discussing;
  const phaseName = discussing ? '讨论中' : isFree ? '自由执行' : phase === 'assigned' ? '已分工' : '协作设置';
  $('#teamToggle').dataset.tip = phaseName + ' · ' + title + ' · 管理成员与工作目录';
  $('#teamToggle').classList.toggle('has-pending', Boolean(collab?.planError ||
    collab?.rosterChanged || collab?.assignments?.some(item => item.status === 'waiting')));
  if (container.hidden && container.firstChild) container.replaceChildren();
  const notes = wakeNotes.get(currentRoom);
  const stages = { waking: '正在唤醒', ready: '已值守', manual: '需人工接入', failed: '唤醒失败' };
  const statuses = members.map(m => {
    const tracked = notes?.get(m.id);
    const active = m.bridge?.running || (m.listenMode === 'long_poll' && m.pollActive);
    return [m, active ? 'ready' : tracked === 'ready' ? 'manual' : tracked || 'manual'];
  });
  const signature = JSON.stringify([currentRoom, collab, statuses.map(([m, status]) => [m.id, m.name, status])]);
  if (container.dataset.signature === signature) return;
  container.dataset.signature = signature;
  if (details.classList.contains('show') && state.room?.id === currentRoom) {
    renderCollaborationAssignments();
  }
  if (container.hidden) return;
  const launchIssue = statuses.some(([, status]) => status === 'failed');
  const underway = collab.delivery && ['pending', 'active', 'sent_unknown'].includes(collab.delivery.status);
  const assignments = collab.assignments || [];
  const waiting = assignments.filter(item => item.status === 'waiting');
  if (discussing) {
    container.innerHTML = '<strong>讨论中</strong><span>（' + (lead ? '@成员 可邀请对方参与，讨论期间只提意见，不改文件' : '请先选择一名牵头') + '）</span>' +
      (underway ? '<span class="collaboration-attention">群聊 #' + collab.delivery.sourceSeq + ' · 等待牵头处理</span>' : '') +
      '<button type="button" class="primary" data-ac-click="exitDiscussionAndStart" title="立即解除讨论锁定并让牵头按已定口径 @同事 开干出成果">🚀 结束讨论 · 直接开干</button>' +
      '<button type="button" data-ac-click="requestCollaborationPlan" ' + (lead ? '' : 'disabled') + '>📋 请牵头拟分工</button>' +
      '<button type="button" data-ac-click="openCollaborationEditor">' + (collab.draft?.tasks ? '查看派单草稿' : '手动编辑草稿') + '</button>' +
      '<button type="button" data-ac-click="openWizardForCurrentMembers">更换牵头／配置成员</button>' +
      (lead && lead.listenMode !== 'window_push' && statuses.find(([m]) => m.id === lead.id)?.[1] !== 'ready'
        ? '<button type="button" data-ac-click="connectDiscussionLead">接入牵头</button>' : '') +
      (launchIssue ? '<button type="button" data-ac-click="retryCollaborationWake">重试失败成员</button>' : '') +
      '<div class="collaboration-members">' + statuses.map(([m, status]) =>
        '<span class="collaboration-member">' + esc(m.name) + ' · ' + stages[status] + '</span>').join('') + '</div>' +
      (collab.planError || collab.rosterChanged ? '<span class="collaboration-note">' +
        esc(collab.planError || '成员配置有更新，请重新核对草稿并保存。') + '</span>' : '');
  } else if (isFree) {
    container.innerHTML = '<strong>自由执行中</strong><span>' +
      (lead ? '牵头 · ' + esc(lead.name) + ' · 各成员可正常 @ 接单协同' : '各成员可正常 @ 接单协同') +
      '</span><button type="button" data-ac-click="reenterDiscussion" title="切回讨论锁定阶段，由牵头收口新一轮目标、口径或分工">💬 重新进入讨论</button>' +
      (assignments.length ? '<button type="button" data-ac-click="showCollaborationAssignments">查看分工与讨论来源</button>' : '');
  } else {
    container.innerHTML = '<strong>已确认分工</strong><span>' + assignments.length + ' 项' +
      (waiting.length ? ' · ' + waiting.length + (waiting.some(x => x.pendingQuestions?.length) ? ' 项等待正文或拍板' : ' 项等待前置正文') : '') +
      '</span><button type="button" data-ac-click="showCollaborationAssignments">查看分工与讨论来源</button>' +
      '<button type="button" data-ac-click="reenterDiscussion" title="切回讨论锁定阶段，由牵头收口新一轮目标、口径或分工">💬 重新进入讨论</button>';
    const next = waiting.find(item => item.pendingQuestions?.length || item.pendingInputs?.length);
    if (next) {
      const summary = document.createElement('div');
      summary.className = 'collaboration-note collaboration-waiting';
      const assignee = members.find(member => member.id === next.agentId);
      summary.textContent = (assignee?.name || next.itemId) + '等待 ' +
        next.pendingInputs.map(followupSummary).concat((next.pendingQuestions || []).map(q => '拍板：' + q)).join('、');
      container.append(summary);
    }
  }
}

function connectDiscussionLead() {
  const id = state.collaboration?.leadId;
  return id ? wakeAgent(id) : undefined;
}

function retryCollaborationWake() {
  const notes = wakeNotes.get(currentRoom);
  return wakeCollaborationMembers(currentRoom, state.members.filter(m => notes?.get(m.id) === 'failed'));
}

let collaborationPlanRequestInFlight = false;
async function exitDiscussionAndStart(kickoff = true) {
  if (!currentRoom) return;
  try {
    await collaborationPost('exit-discussion', currentRoom, { kickoff: !!kickoff });
    toast(kickoff ? '已解除讨论锁定，已通知牵头立即分工开干' : '已解除讨论锁定，进入自由执行阶段');
    await refresh();
  } catch (error) { toast('解除失败：' + error.message); }
}

async function reenterDiscussion() {
  if (!currentRoom) return;
  try {
    const members = state.members || [];
    let leadId = state.collaboration?.leadId || '';
    if (!leadId || !members.some(m => m.id === leadId)) {
      const pick = members.find(m => m.isLead) || members[0];
      if (!pick) { toast('当前空间暂无成员，请先邀请 Agent'); return; }
      await collaborationPost('lead', currentRoom, { agentId: pick.id });
    }
    await collaborationPost('begin', currentRoom, {});
    toast('已重新进入讨论阶段（当前由牵头收口讨论）');
    await refresh();
  } catch (error) { toast(error.message || '切回讨论失败'); }
}

async function requestCollaborationPlan() {
  if (collaborationPlanRequestInFlight) return;
  collaborationPlanRequestInFlight = true;
  try {
    await collaborationPost('request-plan', currentRoom, { revision: state.collaboration.revision });
    toast('已请牵头拟定分工');
    await refresh();
  } catch (error) { toast(error.message); }
  finally { collaborationPlanRequestInFlight = false; }
}

let collaborationEditor;
function openCollaborationEditor() {
  const membership = state.members.map(m => ({ id: m.id, name: m.name, role: m.role }));
  const draft = state.collaboration.draft || {};
  collaborationEditor = { roomId: currentRoom, revision: state.collaboration.revision, membership };
  $('#collaborationGoal').value = draft.goal || '';
  $('#collaborationScope').value = draft.scope || '';
  $('#collaborationAcceptance').value = draft.acceptance || '';
  $('#collaborationTasks').replaceChildren();
  $('#collaborationError').textContent = state.collaboration.rosterChanged
    ? '成员配置已更新，请重新核对并保存。' : '';
  for (const task of draft.tasks || []) addCollaborationTask(task);
  if (!draft.tasks?.length) addCollaborationTask();
  initVerification(collaborationEditor, draft.verification);
  rememberModalFocus();
  $('#collaborationEditorMask').classList.add('show');
}

function addCollaborationTask(task = {}) {
  const tasks = $('#collaborationTasks');
  const ids = new Set([...tasks.querySelectorAll('[name="id"]')].map(el => el.value));
  let n = 1;
  while (ids.has('t' + n)) n++;
  const element = document.createElement('div');
  element.className = 'collaboration-task';
  element.innerHTML = '<div class="collaboration-task-head">' +
    '<input name="id" aria-label="任务编号" placeholder="任务编号" maxlength="40">' +
    '<select name="agentId" aria-label="任务负责人"><option value="">请选择成员</option>' +
    collaborationEditor.membership.map(m => '<option value="' + esc(m.id) + '">' +
      esc(m.name + ' · ' + (m.role || '协作者')) + '</option>').join('') + '</select>' +
    '<button type="button">删除此项</button></div>' +
    '<textarea name="prompt" aria-label="单项任务 Prompt" placeholder="单项任务 Prompt" maxlength="16000"></textarea>' +
    '<div class="grid2"><input name="inputs" aria-label="输入材料" placeholder="输入材料（可选）">' +
    '<input name="deliverable" aria-label="交付物" placeholder="交付物（可选）"></div>' +
    '<input name="outputFile" aria-label="输出工作文件" placeholder="输出工作文件相对路径（可选，如 成果/报告.docx）">' +
    '<input name="dependsOn" aria-label="前置任务编号" placeholder="前置任务编号，用逗号分隔">';
  element.querySelector('[name="id"]').value = task.id || 't' + n;
  for (const name of ['agentId', 'prompt', 'inputs', 'deliverable', 'outputFile']) {
    element.querySelector('[name="' + name + '"]').value = task[name] || '';
  }
  element.querySelector('[name="dependsOn"]').value = (task.dependsOn || []).join(', ');
  addReviewFields(element, task, collaborationEditor.membership);
  element.querySelector('button').onclick = () => { element.remove(); renderCheckTasks(); previewCollaborationPlan(); };
  element.addEventListener('change', event => {
    if (['id', 'agentId', 'dependsOn', 'outputFile', 'prompt', 'inputs', 'deliverable'].includes(event.target.name)) {
      renderCheckTasks();
      previewCollaborationPlan();
    }
  });
  tasks.append(element);
  renderCheckTasks();
}

let collaborationPreviewSeq = 0;

function isCollaborationRevisionStale(editor) {
  return Boolean(
    editor
    && state.collaboration
    && state.collaboration.roomId === editor.roomId
    && typeof state.collaboration.revision === 'number'
    && state.collaboration.revision !== editor.revision
  );
}

async function previewCollaborationPlan() {
  if (!collaborationEditor || collaborationEditor.roomId !== currentRoom) return;
  const editor = collaborationEditor;
  const roomId = editor.roomId;
  const seq = ++collaborationPreviewSeq;
  let box = $('#collaborationPreviewBox');
  if (!box) {
    box = document.createElement('div');
    box.id = 'collaborationPreviewBox';
    box.className = 'wb-meta';
    $('#collaborationError')?.before(box);
  }
  if (isCollaborationRevisionStale(editor)) {
    box.innerHTML = '<div class="collaboration-note">⚠ 计划修订已过期，禁止按旧计划确认，请关闭并重新打开分工编辑器后再核对</div>';
    return;
  }
  try {
    const tasks = [...$('#collaborationTasks').children].map(row => {
      const task = Object.fromEntries([...row.querySelectorAll('[name]')].map(input => [input.name, input.value.trim()]));
      task.dependsOn = task.dependsOn.split(/[,，\s]+/).filter(Boolean);
      return task;
    });
    const draft = {
      goal: $('#collaborationGoal').value, scope: $('#collaborationScope').value,
      acceptance: $('#collaborationAcceptance').value, tasks,
    };
    const res = await api('/api/human/planner/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId, draft }),
    });
    if (seq !== collaborationPreviewSeq || !collaborationEditor || collaborationEditor.roomId !== roomId) return;
    if (isCollaborationRevisionStale(collaborationEditor)) {
      box.innerHTML = '<div class="collaboration-note">⚠ 计划修订已过期，禁止按旧计划确认，请关闭并重新打开分工编辑器后再核对</div>';
      return;
    }
    const stageStr = (res.stages || []).map(s => `第${s.stage}波(${s.parallel ? '并行' : '串行'})：${s.taskIds.join('、')}`).join(' → ');
    const conflictHtml = (res.writeConflicts || []).map(c => `<div class="collaboration-note">⚠ ${esc(c.suggestion)}</div>`).join('');
    const issueHtml = (res.issues || []).map(i => `<div class="collaboration-note">✕ [${esc(i.location)}] ${esc(i.message)}</div>`).join('');
    box.innerHTML = `<div><strong>只读计划预览</strong> · 预计调用 ${res.estimatedMinCalls}–${res.estimatedMaxCalls} 单${stageStr ? ' · ' + esc(stageStr) : ''}</div>${conflictHtml}${issueHtml}`;
  } catch (err) {
    if (seq !== collaborationPreviewSeq || !collaborationEditor || collaborationEditor.roomId !== roomId) return;
    box.innerHTML = `<div class="collaboration-note">✕ 计划预览失败：${esc(err?.message || '请求失败')}</div>`;
  }
}

let collaborationSaveInFlight = false;
async function saveCollaborationEditor(confirmDispatch) {
  if (collaborationSaveInFlight || !collaborationEditor) return;
  const editor = collaborationEditor;
  if (editor.roomId !== currentRoom) return;
  if (confirmDispatch && isCollaborationRevisionStale(editor)) {
    $('#collaborationError').textContent = '计划修订已过期，禁止按旧计划确认，请关闭并重新打开分工编辑器后再核对确认';
    return;
  }
  collaborationSaveInFlight = true;
  try {
    const tasks = [...$('#collaborationTasks').children].map(row => {
      const task = Object.fromEntries([...row.querySelectorAll('[name]')].map(input => [input.name, input.value.trim()]));
      task.dependsOn = task.dependsOn.split(/[,，\s]+/).filter(Boolean);
      return task;
    });
    const draft = {
      goal: $('#collaborationGoal').value, scope: $('#collaborationScope').value,
      acceptance: $('#collaborationAcceptance').value, tasks, ...verificationDraft(),
    };
    if (!editor.saved || editor.saved !== JSON.stringify(draft)) {
      const saved = await collaborationPost('save-plan', editor.roomId, { revision: editor.revision, draft });
      editor.revision = saved.revision;
      editor.saved = JSON.stringify(draft);
    }
    if (confirmDispatch) {
      await collaborationPost('confirm', editor.roomId, { revision: editor.revision });
    }
    closeAll();
    await refresh();
    toast(confirmDispatch ? '已按确认的分工正式派发' : '已保存派单草稿');
  } catch (error) {
    $('#collaborationError').textContent = error.message;
  } finally {
    collaborationSaveInFlight = false;
  }
}

const reviewStates = {execution:'执行中',review:'独立审计中', revision:'整改中', decision:'待拍板',
  paused:'已暂停',accept:'待验收',archived:'已归档', stopped:'已终止'};

function followupSummary(input) {
  const body = input.deliverable || ('任务 ' + input.taskId + ' 正文');
  if (reviewStates[input.status]) return body + '（' + reviewStates[input.status] + '）';
  return body + '（' + input.agentName + (input.awaitingHumanBody ? '的回复待人工代传' : '待交付') + '）';
}

function renderCollaborationAssignments() {
  const items = state.collaboration?.assignments || [];
  const labels = { waiting: '等待前置成果', pending: '待领取', active: '进行中', completed: '已完成',
    failed: '失败', cancelled: '已取消', sent_unknown: '待核实' };
  const container = $('#collaborationAssignmentList');
  const modal = container.closest('.modal');
  const scrollTop = modal.scrollTop;
  const focused = modal.contains(document.activeElement) ? document.activeElement : null;
  const existing = new Map([...container.children].map(row => [row.dataset.assignmentKey, row]));
  const members = new Map(state.members.map(member => [member.id, member.name]));
  const roomId = currentRoom;
  let nextRow = container.firstElementChild;
  for (const item of items) {
    const key = JSON.stringify([item.batchId, item.itemId]);
    let row = existing.get(key);
    if (!row) {
      row = document.createElement('div');
      row.className = 'collaboration-task';
      row.dataset.assignmentKey = key;
      row.innerHTML = '<strong></strong><p></p><ul></ul><button type="button"></button>';
    }
    existing.delete(key);
    const [heading, detail, missing, source] = row.children;
    heading.textContent = item.itemId + ' · ' + (members.get(item.agentId) || '历史成员') +
      ' · ' + (reviewStates[item.reviewState] || labels[item.status] || item.status);
    detail.textContent = item.deliverable || '';
    const missingEntries = (item.pendingInputs || []).map(input => {
      const entry = document.createElement('li');
      entry.textContent = '缺少 ' + followupSummary(input);
      return entry;
    });
    for (const q of item.pendingQuestions || []) {
      const entry = document.createElement('li');
      entry.textContent = '待拍板：' + q;
      missingEntries.push(entry);
    }
    missing.replaceChildren(...missingEntries);
    const latest = item.sources.at(-1);
    source.hidden = !latest;
    source.onclick = null;
    if (latest) {
      source.textContent = '定位讨论 #' + latest.seq;
      source.onclick = () => { closeAll(); wbJump(roomId, latest.id, latest.seq); };
    }
    if (row !== nextRow) container.insertBefore(row, nextRow);
    nextRow = row.nextElementSibling;
  }
  for (const row of existing.values()) row.remove();
  if (focused && (document.activeElement !== focused || focused.hidden)) {
    const target = focused.isConnected && !focused.hidden ? focused : modal.querySelector('.acts button');
    target.focus({ preventScroll: true });
  }
  modal.scrollTop = scrollTop;
}

function showCollaborationAssignments() {
  if (state.room?.id !== currentRoom) return;
  const mask = $('#collaborationAssignmentsMask');
  renderCollaborationAssignments();
  mask.dataset.roomId = currentRoom;
  rememberModalFocus();
  mask.classList.add('show');
}

/* 跨空间总览、来源定位与空间成果共用一个面板。 */
const wb = document.createElement('dialog');
wb.id = 'workbench';
wb.setAttribute('aria-labelledby', 'wb-title');
wb.innerHTML = '<div class="wb-head"><h2 id="wb-title"></h2><button type="button" id="wb-close" aria-label="关闭面板">关闭</button></div><div id="wb-content"></div>';
document.body.append(wb);

const wbHistoryButton = document.createElement('button');
wbHistoryButton.type = 'button';
wbHistoryButton.id = 'wb-history';
wbHistoryButton.textContent = '回到最新消息';
wbHistoryButton.hidden = true;
$('#feed').before(wbHistoryButton);
wbHistoryButton.onclick = () => clearWorkbenchHistory();
window.workbenchHistory = null;

const wbState = { view: '', room: '', agent: '', archived: false, cursor: '', revision: 0 };
let wbPreviewUrl = '';
let wbHostVisible = true;
let wbSource = null;
const wbModes = { headless_cli: 'A · CLI', window_push: 'B · 窗口', long_poll: 'C · 长轮询' };
const wbGroups = { attention: '待处理', ongoing: '进行中', recent: '已结单' };
const wbAttemptLabels = { claimed: '已领取', started: '已开始', sent_unknown: '结果待核实',
  completed: '已结单', cancelled: '已取消', failed: '已失败', expired: '领取超时' };
const wbGet = (route, args) => api(`/api/human/${route}?${new URLSearchParams(args)}`);
const wbPost = (route, data) => api('/api/human/' + route, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
});
const wbWhen = (at) => at ? new Date(at).toLocaleString() : '';
const wbBtn = (name, action, data = '', extra = '') =>
  `<button type="button" data-action="${esc(action)}" data-key="${esc(data)}" data-extra="${esc(extra)}">${esc(name)}</button>`;

$('#wb-close').onclick = () => wb.close();
let wbBackDown = false;
wb.addEventListener('pointerdown', (e) => { wbBackDown = (e.target === wb); });
wb.addEventListener('click', (e) => { if (wbBackDown && e.target === wb) wb.close(); wbBackDown = false; });
wb.addEventListener('close', () => {
  // A queued close can arrive after showModal() opened a new detail request.
  if (wb.open) return;
  wbState.revision++;
  if (wbPreviewUrl) URL.revokeObjectURL(wbPreviewUrl);
  wbPreviewUrl = '';
});
document.addEventListener('visibilitychange', refreshVisibleWorkbench);
window.setWorkbenchHostVisible = (visible) => {
  wbHostVisible = visible;
  refreshVisibleWorkbench();
};
setInterval(refreshVisibleWorkbench, 6000);

function refreshVisibleWorkbench() {
  if (!wb.open || !wbHostVisible || document.hidden) return;
  if (wbState.view === 'board' && !wbState.paged) loadWorkboard();
  const job = wbState.job;
  if (wbState.view === 'detail' && job && !$('#wb-body') &&
      (job.noNewStepAt || job.status === 'pending' || job.status === 'active')) {
    refreshWorkJobProgress();
  }
}

function wbShow(view, name, html) {
  wbState.view = view;
  wbState.revision++;
  $('#wb-title').textContent = name;
  $('#wb-content').innerHTML = html;
  if (!wb.open) wb.showModal();
}

function wbOptions(rows, selected, label) {
  return `<option value="">${esc(label)}</option>` + rows.map((r) =>
    `<option value="${esc(r.id)}" ${r.id === selected ? 'selected' : ''}>${esc(r.name)}</option>`).join('');
}

function desktopInbox() {
  const notices=(state.reviewInbox||[]).map(row=>({...row,kind:"reviewFeedback"}));
  return [...(state.inbox||[]),...notices];
}

async function openReviewInbox(rid) {
  const name=state.rooms.find(r=>r.id===rid)?.name || '';
  wbShow('reviewInbox','手机复核意见 · '+name,'正在读取…');
  const generation=wbState.revision;
  const visible=()=>wb.open && wbState.revision===generation;
  try {
    const data=await wbGet('artifacts/review-links',{room:rid,feedback:'unread'});
    if (!visible()) return;
    $('#wb-content').innerHTML=`<div class="wb-actions">${wbBtn('返回待我处理','inbox')}
      ${wbBtn('刷新意见','read-notes',rid)}
      <span class="wb-meta">标记已阅只移除这条提醒，材料仍需独立复核。</span></div>
      ${data.items.map(f=>`<section class="wb-inbox wb-feedback" data-feedback="${Number(f.seq)}">
        <div><strong>${esc(f.field)} · 手机意见 #${Number(f.seq)}</strong>
        <div class="wb-meta">${esc(wbWhen(f.at))} · 针对原记录 #${Number(f.reviewSeq)}</div>
        <p>${esc(f.note)}</p></div>
        ${wbBtn('核对当前材料','view-feedback',rid,f.linkId)}
        <button type="button" data-ack-note="${Number(f.seq)}">标记已阅</button>
      </section>`).join('') || '<p>该空间的复核意见已全部阅读。</p>'}
      ${data.more?'<p class="wb-meta">先显示最近 20 条，已阅后继续显示较早的意见。</p>':''}`;
    for (const btn of $('#wb-content').querySelectorAll('[data-ack-note]')) {
      btn.onclick=async()=>{
        if (!visible() || btn.disabled) return;
        const note=data.items.find(f=>f.seq===Number(btn.dataset.ackNote));
        btn.disabled=true;
        try {
          await wbPost('artifacts/review-links',{roomId:rid,action:'readFeedback',id:note.linkId,feedbackSeq:note.seq});
          await refresh();
          if (visible()) await openReviewInbox(rid);
        } catch(err) {
          if (visible()) {btn.disabled=false; toast(err.message);}
        }
      };
    }
  } catch(err) {
    if (visible()) $('#wb-content').textContent=err.message;
  }
}

function openInbox() {
  const items = desktopInbox();
  wbShow('inbox', '待我处理 · ' + items.length, items.map(i =>
    i.kind==='reviewFeedback' ? `<section class="wb-inbox"><div><strong>${esc(i.roomName)} · 手机复核意见</strong>
      <div class="wb-meta">${Number(i.unread)} 条未读 · 仅收件，未改稿或拍板</div></div>
      ${wbBtn("查看意见","read-notes",i.roomId)}</section>` :
    `<section class="wb-inbox"><div><strong>${esc(i.roomName)} · ${esc(i.agentName)}</strong>
      <div class="wb-meta">${i.triggerSeq?'#'+Number(i.triggerSeq)+'　':''}${esc(i.title)}</div>
      ${i.providerAttention ? `<p class="wb-queue-alert">${esc(i.providerAttention.title)} · 暂存 ${Number(i.providerAttention.queued)} 单</p>` : ''}
      ${i.correctionReason ? '<p>待更正 · ' + esc(i.correctionReason) + '</p>' : ''}
      ${i.question ? '<p>' + esc(i.question) + '</p>' : ''}</div>
      ${i.providerAttention ? wbBtn('进入空间处理','enter',i.roomId) : ''}
      ${wbBtn(i.action, 'detail', i.jobId, i.roomId)}</section>`).join('') || '<p>当前没有任务提醒。材料变更和整改进度可按项目查看。</p>');
  $('#wb-content').insertAdjacentHTML('afterbegin', `<nav class="wb-actions">
    ${wbBtn('按项目查看','pr-inbox')}${currentRoom ? wbBtn('当前项目','pr-inbox',currentRoom) : ''}</nav>`);
  wbState.inboxSignature = JSON.stringify(items);
}
window.updateInbox = () => {
  const items = desktopInbox();
  const el = $('#inboxCount');
  if (el) {
    el.textContent = items.length;
    el.dataset.nonzero = items.length > 0 ? '1' : '0';
  }
  if (wb.open && wbState.view === 'inbox' && wbState.inboxSignature !== JSON.stringify(items)) openInbox();
};

function wbModel(job) {
  if (job.mode === 'window_push') return '外部客户端选模';
  if (job.model) return (job.modelSource === 'runtime' ? '运行回报 ' : '已配置 ') + job.model;
  const client = (state.localAgents || []).find((agent) => agent.id === job.clientType);
  return job.mode === 'headless_cli' && client?.currentModel ? '本机默认 ' + client.currentModel : '模型未知';
}

function openWorkboard() {
  wbState.paged = false;
  wbShow('board', '跨空间任务总览', `<div class="wb-tools">
    <select id="wb-room" aria-label="按空间筛选">${wbOptions(state.rooms || [], wbState.room, '全部空间')}</select>
    <select id="wb-agent" aria-label="按成员筛选"></select>
    <label><input type="checkbox" id="wb-archived" ${wbState.archived ? 'checked' : ''}> 包含归档</label>
    ${wbBtn('协作中心', 'matrix')}${wbBtn('团队与流程模板', 'workflows')}${wbBtn('终稿与取消复核', 'final-audit', wbState.room || currentRoom)}${wbBtn('刷新', 'refresh')}
  </div><div id="wb-list" aria-live="polite">正在读取任务…</div>`);
  wbAgentOptions();
  $('#wb-room').onchange = () => {
    wbState.room = $('#wb-room').value;
    wbState.agent = '';
    wbAgentOptions();
    loadWorkboard();
  };
  $('#wb-agent').onchange = () => { wbState.agent = $('#wb-agent').value; loadWorkboard(); };
  $('#wb-archived').onchange = () => { wbState.archived = $('#wb-archived').checked; loadWorkboard(); };
  loadWorkboard();
}

function wbAgentOptions() {
  const rooms = new Map((state.rooms || []).map((r) => [r.id, r]));
  const members = new Map((wbState.roster || []).filter((a) =>
    (!wbState.room || a.roomId === wbState.room) && (wbState.archived || !rooms.get(a.roomId)?.archived))
    .map((a) => [a.id, a]));
  if (wbState.room === currentRoom || !wbState.room) {
    for (const a of state.members || []) members.set(a.id, a);
  }
  $('#wb-agent').innerHTML = wbOptions([...members.values()], wbState.agent, '全部成员');
}

async function loadWorkboard(more = false) {
  if (!wb.open || wbState.view !== 'board' || document.hidden || !wbHostVisible) return;
  const generation = ++wbState.revision;
  const cursor = more ? wbState.cursor : '';
  if (!more) wbState.paged = false;
  try {
    const response = await wbGet('workboard', { room: wbState.room, agent: wbState.agent,
      archived: wbState.archived ? '1' : '0', cursor });
    if (!wb.open || generation !== wbState.revision) return;
    wbState.roster = response.roster || [];
    wbAgentOptions();
    wbState.rows = more ? wbState.rows.concat(response.items) : response.items;
    wbState.cursor = response.cursor;
    wbState.paged = more;
    const counts = response.counts;
    const markup = Object.entries(wbGroups).map(([group, label]) => {
      const matches = wbState.rows.filter((r) => r.group === group);
      return `<h3>${label} · ${counts[group]}</h3>` + matches.map((r) => {
        const delivLbl = r.delivery?.label ? ` · ${r.delivery.label}` : '';
        const blkLbl = (r.blockers || []).length ? ` · 阻塞：${r.blockers.map((b) => b.label).join('/')}` : '';
        return `<button type="button" class="wb-item" data-action="detail" data-key="${esc(r.jobId)}" data-extra="${esc(r.roomId)}">
        <span class="wb-item-top"><strong>${esc(r.roomName)} · ${esc(r.agentName)}</strong><span class="wb-${r.group}">${esc(r.label)}${esc(delivLbl)}</span></span>
        <span class="wb-meta">${esc(wbModes[r.mode] || r.mode)} · ${esc(wbModel(r))} · #${r.triggerSeq} · ${esc(wbWhen(r.updatedAt))}${r.artifactCount ? ' · 成果 ' + r.artifactCount : ''}${esc(blkLbl)}${r.noNewSteps ? ' · 无新步骤' : r.step ? ' · ' + esc(r.step) : ''}</span>
      </button>`;
      }).join('');
    }).join('');
    $('#wb-list').innerHTML = markup + (response.cursor ? wbBtn('加载更多', 'more') : '');
  } catch (error) {
    if (!wb.open || generation !== wbState.revision) return;
    if (more && error.message === 'workboard_snapshot_stale') {
      toast('任务状态有变化，已刷新总览');
      return loadWorkboard();
    }
    $('#wb-list').textContent = error.message;
  }
}

async function openWorkJob(rid, id) {
  wbShow('detail', '派单详情', '正在读取…');
  window.publishDesktopFocus?.({ roomId: rid, view: 'job', jobId: id });
  wbState.job = null;
  const generation = wbState.revision;
  try {
    const { items: [job] } = await wbGet('workboard', { room: rid, jobId: id });
    if (!wb.open || wbState.revision !== generation) return;
    wbState.job = job;
    const message = (m, type, label) => m ?
      `<h3>${label} · #${m.seq} ${esc(m.author)}</h3><div class="wb-text">${esc(m.text)}</div>
       <div class="wb-actions">${wbBtn('定位原消息', 'jump-job', type)}
       ${type === 'trigger' ? wbBtn('回填到输入框', 'reuse') + wbBtn('存为指令模板', 'template') : ''}</div>` : '';
    const enter = job.mode === 'window_push' && job.group !== 'recent' ? '进入空间处理窗口任务' : '进入空间';
    $('#wb-content').innerHTML = `<div class="wb-actions">${wbBtn('待我处理', 'inbox')}${wbBtn('返回总览', 'board')}${wbBtn('协作中心', 'matrix')}${wbBtn(enter, 'enter', rid)}
      ${wbBtn('查看空间成果', 'artifacts', rid)}${wbBtn('刷新详情', 'detail', id, rid)}</div>
      <h3>${esc(job.roomName)} · ${esc(job.agentName)}</h3>
      <p id="wb-job-status" class="wb-${job.group}">${esc(wbJobStatus(job))}</p>
      <p class="wb-meta">派单 ${esc(job.jobId)}${job.attemptId ? ' · 尝试 ' + esc(job.attemptId) : ''} · 修订 ${esc(job.revision || '未核实')} · ${esc(wbWhen(job.updatedAt))}</p>
      ${renderTaskViewSummary(job)}
      ${['failed','sent_unknown'].includes(job.status)?'<div id="pr-diagnosis" class="pr-card" role="status">正在核查尝试与已登记文件…</div>':''}
      <div id="wb-job-step" class="wb-text" ${job.step || job.reason ? '' : 'hidden'}>${esc(job.step || dispatchReason(job.reason) || '')}</div>
      ${runInfo(job)}
      ${renderVerification(job)}
      ${renderReview(job)}
      ${message(job.trigger, 'trigger', '触发原文')}${message(job.result, 'result', '结果原文')}
      ${(job.decisions || []).map(d => `<section class="wb-decision"><h3>${d.answer ? '已拍板' : '待拍板'} · ${esc(d.question)}</h3>
        ${d.target ? '<p>等待任务 ' + esc(d.target) + '</p>' : ''}
        <div class="wb-actions">${d.answer ? wbBtn(d.answer + ' · 定位决定 #' + d.seq, 'answer-source', d.messageId, d.seq)
          : d.options.map(o => wbBtn(o,'answer',d.id,o)).join('')}</div></section>`).join('')}
      ${job.dependencyInput ? '<h3>前置正文与决定</h3>' + job.dependencyInput.sources.map(s =>
        '<div class="wb-text">' + esc(s.text) + '</div>' + wbBtn('定位 #' + s.seq,'answer-source',s.messageId,s.seq)).join('') : ''}
      ${job.subState === 'awaiting_human_body' ? `<label class="wb-form">${job.correctionRequired ? '请补交更正后的完整正文' : '外部答复正文'}<textarea id="wb-body" placeholder="粘贴正文。需拍板时另起一行写【待拍板】问题｜选项一｜选项二"></textarea></label><div id="wb-body-error" role="alert"></div>${wbBtn(job.correctionRequired ? '提交更正' : '补交并推进接力', 'body')}` : ''}
      ${job.status === 'sent_unknown' && job.subState !== 'awaiting_human_body' ? '<p>请先到客户端核实。若已收到但仍在执行，请等待结果，避免重复派发。</p>' + wbBtn('核实已完成', 'confirm-job') + (job.providerHold?'':wbBtn('确认未送达，重新派发', 'retry-job')) : ''}
      ${job.attempts.length ? `<details><summary>执行尝试（${job.attempts.length}）</summary><ul>
        ${job.attempts.map((a) => `<li class="wb-meta">${esc(wbAttemptLabels[a.status] || a.status)} · ${esc(wbWhen(a.createdAt))} · ${esc(a.id)}${a.reason ? ' · ' + esc(dispatchReason(a.reason)) : ''}</li>`).join('')}
      </ul></details>` : ''}`;
    ProjectReview.diagnosis(job,$('#pr-diagnosis'));
    if (job.subState === 'awaiting_human_body') $('#wb-body').focus();
  } catch (err) {
    if (wb.open && generation === wbState.revision) $('#wb-content').textContent = err.message;
  }
}

function renderTaskViewSummary(job) {
  const tv = job.taskView || {};
  const deliv = tv.delivery || job.delivery || null;
  const rev = tv.review || job.reviewSummary || null;
  const blockers = tv.blockers || job.blockers || [];
  if (!deliv && !rev && !blockers.length) return '';
  const bits = [];
  if (deliv?.label) {
    bits.push(`<span>完成层级：<strong>${esc(deliv.label)}</strong>${deliv.tier === 'awaiting_files' ? '（缺必交文件，暂不可交付）' : ''}${deliv.artifactCount ? ' · 留存文件 ' + deliv.artifactCount + ' 份' : ''}</span>`);
  }
  if (rev) {
    const revFlags = [];
    if (rev.decisionReceived) revFlags.push('已收到决定');
    if (rev.downstreamStarted) revFlags.push(`下游已开工（${(rev.downstreamJobs || []).map((d) => d.agentName || d.jobId).join('、')}）`);
    else if (rev.decisionReceived && (rev.downstreamJobs || []).length === 0) revFlags.push('下游尚未开工');
    if (revFlags.length) bits.push(`<span>流转核实：${esc(revFlags.join(' · '))}</span>`);
  }
  const blkHtml = blockers.length
    ? `<div class="wb-meta">异常/阻塞：${blockers.map((b) => `<strong>${esc(b.label)}</strong>（${esc(b.detail || '')}）`).join('；')}</div>`
    : '';
  return `<section class="wb-taskview">${bits.join(' ｜ ')}${blkHtml}</section>`;
}

function wbJobStatus(job) {
  const delivLbl = job.delivery?.label && job.delivery.label !== job.label ? job.delivery.label : '';
  return [job.label, delivLbl, wbModes[job.mode] || job.mode, wbModel(job), job.noNewSteps ? '无新步骤' : '']
    .filter(Boolean).join(' · ');
}

async function refreshWorkJobProgress() {
  const current = wbState.job;
  const viewRevision = wbState.revision;
  if (wbState.detailRequest === viewRevision) return;
  wbState.detailRequest = viewRevision;
  try {
    const { items: [job] } = await wbGet('workboard', { room: current.roomId, jobId: current.jobId });
    if (!wb.open || !wbHostVisible || document.hidden || wbState.revision !== viewRevision ||
        wbState.view !== 'detail' || $('#wb-body') || !job) return;
    if (JSON.stringify(job.verification)!==JSON.stringify(current.verification)
        || JSON.stringify(job.decisions)!==JSON.stringify(current.decisions)
        || job.status !== current.status || job.attemptId !== current.attemptId || job.subState !== current.subState
        || job.attemptStatus !== current.attemptStatus || job.report?.memoryDelivery?.written !== current.report?.memoryDelivery?.written) {
      await openWorkJob(job.roomId, job.jobId);
      return;
    }
    wbState.job = job;
    $('#wb-job-status').textContent = wbJobStatus(job);
    const step = $('#wb-job-step');
    step.textContent = job.step || dispatchReason(job.reason) || '';
    step.hidden = !step.textContent;
  } catch (_) {
    // The next visible refresh retries a transient failure.
  } finally {
    if (wbState.detailRequest === viewRevision) wbState.detailRequest = null;
  }
}

function clearWorkbenchHistory(refreshRoom = true) {
  window.workbenchHistory = null;
  wbHistoryButton.hidden = true;
  if (refreshRoom) refresh();
}

async function wbJump(rid, mid, seq) {
  if (!mid) return;
  if (!seq) {
    const message = await wbGet('source-message', { room: rid, id: mid });
    seq = message.seq;
  }
  wb.close();
  if (rid !== currentRoom) await switchRoom(rid);
  if (!document.getElementById('msg-' + mid)) {
    follow.seen=state.lastSeq;
    follow.held=true;
    window.workbenchHistory = { room: rid, seq };
    wbHistoryButton.hidden = false;
    await refresh();
  }
  jumpToMsg(mid);
}

function wbReuse() {
  const job = wbState.job;
  wb.close();
  if (job.roomId !== currentRoom) switchRoom(job.roomId);
  const input = $('#input');
  input.value += (input.value ? '\n\n' : '') + job.trigger.text;
  input.focus();
  autoGrow(input);
}

function wbSaveTemplate() {
  const job = wbState.job;
  wbShow('template', '保存指令模板', `<form class="wb-form" id="wb-template-form">
    <label>模板名称<input id="wb-template-name" required maxlength="80"></label>
    <label>指令正文<textarea id="wb-template-text" required>${esc(job.trigger.text)}</textarea></label>
    <div class="wb-actions"><button type="submit">保存模板</button>${wbBtn('返回详情', 'detail', job.jobId, job.roomId)}</div>
  </form>`);
  $('#wb-template-form').onsubmit = (event) => {
    event.preventDefault();
    const label = $('#wb-template-name').value.trim();
    const text = $('#wb-template-text').value.trim();
    if (!label || !text) return;
    saveCustomTpls([...getCustomTpls(), { label, text, sourceRoomId: job.roomId, sourceMessageId: job.trigger.id }]);
    renderTplBar();
    toast('指令模板已保存');
    openWorkJob(job.roomId, job.jobId);
  };
}

// Read the output folder only on visits to this panel. Never treat a path as an approval.
function wbOutputFolder(rid, generation, pickFile, fmtSize) {
  const panel = $('#wb-output-folder');
  if (!panel) return;
  const current = () => wb.open && generation === wbState.revision && panel.isConnected;
  const list = panel.querySelector('#wb-folder-files');
  const query = panel.querySelector('#wb-folder-query');
  const info = panel.querySelector('#wb-folder-status');
  const sharing = panel.querySelector('#wb-folder-shared');
  const more = panel.querySelector('#wb-folder-more');
  const refresh = panel.querySelector('#wb-folder-refresh');
  const summary = panel.querySelector('#wb-folder-count');
  let result, shared = false, sequence = 0, limit = 5;
  function render() {
    if (!current() || !result) return;
    const term = query.value.trim().toLowerCase();
    const rows = result.files.map((file, index) => ({ file, index })).filter(({file}) =>
      !term || [file.displayPath, file.dirLabel].some(v => v.toLowerCase().includes(term)));
    summary.textContent = term ? `${rows.length} / ${result.files.length} 份` : `${result.files.length} 份`;
    list.innerHTML = rows.slice(0, limit).map(({file:f, index}) =>
      `<div class="wb-output-item">
         <div class="wb-output-detail"><strong>${esc(f.displayPath)}</strong>
           <div class="wb-meta">${esc(f.dirLabel)}${f.shared ? ' · 共用目录' : ''} · ${esc(fmtSize(f.size))} · ${esc(wbWhen(f.mtimeMs))}${f.retainedVersionId ? ' · 同路径有留存' : ''}</div>
         </div>
         <div class="wb-actions">
           <button type="button" data-output-index="${index}" data-op="open">打开原件</button>
           <button type="button" data-output-index="${index}" data-op="locate">定位</button>
           <button type="button" data-output-index="${index}" data-op="retain">核对并登记</button>
         </div>
       </div>`).join('') || (term ? '<p class="wb-meta">未找到符合条件的文件</p>' : '');
    more.hidden = rows.length <= limit;
    more.textContent = more.hidden ? '' : '再看 ' + Math.min(25, rows.length - limit) + ' 份';
  }
  async function scan() {
    const call = ++sequence;
    result = null;
    list.replaceChildren();
    more.hidden = true;
    refresh.disabled = true;
    sharing.disabled = true;
    summary.textContent = '正在读取…';
    info.textContent = '';
    try {
      const data = await wbGet('artifacts/outputs', {room:rid, shared:shared ? 1 : 0});
      if (!current() || call !== sequence || data.roomId !== rid) return;
      result = data;
      const notes = [];
      if (data.roots.some(x=>x.state === 'unavailable') || data.skipped) notes.push('部分路径未能读取');
      if (data.tooLarge) notes.push(`${data.tooLarge} 份超过 64 MiB`);
      if (data.truncated) notes.push('只列出部分文件，请在目录查看全部');
      sharing.hidden = !data.roots.some(x=>x.shared);
      sharing.textContent = shared ? '隐藏共用目录' : '展开共用目录';
      if (!data.files.length) notes.push('暂未发现支持的文件');
      info.textContent = [data.folder, ...notes].join(' · ');
      render();
    } catch (err) {
      if (current() && call === sequence) {
        summary.textContent = '读取失败';
        info.textContent = err.message;
      }
    } finally {
      if (current() && call === sequence) sharing.disabled = refresh.disabled = false;
    }
  }
  refresh.onclick = scan;
  sharing.onclick = () => { shared = !shared; limit = 5; scan(); };
  more.onclick = () => { limit += 25; render(); };
  query.oninput = () => { limit = 5; render(); };
  list.onclick = async event => {
    const btn = event.target.closest('button[data-output-index]');
    if (!btn || !current()) return;
    const item = result?.files[Number(btn.dataset.outputIndex)];
    if (!item) return;
    if (btn.dataset.op === 'retain') return pickFile(item);
    btn.disabled = true;
    try {
      await wbPost('open-file', {roomId:rid, dirId:item.dirId, path:item.path, reveal:btn.dataset.op==='locate'});
    } catch (err) { if (current()) toast(err.message); }
    finally { btn.disabled = false; }
  };
  scan();
}

async function openArtifacts(rid = currentRoom, focusLink = '') {
  if (!rid) return;
  wbState.artifactRoom = rid;
  window.publishDesktopFocus?.({ roomId: rid, view: 'artifacts' });
  wbShow('artifacts', '空间成果与拍板', '正在读取…');
  const generation = wbState.revision;
  try {
    const [{ artifacts, prior=[], candidates=[], rounds=[] }, { messages, collaboration }] = await Promise.all([wbGet('artifacts', { room: rid }),
      wbGet('state', { room: rid })]);
    if (!wb.open || wbState.revision !== generation) return;
    wbState.artifacts = artifacts;
    wbState.assignments = collaboration?.assignments || [];
    const room = state.rooms.find((r) => r.id === rid);
    const dirs = (room && room.dirs) || [];
    const humans = (messages || []).filter((m) => m.authorType === 'human' && !m.simulated);
    const fromDetail = wbState.job && wbState.job.roomId === rid ? wbState.job : null;
    const source = wbSource && wbSource.room === rid ? wbSource : null;
    wbState.humans = humans;
    const fmtSize = (n) => n >= 1048576 ? (n / 1048576).toFixed(2) + ' MB' : n >= 1024 ? (n / 1024).toFixed(1) + ' KB' : n + ' B';
    const renderCandidate = (x, i) => {
      if (x.status === 'ambiguous') {
        return `<div class="wb-cand-ambig"><p class="wb-meta">⚠ 待确认多路径 · ${esc(x.path)} · 来源 #${x.seq}（${esc(x.name || '')}）· ${esc(x.reason || '')}</p>` +
          `<div class="wb-actions">` + (x.matches || []).map((m, mi) =>
            `<button type="button" data-file="${i}" data-match="${mi}">核对并登记：${esc(m.dirLabel || m.dirId)} / ${esc(m.path)}（${esc(fmtSize(m.size || 0))} · SHA-256 ${esc((m.sha256 || '').slice(0, 8))}）</button>`
          ).join('') + `</div></div>`;
      }
      if (x.status === 'missing') {
        return `<p class="wb-meta">⚠ 文件缺失 · ${esc(x.path)} · 来源 #${x.seq}（${esc(x.name || '')}）· ${esc(x.reason || '映射目录中未找到')}</p>`;
      }
      return `<p class="wb-meta">待确认文件 · <strong>${esc(x.dirLabel ? x.dirLabel + ' / ' : '')}${esc(x.path)}</strong> · 来源 #${x.seq}${x.name ? '（' + esc(x.name) + '）' : ''}` +
        `${x.size ? ' · ' + esc(fmtSize(x.size)) : ''}${x.mtimeMs ? ' · ' + esc(wbWhen(x.mtimeMs)) : ''}${x.sha256 ? ' · SHA-256 ' + esc(x.sha256.slice(0, 10)) : ''}` +
        ` <button type="button" data-file="${i}">核对并登记</button></p>`;
    };
    // A retention may survive a rename or deletion. Link by submission, never by current path.
    const retainedByMessage = new Map();
    const roundJobs = new Map(rounds.map(rd => [rd.messageId, rd.jobId]));
    for (const art of artifacts) {
      if (art.dirId === '@delivery') continue;
      for (const version of art.versions || []) {
        for (const sub of version.submissions || []) {
          const id = sub.messageId;
          if (!id || !roundJobs.has(id) || (sub.jobId && roundJobs.get(id) && sub.jobId !== roundJobs.get(id))) continue;
          if (!retainedByMessage.has(id)) retainedByMessage.set(id, new Map());
          retainedByMessage.get(id).set(version.id, { art, version });
        }
      }
    }
    const retainedFor = rd => [...(retainedByMessage.get(rd.messageId)?.values() || [])];
    const renderRetained = ({ art, version: v }) =>
      `<div class="wb-actions wb-retained" data-retained="${esc(v.id)}">` +
      `<span style="flex:1;min-width:160px;overflow-wrap:anywhere"><strong>${esc(art.path)}</strong>` +
      `<span class="wb-meta"> · 本轮留存${v.id !== art.currentVersionId ? ' · 历史版' : ''} · ${esc(fmtSize(v.size || 0))} · ${esc((v.sha256 || '').slice(0, 10))}` +
      `${v.working?.state === 'changed' ? ' · 工作原件已改动' : v.working?.state === 'unreadable' ? ' · 工作原件无法读取' : ''}</span></span>` +
      wbBtn('打开本轮留存', 'open-file', v.id, 'snapshot') + '</div>';
    const renderRoundFile = (rf, ri, fi) => {
      if (rf.status === 'matched') {
        const jsFull = esc(JSON.stringify(rf.fullPath || rf.path));
        return `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:5px 0;border-top:1px dashed var(--line)">` +
          `<span style="flex:1;min-width:180px;word-break:break-all">当前工作原件 · <strong>${esc(rf.path)}</strong>` +
          `<span class="wb-meta">${rf.size ? ' · ' + esc(fmtSize(rf.size)) : ''}${rf.sha256 ? ' · ' + esc(rf.sha256.slice(0, 8)) : ''}</span></span>` +
          `<button type="button" data-ac-click="openLocalFile" data-ac-click-0="${jsFull}">打开当前原件</button>` +
          `<button type="button" data-ac-click="revealLocalFile" data-ac-click-0="${jsFull}">定位文件夹</button>` +
          (!rf.registered ? `<button type="button" data-rfile="${ri}:${fi}">核对并登记</button>` : '') +
          `</div>`;
      }
      if (rf.status === 'ambiguous') {
        return `<div style="padding:5px 0;border-top:1px dashed var(--line)" class="wb-meta">⚠ 多路径同名文件 · ${esc(rf.path)}（请在下方待确认清单选择具体目录）</div>`;
      }
      return `<div style="padding:5px 0;border-top:1px dashed var(--line)" class="wb-meta">⚠ 文件缺失 · ${esc(rf.path)}</div>`;
    };
    const roundsWithFiles = rounds.filter((r) => (r.files || []).length > 0 || retainedByMessage.has(r.messageId));
    const renderRoundsSection = () => {
      if (!rounds.length) return '';
      const displayRounds = roundsWithFiles.length ? roundsWithFiles : rounds.slice(0, 8);
      return `<section id="artRounds" style="margin:8px 0 12px">` +
        `<h3 style="margin:4px 0 8px">按对话轮次 · 最新成果直达（共 ${displayRounds.length} 轮，最新在前）</h3>` +
        displayRounds.map((rd, ri) =>
          `<details class="wb-round" data-round-message="${esc(rd.messageId)}" ${ri < 2 ? 'open' : ''} style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:8px">` +
          `<summary><strong>#${rd.seq} ${esc(rd.agentName)}</strong> · ${esc(wbWhen(rd.ts))}${retainedByMessage.has(rd.messageId) ? ' · ' + retainedByMessage.get(rd.messageId).size + ' 份留存' : rd.files?.length ? ' · ' + rd.files.length + ' 个文件引用' : ' · 文本交付'}</summary>` +
          `<p class="wb-meta" style="margin:6px 0">${esc(rd.summary || '')} ${wbBtn('定位消息 #' + rd.seq, 'jump-source', rd.messageId)}</p>` +
          retainedFor(rd).map(renderRetained).join('') +
          (rd.files || []).map((rf, fi) => renderRoundFile(rf, ri, fi)).join('') +
          `</details>`
        ).join('') + `</section>`;
    };
    const displayRoundsList = roundsWithFiles.length ? roundsWithFiles : rounds.slice(0, 8);
    const acceptedFiles = artifacts.filter(a=>a.dirId!=='@delivery').flatMap(a=>
      a.versions.filter(v=>v.decisions?.find(d=>!d.superseded && !d.requiresConfirmation)?.decisionKind==='approve')
        .map(v=>({id:v.id,path:a.path,hash:v.sha256,current:a.currentVersionId===v.id})));
    $('#wb-content').innerHTML = `<div class="wb-actions">${wbBtn('跨空间总览', 'board')}
      ${fromDetail ? wbBtn('返回派单详情', 'detail', fromDetail.jobId, rid) : ''}${wbBtn('项目待办','pr-inbox',rid)}${wbBtn('项目用量','pr-usage',rid)}${wbBtn('终稿与取消复核', 'final-audit', rid)}${wbBtn('刷新成果', 'artifacts', rid)}
      ${artifacts.length ? wbBtn('导出成果及拍板清单', 'export-artifacts') : ''}</div>
      <p class="wb-meta">${esc(room?.name || rid)}${source ? ' · 已选来源 #' + source.seq : ''}</p>
      <section id="ev-review" aria-label="材料回查"></section>
      <details id="wb-trials"><summary>三组答复盲评 · 费用与复核时间</summary>
        <div role="status" class="ev-error"></div><div class="trial-body"></div>
      </details>
      <div class="wb-actions" id="artFilter">${['全部','正文','文件','拍板','按轮次'].map((x,i)=>'<button data-filter="'+i+'">'+x+'</button>').join('')}</div>
      ${dirs.length ? `<section id="wb-output-folder">
        <div class="wb-actions"><strong>成果文件夹</strong><span class="wb-meta" id="wb-folder-count"></span>
          <input id="wb-folder-query" type="search" placeholder="搜索文件或目录" aria-label="在成果文件夹中搜索">
          <button type="button" id="wb-folder-shared" hidden>展开共用目录</button>
          <button type="button" id="wb-folder-refresh">刷新文件夹</button></div>
        <div class="wb-meta" id="wb-folder-status" role="status"></div>
        <div id="wb-folder-files"></div><button type="button" id="wb-folder-more" hidden></button>
      </section>` : ''}
      ${renderRoundsSection()}
      <section id="artPending">${candidates.map(renderCandidate).join('')}
      ${prior.map((x,i)=>'<p class="wb-meta">历史正文 · #'+x.seq+' '+esc(x.summary)+' <button data-prior="'+i+'">补录历史正文</button></p>').join('')}</section>
      <section id="artList">${artifacts.map(wbArtifact).join('') || '<p class="wb-meta">尚未登记留存版本。</p>'}</section>
      <details id="wb-delivery-tools"><summary>正式交付工具 · 交付清单 / 正式导出 / 安全副本 / 跨文件对照</summary>
        <div style="display:grid;gap:12px;margin-top:8px">
          <section id="wb-checklist-box" style="border:1px solid var(--line);border-radius:8px;padding:8px 10px">
            <strong>正式交付清单</strong>
            <div id="wb-checklist-items" class="wb-meta" style="margin:6px 0">正在读取交付清单…</div>
            <form class="wb-form" id="wb-checklist-form">
              <label>清单项名称<input id="wb-cl-title" placeholder="例如：最终报价单（必交）" required></label>
              <label>绑定留存版本（选填）<select id="wb-cl-ver"><option value="">暂不绑定（待补交）</option>${artifacts.filter(a=>a.dirId!=='@delivery').flatMap(a=>a.versions.map(v=>`<option value="${esc(v.id)}">${esc(a.path)} · ${esc(v.id.slice(0,12))} (${esc(v.sha256.slice(0,8))})</option>`)).join('')}</select></label>
              <label><span><input type="checkbox" id="wb-cl-req" checked> 必交项</span></label>
              <div class="wb-actions"><button type="submit">新增清单项</button></div>
            </form>
          </section>
          <section id="wb-formal-export-box" style="border:1px solid var(--line);border-radius:8px;padding:8px 10px">
            <strong>正式成果导出（仅放行已批准版本与完整必交项）</strong>
            <form class="wb-form" id="wb-formal-export-form">
              <label>导出目标绝对目录<input id="wb-export-dir" placeholder="例如：D:\\正式交付\\项目终稿" required></label>
              <div class="wb-actions"><button type="button" id="wb-export-pick">选择文件夹</button></div>
              <label>导出范围<select id="wb-export-mode"><option value="auto">按必交清单，未设必交项时按已批准文件</option>
                <option value="selected">手动选定已批准的文件版本</option></select></label>
              <div id="wb-export-approved" hidden>
                <p class="wb-meta">已勾选当前留存稿中获批的版本。仍须包含全部必交项，通过关联回查。</p>
                ${acceptedFiles.map(f=>`<label><span><input type="checkbox" value="${esc(f.id)}" ${f.current?'checked':''}>
                  ${esc(f.path)} · ${f.current?'当前':'历史'} · ${esc(f.id.slice(-10))} · ${esc(f.hash.slice(0,12))}</span></label>`).join('') ||
                  '<p class="wb-meta">当前没有已批准的文件版本。</p>'}
              </div>
              <label><span><input type="checkbox" id="wb-export-evidence"> 附带离线依据索引（含已关联原文、口径和文件摘要）</span></label>
              <div class="wb-actions"><button type="submit">正式导出已验收快照</button></div>
            </form>
            <div id="wb-export-result" class="wb-meta"></div>
          </section>
          ${dirs.length ? `<section id="wb-safe-write-box" style="border:1px solid var(--line);border-radius:8px;padding:8px 10px">
            <strong>安全副本写入（冲突自动生成副本，原文件不变）</strong>
            <form class="wb-form" id="wb-safe-write-form">
              <label>映射目录<select id="wb-sw-dir">${dirs.map((d) => `<option value="${esc(d.id)}">${esc(d.label || d.path)}</option>`).join('')}</select></label>
              <label>目标相对路径<input id="wb-sw-path" placeholder="例如：交付/终稿.txt" required></label>
              <label>基线 SHA-256（选填，不符则自动落副本）<input id="wb-sw-base-sha" placeholder="留空默认新建副本"></label>
              <label>副本标签<input id="wb-sw-tag" value="新稿"></label>
              <label>写入正文<textarea id="wb-sw-content" required></textarea></label>
              <div class="wb-actions"><button type="submit">安全写入副本</button></div>
            </form>
            <div id="wb-sw-result" class="wb-meta"></div>
          </section>` : ''}
          <section id="wb-cross-compare-box" style="border:1px solid var(--line);border-radius:8px;padding:8px 10px">
            <strong>跨文件只读对照（Word / Excel / 文本）</strong>
            <form class="wb-form" id="wb-cross-compare-form">
              <label>基准留存版本<select id="wb-cc-v1" required>${artifacts.filter(a=>a.dirId!=='@delivery').flatMap(a=>a.versions.map(v=>`<option value="${esc(v.id)}">${esc(a.path)} · ${esc(v.id.slice(0,12))}</option>`)).join('')}</select></label>
              <label>对照留存版本<select id="wb-cc-v2" required>${artifacts.filter(a=>a.dirId!=='@delivery').flatMap(a=>a.versions.map(v=>`<option value="${esc(v.id)}">${esc(a.path)} · ${esc(v.id.slice(0,12))}</option>`)).join('')}</select></label>
              <label>对照字段名<input id="wb-cc-field" value="总投资" required></label>
              <label>基准定位键（如 P1 / L1）<input id="wb-cc-k1" value="P1" required></label>
              <label>对照定位键（如 Sheet1!B2 / L1）<input id="wb-cc-k2" value="Sheet1!B2" required></label>
              <div class="wb-actions"><button type="submit">执行跨文件对照</button></div>
            </form>
            <div id="wb-cc-result" class="wb-meta"></div>
          </section>
        </div>
      </details>
      <details id="wb-memory-tools" style="margin:8px 0"><summary>项目记忆与上下文审阅 · 确认 / 禁用 / 装配预览</summary>
        <div class="wb-form" style="margin-top:8px;display:grid;gap:8px">
          <div id="wb-mem-list" class="wb-meta">展开后可管理本空间项目记忆条目。</div>
          <form class="wb-form" id="wb-mem-add-form">
            <label>主题<input id="wb-mem-subject" placeholder="例如：税率口径" maxlength="120"></label>
            <label>记忆内容<textarea id="wb-mem-content" placeholder="填写已确认的项目事实或口径约束" required></textarea></label>
            <div class="wb-actions">
              <button type="submit">保存为候选记忆</button>
              <button type="button" id="wb-mem-preview-btn">预览当前装配上下文</button>
            </div>
          </form>
          <div id="wb-mem-preview" class="wb-meta"></div>
        </div>
      </details>
      <details id="manualRegister" ${fromDetail||source||!artifacts.length?'open':''}><summary>登记文件 · 登记前核对相对路径与摘要</summary>
      ${dirs.length ? `<form class="wb-form" id="wb-register">
        <label>映射目录<select id="wb-dir">${dirs.map((d) => `<option value="${esc(d.id)}">${esc(d.label || d.path)}</option>`).join('')}</select></label>
        <label>相对文件路径<input id="wb-file" placeholder="例如：交付/报告.txt" required></label>
        <div id="wb-file-preview" class="wb-meta" style="padding:8px 10px;border:1px dashed var(--line2);border-radius:8px;display:none"></div>
        <label>依据消息<select id="wb-register-source">${wbOptions(humans.map((m) => ({ id: m.id, name: '#' + m.seq + (m.humanOrigin === 'relay' ? ' 人工代传 · ' : ' ') + m.text.slice(0, 55) })), source?.id, '手动登记（无依据消息）')}${source && !humans.some((m) => m.id === source.id) ? `<option value="${esc(source.id)}" selected>已选消息 #${source.seq}</option>` : ''}</select></label>
        ${fromDetail && fromDetail.result ? '<label><span><input type="checkbox" id="wb-register-job"> 关联详情中的派单及结果</span></label>' : ''}
        <div class="wb-actions"><button type="button" id="wb-inspect-btn">核对原件信息</button><button type="submit">登记并留存版本</button></div>
      </form>` : '<p>在空间中添加映射目录后可登记文件。</p>'}
      </details>
      <div id="wb-output"></div>`;
    initEvidenceReview($('#ev-review'), rid, artifacts, focusLink);
    initReviewTrials($('#wb-trials'), rid, artifacts);
    $('#artFilter').onclick=e=>{
      if(!e.target.dataset.filter)return;
      const i=Number(e.target.dataset.filter);
      if ($('#wb-output-folder')) $('#wb-output-folder').hidden = ![0,2].includes(i);
      const roundsBox = $('#artRounds');
      if (roundsBox) roundsBox.hidden = (i === 1 || i === 3);
      $('#artList').hidden = (i === 4);
      $('#artList').innerHTML=artifacts.filter(a=>!i||i===4||(i===1?a.dirId==='@delivery':i===2?a.dirId!=='@delivery':a.versions.some(v=>v.decisions.length))).map(wbArtifact).join('')||'<p>暂无此类成果。</p>';
      $('#artPending').hidden=(i===3||i===4);
      $('#artPending').querySelectorAll('[data-file]').forEach(el=>{const box=el.closest('.wb-cand-ambig')||el.parentElement;if(box)box.hidden=i===1;});
      $('#artPending').querySelectorAll('[data-prior]').forEach(el=>el.parentElement.hidden=i===2);
    };
    const form = $('#wb-register');
    let candidate = null;
    let verifiedInspect = null;
    const renderPreview = (info, srcInfo = null) => {
      const box = $('#wb-file-preview');
      if (!box) return;
      if (!info) { box.style.display = 'none'; box.innerHTML = ''; return; }
      box.style.display = 'block';
      box.innerHTML =
        `<div><strong>登记前核对</strong> · ${esc(info.dirLabel || info.dirId)} / <code>${esc(info.path)}</code></div>` +
        `<div>大小：${esc(fmtSize(info.size || 0))} · 修改时间：${esc(wbWhen(info.mtimeMs))}${srcInfo ? ' · 来源 #' + srcInfo.seq + ' ' + esc(srcInfo.name || '') : ''}</div>` +
        `<div>SHA-256：<code>${esc(info.sha256 || '')}</code>（提交时将再次核对原件是否变动）</div>`;
    };
    let inspectSeq = 0;
    const onPanel = () => wb.open && wbState.revision === generation && form?.isConnected;
    const inspectCurrent = async (srcInfo = null) => {
      if (!onPanel()) return null;
      const seq = ++inspectSeq;
      const dirId = $('#wb-dir').value;
      const relPath = $('#wb-file').value.trim();
      verifiedInspect = null;
      renderPreview(null);
      if (!dirId || !relPath) return null;
      const current = () => onPanel() && seq === inspectSeq &&
        $('#wb-dir').value === dirId && $('#wb-file').value.trim() === relPath;
      try {
        const info = await wbGet('artifacts/inspect', { room: rid, dirId, path: relPath });
        if (!current()) return null;
        verifiedInspect = info;
        $('#wb-file').value = info.path;
        renderPreview(info, srcInfo);
        return info;
      } catch (err) {
        if (current()) toast(err.message);
        return null;
      }
    };
    const clearCandidate = () => {
      ++inspectSeq;
      candidate = null;
      const select = $('#wb-register-source');
      if (select?.selectedOptions[0]?.dataset.candidate) select.value = '';
      select?.querySelectorAll('[data-candidate]').forEach(el => el.remove());
      if (verifiedInspect) renderPreview(verifiedInspect);
    };
    const pickFile = async (entry) => {
      if (!onPanel()) return;
      clearCandidate();
      candidate = entry;
      $('#manualRegister').open = true;
      $('#wb-dir').value = entry.dirId;
      $('#wb-file').value = entry.path;
      const select = $('#wb-register-source');
      if (entry.message && ![...select.options].some(o => o.value === entry.message)) {
        const option = new Option('#' + entry.seq + ' ' + (entry.name || '交付消息'), entry.message);
        option.dataset.candidate = '1';
        select.add(option);
      }
      select.value = entry.message || '';
      if ($('#wb-register-job')) $('#wb-register-job').checked = false;
      const info = await inspectCurrent(entry.message ? entry : null);
      if (!info || !onPanel() || candidate !== entry) return;
      $('#manualRegister').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      $('#wb-file').focus({ preventScroll: true });
      toast('已加载原件路径与摘要，请核对后点击登记');
    };
    if (form) {
      const edited = () => {
        if (candidate) $('#wb-register-source').value = '';
        verifiedInspect = null;
        clearCandidate();
        renderPreview(null);
      };
      $('#wb-dir').onchange = edited;
      $('#wb-file').oninput = edited;
      $('#wb-register-source').onchange = () => {
        clearCandidate();
        if ($('#wb-register-job')) $('#wb-register-job').checked = false;
      };
      if ($('#wb-register-job')) $('#wb-register-job').onchange = clearCandidate;
      $('#wb-inspect-btn').onclick = () => inspectCurrent(candidate?.message ? candidate : null);
    }
    wbOutputFolder(rid, generation, pickFile, fmtSize);
    if ($('#artRounds')) {
      $('#artRounds').onclick = async (e) => {
        const btn = e.target.closest('button[data-rfile]');
        if (!btn) return;
        if (!form) return toast('请先授权映射目录');
        const [ri, fi] = btn.dataset.rfile.split(':').map(Number);
        const rf = (displayRoundsList[ri]?.files || [])[fi];
        if (!rf || !rf.dirId) return toast('请先选择具体的映射目录与文件路径');
        await pickFile({ ...rf });
      };
    }
    $('#artPending').onclick=async e=>{
      const btn = e.target.closest('button[data-file],button[data-prior]');
      if (!btn) return;
      const x = btn.dataset.file !== undefined ? candidates[Number(btn.dataset.file)] : null;
      const h = btn.dataset.prior !== undefined ? prior[Number(btn.dataset.prior)] : null;
      if (x) {
        if (!form) return toast('请先授权映射目录');
        const picked = btn.dataset.match !== undefined ? (x.matches || [])[Number(btn.dataset.match)] : x;
        if (!picked || !picked.dirId) return toast('请先选择具体的映射目录与文件路径');
        await pickFile({ ...x, ...picked });
      } else if (h) {
        try { await wbPost('artifacts/history', { roomId: rid, jobId: h.job }); await openArtifacts(rid); }
        catch (err) { toast(err.message); }
      }
    };
    const registrationIds = new Map();
    if (form) form.onsubmit = async (event) => {
      event.preventDefault();
      const submit = form.querySelector('button[type=submit]');
      if (submit.disabled || !onPanel()) return;
      submit.disabled = true;
      try {
        const dirId = $('#wb-dir').value;
        const relPath = $('#wb-file').value.trim();
        const info = verifiedInspect?.dirId === dirId && verifiedInspect.path === relPath
          ? verifiedInspect : await inspectCurrent(candidate?.message ? candidate : null);
        if (!info || !onPanel() || verifiedInspect !== info || !info.sha256) return;
        const attached = $('#wb-register-job')?.checked ? fromDetail : null;
        const payload = {
          roomId: rid, dirId, path: info.path,
          messageId: candidate?.message || attached?.result.id || $('#wb-register-source').value,
          jobId: candidate?.job || attached?.jobId || '',
          relay: attached?.result.humanOrigin === 'relay',
          expectedSha256: info.sha256,
        };
        const signature = JSON.stringify(payload);
        if (!registrationIds.has(signature)) registrationIds.set(signature, crypto.randomUUID());
        await wbPost('artifacts/register', { ...payload, registrationId: registrationIds.get(signature) });
        registrationIds.delete(signature);
        toast('已登记成果版本');
        if (wb.open && wbState.revision === generation) openArtifacts(rid);
      } catch (err) { toast(err.message); }
      finally { submit.disabled = false; }
    };
    // R10: 绑定交付清单、正式导出、安全副本写入与跨文件对照交互路径
    let latestChecklistItems = [];
    const artifactVersionOpts = artifacts.flatMap(a =>
      a.versions.map(v => ({ id: v.id, label: `${a.path} · ${v.id.slice(0, 12)}` }))
    );
    const renderVersionOptions = (selectedVid = '') =>
      `<option value="">未绑定版本</option>` + artifactVersionOpts.map(o =>
        `<option value="${esc(o.id)}"${o.id === selectedVid ? ' selected' : ''}>${esc(o.label)}</option>`
      ).join('');
    const loadChecklist = async () => {
      const box = $('#wb-checklist-items');
      if (!box) return;
      try {
        const res = await wbGet('artifacts/checklist', { room: rid });
        if (!wb.open || wbState.revision !== generation) return;
        const clItems = res.items || [];
        latestChecklistItems = clItems;
        if (!clItems.length) { box.textContent = '暂无交付清单项。'; return; }
        box.innerHTML = clItems.map(it =>
          `<div class="wb-cl-row" data-cl-id="${esc(it.id)}" style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:4px 0">` +
            `<span>${it.required ? '【必交】' : '【可选】'}<strong>${esc(it.title)}</strong> · ${it.versionId ? esc(it.versionId.slice(0, 16)) + (it.accepted ? ' · 已批准' : ' · 待批准') : '未绑定版本'}</span>` +
            `<select class="wb-cl-row-ver" aria-label="为 ${esc(it.title)} 绑定版本">${renderVersionOptions(it.versionId || '')}</select>` +
            `<button type="button" data-cl-bind="${esc(it.id)}">绑定版本</button>` +
            `<button type="button" data-cl-req="${esc(it.id)}">${it.required ? '改为可选' : '设为必交'}</button>` +
          `</div>`
        ).join('');
      } catch (err) {
        if (wb.open && wbState.revision === generation) box.textContent = '加载清单失败：' + err.message;
      }
    };
    loadChecklist();
    if ($('#wb-checklist-items')) {
      $('#wb-checklist-items').onclick = async (e) => {
        const bindBtn = e.target.closest('button[data-cl-bind]');
        const reqBtn = e.target.closest('button[data-cl-req]');
        if (!bindBtn && !reqBtn) return;
        const itemId = (bindBtn || reqBtn).dataset.clBind || (bindBtn || reqBtn).dataset.clReq;
        const cur = latestChecklistItems.find(x => x.id === itemId);
        if (!cur) return;
        const row = (bindBtn || reqBtn).closest('.wb-cl-row');
        const selVer = row?.querySelector('.wb-cl-row-ver')?.value ?? (cur.versionId || '');
        try {
          await wbPost('artifacts/checklist', {
            roomId: rid,
            itemId: cur.id,
            title: cur.title,
            required: reqBtn ? !cur.required : Boolean(cur.required),
            versionId: bindBtn ? selVer : (cur.versionId || ''),
          });
          toast(bindBtn ? '已绑定清单项版本' : '已更新必交属性');
          await loadChecklist();
        } catch (err) { toast(err.message); }
      };
    }
    if ($('#wb-checklist-form')) {
      $('#wb-checklist-form').onsubmit = async (e) => {
        e.preventDefault();
        try {
          const title = $('#wb-cl-title').value.trim();
          const required = Boolean($('#wb-cl-req')?.checked);
          const versionId = $('#wb-cl-ver')?.value || '';
          const existingUnbound = versionId
            ? latestChecklistItems.find(x => x.title === title && !x.versionId)
            : null;
          await wbPost('artifacts/checklist', {
            roomId: rid,
            ...(existingUnbound ? { itemId: existingUnbound.id } : {}),
            title,
            required,
            versionId,
          });
          $('#wb-cl-title').value = '';
          toast(existingUnbound ? '已为已有清单项绑定版本' : '已更新交付清单');
          await loadChecklist();
        } catch (err) { toast(err.message); }
      };
    }
    if ($('#wb-formal-export-form')) {
      const scope = $('#wb-export-mode'), choices = $('#wb-export-approved');
      const result = $('#wb-export-result');
      scope.onchange = () => {choices.hidden = scope.value!=='selected';};
      $('#wb-export-pick').onclick = () => pickDirTo('wb-export-dir');
      $('#wb-formal-export-form').onsubmit = async (e) => {
        e.preventDefault();
        const submit = e.currentTarget.querySelector('button[type=submit]');
        if (submit.disabled) return;
        const versionIds = scope.value==='selected' ?
          [...choices.querySelectorAll('input:checked')].map(x=>x.value) : undefined;
        if (versionIds && !versionIds.length) {
          result.textContent = '请至少勾选一个已批准的文件版本。';
          return;
        }
        const targetDir=$('#wb-export-dir').value.trim(), includeEvidence=$('#wb-export-evidence').checked;
        submit.disabled = true;
        result.textContent = '正在核对决定、必交项、豁免与关联依据…';
        try {
          const pre = await wbGet('artifacts/preflight', {
            room: rid,
            versionIds: versionIds ? versionIds.join(',') : '',
            includeEvidence: includeEvidence ? '1' : '0',
          });
          if (!result.isConnected) return;
          const latest = scope.value==='selected' ? [...choices.querySelectorAll('input:checked')].map(x=>x.value) : undefined;
          if (targetDir!==$('#wb-export-dir').value.trim() || includeEvidence!==$('#wb-export-evidence').checked ||
              JSON.stringify(latest)!==JSON.stringify(versionIds)) {
            result.textContent='导出范围或目录已改变，请重新核对。';
            return;
          }
          if (!pre.canExport) {
            const firstBlock = (pre.blockers || []).slice(0, 3).map(b => b.reason).join('；');
            result.textContent = `导出预检发现 ${pre.blockerCount} 项阻塞：${firstBlock}`;
            toast('交付预检未通过，请先处理阻塞项');
            return;
          }
          const uncovNote = pre.uncoveredFiles?.length ? `（另提示 ${pre.uncoveredFiles.length} 份未关联附件尚未核对）` : '';
          result.textContent = `预检通过${uncovNote}，正在原子导出正式交付包…`;
          const res = await wbPost('artifacts/export', {
            roomId: rid, versionIds,
            targetDir, includeEvidence,
            preflightStamp: pre.preflightStamp,
          });
          if (!result.isConnected) return;
          result.textContent = `正式导出成功（${res.manifest?.fileCount || 0} 份${res.manifest?.evidenceIndex ? '，含离线依据索引' : ''}）${uncovNote}　${res.manifestPath || ''}`;
          toast('正式成果导出完成');
        } catch (err) {
          if (!result.isConnected) return;
          result.textContent = '导出已阻止　' + err.message;
          toast(err.message);
        } finally {submit.disabled = false;}
      };
    }
    if ($('#wb-safe-write-form')) {
      $('#wb-safe-write-form').onsubmit = async (e) => {
        e.preventDefault();
        try {
          const res = await wbPost('artifacts/safe-write', {
            roomId: rid,
            dirId: $('#wb-sw-dir').value,
            path: $('#wb-sw-path').value.trim(),
            baseSha256: $('#wb-sw-base-sha').value.trim(),
            copyTag: $('#wb-sw-tag').value.trim() || '新稿',
            content: $('#wb-sw-content').value,
          });
          $('#wb-sw-result').textContent = `写入路径：${res.writtenPath || ''}（mode=${res.mode || ''}${res.leaseConflict ? ' · 检测到编辑冲突已保护原件' : ''}）`;
          toast('安全写入完成');
        } catch (err) {
          $('#wb-sw-result').textContent = '写入失败：' + err.message;
          toast(err.message);
        }
      };
    }
    if ($('#wb-cross-compare-form')) {
      $('#wb-cross-compare-form').onsubmit = async (e) => {
        e.preventDefault();
        try {
          const fieldVal = $('#wb-cc-field').value.trim();
          const res = await wbPost('artifacts/cross-compare', {
            roomId: rid,
            firstVersionId: $('#wb-cc-v1').value,
            secondVersionId: $('#wb-cc-v2').value,
            mappings: [{
              label: fieldVal,
              field: fieldVal,
              leftKey: $('#wb-cc-k1').value.trim(),
              rightKey: $('#wb-cc-k2').value.trim(),
            }],
          });
          const rows = (res.results || []).map(c => `${c.label || c.field || ''}：${c.status || ''}（${c.reason || ''}）`).join('；');
          $('#wb-cc-result').textContent = rows || '对照完成';
          toast('跨文件对照完成');
        } catch (err) {
          $('#wb-cc-result').textContent = '对照失败：' + err.message;
          toast(err.message);
        }
      };
    }
    // AC-80-03/04/06: 项目记忆候选审阅、禁用/删除与上下文装配预览入口
    const loadMemories = async () => {
      const box = $('#wb-mem-list');
      if (!box) return;
      try {
        const res = await wbGet('memory', { room: rid, all: '1' });
        if (!wb.open || wbState.revision !== generation) return;
        const list = res.entries || res.memories || [];
        if (!list.length) { box.textContent = '暂无项目记忆条目。'; return; }
        box.innerHTML = list.map((m) =>
          `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:4px 0">` +
            `<span>[${esc(m.scope)} · ${esc(m.status)} · r${m.revision || 1}] <strong>${esc(m.subject || '未命名')}</strong>：${esc(String(m.content || '').slice(0, 120))}</span>` +
            (m.status === 'candidate' ? `<button type="button" data-mem-act="confirm" data-mem-id="${esc(m.id)}">确认生效</button>` : '') +
            (m.status === 'active' ? `<button type="button" data-mem-act="disable" data-mem-id="${esc(m.id)}">停用</button>` : '') +
            `<button type="button" data-mem-act="delete" data-mem-id="${esc(m.id)}">删除</button>` +
          `</div>`
        ).join('');
      } catch (err) {
        if (wb.open && wbState.revision === generation) box.textContent = '加载记忆失败：' + err.message;
      }
    };
    if ($('#wb-memory-tools')) {
      $('#wb-memory-tools').ontoggle = () => { if ($('#wb-memory-tools').open) loadMemories(); };
    }
    if ($('#wb-mem-list')) {
      $('#wb-mem-list').onclick = async (e) => {
        const btn = e.target.closest('button[data-mem-act]');
        if (!btn || btn.disabled) return;
        if (btn.dataset.memAct === 'delete' &&
            !confirm('删除这条记忆及本机装配记录中的对应正文？已发至外部客户端的副本无法收回。')) return;
        btn.disabled = true;
        try {
          await wbPost('memory/update', { roomId: rid, id: btn.dataset.memId, action: btn.dataset.memAct });
          toast('记忆状态已更新');
          await loadMemories();
        } catch (err) { toast(err.message); }
        finally { btn.disabled = false; }
      };
    }
    if ($('#wb-mem-add-form')) {
      $('#wb-mem-add-form').onsubmit = async (e) => {
        e.preventDefault();
        try {
          await wbPost('memory', {
            roomId: rid, scope: 'project',
            subject: $('#wb-mem-subject').value.trim(),
            content: $('#wb-mem-content').value.trim(),
            confirm: false,
          });
          $('#wb-mem-subject').value = '';
          $('#wb-mem-content').value = '';
          toast('已记录候选记忆，请确认后生效');
          await loadMemories();
        } catch (err) { toast(err.message); }
      };
    }
    if ($('#wb-mem-preview-btn')) {
      $('#wb-mem-preview-btn').onclick = async () => {
        try {
          const pv = await wbPost('memory/assemble-preview', { roomId: rid });
          const inc = (pv.included || []).filter((x) => x.kind === 'memory').length;
          $('#wb-mem-preview').textContent = pv.blocked
            ? `装配受阻：${pv.blockReason || '存在口径冲突或超预算'}`
            : `只读装配预览：纳入有效记忆 ${inc} 条，省略 ${(pv.omitted || []).length} 条，字符 ${pv.usedChars}/${pv.maxChars}（摘要 ${pv.assemblyStamp || ''}）`;
        } catch (err) {
          $('#wb-mem-preview').textContent = '预览失败：' + err.message;
        }
      };
    }
  } catch (err) {
    if (wb.open && wbState.revision === generation) $('#wb-content').textContent = err.message;
  }
}

function wbArtifact(art) {
  const current = art.currentVersionId || art.versions[0].id;
  const activeDec = (v) => v.decisions.find((d) => !d.superseded && !d.requiresConfirmation) || null;
  const verStateBadge = (v, hasAnyApproved) => {
    const d = activeDec(v);
    if (!d) return v.id === current && hasAnyApproved ? '当前版本待复审' : '待拍板';
    const k = d.decisionKind || d.working?.decisionKind || 'pending_review';
    return {
      approve: '已批准验收（可正式交付）',
      return: '已退回修改（禁止交付）',
      comment: '仅留意见（待核）',
      pending_review: '待核（旧记录需重新确认）',
    }[k] || '待核';
  };
  const lastApprovedVer = art.versions.find((v) => {
    const d = activeDec(v);
    return d && (d.decisionKind || d.working?.decisionKind) === 'approve';
  }) || null;
  const heading = art.displayTitle || art.path;
  return `<details class="wb-artifact" ${art.dirId !== '@delivery' ? 'open' : ''}><summary>${esc(heading)} · ${art.versions.length} 个版本${lastApprovedVer ? ' · 上次验收版 ' + esc(lastApprovedVer.id.slice(0, 10)) : ''}</summary>
    ${art.versions.map((v) => `<article>
      <div><strong>${v.id === current ? '最近登记版本' : (lastApprovedVer && v.id === lastApprovedVer.id ? '上次验收版' : '历史版本')}</strong> · ${esc(verStateBadge(v, Boolean(lastApprovedVer)))}</div>
      <p class="wb-meta">${esc(wbWhen(v.id === current ? art.registeredAt : v.at))} · SHA-256 ${esc(v.sha256.slice(0, 12))}…</p>
      <p class="wb-meta">${esc(v.id)} · ${esc(v.working.label)}</p>
      <div class="wb-actions">${wbBtn('定位批注与重做','annotate',v.id)}${v.id === current && art.dirId !== '@delivery' ? wbBtn('打开工作原件', 'open-file', v.id, 'working') : ''}
        ${wbBtn('打开留存版本', 'open-file', v.id, 'snapshot')}
        ${art.path.toLowerCase().endsWith('.pdf') ? wbBtn('PDF 预览', 'preview', v.id) : ''}
        ${wbBtn('记录人工拍板', 'decide', v.id, art.id)}</div>
      ${v.submissions.map((s) => `<p class="wb-meta">${esc(state.members?.find(m=>m.id===s.agentId)?.name||s.agentId||'')} · ${esc({ agent: 'Agent 正式回帖', human_relay: '人工代传', human: '人工登记' }[s.origin] || s.origin)}
        ${s.jobId ? wbBtn('查看来源派单', 'detail', s.jobId, wbState.artifactRoom) : ''}
        ${s.messageId ? wbBtn('定位来源消息', 'jump-source', s.messageId) : ''}</p>`).join('')}
      ${v.decisions.map((d) => `<p class="wb-text">${esc(d.actor)} · ${esc(wbDecisionLabel(d))} · ${esc(wbWhen(d.at))}\n${esc(d.text)}</p>
        ${d.sourceText && d.sourceText !== d.text ? `<details><summary>记录时的人类原话</summary><div class="wb-text">${esc(d.sourceText)}</div></details>` : ''}
        <div class="wb-actions">${wbBtn(d.requiresConfirmation ? '定位代传依据' : '定位拍板原话', 'jump-source', d.messageId)}</div>`).join('')}
    </article>`).join('')}
    ${art.versions.length > 1 && /\.(docx|xlsx|txt|md)$/i.test(art.path) ? `<div class="wb-actions">
      <select aria-label="选择对照版本" data-compare="${esc(art.id)}">${art.versions.filter((v) => v.id !== current).map((v) => `<option value="${esc(v.id)}">${esc(wbWhen(v.at))} · ${esc(v.sha256.slice(0, 8))}</option>`).join('')}</select>
      ${wbBtn(art.path.toLowerCase().endsWith('.docx')?'与最近版本比较 Word 段落、表格与页眉页脚':art.path.toLowerCase().endsWith('.xlsx')?'与最近版本比较 Excel 单元格与公式':'与最近版本比较', 'compare', current, art.id)}</div>` : ''}
  </details>`;
}

function wbDecisionLabel(decision) {
  if (decision.requiresConfirmation) return '历史记录 · 代传依据待人工确认';
  const kind = decision.decisionKind || decision.working?.decisionKind || 'pending_review';
  const kindLabel = {
    approve: '已批准验收',
    return: '已退回修改',
    comment: '意见（待核）',
    pending_review: '待核（类型未明）',
  }[kind] || '待核（类型未明）';
  return decision.superseded ? `已替代（原：${kindLabel}）` : kindLabel;
}

function wbDecide(version, artifact) {
  const rid = wbState.artifactRoom;
  const art = wbState.artifacts.find((a) => a.id === artifact);
  const candidates = wbState.humans.filter((m) => m.humanOrigin === 'authored')
    .map((m) => ({ id: m.id, name: '#' + m.seq + ' ' + m.text.slice(0, 85) }));
  const source = wbSource && wbSource.room === rid && wbSource.human ? wbSource : null;
  if (source && !candidates.some((c) => c.id === source.id)) candidates.unshift({ id: source.id, name: '已选择 #'+ source.seq });
  const active = art.versions.flatMap((v) => v.decisions).filter((d) => !d.superseded)
    .map((d) => ({ id: d.id, name: wbWhen(d.at) + ' · ' + wbDecisionLabel(d) + ' · ' + d.text.slice(0, 45) }));
  const verObj = art.versions.find(v => v.id === version);
  const working = verObj.working;
  wbShow('decision', '记录人工拍板', `<form class="wb-form" id="wb-decision-form">
    <p>${esc(art.path)} · ${esc(verObj.sha256.slice(0, 12))}…</p>
    <p>${esc(working.label)}</p>
    ${['changed','unreadable'].includes(working.state)?'<label><span><input type="checkbox" id="snapshot-only" required> 我已人工核对，仅确认上述留存版本</span></label>':''}
    <label>决定类型<select id="wb-decision-kind" required>
      <option value="comment" selected>仅留意见（待核，不放行正式导出）</option>
      <option value="return">退回修改（否决，禁止正式导出）</option>
      <option value="approve">批准验收（允许正式导出此版本）</option>
    </select></label>
    <label>本人确认原话<select id="wb-decision-source" required>${wbOptions(candidates, source?.id, '选择你独立发送的确认意见')}</select></label>
    <p class="wb-meta">人工代传保留为依据。请关联你在本空间独立发送的确认意见。</p>
    <label>拍板说明（选填，留空采用原文）<textarea id="wb-decision-text"></textarea></label>
    <label>要替代的旧决定<select id="wb-decision-prior">${wbOptions(active, '', '新增独立决定')}</select></label>
    <div class="wb-actions"><button type="submit">保存拍板</button>${wbBtn('返回成果', 'artifacts', rid)}</div></form>`);
  $('#wb-decision-form').onsubmit = async (event) => {
    event.preventDefault();
    try {
      await wbPost('artifacts/decide', {
        roomId: rid, versionId: version, messageId: $('#wb-decision-source').value,
        decisionKind: $('#wb-decision-kind').value, expectedSha256: verObj.sha256,
        acknowledgment: working, supersedes: $('#wb-decision-prior').value, text: $('#wb-decision-text').value,
      });
      toast('已按来源、类型和版本记录拍板');
      openArtifacts(rid);
    } catch (err) { toast(err.message); }
  };
}

async function wbPreview(version) {
  const rev = wbState.revision;
  const res = await fetch('/api/human/artifacts/preview?' + new URLSearchParams({ room: wbState.artifactRoom, versionId: version }),
    { headers: { 'X-AgentChat-Token': SESSION_TOKEN, 'X-AgentChat-UI': '1' } });
  if (!res.ok) throw new Error((await res.json()).error);
  const pdf = await res.blob();
  if (!wb.open || wbState.revision !== rev) return;
  if (wbPreviewUrl) URL.revokeObjectURL(wbPreviewUrl);
  wbPreviewUrl = URL.createObjectURL(pdf);
  const frame = document.createElement('iframe');
  frame.className = 'wb-preview';
  frame.title = '留存 PDF 预览';
  frame.src = wbPreviewUrl;
  $('#wb-output').replaceChildren(frame);
  frame.scrollIntoView();
}

async function wbExportArtifacts() {
  const rid = wbState.artifactRoom;
  const {artifacts} = await wbGet('artifacts',{room:rid});
  if (rid!==wbState.artifactRoom || !wb.open) return;
  wbState.artifacts = artifacts;
  if (artifacts.some(a=>['changed','unreadable'].includes(a.versions[0].working.state))
      && !confirm('存在已变更或无法读取的工作原件。清单只记录留存版及其决定，继续导出？')) return;
  const name = state.rooms.find((r) => r.id === wbState.artifactRoom)?.name || '空间';
  const lines = ['# ' + name + '成果及拍板清单'];
  for (const art of wbState.artifacts) {
    lines.push('', '## ' + art.path);
    for (const v of art.versions) {
      lines.push('', '### ' + wbWhen(v.at), 'SHA-256 ' + v.sha256, v.id+' · '+v.working.label, v.working.digest ? '当前原件 SHA-256 '+v.working.digest : '');
      for (const s of v.submissions) {
        const source = { agent: 'Agent 正式回帖', human_relay: '人工代传', human: '人工登记' }[s.origin];
        lines.push('- ' + [source, s.jobId, s.attemptId, s.messageId].filter(Boolean).join(' · '));
      }
      for (const d of v.decisions) {
        lines.push('', '- ' + [d.actor, wbWhen(d.at), wbDecisionLabel(d), d.working?.label || '', d.messageId].join(' · '),
          '', d.text);
        if (d.sourceText && d.sourceText !== d.text) lines.push('', '来源原话', d.sourceText);
      }
    }
  }
  const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'AgentChat-成果及拍板清单.md';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function wbConfirmOrSubmit(action) {
  const job = wbState.job;
  const data = { roomId: job.roomId, jobId: job.jobId, attemptId: job.attemptId,
    memberConfigVer: job.memberConfigVer };
  if (action === 'body') {
    const text = $('#wb-body').value;
    if (!text.trim()) return toast('请填写外部答复正文');
    const warning = $('#wb-body-error');
    warning.textContent = '';
    let submitted;
    try {
      submitted = await wbPost('push/submit-body', { ...data, text, opId: 'wb_' + crypto.randomUUID() });
    } catch (err) {
      warning.textContent = err.message;
      if (warning.isConnected) $('#wb-body').focus();
      return;
    }
    toast(submitted.questionOnly ? '问题已登记，仍待正文' : '已补交外部正文');
  } else {
    if (action === 'retry-job' && !confirm('请先核实原任务未送达。重新派发可能造成重复执行，确定继续？')) return;
    await wbPost('jobs/resolve', { ...data, action: action === 'retry-job' ? 'redispatch' : 'human_confirmed' });
  }
  refresh();
  openWorkJob(job.roomId, job.jobId);
}

wb.addEventListener('click', async (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button || button.disabled) return;
  const { action, key, extra } = button.dataset;
  button.disabled = true;
  try {
    if (action === 'memory-manage') {
      const generation = wbState.revision;
      await openArtifacts(key);
      if (wb.open && wbState.view === 'artifacts' && wbState.revision === generation + 1) {
        const tools = $('#wb-memory-tools');
        if (tools) {
          tools.open = true;
          tools.scrollIntoView({block:'start'});
          tools.querySelector('summary').focus({preventScroll:true});
        }
      }
    }
    if (action === 'matrix') openMatrix();
    if (action === 'workflows') await openWorkflows();
    if (action === 'workflow-use') editWorkflow(key);
    if (action === 'workflow-save') await saveWorkflow();
    if (action === 'workflow-create') await createWorkflow(key);
    if (action === 'review-action') await reviewAction(key);
    if (action === 'inbox') openInbox();
    if (action === 'pr-inbox') await ProjectReview.inbox(key);
    if (action === 'pr-usage') await ProjectReview.usage(key);
    if (action === 'pr-issue') await ProjectReview.issue(key,extra);
    if (action === 'pr-convert') await ProjectReview.convert(key,extra);
    if (action === 'answer-source') await wbJump(wbState.job.roomId,key,Number(extra));
    if (action === 'answer') {
      const job = wbState.job;
      try {
        await wbPost('collaboration/decide', { roomId:job.roomId, jobId:job.jobId,
          operationId:crypto.randomUUID(), decisionId:key, choice:extra });
      } finally {
        await refresh();
        if (wb.open && wbState.job === job && wbState.view === 'detail') await openWorkJob(job.roomId,job.jobId);
      }
    }
    if (action === 'board') openWorkboard();
    if (action === 'final-audit') await openFinalDeliveryAudit(key || currentRoom);
    if (action === 'refresh' || action === 'more') await loadWorkboard(action === 'more');
    if (action === 'detail') await openWorkJob(extra, key);
    if (action === 'memory-review' && wbState.job?.jobId === key && wbState.job?.attemptId === extra) {
      await openMemoryReview(wbState.job);
    }
    if (action === 'artifacts') await openArtifacts(key);
    if (action === 'read-notes') await openReviewInbox(key);
    if (action === 'view-feedback') await openArtifacts(key,extra);
    if (action === 'enter') { wb.close(); switchRoom(key); }
    if (action === 'jump-job') await wbJump(wbState.job.roomId, wbState.job[key].id, wbState.job[key].seq);
    if (action === 'jump-source') await wbJump(wbState.artifactRoom, key);
    if (action === 'reuse') wbReuse();
    if (action === 'template') wbSaveTemplate();
    if (['body','confirm-job','retry-job'].includes(action)) await wbConfirmOrSubmit(action);
    if (action === 'decide') wbDecide(key, extra);
    if (action === 'export-artifacts') await wbExportArtifacts();
    if (action === 'annotate') await annotateVersion(key);
    if (action.startsWith('quote-')) await quoteAction(action,key,extra);
    if (action === 'open-file') {
      const v = wbState.artifacts.flatMap(a=>a.versions).find(v=>v.id===key);
      if (extra==='working' && v.working.state!=='same' && !confirm(v.working.label+'。继续打开原件？')) return;
      const r = await wbPost('artifacts/open', {roomId:wbState.artifactRoom,versionId:key,which:extra,acknowledgment:v.working});
      toast(r.working.label);
    }
    if (action === 'preview') await wbPreview(key);
    if (action === 'compare') {
      const rev = wbState.revision;
      const first = button.parentElement.querySelector('select').value;
      const diff = await wbGet('artifacts/compare', { room: wbState.artifactRoom, first, second: key });
      if (wb.open && rev === wbState.revision) {
        renderComparison(diff,first,key);
        $('#wb-output').scrollIntoView();
      }
    }
  } catch (err) { toast(err.message); }
  finally { button.disabled = false; }
});

function workbenchSelectSource(message) {
  if (!message) return;
  wbSource = { id: message.id, seq: message.seq, room: currentRoom, human: message.humanOrigin === 'authored' && !message.simulated };
  openArtifacts(currentRoom);
}

// Keep a paginated historical view stable while the server continues publishing lastSeq.
const follow = {room:'',held:false,seen:0,forcing:false};
const feedNode = $('#feed');
function watchScroll(){
  if(follow.room!==currentRoom || follow.forcing) return;
  const far=feedNode.scrollHeight-feedNode.clientHeight-feedNode.scrollTop>90;
  if(far && !follow.held){follow.held=true;follow.seen=state.lastSeq||0;}
  if(!far && !window.workbenchHistory && follow.seen>=state.lastSeq) follow.held=false;
  updateFollow();
}
function updateFollow(){
  renderOnceEvidence();
  const history=window.workbenchHistory;
  const count=Math.max(0,(state.lastSeq||0)-(follow.seen||0));
  wbHistoryButton.hidden=!(history || follow.held);
  wbHistoryButton.textContent='↓ 滚动到最新'+(count?' · '+count+' 条新消息':'');
  const badge=$('#roomResults');
  const artN = roomOf()?.statusInfo?.artifacts||0;
  const artSig = String(artN);
  if (badge && badge.dataset.sig !== artSig) {
    badge.dataset.sig = artSig;
    badge.innerHTML = `${typeof ico==='function'?ico('award'):''}<span class="lbl">成果</span><span class="hbadge${artN?' on':''}">${artN}</span>`;
    badge.setAttribute('aria-label', '本空间成果 ' + artN);
  }
  const opt=taskOptions.get(currentRoom);
  const effLbl={minimal:'极简',low:'低',medium:'中',high:'高',xhigh:'极高',max:'最高',default:'默认'};
  const onceEl = $('#onceOptions');
  if (onceEl) {
    if(opt && Object.keys(opt).length){
      const parts=[];
      if(opt.historyMode==='focus')parts.push('精简旧回复');
      if(opt.historyMode==='all')parts.push('全部历史');
      if(opt.effort)parts.push(effLbl[opt.effort]||opt.effort);
      if(opt.contextWindow)parts.push('窗口'+opt.contextWindow);
      else if(opt.context)parts.push(Math.round(opt.context/1000)+'k');
      if(opt.model && !parts.length)parts.push(opt.model);
      const lbl = parts.length?parts.join(' · '):'已设置';
      if (onceEl.dataset.sig !== 'on:' + lbl) {
        onceEl.dataset.sig = 'on:' + lbl;
        onceEl.innerHTML = `${typeof ico==='function'?ico('sliders'):''}<span>${esc(lbl)}</span>`;
        onceEl.classList.add('toggled');
      }
    }else if (onceEl.dataset.sig !== 'off') {
      onceEl.dataset.sig = 'off';
      onceEl.innerHTML = `${typeof ico==='function'?ico('sliders'):''}<span>强度与上下文</span>`;
      onceEl.classList.remove('toggled');
    }
  }
}
feedNode.addEventListener('scroll',watchScroll,{passive:true});
async function goLatest(){
  const rid=currentRoom;
  window.getSelection()?.removeAllRanges();
  roomReqGen++;
  follow.forcing=true;
  follow.held=false;
  window.workbenchHistory=null;
  lastFeedKey='';
  await refresh();
  if(currentRoom!==rid)return;
  follow.forcing=false;
  if((state.messages.at(-1)?.seq||0)<state.lastSeq){
    follow.held=true;
    updateFollow();
    toast('最新消息尚未加载，请重试');
    return;
  }
  feedNode.scrollTop=feedNode.scrollHeight;
  follow.seen=state.lastSeq;
  updateFollow();
}
wbHistoryButton.onclick=goLatest;
$('.composer').prepend(wbHistoryButton);
const taskOptions=new Map();
const evidenceByRoom = new Map();
function changeEvidence(rid, value) {
  if (!rid || currentRoom!==rid) return;
  if (value) evidenceByRoom.set(rid,value);
  else evidenceByRoom.delete(rid);
  renderOnceEvidence();
}
function renderOnceEvidence() {
  const rid = currentRoom;
  window.AgentChatWorkspace?.renderEvidence(rid,evidenceByRoom.get(rid),value=>changeEvidence(rid,value));
}
function selectSettings(scope,job=null){
  const rid=job?.roomId||currentRoom;
  const current=scope==='once'?taskOptions.get(rid):job?.preferences||state.runOptions?.[scope];
  const member=state.members.find(a=>a.id===scope||a.id===job?.agentId);
  const mode=member?.listenMode||job?.mode;
  const cfg=state.bridgeCfgs?.[member?.id]||{};
  const cmdHint=(cfg.cmd||'')+' '+(member?.clientType||'')+' '+(member?.name||'');
  const isCodebuddy=/workbuddy|codebuddy/i.test(cmdHint);
  const isCodex=/codex/i.test(cmdHint);
  const isClaude=/claude/i.test(cmdHint);
  const hasPlaceholder=/\{effort\}/i.test(cfg.cmd||'');
  const supportsEffort=mode!=='headless_cli'||isCodebuddy||isCodex||isClaude||hasPlaceholder;
  const effortOpts=(!supportsEffort)?''
    :(isCodex&&!isCodebuddy&&!hasPlaceholder)
      ?'<option value="low">低（low）</option><option value="medium">中（medium）</option><option value="high">高（high）</option><option value="xhigh">极高（xhigh）</option>'
    :(isClaude&&!isCodebuddy&&!hasPlaceholder)
      ?'<option value="low">低（low）</option><option value="medium">中（medium）</option><option value="high">高（high）</option><option value="max">最高（max）</option>'
    :'<option value="minimal">极简（minimal）</option><option value="low">低（low）</option><option value="medium">中（medium）</option><option value="high">高（high）</option><option value="xhigh">极高（xhigh）</option><option value="max">最高（max）</option>';
  const title=scope==='once'?'本次派单':scope==='room'?'空间默认':job?'未领取任务':member?.name;
  const hasCwPlaceholder = /\{context_window\}/i.test(cfg.cmd || '');
  const cwSupportNote = mode === 'window_push'
    ? '模式 B 外部窗口：仅作为提示写入派单，窗口大小由外部客户端决定。'
    : mode === 'long_poll'
      ? '模式 C 长轮询：按外部客户端能力领取，未回报则标为未核实。'
      : (isCodebuddy || hasCwPlaceholder)
        ? '模式 A：当前接入端支持下发 --context-window 参数（旧版 CLI 若不支持会在回执注明未下发及原因）。'
        : '模式 A：当前命令未声明 {context_window} 且非 CodeBuddy CLI，设置窗口偏好将标注「窗口参数未下发及原因」，不会伪装已生效。';
  wbShow('settings',title+' · 历史范围、输入预算与模型窗口', '<form class="wb-form" id="runForm">'+
    '<p class="wb-meta">优先级：本次派单 &gt; 成员默认 &gt; 空间默认；留空表示继承，任务领取后锁定。</p>'+
    '<fieldset style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:8px"><legend style="font-size:12px;color:var(--ink2)">1. 模型与思考强度</legend>'+
    '<label>模型名称（可从候选下拉点选，亦支持手填）<input name="model" list="runModelDatalist" maxlength="80" placeholder="沿用接入设置，点选或手填"></label>'+
    '<datalist id="runModelDatalist"></datalist>'+
    '<label>思考强度<select name="effort"><option value="">继承</option><option value="default">客户端默认</option>'+
    effortOpts+'</select></label></fieldset>'+
    '<fieldset style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:8px"><legend style="font-size:12px;color:var(--ink2)">2. 历史范围与输入字数预算</legend>'+
    '<label>历史范围<select name="historyMode"><option value="">继承（默认按预算自动扩展）</option><option value="auto">按预算自动扩展（高预算纳入更多历史）</option><option value="focus">精简旧回复（保留取样内人类要求、最近回复和本次明确引用）</option><option value="stage">本阶段（自截断点起）</option><option value="recent">仅最近窗口（前 12 / 后 6 条）</option><option value="all">全部历史（受输入字数预算约束）</option><option value="selected">仅指定消息 + 触发消息</option></select></label>'+
    '<label>补入消息（可选，最多 50 条）<input name="selectedSeqs" placeholder="例如 1, 5, 8-12"><small id="selection-preview" role="status"></small></label>'+
    '<label>输入字数预算<select id="presetRange"><option value="">继承或自定义</option><option value="8000">精简 · 8 千字</option><option value="32000">标准 · 3.2 万字</option><option value="96000">深入 · 9.6 万字</option><option value="200000">超长 · 20 万字</option><option value="400000">极长 · 40 万字</option></select></label>'+
    '<label>自定义输入与输出合计字数<input type="number" min="1024" max="500000" name="context" placeholder="默认 32000，预留最多 4096 字输出"></label></fieldset>'+
    '<fieldset style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:8px"><legend style="font-size:12px;color:var(--ink2)">3. 模型窗口与输出要求</legend>'+
    '<label>模型上下文窗口<select name="contextWindow">'+
    '<option value="">继承</option><option value="auto">自动匹配模型上限（auto）</option><option value="default">客户端默认（default）</option>'+
    '<option value="max">最大上下文窗口（max）</option><option value="64000">64k tokens</option><option value="128000">128k tokens</option><option value="200000">200k tokens</option><option value="400000">400k tokens</option></select></label>'+
    '<p class="wb-meta">'+esc(cwSupportNote)+'</p>'+
    '<label>输出要求<select name="output"><option value="">继承</option><option value="short">群内简答</option><option value="full">完整交付</option><option value="summary">摘要附全文</option></select></label></fieldset>'+
    '<p class="wb-meta" id="runParamPreview"></p>'+
    '<p class="wb-meta">置顶的人类消息作为固定硬约束优先保留；首轮独立核对严格隔离历史与工作目录。'+(scope==='once'?'仅用于下一条群聊派单。':'')+'</p>'+
    '<div class="wb-actions"><button type="submit">保存设置</button><button type="button" id="clearOptions">清空设置</button>'+
    (scope==='once'?'<button type="button" id="spaceOptions">空间默认</button>':'')+'</div></form>');
  const f=$('#runForm');
  for(const [k,v] of Object.entries(current||{}))if(f.elements[k])f.elements[k].value=Array.isArray(v)?v.join(','):v;
  const fillModelDatalist=(items)=>{
    const dl=$('#runModelDatalist');
    if(!dl)return;
    const seen=new Set();
    const out=[];
    for(const raw of items){
      const id=String(typeof raw==='string'?raw:(raw?.id||raw?.name||'')).trim();
      if(!id||seen.has(id))continue;
      seen.add(id);
      const src=raw?.source?`（${raw.source}）`:'';
      out.push(`<option value="${esc(id)}">${esc(id+src)}</option>`);
    }
    dl.innerHTML=out.join('');
  };
  const la=(state.localAgents||[]).find(a=>a.id===member?.clientType);
  fillModelDatalist([...(la?.models||[]), la?.currentModel||'', member?.model||''].filter(Boolean));
  if(member?.clientType&&typeof collaborationJson==='function'){
    collaborationJson('/api/human/models/probe',{clientId:member.clientType,roomId:rid,agentId:member.id},AbortSignal.timeout(12000))
      .then(d=>{
        const probed = d?.models || [];
        const hasLive = probed.some(m => m && m.kind !== 'reference');
        const extras = hasLive ? [d?.default?.id || '', d?.recent?.id || ''] : (la?.models || []);
        fillModelDatalist([...probed, ...extras, member?.model||''].filter(Boolean));
      })
      .catch(()=>{});
  }
  if(current?.context && [...$('#presetRange').options].some(o=>o.value===String(current.context)))$('#presetRange').value=String(current.context);
  const updatePreview = () => {
    const hmLbl = { auto: '按预算自动扩展', focus: '精简旧回复', stage: '本阶段', recent: '最近窗口(12+6)', all: '全部历史', selected: '仅指定消息' };
    const hm = f.elements.historyMode.value || 'auto';
    const note=$('#selection-preview');
    try {
      const picks=AgentChatWorkspace.selectionNumbers(f.elements.selectedSeqs.value);
      const shown=picks.slice(0,8).map(n=>'#'+n).join('、');
      note.textContent=picks.length ? '指定 '+picks.length+' 条 · '+shown+(picks.length>8?'…':'') : '';
      note.classList.remove('ev-reason');
    } catch(err) {note.textContent=err.message;note.classList.add('ev-reason');}
    const ctx = f.elements.context.value || '32000';
    const cw = f.elements.contextWindow.value || '客户端默认';
    const ef = f.elements.effort.value || '默认';
    const md = f.elements.model.value || '沿用接入模型';
    $('#runParamPreview').textContent = `实传预览：历史范围=${hmLbl[hm] || hm} ｜ 输入预算=${ctx}字 ｜ 模型窗口=${cw} ｜ 实传参数=${md} / 强度 ${ef}` + (hm === 'focus' ? '。仅适合依据明确的单项任务。本人本次指令中的 #消息号可按需补入，跨阶段请填序号补入依据，跨轮汇总请选全部历史。' : '');
  };
  f.addEventListener('input', updatePreview);
  f.addEventListener('change', updatePreview);
  updatePreview();
  $('#presetRange').onchange=e=>{f.elements.context.value=e.target.value;updatePreview();};
  $('#clearOptions').onclick=()=>{f.reset();updatePreview();};
  if($('#spaceOptions'))$('#spaceOptions').onclick=()=>selectSettings('room');
  f.onsubmit=async e=>{
    e.preventDefault();
    const preferences=Object.fromEntries([...new FormData(f)].filter(([,v])=>v));
    try{
      if(preferences.selectedSeqs) preferences.selectedSeqs=AgentChatWorkspace.selectionNumbers(preferences.selectedSeqs);
      if(scope==='once'){
        if(Object.keys(preferences).length)taskOptions.set(rid,preferences);
        else taskOptions.delete(rid);
      }else await wbPost('run-options',{roomId:rid,scope,preferences});
      wb.close(); await refresh();toast('设置已保存');
    }catch(err){toast(err.message)}
  };
}
async function retryProviderJob(button) {
  const j = wbState.job;
  if (!j || j.jobId !== button.dataset.job || j.attemptId !== button.dataset.attempt || j.status !== 'failed') return;
  if (!confirm(`已确认 #${j.triggerSeq} 未执行且已解决接入问题？\n将按原单配置重新排队，可能产生费用。请先确认没有生成文件或其他外部操作。`)) return;
  button.disabled = true;
  try {
    const r = await wbPost('jobs/retry-provider',{roomId:j.roomId,jobId:j.jobId,attemptId:j.attemptId,confirmedNotExecuted:true,requestId:button.dataset.requestId ||= crypto.randomUUID()});
    toast(r.message);
    if (wb.open && wbState.job === j) await openWorkJob(j.roomId,j.jobId);
  } catch(e) { toast(e.message); }
  finally { button.disabled = false; }
}

const memoryScopeLabel = { personal:'个人', project:'本项目', role:'成员', task:'任务' };

function memoryNote(job) {
  const r = job.report || {};
  if (job.status === 'failed' && r.errorCode === 'context_memory_conflict') {
    return `<section class="provider-note memory-note"><strong>先核对本单口径</strong>
      <p>已确认的记忆相互冲突或发生了变更。本次未调用模型。</p>
      <div class="wb-actions">${wbBtn('选择本单口径', 'memory-review', job.jobId, job.attemptId)}
        ${wbBtn('管理项目记忆','memory-manage',job.roomId)}</div></section>`;
  }
  const m = r.memoryDelivery;
  if (!m) return '';
  return `<p class="wb-memory-receipt">确认记忆 ${Number(m.count)} 条 · ${m.written ?
    '已写入客户端，是否采用未核实' : '已组装，是否写入客户端未核实'}</p>`;
}

async function openMemoryReview(job) {
  wbShow('memory-review', '选择本单口径', '正在核对记忆来源与适用范围…');
  const generation = wbState.revision;
  const current = () => wb.open && wbState.revision === generation && wbState.job === job;
  const back = wbBtn('返回派单详情', 'detail', job.jobId, job.roomId);
  const refresh = wbBtn('重新核对', 'memory-review', job.jobId, job.attemptId);
  const identity = {roomId:job.roomId, jobId:job.jobId};
  try {
    const pv = await wbPost('memory/assemble-preview', identity);
    if (!current()) return;
    if (pv.sealedCheck || pv.hardConstraintsBlocked) throw new Error('本单已进入独立核对或超出预算，请先核对任务。');
    const groups = pv.conflicts || [];
    $('#wb-content').innerHTML = `<div class="wb-actions">${back}${refresh}</div>
      <h3>${esc(job.roomName)} · ${esc(job.agentName)} · #${Number(job.triggerSeq)}</h3>
      <div class="wb-text">${esc(job.trigger?.text || '')}</div>
      <p>选择仅对本单生效，其他任务和长期记忆保持不变。</p>
      <form id="memory-review-form">
        ${groups.map((group,i)=>`<fieldset class="wb-memory-picks">
          <legend>${esc(group.subject)} · 选一条</legend>
          ${group.sources.map(item=>`<label><input type="radio" name="memory-${i}" value="${esc(item.id)}" required>
            <span><small>${esc(memoryScopeLabel[item.scope] || '记忆')} · 第 ${Number(item.revision)} 版</small>
            <span class="wb-memory-body">${esc(item.content)}</span></span></label>`).join('')}
        </fieldset>`).join('') || '<p>当前已经没有冲突。可按最新确认的记忆重派。</p>'}
        <div class="wb-actions"><button class="primary" type="submit">确认并重派本单</button>
          <span class="wb-meta">按原配置重新排队，调用模型可能产生费用。</span></div>
        <div role="alert" id="wb-memory-result"></div>
      </form>`;
    const form = $('#memory-review-form');
    const submit = form.querySelector('[type=submit]');
    const sync = () => { submit.disabled = !form.checkValidity(); };
    form.onchange = sync;
    sync();
    $('#wb-content').scrollTop = 0;
    form.onsubmit = async event => {
      event.preventDefault();
      if (!current() || submit.disabled || !form.checkValidity()) return;
      submit.disabled = true;
      const selectedIds = [...new FormData(form).values()];
      form.querySelectorAll('input').forEach(el=>el.disabled=true);
      try {
        const res = await wbPost('jobs/retry-memory', {...identity, attemptId:job.attemptId,
          expectedStamp:pv.assemblyStamp, selectedIds, requestId:crypto.randomUUID()});
        if (current()) {
          toast(res.message);
          await openWorkJob(job.roomId,job.jobId);
        }
      } catch (e) {
        if (!current()) return;
        $('#wb-memory-result').textContent = e.message + ' 请先返回派单详情核实状态，再重新核对。';
      }
    };
  } catch(e) {
    if (current()) $('#wb-content').innerHTML = `<div class="wb-actions">${back}${refresh}</div><p role="alert">${esc(e.message)}</p>`;
  }
}

function providerNote(job) {
  const d = job.diagnosis || job.providerHold;
  if (!d) return '';
  const held = job.providerHold || (state.room?.id===job.roomId && (state.providerHolds||[]).some(h => h.agentId===job.agentId && (!h.until || h.until>Date.now())));
  const retry = job.status==='failed' && !held && job.mode==='headless_cli';
  const next = held ? '后续任务暂存。请在空间顶部核对接入提醒并恢复队列。' :
    (job.status==='sent_unknown' ? '先核实原客户端和已生成的文件，避免重复执行。' : '本次未交付。请先核实执行记录。');
  return `<section class="provider-note"><strong>${esc(d.title)}</strong>
    <p>${esc(job.report?.errorDetail || d.advice)}</p><p>${esc(next)}</p>
    ${retry ? `<button data-ac-click="retryProviderJob" data-job="${esc(job.jobId)}" data-attempt="${esc(job.attemptId)}">核实后重派本单</button>` : ''}
    </section>`;
}

function runInfo(job){
  const p=job.preferences||{},r=job.report||{};
  const hmLbl={auto:'按预算自动扩展',focus:'精简旧回复',recent:'仅最近窗口',stage:'本阶段',all:'全部历史',selected:'指定消息'};
  const setting=[p.model||'沿用成员模型',p.effort||'默认',({full:'完整交付',summary:'摘要附全文',short:'简答'})[p.output]||'完整交付'].join(' · ');
  const histRange = r.historyRange || (hmLbl[p.historyMode || 'auto'] || '按预算自动扩展');
  const budgetTxt = r.inputBudget || ((p.context || 32000) + ' 字');
  const winTxt = (r.modelWindow || p.contextWindow || '客户端默认') + (r.windowStatus ? '（' + r.windowStatus + '）' : '');
  const usage = window.AgentChatWorkspace?.triggerUsage?.(job.triggerUsage,esc)||'';
  return memoryNote(job)+providerNote(job)+usage+'<section class="runSummary"><strong>'+esc(job.providerHold?'等待恢复队列':job.diagnosis?'任务记录':job.routing||r.failure||'任务记录')+'</strong>'+
   (job.status==='pending'?' <button id="editRun" data-ac-click="selectWorkbenchJobSettings">本单设置</button>':'')+
   '<details open><summary>历史范围、输入预算、模型窗口与实传参数</summary>'+
   (r.reportedUsage?'<p class="reported-tokens">'+(usage?'当前尝试 · ':'')+esc(reportedTokensText(r.reportedUsage))+'</p>':'')+
   '<p>用户偏好　'+esc(setting)+'</p>'+
   '<p>历史范围　'+esc(histRange)+'</p>'+
   '<p>输入预算　'+esc(budgetTxt)+esc(window.AgentChatWorkspace.inputSize(r))+'</p>'+
   '<p>模型窗口　'+esc(winTxt)+'</p>'+
   '<p>实传参数　'+esc(r.sent||(job.mode==='window_push'?'外部客户端设置':'未核实'))+'</p>'+
   '<p>客户端上报　'+esc([r.reportedModel||'模型未知',r.reportedEffort||'强度未核实',r.window||'窗口未知',r.capabilities||''].filter(Boolean).join(' · '))+'</p>'+
   '<p>实际模型　'+esc(job.modelSource==='runtime'?job.model:'未核实')+'</p>'+
   '<p>材料与省略　'+esc([r.materials||'客户端未回报',r.omitted,job.diagnosis?'':r.failure].filter(Boolean).join(' · '))+'</p>'+
   (!job.diagnosis && r.errorCode!=='context_memory_conflict' && (r.failureKind||r.errorCode||r.errorDetail)?'<p style="color:var(--danger,#e5484d)">失败诊断　'+esc([r.failureKind,r.failureSource,r.errorCode,r.requestedModel?'请求模型='+r.requestedModel:''].filter(Boolean).join(' · '))+(r.errorDetail?'<br>'+esc(r.errorDetail):'')+'</p>':'')+
   (Array.isArray(r.hintModels)&&r.hintModels.length?'<p class="wb-meta">报错附带候选提示（不可信来源，仅供参考，未改写本机核准名单）：'+esc(r.hintModels.join('、'))+'</p>':'')+
   '<p>触发 #'+esc(job.triggerSeq)+' · 后继 '+esc(job.followups?.join('、')||'无')+'</p></details></section>';
}

async function openFinalDeliveryConfirm(rid, msgId) {
  if (!rid || !msgId) return;
  wbShow('final-confirm', '确认终稿交付与剩余任务处理', '正在核查未完成任务…');
  try {
    const info = await wbGet('final-delivery/preview', { room: rid, msgId });
    const affected = info.affectedTasks || [];
    const m = info.message || {};
    const listHtml = affected.length
      ? `<h3>受影响的未完成任务（${affected.length} 条）</h3><ul>` + affected.map((t) =>
          `<li class="wb-meta">#${t.triggerSeq} · <strong>${esc(t.agentName)}</strong>（${esc(t.status)}${t.latestAttemptStatus ? '/' + esc(t.latestAttemptStatus) : ''}）· ${esc(t.triggerText || '')}</li>`
        ).join('') + `</ul><p class="wb-meta">系统不会静默取消他人任务，请明确选择处理方式：</p>`
      : `<p class="wb-meta">当前无其他未完成任务，确认后将锁定本轮终稿，其余角色保持静默直至您开启新一轮。</p>`;
    const previewVersion = info.previewVersion || '';
    const actionsHtml = affected.length
      ? `<button type="button" id="fdKeepBtn" class="primary">保留上述任务继续执行（推荐默认）</button><button type="button" id="fdCancelBtn">确认收尾锁群并取消未开始任务</button>`
      : `<button type="button" id="fdLockBtn" class="primary">确认终稿并锁群</button>`;
    $('#wb-content').innerHTML =
      `<h3>待确认终稿消息 · #${m.seq || ''} ${esc(m.authorName || '')}</h3>` +
      `<div class="wb-text">${esc(m.text || '')}</div>${listHtml}` +
      `<div class="wb-actions">${actionsHtml}${wbBtn('查看终稿与取消复核', 'final-audit', rid)}</div>`;
    const submitPolicy = async (policy) => {
      try {
        const res = await wbPost('final-delivery/confirm', {
          roomId: rid, msgId, remainingPolicy: policy, expectedPreviewVersion: previewVersion,
        });
        toast(res.roomLocked ? '已确认终稿并锁群' : '已记录终稿里程碑，保留其余任务继续执行');
        wb.close();
        await refresh();
      } catch (err) {
        toast(err.message);
        if (String(err.message || '').includes('发生变化')) openFinalDeliveryConfirm(rid, msgId);
      }
    };
    if ($('#fdKeepBtn')) $('#fdKeepBtn').onclick = () => submitPolicy('keep_running');
    if ($('#fdCancelBtn')) $('#fdCancelBtn').onclick = () => submitPolicy('cancel_pending');
    if ($('#fdLockBtn')) $('#fdLockBtn').onclick = () => submitPolicy('');
  } catch (err) {
    $('#wb-content').textContent = err.message;
  }
}
window.openFinalDeliveryConfirm = openFinalDeliveryConfirm;

async function openFinalDeliveryAudit(rid = currentRoom) {
  if (!rid) return;
  wbShow('final-audit', '终稿锁群与被取消任务复核（只读清单）', '正在读取…');
  try {
    const data = await wbGet('final-delivery/audit', { room: rid });
    const records = data.records || [];
    const policyLbl = { none: '无剩余任务', cancel_pending: '收尾并取消未开始任务', keep_running: '保留其余任务继续执行' };
    const srcLbl = { explicit_agent: 'Agent 明确终稿标记', human_confirm: '人工结构化确认', legacy_inferred: '旧版本锁群记录' };
    const html = records.length ? records.map((rec) => {
      const tasks = rec.affectedTasks || [];
      const rows = tasks.length ? tasks.map((t) => {
        const canRestore = Boolean(t.restorable);
        return `<li class="wb-meta" style="margin:6px 0">` +
          (canRestore ? `<label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" class="fd-restore-chk" value="${esc(t.jobId)}">` : `<span>⛔ `) +
          `<strong>${esc(t.agentName)}</strong> · #${t.triggerSeq} · 当前状态：${esc(t.status)}${t.latestAttemptStatus ? ' / 尝试 ' + esc(t.latestAttemptStatus) : ''}` +
          ` · ${esc(t.triggerText || '')}` +
          (canRestore ? `（可选择恢复）</label>` : `（不可自动重发：${esc(t.restoreBlockedReason || '')}）</span>`) +
          `</li>`;
      }).join('') : '<p class="wb-meta">本次记录未取消其他任务。</p>';
      return `<section class="wb-artifact" style="border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:10px">` +
        `<div><strong>终稿消息 #${rec.msgSeq || '-'} · ${esc(rec.actorName || '')}</strong> · ${esc(srcLbl[rec.triggerSource] || rec.triggerSource)} · ${esc(policyLbl[rec.remainingPolicy] || rec.remainingPolicy)}</div>` +
        `<p class="wb-meta">触发时间：${esc(wbWhen(rec.triggeredAt))}</p>` +
        (rec.msgText ? `<div class="wb-text">${esc(rec.msgText)}</div>` : '') +
        `<ul>${rows}</ul></section>`;
    }).join('') : '<p class="wb-meta">本空间暂无终稿锁群或被取消任务的记录。</p>';
    const anyRestorable = records.some((r) => (r.affectedTasks || []).some((t) => t.restorable));
    $('#wb-content').innerHTML =
      `<div class="wb-actions">${wbBtn('跨空间总览', 'board')}${wbBtn('空间成果', 'artifacts', rid)}${wbBtn('刷新清单', 'final-audit', rid)}</div>` +
      `<p class="wb-meta">仅未启动/未送达的终稿误取消任务可由人工勾选恢复；已送达或待核实任务严格禁止自动重发。</p>` +
      html +
      (anyRestorable ? `<div class="wb-actions"><button type="button" id="fdRestoreBtn" class="primary">恢复所选已取消任务</button></div>` : '');
    if ($('#fdRestoreBtn')) {
      $('#fdRestoreBtn').onclick = async () => {
        const ids = [...document.querySelectorAll('.fd-restore-chk:checked')].map((el) => el.value);
        if (!ids.length) return toast('请先勾选要恢复的任务');
        try {
          const res = await wbPost('final-delivery/restore', { roomId: rid, jobIds: ids, unlockRoom: true });
          toast(`已恢复 ${res.restored.length} 条任务` + (res.rejected?.length ? `，跳过 ${res.rejected.length} 条` : ''));
          await refresh();
          await openFinalDeliveryAudit(rid);
        } catch (err) { toast(err.message); }
      };
    }
  } catch (err) {
    $('#wb-content').textContent = err.message;
  }
}
window.openFinalDeliveryAudit = openFinalDeliveryAudit;

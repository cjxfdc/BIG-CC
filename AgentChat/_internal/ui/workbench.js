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
  if (wbState.view === 'detail' && wbState.job?.noNewStepAt) refreshWorkJobProgress();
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

function openInbox() {
  const items = state.inbox || [];
  wbShow('inbox', '待我处理 · ' + items.length, items.map(i =>
    `<section class="wb-inbox"><div><strong>${esc(i.roomName)} · ${esc(i.agentName)}</strong>
      <div class="wb-meta">#${i.triggerSeq}　${esc(i.title)}</div>
      ${i.correctionReason ? '<p>待更正 · ' + esc(i.correctionReason) + '</p>' : ''}
      ${i.question ? '<p>' + esc(i.question) + '</p>' : ''}</div>
      ${wbBtn(i.action, 'detail', i.jobId, i.roomId)}</section>`).join('') || '<p>所有空间都已处理完毕。</p>');
  wbState.inboxSignature = JSON.stringify(items);
}
window.updateInbox = () => {
  const items = state.inbox || [];
  $('#inboxCount').textContent = items.length;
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
    ${wbBtn('协作中心', 'matrix')}${wbBtn('团队与流程模板', 'workflows')}${wbBtn('刷新', 'refresh')}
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
      return `<h3>${label} · ${counts[group]}</h3>` + matches.map((r) => `<button type="button" class="wb-item" data-action="detail" data-key="${esc(r.jobId)}" data-extra="${esc(r.roomId)}">
        <span class="wb-item-top"><strong>${esc(r.roomName)} · ${esc(r.agentName)}</strong><span class="wb-${r.group}">${esc(r.label)}</span></span>
        <span class="wb-meta">${esc(wbModes[r.mode] || r.mode)} · ${esc(wbModel(r))} · #${r.triggerSeq} · ${esc(wbWhen(r.updatedAt))}${r.noNewSteps ? ' · 无新步骤' : r.step ? ' · ' + esc(r.step) : ''}</span>
      </button>`).join('');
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
      <p class="wb-meta">派单 ${esc(job.jobId)}${job.attemptId ? ' · 尝试 ' + esc(job.attemptId) : ''} · ${esc(wbWhen(job.updatedAt))}</p>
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
      ${job.status === 'sent_unknown' && job.subState !== 'awaiting_human_body' ? '<p>请先到客户端核实。若已收到但仍在执行，请等待结果，避免重复派发。</p>' + wbBtn('核实已完成', 'confirm-job') + wbBtn('确认未送达，重新派发', 'retry-job') : ''}
      ${job.attempts.length ? `<details><summary>执行尝试（${job.attempts.length}）</summary><ul>
        ${job.attempts.map((a) => `<li class="wb-meta">${esc(wbAttemptLabels[a.status] || a.status)} · ${esc(wbWhen(a.createdAt))} · ${esc(a.id)}${a.reason ? ' · ' + esc(dispatchReason(a.reason)) : ''}</li>`).join('')}
      </ul></details>` : ''}`;
    if (job.subState === 'awaiting_human_body') $('#wb-body').focus();
  } catch (err) {
    if (wb.open && generation === wbState.revision) $('#wb-content').textContent = err.message;
  }
}

function wbJobStatus(job) {
  return [job.label, wbModes[job.mode] || job.mode, wbModel(job), job.noNewSteps ? '无新步骤' : '']
    .filter(Boolean).join(' · ');
}

async function refreshWorkJobProgress() {
  const current = wbState.job;
  const viewRevision = wbState.revision;
  if (wbState.detailRequest === viewRevision) return;
  wbState.detailRequest = viewRevision;
  try {
    const { items: [job] } = await wbGet('workboard', { room: current.roomId, jobId: current.jobId });
    if (!wb.open || !wbHostVisible || document.hidden || wbState.revision !== viewRevision) return;
    if (JSON.stringify(job.verification)!==JSON.stringify(current.verification)
        || JSON.stringify(job.decisions)!==JSON.stringify(current.decisions)
        || job.status !== current.status || job.attemptId !== current.attemptId || job.subState !== current.subState) {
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

async function openArtifacts(rid = currentRoom) {
  if (!rid) return;
  wbState.artifactRoom = rid;
  wbShow('artifacts', '空间成果与拍板', '正在读取…');
  const generation = wbState.revision;
  try {
    const [{ artifacts, prior=[], candidates=[] }, { messages, collaboration }] = await Promise.all([wbGet('artifacts', { room: rid }),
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
    $('#wb-content').innerHTML = `<div class="wb-actions">${wbBtn('跨空间总览', 'board')}
      ${fromDetail ? wbBtn('返回派单详情', 'detail', fromDetail.jobId, rid) : ''}${wbBtn('刷新成果', 'artifacts', rid)}
      ${artifacts.length ? wbBtn('导出成果及拍板清单', 'export-artifacts') : ''}</div>
      <p class="wb-meta">${esc(room?.name || rid)}${source ? ' · 已选来源 #' + source.seq : ''}</p>
      <div class="wb-actions" id="artFilter">${['全部','正文','文件','拍板'].map((x,i)=>'<button data-filter="'+i+'">'+x+'</button>').join('')}</div>
      <section id="artList">${artifacts.map(wbArtifact).join('') || '<p>尚无交付或登记的成果。</p>'}</section>
      <section id="artPending">${candidates.map((x,i)=>'<p class="wb-meta">待确认文件 · '+esc(x.path)+' · #'+x.seq+' <button data-file="'+i+'">核对并登记</button></p>').join('')}
      ${prior.map((x,i)=>'<p class="wb-meta">历史正文 · #'+x.seq+' '+esc(x.summary)+' <button data-prior="'+i+'">补录历史正文</button></p>').join('')}</section>
      <details id="manualRegister" ${fromDetail||source||!artifacts.length?'open':''}><summary>登记文件 · 仅留存当前版本</summary>
      ${dirs.length ? `<form class="wb-form" id="wb-register">
        <label>映射目录<select id="wb-dir">${dirs.map((d) => `<option value="${esc(d.id)}">${esc(d.label || d.path)}</option>`).join('')}</select></label>
        <label>相对文件路径<input id="wb-file" placeholder="例如：交付/审计意见.docx" required></label>
        <label>依据消息<select id="wb-register-source">${wbOptions(humans.map((m) => ({ id: m.id, name: '#' + m.seq + (m.humanOrigin === 'relay' ? ' 人工代传 · ' : ' ') + m.text.slice(0, 55) })), source?.id, '手动登记（无依据消息）')}${source && !humans.some((m) => m.id === source.id) ? `<option value="${esc(source.id)}" selected>已选消息 #${source.seq}</option>` : ''}</select></label>
        ${fromDetail && fromDetail.result ? '<label><span><input type="checkbox" id="wb-register-job"> 关联详情中的派单及结果</span></label>' : ''}
        <div><button type="submit">登记并留存版本</button></div>
      </form>` : '<p>在空间中添加映射目录后可登记文件。</p>'}
      </details>
      <div id="wb-output"></div>`;
    $('#artFilter').onclick=e=>{
      if(!e.target.dataset.filter)return;
      const i=Number(e.target.dataset.filter);
      $('#artList').innerHTML=artifacts.filter(a=>!i||(i===1?a.dirId==='@delivery':i===2?a.dirId!=='@delivery':a.versions.some(v=>v.decisions.length))).map(wbArtifact).join('')||'<p>暂无此类成果。</p>';
      $('#artPending').hidden=i===3;
      $('#artPending').querySelectorAll('[data-file]').forEach(el=>el.parentElement.hidden=i===1);
      $('#artPending').querySelectorAll('[data-prior]').forEach(el=>el.parentElement.hidden=i===2);
    };
    const form = $('#wb-register');
    let candidate=null;
    $('#artPending').onclick=async e=>{
      const x=candidates[e.target.dataset.file],h=prior[e.target.dataset.prior];
      if(x){
        if(!form)return toast('请先授权映射目录');
        candidate=x;
        $('#manualRegister').open=true;
        $('#wb-file').value=x.path;
        $('#wb-file').focus();
        toast('请核实目录与文件，仅登记当前版本');
      }else if(h){
        try{await wbPost('artifacts/history',{roomId:rid,jobId:h.job});await openArtifacts(rid)}
        catch(err){toast(err.message)}
      }
    };
    const registrationIds = new Map();
    if (form) form.onsubmit = async (event) => {
      event.preventDefault();
      const attached = $('#wb-register-job')?.checked ? fromDetail : null;
      const payload = { roomId: rid, dirId: $('#wb-dir').value, path: $('#wb-file').value.trim(),
        messageId: candidate?.message || attached?.result.id || $('#wb-register-source').value, jobId: candidate?.job || attached?.jobId || '',
        relay: attached?.result.humanOrigin === 'relay' };
      const signature = JSON.stringify(payload);
      if (!registrationIds.has(signature)) registrationIds.set(signature, crypto.randomUUID());
      const submit = form.querySelector('button[type=submit]');
      if (submit.disabled) return;
      submit.disabled = true;
      try {
        await wbPost('artifacts/register', { ...payload, registrationId: registrationIds.get(signature) });
        registrationIds.delete(signature);
        toast('已登记成果版本');
        if (wb.open && wbState.revision === generation) openArtifacts(rid);
      } catch (err) { toast(err.message); }
      finally { submit.disabled = false; }
    };
  } catch (err) {
    if (wb.open && wbState.revision === generation) $('#wb-content').textContent = err.message;
  }
}

function wbArtifact(art) {
  const current = art.currentVersionId || art.versions[0].id;
  const isReviewed = (v) => v.decisions.some((d) => !d.superseded && !d.requiresConfirmation);
  const hasReview = art.versions.some(isReviewed);
  return `<details class="wb-artifact" open><summary>${esc(art.path)} · ${art.versions.length} 个版本</summary>
    ${art.versions.map((v) => `<article>
      <div><strong>${v.id === current ? '最近登记版本' : '历史版本'}</strong> · ${isReviewed(v) ? '已拍板' : v.id === current && hasReview ? '当前版本待复审' : '待拍板'}</div>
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
    ${art.versions.length > 1 && /\.(docx|txt|md)$/i.test(art.path) ? `<div class="wb-actions">
      <select aria-label="选择对照版本" data-compare="${esc(art.id)}">${art.versions.filter((v) => v.id !== current).map((v) => `<option value="${esc(v.id)}">${esc(wbWhen(v.at))} · ${esc(v.sha256.slice(0, 8))}</option>`).join('')}</select>
      ${wbBtn(art.path.toLowerCase().endsWith('.docx')?'与最近版本比较 Word 段落及表格':'与最近版本比较', 'compare', current, art.id)}</div>` : ''}
  </details>`;
}

function wbDecisionLabel(decision) {
  if (decision.requiresConfirmation) return '历史记录 · 代传依据待人工确认';
  return decision.superseded ? '已替代' : '拍板记录';
}

function wbDecide(version, artifact) {
  const rid = wbState.artifactRoom;
  const art = wbState.artifacts.find((a) => a.id === artifact);
  const candidates = wbState.humans.filter((m) => m.humanOrigin === 'authored')
    .map((m) => ({ id: m.id, name: '#' + m.seq + ' ' + m.text.slice(0, 85) }));
  const source = wbSource && wbSource.room === rid && wbSource.human ? wbSource : null;
  if (source && !candidates.some((c) => c.id === source.id)) candidates.unshift({ id: source.id, name: '已选择 #'+ source.seq });
  const active = art.versions.flatMap((v) => v.decisions).filter((d) => !d.superseded)
    .map((d) => ({ id: d.id, name: wbWhen(d.at) + ' · ' + d.text.slice(0, 50) }));
  const working = art.versions.find(v=>v.id===version).working;
  wbShow('decision', '记录人工拍板', `<form class="wb-form" id="wb-decision-form">
    <p>${esc(art.path)} · ${esc(art.versions.find((v) => v.id === version).sha256.slice(0, 12))}…</p>
    <p>${esc(working.label)}</p>
    ${['changed','unreadable'].includes(working.state)?'<label><span><input type="checkbox" id="snapshot-only" required> 我已人工核对，仅确认上述留存版本</span></label>':''}
    <label>本人确认原话<select id="wb-decision-source" required>${wbOptions(candidates, source?.id, '选择你独立发送的确认意见')}</select></label>
    <p class="wb-meta">人工代传保留为依据。请关联你在本空间独立发送的确认意见。</p>
    <label>拍板说明（选填，留空采用原文）<textarea id="wb-decision-text"></textarea></label>
    <label>要替代的旧决定<select id="wb-decision-prior">${wbOptions(active, '', '新增独立决定')}</select></label>
    <div class="wb-actions"><button type="submit">保存拍板</button>${wbBtn('返回成果', 'artifacts', rid)}</div></form>`);
  $('#wb-decision-form').onsubmit = async (event) => {
    event.preventDefault();
    try {
      await wbPost('artifacts/decide', { roomId: rid, versionId: version, messageId: $('#wb-decision-source').value,
        acknowledgment: working, supersedes: $('#wb-decision-prior').value, text: $('#wb-decision-text').value });
      toast('已按来源和版本记录拍板');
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
    if (action === 'matrix') openMatrix();
    if (action === 'workflows') await openWorkflows();
    if (action === 'workflow-use') editWorkflow(key);
    if (action === 'workflow-save') await saveWorkflow();
    if (action === 'workflow-create') await createWorkflow(key);
    if (action === 'review-action') await reviewAction(key);
    if (action === 'inbox') openInbox();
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
    if (action === 'refresh' || action === 'more') await loadWorkboard(action === 'more');
    if (action === 'detail') await openWorkJob(extra, key);
    if (action === 'artifacts') await openArtifacts(key);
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
  const history=window.workbenchHistory;
  const count=Math.max(0,(state.lastSeq||0)-(follow.seen||0));
  wbHistoryButton.hidden=!(history || follow.held);
  wbHistoryButton.textContent='↓ 滚动到最新'+(count?' · '+count+' 条新消息':'');
  const badge=$('#roomResults');
  badge.textContent='成果 '+(roomOf()?.statusInfo?.artifacts||0);
  $('#onceOptions').textContent=taskOptions.has(currentRoom)?'本次已设置':'本次设置';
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
function selectSettings(scope,job=null){
  const rid=job?.roomId||currentRoom;
  const current=scope==='once'?taskOptions.get(rid):job?.preferences||state.runOptions?.[scope];
  const member=state.members.find(a=>a.id===scope||a.id===job?.agentId);
  const mode=member?.listenMode||job?.mode;
  const cfg=state.bridgeCfgs?.[member?.id]||{};
  const supports=mode!=='headless_cli'||/codex|\{effort\}/i.test(cfg.cmd||member?.clientType||'');
  const title=scope==='once'?'本次派单':scope==='room'?'空间默认':job?'未领取任务':member?.name;
  wbShow('settings',title+' · 模型与材料', '<form class="wb-form" id="runForm">'+
    '<p class="wb-meta">任务优先于成员，其次使用空间默认。留空继承。领取后锁定。</p>'+
    '<label>模型名称<input name="model" maxlength="80" placeholder="沿用接入设置，支持手填"></label>'+
    '<label>思考强度<select name="effort"><option value="">继承</option><option value="default">客户端默认</option>'+
    (supports?'<option value="low">低</option><option value="medium">中</option><option value="high">高</option>':'')+'</select></label>'+
    '<p class="wb-meta">'+(mode==='window_push'?'外部客户端设置，仅提供建议。':mode==='long_poll'?'按客户端能力领取，未回报则未核实。':'A 通过 Codex 参数或明确配置的 {model}、{effort} 占位符传递。参数不兼容将停止。')+
    ' 账号及模型窗口未知，以下是本次材料预算，非累计费用上限。</p>'+
    '<label>上下文范围<select id="presetRange"><option value="">继承或自定义</option><option value="8000">精简 · 8 千字</option><option value="32000">标准 · 3.2 万字</option><option value="96000">深入 · 9.6 万字</option></select></label>'+
    '<label>输入与输出合计字数<input type="number" min="1024" max="500000" name="context" placeholder="默认 32000，预留最多 4096 字输出"></label>'+
    '<label>输出要求<select name="output"><option value="">继承</option><option value="short">群内简答</option><option value="full">完整交付</option><option value="summary">摘要附全文</option></select></label>'+
    '<p class="wb-meta">置顶的人类消息作为固定要求。独立核对仅使用指定版本。'+(scope==='once'?'仅用于下一条群聊派单。':'')+'</p>'+
    '<div class="wb-actions"><button type="submit">保存设置</button><button type="button" id="clearOptions">清空设置</button>'+
    (scope==='once'?'<button type="button" id="spaceOptions">空间默认</button>':'')+'</div></form>');
  const f=$('#runForm');
  for(const [k,v] of Object.entries(current||{}))if(f.elements[k])f.elements[k].value=v;
  $('#presetRange').onchange=e=>f.elements.context.value=e.target.value;
  $('#clearOptions').onclick=()=>f.reset();
  if($('#spaceOptions'))$('#spaceOptions').onclick=()=>selectSettings('room');
  f.onsubmit=async e=>{
    e.preventDefault();
    const preferences=Object.fromEntries([...new FormData(f)].filter(([,v])=>v));
    try{
      if(scope==='once'){
        if(Object.keys(preferences).length)taskOptions.set(rid,preferences);
        else taskOptions.delete(rid);
      }else await wbPost('run-options',{roomId:rid,scope,preferences});
      wb.close(); await refresh();toast('设置已保存');
    }catch(err){toast(err.message)}
  };
}
function runInfo(job){
  const p=job.preferences||{},r=job.report||{};
  const setting=[p.model||'沿用成员模型',p.effort||'默认',p.context||32000,
    ({full:'完整交付',summary:'摘要附全文',short:'简答'})[p.output]||'完整交付'].join(' · ');
  return '<section class="runSummary"><strong>'+esc(job.routing||r.failure||'任务记录')+'</strong>'+
   (job.status==='pending'?' <button id="editRun" onclick="selectSettings(wbState.job.jobId,wbState.job)">本单设置</button>':'')+
   '<details><summary>模型回执与本次材料</summary><p>用户选择　'+esc(setting)+'</p><p>已传参数　'+esc(r.sent||(job.mode==='window_push'?'外部客户端设置':'未核实'))+
   '</p><p>客户端上报　'+esc([r.reportedModel||'模型未知',r.reportedEffort||'强度未核实',r.window||'窗口未知',r.capabilities||''].join(' · '))+
   '</p><p>实际模型　'+esc(job.modelSource==='runtime'?job.model:'未核实')+'</p><p>输入　'+esc([r.inputChars&&r.inputChars+' 字',r.materials||'客户端未回报',r.omitted,r.failure].filter(Boolean).join(' · '))+
   '</p><p>触发 #'+esc(job.triggerSeq)+' · 后继 '+esc(job.followups?.join('、')||'无')+'</p></details></section>';
}

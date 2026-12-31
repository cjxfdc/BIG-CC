/* The live panel never replaces an open draft or a human decision form. */
const matrixFilters = {all:'全部', running:'运行中', mine:'待我处理', error:'异常',
  waiting:'等待前置', done:'已完成', quiet:'长时间无进展'};
let matrixFilter = 'all';
function openMatrix() {
  wbShow('matrix', '多群协作中心 · Matrix', `<div class="wb-tools">
    <select id="matrix-room" aria-label="筛选空间">${wbOptions(state.rooms || [], '', '全部空间')}</select>
    ${wbBtn('团队与流程模板', 'workflows')}${wbBtn('任务总览','board')}${wbBtn('待我处理','inbox')}
    <button type="button" id="matrix-handoff-btn">项目交接简报</button>
    <button type="button" id="matrix-switches-btn">功能开关</button></div>
    <div id="matrix-extra" class="wb-meta" hidden style="margin:6px 0;padding:8px 10px;border:1px solid var(--line);border-radius:8px"></div>
    <div class="wb-tools" id="matrix-filters"></div>
    <div class="wb-meta" id="matrix-quota" hidden></div>
    <div class="wb-meta" id="matrix-time">正在读取…</div>
    <div id="matrix-pages" hidden><div class="wb-tools">
      <button type="button" data-page="back">上一页</button><span class="wb-meta" id="matrix-page"></span>
      <button type="button" data-page="next">下一页</button></div></div><div id="matrix-list"></div>`);
  const generation = wbState.revision;
  let last=null, tick=null, request=0, offset=0;
  const size=60;
  const local = s=>s&&(!s.counts||(!s.room && !s.offset && s.tag==='all' && !s.more));
  const active = () => wb.open && generation === wbState.revision;
  function render(snapshot) {
    last = snapshot;
    const room = $('#matrix-room').value;
    const rows = snapshot.items.filter(i => !room || i.roomId === room);
    const matches = (i, filter) => filter === 'all' || i.tags.includes(filter);
    const count = key=>local(snapshot)?rows.filter(i=>matches(i,key)).length:snapshot.counts[key];
    const filters = Object.entries(matrixFilters).map(([key,name]) =>
      `<button type="button" aria-pressed="${key===matrixFilter}" data-filter="${key}">${name} ${count(key)}</button>`).join('');
    if($('#matrix-filters')._value!==filters){
      $('#matrix-filters')._value=filters;
      $('#matrix-filters').innerHTML=filters;
    }
    const total=count(matrixFilter);
    const pages=$('#matrix-pages');
    pages.hidden=total<=size;
    pages.querySelector('[data-page="back"]').disabled=!offset;
    pages.querySelector('[data-page="next"]').disabled=offset+size>=total;
    $('#matrix-page').textContent=`第 ${Math.floor(offset/size)+1} / ${Math.max(1,Math.ceil(total/size))} 页`;
    $('#matrix-time').textContent = '更新于 ' + wbWhen(snapshot.asOf) + ' · 3 分钟未见新步骤计入长时间无进展';
    const visible = rows.filter(i => matches(i, matrixFilter));
    const priority = i => ['mine','error','quiet','running','waiting','done'].findIndex(k => i.tags.includes(k));
    visible.sort((a,b) => priority(a)-priority(b));
    const html = visible.map(i => {
      const wait = i.tags.includes('waiting');
      const tone = i.tags.some(k => ['mine','error','quiet'].includes(k)) ? 'attention'
                 : i.tags.includes('done') ? 'recent' : 'ongoing';
      const action = !i.jobId ? wbBtn('进入空间','enter',i.roomId) :
        wbBtn(wait ? '查看前置' : i.tags.includes('mine') ? '去处理' : '任务详情', 'detail',i.jobId,i.roomId);
      return `<section class="mx-row"><div><strong>${esc(i.roomName)} · ${esc(i.agentName)}</strong>
        <span class="wb-meta">${esc(wbModes[i.mode] || i.mode)}</span>
        <div>${esc(i.title)}</div>
        <span class="wb-${tone}">${esc(i.label)}${i.tags.includes('quiet') ? ' · 长时间无进展' : ''}</span>
        ${i.reason ? ' · ' + esc(dispatchReason(i.reason) || i.reason) : ''}
        ${i.progress ? '<div class="wb-meta">' + esc(i.progress) + '</div>' : ''}</div>${action}</section>`;
    }).join('') || '<p>此筛选下暂无任务。</p>';
    if ($('#matrix-list')._html !== html) {
      $('#matrix-list').innerHTML = html;
      $('#matrix-list')._html = html;
    }
  }
  function schedule(){
    clearTimeout(tick);
    if(active())tick=setTimeout(()=>poll(false),2000);
  }
  function switchView(start=0){
    ++request;
    offset=start;
    if(local(last)){
      render(last);
      schedule();
    }else poll(true);
  }
  async function refreshQuotaBar(rid) {
    const qEl = $('#matrix-quota');
    if (!qEl) return;
    if (!rid) { qEl.hidden = true; qEl.textContent = ''; return; }
    try {
      const q = await wbGet('remediation/quota', { room: rid });
      if (!active() || $('#matrix-room').value !== rid) return;
      const pool = q.roomBudgetPool || {};
      const poolStr = pool.maxDispatches ? `空间池 ${pool.usedDispatches}/${pool.maxDispatches}` : '空间池不限';
      const costStr = q.usage?.costDisplay || '未知';
      const tokens = q.usage?.reportedUsage;
      const receipt = tokens ? ` · 客户端回报 ${tokens.total} Token（覆盖 ${tokens.calls}/${q.usage.reportedCalls} 次）` : '';
      qEl.textContent = `分项额度 · 流程派单 ${q.workflowDispatches}（尝试 ${q.attemptCount}，重试不虚增派单） · 整改轮次 ${q.remediationRounds} · 人工追问 ${q.humanFollowups} · ${poolStr}${receipt} · 真实费用：${costStr}`;
      qEl.hidden = false;
    } catch { qEl.hidden = true; }
  }
  $('#matrix-room').onchange=()=>{ switchView(); refreshQuotaBar($('#matrix-room').value); };
  $('#matrix-filters').onclick=event=>{
    if(!event.target.dataset.filter)return;
    matrixFilter=event.target.dataset.filter;
    switchView();
  };
  $('#matrix-pages').onclick=e=>{
    const dir=e.target.dataset.page;
    if(!dir||e.target.disabled)return;
    switchView(Math.max(0,offset+(dir==='back'?-size:size)));
  };
  if ($('#matrix-handoff-btn')) {
    $('#matrix-handoff-btn').onclick = async () => {
      const box = $('#matrix-extra');
      const rid = $('#matrix-room').value || currentRoom;
      if (!rid) { toast('请先选择要生成交接简报的空间'); return; }
      box.hidden = false;
      box.textContent = '正在生成项目交接简报…';
      try {
        const res = await wbGet('project/handoff', { room: rid });
        if (!active()) return;
        const b = res.briefing || res;
        const decs = (b.confirmedDecisions || b.decisions || []).length;
        const artObj = b.artifacts || {};
        const accN = Array.isArray(artObj) ? artObj.length : (artObj.accepted || []).length;
        const pendN = Array.isArray(artObj) ? 0 : (artObj.needsVerification || []).length;
        const openIss = (b.openIssues || []).length;
        const q = b.remainingQuota?.budgetPool || b.quota || {};
        box.innerHTML = `<strong>项目交接简报 · ${esc(b.roomName || rid)}</strong>` +
          `<div>已确认决定：${decs} 项 ｜ 已验收成果：${accN} 份 ｜ 待核实成果：${pendN} 份 ｜ 未结整改问题：${openIss} 项 ｜ 剩余派单额度：${q.remainingDispatches ?? '不限'}</div>` +
          `<div class="wb-meta">接手人仅获得当前获准范围；所有条目均可定位原消息与留存版本。</div>`;
      } catch (err) {
        if (active()) box.textContent = '读取交接简报失败：' + err.message;
      }
    };
  }
  if ($('#matrix-switches-btn')) {
    const renderSwitches = async () => {
      const box = $('#matrix-extra');
      box.hidden = false;
      box.textContent = '正在读取功能开关…';
      try {
        const res = await wbGet('resilience/switches', {});
        if (!active()) return;
        const sw = res.switches || {};
        box.innerHTML = `<strong>五大功能应急开关（停用后保留历史只读记录）</strong>` +
          Object.entries(sw).map(([k, v]) =>
            `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin:4px 0">` +
              `<span><strong>${esc(v.label || k)}</strong> · ${v.enabled ? '已启用' : '已停用'}（${esc(v.fallbackBehavior || '')}）</span>` +
              `<button type="button" data-sw-key="${esc(k)}" data-sw-next="${v.enabled ? '0' : '1'}">${v.enabled ? '停用' : '启用'}</button>` +
            `</div>`
          ).join('');
        box.onclick = async (e) => {
          const btn = e.target.closest('button[data-sw-key]');
          if (!btn) return;
          try {
            await wbPost('resilience/switches', { featureKey: btn.dataset.swKey, enabled: btn.dataset.swNext === '1' });
            toast('功能开关已更新');
            await renderSwitches();
          } catch (err) { toast(err.message); }
        };
      } catch (err) {
        if (active()) box.textContent = '读取开关失败：' + err.message;
      }
    };
    $('#matrix-switches-btn').onclick = renderSwitches;
  }
  async function poll(changed) {
    if (!active())return;
    clearTimeout(tick);
    if(!wbHostVisible||document.hidden){schedule();return;}
    const serial=++request;
    const room=$('#matrix-room').value;
    const query={room,filter:matrixFilter,offset,pageSize:size};
    if(changed){
      $('#matrix-list').replaceChildren();
      $('#matrix-list')._html=null;
      $('#matrix-pages').hidden=true;
      $('#matrix-time').textContent='正在读取…';
    }
    try {
      const data=await wbGet('matrix',query);
      if(!active()||serial!==request)return;
      if(offset && !data.items.length){
        switchView(0);return;
      }
      render(data);
      if(changed)$('#wb-content').scrollTop=0;
    } catch (err) {
      if(active()&&serial===request)$('#matrix-time').textContent='更新失败，正在重试 · '+err.message;
    } finally {
      if(active()&&serial===request)schedule();
    }
  }
  poll(false);
}

function addReviewFields(element, task, members) {
  const details = document.createElement('details');
  details.open = !!task.auditorId || !!task.gates || !!task.gateWarning;
  details.className = 'mx-settings';
  details.innerHTML = `<summary>独立审计与拍板节点</summary>
    <label>独立审计成员<select name="auditorId">${wbOptions(members, task.auditorId, '不启用审计')}</select></label>
    <div class="grid2"><label>最大整改轮次<input type="number" min="1" max="10" name="maxRounds" value="${esc(task.maxRounds || 2)}"></label>
    <label>派单总预算<input type="number" min="1" max="50" name="budget" value="${esc(task.budget || 6)}"></label></div>
    <p class="wb-meta">每次执行、整改、审计各计一单。审计对象为交付正文留存版本。通过后由你验收，才会放行后继。</p>
    ${task.gateWarning ? '<p class="wb-attention" role="status">' + esc(task.gateWarning) + '</p>' : ''}
    <label>完成时提请拍板，每行一个问题<textarea name="gates" placeholder="口径｜严格｜宽松&#10;仅指定后继时在行首写 @任务编号 和空格">${esc(task.gates || '')}</textarea></label>`;
  element.append(details);
}

function renderReview(job) {
  const f = job.review;
  if (!f) return '';
  const canAct = ['accept','paused'].includes(f.state);
  const verdicts = {pass:'通过',return:'退回',human:'转人工',unclear:'不明确'};
  return `<section class="wb-decision" id="review-panel"><h3>独立审计 · ${reviewStates[f.state]}</h3>
    <div>执行 · ${esc(f.executorName)}　审计 · ${esc(f.auditorName)}</div>
    <div>整改 ${f.round} / ${f.maxRounds} 轮 · 已派 ${f.spent} / ${f.budget} 单　${esc(f.reason)}</div>
    <div class="wb-actions">${wbBtn('原任务','detail',f.root,job.roomId)}
    ${f.current !== job.jobId ? wbBtn('当前任务','detail',f.current,job.roomId) : ''}
    ${f.acceptance ? wbBtn('验收决定','answer-source',f.acceptance,f.acceptedSeq) : ''}</div>
    ${f.history.map(h => `<article class="mx-history">
      <div class="wb-actions">${wbBtn((h.kind==='execution' ? '首次交付' : h.kind==='revision' ? '整改重交' : '审计 ' + verdicts[h.verdict]) +
        ' #' + h.seq,'answer-source',h.messageId,h.seq)}${wbBtn('任务详情','detail',h.jobId,job.roomId)}
        <span class="wb-meta">${esc(h.version)}</span></div>
      ${(h.pendingLocations||[]).map(key=>'<div>待人工定位 · '+esc(key)+'</div>').join('')}
      ${(h.manuallyClosed||[]).map(key=>'<div>人工定位并关闭 · '+esc(key)+'</div>').join('')}
      ${(h.closed || []).map(key => '<div>已关闭 · '+esc(key+' '+h.checklist[key])+'</div>').join('')}
      ${Object.entries(h.remaining || {}).map(([key,v]) => '<div>待整改 · '+esc(key+' '+v)+'</div>').join('')}
      </article>`).join('')}
    ${(f.annotations||[]).map(p=>`<p class="wb-text">${esc(p.id+' · '+p.location+' · '+p.comment+'\n'+p.quote+' → '+(p.after||'待重交'))}</p>
      ${p.file&&f.state==='accept'?`<label>为文件批注选择关联新版<select data-file-id="${esc(p.id)}"><option value="">请选择</option>
      ${(f.checks||[]).filter(c=>p.eligibleVersions?.includes(c.versionId)&&c.state==='same').map(c=>'<option value="'+esc(c.versionId)+'">'+esc(c.name+' · '+c.versionId)+'</option>').join('')}</select></label>`:''}
      ${p.drift&&f.state==='accept'?`<label>原位置需人工复核，核对新版后填编号（如 L3、P2、T1R2C2）<input data-anchor="${esc(p.id)}" placeholder="例如 L3"></label>`:''}`).join('')}
    ${canAct ? `<div class="wb-form">
      <p class="wb-meta">本次只验收交付正文。另行登记的文件须单独确认。</p>
      ${(f.checks||f.fileChecks||[]).map(c=>'<div>'+esc(c.name+' · '+c.label)+'</div>').join('')}
      ${f.state==='accept' ? wbBtn('确认验收并归档','review-action','accept') : ''}
      <details><summary>人工干预与额度</summary>
        <div class="grid2"><label>最大整改轮次<input id="mx-rounds" type="number" min="1" max="10" value="${f.maxRounds}"></label>
        <label>派单预算<input id="mx-budget" type="number" min="1" max="50" value="${f.budget}"></label></div>
        <textarea id="mx-note" maxlength="1000" placeholder="退回时填写具体整改问题"></textarea>
        <div class="wb-actions">${wbBtn('带问题退回','review-action','return')}
        ${f.state==='paused' ? wbBtn('确认额度，继续流程','review-action','resume') : ''}
        ${wbBtn('终止流程','review-action','stop')}</div>
      </details><div role="alert" id="mx-warning"></div></div>` : ''}</section>`;
}

async function reviewAction(decision) {
  const f = wbState.job.review;
  if (decision === 'stop' && !confirm('终止后将不再放行后继任务，确认终止？')) return;
  if (decision==='accept' && f.checks?.some(c=>c.state!=='same') && !confirm('另行登记文件已变更或无法读取。只验收留存的交付正文？')) return;
  const files=Object.fromEntries([...wb.querySelectorAll('[data-file-id]')].map(el=>[el.dataset.fileId,el.value]));
  const payload = {decision, files, checks:f.checks, locations:Object.fromEntries([...wb.querySelectorAll("[data-anchor]")].map(el=>[el.dataset.anchor,el.value])),version:f.version, jobId:f.current, revision:f.revision,
    budget:$('#mx-budget').value, maxRounds:$('#mx-rounds').value, note:$('#mx-note').value};
  const rev = wbState.revision;
  try {
    await collaborationPost('review', f.room, payload);
    await refresh();
    if (wb.open && rev===wbState.revision) await openWorkJob(f.room, f.root);
  } catch (e) {
    if (wb.open && rev===wbState.revision) $('#mx-warning').textContent=e.message;
  }
}

async function openWorkflows() {
  const room = currentRoom;
  wbShow('workflows', '团队与工作流程模板', '正在读取…');
  const rev = wbState.revision;
  const {templates,batches} = await wbGet('workflows', {room:room || ''});
  if (!wb.open || rev!==wbState.revision) return;
  wbState.templates = templates;
  wbState.templateRoom = room;
  $('#wb-content').innerHTML = `<div class="wb-actions">${wbBtn('协作中心','matrix')}</div>
    <p>保留岗位、接入偏好、任务 Prompt、依赖、审计规则和预设拍板节点。临时提问不复用。新空间需重新核对接入与授权。</p>
    ${templates.map(t => `<div class="mx-row"><div><strong>${esc(t.name)}</strong>
      <span class="wb-meta">${t.tier === 'recommended' && t.sourceStatus === 'verified' ? ' · 推荐模板（来源已验）' : (t.downgraded ? ' · 已降级草稿（' + esc(t.downgradeReason || '来源失效') + '）' : ' · 草稿')}</span>
      <div>${t.team.map(m=>esc(m.name)+' · '+esc(wbModes[m.listenMode] || '待接入')).join('　')}</div>
      ${t.legacyGatesDisabled ? '<p class="wb-attention">旧模板未区分临时问题和预设节点。已停用旧节点，请在新草稿中重新填写。</p>' :
        [...new Set(t.tasks.map(step => step.gateWarning).filter(Boolean))].map(w => '<p class="wb-attention">' + esc(w) + '</p>').join('')}
      <span class="wb-meta">${t.tasks.length} 项任务 · ${t.tasks.filter(x=>x.auditor!==undefined).length} 项独立审计</span>
      </div>${wbBtn('套用到新空间','workflow-use',t.id)}</div>`).join('') || '<p>还没有模板。先确认并完成一批分工，再从该空间保存。</p>'}
    ${batches.length ? `<h3>从当前空间保存 · ${esc(roomOf()?.name || '')}</h3><div class="wb-form">
      <select aria-label="选择已完成批次" id="mx-batch">${batches.map((b,i) => {
        const tasks = (state.collaboration?.assignments || []).filter(a=>a.batchId===b);
        return `<option value="${esc(b)}">${i===0?'最近分工':'历史分工'} · ${esc(tasks.map(t=>t.itemId).join('、') || b)}</option>`;
      }).join('')}</select>
      <input id="mx-name" maxlength="80" placeholder="团队与工作流程模板名">
      <span class="wb-meta">请确认岗位 Prompt、交付要求与拍板问题中未写入敏感资料。</span>
      ${wbBtn('保存已完成分工','workflow-save')}</div>` : ''}
    <div role="alert" id="mx-warning"></div>`;
}

async function saveWorkflow() {
  const rev = wbState.revision;
  try {
    await collaborationPost('save-template', wbState.templateRoom, {batchId:$('#mx-batch').value, name:$('#mx-name').value});
    if (wb.open && rev===wbState.revision) await openWorkflows();
  } catch(e) {
    if (wb.open && rev===wbState.revision) $('#mx-warning').textContent=e.message;
  }
}

function editWorkflow(key) {
  const t = wbState.templates.find(x=>x.id===key);
  wbShow('useWorkflow','新建空间 · '+t.name,`<div class="wb-form">
    <label>新空间名称<input id="mx-project" maxlength="80"></label>
    <label>本次任务目标与材料<textarea id="mx-material" maxlength="4000"></textarea></label>
    <strong>核对团队与接入</strong>
    <div class="wb-meta">新身份需要重新连接客户端，窗口与执行权限不会沿用。B 只复制交付，C 模型以实际回报为准。</div>
    ${t.team.map((m,i)=>`<fieldset class="mx-member"><legend>岗位 ${i+1}${i===t.lead?' · 牵头':''}</legend>
      <div class="grid2"><label>成员<input name="name" value="${esc(m.name)}"></label>
        <label>职责<input name="role" value="${esc(m.role)}"></label></div>
      <div class="grid2"><label>接入<select name="listenMode">${wbOptions(Object.entries(wbModes).map(([id,name])=>({id,name})),m.listenMode,'请选择')}</select></label>
        <label>客户端<input name="clientType" value="${esc(m.clientType)}"></label>
        <label>模型偏好<input name="model" value="${esc(m.model)}"></label>
        <label>窗口交付<select name="pushHandoff"><option value="text">人工代传</option>
          <option value="terminal" ${m.pushHandoff==='terminal'?'selected':''}>外部回传</option></select></label>
      </div></fieldset>`).join('')}
    <p>下一步会建立新空间并生成可编辑草稿。确认派发前不会启动任务。</p>
    <div class="wb-actions">${wbBtn('返回','workflows')}${wbBtn('生成分工草稿','workflow-create',key)}</div>
    <div id="mx-warning" role="alert"></div></div>`);
}

async function createWorkflow(templateId) {
  const name = $('#mx-project').value.trim(), material = $('#mx-material').value.trim();
  const members = [...wb.querySelectorAll('.mx-member')].map(row =>
    Object.fromEntries([...row.querySelectorAll('[name]')].map(el=>[el.name,el.value.trim()])));
  const warning = $('#mx-warning');
  if (!name || !material || members.some(m=>!m.name || !m.listenMode) ||
      new Set(members.map(m=>m.name.toLowerCase())).size!==members.length) {
    warning.textContent='请填写空间名、材料、不同的成员名称与接入方式。';
    return;
  }
  const rev = wbState.revision;
  try {
    const {room} = await wbPost('rooms',{name});
    const ids = [];
    for (const m of members) {
      if (m.listenMode !== 'window_push') delete m.pushHandoff;
      const result = await wbPost('invite',{roomId:room.id,...m});
      ids.push(result.agentId);
    }
    await collaborationPost('apply-template',room.id,{templateId,material,members:ids});
    if (!wb.open || rev!==wbState.revision) return;
    wb.close();
    await switchRoom(room.id);
    if (currentRoom===room.id) openCollaborationEditor();
  } catch(e) {
    warning.textContent=e.message;
  }
}

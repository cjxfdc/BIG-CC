/* Retained input, point annotations and incremental dispatch. */
function versionOptions(artifacts) {
  return artifacts.flatMap(a=>a.versions.map(v=>`<option value="${esc(v.id)}">${esc(a.path+' · '+v.sha256.slice(0,10)+' · '+wbWhen(v.at))}</option>`)).join('');
}

async function initVerification(editor, spec) {
  $('#verifyEditor').open = !!spec;
  $('#verifyFields').value = spec?.fields.join('、') || '';
  $('#verifyInput').innerHTML = '<option value="">不启用独立核对</option>';
  if (spec) $('#verifyInput').add(new Option(spec.versionId, spec.versionId, true, true));
  renderCheckTasks(spec?.tasks || []);
  try {
    const {artifacts} = await wbGet('artifacts',{room:editor.roomId});
    if (collaborationEditor !== editor) return;
    const select = $('#verifyInput');
    const chosen = select.value;
    select.innerHTML = '<option value="">不启用独立核对</option>'+versionOptions(artifacts);
    select.value = chosen;
    if (chosen && !select.value) select.add(new Option('需重新核对 '+chosen,chosen,true,true));
  } catch(err) { toast(err.message); }
}

function renderCheckTasks(ids) {
  const chosen = ids || [...document.querySelectorAll('#verifyTasks input:checked')].map(el=>el.value);
  $('#verifyTasks').innerHTML = [...$('#collaborationTasks').children].map(row=>{
    const id = row.querySelector('[name=id]').value.trim();
    const agent = row.querySelector('[name=agentId]').selectedOptions[0]?.textContent;
    return `<label><input type="checkbox" value="${esc(id)}" ${chosen.includes(id)?'checked':''}> ${esc(id+' · '+agent)}</label>`;
  }).join('');
}

function verificationDraft() {
  const versionId = $('#verifyInput').value;
  const fields = $('#verifyFields').value.split(/[,，、]/).map(f=>f.trim()).filter(Boolean);
  const tasks = [...document.querySelectorAll('#verifyTasks input:checked')].map(el=>el.value);
  if (!versionId && !fields.length && !tasks.length) return {};
  if (!versionId || !fields.length || tasks.length<2) throw Error('请选共同版本、核对字段和至少两项任务。停用时请清空三项。');
  return {verification:{versionId,fields,tasks}};
}

function renderVerification(job) {
  const v = job.verification;
  if (!v) return '';
  if (v.kind === 'check') {
    const answers = Object.entries(v.answers || {});
    const matrixMap = Object.fromEntries((v.matrix || []).map((m) => [m.field, m]));
    const dr = v.disputeRound || null;
    return `<section class="quote-box"><h3>独立核对 · ${v.state==='sealed'?'等待交齐':v.state==='terminated_incomplete'?'未交齐已终止':v.disputes.length?'需人工判断':'数值和引文相符'}</h3>
      <p>共同版本 ${esc(v.versionId)} · 分别提交，外部上下文未核实${v.excerptPack?.packHash ? ' · 摘录摘要 ' + esc(v.excerptPack.packHash.slice(0, 10)) : ''}</p>
      ${v.submitted?esc('已收到 '+v.submitted.length+' / '+v.tasks.length+' 份，交齐后可见'+(v.awaitingCount?'（待交 '+v.awaitingCount+' 份）':'')):''}
      ${dr ? `<div class="wb-meta">有限讨论（第 ${dr.round}/${dr.maxRounds} 轮 · ${esc(dr.state)}）：${esc(dr.endedReason || ('争议字段：' + (dr.fields || []).join('、')))}</div>` : ''}
      ${v.fields.map(f=>{
        const mf = matrixMap[f];
        const statusLbl = mf ? `${mf.statusLabel}${mf.requiresSupplement ? ' · 须补证' : ''}` : (v.disputes.some(d=>d.field===f)?'分歧或缺证':'核对项');
        return `<h4>${esc(f)} · ${esc(statusLbl)}</h4>
        ${mf?.reason ? `<div class="wb-meta">${esc(mf.reason)}</div>` : ''}
        ${answers.map(([id,a])=>{
          const r=a.fields[f];
          return `<div class="quote-row"><strong>${esc(id+' · '+a.name+' · '+(a.model?'实际上报 '+a.model:a.mode==='window_push'?'外部选择模型':a.preference?'偏好 '+a.preference:'未上报模型'))}</strong>
            <div>${esc([r.value+r.unit,r.basis,r.location,r.quote].filter(Boolean).join(' · ')||'普通文字，见原文')}
            <div class="wb-meta">${r.supported?'原文包含该数值和单位，口径仍需核对':'缺少可核对的原文或未按字段填写'}</div></div></div>`;
        }).join('')}`;
      }).join('')}
      ${answers.map(([id,a])=>`<details><summary>${esc(id+' · '+a.name)} 原文</summary><div class="wb-text">${esc(a.text)}</div></details>`).join('')}
      ${(v.supplements||[]).map(s=>`<p class="wb-text">${esc(s.text)}</p>`).join('')}
      ${v.supplementPending?'<p>等待补证及逐项复审</p>':''}
      <div class="wb-actions">${v.state!=='sealed'?wbBtn('退回补证或重做','quote-supplement',v.versionId):''}
      ${v.state==='disputed' && (!dr || dr.state!=='active') ? wbBtn('发起一轮分歧讨论','quote-dispute-start',job.batchId) : ''}
      ${dr && dr.state==='active' ? wbBtn('提前结束讨论交人裁决','quote-dispute-stop',job.batchId) : ''}
      ${(job.decisions||[]).filter(d=>!d.answer).map(d=>wbBtn('手填决定 · '+d.question,'quote-manual',d.id)).join('')}</div></section>`;
  }
  return `<section class="quote-box"><h3>局部重做 · ${esc(v.item)}</h3>
    <p>本轮 ${esc(v.batchId)} · 原轮 ${esc(v.parent)}</p>
    <p>输入 ${esc(v.versionId)} · 计划额度 ${v.budget} 单</p>
    ${v.notes.map(n=>`<p class="wb-text">${esc(n.id+' · '+n.location+' · '+n.comment+'\n原文 '+n.quote)}</p>`).join('')}
    ${v.reviews.map(r=>`<p class="wb-text">${esc(r.id+' 已核实 · '+r.location+' · '+r.before+' → '+r.after+' · '+r.version)}</p>`).join('')}
    ${v.state==='review'?wbBtn('逐项复审补证','quote-recheck'):v.state==='paused'?esc(v.reason)+wbBtn('重新核对额度','quote-resume'):v.acceptance?'已人工复核':''}</section>`;
}

function renderComparison(diff, first, second) {
  const out = $('#wb-output');
  const changes = diff.changes || [];
  const unverified = diff.unverifiedItems || [];
  const filterTabs = [
    ['all', '全部 (' + changes.length + ')'],
    ['amount', '金额'],
    ['date', '日期'],
    ['name', '名称'],
    ['formula', '公式'],
    ['unverified', '未核范围 (' + unverified.length + ')'],
  ];
  const renderRows = (cat) => {
    if (cat === 'unverified') {
      if (!unverified.length) return '<p class="wb-meta">本次提取未发现额外未核范围项（仍请注意上方覆盖说明）。</p>';
      return unverified.map((u) => `<article class="wb-unverified-item"><strong>${esc(u.location || '未核范围')}</strong><div class="wb-meta">${esc(u.reason || '')}</div></article>`).join('');
    }
    const list = cat === 'all' ? changes : changes.filter((c) => (c.categories || []).includes(cat));
    if (!list.length) return '<p class="wb-meta">该筛选条件下无差异项。</p>';
    return list.map((c) => `<article><strong>${esc(c.location)}</strong>
      ${c.beforeLocation && c.afterLocation && c.beforeLocation !== c.afterLocation ? `<div class="wb-meta">对照：${esc(c.beforeLocation)} ｜ 目标：${esc(c.afterLocation)}</div>` : ''}
      ${c.numbers ? `<div class="wb-text">${esc(c.numbers)}</div>` : ''}
      ${c.note ? `<div class="wb-meta">${esc(c.note)}</div>` : ''}
      <div class="quote-diff">
      <del>−${esc(c.before ?? '〔无〕')}${c.beforeFormula ? ' [=' + esc(c.beforeFormula) + ']' : ''}</del>
      <ins>+${esc(c.after ?? '〔无〕')}${c.afterFormula ? ' [=' + esc(c.afterFormula) + ']' : ''}</ins></div>
      <div class="wb-actions">
        ${c.after !== null ? wbBtn('定位并批注目标版', 'quote-point', second, c.key) : ''}
        ${c.before !== null ? wbBtn('定位并批注对照版', 'quote-point', first, c.key) : ''}
      </div></article>`).join('');
  };
  out.innerHTML = `<section class="quote-box"><h3>${esc(diff.summary)}</h3><p>${esc(diff.coverage)}</p>
    ${diff.downgradeGuidance ? `<p class="wb-meta">降级指引：${esc(diff.downgradeGuidance)}</p>` : ''}
    <div class="wb-actions">${wbBtn('打开对照留存版', 'open-file', first, 'snapshot')}${wbBtn('打开目标留存版', 'open-file', second, 'snapshot')}</div>
    <div class="wb-actions" id="diff-filter-bar">${filterTabs.map(([k, lbl], i) => `<button type="button" data-diff-filter="${esc(k)}" class="${i === 0 ? 'on' : ''}">${esc(lbl)}</button>`).join('')}</div>
    <div id="diff-filter-body">${renderRows('all')}</div></section>`;
  const bar = $('#diff-filter-bar');
  if (bar) {
    bar.onclick = (e) => {
      const btn = e.target.closest('button[data-diff-filter]');
      if (!btn) return;
      bar.querySelectorAll('button').forEach((b) => b.classList.toggle('on', b === btn));
      $('#diff-filter-body').innerHTML = renderRows(btn.dataset.diffFilter);
    };
  }
  out.scrollIntoView();
}

function evidenceOptions(items) {
  return Object.entries(items).map(([k,[label,s]])=>`<option value="${esc(k)}">${esc(k+' · '+label+' · '+s.slice(0,60))}</option>`).join('');
}

async function annotateVersion(version, initial='', preferred='') {
  const room = wbState.artifactRoom;
  const rev = wbState.revision;
  const {items,warnings,working} = await wbGet('artifacts/content',{room,versionId:version});
  if (!wb.open || rev!==wbState.revision) return;
  const assignments = wbState.assignments.filter(a=>a.jobId);
  const out = $('#wb-output');
  out.innerHTML=`<div class="quote-box wb-form"><h3>定点批注与局部重做</h3>
    <div class="wb-meta">${esc(version+' · '+working.label+' '+warnings.join('。'))}</div>
    <label>原文位置<select id="quote-key">${evidenceOptions(items)}</select></label>
    <div id="quote-text" class="wb-text"></div>
    <textarea id="quote-comment" placeholder="填写问题和补证要求，可连续添加多处" maxlength="600"></textarea>
    <div>${wbBtn('添加批注','quote-add')}</div><div id="quote-notes"></div>
    <label>退回原任务<select id="quote-root">${assignments.map((a,i)=>`<option value="${i}">${esc(a.itemId+' · '+a.deliverable+' · '+a.batchId)}</option>`).join('')}</select></label>
    <label>本轮派单额度<input type="number" min="1" max="100" id="quote-budget" value="2"></label>
    <div class="wb-actions">${wbBtn('预览受影响任务','quote-impact')}${wbBtn('送回原审计清单','quote-audit')}</div>
    <div id="quote-plan"></div><div id="quote-alert" role="alert"></div></div>`;
  const ctx = wbState.quote = {version,room,items,assignments,notes:[]};
  if (initial) $('#quote-key').value=initial;
  if (preferred) $('#quote-root').value=String(assignments.findIndex(a=>a.batchId===preferred && a.itemId===wbState.job?.itemId));
  $('#quote-key').onchange=()=>{ $('#quote-text').textContent=items[$('#quote-key').value]?.[1]||''; };
  $('#quote-key').onchange();
  $('#quote-root').onchange=$('#quote-budget').oninput=()=>{ctx.generation=(ctx.generation||0)+1;ctx.preview=null; $('#quote-plan').replaceChildren();};
  out.scrollIntoView();
}

function showQuoteNotes(ctx) {
  $('#quote-notes').innerHTML=ctx.notes.map((n,i)=>`<div class="quote-row"><div>${esc('P'+(i+1)+' · '+n.key+' · '+n.comment)}</div>${wbBtn('移除','quote-remove',i)}</div>`).join('');
  $('#quote-root').onchange();
}

async function quotePlan(ctx,selected) {
  const a = ctx.assignments[$('#quote-root').value];
  if (!a) throw Error('请先选择已派发的原任务');
  const args = {batchId:a.batchId,root:a.itemId,versionId:ctx.version,notes:ctx.notes,budget:$('#quote-budget').value,selected};
  const generation=ctx.generation=(ctx.generation||0)+1;
  const preview=await collaborationPost('impact',ctx.room,args);
  if (ctx.generation!==generation) return;
  if (ctx!==wbState.quote || !$('#quote-plan')) return;
  ctx.preview={...args,token:preview.token};
  $('#quote-plan').innerHTML=`<h3>预计新增 ${preview.count} 单 · 额度 ${preview.budget} 单</h3>
    <p>仅追踪已登记依赖及版本。请核对未勾选任务是否可用旧结果。确认前不会派单。</p>
    ${preview.items.map(t=>`<label class="quote-row"><span><input type="checkbox" value="${esc(t.id)}" ${t.selected?'checked':''} ${t.id===a.itemId?'disabled':''}> ${esc(t.id+' · '+t.agent)}</span>
      <span>${esc(t.reason+' · '+t.state+(t.audit?' · 含独立审计':'')+' · 小时剩余 '+(t.remaining??'不限')+' · 空间 token 剩余 '+(t.tokens??'不限')+' '+t.blocked)}</span></label>`).join('')}
    ${preview.blocked.length?`<p role="alert">${esc(preview.blocked.join('。'))}</p>`:wbBtn('确认本轮重做','quote-confirm')}`;
  $('#quote-plan').onchange=async()=>{
    const ids=[...$('#quote-plan').querySelectorAll(':checked')].map(el=>el.value);
    ctx.preview=null;
    try {await quotePlan(ctx,ids);} catch(e){toast(e.message);}
  };
}

async function recheckPanel(job) {
  const v=job.verification;
  const room=job.roomId;
  const {artifacts}=await wbGet('artifacts',{room});
  const eligible=artifacts.map(a=>({...a,versions:a.versions.filter(x=>v.eligibleVersions.includes(x.id))}));
  if (wbState.job!==job || !wb.open) return;
  wbShow('recheck','逐项复审补证',`<div class="wb-form"><div class="wb-text">${esc(v.text)}</div>
    <label>核对新版<select id="quote-new">${versionOptions(eligible)}</select></label>
    <p>仅可选本轮交付正文，或关联本轮整改且晚于批注基准的同一文件新版。请人工核对位置。</p><div id="quote-evidence"></div></div>`);
  const select=$('#quote-new');
  if (v.eligibleVersions.includes(v.delivery)) select.value=v.delivery;
  if (!select.value) {
    $('#quote-evidence').textContent='暂无可复审的新版，请登记并关联本轮整改后重新打开。';
    return;
  }
  const show=async()=>{
    const versionId=select.value;
    const target=$('#quote-evidence');
    target.replaceChildren();
    const {items,working,warnings}=await wbGet('artifacts/content',{room,versionId});
    if (!target.isConnected || versionId!==select.value) return;
    wbState.proof={items,versionId,working};
    const options=evidenceOptions(items);
    target.innerHTML=`<p>${esc(working.label+' '+warnings.join('。'))}</p>
      ${v.notes.map(n=>`<section class="quote-box"><p class="wb-text">${esc(n.id+' · '+n.location+' · '+n.comment+'\n原文 '+n.quote)}</p>
        <select aria-label="${esc(n.id)} 新位置">${options}</select><div class="wb-text"></div>
        <label><span><input type="checkbox"> 我已人工核对新位置、修改结果与证据</span></label></section>`).join('')}
      ${wbBtn('确认复审并放行','quote-approve')}${wbBtn('返回派单','detail',job.jobId,room)}`;
    target.querySelectorAll('section').forEach((box,i)=>{
      const picker=box.querySelector('select');
      picker.value=v.notes[i].key;
      picker.onchange=()=>{
        box.querySelector('input').checked=false;
        box.querySelector('div').textContent=items[picker.value]?.[1]??'位置已变化，请重新定位';
      };
      picker.onchange();
    });
  };
  select.onchange=()=>show().catch(e=>toast(e.message));
  await show();
}

async function quoteAction(action,key,extra) {
  const job=wbState.job, ctx=wbState.quote;
  if (action==='quote-point') return annotateVersion(key,extra);
  if (action==='quote-supplement') {
    await openArtifacts(job.roomId);
    if (wbState.view==='artifacts') await annotateVersion(key,'',job.batchId);
    return;
  }
  if (action==='quote-add') {
    const id=$('#quote-key').value, comment=$('#quote-comment').value.trim();
    if (!ctx.items[id] || !comment) throw Error('请选择原文并填写批注');
    ctx.notes.push({key:id,quote:ctx.items[id][1],comment});
    $('#quote-comment').value='';
    return showQuoteNotes(ctx);
  }
  if (action==='quote-remove') {
    ctx.notes.splice(Number(key),1);
    return showQuoteNotes(ctx);
  }
  if (action==='quote-impact') return quotePlan(ctx);
  if (action==='quote-confirm') {
    if (!ctx.preview) throw Error('请重新预览');
    if ($('#quote-comment').value.trim()) throw Error('有未添加的批注，请先添加或清空');
    const result=await collaborationPost('redo',ctx.room,ctx.preview);
    await refresh();
    if (result.jobIds.length) await openWorkJob(ctx.room,result.jobIds[0]);
    else await openMatrix();
    return;
  }
  if (action==='quote-audit') {
    const a=ctx.assignments[$('#quote-root').value];
    if (!a || !ctx.notes.length) throw Error('请选择原任务并添加批注');
    const {items:[task]}=await wbGet('workboard',{room:ctx.room,jobId:a.jobId});
    const f=task.review;
    if (!f) throw Error('该任务未启用独立审计，请选择预览局部重做。');
    if (!confirm('将 '+ctx.notes.length+' 条批注发回原执行成员整改，并消耗原审计派单额度？')) return;
    await collaborationPost('review',ctx.room,{jobId:f.current,revision:f.revision,version:f.version,decision:'return',
      notes:ctx.notes,annotationVersion:ctx.version,note:'定点批注整改'});
    return openWorkJob(ctx.room,f.root);
  }
  if (action==='quote-recheck') return recheckPanel(job);
  if (action==='quote-manual') {
    const choice=prompt('填写本次口径、金额和依据，将作为人工决定回写群聊');
    if (!choice?.trim()) return;
    await collaborationPost('decide',job.roomId,{jobId:job.jobId,decisionId:key,choice,manual:true});
  }
  if (action==='quote-dispute-start') {
    await wbPost('adjudication/dispute-start', { roomId: job.roomId, batchId: key || job.batchId, maxRounds: 1 });
    toast('已发起限轮分歧讨论（默认 1 轮，仅发送争议字段）');
  }
  if (action==='quote-dispute-stop') {
    await wbPost('adjudication/dispute-stop', { roomId: job.roomId, batchId: key || job.batchId, reason: '人工提前结束分歧讨论，转由负责人裁决' });
    toast('已结束分歧讨论，请直接裁决');
  }
  if (action==='quote-resume') await collaborationPost('resume-redo',job.roomId,{batchId:job.batchId});
  if (action==='quote-approve') {
    const {items,versionId,working}=wbState.proof;
    const reviews=[...$('#quote-evidence').querySelectorAll('section')].map((box,i)=>{
      const id=job.verification.notes[i].id, key=box.querySelector('select').value;
      return {id,key,quote:items[key]?.[1],confirmed:box.querySelector('input').checked,relocated:true};
    });
    await collaborationPost('recheck',job.roomId,{batchId:job.batchId,delivery:job.verification.delivery,
      reviews,versionId,acknowledgment:working});
  }
  await refresh();
  if (wb.open) await openWorkJob(job.roomId,job.jobId);
}

/* 桌面工作台。所有查询由用户打开面板触发，切换空间后丢弃旧响应。 */
const ProjectReview = (() => {
  const count = value => Number(value || 0).toLocaleString('zh-CN');
  const tokens = usage => usage ? count(usage.total) : '未回报';
  const text = value => esc(value || '');
  const status = {open:'整改中', submitted_for_review:'待复核', returned:'已退回',
                  confirmed:'已确认解决', closed:'已确认解决', waived:'已豁免'};
  const panel = (name, title) => {
    wbShow(name, title, '<p class="wb-meta" role="status">正在核对记录…</p>');
    const generation = wbState.revision;
    const live = () => wb.open && wbState.revision === generation;
    return {
      live,
      paint(html) {
        if (live()) $('#wb-content').innerHTML = `<div class="pr-view">${html}</div>`;
      },
      error(e) {
        if (live()) $('#wb-content').textContent = e.message;
      }
    };
  };
  const jump = (room, link) => wbBtn('查看原文', 'view-feedback', room, link);
  const issueButton = (room, id) => wbBtn('查看整改', 'pr-issue', room, id);
  function list(title, rows, render) {
    return rows.length ? `<section class="pr-section"><h4>${title} · ${rows.length}</h4>
      ${rows.map(r => `<div class="pr-row">${render(r)}</div>`).join('')}</section>` : '';
  }

  async function inbox(room='') {
    const view = panel('project-inbox', room ? '本项目待办' : '全部项目待办');
    try {
      const data = await wbGet('project/inbox', room ? {room} : {});
      view.paint(`<nav class="wb-actions">${wbBtn('返回提醒', 'inbox')}
          ${room ? wbBtn('全部项目', 'pr-inbox') : ''}
          ${!room && currentRoom ? wbBtn('当前项目', 'pr-inbox', currentRoom) : ''}
          ${wbBtn('刷新待办', 'pr-inbox', room)}</nav>
        ${data.projects.map(p => {
          const rid = p.roomId;
          return `<section class="pr-card" data-pr-room="${esc(rid)}">
            <header><div><h3>${esc(p.roomName)}</h3>
              <div class="wb-meta">${text(p.blockerReasons.join(' · ') || '当前没有待办')}</div></div>
            <div class="wb-actions">${room ? '' : wbBtn('只看本项目','pr-inbox',rid)}
              ${wbBtn('项目用量','pr-usage',rid)}${wbBtn('成果与交付','artifacts',rid)}</div></header>
            ${list('巡检与逾期',p.inspectionAlerts || [],msg=>`<div>${text(msg)}</div>${wbBtn('查看材料','artifacts',rid)}`)}
            ${list('任务异常',p.jobAnomalies,j=>`<div><b>${text(j.agentName)} · #${j.triggerSeq}</b>
               <div>${text(j.summary)}</div></div>${wbBtn('查执行记录','detail',j.jobId,rid)}`)}
            ${list('待拍板',p.pendingDecisions,d=>`<div>${text(d.question)}</div>
               ${d.jobId ? wbBtn('查看任务','detail',d.jobId,rid) : wbBtn('进入空间','enter',rid)}`)}
            ${list('材料有变化',p.evidenceChanges,item=>`<div><b>${text(item.field)}</b> · ${text(item.targetFile)}
               · ${text(item.targetLocation || item.targetLocationKey)}
               <div class="wb-meta">${text(item.reasons.join('，'))}</div></div>${jump(rid,item.linkId)}`)}
            ${list('手机意见',p.mobileFeedback,f=>`<div><b>${text(f.field)} · #${f.feedbackSeq}</b>
               · ${f.unread?'未读':'已阅'} · ${text(f.remediationLabel)}<p>${text(f.note)}</p></div>
               <div class="wb-actions">${jump(rid,f.linkId)}
               ${f.linkedIssueId ? issueButton(rid,f.linkedIssueId) : wbBtn('转入整改','pr-convert',rid,String(f.feedbackSeq))}</div>`)}
            ${list('整改复核',p.remediationIssues,i=>`<div><b>${text(i.issueNo)} · ${text(i.statusLabel)}</b>
               · ${text(i.ownerName)}<p>${text(i.requirement)}</p></div>${issueButton(rid,i.issueId)}`)}
          </section>`;
        }).join('') || '<p class="wb-meta">当前没有待办项目。</p>'}`);
    } catch(e) { view.error(e); }
  }

  async function convert(room, seq) {
    const view = panel('feedback-triage', '处理手机意见');
    try {
      const {projects:[p]} = await wbGet('project/inbox',{room});
      const f = p.mobileFeedback.find(x=>x.feedbackSeq===Number(seq));
      if (!f) throw Error('这条意见已处理，请刷新后核对。');
      if (!view.live()) return;
      if (f.linkedIssueId) return issue(room,f.linkedIssueId);
      const choices=p.remediationIssues.filter(x=>['open','returned'].includes(x.status));
      view.paint(`<nav class="wb-actions">${wbBtn('项目待办','pr-inbox',room)}${jump(room,f.linkId)}</nav>
        <section class="pr-card"><h3>${text(f.field)} · 手机意见 #${seq}</h3><p>${text(f.note)}</p>
        <form class="wb-form" id="pr-convert-form">
          <label>处理方式<select name="issueId"><option value="">新建整改项</option>
          ${choices.map(i=>`<option value="${text(i.issueId)}">关联 ${text(i.issueNo)} · ${text(i.requirement.slice(0,60))}</option>`).join('')}</select></label>
          <label>整改要求，可补充准确的科目、口径和目标值
            <textarea name="requirement" maxlength="1000" placeholder="留空沿用原意见"></textarea></label>
          <div class="wb-meta">关联后仍保留独立意见，每处原文都要核对。不会改变已阅状态。</div>
          <div role="alert"></div><div class="wb-actions"><button class="primary" type="submit">确认转入</button></div>
        </form></section>`);
      const form=$('#pr-convert-form');
      form.onsubmit=async e=>{
        e.preventDefault();
        const btn=e.submitter || form.querySelector('button');
        if (btn.disabled || !view.live()) return;
        btn.disabled=true;
        try {
          const result=await wbPost('project/feedback-to-issue',{roomId:room,feedbackSeq:Number(seq),...Object.fromEntries(new FormData(form))});
          if (view.live()) await issue(room,result.issue.id);
        } catch(err) {
          if (view.live()) { form.querySelector('[role=alert]').textContent=err.message; btn.disabled=false; }
        }
      };
    } catch(e) { view.error(e); }
  }

  async function issue(room,id) {
    const view=panel('remediation-review','整改复核');
    try {
      const [{issues},{artifacts}]=await Promise.all([wbGet('remediation/issues',{room}),wbGet('artifacts',{room})]);
      if (!view.live()) return;
      const i=issues.find(x=>x.id===id);
      if (!i) throw Error('找不到本空间的这条整改记录。');
      const doc=artifacts.find(a=>a.versions.some(v=>v.id===i.versionId));
      const ev=i.closeEvidence||{}, pending=i.status==='submitted_for_review';
      const terminal=['confirmed','closed','waived'].includes(i.status);
      const version=pending ? ev.versionId : doc?.currentVersionId;
      const current=doc?.versions.find(v=>v.id===version);
      const actions=pending ? [['confirm','确认解决'],['return','退回修改']] : [['submit_fix','提交当前稿复核']];
      const linked=i.history.filter(h=>h.feedbackSeq);
      view.paint(`<nav class="wb-actions">${wbBtn('项目待办','pr-inbox',room)}${wbBtn('登记新版','artifacts',room)}
        ${wbBtn('刷新记录','pr-issue',room,id)}</nav>
        <section class="pr-card" data-pr-status="${text(i.status)}">
          <h3>${text(i.issueNo)} · ${text(status[i.status])}</h3><p>${text(i.requirement)}</p>
          <p class="wb-meta">${text(doc?.path)} · ${text(i.locationKey)}</p>
          <p>原文　${text(i.quote)}</p>
          ${linked.map(h=>`<p class="wb-meta">手机意见 #${Number(h.feedbackSeq)}　${text(h.note)}</p>`).join('')}
          ${ev.returnReason ? `<p class="pr-warning">退回原因　${text(ev.returnReason)}</p>` : ''}
          ${ev.verifiedQuote ? `<p>送审原文　${text(ev.verifiedQuote)}</p>` : ''}
          ${terminal ? `<p>处理结论　${text(ev.reason || ev.note || ev.explanation || status[i.status])}</p>` :
            `<p class="wb-meta">${pending?'送审稿':'当前留存稿'}　${text(current?.id||'未登记')} · ${text(current?.sha256?.slice(0,12))}</p>
            <form id="pr-issue-form" class="wb-form">
              <label>核对说明或原因<textarea name="note" maxlength="500" placeholder="退回和豁免须写明原因"></textarea></label>
              <div class="wb-actions">${actions.map(([action,title])=>`<button type="submit" value="${action}"
                ${action!=='return' && !current?'disabled':''}>${title}</button>`).join('')}
                <button type="submit" value="waive">记录豁免</button></div><div role="alert"></div>
            </form>`}
          <details><summary>处理历史 · ${i.history.length}</summary>
          ${i.history.map(h=>`<p class="wb-meta">${wbWhen(h.at)}　${text(({created:'登记问题',migrated:'迁移位置',feedback_attached:'关联意见',from_mobile_feedback:'手机意见转入',submit_fix:'提交复核',returned:'退回',confirmed:'确认解决',waived:'豁免',closed:'关闭',recheck_required:'旧记录待复查'})[h.action]||h.action)}
            ${text(h.reason||h.note)}</p>`).join('')}</details>
        </section>`);
      if (terminal) return;
      const form=$('#pr-issue-form');
      form.onsubmit=async e=>{
        e.preventDefault();
        if (!view.live() || !e.submitter || e.submitter.disabled) return;
        const action=e.submitter.value, note=form.elements.note.value.trim(), alert=form.querySelector('[role=alert]');
        if (['waive','return'].includes(action) && !note) {alert.textContent='请写明原因。';return;}
        if (['waive','confirm'].includes(action) && !confirm(action==='waive'?'记录人工豁免并保留原因？':'已核对新版原文与全部关联意见，确认解决？')) return;
        const enabled=[...form.querySelectorAll('button:not(:disabled)')];
        enabled.forEach(b=>b.disabled=true);
        try {
          await wbPost('project/remediation-review',{roomId:room,issueId:id,action,note,expectedUpdatedAt:i.updatedAt,versionId:version||''});
          if (view.live()) await issue(room,id);
        } catch(err) {
          if (view.live()) {alert.textContent=err.message; enabled.forEach(b=>b.disabled=false);}
        }
      };
    } catch(e) { view.error(e); }
  }


  async function usage(room) {
    const view=panel('project-usage','项目用量');
    try {
      const d=await wbGet('project/usage',{room});
      const groups={direct:'首条指令',followup:'后续联动',manual:'人工另起'};
      view.paint(`<nav class="wb-actions">${wbBtn('项目待办','pr-inbox',room)}${wbBtn('刷新用量','pr-usage',room)}</nav>
        <section class="pr-card"><h3>${text(d.roomName)}</h3>
          <div class="pr-grid">
          <section><span>已回报词元</span><strong>${tokens(d.reportedUsage)}</strong></section>
          <section><span>调用回报</span><strong>${text(d.reportedRatio)}</strong></section>
          <section><span>未启动任务</span><strong>${count(d.notStartedJobs)}</strong></section>
          </div>
          <p>重试已计入合计　${d.retryUsage ? tokens(d.retryUsage) + ' 词元' : '暂无已回报用量'}　
            缓存读取　${d.cacheBreakdown.cacheRead==null?'未回报':count(d.cacheBreakdown.cacheRead)}</p>
          <p class="wb-meta">${text(d.pricingNote)} 下方按本空间首条人工指令、后续联动与其他人工指令归类。</p>
          ${Object.entries(groups).map(([k,title])=>{
            const g=d.breakdown[k];
            return `<details><summary>${title} · ${g.jobCount} 单 · ${g.calls?tokens(g.reportedUsage):'暂无调用'}</summary>
              ${g.items.map(j=>`<div class="pr-row"><div><b>#${j.triggerSeq} · ${text(j.agentName)}</b>　${text(j.triggerPreview)}
              ${j.rawCalls.map(c=>`<p class="wb-meta">${c.isRetry?'重试':'首次'} · ${text(c.status)} · ${tokens(c.usage)}</p>`).join('')}
              </div>${wbBtn('查看任务','detail',j.jobId,room)}</div>`).join('') || '<p>暂无任务</p>'}</details>`;
          }).join('')}</section>`);
    } catch(e) { view.error(e); }
  }

  async function diagnosis(job, box) {
    if (!box) return;
    try {
      const {items:[item]}=await wbGet('jobs/recovery-diagnosis',{room:job.roomId,jobId:job.jobId});
      if (!box.isConnected || !item || item.attemptId!==job.attemptId) return;
      box.innerHTML=`<p>${text(item.summary)}</p>
        <div class="wb-meta">${item.started?'有启动记录':'未见启动记录'} · 已登记 ${item.wroteFileCount} 份文件 ·
          ${item.receiptComplete?'回执完整':'回执未齐'} </div>
        ${item.wroteFiles.map(f=>`<p>${text(f.path)} · ${text(f.sha256.slice(0,12))}</p>`).join('')}
        ${item.wroteFileCount ? wbBtn('核对留存文件','artifacts',job.roomId) : ''}`;
      if (item.wroteFileCount) {
        for (const btn of $('#wb-content').querySelectorAll('[data-ac-click="retryProviderJob"],[data-action="retry-job"],[data-action="memory-review"]')) btn.hidden=true;
      }
    } catch(e) { if (box.isConnected) box.textContent='无法读取核查记录，请刷新后核对。'; }
  }

  function compare() {
    const rid=currentRoom;
    const draft=()=>[$('#input').value.trim(),_formatAttachLines(pendingAttachments.chat.slice())].filter(Boolean).join('\n');
    const task=draft(), prefs=taskOptions.get(rid), evidence=evidenceByRoom.get(rid);
    if (!rid || !task) { toast('请先在输入框写下任务，再比较用量。'); $('#input').focus(); return; }
    const ref=replyToMsg?.id||'';
    const view=panel('plan-preview','派单前比较');
    const selected=new Set([...(prefs?.selectedSeqs||[]),...(evidence?.refs||[]).map(r=>r.seq)]);
    view.paint(`<p class="wb-meta">仅在本机估算，不会调用模型、创建任务或改变收件人。</p>
      <form class="wb-form" id="pr-plan">
        <div class="pr-grid">
          <label>历史范围<select name="historyMode"><option value="full">全部历史</option><option value="compact">精简旧回复</option></select></label>
          <label>输入词元上限<input name="budget" type="number" min="0" step="1" placeholder="可选"></label>
          <label>每千输入词元单价（元）<input name="price" type="number" min="0" step="any" placeholder="未知时留空"></label>
        </div>
        <div class="wb-actions"><button type="submit">重新估算</button>
          <button type="button" id="pr-apply" disabled>仅本次使用此历史范围</button>
          ${wbBtn('项目用量','pr-usage',rid)}</div>
      </form><div id="pr-result" role="status"></div>`);
    const form=$('#pr-plan'), el=form.elements, result=$('#pr-result'), apply=$('#pr-apply');
    el.historyMode.value=(prefs?.historyMode==='focus'||evidence?.compact) ? 'compact' : 'full';
    let generation=0, computed='';
    const unchanged=()=>view.live() && currentRoom===rid && task===draft() && taskOptions.get(rid)===prefs &&
       evidenceByRoom.get(rid)===evidence && (replyToMsg?.id||'')===ref;
    async function estimate() {
      const request=++generation;
      apply.disabled=true;
      result.textContent='正在核对历史范围…';
      if (!unchanged()) { result.textContent='任务已改变，请重新打开比较。'; return; }
      const historyMode=el.historyMode.value;
      try {
        const d=await wbPost('dispatch/compare-plans',{roomId:rid,text:task,historyMode,
          selectedSeqs:[...selected],context:prefs?.context||32000,replyTo:ref,
          budgetLimitTokens:el.budget.value===''?null:Number(el.budget.value),
          unitPricePer1kTokens:el.price.value||null});
        if (!view.live() || generation!==request) return;
        const first=d.plans[0], omitted=first.omittedRange;
        result.innerHTML=`${d.warnings.map(w=>`<p class="pr-warning">${text(w)}</p>`).join('')}
          <div class="pr-grid">${d.plans.map(p=>`<section data-plan="${text(p.plan)}">
            <span>${text(p.name)} · ${p.memberCount} 人</span><strong>${count(p.totalEstimatedInputTokens)}</strong>
            <div class="wb-meta">预计输入词元${p.estimatedCost==null?'': ' · ¥'+text(p.estimatedCost)}</div>
            ${historyMode==='compact' ? `<p class="pr-savings">较全部历史${p.estimatedInputSaved<0?'多':'少'}约 ${count(Math.abs(p.estimatedInputSaved))} 词元</p>` : ''}
            <p>${text(p.members.map(m=>m.name).join('、'))}</p>
            ${p.missingMemberCount?`<p class="pr-warning">还差 ${p.missingMemberCount} 人</p>`:''}
            ${p.withinBudget?'':'<p class="pr-warning">超出本次预估上限</p>'}</section>`).join('')}</div>
          ${d.excludedMembers.map(m=>`<p class="pr-warning">${text(m.name)} · ${text(m.reason)}，未计入可用成员。</p>`).join('')}
          <p>${text(omitted.note)}</p>
          ${omitted.omittedSeqs.length?`<p class="wb-meta">取样内省略的回复（最多列 50 条）　${omitted.omittedSeqs.map(n=>'#'+Number(n)).join('、')}</p>`:''}
          <details><summary>已登记材料 · 最近 ${first.materials.length} 份</summary>
            ${first.materials.map(m=>`<p>${text(m.file)} · ${text(m.versionId.slice(-10))}</p>`).join('')||'<p>暂无材料</p>'}</details>
          <p class="wb-meta">${text(d.estimateScope)}</p>`;
        computed=historyMode;
        apply.disabled=false;
      } catch(e) { if (view.live() && generation===request) result.textContent=e.message; }
    }
    form.onsubmit=e=>{e.preventDefault();estimate();};
    form.oninput=()=>{++generation;apply.disabled=true;result.textContent='条件已变化，请重新估算。';};
    el.historyMode.onchange=estimate;
    apply.onclick=async()=>{
      if (!unchanged() || computed!==el.historyMode.value || apply.disabled) return toast('输入或设置已变化，请重新估算。');
      const compact=computed==='compact';
      taskOptions.set(rid,{...prefs,historyMode:compact?'focus':'all'});
      if (evidence) changeEvidence(rid,{...evidence,compact});
      wb.close();
      toast(compact?'仅本次精简旧回复，尚未发送':'本次使用全部历史，仍受输入预算约束');
      $('#input').focus();
      await refresh();
    };
    estimate();
  }
  $('#pr-compare').addEventListener('click', compare);
  return {inbox,convert,issue,usage,diagnosis};
})();


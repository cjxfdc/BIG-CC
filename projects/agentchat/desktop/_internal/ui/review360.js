/* Desktop-only local project review. Discard late responses on navigation. */
async function openReview360(editor,room,tab,live,seed={}) {
  const root=document.createElement('section');
  root.className='r360 wb-form';
  editor.replaceChildren(root);
  const active=()=>live() && root.isConnected;
  const $=s=>root.querySelector(s), all=s=>[...root.querySelectorAll(s)];
  const value=n=>$('[name="'+n+'"]')?.value.trim() || '';
  const num=n=>Number(value(n));
  const fmt=t=>t?new Date(t).toLocaleString('zh-CN',{hour12:false}):'—';
  const local=t=>new Date(t-new Date(t).getTimezoneOffset()*60000).toISOString().slice(0,16);
  const btn=(op,title,i='',primary=false)=>`<button type="button" data-rv="${op}" data-i="${i}" class="${primary?'rv-primary':''}">${esc(title)}</button>`;
  const option=(v,title,on)=>`<option value="${esc(v)}" ${on?'selected':''}>${esc(title)}</option>`;
  const open=(view,s)=>openReview360(editor,room,view,live,s);
  const post=(action,data={})=>wbPost('project/review360',{roomId:room,action,...data});
  const status=(s)=>`<span class="rv-status" data-state="${esc(s)}">${esc(s)}</span>`;
  const tabs={table:'材料核对表',word:'Word 修订',monitor:'定期巡检',cases:'回归案例'};
  const summary=(label,html,opened=false)=>`<details ${opened?'open':''}><summary>${esc(label)}</summary>${html}</details>`;
  const field=(name,title,placeholder='',type='text',v='')=>`<label>${esc(title)}<input type="${type}" name="${name}" value="${esc(v)}" placeholder="${esc(placeholder)}"></label>`;
  const warn=e=>{if(active()){$('.rv-error').textContent=e.message;$('.rv-error').scrollIntoView({block:'nearest'});}};
  root.innerHTML=`<nav class="wb-actions ev-tabs">${Object.entries(tabs).map(([k,v])=>`<button type="button" data-rv="tab" data-i="${k}" aria-pressed="${tab===k}">${v}</button>`).join('')}
    ${btn('reload','刷新视图')}<button data-review="cancel" type="button">收起</button></nav>
    <div class="rv-error ev-error" role="alert"></div><div class="rv-main">正在读取本项目…</div>`;
  const main=$('.rv-main');
  let data,row,proposal,check,example,serial=0;
  const modes={apply:'采纳副本',comments:'批注副本',list:'修改清单'};
  const states=['未覆盖','缺失','冲突','待确认','已核实'];
  const rerender=()=>open(tab);
  function showTable() {
    const cfg=data.config;
    const config=`<div class="rv-stack">
      <label>核查字段，每行一个<textarea name="fields" rows="4">${esc(cfg.fields.join('\n'))}</textarea></label>
      <div class="wb-meta">勾选要对照的材料。助手报告请填写署名，原始材料留空。变更范围会暂停原巡检。</div>
      ${data.files.map((f,i)=>`<div class="ev-pair"><label class="rv-check"><input type="checkbox" data-file="${i}" ${f.artifactId in cfg.files?'checked':''}>${esc(f.file)} · #${f.revision}</label>
        <input aria-label="报告署名 ${i+1}" data-author="${i}" placeholder="原始材料" value="${esc(cfg.files[f.artifactId]||'')}"></div>`).join('')}
      <div>${btn('configure','保存核对范围','',true)}</div></div>`;
    const unique=data.rows.filter(r=>r.reports.some(g=>g.kind==='独有发现')).length;
    const columns=data.rows[0]?.cells || [];
    main.innerHTML=`${summary('核对范围 · '+columns.length+' 份材料 / '+cfg.fields.length+' 个字段',config,!data.configured)}
      <div class="wb-actions ev-tabs">${['全部',...states,'独有发现'].map(s=>`<button type="button" data-rv="filter" data-i="${s}" aria-pressed="${s==='全部'}">${s} ${s==='全部'?data.rows.length:s==='独有发现'?unique:data.counts[s]||0}</button>`).join('')}</div>
      <div class="wb-meta">按字段原文查找。点击单元格核对出处。报告按相同表述分组，独有发现需人工判断。</div>
      <div class="rv-grid"><table><thead><tr><th>核查项</th>${columns.map(c=>`<th>${esc(c.author || c.file)}<small>${c.author?esc(c.file)+' · ':''}版本 #${c.revision}</small></th>`).join('')}<th>结论</th></tr></thead>
      <tbody>${data.rows.map((r,i)=>`<tr data-row="${i}"><th>${btn('row',r.field,i)}${r.changed?'<small>内容变化</small>':r.retained?'<small>原位置未变</small>':''}</th>
        ${r.cells.map((c,j)=>`<td>${btn('row',c.problem?'未覆盖':!c.hits.length?'已查未见':c.hits.length>1?c.hits.length+' 处原文':c.hits[0].value?c.hits[0].value+' '+c.hits[0].unit:c.hits[0].quote.slice(0,38),i+'-'+j)}
          <small>${esc(c.hits[0]?.key||'')} ${esc(c.hits[0]?.label||'')}</small></td>`).join('')}
        <td>${status(r.state)}${r.disagreement?'<small>报告有分歧</small>':''}${r.reports.some(g=>g.kind==='独有发现')?'<small>有独有发现</small>':''}</td></tr>`).join('')}</tbody></table></div>
      <div class="rv-detail"></div>`;
  }
  function detail(i,j) {
    row=data.rows[i];
    const box=$('.rv-detail');
    const members='<option value="">未指定</option>'+data.members.map(m=>option(m.id,m.name)).join('');
    const points=row.cells.flatMap((c,n)=>(c.hits.length?c.hits:[null]).map((h,k)=>option(n+'-'+k,c.file+' · '+(h?.key||'未定位'),n===j && k===0)));
    const evidence=(c,n)=>`<section class="ev-point"><b>${esc(c.file)} · #${c.revision} ${esc(c.author)}</b>
        ${c.problem?`<p class="ev-reason">${esc(c.problem)}</p>`:''}
        ${c.hits.map((h,k)=>`<div class="rv-hit"><small>${esc(h.location)} · ${esc(h.key)} · ${esc(h.label)}</small>
          <div class="ev-quote">${esc(h.quote)}</div><div class="wb-actions">
          ${c.suffix==='.docx'?btn('to-word','拟写修改意见',n+'-'+k):''}
          ${btn('pick','用于整改',n+'-'+k)}</div></div>`).join('') || (c.problem?'':'已查未见')}</section>`;
    box.innerHTML=`<div class="ev-top"><strong>${esc(row.field)}</strong>${status(row.state)}${btn('to-case','保存为回归案例')}</div>
      <div class="ev-pair">${row.cells.map(evidence).join('')}</div>
      ${row.reports.length?`<h4>报告对照 ${row.disagreement?'· 表述存在分歧':''}</h4>${row.reports.map(g=>`<p><b>${g.kind} · ${esc(g.authors.join('、'))}</b>　${esc(g.evidence[0].quote)}</p>`).join('')}`:''}
      ${row.history.length?summary('历史意见 · 最近 '+row.history.length+' 条',row.history.map(x=>`<p>${fmt(x.at)} · ${x.verified?'已核实':esc(x.state)} ${esc(x.issue||'')}<br>${esc(x.note)}<br><small>${esc(x.sources.map((s,k)=>s.file+' #'+x.versions[k][2]+' '+s.keys.join('、')).join(' / '))}</small></p>`).join(''),true):''}
      <label>复核意见或整改要求<textarea name="note" rows="2" maxlength="500"></textarea></label>
      <div class="wb-actions">${btn('note','留存意见')}
        ${row.state==='待确认'?`<label class="rv-check"><input type="checkbox" name="verified">已核对本行全部原文及口径</label>${btn('verify','确认已核实','',true)}`:''}</div>
      ${summary('转整改与逾期转交',`<label>整改位置<select name="target">${points.join('')}</select></label>
        <div class="ev-pair"><label>责任人<select name="owner">${members}</select></label><label>逾期转交给<select name="backup">${members}</select></label></div>
        ${field('deadline','复核期限（可选）','','datetime-local')}
        <p class="wb-meta">到期后只提醒或转交，不代替人工确认。</p>${btn('issue','创建整改待办')}`)}
      <p class="rv-feedback" role="status"></p>`;
    box.scrollIntoView({block:'start'});
  }
  function wordForm() {
    const files=data.files.filter(x=>x.suffix==='.docx');
    if(!files.length){main.textContent='请先登记需要核对的 DOCX 文件。';return;}
    main.innerHTML=`<label>当前原稿<select name="doc">${files.map(f=>option(f.versionId,f.file+' · #'+f.revision,seed.vid===f.versionId)).join('')}</select></label>
      <label>保存位置<select name="outputDir">${option('','原稿所在目录',true)}${data.folders.map(d=>option(d.id,d.path,false)).join('')}</select></label>
      <p class="wb-meta">勾选要写入的段落或简单表格单元格。复杂结构只生成修改清单。若目录无法写入，请另选已授权的项目目录后重新预览。</p>
      <div class="rv-edits"></div>
      <div class="wb-actions">${btn('add','再加一项')}${btn('comments','预览批注副本','',true)}${btn('apply','预览采纳副本')}</div>
      <div class="rv-preview"></div>
      ${summary('已输出副本与换稿复核',`<p>先登记新稿并在上方选择，再按原位置对照。</p>${data.exports.map((x,i)=>`<div class="rv-hit"><b>${esc(x.output)}</b><div class="wb-meta">${esc(x.outputFolder||"原稿所在目录")}</div>
        <div class="wb-meta">${esc(x.file)} · #${x.revision} · ${fmt(x.at)}</div>${btn('check','与所选新稿核对',i)}<div class="rv-checks">${data.checks.filter(c=>c.field===String(x.seq)).slice(0,1).map(c=>`<small>上次核对 #${c.revision} · ${fmt(c.at)} · ${esc(c.checks.map(y=>y.key+' '+y.status).join('，'))}</small>`).join('')}</div></div>`).join('')||'暂无副本'}`,!!data.exports.length)}`;
    addEdit(seed.key,seed.basis);
    loadDoc().catch(warn);
  }
  async function loadDoc(){
    const v=value('doc');
    const doc=await wbGet('artifacts/content',{room,versionId:v});
    if(!active() || v!==value('doc'))return;
    if(doc.warnings?.length)$('.rv-error').textContent='仅输出修改清单。'+doc.warnings.join('，');
    data.items=Object.entries(doc.items||{}).filter(([k,v])=>/^(P\d+|T\d+R\d+C\d+)$/.test(k)&&v[1].trim());
    for(const e of all('.rv-edit')) populate(e);
  }
  function populate(e){
    const input=e.querySelector('select');
    const sel=input.value || input.dataset.key;
    const term=e.querySelector('[name=search]').value.toLowerCase();
    const list=data.items.filter(([k,v])=>(k+' '+v[1]).toLowerCase().includes(term));
    const options=list.slice(0,180);
    const prior=list.find(([k])=>k===sel);
    if(prior&&!options.includes(prior))options.unshift(prior);
    input.innerHTML=option('',list.length>180?'请搜索缩小范围':'选择原句')+options.map(([k,v])=>option(k,k+' · '+v[1].slice(0,65),k===sel)).join('');
  }
  function addEdit(key='',basis=''){
    $('.rv-edits').insertAdjacentHTML('beforeend',`<div class="rv-edit ev-point">
      <label class="rv-check"><input type="checkbox" checked>纳入本次副本</label>
      <div class="rv-locate">${field('search','查找','位置或原文')}<label>原句位置<select data-key="${esc(key)}"></select></label></div>
      <label>建议全文<textarea rows="2" name="after" maxlength="2000"></textarea></label>
      <div class="ev-pair">${field('reason','修改理由') }${field('basis','依据','文件和位置','text',basis)}</div></div>`);
    if(data.items)populate(all('.rv-edit').at(-1));
  }
  function wordPayload(mode) {
    const versionId=value('doc'), revision=data.files.find(x=>x.versionId===versionId).revision;
    const edits=all('.rv-edit').filter(e=>e.querySelector('input[type=checkbox]').checked).map(e=>{
      const v=n=>e.querySelector('[name='+n+']').value;
      return {key:e.querySelector('select').value,after:v('after'),reason:v('reason'),basis:v('basis')};
    });
    return {versionId,revision,edits,mode,outputDir:value('outputDir')};
  }
  function previewWord(r) {
    $('.rv-preview').innerHTML=`<h4>即将生成${modes[r.mode]} · ${esc(r.file)}</h4>
      <p class="wb-meta">保存至 ${esc(r.outputFolder)}</p>
      ${r.warnings.map(s=>`<p class="ev-reason">${esc(s)}</p>`).join('')}
      ${r.edits.map(e=>`<div class="ev-point"><b>${esc(e.key)}</b><div class="ev-pair"><div>原句<div class="ev-quote">${esc(e.before)}</div></div><div>建议<div class="ev-quote">${esc(e.after)}</div></div></div>
        <p>理由　${esc(e.reason)}　依据　${esc(e.basis)}</p></div>`).join('')}
      <p>关联或同字段位置 ${r.impact.length} 处，仅供回查，不会一并改写。</p>
      ${r.impact.map(x=>`<p>${x.candidate?'同字段待查':'已关联'}　${esc(x.file)} · ${esc(x.key)} · ${esc(x.field)}　${esc(x.quote||'')}</p>`).join('')}
      ${r.manualSave?'<p class="ev-reason">一分钟内已直接生成 4 份 Word 副本。请另存为新文件，或稍后重新预览。</p>':btn('export','确认生成'+modes[r.mode],'',true)}
      ${r.mode!=='list' && typeof window.showSaveFilePicker==='function'?btn('saveas','另存为新文件')+'<small>手动选择位置，仅可保存到新文件，不计入副本记录。</small>':''}`;
    $('.rv-preview').scrollIntoView({block:'nearest'});
  }
  function monitor(){
    const {plan:p,runs,budget:b}=data;
    main.innerHTML=`<div class="ev-top"><strong>本机只读巡检</strong>${status(p?(p.paused?'已暂停':'运行中'):'未设置')}
      ${p?btn('pause',p.paused?'恢复计划':'暂停计划')+(!p.paused?btn('run','立即检查','',true):''):''}</div>
      <div class="wb-meta">检查已保存的核对表、映射目录顶层新增材料、失效依据和逾期整改。无需调用模型。应用退出时无法运行，漏跑由你决定是否补查。</div>
      ${p?`<div class="ev-point">${p.paused?'暂停期间不执行':'下次 '+fmt(p.due)} · 每 ${p.period/3600000} 小时 · ${esc(p.scope.fields.join('、'))}</div>`:''}
      ${data.configured?summary(p?'调整巡检计划':'按核对表设置计划',`<div class="ev-pair"><label>周期<select name="period">${[[3600000,'每小时'],[86400000,'每天'],[604800000,'每周']].map(([k,v])=>option(k,v,k===(p?.period||604800000))).join('')}</select></label>
        ${field('due','下次运行（本机时间）','','datetime-local',local(Date.now()+3600000))}</div>
        ${btn('plan','预览巡检范围')}<div class="rv-preview"></div>`,!p):'<p>请先在材料核对表中保存核对范围。</p>'}
      ${data.overdue.map(x=>`<div class="ev-reason">${esc(x.no)} 已逾期 · ${x.handled?'已提醒或转交':'待提醒'}</div>`).join('')}
      ${summary('运行回执 · 最近 '+runs.length+' 条',runs.map((x,i)=>`<div class="rv-hit"><b>${fmt(x.slot||x.at)} · ${esc(x.status)}</b>
        <div class="wb-meta">${x.slot?'计划执行':x.catchup?'手动补查':'手动执行'} · 记录于 ${fmt(x.at)} · 模型调用 0 次</div>
        ${x.started?`<div>读取${x.read?'完成':'未完成'} · 核对${x.checked?'完成':'未完成'} · 回执可读</div>`:
        `<div>截至 ${fmt(x.last)} 共漏跑 ${x.count} 次。${runs.some(r=>r.catchup===x.seq&&r.checked)?'已补查当前材料':!p?.planId||x.planId!==p.planId?'历史计划，仅供查阅':!p.paused?btn('catchup','补查当前材料',i):''}</div>`}
        ${x.error?`<p class="ev-reason">${esc(x.error)}</p>`:''}
        ${x.states?`<div class="wb-meta">${esc(Object.entries(x.states).map(([f,s])=>f+' '+s).join('，'))}</div>`:''}
        ${(x.changes||[]).map(s=>`<div>${esc(s)}</div>`).join('')}
        ${x.stale?.length?`<div>失效依据　${esc(x.stale.join('、'))}</div>`:''}
        ${x.overdue?.length?`<div>逾期整改　${esc(x.overdue.join('、'))}</div>`:''}</div>`).join('')||'暂无记录',true)}
      ${summary('项目 Token 预留与对账',`<p>仅对启用后的本地 CLI 新任务预留。模型实际消耗可能超过预留。填 0 关闭额度限制，已有记录保留。</p>
        <div class="ev-point">可用 ${b.available??'不限'} · 运行中 ${b.reserved} · 待对账 ${b.pending} · 回执 ${b.reported} · 人工核对 ${b.manual}</div>
        <div class="ev-pair">${field('cap','项目总额度','','number',b.cap)}${field('amount','每次启动预留','','number',b.amount||2000)}</div>
        ${btn('budget','保存额度')}
        ${b.entries.map((x,i)=>`<div class="rv-hit">${esc(x.attempt)} · ${x.amount} · ${x.state==='pending'?'待对账':'运行中'}
          ${x.state==='pending'?`<div class="ev-pair">${field('actual'+i,'实耗 Token','','number') }${field('reason'+i,'对账依据')}</div>${btn('settle','确认对账',i)}`:''}</div>`).join('')}`,!!b.pending)}`;
  }
  function cases(){
    main.innerHTML=`<p>只粘贴核查所需的两段脱敏文字。系统会遮盖部分网址、路径、长数字和邮箱，请自行去掉单位名称、姓名及敏感数据。</p>
      <div class="ev-pair">${field('caseField','核查字段','','text',seed.field||'')}<label>正确分类<select name="expected">${states.slice(0,4).map(x=>option(x,x,x===seed.expected)).join('')}</select></label></div>
      <div class="ev-pair"><label>片段甲<textarea name="left" maxlength="300"></textarea></label><label>片段乙<textarea name="right" maxlength="300"></textarea></label></div>
      <div>${btn('example','脱敏并预览')}</div><div class="rv-preview"></div>
      <div class="ev-top"><strong>本版回放 · ${data.cases.filter(c=>c.passed).length} / ${data.cases.length} 通过</strong>${btn('reload','重新回放')}</div>
      ${data.cases.map(x=>summary(x.field+' · '+(x.passed?'通过':'不一致')+' · 预期 '+x.expected+' / 实际 '+x.actual,`<p>${esc(x.left)}<br>${esc(x.right)}</p>`)).join('')}`;
  }
  root.oninput=e=>{
    serial++;
    if($('.rv-preview'))$('.rv-preview').replaceChildren();
    if(e.target.name==='search' && data.items)populate(e.target.closest('.rv-edit'));
    if(e.target.name==='doc'){
      seed={};data.items=null;$('.rv-edits').replaceChildren();addEdit();
      all('.rv-checks').forEach(x=>x.replaceChildren());
      loadDoc().catch(warn);
    }
  };
  root.onclick=async event=>{
    const b=event.target.closest('[data-rv]');
    if(!b || !active() || b.disabled)return;
    const {rv:op,i}=b.dataset;
    const ticket=++serial;
    $('.rv-error').textContent='';
    b.disabled=true;
    try{
      if(op==='tab')return open(i);
      if(op==='reload')return rerender();
      if(op==='configure'){
        const files=all('[data-file]:checked').map(el=>({id:data.files[el.dataset.file].artifactId,author:$('[data-author="'+el.dataset.file+'"]').value.trim()}));
        await post('configure',{fields:value('fields').split(/\n/).map(x=>x.trim()).filter(Boolean),files,configStamp:data.configStamp});
      } else if(op==='filter'){
        for(const x of all('[data-row]')){
          const r=data.rows[x.dataset.row];
          x.hidden=!(i==='全部'||r.state===i||i==='独有发现'&&r.reports.some(g=>g.kind===i));
        }
        all('[data-rv=filter]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
        $('.rv-detail').replaceChildren();return;
      } else if(op==='row'){
        const [n,k]=i.split('-').map(Number);detail(n,k||0);return;
      } else if(op==='to-case')return open('cases',{field:row.field,expected:row.state==='已核实'?'待确认':row.state});
      else if(op==='to-word'){
        const [n,k]=i.split('-').map(Number),c=row.cells[n];
        return open('word',{vid:c.versionId,key:c.hits[k].key,basis:row.history[0]?.note||''});
      } else if(op==='pick'){
        $('[name=target]').value=i;$('[name=target]').closest('details').open=true;
        $('[name=note]').focus();return;
      } else if(['verify','note','issue'].includes(op)){
        const [n,k]=value('target').split('-').map(Number),c=row.cells[n];
        const result=await post(op==='issue'?'issue':'decide',{field:row.field,stamp:row.stamp,note:value('note'),verify:op==='verify',
          reviewed:$('[name=verified]')?.checked===true,artifactId:c?.artifactId,key:c?.hits[k]?.key||'',
          owner:value('owner'),backup:value('backup'),due:value('deadline')?Date.parse(value('deadline')):0});
        toast(result.issue?'已创建整改 '+result.issue:'已留存复核意见');
      } else if(op==='add'){addEdit();$('.rv-preview').replaceChildren();return;}
      else if(['apply','comments'].includes(op)){
        const payload=wordPayload(op),r=await post('wordPreview',payload);
        if(active()&&serial===ticket){proposal={...payload,stamp:r.stamp};previewWord(r);}return;
      } else if(op==='saveas'){
        const payload={...proposal,reviewed:true};
        const handle=await window.showSaveFilePicker({
          suggestedName:'AgentChat-'+modes[payload.mode]+'-'+Date.now()+'.docx',
          types:[{description:'Word 文档',accept:{'application/vnd.openxmlformats-officedocument.wordprocessingml.document':['.docx']}}],
          excludeAcceptAllOption:true
        });
        if(!active()||serial!==ticket)return;
        if(!/\.docx$/i.test(handle.name) || (await handle.getFile()).size)
          throw new Error('请选择新的 DOCX 文件，不覆盖已有内容');
        const r=await post('wordSaveAs',payload);
        const bytes=Uint8Array.from(atob(r.content),c=>c.charCodeAt(0));
        const digest=async buffer=>Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',buffer)),v=>v.toString(16).padStart(2,'0')).join('');
        if(await digest(bytes)!==r.digest)throw new Error('副本校验失败，请重新预览');
        if(!active()||serial!==ticket)return;
        const writer=await handle.createWritable({mode:'exclusive'});
        try{
          if((await handle.getFile()).size || !active() || serial!==ticket)throw new Error('保存位置或预览已变化，已取消');
          await writer.write(bytes);
          await writer.close();
        }catch(e){await writer.abort().catch(()=>{});throw e;}
        if(await digest(await (await handle.getFile()).arrayBuffer())!==r.digest)throw new Error('文件已写入，复读校验失败，请人工核对');
        if(active()&&serial===ticket)$('.rv-preview').textContent='已另存并校验 '+handle.name+'，请按需登记新稿。';
        return;
      } else if(op==='export'){
        const r=await post('wordExport',{...proposal,reviewed:true});
        if(active()&&serial===ticket){$('.rv-preview').innerHTML=`<div class="ev-point">已输出至 ${esc(r.outputFolder)}<br><b>${esc(r.output)}</b></div>${btn('reload','刷新副本记录')}`;}return;
      } else if(op==='check'){
        const r=await post('wordCheck',{versionId:value('doc'),seq:data.exports[i].seq});
        if(active()&&serial===ticket)b.nextElementSibling.innerHTML=r.checks.map(x=>`<p>${esc(x.key)} · ${esc(x.status)}<br>预期　${esc(x.expected)}<br>现稿　${esc(x.actual)}</p>`).join('');return;
      } else if(op==='plan'){
        const req={period:num('period'),due:Date.parse(value('due'))},r=await post('previewPlan',req);
        if(active()&&serial===ticket){
          check={...req,stamp:r.stamp};
          $('.rv-preview').innerHTML=`<div class="ev-point">下次 ${fmt(r.due)} · ${r.folderCount} 个目录 · 0 Token<br>
            ${esc(r.fields.join('、'))}<br>${esc(r.files.map(([f,v])=>f+' #'+v).join('，'))}<br>
            保存后替换本项目原计划，以当前材料作为基线。</div>${btn('savePlan','确认保存计划','',true)}`;
        }return;
      } else if(op==='savePlan')await post(op,{...check,reviewed:true});
      else if(op==='pause')await post(op,{paused:!data.plan.paused});
      else if(op==='run'||op==='catchup')await post('run',op==='catchup'?{catchup:data.runs[i].seq}:{});
      else if(op==='budget'){
        if(!value('cap'))throw Error('请输入额度，填 0 表示关闭限制');
        await post('setBudget',{cap:num('cap'),amount:num('amount')});
      } else if(op==='settle'){
        if(!value('actual'+i))throw Error('请填写实际用量');
        await post('settle',{actual:num('actual'+i),note:value('reason'+i),attempt:data.budget.entries[i].attempt});
      } else if(op==='example'){
        const req={field:value('caseField'),left:value('left'),right:value('right'),expected:value('expected')};
        const r=await post('previewCase',req);
        if(active()&&serial===ticket){
          example={...req,stamp:r.stamp};
          $('.rv-preview').innerHTML=`<div class="ev-point">${esc(r.example.field)} · 实际 ${esc(r.example.actual)}
            <p>${esc(r.example.left)}</p><p>${esc(r.example.right)}</p></div>${btn('saveCase','确认已脱敏并保存')}`;
        }return;
      } else if(op==='saveCase')await post(op,{...example,reviewed:true});
      else return;
      if(active())await rerender();
    }catch(e){if(e.name!=='AbortError')warn(e);}finally{b.disabled=false;}
  };
  try{
    data=await wbGet('project/review360',{room,view:tab});
    if(!active())return;
    if(tab==='table')showTable();
    if(tab==='word')wordForm();
    if(tab==='monitor')monitor();
    if(tab==='cases')cases();
    root.scrollIntoView({block:'start'});
  }catch(e){if(active()){main.replaceChildren();warn(e);}}
}


/* A common dialog for the desktop, the phone gateway and the packaged Android client. */
window.AgentChatWorkspace = {
  inputSize(report) {
    if (!report.inputChars) return "";
    const blocked = report.inputStatus === "blocked" || report.errorCode === "context_required_over_budget";
    const label = blocked ? "预计输入（未发送）" : report.inputStatus === "written" ? "已写入客户端" : "准备输入";
    return " · " + label + " " + report.inputChars + " 字";
  },
  selectionNumbers(raw) {
    const invalid = () => {throw new Error("请用正整数消息号，例如 1,5,8-12。最多选 50 条");};
    if (!String(raw??"").trim()) return [];
    if (typeof raw!=="string" || raw.length>2048) invalid();
    const text=raw.trim().replace(/[０-９]/g,n=>String(n.charCodeAt(0)-0xff10))
      .replace(/＃/g,"#").replace(/#\s+/g,"#").replace(/\s*[-－–—~～至到]\s*/g,"-");
    const found=new Set();
    for (const part of text.split(/[,，;；、\s]+/)) {
      const match=/^#?([0-9]{1,16})(?:-#?([0-9]{1,16}))?$/.exec(part);
      if (!match) invalid();
      const a=Number(match[1]), b=Number(match[2]||match[1]);
      const lo=Math.min(a,b), hi=Math.max(a,b);
      if (!Number.isSafeInteger(hi) || lo<1 || hi-lo>=50) invalid();
      for(let n=lo;n<=hi;n++) found.add(n);
      if (found.size>50) invalid();
    }
    return Array.from(found);
  },
  triggerUsage(group, escape) {
    if (!group?.members?.length) return '';
    const fmt = x => Number(x).toLocaleString('zh-CN');
    const reported = (usage,calls,showCoverage=false) => {
      if (!usage) return '未回报 Token 数';
      const cover = showCoverage||usage.calls!==calls
        ? `<span class="usage-coverage">（覆盖 ${fmt(usage.calls)}/${fmt(calls)} 次）</span>` : '';
      return `${fmt(usage.total)} Token${cover}`;
    };
    const usage = group.reportedUsage;
    const cache = usage?.cacheRead == null ? '' : `（其中缓存读取 ${fmt(usage.cacheRead)}）`;
    const summary = group.calls ? reported(usage,group.calls,true) : '暂无可关联的调用记录';
    const state = {pending:'等待执行', active:'进行中', cancelled:'已取消', failed:'未完成',
      completed:'已完成', sent_unknown:'结果待核实'};
    const memberRows = group.members.map(m=>{
      const detail = m.mode !== 'headless_cli' ? '外接客户端，不计入托管用量' :
        !m.calls ? (state[m.status] || '暂无调用记录') :
        `${fmt(m.calls)} 次调用${m.failedCalls ? '，其中 '+fmt(m.failedCalls)+' 次报错或超时' : ''} · ${reported(m.reportedUsage,m.calls)}`;
      return `<li><strong>${escape(m.name)}</strong><span>${detail}</span></li>`;
    }).join('');
    const retry = group.retryCalls
      ? `<p>其中重复调用 ${fmt(group.retryCalls)} 次 · ${reported(group.retryUsage,group.retryCalls)}，已计入合计。</p>` : '';
    return `<details class="trigger-usage"><summary>本条指令 · ${fmt(group.members.length)} 人 · ${summary}</summary>
      ${usage ? `<p>已回报输入 ${fmt(usage.input)}${cache} · 输出 ${fmt(usage.output)}</p>` : ''}
      <ul>${memberRows}</ul>${retry}
      <p class="trigger-usage-note">只统计这条指令直接触发且能关联的托管调用。未回报的数据和后续接力不计入，费用以服务账单为准。</p>
    </details>`;
  },
  // These references are never part of the draft text or a shared handoff.
  toggleEvidence(selection, msg, notice) {
    const refs = selection?.refs || [];
    const next = refs.filter(ref => ref.id !== msg.id);
    if (next.length === refs.length) {
      if (next.length >= 50) { notice("本次依据最多 50 条"); return selection; }
      next.push({seq:msg.seq, id:msg.id});
    }
    return next.length ? {refs:next, compact:!!selection?.compact} : null;
  },
  renderEvidence(room, selection, change) {
    const bar = document.getElementById("onceEvidence");
    if (!bar) return;
    const signature = JSON.stringify([room,selection]);
    if (bar.dataset.signature === signature) return;
    bar.dataset.signature = signature;
    bar.replaceChildren();
    bar.hidden = !selection?.refs?.length;
    if (bar.hidden) return;
    const title = document.createElement("span");
    title.textContent = "本次依据";
    title.title = "仅供托管命令行成员本次使用。跨端接力只传正文。";
    const list = document.createElement("div");
    list.className = "once-evidence-list";
    for (const ref of selection.refs) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "#" + ref.seq + " ×";
      btn.setAttribute("aria-label", "移除依据 #" + ref.seq);
      btn.onclick = () => change(this.toggleEvidence(selection,ref));
      list.append(btn);
    }
    const label = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = selection.compact;
    box.onchange = () => change({...selection,compact:box.checked});
    label.title = "仅本单改用精简历史。保留指定依据，省略无关旧回复。";
    label.append(box,"精简旧回复");
    bar.append(title,list,label);
    list.scrollLeft = list.scrollWidth;
  },
  receipt(d) {
    const status={pending:'排队中',active:'处理中',sent_unknown:'待核实',completed:'已完成',
      cancelled:'已取消',failed:'失败'}[d.status]||'已建单';
    return (d.name||d.agentId)+'（'+status+'）';
  },
  create(a) {
    // Keep a single checked route for an unchanged draft in its own space.
    // An identical later message is a fresh intent, not permission to reuse it.
    const reviewButton = document.getElementById('reviewBroadcast');
    if (reviewButton) reviewButton.onclick = () => start(false,'route');
    function showBroadcast(rid,available) {
      if (!reviewButton) return;
      const draft = available && a.snapshot({rid});
      const show = draft && !draft.block && /^\s*[@＠](?:all|所有人|全体)(?=[\s，,。:：、!?！？]|$)[^@＠]*$/i.test(draft.text);
      reviewButton.hidden = !show;
    }
    const routes = new Map();
    function takeCheckedRoute(rid, text) {
      const checked = routes.get(rid);
      routes.delete(rid);
      return checked?.text === text.trim() ? checked.stamp : '';
    }
    'use strict';
    const library = [
      ['核对金额', '逐项列出金额、单位和含税口径，按原始数据独立复算。标明差额、计算过程和依据，缺少数据时请列出缺项。'],
      ['标明出处', '每条关键判断附上文件名、版本和页码或表格位置。区分原文、计算结果和推断，查不到的依据明确标为待核实。'],
      ['先给结论', '先用三句话说明建议、主要依据和最大风险，再按重要性列出具体行动和需我决定的事项。'],
      ['对比两版', '逐项对比前后两版，列出原文、新文、变化影响和建议。单独核对金额、日期、范围与责任人，未能比较的部分请说明。'],
      ['独立复核', '从原始材料独立核对，不沿用已有结论。每项问题请写清所在位置、事实依据、影响、建议改法及复验办法。'],
      ['整改回查', '按原问题编号逐项核对修改证据，列出已闭合、仍未闭合和新增问题。未解决事项写明缺少什么，避免仅凭口头说明销项。'],
      ['交付清单', '说明本次交付的文件名、用途、所在位置、主要改动及验证范围。未完成的事项单列，保留原始资料。'],
      ['接续工作', '先用现有成果、已确认的决定和未完事项恢复进度。优先完成尚未交付的部分，已经核实过的工作不要重复执行。'],
    ].map(([title,text],i)=>({id:'base'+i,title,text}));
    const icons = {
      close:'M6 6l12 12M18 6L6 18', refresh:'M20 11a8 8 0 1 0-2 6M20 5v6h-6',
      edit:'M13 6l5 5M4 20l5-1L21 7l-5-5L4 14z', plus:'M5 12h14M12 5v14',
      check:'M4 12l5 5L20 6', back:'M19 12H5m6-6-6 6 6 6', arrow:'M5 12h14m-6-6 6 6-6 6',
      bookmark:'M6 4h12v16l-6-4-6 4z', inbox:'M3 14l3-9h12l3 9v5H3zM3 14h5l1 2h6l1-2h5',
    };
    const ico = key => `<svg aria-hidden="true" class="wt-icon" viewBox="0 0 24 24"><path d="${icons[key]}"/></svg>`;
    const esc = s => String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const time = stamp => {
      const d = new Date(stamp), fmt = n=>String(n).padStart(2,'0');
      return `${d.getFullYear()===new Date().getFullYear()?'':d.getFullYear()+'/'}${d.getMonth()+1}/${d.getDate()} ${fmt(d.getHours())}:${fmt(d.getMinutes())}`;
    };
    const dlg = document.createElement('dialog');
    dlg.className = 'wt-sheet';
    dlg.id = 'workspaceTools';
    dlg.setAttribute('aria-labelledby','wt-title');
    document.body.appendChild(dlg);
    const $ = sel=>dlg.querySelector(sel);
    const button = (action,text,cls='',extra='')=>`<button type="button" class="wt-btn ${cls}" data-wt="${action}" ${extra}>${text}</button>`;
    let view = null;
    function active(v) {
      if (!v || view!==v || !dlg.open) return false;
      if (!a.valid(v.context, v.feed)) { close(); return false; }
      return true;
    }
    function close() {
      view = null;
      if (dlg.open) dlg.close();
      dlg.replaceChildren();
    }
    function message(v,text) {
      if (!active(v)) return;
      const box = $('#wt-note');
      box.hidden = !text;
      box.textContent = text;
    }
    function setBusy(v,flag) {
      v.busy = flag;
      dlg.setAttribute('aria-busy', String(flag));
      for (const el of dlg.querySelectorAll('button:not([data-wt="close"]),input,textarea,select')) {
        if (flag && !el.disabled) { el.dataset.wtLock='1'; el.disabled=true; }
        if (!flag && el.dataset.wtLock) { el.disabled=false; delete el.dataset.wtLock; }
      }
    }
    const empty = str=>`<div class="wt-empty">${str}</div>`;
    function start(feed,tab,auto=false) {
      const context = a.context(feed);
      if (!context || view?.busy) return;
      const v = {feed,context,tab,auto,selected:new Map(),data:null,busy:false,
        onlyNew: !!context.count,filter:'',trail:[''],q:'',editor:null};
      view=v;
      dlg.innerHTML=`<div class="wt-head">
        <div class="wt-titlemark">${ico(feed?'inbox':'bookmark')}</div>
        <div class="wt-heading"><h2 id="wt-title">${feed?'交付动态':auto?'确认派单对象':'指令与草稿'}</h2><div class="wt-sub"></div></div>
        ${button('refresh',ico('refresh'),'wt-iconbtn','aria-label="刷新" title="刷新"')}
        ${button('close',ico('close'),'wt-iconbtn','aria-label="关闭" title="关闭"')}
      </div><div class="wt-controls"></div>
      <div class="wt-scroll"></div><div id="wt-note" role="status" hidden></div><div class="wt-foot"></div>`;
      $('.wt-sub').textContent = feed?'仅列正式回帖与代传正文。已看不代表验收。':context.name;
      if (!dlg.open) dlg.showModal();
      load(v);
    }
    function nav(v) {
      if(v.auto) { $('.wt-controls').replaceChildren();return; }
      if(v.feed) {
        $('.wt-controls').innerHTML=`<div class="wt-tabs">
          ${['全部','未看'].map((label,i)=>button('filter',label,'wt-tab',`data-idx="${i}" aria-pressed="${v.onlyNew===!!i}"`)).join('')}
          <select id="wt-room" aria-label="筛选空间"><option value="">全部空间</option>${a.spaces().map(s=>`<option value="${esc(s.id)}"${s.id===v.filter?' selected':''}>${esc(s.name)}</option>`).join('')}</select></div>`;
      } else {
        const tabs = [['cards','组合指令'],['recent','最近发言'],['draft','接力草稿'],['route','派给谁']];
        $('.wt-controls').innerHTML = `<div class="wt-tabs">${tabs.map(([id,label])=>
          button('tab',label+(id==='draft'&&v.data?.draft?'<i class="wt-dot"></i>':''),'wt-tab',`data-id="${id}" aria-pressed="${id===v.tab}"`)
        ).join('')}</div>`;
      }
    }
    async function load(v,notice='') {
      if(!active(v)) return;
      v.editor=null;
      setBusy(v,true);
      $('.wt-scroll').innerHTML=empty('正在从电脑读取…');
      $('.wt-foot').replaceChildren();
      message(v,'');
      try {
        const data = v.feed ? await a.feed({new:v.onlyNew?'1':'0',room:v.filter,before:v.trail.at(-1)}) : await a.read(v.context.rid);
        if (!active(v)) return;
        if(!v.feed && data.roomId!==v.context.rid) throw Error('空间已变化，请重新打开');
        v.data=data;
        if (!v.feed) {
          for (const [key,item] of v.selected) if (!item.id.startsWith('base') &&
              ![...data.cards,...data.recent].some(x=>x.id===key && x.text===item.text)) v.selected.delete(key);
        }
        await render(v);
        if(notice) message(v,notice);
      } catch(e) {
        if(!active(v)) return;
        v.data=null;
        $('.wt-controls').replaceChildren();
        $('.wt-scroll').innerHTML=empty('暂时无法读取。请检查电脑连接后点刷新。');
        message(v,e.message);
        a.error(e,v.context);
      } finally { if(active(v)) setBusy(v,false); }
    }
    function render(v) {
      nav(v);
      const scroll=$('.wt-scroll');
      scroll.scrollTop=0;
      $('.wt-foot').replaceChildren();
      if (v.feed) return renderFeed(v);
      if(v.tab==='draft') return renderDraft(v);
      if(v.tab==='route') return route(v);
      if(v.editor) return edit(v,v.editor);
      const recent = v.tab==='recent';
      scroll.innerHTML=`<div class="wt-listhead">
        <input type="search" id="wt-find" value="${esc(v.q)}" aria-label="筛选指令" placeholder="${recent?'查找最近发言':'查找指令名称或正文'}">
        ${recent?'':button('add',ico('plus')+'新建指令','wt-secondary')}</div>
        <div class="wt-body"></div>`;
      renderCards(v);
    }
    function renderCards(v) {
      const recent = v.tab==='recent', query=v.q.trim().toLowerCase();
      const row = item=>{
        const id=esc(item.id), selected=v.selected.has(item.id);
        const title = recent ? `#${item.seq}　${time(item.ts)}` : item.title;
        const custom = !recent && !item.id.startsWith('base');
        return `<div class="wt-card${selected?' wt-picked':''}">
          <button type="button" data-wt="pick" data-id="${id}" class="wt-pick" aria-pressed="${selected}">
            <span class="wt-box">${selected?ico('check'):''}</span><span class="wt-lines">
              <strong>${esc(title)}</strong><span>${esc(item.text)}</span></span></button>
          ${custom?button('edit',ico('edit'),'wt-iconbtn',`data-id="${id}" aria-label="编辑 ${esc(title)}"`):''}
          ${recent?button('collect',ico('bookmark'),'wt-iconbtn',`data-id="${id}" aria-label="存为指令"`):''}
          </div>`;
      };
      const group=(items,title)=> {
        const found=items.filter(i=>!query || ((i.title||'')+' '+i.text).toLowerCase().includes(query));
        return found.length ? `<h3>${title}</h3>`+found.map(row).join(''):'';
      };
      const html=recent?group(v.data.recent,'我的近期文字 · 最多 12 条，不含代传和本机附件'):
        (group(v.data.cards,'本空间 · 电脑和手机共用')+group(library,'常用要求 · 可多选'));
      $('.wt-body').innerHTML=html || empty(query?'没有匹配的文字':'这里会显示你在本空间发过的文字。');
      renderSelection(v);
    }
    const combined = v=>Array.from(v.selected.values(), i=>i.text).join('\n\n');
    function renderSelection(v) {
      const n=v.selected.size;
      $('.wt-foot').innerHTML=`<div class="wt-row">
      ${n ? button('clear','清空','wt-quiet')+`<span class="wt-hint">已选 ${n} 项</span>`:
      '<span class="wt-hint">选好后可编辑，需手动发送。</span>'}
      ${button('preview','预览组合 '+ico('arrow'),'wt-primary wt-end',n?'':'disabled')}</div>`;
    }
    function preview(v) {
      const text=combined(v);
      $('.wt-controls').replaceChildren();
      $('.wt-scroll').innerHTML=`<div class="wt-section">
        <h3>按选择顺序追加到输入框</h3>
        <textarea id="wt-combined" aria-label="编辑组合指令" rows="9" maxlength="20000"></textarea>
        <p>现有内容会保留。请核对点名、金额和时限，确认后再从聊天窗口发送。</p></div>`;
      $('#wt-combined').value=text;
      $('.wt-foot').innerHTML=`<div class="wt-row">${button('back',ico('back')+'返回选择','wt-quiet')}
        ${button('apply','填入输入框','wt-primary wt-end')}</div>`;
    }
    function edit(v,item) {
      v.editor=item;
      $('.wt-controls').replaceChildren();
      $('.wt-scroll').innerHTML=`<div class="wt-section"><h3>${item.id?'编辑指令':'新建指令'}</h3>
        <label>名称<input type="text" id="wt-name" maxlength="32" placeholder="例如　预算复核"></label>
        <label>指令正文<textarea id="wt-text" rows="6" maxlength="4000" placeholder="写下本空间需要反复使用的要求"></textarea></label>
        <p>本空间有发言权限的手机也可以查看和编辑。请勿存入凭据或本机文件路径。</p>
        ${item.id?button('remove','删除指令','wt-danger'):button('fromInput','复制输入框文字','wt-secondary')}</div>`;
      $('#wt-name').value=item.title||'';
      $('#wt-text').value=item.text||'';
      $('.wt-foot').innerHTML=`<div class="wt-row">${button('back','取消','wt-quiet')}${button('save','保存到本空间','wt-primary wt-end')}</div>`;
    }
    function renderDraft(v) {
      const d=v.data.draft, copy=a.snapshot(v.context), bound=copy.version, same=d && bound===d.version;
      const stale=bound && !same, expired=d && d.round!==v.data.round;
      $('.wt-scroll').innerHTML=`<div class="wt-section">
        ${d?`<div class="wt-row"><h3>${esc(d.source)}存入 · ${time(d.ts)}</h3><span class="wt-hint wt-end">第 ${d.round} 轮</span></div>
        <div class="wt-draft">${esc(d.text)}</div>`:
        `<h3>在另一端接着写</h3><p>把输入框的文字存到电脑。同一空间的另一端点「接到输入框」，修改后再发送。</p>`}
        ${stale?'<p class="wt-warning">本机接手的版本已失效。先保留需要的修改，再清空本机接力。</p>':''}
        ${expired?'<p class="wt-warning">这是上一轮草稿。请核对内容，更新到本轮后再发。</p>':''}
        <h3>当前输入框</h3><div class="wt-local">${esc(copy.text.trim() || '还没有文字')}</div>
        <p>每个空间保留一份。仅共享文字，发言权限设备可读写。附件、引用和本次模型设置请在接手端确认。</p>
        <div class="wt-row">${d?button('deleteDraft','删除共享稿','wt-danger'):''}
        ${bound?button('dropLocal','清空本机接力','wt-quiet wt-end'):''}</div></div>`;
      $('.wt-foot').innerHTML=`<div class="wt-row">
        ${d?button('receive','接到输入框','wt-secondary',same?'disabled':''):''}
        ${button('stash',d?'更新共享稿':'存入接力草稿','wt-primary wt-end',!copy.text.trim()||stale?'disabled':'')}
        </div>`;
    }
    function renderFeed(v) {
      const data=v.data;
      const names={headless_cli:'A · 托管',window_push:'B · 窗口',long_poll:'C · 连接'};
      const row=i=>`<article class="wt-result">
        <div class="wt-meta">${i.seen?'':'<i class="wt-dot"></i>'}<strong>${esc(i.roomName)}</strong>
        <time>${time(i.ts)}</time></div>
        <div class="wt-info">${esc(i.author)} · ${esc(i.relay?'人工代传':names[i.mode]||'正式回帖')} · #${i.seq}${i.historical?' · 升级前':''}</div>
        <div class="wt-excerpt">${esc(i.preview)}${i.clipped?'…':''}</div>
        <div class="wt-row">${i.canMark?button('mark',i.seen?'设为未看':'标为已看','wt-quiet',`data-id="${esc(i.id)}"`):'<span class="wt-hint">只读</span>'}
        ${button('jump','查看原文 '+ico('arrow'),'wt-secondary wt-end',`data-id="${esc(i.id)}"`)}</div></article>`;
      $('.wt-scroll').innerHTML=data.items.map(row).join('') || empty(v.onlyNew?'没有未看的交付':'还没有正式交付的正文');
      const targets=data.items.filter(x=>!x.seen && x.canMark);
      $('.wt-foot').innerHTML=`<div class="wt-row">${targets.length?button('markPage','本页标为已看','wt-quiet'):''}
      <span class="wt-end"></span>${button('prev','上一页','wt-secondary',v.trail.length>1?'':'disabled')}
      ${button('next','下一页','wt-secondary',data.next?'':'disabled')}</div>`;
    }
    function route(v) {
      v.single = null;
      const copy=v.origin=a.snapshot(v.context);
      $('.wt-scroll').innerHTML=`<section class="wt-section">
        <h3><label for="wt-proposal">拟发送的文字</label></h3>
        <textarea id="wt-proposal" rows="3" maxlength="20000" placeholder="输入文字或 @成员，检查谁会收到任务"></textarea>
        <div class="wt-info">只在检查时交给电脑解析。不会发言、派单或调用模型。</div>
        <div id="wt-forecast" aria-live="polite"></div></section>`;
      const field=$('#wt-proposal');
      field.value=copy.text;
      field.disabled=!!copy.block;
      $('.wt-foot').innerHTML=`<div class="wt-row">
        ${button('forecast','重新检查','wt-secondary',copy.block?'disabled':'')}
        ${button('takeRoute','返回输入框','wt-primary wt-end',copy.block?'disabled':'')}</div>`;
      if(copy.block){$('#wt-forecast').textContent=copy.block;return;}
      field.addEventListener('input',()=>{v.single=null;resetForecast(v);});
      resetForecast(v);
      if(copy.text.trim())return forecast(v);
    }
    function resetForecast(v){
      v.plan=null;
      $('#wt-forecast').innerHTML=empty('点“重新检查”查看当前文字的派单对象。');
      const back=$('[data-wt="takeRoute"]');
      back.textContent=$('#wt-proposal').value===v.origin.text?'返回输入框':'填回输入框';
      back.disabled=v.auto||(!$('#wt-proposal').value.trim()&&!!v.origin.text);
      if(v.auto)back.textContent='请先检查';
    }
    async function forecast(v) {
      if(v.origin.block) return;
      const field=$('#wt-proposal'),text=field.value;
      resetForecast(v);
      if(!text.trim()) {field.focus();return;}
      $('#wt-forecast').textContent='正在核对成员和接入方式…';
      setBusy(v,true);
      try{
        const result=await a.forecast(v.context.rid,{text,handoffVersion:v.origin.version||''});
        if(!active(v)||v.tab!=='route'||text!==field.value)return;
        if(result.roomId!==v.context.rid)throw Error('空间已变化，请重新核对');
        const {discussion,round,targets,missed,issues,issueCount,warnings,firstOrderConfirm}=v.plan=result;
        if (v.single && (targets.length!==1 || targets[0].id!==v.single.id ||
            targets[0].waits || discussion || warnings.length || issueCount || missed.length || !result.routeStamp)) {
          field.value=v.single.original;
          v.single=null;
          resetForecast(v);
          message(v,'不能确认只派给所选成员，已保留原文。请检查监听范围或成员状态。');
          return;
        }
        const queued=targets.filter(t=>t.onHold).length;
        const choices=result.singleOptions||[];
        const reduce = v.single ? `<div class="wt-single"><span>仅派给 ${esc(targets[0].name)} · 少建 ${v.single.saved} 个直接任务</span>
          ${button('undoSingle','恢复原文','wt-secondary')}</div>` :
          choices.length ? `<div class="wt-single"><span>也可先让一位成员处理</span>
          <select id="wt-solo" aria-label="选择单独接单的成员">${choices.map((t,i)=>
            `<option value="${i}">${esc(t.name)}${t.lead&&t.name!=='牵头人'?' · 牵头人':''}</option>`).join('')}</select>
          ${button('trySingle','改为单人并核对','wt-secondary')}</div>` : '';
        if(v.auto){
          const sendBtn=$('[data-wt="takeRoute"]');
          sendBtn.textContent=warnings.length?'暂不能发送':issueCount||missed.length?'按当前文字发送':queued?'确认排队 · '+queued+' 单暂存':targets.length?'确认发送 · '+targets.length+' 单':'只发消息';
          sendBtn.disabled=!!warnings.length||!result.routeStamp;
        }
        const modes={headless_cli:'A · 命令行',window_push:'B · 窗口',long_poll:'C · 领单'};
        const title=warnings.length?'请先处理以下提醒':targets.length?'预计创建 '+targets.length+' 个'+(discussion?'讨论任务':'任务'):'只发消息，不新建任务';
        const foc = firstOrderConfirm || null;
        const focHtml = foc ? `<div class="wt-section">
          <h3>首单确认摘要</h3>
          <div class="wt-info"><strong>外部处理：</strong>${esc(foc.externalNotice || '')}</div>
          <div class="wt-info"><strong>权限边界：</strong>${esc(foc.permissions?.label || '默认最少权限（只读）')}</div>
          <div class="wt-info"><strong>文件去向：</strong>${esc(foc.outputDestination || '')}</div>
          ${(foc.materials || []).length ? `<div class="wt-info"><strong>传入材料：</strong>${foc.materials.map(x=>esc(x)).join('、')}</div>` : ''}
          ${(foc.manualSteps || []).map(s=>`<div class="wt-warn">人工步骤：${esc(s)}</div>`).join('')}
        </div>` : '';
        $('#wt-forecast').innerHTML=`<div class="wt-routing">
          <div class="wt-route-top"><strong>${title}</strong><span class="wt-hint">第 ${round} 轮 · ${discussion?'讨论中':'普通发言'}</span></div>
          ${warnings.map(x=>`<div class="wt-warn">${esc(x)}</div>`).join('')}
          ${queued?`<div class="wt-warn">有 ${queued} 单将暂存。恢复后按原设置领取，可能产生费用。${targets.length>queued?'其他成员仍可独立接单。':''}</div>`:''}
          ${reduce}
          ${focHtml}
          ${issueCount?`<h3>${issueCount} 处点名未识别${issueCount>issues.length?'，仅列前 '+issues.length+' 处':''}</h3>`:''}
          ${issues.map((x,i)=>`<div class="wt-issue"><strong>${esc(x.token)}</strong>
            <div class="wt-info">${esc(x.reason.replace('后补派','后修改'))}</div>
            <div class="wt-options">${x.options.map((o,k)=>button('fixMention','改为 @'+esc(o.name),'wt-secondary',`data-idx="${i}-${k}"`)).join('')}</div></div>`).join('')}
          ${missed.map(m=>`<div class="wt-warn">${esc(m.name)} · ${esc(m.reason)}</div>`).join('')}
          ${targets.length?`<h3>${warnings.length?'匹配到的成员':'派单对象'}</h3>`:''}
          ${targets.map(t=>`<div class="wt-person"><div class="wt-route-top"><strong>${esc(t.name)}</strong>
            <span class="wt-mode">${esc(modes[t.mode]||'待确认')}</span></div><div class="wt-info">${esc(t.reason)}</div>
            ${t.waits?`<div class="wt-warn">需要等待 · ${esc(t.waits)}</div>`:''}</div>`).join('')}
          <div class="wt-info">仅预估本条消息直接产生的任务。能否执行取决于发送时的权限、额度和成员在线情况。</div>
        </div>`;
      }catch(e){
        if(!active(v))return;
        $('#wt-forecast').textContent='检查未完成，请稍后重试。';
        message(v,e.message);
        a.error(e,v.context);
      }finally{if(active(v))setBusy(v,false);}
    }
    function dirty(v) {
      return (v.tab==='route' && $('#wt-proposal') && $('#wt-proposal').value!==v.origin?.text) ||
             (v.editor && ($('#wt-name')?.value!==(v.editor.title||'') || $('#wt-text')?.value!==(v.editor.text||''))) ||
             ($('#wt-combined') && $('#wt-combined').value!==combined(v));
    }
    function canLeave(v) {
      if(v.writing) {message(v,'正在保存，请稍候。');return false;}
      return !dirty(v) || confirm('放弃这次尚未保存的编辑？');
    }
    function fill(v, text, version) {
      if(!active(v)) return;
      if(!text.trim()) throw Error('请先输入正文');
      if(text.length>20000) throw Error('合计超过 20000 字，请缩短后再填入。');
      a.set(v.context,text,version);
      close();
      a.focus(v.context);
    }
    async function change(v, action, fields, rid=v.context.rid) {
      const result = await a.change(rid, {operationId:a.op(),action,...fields});
      a.refresh();
      return result;
    }
    async function mark(v,rows,seen) {
      const groups=new Map();
      for(const {roomId,id,revision} of rows) {
        if(!groups.has(roomId)) groups.set(roomId,[]);
        groups.get(roomId).push({id,revision});
      }
      let done=0;
      for(const [rid,items] of groups) {
        if(!active(v)) return;
        try {
          await change(v,'mark',{items,seen},rid);
          done+=items.length;
        } catch(e) {
          if(!done) throw e;
          return load(v,`已标记 ${done} 项，其他空间请核对后重试。`);
        }
      }
      if(v.onlyNew) v.trail=[''];
      return load(v, seen?`已标为已看 ${done} 项`:'已设为未看');
    }
    async function action(v,el) {
      const {wt,id,idx}=el.dataset;
      const d=v.data?.draft, item=v.data?.items?.find(i=>i.id===id);
      const c=v.context;
      if(wt==='close') { if(canLeave(v)) close(); return; }
      if(wt==='refresh') { if(canLeave(v)) {v.trail=[''];await load(v);} return; }
      if(!v.data) return;
      message(v,'');
      if(wt==='forecast')return forecast(v);
      if(wt==='trySingle' || wt==='undoSingle'){
        const field=$('#wt-proposal');
        if (wt==='undoSingle') {
          if (!v.single) return;
          field.value=v.single.original;
          v.single=null;
        } else {
          const target=v.plan?.singleOptions?.[Number($('#wt-solo')?.value)];
          const original=field.value;
          if (!target || !/^\s*[@＠](?:all|全体|所有人)(?=[\s，,。:：、!?！？]|$)/i.test(original)) {
            throw Error('群呼已变化，请重新检查。');
          }
          v.single={id:target.id,original,saved:v.plan.targets.length-1};
          field.value=original.replace(/^(\s*)[@＠](?:all|全体|所有人)/i,(_,ws)=>ws+'@'+target.name);
        }
        await forecast(v);
        if (active(v) && !v.plan && v.single) {
          field.value=v.single.original;
          v.single=null;
          resetForecast(v);
          message(v,'未能核对单人派单，已保留原文。');
        }
        return;
      }
      if(wt==='fixMention'){
        const [i,k]=idx.split('-').map(Number),field=$('#wt-proposal');
        const issue=v.plan?.issues?.[i],chosen=issue?.options?.[k];
        if(!chosen||field.value.split(issue.token).length!==2)throw Error('内容已变化，请重新检查。');
        field.value=field.value.replace(issue.token,()=>chosen.replacement);
        await forecast(v);
        if(active(v)&&v.plan)message(v,v.auto?'已修改，请确认派单对象。':'已修改拟发送文字，请核对后填回输入框。');
        return;
      }
      if(wt==='takeRoute'){
        const copy=a.snapshot(c), text=$('#wt-proposal').value;
        if(copy.block||copy.text!==v.origin.text||copy.version!==v.origin.version)throw Error('输入框已变化，请关闭后重新检查。');
        if(v.auto){
          if(!v.plan?.routeStamp||v.plan.warnings.length||!text.trim()||text.length>20000)return;
          if((v.plan.issueCount||v.plan.missed.length)&&!confirm('仍有点名不会派出。是否只按已列出的结果发送？'))return;
          a.set(c,text,copy.version);
          close();
          return a.submit(v.plan.routeStamp);
        }
        if(text===copy.text){close();a.focus(c);return;}
        if(v.single && !v.plan?.routeStamp)throw Error('请先重新核对本次收件人。');
        fill(v,text,copy.version);
        if (v.single) routes.set(c.rid,{text:text.trim(),stamp:v.plan.routeStamp});
        return;
      }
      switch(wt) {
        case 'tab': if(!canLeave(v))return; v.q=''; v.tab=id; v.editor=null; return render(v);
        case 'back': if(canLeave(v)) {v.editor=null;render(v);}return;
        case 'pick': {
          if(v.selected.has(id)) v.selected.delete(id);
          else {
            const x = [...library,...v.data.cards,...v.data.recent].find(t=>t.id===id);
            if(!x) return;
            if([...v.selected.values()].some(i=>i.text===x.text)) throw Error('这个内容已经选过');
            v.selected.set(id,x);
            if(combined(v).length>20000) { v.selected.delete(id);throw Error('组合长度不能超过 20000 字'); }
          }
          const selected=v.selected.has(id);
          el.setAttribute('aria-pressed',String(selected));
          el.closest('.wt-card').classList.toggle('wt-picked',selected);
          el.querySelector('.wt-box').innerHTML=selected?ico('check'):'';
          renderSelection(v);return;
        }
        case 'clear':v.selected.clear(); renderCards(v);return;
        case 'preview':preview(v);return;
        case 'apply': {
          const add=$('#wt-combined').value.trim();
          if(!add) throw Error('请先输入需要追加的内容');
          const copy=a.snapshot(c);
          fill(v,copy.text+(copy.text.trim()?'\n\n':'')+add,copy.version);return;
        }
        case 'add': edit(v,{});return;
        case 'edit':edit(v,v.data.cards.find(x=>x.id===id));return;
        case 'collect':edit(v,{text:v.data.recent.find(x=>x.id===id).text});return;
        case 'fromInput': {
          const copy=a.snapshot(c);
          if(!copy.text.trim()) throw Error('当前输入框为空');
          if(copy.text.length>4000) throw Error('指令最多 4000 字，请先缩短正文');
          if(!$('#wt-text').value || confirm('用输入框的文字替换当前编辑内容？')) $('#wt-text').value=copy.text;
          return;
        }
        case 'jump': close(); await a.jump(item);return;
        case 'prev': v.trail.pop();return load(v);
        case 'next': v.trail.push(v.data.next);return load(v);
        case 'filter':v.onlyNew=!!Number(idx);v.trail=[''];return load(v);
      }
      setBusy(v,true);
      v.writing=true;
      try {
        if(wt==='mark') return await mark(v,[item],!item.seen);
        if(wt==='markPage') return await mark(v,v.data.items.filter(i=>i.canMark&&!i.seen),true);
        if(wt==='save'||wt==='remove') {
          const remove=wt==='remove';
          if(remove&&!confirm('从本空间的电脑和手机删除这条指令？')) return;
          const {id='',version=''}=v.editor;
          const fields=remove?{}:{title:$('#wt-name').value.trim(),text:$('#wt-text').value.trim()};
          if(!remove&&(!fields.title||!fields.text)) throw Error('请填写名称和正文');
          await change(v,remove?'deleteCard':'saveCard',{id,version,...fields});
          if(!active(v))return;
          v.q='';v.tab='cards';v.selected.delete(id);
          return await load(v, remove?'已删除指令':'指令已保存，未发送');
        }
        const copy=a.snapshot(c);
        if(copy.block) throw Error(copy.block);
        if (copy.hasPicks && ['stash','receive','dropLocal'].includes(wt))
          throw Error('接力只共享文字。本次依据留在本机，请先移除选中的依据。');
        if (wt==='stash') {
          if(d && copy.version && d.version!==copy.version) throw Error('接力版本已改变，请刷新核对');
          if(d && (!copy.version || d.round!==v.data.round) && !confirm('请确认已核对已有共享稿。用当前文字更新为本轮的接力草稿？')) return;
          const saved=await change(v,'saveDraft',{version:d?.version||'',text:copy.text});
          if(!active(v))return;
          const now=a.snapshot(c);
          if(copy.text!==now.text || copy.version!==now.version) {
            return await load(v,'已保存上一份文字。你后来的编辑已保留，请核对。');
          }
          a.set(c,copy.text,saved.version);
          return await load(v,'已存到电脑，另一端可接手。尚未发送。');
        }
        if (wt==='receive') {
          if(copy.text.trim() && copy.text.trim()!==d.text.trim())
            throw Error('输入框已有不同的草稿，请先保存或处理。现有文字未被覆盖。');
          const latest=await a.read(c.rid);
          if(!active(v))return;
          if(d.version!==latest.draft?.version) return await load(v,'共享稿已更新，请重新核对。');
          const now=a.snapshot(c);
          if(copy.text!==now.text||copy.version!==now.version||now.block) throw Error('输入框已有变化，请重新核对。');
          fill(v,d.text,d.version);return;
        }
        if(wt==='dropLocal') {
          if(confirm('清空本机输入框中的接力文字？未保存的修改会丢失，电脑上的共享稿保留。')) {
            a.set(c,'','');render(v);
          }
          return;
        }
        if(wt==='deleteDraft') {
          if(!confirm('删除电脑上的共享稿？其他端取出的这版草稿将无法再发送。'))return;
          await change(v,'deleteDraft',{version:d.version});
          if(!active(v))return;
          if(copy.version===d.version && a.snapshot(c).version===copy.version) a.set(c,a.snapshot(c).text,'');
          await load(v,'已删除共享稿，当前输入框文字保留。');
        }
      } finally {
        v.writing=false;
        if(active(v))setBusy(v,false);
      }
    }
    dlg.addEventListener('click',e=>{
      const v=view,el=e.target.closest('[data-wt]');
      if(!el||!active(v)||(v.busy&&el.dataset.wt!=='close'))return;
      action(v,el).catch(err=>{
        if(active(v)){message(v,err.message);a.error(err,v.context);}
        else if(el.dataset.wt==='jump')a.error(err,v.context);
      });
    });
    dlg.addEventListener('input',e=>{
      if(!active(view)||e.target.id!=='wt-find')return;
      view.q=e.target.value;renderCards(view);
    });
    dlg.addEventListener('change',e=>{
      if(!active(view)||e.target.id!=='wt-room')return;
      view.filter=e.target.value;view.trail=[''];load(view);
    });
    dlg.addEventListener('keydown',e=>e.stopPropagation());
    dlg.addEventListener('cancel',e=>{
      e.preventDefault();
      if(active(view)&&canLeave(view))close();
    });
    return {review:()=>start(false,'route',true),compose:(tab='cards')=>start(false,tab),feed:()=>start(true,'feed'),
      close,takeCheckedRoute,showBroadcast,check:()=>active(view),isOpen:()=>dlg.open};
  }
};

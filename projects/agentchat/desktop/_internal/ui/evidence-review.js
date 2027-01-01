/* Links reference retained positions. Only the server decides which confirmations still apply. */
function initEvidenceReview(root, room, artifacts, focusLink='') {
  const route = 'artifacts/review-links';
  const candidates = artifacts.filter(a => a.dirId !== '@delivery' && /\.(docx|xlsx|txt|md)$/i.test(a.path));
  const find = selector => root.querySelector(selector);
  const btn = (op, title, index = '') => `<button type="button" data-review="${op}" data-index="${index}">${title}</button>`;
  const statuses = {review:'待复核', blocked:'待定位', retained:'原意见沿用', confirmed:'已确认', archived:'已停用'};
  const point = p => p ? `<div class="ev-point">
    <b>${esc(p.file)} · ${esc(p.key)}</b>
    <div class="wb-meta">${esc(p.location)} · ${esc(p.sha256.slice(0,10))}</div>
    ${p.value ? `<span>核对值　<strong>${esc(p.value)} ${esc(p.unit)}</strong></span>` : ''}
    <div class="ev-quote">${esc(p.quote)}</div>
    ${p.formula ? `<code>=${esc(p.formula)}（只读缓存）</code>` : ''}</div>` : '<p>当前无法核实</p>';
  const pair = data => `<div class="ev-pair"><div><small>依据</small>${point(data.source)}</div><div><small>成果</small>${point(data.target)}</div></div>`;
  let data, rows = [], filter = 'pending', serial = 0;
  const live = () => root.isConnected && wbState.artifactRoom === room;
  root.innerHTML = `<div class="ev-top"><strong>材料回查</strong><span role="status" class="wb-meta">正在核对已关联的依据…</span>
    ${btn('new','新增依据')}${btn('suggest','依据推荐')}${btn('impact','影响与未覆盖')}${btn('swap','补充材料')}${btn('reload','刷新')}</div><div class="ev-editor"></div><div class="ev-list"></div>`;
  const status = find('[role=status]');
  const editor = find('.ev-editor');
  const list = find('.ev-list');
  const error = err => {status.textContent = err.message;};
  const pendingRow = row => ['review','blocked'].includes(row.status);
  const ready = row => pendingRow(row) && !row.waitingOn?.length;
  function changedFields(row) {
    if (!pendingRow(row)) return '';
    const lines = [];
    for (const [side,title] of [['source','依据'],['target','成果']]) {
      const a = row.previous[side], b = row.current[side];
      if (!b) {
        lines.push(`<p><b>${title}待定位</b>　上次在 ${esc(a.file)} · ${esc(a.key)}</p>`);
        continue;
      }
      for (const [key,label] of [['value','数值'],['unit','单位'],['currency','币种'],['scope','口径'],['header','表头'],['rowLabel','行名'],['formula','公式'],['numFmt','格式']]) {
        if ((a[key] || '') === (b[key] || '')) continue;
        const show = v => v === '' || v == null ? '未识别' : String(v);
        lines.push(`<p><b>${title}${label}</b>　<span>${esc(show(a[key]))}</span> → <strong>${esc(show(b[key]))}</strong></p>`);
      }
    }
    return lines.length ? `<div class="ev-delta"><small>上次确认 → 本次留存</small>${lines.join('')}</div>` : '';
  }
  function dependencies(row) {
    if (!pendingRow(row)) return '';
    const ids = row.waitingOn?.length ? row.waitingOn : row.affects;
    if (!ids?.length) return '';
    const links = ids.map(id => {
      const i = rows.findIndex(other => other.previous.id === id);
      if (i < 0) return '';
      const p = rows[i].previous;
      return btn('locate',esc(p.field+' · '+p.target.file+' '+p.target.key),i);
    }).join('');
    const label = row.waitingOn?.length ? '先核对上游' : '直接影响';
    return `<div class="wb-actions ev-deps"><b>${label} ${ids.length} 处</b>${links}</div>`;
  }
  function draw() {
    const pending = data.pending;
    status.textContent = data.items.length ? `${pending} 处待复核，${data.items.length-pending} 处可沿用` : '关联原文和成果位置，换版后只查变化。';
    const first = data.items.filter(ready).length;
    if (filter === 'first' && !first) filter = 'pending';
    rows = filter === 'history' ? data.archived.map(previous => ({previous,status:'archived'})) :
      data.items.filter(r => filter === 'all' || (filter === 'first' ? ready(r) : pendingRow(r)));
    list.innerHTML = (!data.items.length && !data.archived.length) ? '' : `<div class="wb-actions ev-tabs">
      ${[['pending','待复核 '+pending],...(first && first<pending ? [['first','优先处理 '+first]] : []),['all','全部 '+data.items.length],['history','已停用 '+data.archived.length]]
        .map(([k,title])=>`<button type="button" data-review="filter" data-mode="${k}" aria-pressed="${k === filter}">${title}</button>`).join('')}
      <span class="wb-meta">仅检查已关联位置。原确认记录始终保留。</span></div>
      ${rows.map((r,i) => {
        const p = r.previous, archived = r.status === 'archived';
        return `<article class="ev-card" data-index="${i}" tabindex="-1" data-status="${r.status}">
          <div class="wb-actions"><b>${esc(p.field)}</b><span class="ev-status">${statuses[r.status]}</span>
          <span class="wb-meta">${esc(p.basis)}</span></div>
          ${r.reasons?.length ? `<p class="ev-reason">${esc(r.reasons.join('，'))}</p>` : ''}
          ${r.feedback?`<div class="ev-feedback"><b>手机复核意见 #${Number(r.feedback.seq)}</b> · ${esc(wbWhen(r.feedback.at))}
            ${r.feedback.current?'':' · 材料或关联已更新，仅作历史参考'}<p>${esc(r.feedback.note)}</p>
            ${r.feedback.resolution?`<div class="wb-meta">整改追踪：<strong>${esc(r.feedback.resolution.issueNo)} · ${esc(r.feedback.resolution.statusLabel)}</strong> · ${esc(r.feedback.resolution.conclusion)}${r.feedback.resolution.evidenceVersionId?' · 证据版本 '+esc(r.feedback.resolution.evidenceVersionId.slice(-8)):''}</div>`:''}
            <div class="wb-actions">${r.feedback.readAt?'<span>已阅</span>':wbBtn('查看未读意见','read-notes',room)}
              <button type="button" data-review="to-issue" data-index="${i}" data-fb-seq="${Number(r.feedback.seq)}">${r.feedback.resolution?'查看整改项':'转为整改项'}</button>
            </div></div>`:''}
          ${dependencies(r)}${changedFields(r)}
          ${pair(archived?p:r.current)}
          <div class="wb-actions">
            ${archived?'':btn('edit','复核这处',i)}${btn('history','查看原意见',i)}
            ${archived?'':btn('retire','停用关联',i)}
            <span class="wb-meta">${esc(wbWhen(p.at))} · 记录 #${p.seq}</span>
          </div><div class="ev-history"></div></article>`;
      }).join('') || `<p class="wb-meta">${filter==='pending'?'当前没有待复核的关联。':'没有这类记录。'}</p>`}`;
  }
  async function refresh() {
    const ticket = ++serial;
    const next = await wbGet(route, {room});
    if (!live() || ticket !== serial) return;
    data = next;
    if (focusLink) filter = data.archived.some(p=>p.id===focusLink) ? 'history' : 'all';
    draw();
    if (focusLink) {
      const index=rows.findIndex(r=>r.previous.id===focusLink);
      const element=list.querySelector('article[data-index="'+index+'"]');
      if (element) {
        element.focus({preventScroll:true});
        element.scrollIntoView({block:'center'});
        if (filter==='history') element.querySelector('[data-review=history]')?.click();
      } else status.textContent="这处关联已变化，请重新核对。";
      focusLink='';
    }
  }
  function swap() {
    const linked = new Map();
    for (const {previous:p} of data?.items || []) {
      const doc = p.replacement || p.source;
      const old = linked.get(doc.artifactId);
      linked.set(doc.artifactId,{...doc,count:(old?.count || 0)+1});
    }
    if (!linked.size) return error(Error('请先关联依据和成果，再切换到另存的新文件。'));
    editor.innerHTML = `<form class="wb-form ev-swap">
      <div class="ev-top"><strong>补充材料另存为新文件</strong>${btn('cancel','取消')}</div>
      <div class="wb-meta">同一文件重新登记会自动回查。另存为新文件时，在这里切换该依据的全部在用关联。</div>
      <div class="ev-pair">
        <label>原依据<select name="sourceArtifactId">${[...linked].map(([id,x])=>
          `<option value="${esc(id)}">${esc(x.file)} · ${x.count} 处 · ${esc(id.slice(-8))}</option>`).join('')}</select></label>
        <label>替代文件<select name="replacementVersionId" required></select></label></div>
      <div class="wb-actions"><button type="submit">预览补件影响</button></div>
      </form><div class="ev-error" role="alert"></div><div class="ev-preview"></div>`;
    const form=editor.querySelector('form'), source=form.elements.sourceArtifactId;
    const pick=form.elements.replacementVersionId;
    const warning=editor.querySelector('[role=alert]'), preview=editor.querySelector('.ev-preview');
    let generation=0;
    form.oninput=()=>{generation++; preview.replaceChildren(); warning.textContent='';};
    source.onchange=()=>{
      pick.replaceChildren(new Option('请选择已登记的补件',''),...candidates.filter(a=>a.id!==source.value)
        .map(a=>new Option(a.path+' · '+a.currentVersionId.slice(-8),a.currentVersionId)));
    };
    source.onchange();
    form.onsubmit=async e=>{
      e.preventDefault();
      const valid=++generation;
      preview.replaceChildren();
      warning.textContent='';
      const body={roomId:room,sourceArtifactId:source.value,replacementVersionId:pick.value};
      try {
        const res=await wbPost(route,{...body,action:'previewSwap'});
        if (!form.isConnected || generation!==valid) return;
        preview.innerHTML=`<strong>直接关联 ${res.items.length} 处，${res.pending} 处待复核，${res.items.length-res.pending} 处可沿用</strong>
          ${res.items.map(r=>`<article class="ev-card" data-status="${r.status}">
            <strong>${esc(r.previous.field)} · ${esc(r.previous.target.file)} · ${esc(r.previous.target.key)}</strong>
            <span class="ev-status">${statuses[r.status]}</span>
            <div class="ev-pair"><div><small>上次确认</small>${point(r.previous.source)}</div>
              <div><small>本次补件</small>${point(r.current.source)}</div></div>
            ${r.reasons.length?`<p class="ev-reason">${esc(r.reasons.join('，'))}</p>`:''}</article>`).join('')}
          <form class="wb-form"><label>补件说明<input name="note" required maxlength="500" placeholder="说明补件与原依据的关系"></label>
            <label><span><input type="checkbox" name="reviewed" required> 我已核实替代关系及可沿用项。待复核项核完前不得用于交付。</span></label>
            <div class="wb-actions"><button type="submit">采用补件并回查</button>${btn('cancel','取消')}</div>
          </form>`;
        preview.scrollIntoView({block:'start'});
        const confirm=preview.querySelector('form'), requestId=crypto.randomUUID();
        confirm.onsubmit=async event=>{
          event.preventDefault();
          const button=confirm.querySelector('button[type=submit]');
          button.disabled=true;
          try {
            await wbPost(route,{...body,action:'supplement',stamp:res.stamp,requestId,reviewed:true,note:confirm.elements.note.value});
            if (!confirm.isConnected) return;
            editor.replaceChildren();
            filter=res.pending?'pending':'all';
            await refresh();
            root.scrollIntoView({block:'start'});
            toast('已采用补件，原意见仍可查');
          } catch (err) {warning.textContent=err.message;warning.scrollIntoView({block:'nearest'});button.disabled=false;}
        };
      } catch (err) {if (valid===generation) warning.textContent=err.message;}
    };
    editor.scrollIntoView({block:'nearest'});
  }
  function edit(prev) {
    if (candidates.length < 2) return error(Error('请先登记依据和成果两份文件。支持 Word、Excel、Markdown 和文本。'));
    const options = candidates.map(a=>`<option value="${esc(a.currentVersionId)}">${esc(a.path)} · ${esc(a.currentVersionId.slice(-8))}</option>`).join('');
    editor.innerHTML = `<form class="wb-form ev-form">
      <div class="ev-top"><strong>${prev?'重新核对':'关联依据与成果'}</strong>${btn('cancel','取消')}</div>
      ${prev?`<details><summary>查看原依据、成果和意见</summary>${pair(prev)}<p>${esc(prev.note)}</p></details>`:''}
      <div class="ev-pair">
      ${[['source','依据'],['target','成果']].map(([side,title])=>`<div>
        <label>${title}文件<select name="${side}VersionId">${options}</select></label>
        <label>查找位置<input name="${side}Filter" type="search" placeholder="输入段落、单元格或原文"></label>
        <label>${title}位置<select name="${side}Key" required></select></label>
        <div class="wb-meta" id="ev-${side}-hint"></div></div>`).join('')}</div>
      <div class="ev-pair"><label>核对字段<input name="field" required maxlength="80" placeholder="例如 总投资"></label>
        <label>采用口径<input name="basis" required maxlength="300" placeholder="例如 二期，含税，万元"></label></div>
      <div class="wb-actions"><button type="submit">预览两处原文</button></div>
      </form><div class="ev-error" role="alert"></div><div class="ev-preview"></div>`;
    const form = editor.querySelector('form');
    const get = name => form.elements.namedItem(name);
    const preview = editor.querySelector('.ev-preview'), warning = editor.querySelector('[role=alert]');
    let generation = 0;
    form.oninput = () => {generation++; preview.replaceChildren(); warning.textContent = '';};
    get('field').value = prev?.field || '';
    get('basis').value = prev?.basis || '';
    for (const side of ['source','target']) {
      const pick = get(side+'VersionId'), key = get(side+'Key'), query = get(side+'Filter');
      const hint = editor.querySelector('#ev-'+side+'-hint');
      const bound = side==='source' && prev?.replacement ? prev.replacement : prev?.[side];
      const preferred = prev ? candidates.find(a=>a.id === bound.artifactId) :
        candidates.find(a=>side==='source'?/\.xlsx$/i.test(a.path):!/\.xlsx$/i.test(a.path));
      pick.value = (preferred || candidates[side==='source'?0:1]).currentVersionId;
      pick.disabled = !!prev;
      let items = [], revision = 0;
      function populate() {
        const term = query.value.trim().toLowerCase();
        const found = items.filter(([k,[label,text]]) => !term || (k+' '+label+' '+text).toLowerCase().includes(term));
        const chosen = found.find(([k])=>k === (key.value || prev?.[side].key));
        const show = found.slice(0,200);
        if (chosen && !show.includes(chosen)) show.unshift(chosen);
        key.replaceChildren(new Option('请选择位置',''),...show.map(([k,[label,text]])=>new Option(k+' · '+label+' · '+text.slice(0,60),k)));
        key.value = chosen?.[0] || '';
        hint.textContent = found.length > 200 ? '仅列前 200 处，请输入关键词缩小范围。' : `${found.length} 处可选`;
      }
      query.oninput = populate;
      pick.onchange = async () => {
        const ticket = ++revision;
        query.value = ''; items = []; key.replaceChildren(); hint.textContent = '读取中…';
        try {
          const doc = await wbGet('artifacts/content', {room,versionId:pick.value});
          if (!form.isConnected || ticket !== revision) return;
          items = Object.entries(doc.items).filter(([,v])=>v[1].trim());
          populate();
        } catch (err) {if (ticket===revision) hint.textContent=err.message;}
      };
      pick.onchange();
    }
    form.onsubmit = async event => {
      event.preventDefault();
      const valid = ++generation;
      warning.textContent = '';
      preview.replaceChildren();
      const body = {roomId:room, id:prev?.id, previousSeq:prev?.seq};
      for (const k of ['field','basis','sourceVersionId','sourceKey','targetVersionId','targetKey']) body[k] = get(k).value;
      try {
        const res = await wbPost(route, {...body, action:'preview'});
        if (!form.isConnected || generation !== valid) return;
        preview.innerHTML = pair(res.data) + `<p class="ev-reason">${esc([...res.conflicts,...res.cautions].join('，'))}</p>` +
          (res.conflicts.length ? '' : `<form class="wb-form">
          <label>复核意见<input name="note" required maxlength="500" placeholder="写明复核结论或沿用理由"></label>
          <label><span><input type="checkbox" name="reviewed" required> 我已核对两处原文、数值和口径，并复算涉及的公式。</span></label>
          <div class="wb-actions"><button type="submit">确认并留存意见</button><span class="wb-meta">正式交付仍须另行批准成果。</span></div></form>`);
        preview.scrollIntoView({block:'nearest'});
        const decision = preview.querySelector('form');
        if (!decision) return;
        const requestId = crypto.randomUUID();
        decision.onsubmit = async e => {
          e.preventDefault();
          const submit = decision.querySelector('button');
          submit.disabled = true;
          try {
            await wbPost(route, {...body, action:'confirm', note:decision.elements.note.value, reviewed:true, stamp:res.stamp,requestId});
            if (!decision.isConnected) return;
            editor.replaceChildren();
            filter = prev?'pending':'all';
            await refresh();
            toast('复核意见已留存');
          } catch (err) {warning.textContent = err.message; submit.disabled = false;}
        };
      } catch (err) {if (valid===generation) warning.textContent=err.message;}
    };
    editor.scrollIntoView({block:'nearest'});
  }
  root.onclick = async event => {
    const button = event.target.closest('button[data-review]');
    if (!button || !live()) return;
    const op = button.dataset.review, p = rows[Number(button.dataset.index)]?.previous;
    try {
      if (op === 'filter') {filter = button.dataset.mode; draw();}
      if (op === 'locate') {
        const el = list.querySelector('article[data-index="'+Number(button.dataset.index)+'"]');
        el?.focus({preventScroll:true});
        el?.scrollIntoView({block:'center'});
      }
      if (op === 'reload') await openArtifacts(room);
      if (op === 'new') edit();
      if (op === 'suggest') {
        editor.innerHTML = '<p class="wb-meta">正在扫描已登记材料并生成候选依据推荐…</p>';
        const res = await wbGet('project/suggestions', {room});
        if (!live()) return;
        editor.innerHTML = `<div class="wb-form"><div class="ev-top"><strong>依据关联推荐（${res.suggestionCount} 条候选，不静默绑定）</strong>${btn('cancel','关闭')}</div>
          ${res.suggestions.length ? res.suggestions.map(s=>`<article class="ev-card">
            <div class="ev-top"><strong>${esc(s.field)}</strong><span class="ev-status">${s.ambiguous?'多候选/冲突需人工选择':'推荐确认'}</span></div>
            <p class="wb-meta">依据：${esc(s.source.file)} · ${esc(s.source.key)}（${esc(s.source.value)} ${esc(s.source.unit)}） → 成果：${esc(s.target.file)} · ${esc(s.target.key)}</p>
            <p class="wb-meta">匹配理由：${esc(s.matchReasons.join('；'))}</p>
            ${s.conflicts.length?`<p class="ev-reason">口径提示：${esc(s.conflicts.join('；'))}</p>`:''}
            <div class="wb-actions"><button type="button" data-review="reject-sug" data-sa="${esc(s.source.artifactId)}" data-sk="${esc(s.source.key)}" data-ta="${esc(s.target.artifactId)}" data-tk="${esc(s.target.key)}">暂不采用（仍可手动关联）</button></div>
          </article>`).join('') : '<p class="wb-meta">暂无新的候选依据推荐。</p>'}</div>`;
      }
      if (op === 'reject-sug') {
        await wbPost('project/suggestions/reject', {
          roomId: room, sourceArtifactId: button.dataset.sa, sourceKey: button.dataset.sk,
          targetArtifactId: button.dataset.ta, targetKey: button.dataset.tk, reason: '人工暂不采用',
        });
        toast('已忽略该推荐，仍可随时手动关联');
        button.closest('article')?.remove();
      }
      if (op === 'impact') {
        editor.innerHTML = '<p class="wb-meta">正在统计受影响路径、未覆盖附件与缺来源项…</p>';
        const res = await wbGet('project/impact', {room});
        if (!live()) return;
        editor.innerHTML = `<div class="wb-form"><div class="ev-top"><strong>影响清单与未覆盖提示</strong>${btn('cancel','关闭')}</div>
          <p class="wb-meta">总文件 ${res.summary.totalFiles} · 已关联 ${res.summary.linkedCount}（待复核 ${res.summary.pendingReviewCount}） · 未覆盖附件 ${res.summary.uncoveredCount} · 缺来源/不可读 ${res.summary.unreadableOrMissingCount}</p>
          ${res.affectedPaths.length ? `<h4>影响路径</h4>${res.affectedPaths.map(p=>`<p class="ev-reason">${p.hops.map(h=>`${esc(h.sourceFile)}(${esc(h.sourceKey)}) → ${esc(h.targetFile)}(${esc(h.targetKey)})`).join(' → ')}</p>`).join('')}` : ''}
          ${res.uncovered.length ? `<h4>未覆盖附件（尚未核对）</h4>${res.uncovered.map(u=>`<p class="wb-meta">• ${esc(u.file)} — ${esc(u.label)}</p>`).join('')}` : '<p class="wb-meta">当前无未覆盖附件。</p>'}
          ${res.unreadableOrMissing.length ? `<h4>缺来源 / 不可读（绝不判为无变化）</h4>${res.unreadableOrMissing.map(m=>`<p class="ev-reason">• ${esc(m.field||m.file)}：${esc((m.reasons||[]).join('，'))}</p>`).join('')}` : ''}</div>`;
      }
      if (op === 'to-issue') {
        const fbSeq = Number(button.dataset.fbSeq);
        const res = await wbPost('project/feedback-to-issue', {roomId: room, feedbackSeq: fbSeq});
        toast(res.idempotent ? `已关联至整改项 ${res.issue.issueNo}（未重复建单）` : `已转为整改项 ${res.issue.issueNo}`);
        if (live()) await ProjectReview.issue(room,res.issue.id);
      }
      if (op === 'swap') swap();
      if (op === 'cancel') editor.replaceChildren();
      if (op === 'edit') edit(p);
      if (op === 'retire') {
        editor.innerHTML = `<form class="wb-form"><strong>停用「${esc(p.field)}」关联</strong>
          <p>这处依据将不再参与交付前检查。原意见和停用原因仍可追溯。</p>
          <label>停用原因<input name="note" required maxlength="500"></label>
          <div class="wb-actions"><button type="submit">确认停用</button>${btn('cancel','取消')}</div></form>`;
        const id = crypto.randomUUID();
        editor.querySelector('form').onsubmit = async e => {
          e.preventDefault();
          const form = e.target;
          try {
            await wbPost(route,{roomId:room,id:p.id,action:'retire',previousSeq:p.seq,requestId:id,note:form.elements.note.value});
            if (form.isConnected) {editor.replaceChildren(); await refresh();}
          } catch (err) {error(err);}
        };
        editor.scrollIntoView({block:'nearest'});
      }
      if (op === 'history') {
        const box = button.closest('article').querySelector('.ev-history');
        if (box.childElementCount) return box.replaceChildren();
        const {events,feedback=[]} = await wbGet(route,{room,id:p.id});
        if (!live() || !box.isConnected) return;
        const byEvent=new Map();
        for (const f of feedback) {
          if (!byEvent.has(f.reviewSeq)) byEvent.set(f.reviewSeq,[]);
          byEvent.get(f.reviewSeq).push(f);
        }
        box.innerHTML = events.map(r => `<details><summary>${r.action==='retire'?'已停用':r.action==='supplement'?'切换补件':'确认记录'} #${r.seq} · ${esc(wbWhen(r.at))}</summary>
          <p>${esc(r.field)} · ${esc(r.basis)}</p>
          ${r.replacement?`<p>已切换到 ${esc(r.replacement.file)} · ${esc(r.replacement.versionId)}。下列为原确认时引用的位置。</p>`:''}
          ${pair(r)}<p>${esc(r.note)}</p>
          ${(byEvent.get(r.seq)||[]).map(f=>`<div class="ev-feedback"><b>历史手机意见 #${Number(f.seq)}</b> · ${esc(wbWhen(f.at))} · ${f.readAt?'已阅':'未读'}<p>${esc(f.note)}</p></div>`).join('')}
          </details>`).join('');
        box.querySelector('details').open = true;
      }
    } catch (err) {error(err);}
  };
  refresh().catch(error);
}

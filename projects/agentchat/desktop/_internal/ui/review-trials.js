/* Three completed runs. The offline file contains only the anonymous packet. */
function initReviewTrials(root, room, artifacts) {
  const route = 'artifacts/review-trials';
  const panel = root.querySelector('.trial-body');
  const status = root.querySelector('[role=status]');
  const live = () => root.isConnected && wbState.artifactRoom === room;
  const groups = [['single','单助手'],['pair','主笔加独立复核'],['parallel','多人并行']];
  const files = artifacts.filter(a=>a.dirId!=='@delivery' && /\.(docx|xlsx|txt|md)$/i.test(a.path));
  const button = (op,title,key='')=>`<button type="button" data-trial="${op}" data-id="${esc(key)}">${esc(title)}</button>`;
  const back = button('list','返回列表');
  let ticket = 0, current;
  const fail = err=>{status.textContent = err.message;};
  function display(html) {
    status.textContent = '';
    panel.innerHTML = html;
    root.scrollIntoView({block:'start'});
  }
  async function load(id='') {
    const generation = ++ticket;
    status.textContent = '正在读取…';
    const data = await wbGet(route, {room,id});
    if (!live() || generation!==ticket) return;
    if (!id) {
      current = null;
      display(`<div class="wb-actions">${button('create','新建盲评')}${button('stratified','分层统计与协作建议')}<span class="wb-meta">比较已有答复，不调用助手或产生费用。</span></div>
        ${data.trials.map(t=>`<article class="ev-top"><strong>${esc(t.prompt)}</strong><span class="wb-meta">${t.taskCategory?esc(t.taskCategory)+' · ':''}${esc(t.rubricVersion||'v1')} · ${esc(wbWhen(t.createdAt))}</span>
        ${button('open',t.gradedAt?'查看对照':'导出或回收评分',t.id)}</article>`).join('')}`);
      return;
    }
    current = data;
    const packet = data.packet;
    const heading = `<div class="ev-top"><strong>${esc(packet.prompt)}</strong><span class="wb-meta">编号 ${esc(id.slice(-8))} · 统一时限 ${packet.limitMinutes} 分钟</span>${back}</div>`;
    const packetView = `<details class="trial-text"><summary>查看共同材料和匿名答复</summary>
      <div class="ev-quote">${esc(packet.material)}</div>
      ${packet.answers.map(a=>`<h4>答复 ${a.label}</h4><div class="ev-quote">${esc(a.text)}</div>`).join('')}</details>`;
    if (data.state==='revealed') {
      display(heading + `<div class="wb-actions">${button('series','同条件对照',id)}
        ${button('reuse','沿用要求新建',id)}</div>` + analysis(data.analysis) + packetView);
    } else {
      display(heading + `<p>请先预览并核实脱敏。只把离线评审表交给未参与分组的评审人。表内包含共同材料和三份答复的正文，不含映射路径、费用或分组表。</p>
        ${packetView}
        <div class="wb-form"><label>离线评审表保存目录<input id="trial-dest" placeholder="输入本机已有文件夹的完整路径"></label>
          <div class="wb-actions">${button('pick','选择文件夹')}${button('local','保存到文件夹')}
            ${window.pywebview?'':button('save','浏览器下载评审表')}</div>
          <span class="trial-saved wb-meta" role="status"></span></div>
        <label class="trial-input">收回评分文件（JSON）<input type="file" accept=".json" id="trial-import"></label>
        <div class="trial-check"></div>`);
      panel.querySelector('#trial-import').onchange = receive;
    }
  }
  function create(protocol=null) {
    ++ticket;
    const options = docs => '<option value="">请选择留存文件</option>'+docs.map(a=>
      `<option value="${esc(a.currentVersionId)}">${esc(a.path)} · ${esc(a.currentVersionId.slice(-8))}</option>`).join('');
    display(`<div class="ev-top"><strong>同一份脱敏材料 · 三组答复</strong>${back}</div>
      <p>请先在本空间登记共同材料和三份不同文件。正文中的作者、分组和单位名称需自行移除。评审人仅看到共同材料、任务要求、时限和打乱顺序的答复。</p>
      <form class="wb-form trial-create">
        <label>任务要求<input name="prompt" maxlength="500" required placeholder="例如 核对概算并定位漏项"></label>
        <div class="ev-pair"><label>共同材料<select name="sourceVersionId" required>${options(files)}</select></label>
        <label>各组用时上限（分钟）<input type="number" name="limitMinutes" min="1" max="1440" required></label></div>
        <div class="ev-pair"><label>任务类别（可选，用于分层统计）<select name="taskCategory"><option value="">未分类</option><option value="amount">金额核对</option><option value="contract">合同条款</option><option value="cross_table">跨表勾稽</option><option value="general">综合复核</option></select></label>
        <label>评分规则版本<input name="rubricVersion" maxlength="40" value="v1" placeholder="v1"></label></div>
        <label>预设关键问题编号（可选，每行一项）<textarea name="critical" rows="3" maxlength="16200" placeholder="按共同编号规则填写，例如 工程费、预备费分两行填写"></textarea></label>
        <small>创建后锁定，评分前不展示清单。请事先约定编号规则，揭示后按编号精确核对共同漏项。清单外的有效发现仍单列计入。</small>
        <label>统一计费口径<input name="billing" maxlength="240" required placeholder="例如 仅本轮实际推理费用，含重试，不含人工"></label>
        <small>只填已知金额。若还有费用未计入，请同时注明原因。费用不全的组别不计算费用差和每项增量成本。</small>
        ${groups.map(([k,n])=>`<div class="trial-group"><strong>${n}</strong>
          <label>答复文件<select name="${k}File" required>${options(files.filter(f=>!/\.xlsx$/i.test(f.path)))}</select></label>
          <div class="ev-pair"><label>费用（元，未知留空）<input inputmode="decimal" name="${k}Cost" maxlength="16" placeholder="0.00"></label>
          <label>未计费用或未知原因<input name="${k}Unknown" maxlength="240"></label></div></div>`).join('')}
        <label><span><input type="checkbox" required> 已完成脱敏，并核实三组使用相同材料、任务要求、时间上限与计费口径。</span></label>
        <div class="wb-actions"><button type="submit">打乱顺序并生成盲评</button></div></form>`);
    const form = panel.querySelector('form');
    if (protocol) {
      // Copy the instructions only. Each round needs independent evidence and confirmation.
      form.elements.prompt.value=protocol.packet.prompt;
      form.elements.limitMinutes.value=protocol.packet.limitMinutes;
      form.elements.billing.value=protocol.analysis.billing;
      const notice=document.createElement('p');
      notice.className='wb-meta';
      notice.textContent='已带入要求、时限和计费口径。请重新选材料、填本轮费用并核实关键项。';
      form.prepend(notice);
    }
    const requestId = crypto.randomUUID();
    form.onsubmit = async e => {
      e.preventDefault();
      const values = Object.fromEntries(new FormData(form));
      const submissions = Object.fromEntries(groups.map(([k])=>[k,{
        versionId:values[k+'File'],cost:values[k+'Cost'].trim()||null,unmeasured:values[k+'Unknown']
      }]));
      const save = form.querySelector('button[type=submit]');
      save.disabled = true;
      try {
        const res = await wbPost(route,{roomId:room,action:'create',requestId,attested:true,submissions,
          critical:values.critical.split(/\r?\n/).map(v=>v.trim()).filter(Boolean),
          taskCategory:(values.taskCategory||'').trim(),
          rubricVersion:(values.rubricVersion||'').trim()||'v1',
          prompt:values.prompt,billing:values.billing,limitMinutes:Number(values.limitMinutes),sourceVersionId:values.sourceVersionId});
        if (form.isConnected) await load(res.id);
      } catch (err) {fail(err); save.disabled=false;}
    };
  }
  async function series(id) {
    if (!current?.analysis || current.packet.id!==id) return;
    const snapshot=current, generation=++ticket;
    const report=await wbGet(route,{room,id,comparison:1});
    if (!live() || ticket!==generation || current!==snapshot) return;
    const money=x=>x==null?'未知':'¥'+esc(x);
    const signed=x=>(Number(x)>0?'+':'')+esc(x);
    const seconds=x=>Number(x)===Number(Number(x).toFixed(2)) ? signed(x) : '约 '+signed(Number(x).toFixed(2));
    const missed=report.rounds.find(r=>r.allMissed);
    const round=n=>n+' 份';
    const protocol=snapshot.packet;
    const details=report.groups.map((g,i)=>`<section class="trial-result">
      <h4>${esc(g.name)}</h4>
      <div><strong>${g.valid} 项有效</strong> · ${g.repeats} 条重复 · ${g.invalid} 条无效</div>
      ${i ? `<p>新增 ${g.additional} 项 · 遗漏 ${g.missed} 项<br>净增 ${signed(g.net)} 项</p>
        <p class="wb-meta">${round(g.addedRounds)}有新增 · ${round(g.lostRounds)}有遗漏</p>`:'<p>单助手为比较基准</p>'}
      ${report.critical ? `<p>按项命中 ${g.criticalFound}/${g.criticalDenominator}（${esc(g.criticalItemHitRate??'0.00')}%）<br>按轮平均 ${esc(g.criticalRoundAvgRate??'0.00')}% · 关键漏项 ${g.criticalMissed} 项${i ? `<br>多发现 ${g.criticalAdditional} 项 · 少发现 ${g.criticalLost} 项`:''}</p>`:''}
      <p>人工复核 ${g.seconds} 秒${i?` · 相差 ${signed(g.deltaSeconds)} 秒`:''}</p>
      ${i && g.additional ? `<p>每新增一项 · 相差 ${seconds(g.secondsPerAdditional)} 秒</p>`:''}
      <div class="trial-pricing"><b>${round(report.priced)}费用完整</b>
        <p>合计 ${money(g.totalCost)}${i ? ` · 差额 ${money(g.deltaCost)}`:''}</p>
        ${i&&report.priced ? (g.pricedGains?`<p>其中新增 ${g.pricedGains} 项<br>每新增一项相差 ${money(g.costPerAdditional)}</p>`:'<p>其中无新增，未计算单位增量</p>'):''}
      </div>
    </section>`).join('');
    display(`<section class="trial-series">
      <div class="ev-top"><strong>同条件对照</strong>${button('open','返回本轮',id)}${button('reuse','沿用要求新建',id)}</div>
      <p>${esc(protocol.prompt)} · ${protocol.limitMinutes} 分钟 · ${esc(snapshot.analysis.billing)}${report.taskCategory?' · 类别 '+esc(report.taskCategory):''} · 规则 ${esc(report.rubricVersion||'v1')}</p>
      <p><b>纳入 ${round(report.included)}材料</b> · ${report.matched} 轮已评分 · 合并 ${report.repeated} 轮重复 · ${round(report.priced)}费用完整${report.pricingCoverage?`（计费覆盖率 ${esc(report.pricingCoverage.rate)}%）`:''}</p>
      ${missed?`<div class="wb-actions"><strong>三组共同漏掉 ${report.allMissed} 项预设关键问题${report.criticalDenominator?`（总分母 ${report.criticalDenominator}）`:''}</strong>
        ${button("open","查看漏项所在轮次",missed.id)}</div>`:`<p class="trial-conclusion">${esc(report.guidance)}</p>`}
      <div class="trial-grid">${details}</div>
      <div class="wb-meta">按项命中率反映“总共找出多少关键问题”，按轮平均反映“平均每份材料做得怎样”。问题按每份材料分别去重。费用只比较三组都完整的同一批材料，不会自动调整派单。</div>
      <details class="trial-text"><summary>查看样本、每轮分母与计算范围</summary>
        <p>只选本空间要求、时限、计费口径、任务类别与评分规则版本相同，并且同样设有或未设关键清单的已评分试验。${report.truncated?'只统计最近 100 轮。':''}
        同一文件的不同修订或同一份提取正文合并处理，取其中最后评分的一轮。条件由组织人填写，结果仅供本批材料复盘。</p>
        ${report.rounds.map(r=>`<div class="ev-top"><span>${esc(wbWhen(r.gradedAt))} · #${esc(r.id.slice(-8))}</span>
          <span>三组有效项 ${r.valid.map(Number).join(' / ')}${r.criticalCount?` · 关键项分母 ${r.criticalCount}（命中 ${(r.criticalFound||[]).join('/')}）`:''} · ${r.priced?'费用完整':'费用不全'}${r.allMissed?' · 共同漏项 '+r.allMissed:''}</span>${button('open','查看该轮',r.id)}</div>`).join('')}
      </details>
    </section>`);
  }
  function analysis(result) {
    const amount = value => value==null?'未知':'¥'+esc(value);
    const signed = value => (Number(value)>0?'+':'')+esc(value);
    const listing = values => values.map(esc).join('、') || '无';
    return `<p class="trial-conclusion">合计发现 ${result.totalDistinct} 个不同的有效问题。${esc(result.recommendation)}</p>
      ${result.criticalCount?`<p class="ev-reason">预设 ${result.criticalCount} 项关键问题 · 三组共同未命中 ${listing(result.allMissed)}</p>`:''}
      <p class="wb-meta">${esc(result.billing)} · 以单助手为基准，按问题编号去重。每项增量按费用或复核时间之差除以新增项数计算，遗漏另列。</p>
      ${result.unknownCosts.length?`<p class="ev-reason">费用不全 · ${listing(result.unknownCosts)}。${result.groups[0].costComplete?'涉及这几组的费用差暂不计算。':'基准费用不全，三组只比较问题和复核时间。'}</p>`:''}
      <div class="trial-grid">${result.groups.map((r,i)=>`<section class="trial-result">
        <h4>${esc(r.name)} · ${r.label}</h4>
        <strong>${r.valid} 项有效</strong><p>${r.repeats} 条重复 · ${r.invalid} 条无效</p>
        ${result.criticalCount?`<p>关键项命中 ${r.criticalFound}/${result.criticalCount}<br>关键漏项 ${listing(r.criticalMissed)}</p>
          ${i?`<p>比基准多查出 ${listing(r.criticalAdditional)}<br>比基准少查出 ${listing(r.criticalLost)}</p>
          ${r.criticalAdditional.length?`<p>每新增一项关键问题<br>${amount(r.costPerCritical)} · ${signed(r.secondsPerCritical)} 秒</p>`:''}`:''}`:''}
        <p>${r.cost!=null && !r.costComplete?'已计部分':'费用'} ${amount(r.cost)}<br>人工复核 ${r.seconds} 秒</p>
        ${i?`<p>新增 ${listing(r.additional)}<br>遗漏 ${listing(r.missed)}<br>净增 ${signed(r.net)} 项</p>
          <p>费用差 ${amount(r.deltaCost)}<br>耗时差 ${signed(r.deltaSeconds)} 秒</p>
          <p>${r.additional.length?`每新增一项<br>${amount(r.costPerAdditional)} · ${signed(r.secondsPerAdditional)} 秒`:'无新增，未计算单位增量'}</p>`
          :`<p>基准问题<br>${listing(r.issues)}</p>`}
        ${r.unmeasured?`<p class="ev-reason">未计费用　${esc(r.unmeasured)}</p>`:''}
        ${r.note?`<p>评审意见　${esc(r.note)}</p>`:''}
        </section>`).join('')}</div>
      <p class="wb-meta">仅反映这一轮样本与人工评分，费用由组织人填写，未自动调整助手或任务分配。</p>
      <details class="trial-text"><summary>查看四份留存文件与摘要</summary>
        ${[result.source,...result.groups.map(g=>g.file)].map(m=>
          `<p>${esc(m.file)} · ${esc(m.versionId)}<br>SHA-256 ${esc(m.sha256)}</p>`).join('')}</details>`;
  }
  async function receive(e) {
    const file = e.target.files[0], data = current;
    const check = panel.querySelector('.trial-check');
    const packet = data.packet;
    check.replaceChildren();
    status.textContent = '';
    if (!file) return;
    try {
      if (file.size>512*1024) throw Error('评分文件超过 512 KiB。');
      const value = JSON.parse(await file.text());
      if (!check.isConnected || e.target.files[0]!==file) return;
      if (value?.id!==packet.id || value?.stamp!==packet.stamp || value?.reviewed!==true) {
        throw Error('评分文件与本轮不一致或未完成评审。');
      }
      if (!value.scores || Object.keys(value.scores).sort().join(',')!=='A,B,C') throw Error('须提交 A、B、C 全部评分。');
      const scores = {};
      for (const label of 'ABC') {
        const v = value.scores[label];
        if (!v || !Array.isArray(v.issues) || v.issues.length>200 || v.issues.some(s=>typeof s!=='string' || !s.trim() || [...s].length>80) ||
            typeof v.note!=='string' || [...v.note].length>300 ||
            !Number.isInteger(v.invalid) || v.invalid<0 || v.invalid>10000 ||
            !Number.isInteger(v.seconds) || v.seconds<1 || v.seconds>86400) {
          throw Error('请核对答复 '+label+' 的评分内容。');
        }
        scores[label] = {issues:v.issues, seconds:v.seconds, invalid:v.invalid,note:v.note};
      }
      const requestId = crypto.randomUUID();
      check.innerHTML = `<form class="wb-form"><strong>核对回收评分</strong>${Object.entries(scores).map(([label,v])=>
        `<div class="ev-point"><b>答复 ${label} · 无效 ${v.invalid} 条 · ${v.seconds} 秒</b><br>
          ${v.issues.map(esc).join('、')||'无有效问题'}<br>${esc(v.note)}</div>`).join('')}
        <label><span><input type="checkbox" required> 确认这份评分，揭示后无法覆盖。</span></label>
        <div class="wb-actions"><button type="submit">锁定评分并揭示分组</button></div></form>`;
      check.querySelector('form').onsubmit = async event => {
        event.preventDefault();
        const submit = event.target.querySelector('button');
        submit.disabled = true;
        try {
          await wbPost(route,{roomId:room,action:'grade',requestId,id:packet.id,stamp:packet.stamp,scores,reviewed:true});
          if (check.isConnected && current===data) await load(packet.id);
        } catch (err) {fail(err); submit.disabled=false;}
      };
      check.scrollIntoView({block:'nearest'});
    } catch (err) {if (check.isConnected) fail(err instanceof SyntaxError?Error('请选择离线评审表生成的 JSON 文件。'):err);}
  }
  root.ontoggle = () => {
    if (root.open && !panel.childElementCount) load().catch(fail);
  };
  root.onclick = async e => {
    const b = e.target.closest('button[data-trial]');
    if (!b || !live()) return;
    try {
      switch (b.dataset.trial) {
        case 'create': create(); break;
        case 'stratified': {
          const gen = ++ticket;
          status.textContent = '正在汇总分层盲评…';
          const [stData, recData] = await Promise.all([
            wbGet(route + '/stratified', {room}),
            wbGet(route + '/recommend', {room}),
          ]);
          if (!live() || gen !== ticket) return;
          display(`<div class="ev-top"><strong>按任务类型分层统计与协作建议</strong>${back}</div>
            <p class="trial-conclusion">${esc(recData.reason)}（样本 ${recData.sampleCount} 份，计费覆盖率 ${esc(recData.pricingCoverage?.rate||'0.00')}%，不会自动派单）</p>
            ${(recData.limitations||[]).map(x=>`<p class="wb-meta">• ${esc(x)}</p>`).join('')}
            ${stData.strata.length ? stData.strata.map(s=>`<article class="ev-card">
              <div class="ev-top"><strong>${esc(s.taskCategory||'未分类')} · 规则 ${esc(s.rubricVersion||'v1')}</strong>
                <span class="wb-meta">纳入 ${s.included} 份 · 计费覆盖 ${s.pricingCoverage.priced}/${s.pricingCoverage.total}（${esc(s.pricingCoverage.rate)}%）</span></div>
              <div class="trial-grid">${s.groups.map(g=>`<div class="trial-result"><b>${esc(g.name)}</b><p>有效 ${g.valid} · 净增 ${g.net}</p>${s.critical?`<p>按项 ${g.criticalFound}/${g.criticalDenominator}（${esc(g.criticalItemHitRate||'0.00')}%） · 按轮 ${esc(g.criticalRoundAvgRate||'0.00')}%</p>`:''}<p>耗时 ${g.seconds}s</p></div>`).join('')}</div>
            </article>`).join('') : '<p class="wb-meta">暂无已评分盲评样本。</p>'}`);
          break;
        }
        case 'series': await series(b.dataset.id); break;
        case 'reuse':
          if (current?.analysis && current.packet.id===b.dataset.id) create(current);
          break;
        case 'list': await load(); break;
        case 'open': await load(b.dataset.id); break;
        case 'pick': await pickDirTo('trial-dest'); break;
        case 'local':
        case 'save': {
          const packet = current.packet;
          const local = b.dataset.trial==='local';
          const targetDir = local ? panel.querySelector('#trial-dest').value : undefined;
          const sheet = await wbPost(route,{roomId:room,action:'sheet',id:packet.id,stamp:packet.stamp,targetDir});
          if (!live() || !b.isConnected) return;
          status.textContent = '';
          if (local) {
            panel.querySelector('.trial-saved').textContent = '已保存并核对摘要　'+sheet.path;
            break;
          }
          const a = document.createElement('a');
          a.href = URL.createObjectURL(new Blob([sheet.html],{type:'text/html;charset=utf-8'}));
          a.download = sheet.name;
          a.click();
          setTimeout(()=>URL.revokeObjectURL(a.href),20000);
          break;
        }
      }
    } catch (err) {fail(err);}
  };
}

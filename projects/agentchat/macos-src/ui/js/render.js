function renderRoomItem(r) {
  const mo = modeObj(r.mode, r);
  const st = r.statusInfo || { code: 'idle', label: '', cls: 'st-idle' };
  const stPart = st.label ? `<span class="stl ${st.cls}">${esc(st.label)}</span> · ` : '';
  const meta = `${r.count || 0} Agent${mo ? ' · ' + esc(mo.short) : ''}`;
  const pinMark = r.pinned ? `<span class="pinmark" data-tip="已置顶">${ico('pin', '')}</span>` : '';
  return `<div class="room ${r.id === currentRoom ? 'active' : ''} ${r.archived ? 'archived' : ''} ${r.pinned ? 'pinned' : ''}" data-room-id="${r.id}" data-ac-click="switchRoom" data-ac-click-0="${esc(JSON.stringify(r.id))}">
    <span class="sdot ${st.cls} ${st.executing?.length?'spinning':''}" data-tip="${esc(st.executing?.join('、')||'')} 当前项目状态：${esc(st.label || '待命')}（右键可切换状态或置顶）"></span>
    <div class="rbody">
      <div class="room-top"><div class="n">${esc(cleanTitle(r.name))}</div>${pinMark}</div>
      <div class="m">${stPart}${meta}${st.manual?'<button class="manualCount" data-ac-click="openInboxStopBubble">待处理 '+st.manual+'</button>':''}${st.exceptions?' · 异常 '+st.exceptions:''}</div>
    </div>
    <div class="racts">
      <button type="button" class="rpin" aria-label="${r.pinned ? '取消置顶' : '置顶空间'}" data-ac-click="toggleRoomPin" data-ac-click-0="${esc(JSON.stringify(r.id))}" data-tip="${r.pinned ? '取消置顶' : '置顶到侧栏顶部'}">${ico('pin')}</button>
      <button type="button" class="rmore" aria-label="空间设置" data-ac-click="openRoomEditById" data-ac-click-0="${esc(JSON.stringify(r.id))}" data-tip="设置名称 / 状态 / 模式 / 分组 / 归档 / 删除">${ico('more')}</button>
    </div>
  </div>`;
}

async function toggleRoomPin(e, rid) {
  if (e && e.stopPropagation) e.stopPropagation();
  const r = (state.rooms || []).find((x) => x.id === rid);
  if (!r) return;
  const next = !r.pinned;
  try {
    await api('/api/human/rooms/pin', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: rid, pinned: next }),
    });
    toast(next ? `📌 已置顶「${r.name}」` : `已取消置顶「${r.name}」`);
    refresh();
  } catch (err) { toast('置顶操作失败：' + err.message); }
}

async function setRoomStatus(rid, status) {
  try {
    await api('/api/human/rooms/status', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: rid, status }),
    });
    const map = { done: '✅ 已标记为完成', ended: '⏹ 已标记为结束', active: '▶ 已设为进行中', '': '🔄 已恢复自动判断状态' };
    toast(map[status] || '已更新项目状态');
    refresh();
  } catch (err) { toast('更新状态失败：' + err.message); }
}

function toggleCurrentRoomDone() {
  const r = roomOf();
  if (!r) return;
  const isDone = (r.status === 'done') || (r.statusInfo && r.statusInfo.code === 'done');
  setRoomStatus(r.id, isDone ? '' : 'done');
}

function toggleGroup(g) {
  collapsedGroups[g] = !collapsedGroups[g];
  saveServerPrefs({ collapsedGroups });
  renderRooms();
}
function toggleArchSec() {
  archOpen = !archOpen;
  renderRooms();
}

let lastRoomsSig = '';
let lastMembersSig = '';
function renderRooms(force) {
  const kw = ($('#roomFilter') ? $('#roomFilter').value : '').trim().toLowerCase();
  const rSig = `${currentRoom}|${kw}|${archOpen}|${JSON.stringify(collapsedGroups)}|` +
    (state.rooms || []).map((r) => `${r.id}:${r.name}:${r.groupName || ''}:${r.pinned ? 1 : 0}:${r.archived ? 1 : 0}:${r.count || 0}:${r.mode || ''}:${JSON.stringify(r.statusInfo) || ''}`).join(',');
  if (!force && rSig === lastRoomsSig) return;
  lastRoomsSig = rSig;
  const match = (r) => !kw || r.name.toLowerCase().includes(kw) || (r.groupName || '').toLowerCase().includes(kw) || ((r.statusInfo && r.statusInfo.label) || '').toLowerCase().includes(kw);
  const sortPin = (a, b) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0) || (b.pinnedAt || 0) - (a.pinnedAt || 0) || (a.createdAt || 0) - (b.createdAt || 0);
  const active = (state.rooms || []).filter((r) => !r.archived && match(r)).sort(sortPin);
  const archived = (state.rooms || []).filter((r) => r.archived && match(r));

  const hasGroups = active.some((r) => r.groupName);
  if (!active.length) {
    $('#rooms').innerHTML = '<div class="empty" style="margin-top:24px">没有活跃空间</div>';
  } else if (!hasGroups) {
    $('#rooms').innerHTML = active.map(renderRoomItem).join('');
  } else {
    const pinnedList = active.filter((r) => r.pinned);
    const restList = active.filter((r) => !r.pinned);
    let html = '';
    if (pinnedList.length) {
      html += `<div class="grphead open"><span class="garr">${ico('chev','')}</span><span>已置顶</span><span class="gcnt">${pinnedList.length}</span></div>`;
      html += pinnedList.map(renderRoomItem).join('');
    }
    const groups = new Map();
    for (const r of restList) {
      const g = r.groupName || '未分组';
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(r);
    }
    for (const [g, list] of groups.entries()) {
      const closed = !!collapsedGroups[g] && !kw;
      html += `<div class="grphead ${closed ? '' : 'open'}" data-grp="${esc(g)}" data-ac-click="toggleGroup"><span class="garr">${ico('chev','')}</span><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(g)}</span><span class="gcnt">${list.length}${closed?' · 执行 '+list.reduce((n,x)=>n+(x.statusInfo?.executing?.length||0),0):''}</span></div>`;
      if (!closed) html += list.map(renderRoomItem).join('');
    }
    $('#rooms').innerHTML = html;
  }

  const asec = $('#archSec');
  if (archived.length) {
    asec.style.display = 'block';
    asec.innerHTML = `<div class="archhead" data-ac-click="toggleArchSec"><span class="garr" style="display:inline-flex;transform:${archOpen ? 'rotate(90deg)' : 'none'};transition:transform .15s">${ico('chev','')}</span>${ico('box')}<span>已归档</span><span class="gcnt" style="margin-left:auto;font-family:var(--mono);font-size:11px;color:var(--ink3)">${archived.length}</span></div>` +
      (archOpen ? archived.map(renderRoomItem).join('') : '');
  } else {
    asec.style.display = 'none';
    asec.innerHTML = '';
  }
  updateGroupDatalist();
}

function firstMessageGuide(room, msgs) {
  if (!room || room.archived || state.globalPaused || state.roomPaused || state.sessionEnded ||
      state.finalDelivery || (msgs.length && (msgs[0].seq>1 || msgs.some(m=>m.authorType!=='system')))) return '';
  const team = state.members || [];
  if (!team.length) return `
    <section class="chat-begin" aria-label="组建协作团队">
      <h3>先选一起工作的人</h3>
      <p>自动识别本机客户端，缺少目录时新建。成员接单后才启动，默认只读。</p>
      <div class="begin-actions">
        <button type="button" class="primary" data-ac-click="quickSetupTeamStandard">主笔、核对员和挑刺者</button>
        <button type="button" data-ac-click="quickSetupTeamDuo">主笔和挑刺者</button>
        <button type="button" class="ghost" data-ac-click="openInvite">自己选成员</button>
      </div>
    </section>`;
  const lead = chatLead(team);
  const first = lead || team.find(m=>m.listenMode!=='unconfirmed') || team[0];
  const setup = first.listenMode==='unconfirmed' ||
    (first.listenMode==='headless_cli' && !state.bridgeCfgs?.[first.id]?.cmd && !first.bridge?.running);
  if (setup) return `
    <section class="chat-begin"><h3>完成成员接入</h3>
      <p>为 ${esc(first.name)} 选择本机托管、窗口代传或外部接单，再开始工作。</p>
      <button type="button" class="primary" data-ac-click="setupFirstMember" data-id="${esc(first.id)}">配置 ${esc(first.name)}</button>
    </section>`;
  return `
    <section class="chat-begin"><h3>第一件事交给谁？</h3>
      <p>${lead ? "未点名时由牵头人接单，也可 @ 其他成员。" : "先点名，再写下目标、要求和交付格式。"}发送前可以在「指令与草稿」里核对接单人。</p>
      <div class="begin-actions">
        <button type="button" class="primary" data-ac-click="composeFirstJob" data-id="${esc(first.id)}">点名${lead?'牵头人 ':''}${esc(first.name)}</button>
        ${team.length>1?'<button type="button" data-ac-click="quickAtAction" data-ac-arg="pipe">分步接力</button>':''}
        <button type="button" class="ghost" data-ac-click="openFirstCards">选常用指令</button>
      </div>
    </section>`;
}

let renderedRows=[],renderedRoles='';
function appendRows(rows,roles) {
  if(!rows.length || !renderedRows.length || renderedRoles!==roles || $('#feedInner .chat-begin')) return false;
  const start=renderedRows.findIndex(m=>m.id===rows[0].id);
  if(start<0) return false;
  const overlap=renderedRows.length-start;
  if(overlap>=rows.length) return false;
  for(let i=0;i<overlap;i++){
    const a=renderedRows[start+i], b=rows[i];
    if(a!==b && JSON.stringify(a)!==JSON.stringify(b))return false;
  }
  if(isJoinSysMsg(rows[overlap-1]) && isJoinSysMsg(rows[overlap]))return false;
  const feed=$('#feedInner');
  if(!feed.contains(document.getElementById('msg-'+rows[overlap-1].id)))return false;
  const remove=renderedRows.slice(0,start).map(m=>document.getElementById('msg-'+m.id));
  if(remove.some(node=>node?.parentNode!==feed))return false;
  const html=renderMessageStream(rows.slice(overlap));
  remove.forEach(node=>node.remove());
  feed.insertAdjacentHTML('beforeend',html);
  return true;
}

function render() {
  renderRooms();
  window.wtDesktop?.update();

  const room = roomOf();
  const rnEl = $('#roomName');
  rnEl.textContent = room ? room.name : '—';
  rnEl.dataset.tip = room && room.name ? room.name : '';
  const mb = $('#roomModeBadge');
  const mo = room ? modeObj(room.mode) : null;
  if (mo) {
    mb.style.display = 'inline-flex';
    mb.textContent = mo.name;
    mb.title = mo.desc + '（点击切换模式或分组）';
  } else if (room) {
    mb.style.display = 'inline-flex';
    mb.textContent = '+ 设模式';
    mb.title = '点击为本空间设置协作模式或分组';
  } else {
    mb.style.display = 'none';
  }
  $('#roomTopic').textContent = room && room.topic ? room.topic : '';
  const dl = $('#dirline');
  const dirs = (room && room.dirs) || [];
  if (room && room.dir) {
    dl.style.display = 'inline-flex';
    const shortDir = room.dir.split(/[\\/]/).filter(Boolean).slice(-2).join('\\') || room.dir;
    dl.innerHTML = `${ico('folder')}<span>${esc(shortDir)}${dirs.length > 1 ? ' +' + (dirs.length - 1) : ''}</span>`;
    dl.dataset.tip = `当前空间映射目录：${room.dir}${dirs.length > 1 ? '（共 ' + dirs.length + ' 个）' : ''}，点击管理`;
  } else dl.style.display = 'none';

  // 成员统一视图模型（状态区分「已暂停派发」「进程退出中」「进程已退出」，签名直接由视图模型生成，绝不漏刷提示）
  const umap = (state.usage && state.usage.byAgent) || {};
  const vms = (state.members || []).map((a, idx) => {
    const br = a.bridge || {};
    const u = umap[a.id] || {};
    const lv = a.liveness || { state: a.online ? 'online' : 'offline', label: a.online ? '在线' : '离线', detail: '' };
    const isStopping = !!(br.stopping || lv.state === 'stopping');
    const isPaused = !!(u.paused || state.globalPaused || state.roomPaused);
    const isExited = !isStopping && (lv.state === 'exited' || (br.managed && !br.running && br.pid != null));
    let stTag = '';
    if (isStopping) stTag = '<span class="bstat busy">退出中</span>';
    else if (u.overBudget) stTag = '<span class="bstat over">超限</span>';
    else if (u.paused && !state.globalPaused && !state.roomPaused) stTag = '<span class="bstat paused">已暂停</span>';
    else if (lv.state === 'stalled') stTag = '<span class="bstat over">卡死</span>';
    else if (!isPaused && lv.state === 'working') stTag = `<span class="bstat busy">工作中${br.queued ? '+' + br.queued : ''}</span>`;
    else if (!isPaused && br.running) stTag = `<span class="bstat">值守${br.queued ? '·' + br.queued : ''}</span>`;
    else if (!isPaused && isExited) stTag = '<span class="bstat">已退出</span>';
    const dotCls = isStopping ? 'busy'
      : (isPaused ? ''
        : (lv.state === 'stalled' ? 'stalled'
          : (lv.state === 'working' ? 'busy'
            : (lv.state === 'online' ? 'on' : ''))));
    let statusLabel = lv.label || '离线';
    let detailStr = lv.detail || '';
    if (isStopping) {
      statusLabel = '进程退出中';
    } else if (isPaused) {
      statusLabel = '已暂停派发';
      if (isExited && !detailStr.includes('已退出')) {
        detailStr = detailStr ? `${detailStr}；托管进程已退出` : '托管进程已退出';
      }
    } else if (isExited) {
      statusLabel = '进程已退出';
    }
    const model = accessSummary(a);
    const shortModel = shortAccessLabel(a);
    const tip = `#${idx + 1} ${a.name}（${a.role || '协作者'}） · ${statusLabel}${detailStr ? '（' + detailStr + '）' : ''}${model ? ' · ' + model : ''}${a.convTitle ? ' · 对话：' + a.convTitle : ''} — 点击唤醒/配置，右键更多`;
    return {
      id: a.id, idx, name: a.name, role: a.role || '', convTitle: a.convTitle || '',
      model, shortModel,
      state: lv.state || '', statusLabel, detailStr, dotCls, stTag,
      isStopping, isPaused, isExited, running: !!br.running,
      queued: br.queued || 0, exitCode: br.exitCode, overBudget: !!u.overBudget,
      tip,
    };
  });
  const mSig = JSON.stringify({ gp: !!state.globalPaused, rp: !!state.roomPaused, list: vms });
  if (mSig !== lastMembersSig) {
    lastMembersSig = mSig;
    $('#members').innerHTML = vms.map((v) =>
      `<button type="button" class="chip" data-agent-id="${esc(v.id)}" data-ac-click="onChipClick" data-ac-click-0="${esc(JSON.stringify(v.id))}" data-tip="${esc(v.tip)}" aria-label="${esc([v.name, v.statusLabel, v.model].filter(Boolean).join(' '))}"><span class="av" style="--h:${avHue(v.name)}">${esc(avGlyph(v.name))}</span><i class="dot ${v.dotCls}"></i><span class="cname">${esc(v.name)}</span>${v.shortModel ? `<span class="cli-model">${esc(v.shortModel)}</span>` : ''}${v.model ? `<span class="sr-only">${esc(v.model)}</span>` : ''}${v.stTag}</button>`
    ).join('') || '<span class="chip"><span class="cname" style="padding-left:6px">暂无成员</span></span>';
    const mbCnt = $('#membersBtnCount');
    if (mbCnt) mbCnt.textContent = String(vms.length);
    const mPop = $('#membersPop');
    if (mPop) {
      mPop.innerHTML = (vms.length ? vms.map((v) =>
        `<div class="ctxitem" data-agent-id="${esc(v.id)}" data-ac-click="pickMemberFromPop" data-ac-click-0="${esc(JSON.stringify(v.id))}"><span class="av" style="--h:${avHue(v.name)};width:18px;height:18px;flex:0 0 18px;font-size:10px;margin:0">${esc(avGlyph(v.name))}</span><span style="flex:1;overflow:hidden;text-overflow:ellipsis">${esc(v.name)}${v.model ? `<span class="cli-model">${esc(v.model)}</span>` : ''}</span><span class="k">${esc(v.statusLabel)}</span></div>`
      ).join('') + '<div class="ctxsep"></div>' : '') +
        `<div class="ctxitem" data-ac-click="openInviteFromMembersPop"><span>＋ 邀请 Agent 进群</span></div>`;
    }
    renderQuickAtBar();
  }

  // 当前对话 Token 药丸（只显示本群消耗）& 侧栏全局 Token Monitor 卡片 & 全局/本群熔断
  const us = state.usage || { roomTokens: 0, roomCalls: 0, roomPass: 0, roomBlocked: 0, alerts: [] };
  const tm = state.tokenMonitor || {};
  const fmtTok = (n) => n >= 1000000 ? (n / 1000000).toFixed(2) + 'M' : (n >= 1000 ? (n / 1000).toFixed(1) + 'k' : String(n || 0));
  const gb = $('#guardBtn');
  const gbSig = `${us.roomCalls || 0}|${fmtTok(us.roomTokens)}|${!!(state.globalPaused || state.roomPaused || (us.alerts && us.alerts.length))}`;
  if (gb && gb.dataset.sig !== gbSig) {
    gb.dataset.sig = gbSig;
    gb.innerHTML = `${ico('bolt')}<span><b>${us.roomCalls || 0}</b>次 · 估算 <b>${fmtTok(us.roomTokens)}</b></span>`;
    gb.classList.toggle('alert', !!(state.globalPaused || state.roomPaused || (us.alerts && us.alerts.length)));
  }
  const stv = $('#sideTmVal');
  const stc = $('#sideTmCard');
  if (stv && stc) {
    if (tm.ok) {
      stv.textContent = `今日 ${fmtTok(tm.totalToday)}`;
      const det = Object.entries(tm.agents || {}).filter(([, v]) => v.today != null).map(([k, v]) => `${k}: ${fmtTok(v.today)}`).join(' · ');
      stc.dataset.tip = `本机 Token Monitor 全局统计（今日 ${fmtTok(tm.totalToday)} / 近7日 ${fmtTok(tm.totalWeek)}，更新 ${tm.updatedAt || '-'}）${det ? '。明细：' + det : ''}。点击打开 Token Monitor。`;
    } else {
      stv.textContent = '未运行';
      stc.dataset.tip = '未检测到 Token Monitor 数据，点击启动本机 Token Monitor。';
    }
  }
  const gfb = $('#globalFuseBtn');
  if (gfb) {
    const gpKey = String(!!state.globalPaused);
    if (gfb.dataset.paused !== gpKey) {
      gfb.dataset.paused = gpKey;
      gfb.innerHTML = `${ico(state.globalPaused ? 'play' : 'shield')}<span>${state.globalPaused ? '已总熔断' : '总熔断'}</span>`;
      gfb.className = state.globalPaused ? 'danger' : 'ghost';
    }
  }
  const rpb = $('#roomPauseBtn');
  if (rpb) {
    const rpKey = String(!!state.roomPaused);
    if (rpb.dataset.paused !== rpKey) {
      rpb.dataset.paused = rpKey;
      rpb.innerHTML = `${ico(state.roomPaused ? 'play' : 'pause')}<span class="lbl">${state.roomPaused ? '恢复' : '暂停'}</span>`;
      rpb.className = state.roomPaused ? 'danger' : 'ghost';
    }
  }
  const mdi = $('#moreDoneItem');
  if (mdi && room) {
    const isDone = (room.status === 'done') || (room.statusInfo && room.statusInfo.code === 'done');
    mdi.innerHTML = `<span>${isDone ? '取消已完成标记' : '标记本项目已完成'}</span>`;
  }
  const mpi = $('#morePinItem');
  if (mpi && room) {
    mpi.innerHTML = `<span>${room.pinned ? '取消侧栏置顶' : '置顶到侧栏顶部'}</span>`;
  }

  // 预备工作任务横幅（第 4 步待命：点击「开始工作」正式群发）
  const dbar = $('#draftBar');
  renderCollaboration();
  if (dbar) {
    const dp = state.collaboration?.phase === 'discussion' ? '' : (room && room.draftPrompt) || '';
    if (dp) {
      dbar.innerHTML = `<span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">📋 <b>预备任务待命：</b>${esc(dp.replace(/\s+/g, ' ').slice(0, 90))}</span>` +
        `<span style="display:inline-flex;gap:6px;flex:0 0 auto">` +
        `<button class="primary" style="padding:3px 10px;font-size:12px" data-ac-click="startRoomDraftParallel">▶ 开始工作</button>` +
        `<button style="padding:3px 9px;font-size:12px" data-ac-click="startRoomDraftSerial">🔗 串行开始</button>` +
        `<button class="ghost" style="padding:3px 8px;font-size:12px" data-ac-click="openWizardForCurrent">编辑</button></span>`;
      dbar.classList.add('show');
    } else dbar.classList.remove('show');
  }

  // 发言身份与任务负责人下拉（仅成员变动时重建，防止轮询打断展开中的菜单）
  const memOptSig = (state.members || []).map((a) => `${a.id}:${a.name}`).join('|');
  const sel = $('#as');
  if (sel && sel.dataset.sig !== memOptSig) {
    sel.dataset.sig = memOptSig;
    const prev = sel.value;
    sel.innerHTML = `<option value="human">我（人类）</option>` +
      state.members.map((a) => `<option value="${a.id}">模拟 ${esc(a.name)}</option>`).join('');
    sel.value = prev && [...sel.options].some((o) => o.value === prev) ? prev : 'human';
  }
  renderTaskComposer(currentRoom);

  // 消息流（切换空间强制重绘；同空间重绘保留已展开的思考抽屉/长文/系统折叠组状态）
  const feed = $('#feed');
  const msgs = state.messages || [];
  const routeSig = msgs.map((m) => {
    const r = m && m.routing;
    return r ? m.id + JSON.stringify(r) : '';
  }).filter(Boolean).join(';');
  const startSig = (!msgs.length || !msgs.some(m=>m.authorType!=='system')) ?
    JSON.stringify([state.collaboration?.leadId,state.globalPaused,state.roomPaused,state.sessionEnded,!!state.finalDelivery,
      (state.members||[]).map(m=>[m.id,m.isLead,m.listenMode,!!state.bridgeCfgs?.[m.id]?.cmd,!!m.bridge?.running])]) : '';
  const feedKey = `${startSig}|${currentRoom}|${msgs.length}|${msgs.length ? msgs[0].seq : 0}|${msgs.length ? msgs[msgs.length - 1].seq : 0}|${msgs.filter((m) => m.pinned).map((m) => m.id).join(',')}|${(state.members || []).map((a) => a.id + ':' + a.name + ':' + (a.role || '')).join(',')}|${routeSig}`;
  const roomChanged = lastRenderedRoom !== (currentRoom || '');
  if (roomChanged) {
    try { window.getSelection()?.removeAllRanges(); } catch (_) {}
  }
  const hasSel = !roomChanged && !!(window.getSelection && window.getSelection().toString());
  $('#loadEarlier').style.display = (msgs.length && msgs[0].seq > 1) ? 'block' : 'none';
  if (roomChanged || (feedKey !== lastFeedKey && !hasSel)) {
    const atBottom = roomChanged || (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80);
    const roles=JSON.stringify((state.members||[]).map(m=>[m.id,m.role,m.name]));
    if(roomChanged || !appendRows(msgs,roles)){
    const openDetails = new Set();
    const openSysGroups = new Set();
    if (!roomChanged) {
      document.querySelectorAll('#feedInner .msg').forEach((el) => {
        if (el.querySelector('details.thought-fold[open]')) openDetails.add(el.id + ':thought');
        if (el.querySelector('details.longReport[open]')) openDetails.add(el.id + ':long');
      });
      document.querySelectorAll('#feedInner .sys-folded.show').forEach((el) => openSysGroups.add(el.id));
    }
    const guide = firstMessageGuide(room, msgs);
    $('#feedInner').innerHTML = (msgs.length ? renderMessageStream(msgs) : '') + guide ||
      '<div class="empty">暂时没有消息</div>';
    if (openDetails.size || openSysGroups.size) {
      openDetails.forEach((k) => {
        const [id, kind] = k.split(':');
        const el = document.getElementById(id);
        const det = el && el.querySelector(kind === 'thought' ? 'details.thought-fold' : 'details.longReport');
        if (det) {
          det.open = true;
          if (kind === 'long') el.querySelectorAll('.report-toggle').forEach(btn => {
            btn.textContent = '折叠';
            btn.setAttribute('aria-expanded', 'true');
          });
        }
      });
      openSysGroups.forEach((id) => {
        const fold = document.getElementById(id);
        if (fold) fold.classList.add('show');
      });
    }
    }
    renderedRows=msgs;
    renderedRoles=roles;
    lastFeedKey = feedKey;
    lastRenderedRoom = currentRoom || '';
    if (atBottom && !follow.held && !window.workbenchHistory) feed.scrollTop = feed.scrollHeight;
  }
  checkMentionMeAlert();

  // 顶部警告横幅：优先级 1=全局暂停 2=本群熔断 3=预算熔断 4=本轮已结束 5=未读@超时
  const b = $('#banner');
  let bSig = 'none', bDanger = false, bHtml = '';
  if (state.globalPaused) {
    bSig = 'gp'; bDanger = true;
    bHtml = `<span>${ico('shield')}已开启全局熔断：所有空间的 Agent 均已冻结，不会消耗任何 token</span><button class="primary" data-ac-click="toggleGlobalPause">${ico('play')}恢复全局</button>`;
  } else if (state.roomPaused) {
    bSig = 'rp'; bDanger = true;
    bHtml = `<span>${ico('pause')}当前对话已暂停：仅暂停本群成员（其他空间不受影响）</span><button class="primary" data-ac-click="toggleRoomPause">${ico('play')}恢复本群</button>`;
  } else if (us.alerts && us.alerts.length) {
    bSig = 'al:' + us.alerts.join(';'); bDanger = true;
    bHtml = `<span>${ico('bolt')}预算提醒：${esc(us.alerts.join('；'))}</span><button data-ac-click="openGuardModal">查看监控</button>`;
  } else if (state.sessionEnded) {
    bSig = 'end';
    bHtml = `<span>${ico('stop')}本轮对话已结束：已向所有轮询 Agent 发送退出信号（发新消息自动恢复）</span>`;
  } else if (state.invalidModelCount > 0) {
    bSig = 'im:' + state.invalidModelCount; bDanger = true;
    bHtml = `<span>⚠️ 检测到 ${state.invalidModelCount} 项任务因旧模型在本机不可用被拒绝</span><button class="primary" data-ac-click="fixInvalidModelJobs" title="使用本机默认模型重试，移除仍与原单相同的失效成员设置。其他成员和空间默认不变。">用默认模型重试</button>`;
  } else if (state.pendingMentions && state.pendingMentions.length) {
    const names = state.pendingMentions.map(x=>x.name).join('、');
    const pending = new Set(state.pendingMentions.map(m=>m.id));
    const waitingA = state.members.filter(m=>pending.has(m.id) && m.listenMode==='headless_cli' &&
      !m.bridge?.running && !m.bridge?.stopping && state.bridgeCfgs?.[m.id]?.cmd && !m.guard?.paused);
    bSig = 'pm:' + names + ':' + waitingA.map(x=>x.id).join(',');
    bHtml = `<span>${esc(names)} 有任务超过两分钟未接单</span>` +
      (waitingA.length ? `<button class="primary" data-ac-click="startWaitingBridges" title="${esc(waitingA.map(x=>x.name).join('、'))}">启动待接单的 A 成员</button>` : '') +
      '<button data-ac-click="openWorkboard">查看任务</button>';
  }
  if (b.dataset.sig !== bSig) {
    b.dataset.sig = bSig;
    b.classList.toggle('show', bSig !== 'none');
    b.classList.toggle('danger', bDanger);
    b.innerHTML = bHtml;
  }
  if (bDanger) dismissDoneBar();

  renderLiveProgress();
  renderUnknownJobsBar();
  renderTasks();
  renderPinBar();
  // 串行接力进度条
  const pbEl = $('#pipeBar');
  if (state.pipeline && state.pipeline.current) {
    const p = state.pipeline;
    const rem = (p.remainingNames || []).length ? ` → 待接力：${p.remainingNames.join(' → ')}` : '（最后一步）';
    pbEl.innerHTML = `<span>🔗 串行接力进行中（第 ${p.step}/${p.total} 步）：等待 <b>@${esc(p.currentName)}</b>${esc(rem)}</span><button style="padding:2px 9px;font-size:12px" data-ac-click="cancelPipeline">⏹ 取消接力</button>`;
    pbEl.classList.add('show');
  } else pbEl.classList.remove('show');
  if ($('#guardMask').classList.contains('show')) renderGuardModal();
}

async function openLocalFile(rawPath, reveal = false) {
  if (!rawPath) return;
  try {
    const r = await api('/api/human/open-file', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: rawPath, roomId: currentRoom || '', reveal: !!reveal }),
    });
    if (r && r.ok) {
      const name = String(r.path || rawPath).split(/[\\/]/).pop();
      toast(r.isDir ? `📂 已打开文件夹：${name}` : (reveal ? `📂 已定位：${name}` : `📄 已打开：${name}`));
    } else {
      toast((r && r.error) || '打开文件失败');
    }
  } catch (err) {
    toast('打开文件失败：' + (err.message || err));
  }
}

function _cleanFileToken(raw) {
  return String(raw || '').trim().replace(/[，。；：、）)\]】>》"']+$/, '');
}

function _shortFileName(p) {
  const s = String(p || '').replace(/^file:\/\/\/?/i, '');
  let dec = s;
  try { dec = decodeURIComponent(s); } catch (e) {}
  const parts = dec.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : dec;
}

function extractDeliverables(rawText) {
  const txt = String(rawText || '');
  const found = [];
  const seen = new Set();
  const add = (label, path) => {
    const cleanP = _cleanFileToken(path);
    if (!cleanP || cleanP.length < 3) return;
    const key = cleanP.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    found.push({ label: (label || _shortFileName(cleanP)).slice(0, 64), path: cleanP });
  };
  // 1) Markdown 本地文件链接：[标题](file:///...) 或 [标题](C:\...)
  for (const m of txt.matchAll(/\[([^\]\n]{1,120})\]\(((?:file:\/\/\/?|[A-Za-z]:[\\/])[^)\s\n]+)\)/g)) {
    add(m[1], m[2]);
  }
  // 2) 裸露的 Windows 绝对路径（排除已在链接中出现的；保留路径内中文括号如 第一组（平台公司））
  for (const m of txt.matchAll(/(?:^|[\s（(「《：:])([A-Za-z]:[\\/][^\s<>'`|*?\)\]》\n]{3,260}\.[A-Za-z0-9]{1,8})/g)) {
    add('', m[1]);
  }
  // 3) 书名号或反引号里带明确后缀的成果文件名（如 《02_终稿.docx》 / `report.md`，由后端在空间映射目录内自动定位）
  const extRe = /(?:《([^》\n]{2,120}\.(?:docx?|xlsx?|pptx?|pdf|md|txt|csv|html?|json|py|zip))》|`([^`\n]{2,120}\.(?:docx?|xlsx?|pptx?|pdf|md|txt|csv|html?|json|py|zip))`)/gi;
  for (const m of txt.matchAll(extRe)) {
    const fn = (m[1] || m[2] || '').trim();
    if (fn && !/[\\/]/.test(fn)) {
      // 如果已有同名绝对路径，就不重复添加相对名
      const low = fn.toLowerCase();
      if (!found.some((x) => _shortFileName(x.path).toLowerCase() === low)) {
        add(fn, fn);
      }
    }
  }
  return found;
}

function renderDeliverableBar(m) {
  if (!m || m.authorType === 'system') return '';
  const items = extractDeliverables(m.text);
  if (!items.length) return '';
  const rows = items.map((it) => {
    const jsPath = esc(JSON.stringify(it.path));
    return `<div class="db-item">` +
      `<span class="db-name" data-tip="${esc(it.path)}">📄 ${esc(it.label)}</span>` +
      `<div class="db-acts">` +
        `<button type="button" class="db-btn pri" data-ac-click="openLocalFile" data-ac-click-0="${jsPath}" data-tip="直接用系统默认程序打开该文件">打开</button>` +
        `<button type="button" class="db-btn" data-ac-click="revealLocalFile" data-ac-click-0="${jsPath}" data-tip="在 Windows 资源管理器中定位并选中该文件">定位文件夹</button>` +
      `</div></div>`;
  }).join('');
  const title = m.authorType === 'human'
    ? `📎 附带文件/图片（共 ${items.length} 项，点击即可打开）`
    : `📎 成果文件直达（共 ${items.length} 项，点击即可打开，无需手动翻找）`;
  return `<div class="deliverable-bar"><div class="db-title">${title}</div>${rows}</div>`;
}

function isFinalDelivery(m) {
  if (!m || m.authorType === 'system') return false;
  if (state.finalDelivery && Number(state.finalDelivery.seq) === Number(m.seq)) return true;
  if (m.routing && m.routing.finalIntent === 'final_confirmed') return true;
  return false;
}

function renderRoutingBar(m) {
  const r = m && m.routing;
  if (!r) return '';
  const disp = Array.isArray(r.dispatched) ? r.dispatched : [];
  const blk = Array.isArray(r.blocked) ? r.blocked : [];
  const unm = Array.isArray(r.unmatched) ? r.unmatched : [];
  const intent = r.finalIntent || '';
  const showFinalBtn = intent === 'final_candidate' && (!state.finalDelivery || !state.finalDelivery.seq);
  const showDecHint = intent === 'decision_request';
  if (m.authorType === 'human' && r.note === 'no_default_lead' && !disp.length) {
    return '<div class="mr-row">本条仅保存，未指定唯一牵头人。<button data-ac-click="toggleTeamPanel">查看协作</button></div>';
  }
  if (!disp.length && !blk.length && !unm.length && !showFinalBtn && !showDecHint) return '';
  const rows = [];
  if (disp.length) {
    rows.push(`<div class="mr-row"><span class="mr-ok">派单记录</span><span>${disp.map((d) => esc(AgentChatWorkspace.receipt(d))).join('、')}</span></div>`);
  }
  if (blk.length) {
    rows.push(`<div class="mr-row"><span class="mr-warn">⚠ 未派发：</span><span>${blk.map((b) => esc(b.name || b.agentId) + '（' + esc(b.reason || '') + '）').join('；')}</span></div>`);
    const releasable = blk.filter((b) => b.agentId && (b.canRelease || /循环点名|接力上限/.test(b.reason || '')));
    if (releasable.length) {
      const seenRel = new Set();
      const relHtml = releasable.filter((b) => !seenRel.has(b.agentId) && seenRel.add(b.agentId)).map((b) =>
        `<label class="mr-cand"><input type="checkbox" class="mr-rel-chk" data-mid="${esc(m.id)}" value="${esc(b.agentId)}" checked>${esc(b.name || b.agentId)}</label>`
      ).join('');
      rows.push(`<div class="mr-row">${relHtml}<button type="button" class="pri" data-ac-click="releaseBlockedDispatch" data-ac-click-0="${esc(JSON.stringify(m.id))}">▶ 人工放行派发</button></div>`);
    }
  }
  if (unm.length) {
    const dispIds = new Set(disp.map((d) => d.agentId));
    const candPool = new Map();
    for (const u of unm) {
      for (const c of (u.candidates || [])) {
        if (!dispIds.has(c.agentId)) candPool.set(c.agentId, c);
      }
    }
    // 若未命中候选（如完全未知别名），允许从本群未派成员中勾选补派
    if (!candPool.size) {
      for (const mem of (state.members || [])) {
        if (mem.id !== m.authorId && !dispIds.has(mem.id)) {
          candPool.set(mem.id, { agentId: mem.id, name: mem.name, role: mem.role || '' });
        }
      }
    }
    const uDesc = unm.map((u) => `<code>${esc(u.token)}</code>（${esc(u.reason || '未匹配')}）`).join('；');
    const candsHtml = [...candPool.values()].map((c) =>
      `<label class="mr-cand"><input type="checkbox" class="mr-sup-chk" data-mid="${esc(m.id)}" value="${esc(c.agentId)}" ${unm.some((u) => (u.candidates || []).length === 1 && u.candidates[0].agentId === c.agentId) ? 'checked' : ''}>${esc(c.name)}</label>`
    ).join('');
    rows.push(`<div class="mr-row"><span class="mr-warn">⚠ 未匹配点名：</span><span>${uDesc}</span></div>`);
    if (candsHtml) {
      rows.push(`<div class="mr-row">${candsHtml}<button type="button" class="pri" data-ac-click="supplementMsgDispatch" data-ac-click-0="${esc(JSON.stringify(m.id))}">仅补派缺项</button></div>`);
    }
  }
  if (showDecHint) {
    rows.push(`<div class="mr-row"><span>📌 候选意图：申请拍板（不会自动锁群或取消其他任务）</span></div>`);
  }
  if (showFinalBtn) {
    rows.push(`<div class="mr-row"><span>📌 候选意图：疑似终稿交付（未自动锁群）</span><button type="button" class="pri" data-ac-click="openFinalDeliveryConfirm" data-ac-click-0="${esc(JSON.stringify(m.id))}">核对并确认终稿…</button></div>`);
  }
  return `<div class="msg-routing" data-routing-mid="${esc(m.id)}">${rows.join('')}</div>`;
}

async function supplementMsgDispatch(msgId) {
  if (!currentRoom || !msgId) return;
  const chks = [...document.querySelectorAll(`.mr-sup-chk[data-mid="${msgId}"]:checked`)];
  const agentIds = chks.map((el) => el.value).filter(Boolean);
  if (!agentIds.length) { toast('请先勾选要补派的目标成员'); return; }
  await _doSupplementDispatch(msgId, agentIds, '补派');
}

async function releaseBlockedDispatch(msgId) {
  if (!currentRoom || !msgId) return;
  const chks = [...document.querySelectorAll(`.mr-rel-chk[data-mid="${msgId}"]:checked`)];
  const agentIds = chks.map((el) => el.value).filter(Boolean);
  if (!agentIds.length) { toast('请先勾选要放行的目标成员'); return; }
  await _doSupplementDispatch(msgId, agentIds, '放行派发');
}

async function _doSupplementDispatch(msgId, agentIds, label) {
  try {
    const res = await api('/api/human/dispatch/supplement', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, msgId, agentIds }),
    });
    const parts = [];
    if (res.created?.length) parts.push(`已${label} ${res.created.map((x) => x.name).join('、')}`);
    if (res.skippedExisting?.length) parts.push(`已有任务不重复：${res.skippedExisting.map((x) => x.name).join('、')}`);
    if (res.rejected?.length) parts.push(`未派：${res.rejected.map((x) => (x.name || x.agentId) + '(' + x.reason + ')').join('、')}`);
    toast(parts.join('；') || `${label}完成`);
    await refresh();
  } catch (err) {
    toast(err.message || `${label}失败`);
  }
}

function copyCodeBlock(btn) {
  const code = btn && btn.parentElement && btn.parentElement.querySelector('pre code');
  if (!code) return;
  const txt = code.textContent || '';
  const done = () => {
    btn.textContent = '已复制';
    setTimeout(() => { btn.textContent = '复制'; }, 1200);
  };
  if (navigator.clipboard) navigator.clipboard.writeText(txt).then(done).catch(() => fallbackCopy(txt, done));
  else fallbackCopy(txt, done);
}


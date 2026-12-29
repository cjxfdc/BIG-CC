function renderMessageStream(msgs) {
  const out = [];
  let i = 0;
  while (i < msgs.length) {
    const m = msgs[i];
    if (isJoinSysMsg(m)) {
      const grp = [m];
      while (i + 1 < msgs.length && isJoinSysMsg(msgs[i + 1])) {
        grp.push(msgs[++i]);
      }
      if (grp.length >= 2) {
        const names = grp.map((x) => String(x.text || '').replace(/\s*加入了群聊$/, '').trim()).filter(Boolean);
        const shown = names.slice(0, 3).join('、');
        const sumTxt = names.length > 3 ? `${shown} 等 ${names.length} 位成员加入了群聊` : `${shown} 加入了群聊`;
        const gid = grp[0].id;
        out.push(
          `<div class="sys sys-group" data-sys-group="${esc(gid)}">` +
          `<span>${esc(sumTxt)} <button type="button" class="sys-exp" data-toggle-sys="${esc(gid)}" aria-expanded="false">展开(${grp.length})</button></span>` +
          `<div class="sys-folded" id="sysfold-${esc(gid)}">${grp.map(bubble).join('')}</div>` +
          `</div>`
        );
        i++;
        continue;
      }
    }
    out.push(bubble(m));
    i++;
  }
  return out.join('');
}

document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-toggle-sys]');
  if (!btn) return;
  e.stopPropagation();
  const gid = btn.dataset.toggleSys;
  const fold = document.getElementById('sysfold-' + gid);
  if (!fold) return;
  const open = !fold.classList.contains('show');
  fold.classList.toggle('show', open);
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  btn.textContent = open ? '收起' : `展开(${fold.children.length})`;
});

function _normStepText(x) {
  if (typeof x === 'string') return x.trim();
  if (x && typeof x === 'object') return String(x.text || x.step || '').trim();
  return '';
}

function renderThoughtFold(th) {
  if (!th) return '';
  let obj = th;
  if (typeof th === 'string') {
    const s = th.trim();
    if (!s) return '';
    try { obj = JSON.parse(s); } catch (e) { obj = { text: s, steps: [] }; }
  }
  if (!obj || typeof obj !== 'object') return '';
  const steps = Array.isArray(obj.steps) ? obj.steps.map(_normStepText).filter(Boolean) : [];
  const text = String(obj.text || '').trim();
  const sum = String(obj.summary || '').trim();
  if (!steps.length && !text && !sum) return '';
  const metaParts = [];
  if (steps.length) metaParts.push(`${steps.length} 步`);
  if (text) metaParts.push(`${text.length} 字`);
  if (obj.durationSec != null && Number(obj.durationSec) > 0) metaParts.push(`${obj.durationSec}s`);
  const metaStr = metaParts.length ? `（${metaParts.join(' · ')}）` : '';
  const label = (sum && sum.length <= 42 && !sum.includes('\n'))
    ? `思考与工作过程：${sum}${metaStr}`
    : `思考与工作过程${metaStr}`;
  const stepsHtml = steps.length
    ? `<ol class="tf-steps">${steps.map((x) => `<li>${esc(x)}</li>`).join('')}</ol>`
    : '';
  const txtHtml = text ? `<div class="tf-text">${esc(text)}</div>` : '';
  return `<details class="thought-fold"><summary><span>${esc(label)}</span></summary><div class="tf-body">${stepsHtml}${txtHtml}</div></details>`;
}

let lastLiveProgKey = '';
const liveProgOpen = new Set();
function renderLiveProgress() {
  const box = $('#liveProgressBox');
  if (!box) return;
  const items = Array.isArray(state.liveProgress) ? state.liveProgress : [];
  if (!items.length) {
    if (lastLiveProgKey !== '') {
      box.innerHTML = '';
      lastLiveProgKey = '';
    }
    return;
  }
  const key = items.map((x) => {
    const curStep = x.step || x.summary || '';
    const th = String(x.thought || '');
    return `${x.agentId}|${x.phase}|${curStep}|${(x.steps || []).length}|${th.length}|${th.slice(-60)}|${x.updatedAt || ''}`;
  }).join(';');
  if (key === lastLiveProgKey) {
    // 仅轻量化更新耗时秒数，不重绘 DOM
    box.querySelectorAll('[data-lp-start]').forEach((el) => {
      const st = Number(el.dataset.lpStart || 0);
      if (st > 0) el.textContent = `${Math.max(0, Math.round((Date.now() - st) / 1000))}s`;
    });
    return;
  }
  const feed = $('#feed');
  const atBottom = feed && (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90);
  lastLiveProgKey = key;
  box.innerHTML = items.map((p) => {
    const elapsed = p.startedAt ? Math.max(0, Math.round((Date.now() - p.startedAt) / 1000)) : 0;
    const phaseMap = { thinking: '思考中', working: '执行中', writing: '整理回复中' };
    const phaseTxt = phaseMap[p.phase] || '处理中';
    const roleTxt = p.role || p.agentRole || '';
    const curStep = String(p.step || p.summary || '').trim() || '正在思考与执行…';
    const thoughtTxt = String(p.thought || '').trim();
    const steps = Array.isArray(p.steps) ? p.steps.map(_normStepText).filter(Boolean) : [];
    const isOpen = liveProgOpen.has(p.agentId);
    const thoughtHtml = thoughtTxt
      ? `<div class="lp-thought">${esc(thoughtTxt)}</div>`
      : '';
    const detHtml = steps.length > 1
      ? `<details class="lp-det" data-lp-aid="${esc(p.agentId)}" ${isOpen ? 'open' : ''} data-ac-toggle="toggleLiveProgressDetails" data-ac-toggle-0="${esc(JSON.stringify(p.agentId))}" data-ac-toggle-1="${esc(JSON.stringify(p.agentId))}">` +
        `<summary>查看执行步骤（${steps.length} 步）</summary>` +
        `<ol class="lp-steps">${steps.map((s) => `<li>${esc(s)}</li>`).join('')}</ol></details>`
      : '';
    return `<div class="live-prog" data-agent-id="${esc(p.agentId)}">` +
      `<span class="av" style="--h:${avHue(p.agentName)}">${esc(avGlyph(p.agentName))}</span>` +
      `<div class="lp-body">` +
        `<div class="lp-head"><span class="lp-dot"></span><b>${esc(p.agentName)}</b>` +
        `${roleTxt ? `<span class="role">${esc(roleTxt)}</span>` : ''}` +
        `<span>${esc(phaseTxt)}</span>` +
        `<span class="lp-elapsed" data-lp-start="${p.startedAt || 0}">${elapsed}s</span></div>` +
        `<div class="lp-step">${esc(curStep)}</div>` +
        thoughtHtml +
        detHtml +
      `</div></div>`;
  }).join('');
  box.querySelectorAll('.lp-thought').forEach((el) => { el.scrollTop = el.scrollHeight; });
  if (atBottom && !follow.held && !window.workbenchHistory) feed.scrollTop = feed.scrollHeight;
}

function fmtMsgTime(ts, withSeconds = false) {
  if (!ts) return '';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  const base = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return withSeconds ? `${base}:${pad(d.getSeconds())}` : base;
}

// Short messages share one toolbar. Approach from the lower half to use it below.
document.addEventListener('pointermove', event => {
  if (event.buttons || event.pointerType === 'touch') return;
  const bubble = event.target.closest('.msg:not(.readable) .bubble');
  if (!bubble) return;
  const rect = bubble.getBoundingClientRect();
  const bottom = event.clientY >= rect.top + rect.height / 2;
  const msg = bubble.closest('.msg');
  if (msg.classList.contains('tools-below') !== bottom) msg.classList.toggle('tools-below', bottom);
}, {passive:true});

// Keep numeric anchors only. A paragraph offset survives prepended history and reflow.
const readingMarks = new Map();
function readingKey(id) { return JSON.stringify([currentRoom, id]); }

function readingPosition(body, top) {
  const rect = body.getBoundingClientRect();
  const mark = { offset:rect.top-top, width:rect.width, height:rect.height };
  const nodes = body.children;
  let lo = 0, hi = nodes.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (nodes[mid].getBoundingClientRect().bottom < top + 48) lo = mid + 1;
    else hi = mid;
  }
  if (nodes[lo]) {
    mark.index = lo;
    mark.delta = nodes[lo].getBoundingClientRect().top - top;
  }
  return mark;
}

function toggleReading(button, event) {
  event.preventDefault();
  const msg = button.closest('.msg');
  const report = msg.querySelector('details.longReport');
  const body = report.querySelector('.report-body');
  const summary = report.querySelector('summary');
  const feed = $('#feed');
  const top = feed.getBoundingClientRect().top;
  const key = readingKey(msg.id.slice(4));
  const open = !report.open;
  const mark = open ? readingMarks.get(key) : readingPosition(body, top);
  if (!open) {
    readingMarks.delete(key);
    if (readingMarks.size >= 200) readingMarks.delete(readingMarks.keys().next().value);
    readingMarks.set(key, mark);
  }
  report.open = open;
  for (const btn of msg.querySelectorAll('button[data-ac-click="toggleReading"]')) {
    btn.textContent = open ? '折叠' : '展开';
    btn.setAttribute('aria-expanded', String(open));
  }
  const align = (el, offset) => {
    feed.scrollTop += (el.getBoundingClientRect().top - top - offset) / (feed.getBoundingClientRect().height / feed.offsetHeight || 1);
  };
  if (!open) {
    summary.querySelector('.report-hint').textContent = '继续阅读';
    summary.focus({preventScroll:true});
    align(msg, 10);
  } else if (mark) {
    const rect = body.getBoundingClientRect();
    const node = body.children[mark.index];
    if (Math.abs(rect.width-mark.width)<1 && Math.abs(rect.height-mark.height)<1) {
      align(body, Math.min(mark.offset, feed.clientHeight - 48));
    } else if (node && mark.index > 0) {
      align(node, mark.delta);
    } else {
      align(body, mark.offset < 0 ? mark.offset * rect.height / Math.max(mark.height, 1) : mark.offset);
    }
  } else {
    align(msg, 10);
  }
  watchScroll();
}

function renderReport(m, open, mark) {
  return '<details class="longReport"' + (open ? ' open' : '') + '>' +
    '<summary data-ac-click="toggleReading"><span class="report-hint">' +
    (mark ? '继续阅读' : '展开全文') + '</span> · ' + m.text.length +
    ' 字<span class="report-preview">' + esc(m.text.slice(0,175)) + '…</span></summary>' +
    '<div class="report-body">' + renderMd(m.text) + '</div></details>';
}


function bubble(m) {
  if (m.authorType === 'system') return `<div class="sys" id="msg-${m.id}"><span>${esc(m.text)}</span></div>`;
  const me = m.authorType === 'human';
  const mentionMe = isMentioningMe(m);
  const mem = state.members.find((a) => a.id === m.authorId);
  const role = mem && mem.role ? `<span class="role">${esc(mem.role)}</span>` : '';
  const sim = m.simulated ? '<span class="role">模拟</span>' : '';
  const finalDeliv = isFinalDelivery(m);
  const meBadge = mentionMe ? '<span class="metag">@你</span>' : '';
  const finalBadge = finalDeliv ? '<span class="finaltag">✅ 终稿已交付 · 待你拍板</span>' : '';
  const thoughtHtml = renderThoughtFold(m.thought);
  const lines = (m.text.match(/\n/g) || []).length;
  const readable = m.text.length > 360 || lines >= 7;
  const mark = readable && readingMarks.get(readingKey(m.id));
  const open = readable && !mark && m.text.length <= 1500 && lines < 28;
  const html = readable ? renderReport(m, open, mark) : renderMd(m.text);
  const delivHtml = renderDeliverableBar(m);
  const routingHtml = renderRoutingBar(m);
  const taskCardHtml = typeof renderTaskCard === 'function' ? renderTaskCard(m) : '';
  const fold = readable ? '<button class="report-toggle" data-ac-click="toggleReading" aria-expanded="' +
    open + '">' + (open ? '折叠' : '展开') + '</button>' : '';
  const actions = where => `      <div class="msgacts ${where}" role="group" aria-label="消息操作">
        <button data-ac-click="setReply" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="引用回复：把这条消息作为引用背景，接着向下追问或补充">回复</button>
        <button class="${m.pinned ? 'pinned' : ''}" data-ac-click="togglePin" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="${m.pinned ? '取消置顶这条结论' : '置顶关键结论：固定显示在聊天区顶部，方便随时回看'}">${m.pinned ? '已置顶' : '置顶'}</button>
        <button data-ac-click="msgToTask" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="转为动态任务：把这条消息加入右侧任务清单，未完成任务会自动同步给所有 Agent">转任务</button>
        <button data-ac-click="copyMsg" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="复制这条消息的完整纯文本内容">复制</button>
        <button class="danger-act" data-ac-click="recallMsg" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="撤回消息：从当前对话中删除，不再进入后续 Agent 上下文；撤回自己发的消息会自动放回输入框方便修改重发">撤回</button>
        ${fold}
      </div>
`;
  let quoteHtml = '';
  if (m.replyTo) {
    const ref = (state.messages || []).find((x) => x.id === m.replyTo);
    if (ref) {
      quoteHtml = `<div class="quote" data-ac-click="jumpToMsg" data-ac-click-0="${esc(JSON.stringify(ref.id))}" title="点击定位原消息">↩ #${ref.seq} ${esc(ref.authorName)}：${esc(String(ref.text).replace(/\n/g, ' ').slice(0, 70))}</div>`;
    }
  }
  const avHtml = me
    ? `<span class="av me">我</span>`
    : `<span class="av" style="--h:${avHue(m.authorName)}">${esc(avGlyph(m.authorName))}</span>`;
  const isLong = m.text.length > 140 || lines >= 4;
  return `<div class="msg ${readable ? "readable" : ""} ${me ? 'me' : ''} ${isLong ? 'long' : ''} ${m.simulated ? 'sim' : ''} ${mentionMe ? 'mention-me' : ''}" id="msg-${m.id}">
    ${avHtml}
    <div class="mcol">
      <div class="who"><b>${esc(m.authorName)}</b>${role}${sim}${meBadge}${finalBadge}<span class="msg-ts" title="${esc(fmtMsgTime(m.ts, true))}">${esc(fmtMsgTime(m.ts))}</span><span class="seq">#${m.seq}</span></div>
      ${actions("actions-top")}
      <div class="bubble md">${thoughtHtml}${quoteHtml}${html}${delivHtml}${routingHtml}${taskCardHtml}</div>
      ${readable ? actions("actions-bottom") : ""}
    </div>
  </div>`;
}

/* ---------- v5: 引用回复 / 结论置顶 / 消息转任务 ---------- */
let replyToMsg = null;
function setReply(mid) {
  const m = (state.messages || []).find((x) => x.id === mid);
  if (!m) return;
  replyToMsg = m;
  $('#replyText').textContent = `↩ 回复 #${m.seq} ${m.authorName}：${String(m.text).replace(/\n/g, ' ').slice(0, 80)}`;
  $('#replyBar').classList.add('show');
  $('#input').focus();
}
function clearReply() {
  replyToMsg = null;
  $('#replyBar').classList.remove('show');
}
function jumpToMsg(mid) {
  const el = document.getElementById('msg-' + mid);
  if (!el) { toast('该消息不在当前页，可点顶部「加载更早」'); return; }
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  el.classList.add('flash');
  setTimeout(() => el.classList.remove('flash'), 1400);
}
function renderPinBar() {
  const bar = $('#pinBar');
  if (!bar) return;
  const pins = state.pinned || [];
  if (!pins.length) { bar.classList.remove('show'); bar.innerHTML = ''; return; }
  bar.innerHTML = `<span style="color:var(--warn);font-weight:500">📌 置顶结论(${pins.length})：</span>` +
    pins.slice(0, 5).map((m) =>
      `<span class="pinpill" data-ac-click="jumpToMsg" data-ac-click-0="${esc(JSON.stringify(m.id))}" title="${esc(m.text.slice(0, 200))}">#${m.seq} ${esc(m.authorName)}：${esc(m.text.replace(/\n/g, ' ').slice(0, 36))}</span>`
    ).join('') +
    `<button class="ghost" style="margin-left:auto;padding:1px 7px;font-size:11px" data-ac-click="copyPinnedSummary" title="一键复制全部置顶结论为 Markdown">复制汇总</button>`;
  bar.classList.add('show');
}
function copyPinnedSummary() {
  const pins = (state.pinned || []).slice().reverse();
  if (!pins.length) return;
  const room = roomOf();
  const md = `## ${room ? room.name : 'AgentChat'} · 关键结论汇总\n\n` +
    pins.map((m, i) => `${i + 1}. **#${m.seq} ${m.authorName}**：${m.text}`).join('\n\n');
  const done = () => toast('已复制全部置顶结论');
  if (navigator.clipboard) navigator.clipboard.writeText(md).then(done).catch(() => fallbackCopy(md, done));
  else fallbackCopy(md, done);
}
async function togglePin(mid) {
  if (!currentRoom) return;
  try {
    const r = await api('/api/human/messages/pin', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, msgId: mid }),
    });
    toast(r.pinned ? '📌 已置顶为关键结论' : '已取消置顶');
    refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}
function recallMsg(mid) {
  if (!currentRoom) return;
  const m = (state.messages || []).find((x) => x.id === mid);
  if (!m) return;
  const isMe = m.authorType === 'human';
  const preview = String(m.text || '').replace(/\s+/g, ' ').slice(0, 60);
  const tip = isMe
    ? `流程拍板与验收依据不能撤回。其他消息撤回后将从当前对话移除，不再进入后续 Agent 上下文，并自动把原文放回输入框方便你修改重发。\n\n消息 #${m.seq}：${preview}`
    : `撤回后将从当前对话移除这条消息，不再进入后续 Agent 上下文。\n\n消息 #${m.seq}（${m.authorName}）：${preview}`;
  askConfirm('撤回这条消息？', tip, async () => {
    try {
      const r = await api('/api/human/messages/recall', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roomId: currentRoom, msgId: mid }),
      });
      if (isMe && r.recalled && r.recalled.text) {
        const inp = $('#input');
        if (inp && !inp.value.trim()) {
          inp.value = r.recalled.text;
          autoGrow(inp);
          inp.focus();
        }
      }
      toast(isMe ? '↩ 已撤回并放回输入框，可修改后重发' : '↩ 已撤回该条消息');
      await refresh();
    } catch (e) { toast('撤回失败：' + e.message); }
  });
}
async function msgToTask(mid) {
  const m = (state.messages || []).find((x) => x.id === mid);
  if (!m || !currentRoom) return;
  const text = String(m.text).replace(/\s+/g, ' ').trim().slice(0, 120);
  try {
    await api('/api/human/tasks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, text: `[#${m.seq}] ${text}` }),
    });
    toast('📋 已转为动态任务');
    refresh();
  } catch (e) { toast('转任务失败：' + e.message); }
}

function copyMsg(btn, text) {
  const done = () => { btn.textContent = '已复制'; setTimeout(() => btn.textContent = '复制', 1200); };
  if (navigator.clipboard) navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  else fallbackCopy(text, done);
}
function fallbackCopy(text, done) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); done(); } catch (e) { toast('复制失败'); }
  ta.remove();
}

/* ---------- 消息播报（TTS）：确保大家能"听到"群里说了什么 ---------- */
function toggleTTS() {
  const on = localStorage.getItem('ac_tts') !== '1';
  localStorage.setItem('ac_tts', on ? '1' : '0');
  updateTTSBtn();
  toast(on ? '已开启语音播报：新消息会朗读出来' : '已关闭语音播报');
  if (!on && window.speechSynthesis) speechSynthesis.cancel();
}
function updateTTSBtn() {
  const on = localStorage.getItem('ac_tts') === '1';
  const it = $('#moreTtsItem');
  if (it) it.innerHTML = `<span>🔊 语音播报：${on ? '开' : '关'}</span>`;
}
function toggleMoreMenu(e) {
  if (e && e.stopPropagation) e.stopPropagation();
  closeMembersPop();
  closeQuickAtPop();
  $('#morePop').classList.toggle('show');
}
function closeMoreMenu() {
  const p = $('#morePop');
  if (p) p.classList.remove('show');
}
function toggleMembersPop(e) {
  if (e && e.stopPropagation) e.stopPropagation();
  closeMoreMenu();
  closeQuickAtPop();
  const p = $('#membersPop');
  if (p) p.classList.toggle('show');
}
function closeMembersPop() {
  const p = $('#membersPop');
  if (p) p.classList.remove('show');
}
function toggleQuickAtPop(e) {
  if (e && e.stopPropagation) e.stopPropagation();
  closeMoreMenu();
  closeMembersPop();
  const b = $('#quickAtBar');
  if (b) b.classList.toggle('pop-open');
}
function closeQuickAtPop() {
  const b = $('#quickAtBar');
  if (b) b.classList.remove('pop-open');
}
function closeBrMore() {
  const d = $('#brMoreActs');
  if (d) d.open = false;
}
function speakNew() {
  if (localStorage.getItem('ac_tts') !== '1' || !window.speechSynthesis) return;
  for (const m of state.messages || []) {
    if (m.seq <= lastSpokenSeq || m.authorType === 'system') continue;
    lastSpokenSeq = m.seq;
    const txt = `${m.authorName}说：${String(m.text).slice(0, 180)}`;
    try {
      const u = new SpeechSynthesisUtterance(txt);
      u.lang = 'zh-CN'; u.rate = 1.05;
      speechSynthesis.speak(u);
    } catch (e) { /* 朗读失败不影响聊天 */ }
  }
}

/* ---------- 任务列表（无限量添加） ---------- */
let lastTasksSig = '';
function toggleDrawer(open = !drawerOpen) {
  if (open) toggleTeamPanel(false);
  drawerOpen = open;
  $('#drawer').classList.toggle('show', drawerOpen);
  document.body.classList.toggle('drawer-open', drawerOpen);
  if (drawerOpen) setTimeout(() => $('#taskInput').focus(), 60);
}
function renderTasks() {
  const tasks = state.tasks || [];
  const tSig = `${currentRoom}|${$('#taskAssignee').dataset.sig}|` + tasks.map((t) => `${t.id}:${t.done ? 1 : 0}:${t.status || ''}:${t.assignee || ''}:${t.text || ''}`).join('|');
  if (tSig === lastTasksSig) return;
  lastTasksSig = tSig;
  const box = $('#taskList');
  const stLabel = { todo: '待办', doing: '进行中', done: '已完成' };
  box.innerHTML = tasks.length ? tasks.map((t) => {
    const st = t.status || (t.done ? 'done' : 'todo');
    return `<div class="task ${t.done ? 'done' : ''}" data-task-id="${t.id}">
       <input type="checkbox" ${t.done ? 'checked' : ''} data-ac-change="toggleTask" data-ac-change-0="${t.id}">
       <div class="tt">
         <div class="md">${renderMd(t.text)}</div>
         <div class="tmeta">
           <span class="tst ${st}" data-ac-click="cycleTaskStatus" data-ac-click-0="${t.id}" data-ac-click-1="${esc(JSON.stringify(st))}" title="点击切换状态">${stLabel[st] || '待办'}</span>
           ${t.assignee ? `<span class="tass">@${esc(t.assignee)}</span>` : ''}
         </div>
       </div>
       ${!t.done && st==='todo' && !t.assignee ? `<select class="task-recipient" aria-label="任务 ${t.id} 执行人">${taskOptionsHtml()}</select>` : ''}
       ${t.done || st==='doing' ? '' : `<button type="button" class="tgo" data-ac-click="dispatchTask" data-ac-click-0="${t.id}" aria-label="派发任务" data-tip="一键派发到群里（@负责人开干）">${ico('send-up')}</button>`}
       <button type="button" class="tdel" data-ac-click="delTask" data-ac-click-0="${t.id}" aria-label="删除任务" title="删除">✕</button>
     </div>`;
  }).join('')
    : '<div class="empty" style="margin-top:24px">还没有任务，在上面输入添加。</div>';
  const undone = tasks.filter((t) => !t.done).length;
  $('#taskCount').textContent = undone ? String(undone) : '';
  $('#taskStat').textContent = `共 ${tasks.length} 个 · 待办 ${undone}`;
}
const pendingAttachments = { chat: [], task: [], wizard: [] };
let activeAttachTarget = 'chat';
let activeAttachRoom = '';
function targetRoom(target) {
  return target==='wizard' ? (typeof wizRoomId!=='undefined' && wizRoomId || '') : currentRoom;
}

function pickAttachments(target) {
  activeAttachTarget = target || 'chat';
  activeAttachRoom = targetRoom(activeAttachTarget);
  if (!activeAttachRoom) {toast('请先保存空间再加附件');return;}
  const fi = $('#attachFileInput');
  if (!fi) return;
  fi.value = '';
  fi.click();
}

function removePendingAttach(target, idx) {
  const arr = pendingAttachments[target];
  if (!arr) return;
  arr.splice(idx, 1);
  renderAttachBar(target);
}

function renderAttachBar(target) {
  const map = { chat: '#chatAttachBar', task: '#taskAttachBar', wizard: '#wizAttachBar' };
  const el = $(map[target]);
  if (!el) return;
  const arr = pendingAttachments[target] || [];
  el.innerHTML = arr.map((a, idx) => {
    const thumb = a.isImage ? `<img data-attachment="${esc(a.previewUrl)}" alt="${esc(a.name)}">` : '<span>📄</span>';
    return `<span class="attach-chip" data-tip="${esc(a.path)}">${thumb}<span class="aname">${esc(a.name)}</span>` +
      `<button type="button" aria-label="移除附件" data-ac-click="removePendingAttach" data-ac-click-0="${esc(JSON.stringify(target))}" data-ac-click-1="${idx}">✕</button></span>`;
  }).join('');
}

function _formatAttachLines(list) {
  return (list || []).map((a) => (a.isImage ? `![${a.name}](${a.fileUri})` : `[${a.name}](${a.fileUri})`)).join('\n');
}

async function uploadFilesToTarget(fileList, target) {
  const files = Array.from(fileList || []).filter(Boolean);
  if (!files.length) return;
  const rid = targetRoom(target);
  if (!rid) {toast('请先保存空间再加附件');return;}
  if (target==='task' && pendingTaskRequests.get(rid)?.busy) {toast('等当前任务受理后再添加附件');return;}
  const key=rid+'/'+target;
  fileTransfers.set(key,(fileTransfers.get(key)||0)+1);
  try {
    for (const f of files) {
      try {
        const dataUrl = await new Promise((resolve, reject) => {
          const rd = new FileReader();
          rd.onload = () => resolve(rd.result);
          rd.onerror = () => reject(new Error('读取本地文件失败'));
          rd.readAsDataURL(f);
        });
        const fname = f.name || (`pasted_${Date.now()}.png`);
        const res = await api('/api/human/upload', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ roomId: rid, filename: fname, dataBase64: dataUrl }),
        });
        if (res && res.ok) {
          if (target === 'wizard') {
            if (rid!==targetRoom(target) || !$('#wizardMask')?.classList.contains('show')) {
              toast('已离开原向导，附件未加入新空间');continue;
            }
            const ta = $('#wPromptText');
            const line = res.isImage ? `![${res.name}](${res.fileUri})` : `[${res.name}](${res.fileUri})`;
            if (ta) {
              ta.value = (ta.value ? ta.value.replace(/\s+$/, '') + '\n' : '') + line;
              if (typeof saveWizDraft === 'function') saveWizDraft();
            }
            pendingAttachments.wizard.push(res);
            renderAttachBar('wizard');
          } else if (rid!==currentRoom || (target==='task' && $('#taskInput').dataset.rid!==rid)) {
            if (target==='task') taskDraft(rid).files.push(res);
            else {
              const d = roomDraftByRoom[rid] ||= {rawText:'',attachments:[],replySnap:null};
              d.attachments.push(res);
            }
            toast('附件已放回原空间草稿');continue;
          } else {
            pendingAttachments[target].push(res);
            renderAttachBar(target);
          }
          toast(`📎 已附加：${res.name}`);
        }
      } catch (err) {
        toast('附件上传失败：' + (err.message || err));
      }
    }
  } finally {
    const n=fileTransfers.get(key)-1;
    if (n>0) fileTransfers.set(key,n); else fileTransfers.delete(key);
  }
}

function _bindPasteAndDrop(el, target) {
  if (!el) return;
  el.addEventListener('paste', (e) => {
    const cd = e.clipboardData;
    if (!cd) return;
    const files = [];
    if (cd.items) {
      for (const it of cd.items) {
        if (it.kind === 'file') {
          const f = it.getAsFile();
          if (f) files.push(f);
        }
      }
    } else if (cd.files && cd.files.length) {
      files.push(...cd.files);
    }
    if (files.length) {
      e.preventDefault();
      uploadFilesToTarget(files, target);
    }
  });
  el.addEventListener('dragover', (e) => {
    if (e.dataTransfer && e.dataTransfer.types && Array.from(e.dataTransfer.types).includes('Files')) {
      e.preventDefault();
      el.classList.add('drop-hover');
    }
  });
  el.addEventListener('dragleave', () => el.classList.remove('drop-hover'));
  el.addEventListener('drop', (e) => {
    el.classList.remove('drop-hover');
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      e.preventDefault();
      uploadFilesToTarget(e.dataTransfer.files, target);
    }
  });
}

if ($('#attachFileInput')) {
  $('#attachFileInput').addEventListener('change', (e) => {
    if (e.target.files && e.target.files.length) {
      if (!activeAttachRoom || activeAttachRoom!==targetRoom(activeAttachTarget)) {
        toast('空间已变化，未上传文件');return;
      }
      uploadFilesToTarget(e.target.files, activeAttachTarget);
    }
  });
}
_bindPasteAndDrop($('#chatInputCard'), 'chat');
_bindPasteAndDrop($('#taskAddBox'), 'task');
_bindPasteAndDrop($('#wPromptText'), 'wizard');

// 为所有弹窗统一补齐右上角关闭小叉（×），并支持点击半透明遮罩关闭
document.querySelectorAll('.mask').forEach((mask) => {
  const modal = mask.querySelector('.modal');
  if (!modal) return;
  const isAsk = mask.id === 'askMask';
  const isWiz = mask.id === 'wizardMask';
  if (!isWiz && !modal.querySelector('.modal-x')) {
    const xBtn = document.createElement('button');
    xBtn.type = 'button';
    xBtn.className = 'modal-x';
    xBtn.setAttribute('aria-label', '关闭弹窗');
    xBtn.setAttribute('data-tip', '关闭此窗口 (Esc)');
    xBtn.textContent = '✕';
    xBtn.addEventListener('click', () => (isAsk ? closeAsk(false) : closeAll()));
    modal.insertBefore(xBtn, modal.firstChild);
  }
  if (!isWiz && !mask.getAttribute('data-ac-click')) {
    mask.addEventListener('click', (e) => {
      if (e.target === mask) {
        if (isAsk) closeAsk(false);
        else closeAll();
      }
    });
  }
});

const pcTaskDrafts = new Map();
const pendingTaskRequests = new Map();
const fileTransfers = new Map();
const uploadingTo = (rid, target) => fileTransfers.get(rid + '/' + target) > 0;
function taskDraft(rid) {
  if (!pcTaskDrafts.has(rid)) pcTaskDrafts.set(rid, {text:'', files:[], selected:''});
  return pcTaskDrafts.get(rid);
}
const taskOptionsHtml = () => '<option value="">选择执行人</option>' +
  (state?.members||[]).map(m => `<option value="${esc(m.id)}" ${m.listenMode==='unconfirmed'?'disabled':''}>@${esc(m.name)}${m.listenMode==='unconfirmed'?' · 未接入':''}</option>`).join('') +
  '<option value="@all">发给全部成员</option>';
function renderTaskComposer(rid) {
  const input = $('#taskInput'), sel = $('#taskAssignee'), d = taskDraft(rid);
  const ready = !!rid && state?.room?.id === rid;
  if (input.dataset.rid !== (rid || '')) {
    input.dataset.rid = rid || '';
    input.value = d.text;
    pendingAttachments.task = d.files;
    renderAttachBar('task');
  }
  const sig = ready ? JSON.stringify([rid, state.members.map(m=>[m.id,m.name,m.listenMode])]) : '';
  if (sel.dataset.sig !== sig || sel.value !== d.selected) {
    sel.dataset.sig = sig;
    sel.innerHTML = ready ? taskOptionsHtml() : '<option value="">正在同步…</option>';
    if (ready && ![...sel.options].some(o=>o.value===d.selected && !o.disabled)) d.selected = '';
    sel.value = ready ? d.selected : '';
  }
  const busy = !!pendingTaskRequests.get(rid)?.busy;
  for (const el of document.querySelectorAll('#taskAddBox input,#taskAddBox select,#taskAddBox button')) {
    el.disabled = !ready || busy;
  }
}
$('#taskInput').addEventListener('input', e=>{
  const rid = e.target.dataset.rid;
  if (rid && rid === currentRoom) taskDraft(rid).text = e.target.value;
});
$('#taskAssignee').addEventListener('change', e=>{
  if (currentRoom && state?.room?.id===currentRoom) taskDraft(currentRoom).selected = e.target.value;
});

function taskContext(rid) {
  return {roomId:rid, taskRound:state.room.roundId,
    taskRoster:state.members.map(m=>[m.id,m.name,m.listenMode])};
}
function requestTask(rid, data, existing) {
  const key = existing ? rid + ':' + data.taskId : rid;
  const prior = pendingTaskRequests.get(key);
  if (prior?.busy || !rid || currentRoom !== rid || state.room.id !== rid) return;
  const signature=JSON.stringify(data);
  const issue=async()=>{
    if (rid!==currentRoom || pendingTaskRequests.get(key)?.busy) return;
    const pending = {signature,busy:true,operationId: prior?.signature===signature ?
      prior.operationId : crypto.randomUUID().replaceAll('-','')};
    pendingTaskRequests.set(key,pending);
    renderTaskComposer(rid);
    try {
      const res = await api(existing?'/api/human/tasks/dispatch':'/api/human/tasks',{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({...data,operationId:pending.operationId}),
      });
      if (!res?.taskId || !Array.isArray(res.jobIds)) throw Error('未能核实任务回执');
      pendingTaskRequests.delete(key);
      if (!existing) {
        const d=taskDraft(rid);
        const text=[d.text.trim(),_formatAttachLines(d.files)].filter(Boolean).join('\n');
        if (text===data.text) {
          d.text=''; d.files.length=0; d.selected='';
          if (rid===currentRoom) { $('#taskInput').value='';renderAttachBar('task'); }
        }
      }
      const n=res.jobIds.length;
      toast((res.replayed?'已核实原单 · ':'')+(n?`已派出 ${n} 单`:'已记待办'));
      if (currentRoom===rid) refresh().catch(()=>toast('已受理，请稍后刷新'));
    } catch (e) {
      if (e.status >= 400 && e.status < 500) {
        pendingTaskRequests.delete(key);
        toast(e.message);
        if (e.code==='task_changed'||e.code==='task_already_sent') refresh();
      } else toast('回执未确认，已保留原稿。原内容再次提交会沿用原单号。');
    } finally {
      pending.busy=false;
      if (currentRoom===rid) renderTaskComposer(rid);
    }
  };
  if (data.team && (existing || data.dispatch)) {
    const people = data.taskRoster.map(row=>row[1]);
    if (!people.length) {toast('本空间还没有成员');return;}
    askConfirm('发给全部成员？',`将为${people.join('、')}分别派发，共 ${people.length} 单。`, issue);
  } else return issue();
}
function taskTarget(selected,text,control) {
  if (selected==='@all') return {team:true};
  if (selected) return {assignee:selected};
  if (/[@＠]\**(?:all|全体|所有人)/i.test(text)) return {team:true};
  if (/(?:^|[^a-zA-Z0-9._%+-])[@＠]/.test(text)) return {};
  control.focus();
  try {control.showPicker?.();} catch (_) {}
  toast('请选择执行人或在任务中 @成员');
  return null;
}
function addTask(dispatch) {
  const rid=currentRoom;
  if (!rid || state.room?.id!==rid || $('#taskInput').dataset.rid!==rid) return;
  if (uploadingTo(rid,'task')) {toast('请稍候，附件仍在上传');return;}
  const d=taskDraft(rid);
  d.text=$('#taskInput').value;
  const text=[d.text.trim(),_formatAttachLines(d.files)].filter(Boolean).join('\n');
  if (!text) {$('#taskInput').focus();return;}
  const ctl=$('#taskAssignee');
  const target=dispatch?taskTarget(ctl.value,text,ctl):{assignee:ctl.value==='@all'?'':ctl.value};
  if (!target) return;
  return requestTask(rid,{...(dispatch?taskContext(rid):{roomId:rid}),text,dispatch, ...target},false);
}
function dispatchTask(id) {
  const task=state?.tasks?.find(t=>t.id===Number(id)), rid=currentRoom;
  if (!task || task.done || !rid || state.room.id!==rid) return;
  let target={};
  if (!task.assignee) {
    const ctl=document.querySelector('[data-task-id="'+task.id+'"] .task-recipient');
    if (!ctl) return;
    target=taskTarget(ctl.value,task.text,ctl);
    if (!target) return;
  }
  return requestTask(rid,{...taskContext(rid),taskId:task.id,...target},true);
}
async function cycleTaskStatus(id, cur) {
  const next = cur === 'todo' ? 'doing' : (cur === 'doing' ? 'done' : 'todo');
  try {
    await api('/api/human/tasks/update', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ taskId: id, status: next }),
    });
    refresh();
  } catch (e) { toast('更新失败：' + e.message); }
}
async function toggleTask(id) {
  try {
    await api('/api/human/tasks/toggle', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ taskId: id }),
    });
    refresh();
  } catch (e) { toast('操作失败：' + e.message); }
}
async function delTask(id) {
  try {
    await api('/api/human/tasks/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ taskId: id }),
    });
    refresh();
  } catch (e) { toast('删除失败：' + e.message); }
}
async function clearDoneTasks() {
  if (!currentRoom) return;
  try {
    await api('/api/human/tasks/clear', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom }),
    });
    refresh();
  } catch (e) { toast('清理失败：' + e.message); }
}

function toggleSidebar() {
  const aside = document.querySelector('aside');
  const bd = $('#sideBackdrop');
  if (document.body.classList.contains('vp-narrow') || window.innerWidth <= 760) {
    const open = !aside.classList.contains('open');
    aside.classList.toggle('open', open);
    if (bd) bd.classList.toggle('show', open);
  } else {
    document.body.classList.toggle('side-collapsed');
  }
}
function closeSideDrawer() {
  const aside = document.querySelector('aside');
  const bd = $('#sideBackdrop');
  if (aside) aside.classList.remove('open');
  if (bd) bd.classList.remove('show');
}

const pendingSendByRoom = {};
const roomDraftByRoom = {};

function _saveCurrentRoomDraft(rid) {
  if (!rid) return;
  const inp = $('#input');
  roomDraftByRoom[rid] = {
    rawText: inp ? inp.value : '',
    attachments: pendingAttachments.chat.slice(),
    replySnap: replyToMsg ? { ...replyToMsg } : null,
  };
}

function _applyRoomDraft(rid) {
  renderTaskComposer(rid);
  const inp = $('#input');
  const d = roomDraftByRoom[rid] || null;
  if (inp) {
    inp.value = d ? (d.rawText || '') : '';
    autoGrow(inp);
  }
  pendingAttachments.chat.length = 0;
  if (d && Array.isArray(d.attachments) && d.attachments.length) {
    pendingAttachments.chat.push(...d.attachments);
  }
  renderAttachBar('chat');
  clearReply();
  if (d && d.replySnap) {
    replyToMsg = { ...d.replySnap };
    const rt = $('#replyText');
    if (rt) rt.textContent = `↩ 回复 #${d.replySnap.seq} ${d.replySnap.authorName}：${String(d.replySnap.text || '').replace(/\n/g, ' ').slice(0, 80)}`;
    const rb = $('#replyBar');
    if (rb) rb.classList.add('show');
  }
}


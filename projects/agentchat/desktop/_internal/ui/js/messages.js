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
  const html = m.text.length>1500 ? '<details class="longReport"><summary>'+esc(m.text.slice(0,175))+'… 展开全文（'+m.text.length+' 字）</summary>'+renderMd(m.text)+'</details>':renderMd(m.text);
  const delivHtml = renderDeliverableBar(m);
  const routingHtml = renderRoutingBar(m);
  const raw = esc(JSON.stringify(m.text));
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
  const isLong = String(m.text || '').length > 140 || (String(m.text || '').match(/\n/g) || []).length >= 4;
  return `<div class="msg ${me ? 'me' : ''} ${isLong ? 'long' : ''} ${m.simulated ? 'sim' : ''} ${mentionMe ? 'mention-me' : ''}" id="msg-${m.id}">
    ${avHtml}
    <div class="mcol">
      <div class="who"><b>${esc(m.authorName)}</b>${role}${sim}${meBadge}${finalBadge}<span class="msg-ts" title="${esc(fmtMsgTime(m.ts, true))}">${esc(fmtMsgTime(m.ts))}</span><span class="seq">#${m.seq}</span></div>
      <div class="msgacts">
        <button data-ac-click="setReply" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="引用回复：把这条消息作为引用背景，接着向下追问或补充">回复</button>
        <button class="${m.pinned ? 'pinned' : ''}" data-ac-click="togglePin" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="${m.pinned ? '取消置顶这条结论' : '置顶关键结论：固定显示在聊天区顶部，方便随时回看'}">${m.pinned ? '已置顶' : '置顶'}</button>
        <button data-ac-click="msgToTask" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="转为动态任务：把这条消息加入右侧任务清单，未完成任务会自动同步给所有 Agent">转任务</button>
        <button data-ac-click="copyMsg" data-ac-click-0="${raw}" data-tip="复制这条消息的完整纯文本内容">复制</button>
        <button class="danger-act" data-ac-click="recallMsg" data-ac-click-0="${esc(JSON.stringify(m.id))}" data-tip="撤回消息：从当前对话中删除，不再进入后续 Agent 上下文；撤回自己发的消息会自动放回输入框方便修改重发">撤回</button>
      </div>
      <div class="bubble md">${thoughtHtml}${quoteHtml}${html}${delivHtml}${routingHtml}</div>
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
  drawerOpen = open;
  $('#drawer').classList.toggle('show', drawerOpen);
  document.body.classList.toggle('drawer-open', drawerOpen);
  if (drawerOpen) setTimeout(() => $('#taskInput').focus(), 60);
}
function renderTasks() {
  const tasks = state.tasks || [];
  const tSig = `${currentRoom}|` + tasks.map((t) => `${t.id}:${t.done ? 1 : 0}:${t.status || ''}:${t.assignee || ''}:${t.text || ''}`).join('|');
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
       ${t.done ? '' : `<button type="button" class="tgo" data-ac-click="dispatchTask" data-ac-click-0="${t.id}" aria-label="派发任务" data-tip="一键派发到群里（@负责人开干）">${ico('send-up')}</button>`}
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

function pickAttachments(target) {
  activeAttachTarget = target || 'chat';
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
  const rid = currentRoom || (wizState && wizState.roomId) || '';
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
          const ta = $('#wPromptText');
          const line = res.isImage ? `![${res.name}](${res.fileUri})` : `[${res.name}](${res.fileUri})`;
          if (ta) {
            ta.value = (ta.value ? ta.value.replace(/\s+$/, '') + '\n' : '') + line;
            if (typeof saveWizDraft === 'function') saveWizDraft();
          }
          pendingAttachments.wizard.push(res);
          renderAttachBar('wizard');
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
    if (e.target.files && e.target.files.length) uploadFilesToTarget(e.target.files, activeAttachTarget);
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

async function addTask(dispatch) {
  const rawText = $('#taskInput').value.trim();
  const attLines = _formatAttachLines(pendingAttachments.task);
  const text = [rawText, attLines].filter(Boolean).join('\n');
  if (!text || !currentRoom) return;
  const assignee = $('#taskAssignee') ? $('#taskAssignee').value : '';
  $('#taskInput').value = '';
  pendingAttachments.task.length = 0;
  renderAttachBar('task');
  try {
    await api('/api/human/tasks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roomId: currentRoom, text, assignee, dispatch: !!dispatch }),
    });
    if (dispatch) toast('已添加并派发到群聊');
    refresh();
  } catch (e) { toast('添加失败：' + e.message); }
}
async function dispatchTask(id) {
  try {
    await api('/api/human/tasks/dispatch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ taskId: id }),
    });
    toast('已派发到群聊');
    refresh();
  } catch (e) { toast('派发失败：' + e.message); }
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


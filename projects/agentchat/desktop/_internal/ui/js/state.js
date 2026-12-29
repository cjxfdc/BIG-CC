
Object.defineProperty(window, '__AC_PROVENANCE__', {
  value: Object.freeze({
    author: 'AgentChat',
    copyright: 'Copyright (c) 2026 AgentChat. All Rights Reserved.',
    sig: '',
    enc: '',
  }),
  writable: false, configurable: false, enumerable: false,
});
let state = { rooms: [], members: [], messages: [], tasks: [], lastSeq: 0, pendingMentions: [], presetRoles: [], taskCards: {}, stateRevision: 0 };
let appliedRoomRevision = new Map();
let currentRoom = null;
let oldestSeq = null;
let es = null;
let inviteCtx = { registered: null };
let lastSpokenSeq = 0;
let drawerOpen = false;

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ico = (id, cls = 'sm') => `<svg class="ic${cls ? ' ' + cls : ''}"><use href="#i-${id}"/></svg>`;
function avHue(name) {
  let h = 0;
  for (const ch of String(name || '')) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return h;
}
function avGlyph(name) {
  const s = String(name || '?').replace(/^[^\w\u4e00-\u9fa5]+/, '').trim() || '?';
  return /^[\u4e00-\u9fa5]/.test(s) ? s.slice(0, 1) : s.slice(0, 2).toUpperCase();
}
function cleanTitle(s) {
  return String(s || '');
}

function toast(text) {
  const t = $('#toast');
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('show'), 2200);
}

let lastModalFocusEl = null;

function rememberModalFocus() {
  const ae = document.activeElement;
  if (ae && ae !== document.body && !ae.closest('.mask')) lastModalFocusEl = ae;
}

function getZoomFactor() {
  const raw = document.documentElement.style.zoom || '';
  const n = parseFloat(raw);
  if (!isNaN(n) && n > 10) return n / 100;
  if (!isNaN(n) && n > 0) return n;
  return 1;
}

function syncViewportMode() {
  const z = getZoomFactor();
  const effW = (window.innerWidth || 1280) / z;
  const effH = (window.innerHeight || 800) / z;
  document.body.classList.toggle('vp-medium', effW <= 1060);
  document.body.classList.toggle('vp-narrow', effW <= 760);
  document.body.classList.toggle('vp-compact', effW <= 520 || effH <= 420);
  document.body.classList.toggle('vp-micro', effH <= 300);
}
window.addEventListener('resize', syncViewportMode);
if (typeof ResizeObserver !== 'undefined') {
  new ResizeObserver(() => syncViewportMode()).observe(document.documentElement);
}

async function api(path, opts) {
  const o = opts ? { ...opts } : {};
  const hdrs = { 'X-AgentChat-UI': '1', ...(o.headers || {}) };
  if (SESSION_TOKEN) hdrs['X-AgentChat-Token'] = SESSION_TOKEN;
  o.headers = hdrs;
  const r = await localFetch(path, o);
  if (!r.ok) {
    const failure=await r.json().catch(()=>({}));
    throw Object.assign(new Error(failure.error||r.statusText),{status:r.status,code:failure.code});
  }
  return r.json();
}

/* ---------- pywebview js_api（等待就绪） ---------- */
let _apiPromise = null;
function hostApi() {
  if (_apiPromise) return _apiPromise;
  _apiPromise = new Promise((resolve) => {
    const t0 = Date.now();
    (function poll() {
      if (window.pywebview && window.pywebview.api) return resolve(window.pywebview.api);
      if (Date.now() - t0 > 5000) return resolve(null);
      setTimeout(poll, 200);
    })();
  });
  return _apiPromise;
}

let prefsSynced = false;
let archOpen = false;
let collapsedGroups = {};
let uiPrefs = {
  flashOnMention: true,
  soundOnMention: true,
  showDoneBar: true,
  crispFont: true,
  bubbleWidth: 660,
  sendKey: 'enter',
  closeToTray: true,
  uiComplexity: 'simple',
};

function applyUiComplexity() {
  const mode = uiPrefs.uiComplexity === 'advanced' ? 'advanced' : 'simple';
  document.body.dataset.uiComplexity = mode;
}

function toggleUiComplexity() {
  const next = uiPrefs.uiComplexity === 'advanced' ? 'simple' : 'advanced';
  uiPrefs.uiComplexity = next;
  applyUiComplexity();
  saveServerPrefs({ uiComplexity: next });
  toast(next === 'simple' ? '已切换至简洁模式（已保留当前草稿与高级参数）' : '已展开高级配置区（当前草稿与参数保持不变）');
  if (typeof render === 'function') render();
}

function saveServerPrefs(patch) {
  api('/api/human/prefs', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  }).catch(() => {});
}

function setUiPref(key, val) {
  uiPrefs[key] = val;
  if (key === 'crispFont') {
    document.body.classList.toggle('font-sys', !val);
  }
  if (key === 'bubbleWidth') {
    document.documentElement.style.setProperty('--bubble-max', (Number(val) || 660) + 'px');
  }
  saveServerPrefs({ [key]: val });
  toast('已保存设置');
}

function syncPrefsFromServer(p) {
  if (!p || typeof p !== 'object') return;
  if (p.collapsedGroups && typeof p.collapsedGroups === 'object') collapsedGroups = p.collapsedGroups;
  if (Array.isArray(p.customTpls)) localStorage.setItem('ac_custom_tpls', JSON.stringify(p.customTpls));
  if (p.theme === 'custom' && p.customBg) {
    applyTheme('custom', p.customBg, true);
  } else if (p.theme && THEMES[p.theme]) {
    applyTheme(p.theme, null, true);
  }
  if (p.fontSize) applyFontSize(p.fontSize, true);
  if (p.uiZoom) applyUiZoom(p.uiZoom, true);
  for (const k of ['flashOnMention', 'soundOnMention', 'showDoneBar', 'crispFont', 'bubbleWidth', 'sendKey', 'closeToTray', 'uiComplexity']) {
    if (p[k] !== undefined) uiPrefs[k] = p[k];
  }
  document.body.classList.toggle('font-sys', uiPrefs.crispFont === false);
  document.documentElement.style.setProperty('--bubble-max', (Number(uiPrefs.bubbleWidth) || 660) + 'px');
  applyUiComplexity();
}

/* ---------- 数据 ---------- */
let roomReqGen = 0, requestOrder = 0, appliedOrder = 0;
let bootstrapData, baseline;
async function dashboard(room, before) {
  if(!bootstrapData) bootstrapData=await api('/api/human/bootstrap');
  const prior=(!before && baseline && baseline.room===room) ? baseline : null;
  const params=new URLSearchParams({room:room||'',cursor:prior?.cursor||''});
  const packet=await api('/api/human/delta?'+params+before);
  const changed = Object.keys(packet.state || {});
  const untouched = !packet.reset && !packet.append && changed.length === 0 && !!prior;
  const data = untouched ? prior.data : (packet.reset ? packet.state : {...prior.data,...packet.state});
  if(packet.append) data.messages=prior.data.messages.slice(packet.drop).concat(packet.append);
  return {room,data,cursor:packet.cursor,untouched,reset:!!packet.reset};
}
async function refresh() {
  const reqRoom = currentRoom;
  const reqGen = roomReqGen;
  try {
    const order=++requestOrder;
    const history = window.workbenchHistory;
    const before = history && history.room === reqRoom ? '&before=' + (history.seq + 1) : '';
    const snapshot = await dashboard(reqRoom,before);
    if(order<appliedOrder) return;
    if (reqGen !== roomReqGen || (reqRoom && reqRoom !== currentRoom)) return;
    if (history !== window.workbenchHistory) return;
    if (snapshot.untouched && !follow.forcing && !follow.held && !history &&
        follow.room === currentRoom && state.room?.id === currentRoom &&
        state.messages === snapshot.data.messages) {
      appliedOrder = order;
      return;
    }
    const {messages,...fields}=snapshot.data;
    const nextState={...bootstrapData,...fields,messages};
    if (nextState.room && reqRoom && nextState.room.id !== reqRoom) return;
    // 36-06: Drop stale out-of-order revision snapshots for the same room & epoch.
    // On reset or server restart (new stateEpoch), always reset the baseline revision so updates never stall.
    const nextEpoch = String(nextState.stateEpoch || '');
    const nextRev = Number(nextState.stateRevision || 0);
    const prevTrack = appliedRoomRevision.get(reqRoom || '') || null;
    const sameEpoch = !!(prevTrack && (!nextEpoch || !prevTrack.epoch || prevTrack.epoch === nextEpoch));
    if (!before && !snapshot.reset && reqRoom && sameEpoch && nextRev > 0 && prevTrack.rev > 0 && nextRev < prevTrack.rev) {
      return;
    }
    if (reqRoom && (snapshot.reset || !sameEpoch || nextRev >= (prevTrack?.rev || 0))) {
      appliedRoomRevision.set(reqRoom, { epoch: nextEpoch, rev: nextRev });
    }
    appliedOrder=order;
    if(!before) baseline=snapshot;
    if(follow.room===reqRoom && state.room?.id===reqRoom && follow.held && !history && !follow.forcing){
      nextState.messages=state.messages;
    }
    state = nextState;
    if (window.updateInbox) window.updateInbox();
    if (!prefsSynced && state.prefs) {
      prefsSynced = true;
      syncPrefsFromServer(state.prefs);
    }
    const activeRooms = (state.rooms || []).filter((r) => !r.archived);
    const firstPool = activeRooms.length ? activeRooms : (state.rooms || []);
    if (firstPool.length && !currentRoom) {
      currentRoom = firstPool[0].id;
      _applyRoomDraft(currentRoom);
      return refresh();
    }
    if (currentRoom && !state.rooms.some((r) => r.id === currentRoom)) {
      currentRoom = firstPool[0] ? firstPool[0].id : null;
      _applyRoomDraft(currentRoom);
      if(currentRoom)return refresh();
    }
    if (state.messages && state.messages.length) oldestSeq = state.messages[0].seq;
    const entering=follow.room!==currentRoom;
    if(entering)Object.assign(follow,{room:currentRoom,held:false,forcing:false,seen:state.lastSeq});
    render();
    if(entering && !history)feedNode.scrollTop=feedNode.scrollHeight;
    if(!follow.held)follow.seen=state.lastSeq;
    updateFollow();
    speakNew();
    loadPushList();
  } catch (e) {
    console.warn('刷新失败',e.name,e.stack?.split('\n')[1]);
    if (!SESSION_TOKEN || /会话凭据/.test(e.message)) toast('请通过桌面程序重新打开');
  }
}

function roomOf() { return state.rooms.find((r) => r.id === currentRoom); }
function modeObj(id, room = roomOf()) {
  if (id === 'custom' && room?.customMode) {
    const custom = room.customMode;
    return { name: custom.name, short: custom.name, desc: custom.instructions };
  }
  return (state.roomModes || []).find((m) => m.id === id) || null;
}

function fillModeSelect(selId, curVal) {
  const el = $('#' + selId);
  if (!el) return;
  el.innerHTML = `<option value="">自由协作（不限模式）</option>` +
    (state.roomModes || []).map((m) => `<option value="${esc(m.id)}">${esc(m.name)} — ${esc(m.desc)}</option>`).join('');
  el.value = curVal || '';
  if (['wMode','newMode'].includes(selId) || curVal === 'custom') {
    el.add(new Option('自定义模式', 'custom'));
    for (const name of Object.keys(state.prefs?.customRoomModes || {})) {
      if (['wMode','newMode'].includes(selId)) el.add(new Option('个人预设 · ' + name, 'preset:' + name));
    }
    el.value = curVal || '';
  }
}

function updateGroupDatalist() {
  const dl = $('#groupList');
  if (!dl) return;
  const gs = [...new Set((state.rooms || []).map((r) => r.groupName).filter(Boolean))];
  dl.innerHTML = gs.map((g) => `<option value="${esc(g)}">`).join('');
}


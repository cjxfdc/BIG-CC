function connectSSE() {
  if (es) es.close();
  if (!currentRoom) return;
  if (new URLSearchParams(location.search).get('nosse')) return; // 截图/演示模式跳过长连接
  try {
    const sseRoom = currentRoom;
    const sseGen = roomReqGen;
    const curEs = eventStream('/api/stream?room=' + encodeURIComponent(sseRoom));
    es = curEs;
    let timer;
    curEs.onmessage = (ev) => {
      if (es !== curEs || sseGen !== roomReqGen || sseRoom !== currentRoom) return;
      let appliedInline = false;
      try {
        const d = JSON.parse(ev.data || '{}');
        const msg=d.message;
        if (msg && state.room?.id===currentRoom && d.roomId===currentRoom &&
            msg.seq===state.lastSeq+1 && !window.workbenchHistory && !follow.held) {
          state.messages=state.messages.concat(msg).slice(-300);
          state.lastSeq=msg.seq;
          render();
          updateFollow();
          speakNew();
          // Skip redundant 80ms delta roundtrip for plain human messages without mentions/pipeline/collaboration side-effects.
          if (d.type === 'message' && msg.authorType === 'human' &&
              !(msg.mentions && msg.mentions.length) &&
              !state.pipeline && !state.members?.length) {
            appliedInline = true;
          }
        }
        if (d && d.type === 'push_pending') {
          if (d.roomId === currentRoom) loadPushList();
          return;
        }
      } catch (_) {}
      if (appliedInline) return;
      if (!timer) timer=setTimeout(()=>{
        timer=null;
        if(es===curEs && sseGen===roomReqGen && sseRoom===currentRoom) refresh();
      },80);
    };
    curEs.onerror = () => {
      if (es !== curEs) return;
      curEs.close();
      es = null;
      setTimeout(() => { if (sseGen === roomReqGen && sseRoom === currentRoom) connectSSE(); }, 3000);
    };
  } catch (e) { es = null; }
}
setInterval(() => {
  if (!document.hidden && state.liveProgress && state.liveProgress.length) renderLiveProgress();
}, 1000);

let _lastPollAt = 0;
setInterval(() => {
  const now = Date.now();
  const sseLive = !!(es && es.readyState === 1);
  if (!document.querySelector('#workbench[open]') && sseLive && (now - _lastPollAt) < 15000) return;
  _lastPollAt = now;
  refresh();
}, 4000);

/* ---------- 启动 / 截图演示参数 ---------- */
window.addEventListener('DOMContentLoaded',async function init() {
  try { await prepareSession(); }
  catch(e) {
    toast(e.message);
    const feed = document.getElementById('feedInner');
    if (feed) {
      feed.innerHTML = `<div style="max-width:420px;margin:18vh auto;padding:22px 24px;border-radius:14px;background:var(--panel2);box-shadow:var(--card-ring);text-align:center">
        <div style="font-size:15px;font-weight:600;margin-bottom:8px">安全会话未授权</div>
        <div style="font-size:13px;color:var(--ink2);line-height:1.6">当前页面受本机一次性会话保护。请直接通过桌面端 AgentChat 程序或右下角系统托盘图标重新打开主窗口。</div>
      </div>`;
    }
    return;
  }
  const demo = new URLSearchParams(location.search).get('demo');
  syncViewportMode();
  initAppearance();
  syncViewportMode();
  updateTTSBtn();
  await refresh();
  connectSSE();
  if (demo === 'invite') openInvite();
  if (demo === 'newroom') openNewRoom();
  if (demo === 'tasks') toggleDrawer();
  if (demo === 'dirs') openDirModal();
});

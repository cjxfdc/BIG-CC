"use strict";

(() => {
  const NATIVE = window.AgentChatNative || null;
  const apiBase = () => (NATIVE?.getApiBase ? NATIVE.getApiBase() : "/api/mobile/v1");
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtTime = (ms) => ms ? new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" }).format(new Date(ms)) : "";
  const fmtDate = (ms) => ms ? new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(new Date(ms)) : "";
  const fmtSize = (n) => n >= 1048576 ? (n / 1048576).toFixed(2) + " MB" : n >= 1024 ? (n / 1024).toFixed(1) + " KB" : (n || 0) + " B";
  const fmtRemain = (sec) => {
    const s = Math.max(0, Number(sec || 0));
    if (s >= 86400) return `${Math.floor(s / 86400)}天${Math.floor((s % 86400) / 3600)}时`;
    if (s >= 3600) return `${Math.floor(s / 3600)}时${Math.floor((s % 3600) / 60)}分`;
    return `${Math.max(1, Math.ceil(s / 60))}分`;
  };
  const fmtElapsed = (sec) => {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    if (s >= 3600) return `${Math.floor(s / 3600)}时${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}分${String(s % 60).padStart(2, "0")}秒`;
    if (s >= 60) return `${Math.floor(s / 60)}分${String(s % 60).padStart(2, "0")}秒`;
    return `${s}s`;
  };
  const MODE_LBL = { headless_cli: "A·托管", window_push: "B·桌面", long_poll: "C·长轮询" };

  let pairCode = new URLSearchParams(location.hash.slice(1)).get("pair");
  if (pairCode) history.replaceState(null, "", location.pathname);

  const st = {
    device: null,
    pendingPair: false,
    expiresAt: 0,
    keepAlive: null,
    lastSyncAt: 0,
    lastActivityAt: 0,
    epoch: "",
    catalogVersion: -1,
    authEpoch: 1,       // 每次权限变化/撤权/401 递增，彻底丢弃迟到异步响应
    sheetRoomId: "",    // 记录当前弹窗所属空间，撤权即秒关并清空 DOM
    spaces: [],
    inbox: [],
    globalPaused: false,
    canGlobalPause: false,
    canCreateSpace: false,
    roomModes: [],
    spaceQuery: "",
    desktopFocus: null,
    followDesktop: false,
    selectedRoom: "",
    roomSwitchGen: 0,   // 每次切换空间递增，彻底丢弃旧空间迟到响应
    roomLoading: false, // 切空间同步完成前严格锁死发送/上传/控场/审批，杜绝画面甲、消息进乙
    roomError: "",
    nav: "spaces",      // spaces | chat | todo | artifacts
    inspTab: "todo",    // todo | artifacts
    layout: "single",   // single | dual | triple
    rooms: new Map(),   // rid -> { messages, older, epoch, history, stateVersion, info, draft, replyTo, pendingOp }
    roomAborts: new Map(), // rid -> Set<AbortController>
    blobUrls: [],       // 原生鉴权预览/下载创建的临时 ObjectURL，关闭或撤权即刻释放
    sse: null,
    sseAbort: null,
    sseLastId: 0,
    sseBackoff: 2000,
    pairPollTimer: null,
    finishingPair: false,
    polling: false,
    refreshQueued: false,
    serverSkewMs: 0,
    noticeTimer: null,
    entryComposing: false,
    deferredRenderRid: "",
    backupTimer: 0,
    backupPendingRid: "",
    lastVvh: 0,
    lastLayout: "",
    lastNav: "",
    layoutRaf: 0,
  };

  function setIfDiff(el, prop, val) {
    if (el && el[prop] !== val) el[prop] = val;
  }

  function scheduleRoomBackup(rid) {
    if (!rid) return;
    st.backupPendingRid = rid;
    clearTimeout(st.backupTimer);
    st.backupTimer = setTimeout(() => {
      const target = st.backupPendingRid;
      st.backupPendingRid = "";
      if (target) saveRoomBackup(target);
    }, 650);
  }

  function flushRoomBackup(rid) {
    clearTimeout(st.backupTimer);
    const target = rid || st.backupPendingRid;
    st.backupPendingRid = "";
    if (target) saveRoomBackup(target);
  }

  function opId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function storageKey(rid) {
    const did = st.device?.id || "anon";
    return `ac_mob_v2_${did}_${rid}`;
  }

  function saveRoomBackup(rid) {
    try {
      const r = st.rooms.get(rid);
      if (!r || !st.device?.id) return;
      const payload = JSON.stringify({
        draft: r.draft || "",
        pendingOp: r.pendingOp ? { ...r.pendingOp, busy: false } : null,
        savedAt: Date.now(),
      });
      localStorage.setItem(storageKey(rid), payload);
      sessionStorage.setItem("ac_mob_last_room_" + st.device.id, st.selectedRoom || "");
    } catch (_) {}
  }

  function loadRoomBackup(rid) {
    try {
      if (!st.device?.id) return null;
      const raw = localStorage.getItem(storageKey(rid));
      return raw ? JSON.parse(raw) : null;
    } catch (_) { return null; }
  }

  function clearRoomBackup(rid) {
    try {
      if (st.device?.id) localStorage.removeItem(storageKey(rid));
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith("ac_mob_v2_") && k.endsWith("_" + rid)) localStorage.removeItem(k);
      }
    } catch (_) {}
  }

  function clearAllBackups() {
    try {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith("ac_mob_")) localStorage.removeItem(k);
      }
      sessionStorage.clear();
    } catch (_) {}
  }

  function trackRoomAbort(rid, ctrl) {
    if (!rid) return;
    if (!st.roomAborts.has(rid)) st.roomAborts.set(rid, new Set());
    st.roomAborts.get(rid).add(ctrl);
  }

  function untrackRoomAbort(rid, ctrl) {
    st.roomAborts.get(rid)?.delete(ctrl);
  }

  function abortRoomRequests(rid) {
    const set = st.roomAborts.get(rid);
    if (!set) return;
    for (const ctrl of set) {
      try { ctrl.abort(); } catch (_) {}
    }
    set.clear();
  }

  function showNotice(txt) {
    const el = $("#notice");
    el.textContent = txt || "";
    el.hidden = !txt;
    clearTimeout(st.noticeTimer);
    if (txt) st.noticeTimer = setTimeout(() => { el.hidden = true; }, 4800);
  }

  const AV_COLORS = ["#07a368", "#2b7de9", "#6c5ce7", "#e67e22", "#0097a7", "#d63384", "#4f46e5", "#2d8a68"];
  const avColor = (name) => {
    let h = 0;
    const s = String(name || "");
    for (let i = 0; i < s.length; i++) h = ((h << 5) - h + s.charCodeAt(i)) | 0;
    return AV_COLORS[Math.abs(h) % AV_COLORS.length];
  };
  const avChar = (name) => {
    const clean = String(name || "").trim();
    const chars = Array.from(clean);
    return chars[0] || "空";
  };

  function updateSyncMeta(ok) {
    const isOnline = Boolean(ok);
    const now = Date.now();
    const remSec = st.expiresAt > now ? Math.max(0, (st.expiresAt - now) / 1000) : 0;
    const remTxt = remSec > 0 ? fmtRemain(remSec) : "";
    const lowAuth = remSec > 0 && remSec < 3 * 86400;
    const host = st.device?.hostName || "本机电脑";
    const devLbl = st.device?.label || "我的手机";
    const ka = st.keepAlive;
    const kaTxt = ka?.enabled
      ? (ka.permanent ? "常驻保活" : (ka.remainingSec > 0 ? `余 ${fmtRemain(ka.remainingSec)}` : "已开启"))
      : "未开启";

    const el = $("#sync-meta");
    if (el) {
      const parts = [];
      if (st.lastSyncAt) parts.push(`${isOnline ? "在线" : "离线"} · ${fmtTime(st.lastSyncAt)}`);
      else parts.push("等待同步");
      if (remTxt) parts.push(`授权余 ${remTxt}`);
      if (ka?.enabled) parts.push(`电脑${kaTxt}`);
      el.textContent = parts.join(" · ");
    }

    // 微信风格「电脑已在线」顶部横条
    const pcTxt = $("#pc-banner-text");
    if (pcTxt) {
      if (!isOnline) {
        pcTxt.textContent = `${host} 暂未响应 · 点击重连`;
      } else if (lowAuth) {
        pcTxt.textContent = `${host} 已在线 · 授权仅余 ${remTxt}（注意续期）`;
      } else if (st.desktopFocus?.roomName && hasSpace(st.desktopFocus.roomId)) {
        pcTxt.textContent = `${host} 已在线 · 正看「${st.desktopFocus.roomName}」`;
      } else {
        pcTxt.textContent = `${host} 已在线${remTxt ? " · 授权余 " + remTxt : ""}`;
      }
    }

    // 离线温和横幅（仅已登录且离线时显示）
    const offBar = $("#offline-banner");
    if (offBar) offBar.hidden = !(st.device && !isOnline);
    const plusWrap = $("#top-plus-wrap");
    if (plusWrap) plusWrap.hidden = !st.device;

    // 微信「我」页面实时信息
    if ($("#me-device-name")) $("#me-device-name").textContent = devLbl;
    if ($("#me-avatar")) $("#me-avatar").textContent = avChar(devLbl);
    const mePill = $("#me-online-pill");
    if (mePill) {
      mePill.textContent = isOnline ? "在线" : "离线";
      mePill.classList?.toggle("offline", !isOnline);
    }
    const meConn = $("#me-conn-val");
    if (meConn) {
      meConn.textContent = isOnline ? `已连接 (${host})` : "暂未连接 · 点击测通";
      meConn.className = "me-row-val " + (isOnline ? "ok" : "warn");
    }
    const meAuth = $("#me-auth-remain");
    if (meAuth) {
      meAuth.textContent = remTxt ? `剩余 ${remTxt}` : "已连接";
      meAuth.className = "me-row-val" + (lowAuth ? " warn" : "");
    }
    const meKa = $("#me-keepalive-val");
    if (meKa) {
      meKa.textContent = kaTxt;
      meKa.className = "me-row-val" + (ka?.enabled ? " ok" : "");
    }
    const meFol = $("#me-follow-val");
    if (meFol) {
      meFol.textContent = st.followDesktop ? "已开启" : "关闭";
      meFol.className = "me-row-val" + (st.followDesktop ? " ok" : "");
    }
    const meFuseRow = $("#me-fuse-row");
    const meFuseVal = $("#me-fuse-val");
    if (meFuseRow) meFuseRow.hidden = !st.canGlobalPause;
    if (meFuseVal) {
      meFuseVal.textContent = st.globalPaused ? "已总熔断" : "正常运行";
      meFuseVal.className = "me-row-val " + (st.globalPaused ? "danger" : "ok");
    }
  }

  function setOnline(ok, labelOverride = "") {
    if (ok) st.lastSyncAt = Date.now();
    const el = $("#connection");
    el.dataset.online = String(Boolean(ok));
    el.lastElementChild.textContent = labelOverride || (ok ? "在线" : "电脑离线");
    updateSyncMeta(ok);
  }

  async function api(path, body, { roomId = "", rawBody = null, extraHeaders = null, timeoutMs = 25000 } = {}) {
    const ctrl = new AbortController();
    trackRoomAbort(roomId, ctrl);
    let timedOut = false;
    const t = setTimeout(() => { timedOut = true; ctrl.abort(); }, timeoutMs);
    try {
      const headers = { ...(extraHeaders || {}) };
      if (NATIVE?.getHeaders) Object.assign(headers, await NATIVE.getHeaders());
      const opts = { signal: ctrl.signal, cache: "no-store", redirect: "error", headers };
      if (rawBody !== null) {
        opts.method = "POST";
        headers["X-AgentChat-Mobile"] = "1";
        opts.body = rawBody;
      } else if (body !== undefined) {
        opts.method = "POST";
        headers["Content-Type"] = "application/json";
        headers["X-AgentChat-Mobile"] = "1";
        opts.body = JSON.stringify(body);
      }
      const res = await fetch(apiBase() + path, opts);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw Object.assign(new Error(data.error || "电脑端暂不可用"), { status: res.status, code: data.code, data });
      }
      return data;
    } catch (err) {
      if (timedOut) {
        throw new Error("请求超时（手机到电脑网络延迟较高，请检查 Tailscale 连接后重试）");
      }
      throw err;
    } finally {
      clearTimeout(t);
      untrackRoomAbort(roomId, ctrl);
    }
  }

  function hasSpace(rid) {
    return Boolean(rid && st.spaces.some((s) => s.id === rid));
  }

  // 审计 §三.2：撤权瞬间立即关闭弹窗、清空页面与草稿并作废迟到响应
  function purgeSpaceData(rid, reason = "") {
    st.authEpoch += 1;
    abortRoomRequests(rid);
    clearRoomBackup(rid);
    st.rooms.delete(rid);
    if (st.sheetRoomId === rid || !rid) {
      closeSheet(true);
    }
    if (st.selectedRoom === rid) {
      st.selectedRoom = "";
      $("#room-name").textContent = "";
      $("#room-status").textContent = "";
      $("#messages-list").innerHTML = "";
      $("#live-progress").innerHTML = "";
      $("#jobs-list").innerHTML = "";
      $("#tasks-list").innerHTML = "";
      $("#rounds-list").innerHTML = "";
      $("#artifacts-list").innerHTML = "";
      $("#entry").value = "";
      $("#pending-op-bar").hidden = true;
      $("#reply-preview").hidden = true;
      $("#room-stage").hidden = true;
      $("#empty-stage").hidden = false;
      setNav("spaces", false);
      if (reason) showNotice(reason);
    }
    if (st.desktopFocus?.roomId === rid) st.desktopFocus = null;
  }

  // 响应式布局计算：严格遵守审计 >=960px 三栏、640–959 且高>=500 双栏、其余单栏兜底
  // 避免在微信输入法语音栏微调高度时反复改写根样式与 DOM 属性导致 IME 重置
  const NAV_TITLES = { spaces: "AgentChat", chat: "AgentChat", todo: "待办", artifacts: "成果", me: "我" };

  function syncLayout() {
    const vv = window.visualViewport;
    const w = vv ? vv.width : window.innerWidth;
    const h = vv ? vv.height : window.innerHeight;
    const roundedH = Math.round(h);
    if (!st.lastVvh || Math.abs(roundedH - st.lastVvh) >= 6) {
      st.lastVvh = roundedH;
      document.documentElement.style.setProperty("--vvh", `${roundedH}px`);
    }
    let layout = "single";
    if (w >= 960 && h >= 500) layout = "triple";
    else if (w >= 640 && h >= 500) layout = "dual";
    st.layout = layout;
    if (st.lastLayout !== layout) {
      st.lastLayout = layout;
      document.body.dataset.layout = layout;
    }
    if (st.lastNav !== st.nav) {
      st.lastNav = st.nav;
      document.body.dataset.nav = st.nav;
    }
    setIfDiff($("#rail-toggle"), "hidden", layout === "single");
    const hideNav = !st.device || layout === "triple" || (layout === "single" && st.nav === "chat");
    setIfDiff($("#bottom-nav"), "hidden", hideNav);
    if ($("#brand-title")) {
      const title = layout === "single" ? (NAV_TITLES[st.nav] || "AgentChat") : "AgentChat";
      setIfDiff($("#brand-title"), "textContent", title);
    }
    if (layout === "dual" && st.nav === "spaces") setNav("chat", false);
  }

  function scheduleSyncLayout() {
    if (st.layoutRaf) return;
    st.layoutRaf = requestAnimationFrame(() => {
      st.layoutRaf = 0;
      syncLayout();
    });
  }

  function setNav(target, pushHist = true) {
    st.nav = target;
    st.lastNav = target;
    document.body.dataset.nav = target;
    const activeTab = target === "chat" ? "spaces" : target;
    document.querySelectorAll("#bottom-nav [data-nav]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.nav === activeTab));
    });
    if ($("#me-pane")) $("#me-pane").hidden = target !== "me";
    if (target === "todo" || target === "artifacts") setInspectorTab(target);
    if ($("#brand-title")) {
      $("#brand-title").textContent = st.layout === "single" ? (NAV_TITLES[target] || "AgentChat") : "AgentChat";
    }
    const hideNav = !st.device || st.layout === "triple" || (st.layout === "single" && target === "chat");
    setIfDiff($("#bottom-nav"), "hidden", hideNav);
    if (pushHist) {
      const h = `#${target}${st.selectedRoom ? "/" + st.selectedRoom : ""}`;
      if (location.hash !== h) history.pushState({ nav: target, room: st.selectedRoom }, "", h);
    }
  }

  function setInspectorTab(tab) {
    st.inspTab = tab;
    document.querySelectorAll(".insp-tabs [data-insp]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.insp === tab));
    });
    $("#todo-view").hidden = tab !== "todo";
    $("#artifacts-view").hidden = tab !== "artifacts";
  }

  function openSheet(title, html, roomId = "") {
    st.sheetRoomId = roomId || "";
    $("#sheet-title").textContent = title;
    $("#sheet-body").innerHTML = html;
    if (!$("#sheet").open) {
      $("#sheet").showModal();
      history.pushState({ sheet: true }, "", location.hash || "#");
    }
  }

  function revokeBlobUrls() {
    while (st.blobUrls.length) {
      try { URL.revokeObjectURL(st.blobUrls.pop()); } catch (_) {}
    }
  }

  function closeSheet(wipe = false) {
    if ($("#sheet").open) $("#sheet").close();
    if (wipe) {
      revokeBlobUrls();
      $("#sheet-title").textContent = "";
      $("#sheet-body").innerHTML = "";
      st.sheetRoomId = "";
    }
  }

  async function fetchAuthedBlobUrl(path, rid = "") {
    const hdrs = NATIVE?.getHeaders ? await NATIVE.getHeaders() : {};
    const res = await fetch(apiBase() + path, { headers: hdrs, redirect: "error", cache: "no-store" });
    if (!res.ok) throw new Error("获取文件失败（HTTP " + res.status + "）");
    const blob = await res.blob();
    const u = URL.createObjectURL(blob);
    st.blobUrls.push(u);
    return u;
  }

  function stopSSE() {
    if (st.sse) { st.sse.close(); st.sse = null; }
    if (st.sseAbort) { try { st.sseAbort.abort(); } catch (_) {} st.sseAbort = null; }
  }

  function handleSseEvent(evName, evData, lastId) {
    if (lastId) st.sseLastId = Number(lastId) || st.sseLastId;
    if (evName === "hello") {
      try {
        const d = JSON.parse(evData || "{}");
        if (d.epoch) st.epoch = d.epoch;
        if (d.eventId) st.sseLastId = d.eventId;
      } catch (_) {}
      st.sseBackoff = 2000;
      setOnline(true);
    } else if (evName === "update") {
      let evType = "";
      let evRid = "";
      try {
        const d = JSON.parse(evData || "{}");
        evType = String(d.type || "");
        evRid = String(d.roomId || "");
        if (evType === "rights_changed") st.authEpoch += 1;
      } catch (_) {}
      if (evType === "progress" && evRid && evRid === st.selectedRoom && !st.roomLoading && !document.hidden) {
        syncRoom(evRid);
      } else {
        refresh();
      }
    } else if (evName === "resync") {
      if (st.selectedRoom && st.rooms.has(st.selectedRoom)) {
        st.rooms.get(st.selectedRoom).epoch = "";
      }
      refresh();
    } else if (evName === "revoked") {
      signedOut("此设备的远程权限已被电脑端撤销。", true);
    }
  }

  function stopPairPoll() {
    if (st.pairPollTimer) {
      clearTimeout(st.pairPollTimer);
      st.pairPollTimer = null;
    }
  }

  function schedulePairPoll(delayMs = 1500) {
    stopPairPoll();
    if (!st.pendingPair) return;
    st.pairPollTimer = setTimeout(() => {
      st.pairPollTimer = null;
      if (st.pendingPair && !document.hidden) finishPair();
    }, delayMs);
  }

  function connectSSE() {
    stopSSE();
    if (!st.device || document.hidden) return;
    const q = new URLSearchParams();
    if (st.sseLastId) q.set("lastEventId", String(st.sseLastId));
    if (st.epoch) q.set("epoch", st.epoch);
    const url = apiBase() + "/stream?" + q.toString();

    // 原生 App 模式使用带 Authorization: Bearer 请求头的 fetch 流；浏览器走标准 EventSource
    if (NATIVE?.getHeaders) {
      const ctrl = new AbortController();
      st.sseAbort = ctrl;
      (async () => {
        try {
          const hdrs = await NATIVE.getHeaders();
          if (st.sseLastId) hdrs["Last-Event-ID"] = String(st.sseLastId);
          const res = await fetch(url, { headers: hdrs, redirect: "error", signal: ctrl.signal, cache: "no-store" });
          if (res.status === 401) { signedOut("手机授权已失效，请重新配对。", true); return; }
          if (!res.ok || !res.body) throw new Error("SSE stream failed");
          const reader = res.body.getReader();
          const dec = new TextDecoder();
          let buf = "";
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += dec.decode(value, { stream: true });
            let idx;
            while ((idx = buf.indexOf("\n\n")) !== -1) {
              const block = buf.slice(0, idx);
              buf = buf.slice(idx + 2);
              let evName = "message", evId = "", dataLines = [];
              for (const line of block.split("\n")) {
                if (line.startsWith("event:")) evName = line.slice(6).trim();
                else if (line.startsWith("id:")) evId = line.slice(3).trim();
                else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
              }
              if (dataLines.length || evName === "revoked" || evName === "resync") {
                handleSseEvent(evName, dataLines.join("\n"), evId);
              }
            }
          }
          if (!ctrl.signal.aborted) throw new Error("SSE stream closed");
        } catch (_) {
          if (ctrl.signal.aborted) return;
          setOnline(false);
          const wait = st.sseBackoff;
          st.sseBackoff = Math.min(15000, st.sseBackoff * 2);
          setTimeout(() => { if (st.device && !document.hidden) { connectSSE(); refresh(); } }, wait);
        }
      })();
      return;
    }

    try {
      const es = new EventSource(url);
      st.sse = es;
      es.addEventListener("hello", (ev) => handleSseEvent("hello", ev.data, ev.lastEventId));
      es.addEventListener("update", (ev) => handleSseEvent("update", ev.data, ev.lastEventId));
      es.addEventListener("resync", (ev) => handleSseEvent("resync", ev.data, ev.lastEventId));
      es.addEventListener("revoked", (ev) => handleSseEvent("revoked", ev.data, ev.lastEventId));
      es.onerror = () => {
        stopSSE();
        setOnline(false);
        const wait = st.sseBackoff;
        st.sseBackoff = Math.min(15000, st.sseBackoff * 2);
        setTimeout(() => { if (st.device && !document.hidden) connectSSE(); }, wait);
      };
    } catch (_) {}
  }

  function signedOut(msg, wipeStorage = false) {
    st.authEpoch += 1;
    stopSSE();
    stopPairPoll();
    closeSheet(true);
    for (const rid of [...st.roomAborts.keys()]) abortRoomRequests(rid);
    st.device = null;
    st.pendingPair = false;
    st.finishingPair = false;
    st.selectedRoom = "";
    st.rooms.clear();
    st.spaces = [];
    st.inbox = [];
    st.desktopFocus = null;
    st.followDesktop = false;
    st.expiresAt = 0;
    st.keepAlive = null;
    if (wipeStorage) {
      clearAllBackups();
      if (NATIVE?.clearToken) NATIVE.clearToken().catch(err => { $("#pair-help").textContent = err.message; });
    }
    $("#messages-list").innerHTML = "";
    $("#artifacts-list").innerHTML = "";
    $("#jobs-list").innerHTML = "";
    $("#tasks-list").innerHTML = "";
    $("#app-shell").hidden = true;
    $("#bottom-nav").hidden = true;
    $("#follow-btn").hidden = true;
    if ($("#top-plus-wrap")) $("#top-plus-wrap").hidden = true;
    if ($("#offline-banner")) $("#offline-banner").hidden = true;
    if ($("#me-pane")) $("#me-pane").hidden = true;
    if ($("#composer-drawer")) $("#composer-drawer").hidden = true;
    if ($("#brand-title")) $("#brand-title").textContent = "AgentChat";
    $("#pair-screen").hidden = false;
    $("#pair-form").hidden = !pairCode;
    $("#pair-pending").hidden = true;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
    $("#confirmation").textContent = "";
    $("#pair-help").textContent = msg || "在电脑打开「远程手机控制」，通过私网 HTTPS 生成二维码并扫码配对。";
    setOnline(false, pairCode ? "待提交配对" : "等待配对");
    if (pairCode) {
      requestAnimationFrame(() => {
        try { $("#pair-form").scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) {}
      });
    }
  }

  function handleError(err) {
    if (err.status === 401) {
      pairCode = null;
      signedOut(err.message, true);
    } else if (!err.status || err.status === 502 || err.status === 503 || err.status === 504) {
      setOnline(false);
    }
  }

  async function touchActivity() {
    if (!st.device || document.hidden || Date.now() - st.lastActivityAt < 60000) return;
    st.lastActivityAt = Date.now();
    try {
      const info = await api("/activity", {});
      st.expiresAt = Date.now() + (info.expiresIn || 600) * 1000;
      st.keepAlive = info.keepAlive || st.keepAlive;
      updateSyncMeta(true);
    } catch (err) {
      st.lastActivityAt = 0;
      handleError(err);
    }
  }

  function renderSpaces() {
    const hostEl = $("#host-name");
    if (hostEl) hostEl.textContent = "主机：" + (st.device?.hostName || "本机电脑");
    if ($("#btn-new-space")) $("#btn-new-space").hidden = !st.canCreateSpace;
    const fuseBtn = $("#btn-global-fuse");
    if (fuseBtn) {
      fuseBtn.hidden = !st.canGlobalPause;
      const fuseTxt = $("#btn-global-fuse-txt");
      if (fuseTxt) fuseTxt.textContent = st.globalPaused ? "已总熔断 · 点击恢复" : "全局总熔断";
      fuseBtn.classList?.toggle("fuse-on", Boolean(st.globalPaused));
    }
    const f = st.desktopFocus;
    const cont = $("#continue-card");
    if (f && f.roomId && st.spaces.some((s) => s.id === f.roomId)) {
      cont.hidden = false;
      $("#continue-title").textContent = `${f.roomName}（第 ${f.roundId || 1} 轮）`;
      $("#follow-btn").hidden = !st.followDesktop;
      $("#follow-btn").setAttribute("aria-pressed", String(st.followDesktop));
    } else {
      cont.hidden = true;
      $("#follow-btn").hidden = true;
    }
    updateSyncMeta($("#connection")?.dataset?.online === "true");

    const ul = $("#spaces-list");
    const q = (st.spaceQuery || "").trim().toLowerCase();
    const visibleSpaces = q
      ? st.spaces.filter((sp) => (sp.name || "").toLowerCase().includes(q) || (sp.groupName || "").toLowerCase().includes(q) || (sp.topic || "").toLowerCase().includes(q))
      : st.spaces;
    const anyAlert = st.spaces.some((sp) => (sp.activity?.exceptions || 0) > 0 || (sp.activity?.executing || []).length > 0);
    if ($("#nav-msg-dot")) $("#nav-msg-dot").hidden = !anyAlert;

    if (!visibleSpaces.length) {
      ul.innerHTML = `<li class="meta" style="padding:28px 16px;text-align:center">${q ? "未搜索到匹配的空间。" : "暂无已授权空间，请在电脑端勾选授权。"}</li>`;
      return;
    }
    // 微信风格会话分层：置顶在前（浅底区分），其余按项目分组
    const pinnedList = visibleSpaces.filter((sp) => sp.pinned);
    const normalList = visibleSpaces.filter((sp) => !sp.pinned);
    const grouped = new Map();
    if (pinnedList.length) grouped.set("置顶", pinnedList);
    for (const sp of normalList) {
      const g = (sp.groupName || "").trim() || "全部空间";
      if (!grouped.has(g)) grouped.set(g, []);
      grouped.get(g).push(sp);
    }
    const htmlParts = [];
    for (const [grpName, list] of grouped.entries()) {
      if (grouped.size > 1 || grpName !== "全部空间") {
        htmlParts.push(`<li class="space-group-hd">${esc(grpName)} · ${list.length}</li>`);
      }
      for (const sp of list) {
        const a = sp.activity || {};
        const execCnt = (a.executing || []).length;
        const alertCnt = Number(a.inbox || 0) + Number(a.exceptions || 0);
        // 顶部右侧仅保留 1 个最核心状态，避免药丸堆叠
        let rightTag = "";
        if (execCnt > 0) rightTag = `<span class="conv-tag run">执行中 ${execCnt}</span>`;
        else if (sp.paused) rightTag = `<span class="conv-tag warn">已暂停</span>`;
        else if (f?.roomId === sp.id) rightTag = `<span class="conv-tag run">电脑正看</span>`;
        else if (sp.status === "done") rightTag = `<span class="conv-tag">已完成</span>`;
        else if (sp.modeName) rightTag = `<span class="conv-tag">${esc(sp.modeName)}</span>`;

        const subParts = [];
        if (a.exceptions) subParts.push(`⚠ ${a.exceptions} 项异常`);
        if (a.inbox) subParts.push(`待你处理 ${a.inbox}`);
        if (execCnt > 0) subParts.push(`${execCnt} 位成员协作中`);
        if (!subParts.length) {
          if (sp.topic) subParts.push(sp.topic.slice(0, 32));
          else subParts.push(a.artifacts ? `已有 ${a.artifacts} 份成果` : "点击进入对话");
        } else if (a.artifacts) {
          subParts.push(`成果 ${a.artifacts}`);
        }
        const avBadge = alertCnt > 0
          ? `<span class="av-badge">${alertCnt > 99 ? "99+" : alertCnt}</span>`
          : "";
        const runDot = execCnt > 0 ? `<span class="av-run-dot" aria-hidden="true"></span>` : "";
        htmlParts.push(
          `<li><button type="button" class="conv-row" data-space="${esc(sp.id)}" data-pinned="${String(Boolean(sp.pinned))}" data-active="${String(sp.id === st.selectedRoom)}">` +
          `<span class="conv-av" style="--av-bg:${avColor(sp.name)}">${esc(avChar(sp.name))}${avBadge}${runDot}</span>` +
          `<span class="conv-body">` +
            `<span class="conv-top"><span class="conv-name">${sp.pinned ? "📌 " : ""}${esc(sp.name)}</span>${rightTag}</span>` +
            `<span class="conv-sub">${esc(subParts.join(" · "))}</span>` +
          `</span></button></li>`
        );
      }
    }
    ul.innerHTML = htmlParts.join("");
  }

  function renderInbox() {
    const cnt = st.inbox.length;
    $("#todo-badge").textContent = cnt ? `(${cnt})` : "";
    const navDot = $("#nav-todo-dot");
    if (navDot) {
      navDot.textContent = cnt > 99 ? "99+" : (cnt ? String(cnt) : "");
      navDot.hidden = cnt === 0;
    }
    const ul = $("#inbox-list");
    if (!cnt) {
      ul.innerHTML = '<li class="meta" style="padding:12px 4px">暂无待你拍板或核实的事项。</li>';
      return;
    }
    ul.innerHTML = st.inbox.map((it) =>
      `<li class="card"><div class="row-gap" style="justify-content:space-between"><strong>${esc(it.action)} · ${esc(it.roomName)}</strong><span class="badge warn">${esc(it.agentName)}</span></div>` +
      `<div class="meta">${esc(it.question || it.title || "")}</div>` +
      `<div class="row-gap"><button type="button" class="sm-btn primary" data-open-job="${esc(it.roomId)}:${esc(it.jobId)}">查看并处理</button></div></li>`
    ).join("");
  }

  function renderPendingOpBar(rid) {
    const r = st.rooms.get(rid);
    const bar = $("#pending-op-bar");
    if (!r || !r.pendingOp) {
      bar.hidden = true;
      return;
    }
    const op = r.pendingOp;
    const room = r.info?.room;
    const caps = new Set(r.info?.capabilities || []);
    bar.hidden = false;
    const staleRound = Boolean(room && op.body?.round && op.body.round !== room.round);
    const noCap = !caps.has("write");
    if (op.checkedMissing) {
      if (staleRound || noCap) {
        $("#pending-op-msg").textContent = staleRound
          ? "已核实电脑未收到上次提交，但空间已进入新一轮，禁止自动重发，请重新核对草稿后发送。"
          : "已核实电脑未收到上次提交，且当前设备已失去发言权限。";
        $("#pending-op-retry").hidden = true;
      } else {
        $("#pending-op-msg").textContent = "已核实电脑尚未收到上次提交（原单号与草稿已保留），可安全按原单号重试或放弃。";
        $("#pending-op-retry").hidden = false;
        $("#pending-op-retry").disabled = Boolean(op.busy);
      }
      $("#pending-op-check").hidden = true;
    } else {
      $("#pending-op-msg").textContent = "上次提交尚未收到电脑回执（已记录单号，绝不盲目重复派单）。请先查回执确认是否到达电脑。";
      $("#pending-op-check").hidden = false;
      $("#pending-op-check").disabled = Boolean(op.busy);
      $("#pending-op-retry").hidden = true;
    }
  }

  function renderRoom(rid, page = "") {
    const r = st.rooms.get(rid);
    if (!r || !r.info) return;
    const info = r.info;
    const room = info.room;
    const caps = new Set(info.capabilities || []);
    $("#empty-stage").hidden = true;
    const curR = st.rooms.get(rid);
    if (curR) { curR._msgSig = ""; curR._liveHtml = ""; curR._membersSig = ""; }
    st.entryComposing = false;
    $("#room-stage").hidden = false;
    $("#room-name").textContent = (room.pinned ? "📌 " : "") + room.name;
    const modeBadge = $("#room-mode-badge");
    if (modeBadge) {
      modeBadge.hidden = !room.modeName;
      modeBadge.textContent = room.modeName || "";
    }
    const statusBits = [`第 ${room.round} 轮`, room.discussing ? "讨论中" : "自由执行"];
    if (room.status === "done") statusBits.push("已完成");
    if (room.paused) statusBits.push("已暂停");
    if (room.globalPaused) statusBits.push("全局暂停");
    if (room.locked) statusBits.push(`终稿锁定 #${room.finalDeliverySeq}`);
    $("#room-status").textContent = statusBits.join(" · ");

    const btnCtrl = $("#btn-control");
    btnCtrl.hidden = !caps.has("control");
    btnCtrl.textContent = room.paused ? "恢复空间" : "暂停空间";
    if ($("#btn-guard")) {
      const gs = info.guardSummary || {};
      $("#btn-guard").textContent = `⚡ ${gs.calls || 0}次`;
    }
    if ($("#btn-export")) $("#btn-export").hidden = !caps.has("download");
    if ($("#btn-room-edit")) $("#btn-room-edit").hidden = !caps.has("control");

    // 顶部成员状态条（精简单行胶囊，全员启停收纳到右上角 ⋯ 面板）
    const memStrip = $("#members-strip");
    if (memStrip) {
      const mems = info.members || [];
      memStrip.hidden = !mems.length;
      if (mems.length) {
        const chips = mems.map((m) => {
          const stKey = m.muted ? "muted" : (m.liveness?.state || (m.online ? "online" : "offline"));
          const leadTag = m.isLead ? "★" : "";
          return `<button type="button" class="mem-chip" data-open-member="${esc(rid)}:${esc(m.id)}" data-state="${esc(stKey)}" data-muted="${String(Boolean(m.muted))}">` +
            `<i aria-hidden="true"></i><span>${leadTag}${esc(m.name)}</span>` + `</button>`;
        }).join("");
        memStrip.innerHTML = chips;
      }
    }

    // 置顶消息横条
    const pinBar = $("#pinned-bar");
    if (pinBar) {
      const pinnedMsgs = r.messages.filter((m) => m.pinned);
      pinBar.hidden = !pinnedMsgs.length;
      if (pinnedMsgs.length) {
        pinBar.innerHTML = `<span style="flex:0 0 auto">📌 置顶(${pinnedMsgs.length})</span>` + pinnedMsgs.slice(-3).map((pm) =>
          `<button type="button" class="sm-btn" style="min-height:26px;padding:2px 8px;flex:0 0 auto" data-jump-msg="${esc(pm.id)}">#${pm.seq} ${esc((pm.text || "").slice(0, 18))}</button>`
        ).join("");
      }
    }
    const btnDisc = $("#btn-discussion");
    if (caps.has("control") && !room.locked && room.status !== "ended") {
      btnDisc.hidden = false;
      btnDisc.textContent = room.discussing ? "🚀 结束讨论·直接开干" : "💬 重新进入讨论";
      btnDisc.disabled = room.discussing && !caps.has("dispatch");
      btnDisc.title = (room.discussing && !caps.has("dispatch")) ? "需要「派单」权限才能结束讨论并唤醒牵头" : "";
    } else {
      btnDisc.hidden = true;
    }
    $("#btn-reopen").hidden = !(caps.has("control") && (room.locked || room.status === "ended"));

    // 预建成果索引（供对话气泡内直接展示成果卡片 + 成果标签页复用）
    const rounds = info.rounds || [];
    const arts = info.artifacts || [];
    const artByDirPath = new Map();
    const deliveryByJob = new Map();
    const artsByMsgId = new Map();
    for (const a of arts) {
      const curVid = a.currentVersionId || a.versions?.[0]?.id || "";
      if (!curVid) continue;
      if (a.dirId === "@delivery") {
        for (const v of (a.versions || [])) {
          for (const s of (v.submissions || [])) {
            if (s.jobId && !deliveryByJob.has(s.jobId)) deliveryByJob.set(s.jobId, { artId: a.id, vid: curVid });
          }
        }
        if (String(a.id || "").startsWith("delivery_")) {
          const jid = String(a.id).slice("delivery_".length);
          if (jid && !deliveryByJob.has(jid)) deliveryByJob.set(jid, { artId: a.id, vid: curVid });
        }
      } else {
        artByDirPath.set(`${a.dirId}|${String(a.path || "").toLowerCase()}`, { artId: a.id, vid: curVid, art: a });
        for (const v of (a.versions || [])) {
          for (const s of (v.submissions || [])) {
            if (s.messageId) {
              if (!artsByMsgId.has(s.messageId)) artsByMsgId.set(s.messageId, []);
              artsByMsgId.get(s.messageId).push({ artId: a.id, vid: curVid, art: a, size: v.size });
            }
          }
        }
      }
    }
    const roundByMsgId = new Map();
    const roundBySeq = new Map();
    for (const rd of rounds) {
      const rdMid = rd.messageId || rd.message || "";
      if (rdMid && !roundByMsgId.has(rdMid)) roundByMsgId.set(rdMid, rd);
      if (rd.seq != null && !roundBySeq.has(Number(rd.seq))) roundBySeq.set(Number(rd.seq), rd);
    }

    // 对话流（审计 §五.1：不暴露内部原始思考链，直接内嵌公开消息、路由状态与成果直达卡片）
    const chatPane = $("#chat-view");
    const oldH = chatPane.scrollHeight;
    const oldTop = chatPane.scrollTop;
    const atBottom = oldH - oldTop - chatPane.clientHeight < 80;
    setIfDiff($("#btn-older"), "hidden", !r.older);
    const delivSig = rounds.map((rd) => `${rd.messageId || rd.message || rd.seq}:${rd.jobId || rd.job || ""}:${(rd.files || []).map((f) => `${f.dirId}|${f.path}|${f.registered ? 1 : 0}|${f.status || ""}|${f.size || 0}`).join(",")}`).join(";")
      + "||" + arts.map((a) => `${a.id}:${a.currentVersionId || ""}:${(a.versions || []).length}`).join(";");
    const msgSig = [
      rid, room.locked ? 1 : 0, caps.has("write") ? 1 : 0, caps.has("dispatch") ? 1 : 0, caps.has("decide") ? 1 : 0, caps.has("control") ? 1 : 0, caps.has("download") ? 1 : 0,
      r.messages.length, delivSig,
      r.messages.map((m) => `${m.id}:${m.seq}:${m.pinned ? 1 : 0}:${m.hasThought ? 1 : 0}:${m.text?.length || 0}:${m.routing ? JSON.stringify(m.routing) : ""}`).join("|"),
    ].join("#");
    if (r._msgSig !== msgSig) {
      r._msgSig = msgSig;
      const renderInlineDeliverables = (m) => {
        if (m.authorType === "system") return "";
        const rd = roundByMsgId.get(m.id) || roundBySeq.get(Number(m.seq)) || null;
        const rdJob = rd?.jobId || rd?.job || "";
        const delRef = rdJob ? deliveryByJob.get(rdJob) : null;
        const seenKeys = new Set();
        const items = [];
        for (const f of (rd?.files || [])) {
          const k = `${f.dirId || ""}|${String(f.path || "").toLowerCase()}`;
          if (seenKeys.has(k)) continue;
          seenKeys.add(k);
          const regRef = f.dirId ? artByDirPath.get(k) : null;
          let btns = "";
          if (regRef) {
            btns = `<button type="button" class="sm-btn primary" data-preview-art="${esc(rid)}:${esc(regRef.vid)}:${esc(regRef.artId)}">看稿/核审</button>`;
            if (NATIVE?.openExternalFile) {
              btns += `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(regRef.vid)}:${esc(f.path)}">用WPS打开</button>`;
            } else if (caps.has("download")) {
              btns += `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(regRef.vid)}" target="_blank" rel="noopener">下载</a>`;
            }
          } else if (f.dirId && f.path && f.status !== "missing") {
            btns = `<button type="button" class="sm-btn" data-preview-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">在线预览</button>`;
            if (NATIVE?.openExternalFile) {
              btns += `<button type="button" class="sm-btn primary" data-open-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">用WPS打开</button>`;
            } else if (caps.has("download")) {
              const dlQ = new URLSearchParams({ dirId: f.dirId, path: f.path }).toString();
              btns += `<a class="btn-link sm-btn primary" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/workspace-file/download?${dlQ}" target="_blank" rel="noopener">下载原件</a>`;
            }
            if (caps.has("write")) {
              btns += `<button type="button" class="sm-btn" data-register-ws="${esc(rid)}|${esc(f.dirId)}|${esc(rdJob)}|${esc(m.id)}|${esc(f.path)}">📌登记留存</button>`;
            }
          }
          const tag = f.registered || regRef ? "已留存" : (f.status === "missing" ? "文件未找到" : "工作区原件");
          items.push(`<div class="deliv-item">` +
            `<div class="deliv-name">📄 <strong>${esc(f.path)}</strong><span class="meta">${f.size ? " · " + esc(fmtSize(f.size)) : ""} · ${tag}</span></div>` +
            `<div class="deliv-acts">${btns}</div></div>`);
        }
        for (const ma of (artsByMsgId.get(m.id) || [])) {
          const k = `${ma.art.dirId || ""}|${String(ma.art.path || "").toLowerCase()}`;
          if (seenKeys.has(k)) continue;
          seenKeys.add(k);
          let btns = `<button type="button" class="sm-btn primary" data-preview-art="${esc(rid)}:${esc(ma.vid)}:${esc(ma.artId)}">看稿/核审</button>`;
          if (NATIVE?.openExternalFile) {
            btns += `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(ma.vid)}:${esc(ma.art.path)}">用WPS打开</button>`;
          } else if (caps.has("download")) {
            btns += `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(ma.vid)}" target="_blank" rel="noopener">下载</a>`;
          }
          items.push(`<div class="deliv-item">` +
            `<div class="deliv-name">📄 <strong>${esc(ma.art.displayTitle || ma.art.path)}</strong><span class="meta">${ma.size ? " · " + esc(fmtSize(ma.size)) : ""} · 已留存</span></div>` +
            `<div class="deliv-acts">${btns}</div></div>`);
        }
        if (!items.length && !delRef) return "";
        const delBtn = delRef
          ? `<div class="deliv-item"><div class="deliv-name">📝 <strong>本轮交付正文快照</strong></div>` +
            `<div class="deliv-acts"><button type="button" class="sm-btn" data-preview-art="${esc(rid)}:${esc(delRef.vid)}:${esc(delRef.artId)}">查看交付正文</button></div></div>`
          : "";
        const headTxt = items.length
          ? `📎 成果直达（共 ${items.length} 份，点击直接查看/WPS打开）`
          : "📎 本轮交付成果";
        return `<div class="deliverable-box"><div class="deliv-title">${headTxt}</div>${items.join("")}${delBtn}</div>`;
      };
      $("#messages-list").innerHTML = r.messages.length ? r.messages.map((m) => {
        const cls = m.authorType === "human" ? "human" : m.authorType === "system" ? "system" : "agent";
        const rt = m.routing || null;
        let rtHtml = "";
        if (rt) {
          const lines = [];
          if ((rt.dispatched || []).length) lines.push(`<div class="meta">✓ 已派给：${rt.dispatched.map((x) => esc(x.name)).join("、")}</div>`);
          if ((rt.unmatched || []).length) {
            const uTxt = rt.unmatched.map((u) => `${esc(u.token)}（${esc(u.reason)}）`).join("；");
            const cands = [];
            const seen = new Set();
            for (const u of rt.unmatched) {
              for (const c of (u.candidates || [])) {
                if (!seen.has(c.agentId)) { seen.add(c.agentId); cands.push(c); }
              }
            }
            const supBtns = caps.has("dispatch") && cands.length
              ? cands.map((c) => `<button type="button" class="sm-btn" data-supplement="${esc(m.id)}:${esc(c.agentId)}">补派 ${esc(c.name)}</button>`).join("")
              : (!caps.has("dispatch") ? '<span class="meta">（无「派单」权限，请在电脑端授权后补派）</span>' : "");
            lines.push(`<div>⚠ 未匹配：${uTxt}</div><div class="row-gap">${supBtns}</div>`);
          }
          if (rt.finalIntent === "final_candidate" && !room.locked) {
            lines.push(`<div class="row-gap"><span class="meta">📌 候选终稿（未自动锁群）</span>` +
              (caps.has("decide")
                ? `<button type="button" class="sm-btn primary" data-final-preview="${esc(m.id)}">核对并确认终稿…</button>`
                : '<span class="meta">需「拍板」权限</span>') + `</div>`);
          }
          if (lines.length) rtHtml = `<div class="routing-box">${lines.join("")}</div>`;
        }
        const delivHtml = renderInlineDeliverables(m);
        const footBtns = [];
        if (m.hasThought) footBtns.push(`<button type="button" class="sm-btn" data-show-thought="${esc(rid)}:${esc(m.id)}">💭 思考</button>`);
        if (m.authorType !== "system" && caps.has("write")) footBtns.push(`<button type="button" class="sm-btn" data-reply="${esc(m.id)}:${m.seq}">回复</button>`);
        if (m.authorType !== "system" && caps.has("write")) footBtns.push(`<button type="button" class="sm-btn" data-pin-msg="${esc(rid)}:${esc(m.id)}">${m.pinned ? "取消置顶" : "📌置顶"}</button>`);
        if (m.authorType !== "system" && (caps.has("control") || (m.authorType === "human" && caps.has("write")))) {
          footBtns.push(`<button type="button" class="sm-btn" data-recall-msg="${esc(rid)}:${esc(m.id)}">撤回</button>`);
        }
        return `<li class="msg ${cls}" id="m-${esc(m.id)}">` +
          (m.authorType !== "system" ? `<div class="msg-head"><strong>${m.pinned ? "📌 " : ""}${esc(m.authorName)}</strong><span>#${m.seq}</span><span>${esc(fmtDate(m.ts))}</span></div>` : "") +
          `<div class="msg-body">${esc(m.text)}</div>` +
          `${delivHtml}${rtHtml}${footBtns.length ? `<div class="msg-foot">${footBtns.join("")}</div>` : ""}</li>`;
      }).join("") : '<li class="meta">此空间暂无消息。</li>';

      if (page === "before") chatPane.scrollTop = oldTop + chatPane.scrollHeight - oldH;
      else if (page === "reset" || atBottom) chatPane.scrollTop = chatPane.scrollHeight;
    }

    // 公开实时执行进度（内容签名不含秒数，由前台 1 秒计时器原地刷新秒数节点，零闪烁、不干扰输入法）
    const lps = info.liveProgress || [];
    const liveSig = lps.map((lp) => `${lp.agentId}:${lp.phase || ""}:${lp.step || ""}:${lp.startedAt || 0}`).join("|");
    if (r._liveSig !== liveSig) {
      r._liveSig = liveSig;
      const nowServerMs = Date.now() + (st.serverSkewMs || 0);
      $("#live-progress").innerHTML = lps.map((lp) => {
        const startMs = Number(lp.startedAt || 0);
        const sec = startMs > 0
          ? Math.max(0, Math.floor((nowServerMs - startMs) / 1000))
          : Math.max(0, Number(lp.elapsedSec || 0));
        return `<div class="lp-card"><div class="lp-head"><span class="lp-dot" aria-hidden="true"></span><strong>${esc(lp.agentName)}</strong>` +
          `<span>· ${esc(lp.phase || "执行中")} ·</span>` +
          `<span class="lp-sec" data-lp-start="${startMs}" data-lp-base="${Number(lp.elapsedSec || 0)}" data-lp-at="${r.lastSyncLocal || Date.now()}">${esc(fmtElapsed(sec))}</span></div>` +
          `<div class="meta">${esc(lp.step || "正在处理…")}</div></div>`;
      }).join("");
      if (atBottom && lps.length) chatPane.scrollTop = chatPane.scrollHeight;
    }

    // 输入框、待核回执条、上传按钮与权限（严格按变化更新；语音/拼音组合态不触碰输入框属性，防止安卓 WebView 触发 IME restartInput 导致语音断线或长按删除失效）
    const blocked = st.roomLoading || room.paused || room.globalPaused || room.locked || room.status === "ended";
    const wantComposerHidden = !caps.has("write");
    const wantReadOnly = st.roomLoading || Boolean(r.pendingOp?.busy);
    if (!st.entryComposing || wantComposerHidden || wantReadOnly) {
      setIfDiff($("#composer"), "hidden", wantComposerHidden);
      setIfDiff($("#btn-upload"), "hidden", !caps.has("upload"));
      setIfDiff($("#btn-upload"), "disabled", st.roomLoading || !caps.has("upload"));
      setIfDiff($("#entry"), "readOnly", wantReadOnly);
      setIfDiff($("#btn-send"), "disabled", st.roomLoading || Boolean(r.pendingOp?.busy) || (!r.pendingOp && blocked));
      setIfDiff($("#btn-send"), "textContent", st.roomLoading ? "切换中…" : (r.pendingOp ? (r.pendingOp.checkedMissing ? "按原单号重试" : "查上次提交结果") : "发送"));
      if ($("#pref-model")) {
        setIfDiff($("#pref-model"), "disabled", st.roomLoading || !caps.has("control"));
        setIfDiff($("#pref-model"), "placeholder", caps.has("control") ? "仅填电脑端已批准模型（留空默认）" : "需「控场」权限方可指定模型");
        if (!caps.has("control") && $("#pref-model").value) $("#pref-model").value = "";
      }
      if ($("#pref-effort")) {
        setIfDiff($("#pref-effort"), "disabled", st.roomLoading || !caps.has("control"));
        if (!caps.has("control") && $("#pref-effort").value) $("#pref-effort").value = "";
      }
      renderPendingOpBar(rid);

      const sel = $("#mention-select");
      setIfDiff(sel, "disabled", !caps.has("dispatch") || blocked);
      const quickBar = $("#quick-at-bar");
      const membersSig = (info.members || []).map((m) => `${m.name}:${m.mode}`).join("|");
      if (r._membersSig !== membersSig) {
        r._membersSig = membersSig;
        const curVal = sel.value;
        sel.innerHTML = '<option value="">@ 成员</option>' + (info.members || []).map((m) =>
          `<option value="${esc(m.name)}">${esc(m.name)} (${esc(MODE_LBL[m.mode] || m.mode)})</option>`
        ).join("");
        sel.value = curVal;
        if (quickBar) {
          quickBar.innerHTML = (info.members || []).map((m) =>
            `<button type="button" class="at-chip" data-quick-at="${esc(m.name)}">@${esc(m.name)}</button>`
          ).join("");
        }
      }
      if (quickBar && (!caps.has("dispatch") || blocked || !(info.members || []).length)) {
        setIfDiff(quickBar, "hidden", true);
      }
    } else {
      st.deferredRenderRid = rid;
    }

    // 动态任务清单（支持勾选完成与删除）
    $("#task-add-row").hidden = !caps.has("write");
    $("#task-dispatch-btn").hidden = !caps.has("dispatch");
    const tasks = info.tasks || [];
    $("#tasks-list").innerHTML = tasks.length ? tasks.map((t) =>
      `<li class="card"><div class="row-gap" style="justify-content:space-between;align-items:flex-start">` +
      `<label class="row-gap" style="align-items:flex-start;cursor:pointer;flex:1">` +
      `<input type="checkbox" ${t.done ? "checked" : ""} ${caps.has("write") ? "" : "disabled"} data-toggle-task="${esc(rid)}:${t.id}">` +
      `<span style="${t.done ? "text-decoration:line-through;color:var(--muted)" : ""}">${esc(t.text)}${t.assignee ? ` <span class="meta">(@${esc(t.assignee)})</span>` : ""}</span></label>` +
      (caps.has("write") ? `<button type="button" class="sm-btn" style="min-height:28px;padding:2px 7px" data-delete-task="${esc(rid)}:${t.id}" title="删除任务">✕</button>` : "") +
      `</div></li>`
    ).join("") : '<li class="meta">当前空间暂无动态任务。</li>';

    // 派单任务列表（按 A/B/C 清晰区分）
    $("#jobs-list").innerHTML = (info.jobs || []).length ? info.jobs.map((j) => {
      const mText = j.model ? `${j.modelSource === "runtime" ? "运行回报 " : "配置 "}${j.model}` : "模型未核实";
      const deskTag = j.needsDesktop ? '<span class="badge warn">待电脑操作</span>' : "";
      const stCls = j.group === "attention" ? "warn" : j.status === "completed" ? "" : "run";
      return `<li class="card"><div class="row-gap" style="justify-content:space-between"><strong>${esc(j.agentName)} · #${j.triggerSeq}</strong><span class="badges"><span class="badge ${stCls}">${esc(j.label)}</span>${deskTag}</span></div>` +
        `<div class="meta">${esc(MODE_LBL[j.mode] || j.mode)} · ${esc(mText)} · ${esc(fmtDate(j.updatedAt))}</div>` +
        (j.step || j.reason ? `<div class="meta">${esc(j.step || j.reason)}</div>` : "") +
        `<div class="row-gap"><button type="button" class="sm-btn" data-open-job="${esc(rid)}:${esc(j.jobId)}">查看回执与操作</button></div></li>`;
    }).join("") : '<li class="meta">当前空间暂无派单任务。</li>';

    // 成果区（复用上方已构建的 rounds/arts/artByDirPath/deliveryByJob 索引，支持全部历史版本对比与原件打开）
    $("#art-badge").textContent = arts.length ? `(${arts.length})` : "";
    const navArtDot = $("#nav-art-dot");
    if (navArtDot) {
      const totalArt = arts.length || rounds.reduce((n, rd) => n + (rd.files?.length || 0), 0);
      navArtDot.textContent = totalArt > 99 ? "99+" : (totalArt ? String(totalArt) : "");
      navArtDot.hidden = totalArt === 0;
    }
    $("#rounds-list").innerHTML = rounds.length ? rounds.map((rd, idx) => {
      const rdJob = rd.jobId || rd.job || "";
      const rdMid = rd.messageId || rd.message || "";
      const delRef = rdJob ? deliveryByJob.get(rdJob) : null;
      const filesHtml = (rd.files || []).map((f) => {
        const regRef = f.dirId ? artByDirPath.get(`${f.dirId}|${String(f.path || "").toLowerCase()}`) : null;
        let actionBtns = "";
        if (regRef) {
          actionBtns = `<button type="button" class="sm-btn primary" data-preview-art="${esc(rid)}:${esc(regRef.vid)}:${esc(regRef.artId)}">看稿/核审</button>`;
          if (NATIVE?.openExternalFile) {
            actionBtns += `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(regRef.vid)}:${esc(f.path)}">用WPS打开</button>`;
          }
        } else if (f.dirId && f.path && f.status !== "missing") {
          actionBtns = `<button type="button" class="sm-btn" data-preview-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">在线预览</button>`;
          if (NATIVE?.openExternalFile) {
            actionBtns += `<button type="button" class="sm-btn primary" data-open-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">用WPS打开</button>`;
          } else if (caps.has("download")) {
            const dlQ = new URLSearchParams({ dirId: f.dirId, path: f.path }).toString();
            actionBtns += `<a class="btn-link sm-btn primary" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/workspace-file/download?${dlQ}" target="_blank" rel="noopener">下载原件</a>`;
          }
          if (caps.has("write")) {
            actionBtns += `<button type="button" class="sm-btn" data-register-ws="${esc(rid)}|${esc(f.dirId)}|${esc(rdJob)}|${esc(rdMid)}|${esc(f.path)}">📌登记留存</button>`;
          }
        }
        const tag = f.registered ? "已留存" : (f.status === "missing" ? "文件未找到" : "工作区原件");
        return `<div class="row-gap" style="padding-top:6px;margin-top:6px;border-top:1px dashed var(--line);justify-content:space-between;align-items:center">` +
          `<div class="meta" style="flex:1;min-width:0;word-break:break-word">📄 <strong>${esc(f.dirLabel ? f.dirLabel + " / " : "")}${esc(f.path)}</strong>${f.size ? " · " + esc(fmtSize(f.size)) : ""} · ${tag}</div>` +
          `<div class="row-gap" style="flex:0 0 auto">${actionBtns}</div>` +
          `</div>`;
      }).join("");
      const delBtn = delRef
        ? `<div class="row-gap" style="margin-top:6px"><button type="button" class="sm-btn" data-preview-art="${esc(rid)}:${esc(delRef.vid)}:${esc(delRef.artId)}">查看本轮交付正文</button></div>`
        : "";
      return `<details class="card" ${idx === 0 ? "open" : ""} style="margin-bottom:8px"><summary><strong>#${rd.seq} ${esc(rd.agentName)}</strong> · ${esc(fmtDate(rd.ts))}${rd.files?.length ? ` · ${rd.files.length} 份文件` : ""}</summary>` +
        `<div class="meta" style="margin-top:4px">${esc(rd.summary || "")}</div>` +
        filesHtml + delBtn +
        `</details>`;
    }).join("") : '<p class="meta">暂无对话交付轮次。</p>';

    $("#artifacts-list").innerHTML = arts.length ? arts.map((a) => {
      const cur = a.currentVersionId || a.versions[0]?.id;
      const heading = a.displayTitle || a.path;
      const vers = a.versions || [];
      const verRows = vers.map((v, idx) =>
        `<div class="row-gap" style="padding-top:4px;border-top:1px dashed var(--line)">` +
        `<span class="meta" style="flex:1">${v.id === cur ? "当前版" : `历史版 #${vers.length - idx}`} · ${esc(fmtDate(v.at))} · ${esc(v.sha256.slice(0, 10))}</span>` +
        `<button type="button" class="sm-btn primary" data-preview-art="${esc(rid)}:${esc(v.id)}:${esc(a.id)}">看稿/核审</button>` +
        (caps.has("download")
          ? (NATIVE?.openExternalFile
            ? `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(v.id)}:${esc(a.path)}">用WPS打开 (${esc(fmtSize(v.size))})</button>`
            : (NATIVE
              ? `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(v.id)}:${esc(a.path)}">下载 (${esc(fmtSize(v.size))})</button>`
              : `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(v.id)}" target="_blank" rel="noopener">下载 (${esc(fmtSize(v.size))})</a>`))
          : "") +
        `</div>`
      ).join("");
      const cmpBar = vers.length > 1
        ? `<div class="row-gap" style="margin-top:6px;padding-top:6px;border-top:1px solid var(--line)">` +
          `<select class="cmp-sel-a" data-art-cmp="${esc(a.id)}" style="flex:1;min-width:90px">${vers.map((v, idx) => `<option value="${esc(v.id)}" ${idx === 1 ? "selected" : ""}>${v.id === cur ? "当前版" : "历史#" + (vers.length - idx)} (${esc(v.sha256.slice(0, 6))})</option>`).join("")}</select>` +
          `<span class="meta">→</span>` +
          `<select class="cmp-sel-b" data-art-cmp="${esc(a.id)}" style="flex:1;min-width:90px">${vers.map((v, idx) => `<option value="${esc(v.id)}" ${idx === 0 ? "selected" : ""}>${v.id === cur ? "当前版" : "历史#" + (vers.length - idx)} (${esc(v.sha256.slice(0, 6))})</option>`).join("")}</select>` +
          `<button type="button" class="sm-btn" data-compare-pick="${esc(rid)}:${esc(a.id)}">对比两版</button></div>`
        : "";
      return `<li class="card"><strong>${esc(heading)}</strong>` +
        `<div class="meta">${a.dirId === "@delivery" ? "交付正文" : "相对路径：" + esc(a.path)} · 共 ${vers.length} 个版本</div>` +
        verRows + cmpBar + `</li>`;
    }).join("") : '<li class="meta">暂无已留存成果。</li>';
  }

  function ensureRoomState(rid) {
    if (!st.rooms.has(rid)) {
      const bk = loadRoomBackup(rid);
      st.rooms.set(rid, {
        messages: [], older: false, epoch: "", history: 0, stateVersion: 0, info: null,
        draft: bk?.draft || "", replyTo: null, pendingOp: bk?.pendingOp || null,
      });
    }
    return st.rooms.get(rid);
  }

  async function reconcilePendingOp(rid, { autoOnly = false } = {}) {
    const r = st.rooms.get(rid);
    if (!r || !r.pendingOp || r.pendingOp.busy) return;
    const myEpoch = st.authEpoch;
    r.pendingOp.busy = true;
    if (rid === st.selectedRoom) renderRoom(rid);
    try {
      const opCode = r.pendingOp.body.operationId;
      const chk = await api(`/spaces/${rid}/operations/${encodeURIComponent(opCode)}`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      if (chk.found) {
        r.pendingOp = null;
        r.draft = "";
        r.replyTo = null;
        if (rid === st.selectedRoom) {
          $("#entry").value = "";
          $("#reply-preview").hidden = true;
        }
        saveRoomBackup(rid);
        showNotice("已核实回执：上次提交已到达电脑并生效，无需重发。");
        await syncRoom(rid);
        return;
      }
      r.pendingOp.checkedMissing = true;
      r.pendingOp.busy = false;
      saveRoomBackup(rid);
      if (!autoOnly) showNotice("已核实电脑尚未收到上次提交，可点击「按原单号重试」或放弃。");
      if (rid === st.selectedRoom) renderRoom(rid);
    } catch (err) {
      if (r.pendingOp) r.pendingOp.busy = false;
      if (err.status === 403) {
        purgeSpaceData(rid, "该空间的手机权限已变更或撤回。");
        await loadOverview();
        return;
      }
      if (!autoOnly) showNotice(err.message);
      handleError(err);
      if (rid === st.selectedRoom) renderRoom(rid);
    }
  }

  function renderRoomSwitching(rid, errorMsg = "") {
    const sp = st.spaces.find((s) => s.id === rid);
    $("#empty-stage").hidden = true;
    const curR = st.rooms.get(rid);
    if (curR) { curR._msgSig = ""; curR._liveHtml = ""; curR._membersSig = ""; }
    st.entryComposing = false;
    $("#room-stage").hidden = false;
    $("#room-name").textContent = sp ? sp.name : "正在切换空间…";
    $("#room-status").textContent = errorMsg ? "同步失败 · 已锁定发送" : "正在同步最新状态…";
    $("#btn-control").hidden = true;
    $("#btn-discussion").hidden = true;
    $("#btn-reopen").hidden = true;
    $("#btn-older").hidden = true;
    $("#live-progress").innerHTML = "";
    $("#reply-preview").hidden = true;
    $("#pending-op-bar").hidden = true;
    $("#entry").value = "";
    $("#entry").readOnly = true;
    $("#btn-send").disabled = true;
    $("#btn-send").textContent = errorMsg ? "请重试" : "同步中…";
    $("#btn-upload").disabled = true;
    $("#mention-select").disabled = true;
    $("#messages-list").innerHTML = errorMsg
      ? `<li class="card"><strong>加载空间失败</strong><div class="meta">${esc(errorMsg)}</div><div class="row-gap"><button type="button" class="sm-btn primary" id="btn-retry-room">重新加载此空间</button></div></li>`
      : '<li class="meta">正在同步所选空间内容，同步完成前已锁定发送、上传与审批…</li>';
    if ($("#btn-retry-room")) {
      $("#btn-retry-room").onclick = () => enterRoom(rid, true, st.nav);
    }
  }

  async function syncRoom(rid = st.selectedRoom, older = false, expectedGen = null) {
    if (!rid || !st.device) return;
    const myEpoch = st.authEpoch;
    const myGen = expectedGen == null ? st.roomSwitchGen : expectedGen;
    const r = ensureRoomState(rid);
    if (!older && r.syncing && !st.roomLoading) return;
    r.syncing = true;
    const q = new URLSearchParams();
    if (r.epoch) {
      q.set("epoch", r.epoch);
      q.set("history", String(r.history));
      q.set(older ? "before" : "after", String(older ? (r.messages[0]?.seq || 0) : (r.messages.at(-1)?.seq || 0)));
    }
    try {
      const info = await api(`/spaces/${rid}/sync?` + q.toString(), undefined, { roomId: rid, timeoutMs: 40000 });
      // 审计 §三 图1 & §三.2：权限变更或已切走空间时立即丢弃迟到响应，绝不重新污染画面！
      if (st.authEpoch !== myEpoch || !st.device) return;
      if (rid !== st.selectedRoom || myGen !== st.roomSwitchGen) return;
      if (info.room?.id && info.room.id !== rid) return;
      if (info.serverTime) st.serverSkewMs = Number(info.serverTime) - Date.now();
      r.lastSyncLocal = Date.now();
      r.info = info;
      r.epoch = info.epoch;
      r.history = info.history;
      r.stateVersion = info.stateVersion;
      if (info.desktopFocus !== undefined) st.desktopFocus = info.desktopFocus;
      if (info.page === "reset") {
        r.messages = info.messages;
        r.older = info.more;
      } else {
        const merged = new Map(r.messages.map((m) => [m.id, m]));
        for (const m of info.messages) merged.set(m.id, m);
        r.messages = [...merged.values()].sort((a, b) => a.seq - b.seq);
        if (info.page === "before") r.older = info.more;
      }
      st.roomLoading = false;
      st.roomError = "";
      if (rid === st.selectedRoom && myGen === st.roomSwitchGen) {
        if ($("#entry").value !== r.draft && !document.activeElement?.matches?.("#entry")) {
          $("#entry").value = r.draft;
        }
        renderRoom(rid, info.page);
      }
      setOnline(true);
    } catch (err) {
      if (err.name === "AbortError") return;
      if (rid !== st.selectedRoom || myGen !== st.roomSwitchGen) return;
      if (err.status === 403) {
        st.roomLoading = false;
        purgeSpaceData(rid, "该空间的手机权限已变更或撤回，已清除画面与草稿。");
        await loadOverview();
        return;
      }
      if (st.roomLoading) {
        st.roomError = err.message || "网络异常，未能加载目标空间";
        renderRoomSwitching(rid, st.roomError);
      }
      handleError(err);
    } finally {
      r.syncing = false;
    }
  }

  async function enterRoom(rid, manual = true, targetNav = "chat") {
    if (!rid) return;
    const prevRid = st.selectedRoom;
    if (prevRid && prevRid !== rid) {
      const prevR = st.rooms.get(prevRid);
      if (prevR && !st.roomLoading) {
        prevR.draft = $("#entry").value || "";
        flushRoomBackup(prevRid);
      }
      abortRoomRequests(prevRid);
      closeSheet(true);
    }
    if (manual && st.followDesktop) {
      st.followDesktop = false;
      $("#follow-btn").setAttribute("aria-pressed", "false");
    }
    const myGen = ++st.roomSwitchGen;
    st.selectedRoom = rid;
    st.roomLoading = true;
    st.roomError = "";
    const r = ensureRoomState(rid);
    try { if (st.device?.id) sessionStorage.setItem("ac_mob_last_room_" + st.device.id, rid); } catch (_) {}
    renderSpaces();
    setNav(targetNav);
    // 审计 §三 图1：切换瞬间立刻清空旧空间画面并禁用发送/上传/审批，等目标空间同步成功才解锁！
    renderRoomSwitching(rid);
    await syncRoom(rid, false, myGen);
    if (rid === st.selectedRoom && myGen === st.roomSwitchGen && !st.roomLoading && r.pendingOp && !r.pendingOp.checkedMissing) {
      reconcilePendingOp(rid, { autoOnly: true });
    }
  }

  async function loadOverview() {
    if (!st.device) return;
    const myEpoch = st.authEpoch;
    const [sp, ib] = await Promise.all([api("/spaces"), api("/inbox")]);
    if (!st.device) return;
    const newSpaces = sp.spaces || [];
    const allowedSet = new Set(newSpaces.map((s) => s.id));
    // 审计 §三.2：若任何已打开/已缓存的空间被撤权或设为私密，立刻彻底清空其画面与弹窗！
    const evicted = [];
    for (const oldRid of [...st.rooms.keys()]) {
      if (!allowedSet.has(oldRid)) evicted.push(oldRid);
    }
    if (st.selectedRoom && !allowedSet.has(st.selectedRoom) && !evicted.includes(st.selectedRoom)) {
      evicted.push(st.selectedRoom);
    }
    if (st.sheetRoomId && !allowedSet.has(st.sheetRoomId) && !evicted.includes(st.sheetRoomId)) {
      evicted.push(st.sheetRoomId);
    }
    st.spaces = newSpaces;
    st.inbox = ib.items || [];
    st.globalPaused = Boolean(sp.globalPaused);
    st.canGlobalPause = Boolean(sp.canGlobalPause);
    st.canCreateSpace = Boolean(sp.canCreateSpace);
    if (Array.isArray(sp.roomModes)) st.roomModes = sp.roomModes;
    st.epoch = sp.epoch || st.epoch;
    st.catalogVersion = sp.catalogVersion ?? st.catalogVersion;
    st.desktopFocus = sp.desktopFocus || null;
    if (st.device) st.device.hostName = sp.hostName || st.device.hostName;
    for (const rid of evicted) {
      purgeSpaceData(rid, "该空间的手机权限已变更或设为仅限本机，已立即清空内容。");
    }
    renderSpaces();
    renderInbox();
    setOnline(true);
    if (st.authEpoch === myEpoch && st.followDesktop && st.desktopFocus?.roomId
        && allowedSet.has(st.desktopFocus.roomId) && st.desktopFocus.roomId !== st.selectedRoom) {
      await enterRoom(st.desktopFocus.roomId, false, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
    }
  }

  async function refresh() {
    if (document.hidden) return;
    if (st.polling) {
      st.refreshQueued = true;
      return;
    }
    // 离线或本地会话到期立即锁屏并清空已展示内容
    if (st.device && st.expiresAt && Date.now() >= st.expiresAt) {
      signedOut("手机会话已到期，请在电脑端重新配对。", true);
      return;
    }
    st.polling = true;
    st.refreshQueued = false;
    try {
      if (st.pendingPair) {
        await finishPair();
      } else if (st.device) {
        await loadOverview();
        if (st.selectedRoom && hasSpace(st.selectedRoom)) await syncRoom(st.selectedRoom);
      }
    } catch (err) {
      handleError(err);
    } finally {
      st.polling = false;
      if (st.refreshQueued && !document.hidden) {
        st.refreshQueued = false;
        setTimeout(refresh, 60);
      }
    }
  }

  async function probeHealth() {
    const t0 = Date.now();
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 8000);
    try {
      const res = await fetch(apiBase() + "/health", { cache: "no-store", redirect: "error", signal: ctrl.signal });
      const data = await res.json().catch(() => ({}));
      const ms = Date.now() - t0;
      if (res.ok && data.ok) {
        const msg = `✅ 电脑端连通正常（延迟 ${ms} ms）。若尚未进入工作台，请点击「重试连接电脑」或重新扫码配对。`;
        $("#pair-help").textContent = msg;
        showNotice(`电脑端连通正常（${ms} ms）`);
        return true;
      }
      const msg = `⚠️ 电脑端返回 HTTP ${res.status}（可能是电脑未点击开启「远程手机控制」）。`;
      $("#pair-help").textContent = msg;
      showNotice(msg);
      return false;
    } catch (err) {
      const msg = err.name === "AbortError"
        ? "⚠️ 连接电脑超时（8 秒无响应）：请确认手机 Tailscale 已连接且电脑未休眠。"
        : `⚠️ 无法连接电脑（${err.message || "网络错误"}）：请检查手机 Tailscale 与 DNS 设置。`;
      $("#pair-help").textContent = msg;
      showNotice(msg);
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  function showConnectFailure(err) {
    setOnline(false, "连接失败");
    $("#app-shell").hidden = true;
    $("#pair-screen").hidden = false;
    $("#pair-form").hidden = !pairCode;
    $("#pair-pending").hidden = !st.pendingPair;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
    const reason = err?.message || "请确认手机 Tailscale 已连接、电脑 AgentChat 已开启「远程手机控制」";
    $("#pair-help").textContent = `暂时无法连接电脑端：${reason}`;
  }

  async function finishPair({ manual = false, fromBoot = false } = {}) {
    if (st.finishingPair) return;
    st.finishingPair = true;
    const statusEl = $("#pair-pending-status");
    if (manual && statusEl) statusEl.textContent = "正在向电脑查询授权状态…";
    try {
      const res = await api("/pair/finish", {}, { timeoutMs: 12000 });
      st.pendingPair = Boolean(res.pending);
      if (res.pending) {
        $("#pair-screen").hidden = false;
        $("#app-shell").hidden = true;
        $("#pair-pending").hidden = false;
        $("#pair-form").hidden = true;
        if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
        $("#confirmation").textContent = res.confirmation;
        if (statusEl) {
          statusEl.textContent = `电脑核对确认码并点「确认配对并生效」后会自动进入（上次检测 ${fmtTime(Date.now())}）`;
        }
        setOnline(false, "等待电脑确认");
        schedulePairPoll(1500);
      } else {
        stopPairPoll();
        if (res.token && NATIVE?.saveToken) await NATIVE.saveToken(res.token);
        pairCode = null;
        setOnline(true, "已授权，正在进入…");
        await bootSignedIn(12000);
      }
    } catch (err) {
      if (err.status === 401) {
        stopPairPoll();
        st.pendingPair = false;
        if (!pairCode) {
          signedOut(fromBoot ? "当前尚未配对或授权已失效，请重新扫码配对。" : (err.message || "配对已失效，请重新扫码。"), true);
        }
      } else if (st.pendingPair) {
        if (statusEl) statusEl.textContent = `连接波动（${err.message || "网络暂不可达"}），2 秒后自动重试…`;
        schedulePairPoll(2500);
      } else if (fromBoot) {
        showConnectFailure(err);
      } else if (manual) {
        showNotice(err.message || "查询授权状态失败，请重试");
      }
    } finally {
      st.finishingPair = false;
    }
  }

  async function bootSignedIn(timeoutMs = 15000) {
    stopPairPoll();
    const dev = await api("/device", undefined, { timeoutMs });
    st.device = dev;
    st.pendingPair = false;
    st.expiresAt = dev.expiresAt || (Date.now() + (dev.expiresIn || 3600) * 1000);
    st.keepAlive = dev.keepAlive || null;
    st.desktopFocus = dev.desktopFocus || null;
    $("#pair-screen").hidden = true;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
    $("#app-shell").hidden = false;
    syncLayout();
    await loadOverview();
    // 审计 §三.3：页面重载后自动恢复上次停留的空间与待核记录，并立刻向电脑查回执！
    let lastRid = "";
    try { lastRid = sessionStorage.getItem("ac_mob_last_room_" + dev.id) || ""; } catch (_) {}
    if (!lastRid) {
      // 若任一空间留有待核操作，自动优先进入该空间对账
      for (const sp of st.spaces) {
        const bk = loadRoomBackup(sp.id);
        if (bk?.pendingOp) { lastRid = sp.id; break; }
      }
    }
    if (lastRid && hasSpace(lastRid)) {
      await enterRoom(lastRid, false, "chat");
    }
    connectSSE();
  }

  async function tryBootSignedIn() {
    $("#app-shell").hidden = true;
    $("#pair-screen").hidden = false;
    $("#pair-form").hidden = true;
    $("#pair-pending").hidden = true;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
    $("#pair-help").textContent = "正在连接电脑端工作台…";
    setOnline(false, "正在连接…");
    try {
      await bootSignedIn(12000);
    } catch (err) {
      if (err.status === 401) {
        if (NATIVE?.hasPairSecret && !NATIVE.hasPairSecret()) {
          signedOut("当前尚未配对或授权已失效，请重新扫码配对。", true);
        } else {
          await finishPair({ fromBoot: true });
        }
      } else {
        showConnectFailure(err);
      }
    }
  }

  // 安全发送（审计 §三.3）：发前先持久化 pendingOp，断网/重载后查回执再决定按原单号重试
  async function retryPendingMessage(rid) {
    const r = st.rooms.get(rid);
    if (!r || !r.pendingOp || r.pendingOp.busy) return;
    if (r.info?.room && r.pendingOp.body?.round && r.pendingOp.body.round !== r.info.room.round) {
      showNotice("空间已进入新一轮，禁止按旧单号重试，请重新核对草稿。");
      return;
    }
    r.pendingOp.busy = true;
    renderRoom(rid);
    try {
      const res = await api(`/spaces/${rid}/messages`, r.pendingOp.body, { roomId: rid });
      r.pendingOp = null;
      r.draft = "";
      r.replyTo = null;
      $("#entry").value = "";
      $("#reply-preview").hidden = true;
      saveRoomBackup(rid);
      showNotice(res.jobIds?.length ? `已按原单号送达并派单 ${res.jobIds.length} 项` : "消息已按原单号送达");
      await syncRoom(rid);
    } catch (err) {
      if (err.status && err.status < 500) {
        r.pendingOp = null;
        saveRoomBackup(rid);
      }
      showNotice(err.message);
      handleError(err);
    } finally {
      if (r.pendingOp) r.pendingOp.busy = false;
      if (st.rooms.has(rid)) renderRoom(rid);
    }
  }

  async function sendComposerMessage() {
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (st.roomLoading || !r || !r.info || r.info.room?.id !== rid) {
      showNotice("目标空间仍在同步中，同步完成前禁止发送");
      return;
    }
    if (r.pendingOp?.busy) return;
    if (r.pendingOp) {
      if (r.pendingOp.checkedMissing) return retryPendingMessage(rid);
      return reconcilePendingOp(rid);
    }

    const text = $("#entry").value.trim();
    if (!text) return;
    const prefs = {};
    if ($("#pref-model").value.trim()) prefs.model = $("#pref-model").value.trim();
    if ($("#pref-effort").value) prefs.effort = $("#pref-effort").value;
    if ($("#pref-context").value) prefs.context = Number($("#pref-context").value);
    if ($("#pref-history").value) prefs.historyMode = $("#pref-history").value;
    if ($("#pref-output").value) prefs.output = $("#pref-output").value;
    if ($("#pref-seqs").value.trim()) prefs.selectedSeqs = $("#pref-seqs").value.trim();

    const body = {
      operationId: opId(),
      round: r.info.room.round,
      text,
      ...(r.replyTo ? { replyTo: r.replyTo.id } : {}),
      ...(Object.keys(prefs).length ? { preferences: prefs } : {}),
    };
    r.draft = text;
    r.pendingOp = { body, busy: true, checkedMissing: false, createdAt: Date.now() };
    saveRoomBackup(rid);
    renderRoom(rid);
    try {
      const res = await api(`/spaces/${rid}/messages`, body, { roomId: rid });
      r.pendingOp = null;
      r.draft = "";
      r.replyTo = null;
      $("#entry").value = "";
      $("#reply-preview").hidden = true;
      saveRoomBackup(rid);
      showNotice(res.jobIds?.length ? `已派单 ${res.jobIds.length} 项` : "消息已发送");
      await syncRoom(rid);
    } catch (err) {
      if (!err.status || err.status >= 500) {
        showNotice("未收到电脑回执（已留存单号与草稿）。联网或重载后点「查上次提交结果」核实，绝不盲目重发。");
      } else {
        r.pendingOp = null;
        saveRoomBackup(rid);
        showNotice(err.message);
      }
      handleError(err);
    } finally {
      if (r.pendingOp) r.pendingOp.busy = false;
      if (st.rooms.has(rid)) renderRoom(rid);
    }
  }

  // 安全分片上传（审计 §五.2：仅落盘隔离区并返回相对路径，不自动派单）
  async function handleFileUpload(file) {
    const rid = st.selectedRoom;
    if (!rid || !file) return;
    if (st.roomLoading || st.rooms.get(rid)?.info?.room?.id !== rid) {
      showNotice("目标空间仍在同步中，同步完成前禁止上传");
      return;
    }
    showNotice(`正在安全上传「${file.name}」…`);
    try {
      const buf = await file.arrayBuffer();
      let hexSha = "";
      if (crypto?.subtle) {
        const dig = await crypto.subtle.digest("SHA-256", buf);
        hexSha = Array.from(new Uint8Array(dig), (b) => b.toString(16).padStart(2, "0")).join("");
      }
      const init = await api(`/spaces/${rid}/uploads/init`, {
        filename: file.name, size: buf.byteLength, expectedSha256: hexSha,
      }, { roomId: rid });
      const chunkSize = init.chunkSize || 524288;
      let offset = 0;
      while (offset < buf.byteLength) {
        const slice = buf.slice(offset, offset + chunkSize);
        await api(`/spaces/${rid}/uploads/${encodeURIComponent(init.uploadId)}/chunk`, undefined, {
          roomId: rid,
          rawBody: slice,
          extraHeaders: { "Content-Type": "application/octet-stream", "X-Upload-Offset": String(offset) },
          timeoutMs: 20000,
        });
        offset += slice.byteLength;
      }
      const done = await api(`/spaces/${rid}/uploads/${encodeURIComponent(init.uploadId)}/commit`, {}, { roomId: rid });
      const inp = $("#entry");
      const tag = `[已上传文件：${done.relPath}（${fmtSize(done.size)}）]`;
      inp.value = inp.value ? `${inp.value}\n${tag}` : tag;
      const r = st.rooms.get(rid);
      if (r) { r.draft = inp.value; saveRoomBackup(rid); }
      showNotice(`上传完成：${done.relPath}（未自动派单，请确认后发送）`);
    } catch (err) {
      showNotice(err.message || "上传失败");
      handleError(err);
    }
  }

  async function openJobSheet(rid, jobId) {
    const myEpoch = st.authEpoch;
    openSheet("派单详情与回执", '<p class="meta">正在读取…</p>', rid);
    try {
      const { job } = await api(`/spaces/${rid}/jobs/${encodeURIComponent(jobId)}`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const r = st.rooms.get(rid);
      const caps = new Set((r?.info?.capabilities) || (st.spaces.find((s) => s.id === rid)?.capabilities) || []);
      const rep = job.report || {};
      const pref = job.preferences || {};
      const decHtml = (job.decisions || []).map((d) =>
        `<div class="card"><strong>${d.answer ? "已拍板" : "【待拍板】"} ${esc(d.question)}</strong>` +
        (d.answer
          ? `<div class="meta">结果：${esc(d.answer)}</div>`
          : (caps.has("decide")
            ? `<div class="row-gap">${(d.options || []).map((o) =>
                `<button type="button" class="sm-btn primary" data-decide="${esc(rid)}|${esc(job.jobId)}|${esc(d.id)}|${esc(o)}">${esc(o)}</button>`
              ).join("")}</div><div class="meta">提示：拍板将记录决定并放行已批准的后继任务。</div>`
            : '<div class="meta">当前设备无「拍板」权限，请在电脑端授权。</div>')) + `</div>`
      ).join("");

      const bodyForm = job.subState === "awaiting_human_body"
        ? (caps.has("decide")
          ? `<div class="card"><strong>补交外部正文</strong><textarea id="mob-body-txt" rows="4" placeholder="粘贴外部答复正文…"></textarea>` +
            `<button type="button" class="primary sm-btn" id="mob-body-submit">提交正文</button></div>`
          : '<div class="warn-box">需要「拍板」权限才可补交外部正文。</div>')
        : "";

      const unknownBox = (job.status === "sent_unknown" && job.subState !== "awaiting_human_body")
        ? `<div class="warn-box"><strong>结果未知，请先核实（严禁自动重发）</strong>` +
          (caps.has("decide")
            ? `<div class="row-gap" style="margin-top:6px"><button type="button" class="sm-btn primary" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|human_confirmed">核实已完成</button>` +
              (caps.has("dispatch") ? `<button type="button" class="sm-btn" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|redispatch">确认未送达，重派</button>` : "") +
              `<button type="button" class="sm-btn danger" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|cancel">取消</button></div>`
            : '<div class="meta">当前设备无「拍板」权限，请回电脑端核实。</div>') + `</div>`
        : "";

      const deskNote = job.needsDesktop
        ? '<div class="warn-box">⏳ <strong>待电脑操作</strong>：该任务属于模式 B 外部桌面窗口粘贴，请在电脑端完成复制发送或粘贴回传。</div>' : "";

      const html = `
        <div class="card">
          <strong>${esc(job.roomName)} · ${esc(job.agentName)}</strong>
          <div class="meta">${esc(MODE_LBL[job.mode] || job.mode)} · ${esc(job.label)} · 派单 ${esc(job.jobId)}</div>
          <div class="meta">历史范围：${esc(rep.historyRange || pref.historyMode || "按预算自动扩展")}</div>
          <div class="meta">输入预算：${esc(rep.inputBudget || (pref.context || 32000) + " 字")}${rep.inputChars ? " · 实送 " + esc(rep.inputChars) + " 字" : ""}</div>
          <div class="meta">模型窗口：${esc(rep.modelWindow || pref.contextWindow || "客户端默认")}${rep.windowStatus ? "（" + esc(rep.windowStatus) + "）" : ""}</div>
          <div class="meta">实传参数：${esc(rep.sent || "未核实")}</div>
          <div class="meta">实际模型：${esc(job.modelSource === "runtime" ? job.model : "未核实")}</div>
        </div>
        ${deskNote}${unknownBox}${decHtml}${bodyForm}
        ${job.trigger ? `<div class="card"><strong>触发原文 #${job.trigger.seq}</strong><div class="preview-pre">${esc(job.trigger.text)}</div></div>` : ""}
        ${job.result ? `<div class="card"><strong>结果原文 #${job.result.seq}</strong><div class="preview-pre">${esc(job.result.text)}</div></div>` : ""}
      `;
      openSheet(`派单详情 · ${job.agentName}`, html, rid);
      if ($("#mob-body-submit")) {
        $("#mob-body-submit").onclick = async () => {
          const txt = $("#mob-body-txt").value.trim();
          if (!txt) return showNotice("请填写正文");
          try {
            await api(`/spaces/${rid}/jobs/${encodeURIComponent(job.jobId)}/submit-body`, {
              operationId: opId(), attemptId: job.attemptId, memberConfigVer: job.memberConfigVer, text: txt,
            }, { roomId: rid });
            showNotice("已补交外部正文");
            closeSheet(true);
            await refresh();
          } catch (e) { showNotice(e.message); }
        };
      }
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      if (err.status === 403) { purgeSpaceData(rid, err.message); return; }
      openSheet("派单详情", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  // 审计 §二：精确坐标对齐表格 + Word/Text/Excel 连续翻页 + 未看全禁止整份批准（保留留意见/退回）
  async function openArtifactPreviewSheet(rid, vid, artId, offset = 0, sheet = 0) {
    const myEpoch = st.authEpoch;
    const pageLimit = 100;
    openSheet("成果只读看稿与核审", '<p class="meta">正在由电脑生成精确只读预览…</p>', rid);
    try {
      const q = new URLSearchParams({ offset: String(offset), limit: String(pageLimit), sheet: String(sheet) });
      const p = await api(`/spaces/${rid}/artifacts/${encodeURIComponent(vid)}/preview?${q}`, undefined, { roomId: rid, timeoutMs: 40000 });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const caps = new Set((st.rooms.get(rid)?.info?.capabilities) || []);

      let bodyHtml = "";
      let pagerHtml = "";
      if (p.kind === "text") {
        bodyHtml = `<div class="preview-pre">${esc(p.text)}</div>`;
      } else if (p.kind === "docx") {
        bodyHtml = `<div class="preview-pre">${(p.items || []).map((it) => `[${esc(it.loc || "")}] ${esc(it.text || "")}`).join("\n")}</div>`;
      } else if (p.kind === "xlsx") {
        const sh = p.sheet;
        const sheetTabs = (p.sheetNames || []).length > 1
          ? `<div class="row-gap">${p.sheetNames.map((sn, idx) =>
              `<button type="button" class="sm-btn ${idx === p.sheetIndex ? "primary" : ""}" data-pv-sheet="${idx}">${esc(sn)}</button>`
            ).join("")}</div>` : "";
        if (sh) {
          const headCols = (sh.columns || []).map((c) => `<th>${esc(c)}</th>`).join("");
          const bodyRows = (sh.rows || []).map((row, rIdx) =>
            `<tr><th>${sh.rowNumbers?.[rIdx] ?? (rIdx + 1)}</th>${row.map((cell) => `<td>${esc(cell)}</td>`).join("")}</tr>`
          ).join("");
          bodyHtml = `${sheetTabs}<div class="meta">工作表：<strong>${esc(sh.name)}</strong>（共 ${sh.totalRows} 行 × ${sh.totalCols} 列）</div>` +
            `<div style="overflow:auto;max-height:52vh"><table class="preview-table"><thead><tr><th>#</th>${headCols}</tr></thead><tbody>${bodyRows}</tbody></table></div>`;
        } else {
          bodyHtml = `${sheetTabs}<p class="meta">工作表为空或不可读。</p>`;
        }
      } else if (p.kind === "media") {
        if (p.canDownload) {
          let mediaSrc = p.inlineUrl;
          if (NATIVE?.getHeaders) {
            mediaSrc = await fetchAuthedBlobUrl(`/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}?disposition=inline`, rid);
            if (st.authEpoch !== myEpoch || !hasSpace(rid)) { revokeBlobUrls(); return; }
          }
          bodyHtml = p.mediaType === "pdf"
            ? `<iframe class="preview-frame" title="PDF 预览" src="${esc(mediaSrc)}"></iframe>`
            : `<img class="preview-img" alt="成果图片" src="${esc(mediaSrc)}">`;
        } else {
          bodyHtml = '<div class="warn-box">查看图片/PDF 原件流需要「下载预览」权限，请在电脑端授权。</div>';
        }
      } else {
        bodyHtml = `<div class="warn-box">${esc(p.coverageNote)}</div>`;
      }

      // 分页条（Word / Text / Excel 均支持翻页与直达末尾）
      if (["text", "docx", "xlsx"].includes(p.kind) && p.totalItems > 0) {
        const rem = Math.max(0, p.totalItems - p.shownEnd);
        const prevOff = Math.max(0, p.offset - p.limit);
        const nextOff = p.offset + p.limit;
        const endOff = Math.max(0, Math.floor((p.totalItems - 1) / p.limit) * p.limit);
        pagerHtml = `<div class="pager-bar">` +
          `<span style="flex:1">当前展示第 <strong>${p.shownStart}–${p.shownEnd}</strong> / 共 <strong>${p.totalItems}</strong>${rem > 0 ? `（尚有 ${rem} 处未展示）` : "（已到末尾）"}</span>` +
          (p.offset > 0 ? `<button type="button" class="sm-btn" id="pv-prev">上一页</button>` : "") +
          (p.hasMore ? `<button type="button" class="sm-btn primary" id="pv-next">下一页</button><button type="button" class="sm-btn" id="pv-end">跳到末尾</button>` : "") +
          `</div>`;
      }

      const warnBoxes = [];
      if (!p.isLatest) {
        warnBoxes.push(`<div class="warn-box">⚠ <strong>已有新版本（${esc(p.currentVersionId)}）</strong>：当前查看的是历史版本，提交仅绑定本版本（${esc(p.versionId)}）与摘要。</div>`);
      }
      if (p.approvalBlocked) {
        warnBoxes.push(`<div class="warn-box">⛔ <strong>已限制整份批准</strong>：表格列对齐无法完全保证或存在未覆盖列，请下载原件核对；当前仍可提交「留意见」或「退回修改」。</div>`);
      } else if (!p.viewedComplete) {
        warnBoxes.push(`<div class="warn-box">⚠ <strong>内容尚未核对完整</strong>：为防遗漏末尾条款，翻阅完所选版本的全部页/工作表前已禁用「正式批准」；可随时「留意见」或「退回修改」。</div>`);
      }
      if ((p.warnings || []).length) {
        warnBoxes.push(`<div class="warn-box">${p.warnings.map((w) => `<div>• ${esc(w)}</div>`).join("")}</div>`);
      }

      const canApprove = caps.has("decide") && p.viewedComplete && !p.approvalBlocked;
      const decideHtml = (caps.has("decide") || caps.has("write"))
        ? `<div class="card"><strong>绑定本版本核审（SHA-256 ${esc(p.sha256.slice(0, 12))}）</strong>` +
          `<textarea id="art-dec-note" rows="2" placeholder="输入核稿意见或退回修改要求…"></textarea>` +
          `<div class="row-gap">` +
          (caps.has("decide") ? `<button type="button" class="primary sm-btn" id="art-approve-btn" ${canApprove ? "" : "disabled"}>正式批准此版本</button>` : "") +
          (caps.has("decide") ? `<button type="button" class="danger sm-btn" id="art-return-btn">退回修改</button>` : "") +
          (caps.has("write") ? `<button type="button" class="sm-btn" id="art-comment-btn">留意见</button>` : "") +
          `</div></div>`
        : '<div class="meta">当前设备仅可只读查看。</div>';

      openSheet(`看稿 · ${p.path}`, `
        ${warnBoxes.join("")}
        <div class="meta">相对路径：<strong>${esc(p.path)}</strong> · ${esc(fmtSize(p.size))} · SHA-256 <code>${esc(p.sha256.slice(0, 16))}…</code></div>
        <div class="meta">${esc(p.coverageNote || "")} ${esc(p.recallNotice || "")}</div>
        ${pagerHtml}
        ${bodyHtml}
        <div class="row-gap">${p.canDownload
          ? (NATIVE?.openExternalFile
            ? `<button type="button" class="sm-btn primary" data-download-art="${esc(rid)}:${esc(vid)}:${esc(p.path)}">📂 用 WPS/手机应用打开 (${esc(fmtSize(p.size))})</button>`
            : (NATIVE
              ? `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(vid)}:${esc(p.path)}">下载留存原件 (${esc(fmtSize(p.size))})</button>`
              : `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}" target="_blank" rel="noopener">下载留存原件 (${esc(fmtSize(p.size))})</a>`))
          : ""}</div>
        ${decideHtml}
      `, rid);

      if ($("#pv-prev")) $("#pv-prev").onclick = () => openArtifactPreviewSheet(rid, vid, artId, Math.max(0, p.offset - p.limit), sheet);
      if ($("#pv-next")) $("#pv-next").onclick = () => openArtifactPreviewSheet(rid, vid, artId, p.offset + p.limit, sheet);
      if ($("#pv-end")) $("#pv-end").onclick = () => openArtifactPreviewSheet(rid, vid, artId, Math.max(0, Math.floor((p.totalItems - 1) / p.limit) * p.limit), sheet);
      document.querySelectorAll("#sheet-body [data-pv-sheet]").forEach((b) => {
        b.onclick = () => openArtifactPreviewSheet(rid, vid, artId, 0, Number(b.dataset.pvSheet));
      });

      const runArtDecide = async (kind) => {
        const submit = async (acknowledgment = null) => {
          const payload = {
            operationId: opId(), versionId: vid, decisionKind: kind,
            expectedSha256: p.sha256, text: $("#art-dec-note").value.trim(),
          };
          if (acknowledgment) payload.acknowledgment = acknowledgment;
          await api(`/spaces/${rid}/artifacts/decide`, payload, { roomId: rid });
          showNotice(kind === "approve" ? "已绑定当前所看版本与摘要正式批准" : kind === "return" ? "已提交退回修改意见" : "已记录核稿意见");
          closeSheet(true);
          await refresh();
        };
        try {
          await submit(null);
        } catch (e) {
          if (e.status === 409 && e.data?.working && confirm(`${e.message}\n\n确认仍仅对当前留存版（${vid.slice(0, 10)}）提交？`)) {
            try { await submit(e.data.working); } catch (e2) { showNotice(e2.message); }
          } else {
            showNotice(e.message);
          }
        }
      };
      if ($("#art-approve-btn")) $("#art-approve-btn").onclick = () => runArtDecide("approve");
      if ($("#art-return-btn")) $("#art-return-btn").onclick = () => runArtDecide("return");
      if ($("#art-comment-btn")) $("#art-comment-btn").onclick = () => runArtDecide("comment");
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      if (err.status === 403) { purgeSpaceData(rid, err.message); return; }
      openSheet("成果预览", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openWorkspacePreviewSheet(rid, dirId, relPath, offset = 0, sheet = 0) {
    const myEpoch = st.authEpoch;
    const pageLimit = 100;
    openSheet("工作区只读预览", '<p class="meta">正在由电脑生成工作区文件只读预览…</p>', rid);
    try {
      const q = new URLSearchParams({ dirId, path: relPath, offset: String(offset), limit: String(pageLimit), sheet: String(sheet) });
      const p = await api(`/spaces/${rid}/workspace-file/preview?${q}`, undefined, { roomId: rid, timeoutMs: 40000 });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      let bodyHtml = "";
      let pagerHtml = "";
      if (p.kind === "text") {
        bodyHtml = `<div class="preview-pre">${esc(p.text)}</div>`;
      } else if (p.kind === "docx") {
        bodyHtml = `<div class="preview-pre">${(p.items || []).map((it) => `[${esc(it.loc || "")}] ${esc(it.text || "")}`).join("\n")}</div>`;
      } else if (p.kind === "xlsx") {
        const sh = p.sheet;
        const sheetTabs = (p.sheetNames || []).length > 1
          ? `<div class="row-gap">${p.sheetNames.map((sn, idx) =>
              `<button type="button" class="sm-btn ${idx === p.sheetIndex ? "primary" : ""}" data-pv-sheet="${idx}">${esc(sn)}</button>`
            ).join("")}</div>` : "";
        if (sh) {
          const headCols = (sh.columns || []).map((c) => `<th>${esc(c)}</th>`).join("");
          const bodyRows = (sh.rows || []).map((row, rIdx) =>
            `<tr><th>${sh.rowNumbers?.[rIdx] ?? (rIdx + 1)}</th>${row.map((cell) => `<td>${esc(cell)}</td>`).join("")}</tr>`
          ).join("");
          bodyHtml = `${sheetTabs}<div class="meta">工作表：<strong>${esc(sh.name)}</strong>（共 ${sh.totalRows} 行 × ${sh.totalCols} 列）</div>` +
            `<div style="overflow:auto;max-height:52vh"><table class="preview-table"><thead><tr><th>#</th>${headCols}</tr></thead><tbody>${bodyRows}</tbody></table></div>`;
        } else {
          bodyHtml = `${sheetTabs}<p class="meta">工作表为空或不可读。</p>`;
        }
      } else {
        bodyHtml = `<div class="warn-box">${esc(p.coverageNote)}</div>`;
      }
      if (["text", "docx", "xlsx"].includes(p.kind) && p.totalItems > 0) {
        const rem = Math.max(0, p.totalItems - p.shownEnd);
        pagerHtml = `<div class="pager-bar">` +
          `<span style="flex:1">当前展示第 <strong>${p.shownStart}–${p.shownEnd}</strong> / 共 <strong>${p.totalItems}</strong>${rem > 0 ? `（尚有 ${rem} 处未展示）` : "（已到末尾）"}</span>` +
          (p.offset > 0 ? `<button type="button" class="sm-btn" id="pv-prev">上一页</button>` : "") +
          (p.hasMore ? `<button type="button" class="sm-btn primary" id="pv-next">下一页</button><button type="button" class="sm-btn" id="pv-end">跳到末尾</button>` : "") +
          `</div>`;
      }
      const warnHtml = (p.warnings || []).length
        ? `<div class="warn-box">${p.warnings.map((w) => `<div>• ${esc(w)}</div>`).join("")}</div>` : "";
      const wsOpenBtn = NATIVE?.openExternalFile
        ? `<div class="row-gap"><button type="button" class="sm-btn primary" data-open-ws="${esc(rid)}|${esc(dirId)}|${esc(relPath)}">📂 用 WPS/手机应用打开原件 (${esc(fmtSize(p.size))})</button></div>`
        : "";
      openSheet(`预览 · ${p.path}`, `
        <div class="warn-box">📄 <strong>工作区实时只读预览</strong>：可在线阅读，或点下方按钮直接调起手机 WPS 等应用打开完整排版原件。</div>
        ${wsOpenBtn}
        ${warnHtml}
        <div class="meta">相对路径：<strong>${esc(p.path)}</strong> · ${esc(fmtSize(p.size))} · SHA-256 <code>${esc(p.sha256.slice(0, 16))}…</code></div>
        <div class="meta">${esc(p.coverageNote || "")}</div>
        ${pagerHtml}
        ${bodyHtml}
      `, rid);
      if ($("#pv-prev")) $("#pv-prev").onclick = () => openWorkspacePreviewSheet(rid, dirId, relPath, Math.max(0, p.offset - p.limit), sheet);
      if ($("#pv-next")) $("#pv-next").onclick = () => openWorkspacePreviewSheet(rid, dirId, relPath, p.offset + p.limit, sheet);
      if ($("#pv-end")) $("#pv-end").onclick = () => openWorkspacePreviewSheet(rid, dirId, relPath, Math.max(0, Math.floor((p.totalItems - 1) / p.limit) * p.limit), sheet);
      document.querySelectorAll("#sheet-body [data-pv-sheet]").forEach((b) => {
        b.onclick = () => openWorkspacePreviewSheet(rid, dirId, relPath, 0, Number(b.dataset.pvSheet));
      });
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      if (err.status === 403) { purgeSpaceData(rid, err.message); return; }
      openSheet("工作区预览失败", `<div class="warn-box">${esc(err.message)}</div>`, rid);
    }
  }

  async function openCompareSheet(rid, firstVid, secondVid) {
    const myEpoch = st.authEpoch;
    openSheet("版本差异对比", '<p class="meta">正在对比版本…</p>', rid);
    try {
      const diff = await api(`/spaces/${rid}/artifacts/compare?first=${encodeURIComponent(firstVid)}&second=${encodeURIComponent(secondVid)}`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const changes = (diff.changes || []).slice(0, 150).map((c) =>
        `<div class="card"><div class="meta">${esc(c.location || c.kind || "")}${c.numbers ? " · " + esc(c.numbers) : ""}</div>` +
        (c.before !== null && c.before !== undefined ? `<div class="meta">- ${esc(c.before)}</div>` : "") +
        (c.after !== null && c.after !== undefined ? `<div>+ ${esc(c.after)}</div>` : "") + `</div>`
      ).join("") || '<p class="meta">两个版本提取范围内无差异。</p>';
      openSheet("版本差异对比", `<div class="meta">${esc(diff.coverage || "")}</div><div class="meta">对照 ${esc(firstVid)} → ${esc(secondVid)}</div>${changes}`, rid);
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      openSheet("版本差异对比", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openFinalConfirmSheet(rid, msgId) {
    const myEpoch = st.authEpoch;
    openSheet("终稿确认（绑定任务快照）", '<p class="meta">正在拉取最新受影响任务清单…</p>', rid);
    try {
      const p = await api(`/spaces/${rid}/final-delivery/preview?msgId=${encodeURIComponent(msgId)}`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const caps = new Set((st.rooms.get(rid)?.info?.capabilities) || []);
      const aff = p.affectedTasks || [];
      const listHtml = aff.length
        ? `<div class="warn-box">当前有 ${aff.length} 条未完成任务（快照版本 <code>${esc(p.previewVersion)}</code>）：<ul>` +
          aff.map((t) => `<li>#${t.triggerSeq} ${esc(t.agentName)}（${esc(t.status)}）· ${esc(t.triggerText)}</li>`).join("") + `</ul></div>`
        : '<p class="meta">当前无其他未完成任务。</p>';
      const btns = aff.length
        ? `<button type="button" class="primary sm-btn" id="mob-fd-keep">保留未完任务继续执行（推荐默认）</button>` +
          (caps.has("control")
            ? `<button type="button" class="danger sm-btn" id="mob-fd-cancel">确认收尾并取消上述未开始任务</button>`
            : '<span class="meta">取消他人任务需额外授予「控场」权限</span>')
        : `<button type="button" class="primary sm-btn" id="mob-fd-lock">确认终稿并锁群</button>`;
      openSheet("终稿结构化确认", `
        <div class="card"><strong>#${p.message?.seq || ""} ${esc(p.message?.authorName || "")}</strong><div class="meta">${esc(p.message?.text || "")}</div></div>
        ${listHtml}<div class="row-gap">${btns}</div>
      `, rid);
      const sendPolicy = async (policy) => {
        try {
          const res = await api(`/spaces/${rid}/final-delivery/confirm`, {
            operationId: opId(), msgId, remainingPolicy: policy, expectedPreviewVersion: p.previewVersion,
          }, { roomId: rid });
          showNotice(res.roomLocked ? "已确认终稿并锁群" : "已记录终稿里程碑，保留未完任务继续执行");
          closeSheet(true);
          await refresh();
        } catch (err) {
          showNotice(err.message);
          if (err.code === "stale_final_preview") openFinalConfirmSheet(rid, msgId);
        }
      };
      if ($("#mob-fd-keep")) $("#mob-fd-keep").onclick = () => sendPolicy("keep_running");
      if ($("#mob-fd-cancel")) $("#mob-fd-cancel").onclick = () => sendPolicy("cancel_pending");
      if ($("#mob-fd-lock")) $("#mob-fd-lock").onclick = () => sendPolicy("keep_running");
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      openSheet("终稿确认", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openOperationsSheet(rid) {
    const myEpoch = st.authEpoch;
    openSheet("本设备近期操作回执", '<p class="meta">正在向电脑查询权威回执…</p>', rid);
    try {
      const { operations } = await api(`/spaces/${rid}/operations?limit=20`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const html = (operations || []).length ? operations.map((op) =>
        `<div class="card"><strong>${esc(op.action)}</strong><div class="meta">${esc(fmtDate(op.at))} · ${esc(op.operationId)}</div>` +
        `<div class="meta">${esc(JSON.stringify(op.receipt).slice(0, 180))}</div></div>`
      ).join("") : '<p class="meta">本空间暂无此设备的历史操作回执。</p>';
      openSheet("本设备近期操作回执", html, rid);
    } catch (err) {
      if (err.name === "AbortError" || st.authEpoch !== myEpoch) return;
      openSheet("操作回执", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  // 事件绑定
  $("#pair-form").onsubmit = async (ev) => {
    ev.preventDefault();
    if (!pairCode) return;
    const btn = $("#pair-submit-btn") || $("#pair-form button[type='submit']");
    const prevTxt = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "正在向电脑申请配对…"; }
    try {
      const label = $("#device-label").value.trim() || "我的手机";
      const res = await api("/pair", { code: pairCode, label }, { timeoutMs: 12000 });
      if (res.pairSecret && NATIVE?.savePairSecret) await NATIVE.savePairSecret(res.pairSecret);
      st.pendingPair = Boolean(res.pending);
      if (st.pendingPair) pairCode = null;
      await finishPair();
    } catch (err) {
      if (err.status === 403) {
        pairCode = null;
        signedOut(err.message || "配对二维码已失效，请在电脑端重新生成后扫码。", false);
      } else {
        $("#pair-help").textContent = `申请配对失败：${err.message || "无法连接电脑端，请检查 Tailscale 后重试"}`;
        if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
      }
      showNotice(err.message || "申请配对失败");
      handleError(err);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = prevTxt || "申请配对"; }
    }
  };

  if ($("#pair-check-now")) {
    $("#pair-check-now").onclick = () => finishPair({ manual: true });
  }
  if ($("#pair-cancel")) {
    $("#pair-cancel").onclick = () => {
      pairCode = null;
      signedOut("已取消当前配对，请重新扫描电脑端配对二维码。", true);
    };
  }
  if ($("#pair-retry-btn")) {
    $("#pair-retry-btn").onclick = () => {
      if (st.pendingPair) finishPair({ manual: true });
      else if (pairCode) $("#pair-form").requestSubmit();
      else tryBootSignedIn();
    };
  }
  if ($("#pair-probe-btn")) {
    $("#pair-probe-btn").onclick = () => probeHealth();
  }
  $("#connection").onclick = () => {
    if (st.pendingPair) {
      finishPair({ manual: true });
    } else if (st.device) {
      showNotice("正在重新同步电脑状态…");
      refresh();
      connectSSE();
    } else if (!pairCode && (!NATIVE?.hasSession || NATIVE.hasSession())) {
      tryBootSignedIn();
    } else if (!NATIVE?.hasOrigin || NATIVE.hasOrigin()) {
      probeHealth();
    }
  };

  $("#home-btn").onclick = () => { if (st.device) setNav("spaces"); };
  $("#rail-toggle").onclick = () => {
    document.body.dataset.railCollapsed = String(document.body.dataset.railCollapsed !== "true");
  };
  $("#follow-btn").onclick = async () => {
    st.followDesktop = !st.followDesktop;
    $("#follow-btn").setAttribute("aria-pressed", String(st.followDesktop));
    if (st.followDesktop && st.desktopFocus?.roomId && hasSpace(st.desktopFocus.roomId)) {
      await enterRoom(st.desktopFocus.roomId, false, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
      showNotice("已开启跟随电脑定位（手动切换即解除）");
    }
  };
  $("#continue-btn").onclick = () => {
    if (st.desktopFocus?.roomId && hasSpace(st.desktopFocus.roomId)) {
      enterRoom(st.desktopFocus.roomId, true, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
    }
  };
  $("#refresh-all").onclick = () => refresh();
  $("#logout-btn").onclick = async () => {
    if (!confirm("退出登录并吊销当前手机授权？")) return;
    try { await api("/logout", {}); } catch (_) {}
    signedOut("已退出登录，下次使用请重新扫码配对。", true);
  };
  $("#sheet-close").onclick = () => closeSheet(true);
  $("#btn-older").onclick = () => syncRoom(st.selectedRoom, true);
  $("#btn-ops").onclick = () => st.selectedRoom && openOperationsSheet(st.selectedRoom);
  $("#prefs-toggle").onclick = () => { $("#prefs-panel").hidden = !$("#prefs-panel").hidden; };
  $("#btn-upload").onclick = () => $("#upload-input").click();
  $("#upload-input").onchange = (ev) => {
    const f = ev.target.files?.[0];
    ev.target.value = "";
    if (f) handleFileUpload(f);
  };
  $("#pending-op-check").onclick = () => st.selectedRoom && reconcilePendingOp(st.selectedRoom);
  $("#pending-op-retry").onclick = () => st.selectedRoom && retryPendingMessage(st.selectedRoom);
  $("#pending-op-drop").onclick = () => {
    const r = st.rooms.get(st.selectedRoom);
    if (!r) return;
    r.pendingOp = null;
    saveRoomBackup(st.selectedRoom);
    renderRoom(st.selectedRoom);
    showNotice("已清除待核记录（草稿文字仍保留在输入框中）");
  };
  $("#reply-clear").onclick = () => {
    const r = st.rooms.get(st.selectedRoom);
    if (r) r.replyTo = null;
    $("#reply-preview").hidden = true;
  };
  const entryEl = $("#entry");
  entryEl.addEventListener("compositionstart", () => {
    st.entryComposing = true;
  });
  entryEl.addEventListener("compositionend", () => {
    st.entryComposing = false;
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (r) {
      r.draft = entryEl.value;
      scheduleRoomBackup(rid);
    }
    if (st.deferredRenderRid && st.deferredRenderRid === rid) {
      st.deferredRenderRid = "";
      renderRoom(rid);
    }
  });
  entryEl.addEventListener("blur", () => {
    st.entryComposing = false;
    flushRoomBackup(st.selectedRoom);
    if (st.deferredRenderRid && st.deferredRenderRid === st.selectedRoom) {
      const target = st.deferredRenderRid;
      st.deferredRenderRid = "";
      renderRoom(target);
    }
  });
  entryEl.oninput = (ev) => {
    entryEl.style.height = "auto";
    entryEl.style.height = Math.min(entryEl.scrollHeight, 140) + "px";
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (r) {
      r.draft = entryEl.value;
      if (!st.entryComposing && !ev?.isComposing) {
        scheduleRoomBackup(rid);
      }
    }
    if (!st.entryComposing && !ev?.isComposing) {
      touchActivity();
    }
  };
  $("#mention-select").onchange = (ev) => {
    if (!ev.target.value) return;
    const inp = $("#entry");
    inp.value += (inp.value && !inp.value.endsWith(" ") ? " " : "") + "@" + ev.target.value + " ";
    const r = st.rooms.get(st.selectedRoom);
    if (r) { r.draft = inp.value; saveRoomBackup(st.selectedRoom); }
    ev.target.value = "";
    inp.focus();
  };
  $("#composer").onsubmit = (ev) => { ev.preventDefault(); sendComposerMessage(); };

  const submitNewTask = async (dispatchFlag) => {
    const rid = st.selectedRoom;
    const txt = $("#task-new-text").value.trim();
    if (!rid || !txt) return;
    try {
      await api(`/spaces/${rid}/task`, { operationId: opId(), taskAction: "add", text: txt, dispatch: dispatchFlag }, { roomId: rid });
      $("#task-new-text").value = "";
      showNotice(dispatchFlag ? "已发布并派发动态任务" : "已添加动态任务");
      await syncRoom(rid);
    } catch (err) { showNotice(err.message); }
  };
  $("#task-add-btn").onclick = () => submitNewTask(false);
  $("#task-dispatch-btn").onclick = () => submitNewTask(true);

  $("#btn-control").onclick = async () => {
    const rid = st.selectedRoom;
    const room = st.rooms.get(rid)?.info?.room;
    if (!room) return;
    const act = room.paused ? "resume" : "pause";
    if (!confirm(`${room.paused ? "恢复" : "暂停"}「${room.name}」的派单？`)) return;
    try {
      await api(`/spaces/${rid}/${act}`, { operationId: opId(), controlVersion: room.controlVersion }, { roomId: rid });
      showNotice(act === "pause" ? "空间已暂停" : "空间已恢复");
      await refresh();
    } catch (err) { showNotice(err.message); handleError(err); }
  };

  $("#btn-discussion").onclick = async () => {
    const rid = st.selectedRoom;
    const room = st.rooms.get(rid)?.info?.room;
    if (!room) return;
    const mode = room.discussing ? "exit_and_start" : "reenter";
    try {
      await api(`/spaces/${rid}/discussion`, { operationId: opId(), controlVersion: room.controlVersion, mode }, { roomId: rid });
      showNotice(mode === "exit_and_start" ? "已解除讨论锁定并通知牵头开干" : "已切回讨论阶段");
      await refresh();
    } catch (err) { showNotice(err.message); handleError(err); }
  };

  $("#btn-reopen").onclick = async () => {
    const rid = st.selectedRoom;
    const room = st.rooms.get(rid)?.info?.room;
    if (!room) return;
    try {
      await api(`/spaces/${rid}/reopen`, { operationId: opId(), controlVersion: room.controlVersion }, { roomId: rid });
      showNotice("已开启新一轮协作");
      await refresh();
    } catch (err) { showNotice(err.message); handleError(err); }
  };

  document.querySelectorAll("#bottom-nav [data-nav]").forEach((b) => {
    b.onclick = () => setNav(b.dataset.nav);
  });
  document.querySelectorAll(".insp-tabs [data-insp]").forEach((b) => {
    b.onclick = () => setInspectorTab(b.dataset.insp);
  });

  document.addEventListener("change", async (ev) => {
    const chk = ev.target.closest("[data-toggle-task]");
    if (!chk) return;
    const [rid, tid] = chk.dataset.toggleTask.split(":");
    try {
      await api(`/spaces/${rid}/tasks/${Number(tid)}/toggle`, {}, { roomId: rid });
      await syncRoom(rid);
    } catch (err) {
      chk.checked = !chk.checked;
      showNotice(err.message);
    }
  });

  // ==================== 桌面全功能操控弹窗（成员值守/监控/搜历史/空间设置/新建/总览/思考链） ====================
  async function openMemberSheet(rid, aid) {
    const info = st.rooms.get(rid)?.info;
    const m = (info?.members || []).find((x) => x.id === aid);
    if (!m) return;
    const caps = new Set(info?.capabilities || []);
    const opsBtns = caps.has("ops") && (m.hasBridgeCfg || m.bridgeRunning)
      ? `<div class="row-gap">` +
        (!m.bridgeRunning ? `<button type="button" class="sm-btn primary" id="mem-br-start">▶ 启动值守</button>` : "") +
        (m.bridgeRunning ? `<button type="button" class="sm-btn danger" id="mem-br-stop">⏹ 停止值守</button>` : "") +
        `<button type="button" class="sm-btn" id="mem-br-restart">🔄 重启值守</button>` +
        `</div>`
      : (!m.hasBridgeCfg ? '<div class="meta">该成员未配置 A 模式托管命令（需在电脑端配置一次）。</div>' : "");
    const ctrlBtn = caps.has("control")
      ? `<button type="button" class="sm-btn ${m.muted ? "primary" : "danger"}" id="mem-mute-btn">${m.muted ? "▶ 解除单成员熔断" : "🛡️ 熔断此成员"}</button>`
      : "";
    openSheet(`成员 · ${m.name}`, `
      <div class="card">
        <div class="row-gap" style="justify-content:space-between">
          <strong>${m.isLead ? "★ " : ""}${esc(m.name)}</strong>
          <span class="badge ${m.muted ? "err" : m.online ? "run" : ""}">${esc(m.muted ? "已熔断" : (m.liveness?.label || "离线"))}</span>
        </div>
        <div class="meta">角色：${esc(m.role || "未设置")} · 接入：${esc(MODE_LBL[m.mode] || m.mode)}${m.model ? " · 模型 " + esc(m.model) : ""}</div>
        <div class="meta">托管值守：${m.bridgeRunning ? "运行中" : (m.hasBridgeCfg ? "已停止" : "未配置")}</div>
        ${opsBtns}
        <div class="row-gap">
          ${caps.has("dispatch") ? `<button type="button" class="sm-btn" id="mem-at-btn">@ 点名 ${esc(m.name)}</button>` : ""}
          ${ctrlBtn}
          <button type="button" class="sm-btn" id="mem-log-btn">📜 查看运行日志</button>
        </div>
      </div>
      <div id="mem-log-box" hidden><div class="sub-head">最近运行日志</div><pre id="mem-log-pre" class="thought-pre"></pre></div>
    `, rid);
    const runBr = async (act, label) => {
      try {
        showNotice(`正在${label}…`);
        await api(`/spaces/${rid}/members/bridge`, { action: act, agentId: aid }, { roomId: rid });
        showNotice(`已${label}`);
        await syncRoom(rid);
        openMemberSheet(rid, aid);
      } catch (err) { showNotice(err.message); }
    };
    if ($("#mem-br-start")) $("#mem-br-start").onclick = () => runBr("start", "启动值守");
    if ($("#mem-br-stop")) $("#mem-br-stop").onclick = () => runBr("stop", "停止值守");
    if ($("#mem-br-restart")) $("#mem-br-restart").onclick = () => runBr("restart", "重启值守");
    if ($("#mem-mute-btn")) $("#mem-mute-btn").onclick = async () => {
      try {
        await api(`/spaces/${rid}/members/${encodeURIComponent(aid)}/guard`, { paused: !m.muted }, { roomId: rid });
        showNotice(m.muted ? `已恢复「${m.name}」` : `已熔断「${m.name}」`);
        await syncRoom(rid);
        openMemberSheet(rid, aid);
      } catch (err) { showNotice(err.message); }
    };
    if ($("#mem-at-btn")) $("#mem-at-btn").onclick = () => {
      closeSheet(true);
      const inp = $("#entry");
      inp.value = (inp.value ? inp.value + " " : "") + `@${m.name} `;
      inp.focus();
    };
    if ($("#mem-log-btn")) $("#mem-log-btn").onclick = async () => {
      const box = $("#mem-log-box");
      const pre = $("#mem-log-pre");
      box.hidden = false;
      pre.textContent = "正在拉取电脑端日志…";
      try {
        const res = await api(`/spaces/${rid}/members/${encodeURIComponent(aid)}/log`, undefined, { roomId: rid });
        pre.textContent = res.log || "（暂无日志输出）";
        pre.scrollTop = pre.scrollHeight;
      } catch (err) { pre.textContent = "拉取日志失败：" + err.message; }
    };
  }

  async function openGuardSheet(rid) {
    openSheet("本群 Token 与进程监控", '<p class="meta">正在读取监控数据…</p>', rid);
    try {
      const g = await api(`/spaces/${rid}/guard`, undefined, { roomId: rid });
      const caps = new Set(st.rooms.get(rid)?.info?.capabilities || []);
      const rows = (g.members || []).map((m) =>
        `<div class="card"><div class="row-gap" style="justify-content:space-between">` +
        `<strong>${esc(m.name)}</strong><span class="badge ${m.muted ? "err" : m.bridgeRunning ? "run" : ""}">${m.muted ? "已熔断" : (m.bridgeRunning ? "值守运行中" : "未运行")}</span></div>` +
        `<div class="meta">调用 ${m.calls} 次 · 约 ${m.tokens} tokens${m.lastMs ? ` · 上次耗时 ${(m.lastMs / 1000).toFixed(1)}s` : ""}</div>` +
        `<div class="row-gap"><button type="button" class="sm-btn" data-open-member="${esc(rid)}:${esc(m.id)}">管理值守与日志</button></div></div>`
      ).join("") || '<p class="meta">当前空间暂无成员。</p>';
      openSheet("本群 Token 与进程监控", `
        <div class="card">
          <strong>本群累计：${g.totalCalls} 次调用 · 约 ${g.totalTokens} tokens</strong>
          <div class="meta">省 Token 拦截：${g.blockedCount} 次 · 全局总熔断：${g.globalPaused ? "🔴 已开启" : "正常"}</div>
          ${caps.has("ops") ? `<div class="row-gap"><button type="button" class="sm-btn primary" data-bridge-all="${esc(rid)}:start_all">▶ 全员启动值守</button><button type="button" class="sm-btn danger" data-bridge-all="${esc(rid)}:stop_all">⏹ 全员停止值守</button></div>` : ""}
        </div>
        ${rows}
      `, rid);
    } catch (err) { openSheet("监控读取失败", `<p class="meta">${esc(err.message)}</p>`, rid); }
  }

  function openSearchSheet(rid) {
    openSheet("搜索本群历史消息", `
      <form id="mob-search-form" class="row-gap">
        <input id="mob-search-inp" type="search" required placeholder="输入关键词搜索本群消息…" style="flex:1;min-width:140px">
        <button type="submit" class="sm-btn primary">搜索</button>
      </form>
      <div id="mob-search-out" style="display:grid;gap:8px"><p class="meta">输入关键词后点击搜索。</p></div>
    `, rid);
    $("#mob-search-inp").focus();
    $("#mob-search-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const kw = $("#mob-search-inp").value.trim();
      if (!kw) return;
      $("#mob-search-out").innerHTML = '<p class="meta">正在搜索…</p>';
      try {
        const res = await api(`/spaces/${rid}/search?q=${encodeURIComponent(kw)}`, undefined, { roomId: rid });
        const list = res.results || [];
        $("#mob-search-out").innerHTML = list.length ? list.map((m) =>
          `<div class="card"><div class="row-gap" style="justify-content:space-between"><strong>#${m.seq} ${esc(m.authorName || m.author_name || "")}</strong><span class="meta">${esc(fmtDate(m.ts))}</span></div>` +
          `<div class="meta" style="white-space:pre-wrap;word-break:break-word">${esc((m.text || "").slice(0, 260))}</div></div>`
        ).join("") : '<p class="meta">未找到匹配的历史消息。</p>';
      } catch (err) { $("#mob-search-out").innerHTML = `<p class="meta">搜索失败：${esc(err.message)}</p>`; }
    };
  }

  function openRoomSettingsSheet(rid) {
    const room = st.rooms.get(rid)?.info?.room;
    if (!room) return;
    const modeOpts = ['<option value="">自由协作（默认）</option>'].concat(
      (st.roomModes || []).map((m) => `<option value="${esc(m.id)}" ${room.mode === m.id ? "selected" : ""}>${esc(m.name)}</option>`)
    ).join("");
    openSheet(`空间设置 · ${room.name}`, `
      <form id="mob-room-edit-form" style="display:grid;gap:10px">
        <label style="display:grid;gap:4px;font-size:13px">空间名称<input id="ed-rm-name" required maxlength="80" value="${esc(room.name)}"></label>
        <label style="display:grid;gap:4px;font-size:13px">项目分组<input id="ed-rm-grp" maxlength="40" value="${esc(room.groupName || "")}" placeholder="如：干活、项目"></label>
        <label style="display:grid;gap:4px;font-size:13px">协作模式<select id="ed-rm-mode">${modeOpts}</select></label>
        <label style="display:grid;gap:4px;font-size:13px">主题/说明<textarea id="ed-rm-topic" rows="2" maxlength="300">${esc(room.topic || "")}</textarea></label>
        <label class="row-gap" style="font-size:13px"><input type="checkbox" id="ed-rm-pin" ${room.pinned ? "checked" : ""}> 置顶到空间列表顶部</label>
        <label class="row-gap" style="font-size:13px"><input type="checkbox" id="ed-rm-done" ${room.status === "done" ? "checked" : ""}> 标记本项目已完成</label>
        <div class="row-gap">
          <button type="submit" class="primary sm-btn" style="flex:1">保存空间设置</button>
          <button type="button" id="ed-rm-archive" class="danger sm-btn">归档空间</button>
        </div>
      </form>
    `, rid);
    $("#mob-room-edit-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await api(`/spaces/${rid}/room-meta`, {
          name: $("#ed-rm-name").value.trim(),
          groupName: $("#ed-rm-grp").value.trim(),
          mode: $("#ed-rm-mode").value,
          topic: $("#ed-rm-topic").value.trim(),
          pinned: $("#ed-rm-pin").checked,
          status: $("#ed-rm-done").checked ? "done" : "",
        }, { roomId: rid });
        showNotice("空间设置已同步到电脑端");
        closeSheet(true);
        await refresh();
      } catch (err) { showNotice(err.message); }
    };
    $("#ed-rm-archive").onclick = async () => {
      if (!confirm(`确认归档「${room.name}」？归档后将停止该空间值守并从活跃列表隐藏。`)) return;
      try {
        await api(`/spaces/${rid}/room-meta`, { archived: true }, { roomId: rid });
        showNotice("空间已归档");
        closeSheet(true);
        st.selectedRoom = "";
        $("#room-stage").hidden = true;
        $("#empty-stage").hidden = false;
        setNav("spaces", false);
        await loadOverview();
      } catch (err) { showNotice(err.message); }
    };
  }

  function openNewSpaceSheet() {
    const modeOpts = ['<option value="">自由协作（默认）</option>'].concat(
      (st.roomModes || []).map((m) => `<option value="${esc(m.id)}">${esc(m.name)}</option>`)
    ).join("");
    openSheet("新建协作空间", `
      <form id="mob-new-room-form" style="display:grid;gap:10px">
        <label style="display:grid;gap:4px;font-size:13px">空间名称<input id="new-rm-name" required maxlength="80" placeholder="例如：新项目评审"></label>
        <label style="display:grid;gap:4px;font-size:13px">项目分组<input id="new-rm-grp" maxlength="40" placeholder="例如：干活"></label>
        <label style="display:grid;gap:4px;font-size:13px">协作模式<select id="new-rm-mode">${modeOpts}</select></label>
        <label style="display:grid;gap:4px;font-size:13px">主题说明（可选）<textarea id="new-rm-topic" rows="2" maxlength="300" placeholder="简述本空间目标或背景…"></textarea></label>
        <button type="submit" class="primary">创建并进入空间</button>
      </form>
    `);
    $("#new-rm-name").focus();
    $("#mob-new-room-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        const res = await api("/spaces/create", {
          name: $("#new-rm-name").value.trim(),
          groupName: $("#new-rm-grp").value.trim(),
          mode: $("#new-rm-mode").value,
          topic: $("#new-rm-topic").value.trim(),
        });
        closeSheet(true);
        showNotice(`已创建空间「${res.room.name}」`);
        await loadOverview();
        if (res.room?.id) await enterRoom(res.room.id, true, "chat");
      } catch (err) { showNotice(err.message); }
    };
  }

  async function openWorkboardSheet() {
    openSheet("跨空间任务与消耗总览", '<p class="meta">正在加载跨空间总览…</p>');
    try {
      const wb = await api("/workboard");
      const activeJobs = (wb.items || []).slice(0, 25).map((j) =>
        `<div class="card"><div class="row-gap" style="justify-content:space-between"><strong>${esc(j.roomName)} · ${esc(j.agentName)}</strong><span class="badge ${j.status === "completed" ? "" : "run"}">${esc(j.label || j.status)}</span></div>` +
        `<div class="meta">#${j.triggerSeq} · ${esc(j.step || j.reason || fmtDate(j.updatedAt))}</div>` +
        `<div class="row-gap"><button type="button" class="sm-btn" data-open-job="${esc(j.roomId)}:${esc(j.jobId)}">查看回执</button></div></div>`
      ).join("") || '<p class="meta">暂无近期任务记录。</p>';
      const roomStats = (wb.rooms || []).map((r) =>
        `<div class="card"><div class="row-gap" style="justify-content:space-between"><strong>${esc(r.name)}</strong><span class="meta">${r.calls}次 · ${r.tokens} tok</span></div>` +
        `<div class="row-gap"><button type="button" class="sm-btn" data-space="${esc(r.id)}">进入空间</button></div></div>`
      ).join("");
      openSheet("跨空间任务与消耗总览", `
        <div class="meta">全局状态：${wb.globalPaused ? "🔴 已开启总熔断" : "🟢 正常运行"} · 授权空间 ${(wb.rooms || []).length} 个</div>
        <div class="sub-head">近期跨空间派单</div>${activeJobs}
        <div class="sub-head">各空间消耗统计</div>${roomStats}
      `);
    } catch (err) { openSheet("总览加载失败", `<p class="meta">${esc(err.message)}</p>`); }
  }

  async function openThoughtSheet(rid, mid) {
    openSheet("成员思考过程", '<p class="meta">正在加载思考链…</p>', rid);
    try {
      const res = await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/thought`, undefined, { roomId: rid });
      openSheet(`思考过程 · #${res.seq} ${res.authorName}`, `<pre class="thought-pre">${esc(res.thought || "（无思考过程内容）")}</pre>`, rid);
    } catch (err) { openSheet("思考过程", `<p class="meta">${esc(err.message)}</p>`, rid); }
  }

  if ($("#space-filter")) {
    $("#space-filter").oninput = (ev) => { st.spaceQuery = ev.target.value || ""; renderSpaces(); };
  }
  // ==================== 微信风格：聊天信息抽屉（⋯）与电脑连接状态详情 ====================
  function openRoomMoreSheet(rid) {
    const info = st.rooms.get(rid)?.info;
    if (!info) return;
    const room = info.room;
    const caps = new Set(info.capabilities || []);
    const mems = info.members || [];
    const hasOps = caps.has("ops") && mems.some((m) => m.hasBridgeCfg || m.bridgeRunning);
    const gs = info.guardSummary || {};
    const tiles = [];
    tiles.push(`<button type="button" class="sheet-tile" id="rm-act-guard">⚡ 监控与Token (${gs.calls || 0}次)</button>`);
    tiles.push(`<button type="button" class="sheet-tile" id="rm-act-search">🔍 搜索聊天记录</button>`);
    if (hasOps) {
      tiles.push(`<button type="button" class="sheet-tile" data-bridge-all="${esc(rid)}:start_all">▶ 全员启动值守</button>`);
      tiles.push(`<button type="button" class="sheet-tile" data-bridge-all="${esc(rid)}:stop_all">⏹ 全员停止值守</button>`);
    }
    if (caps.has("control")) {
      tiles.push(`<button type="button" class="sheet-tile" id="rm-act-ctrl">${room.paused ? "▶ 恢复本空间" : "⏸ 暂停本空间"}</button>`);
      if (!room.locked && room.status !== "ended") {
        tiles.push(`<button type="button" class="sheet-tile" id="rm-act-disc">${room.discussing ? "🚀 结束讨论开干" : "💬 切回讨论阶段"}</button>`);
      } else {
        tiles.push(`<button type="button" class="sheet-tile" id="rm-act-reopen">🔄 开启新一轮</button>`);
      }
      tiles.push(`<button type="button" class="sheet-tile" id="rm-act-edit">⚙ 空间设置/归档</button>`);
    }
    if (caps.has("download")) {
      tiles.push(`<button type="button" class="sheet-tile" id="rm-act-export">📤 导出 Markdown</button>`);
    }
    tiles.push(`<button type="button" class="sheet-tile" id="rm-act-ops">📋 查看操作回执</button>`);
    tiles.push(`<button type="button" class="sheet-tile" id="rm-act-todo">⚡ 查看空间待办</button>`);
    tiles.push(`<button type="button" class="sheet-tile" id="rm-act-arts">📦 查看全部成果</button>`);

    const memCards = mems.length
      ? `<div class="section-hd">空间成员（点击单独启停或查看日志）</div><div class="row-gap">` +
        mems.map((m) => {
          const stKey = m.muted ? "muted" : (m.liveness?.state || (m.online ? "online" : "offline"));
          return `<button type="button" class="mem-chip" data-open-member="${esc(rid)}:${esc(m.id)}" data-state="${esc(stKey)}" data-muted="${String(Boolean(m.muted))}">` +
            `<i aria-hidden="true"></i><span>${m.isLead ? "★" : ""}${esc(m.name)}</span>` +
            `<span class="meta">${esc(m.muted ? "已熔断" : (m.liveness?.label || "离线"))}</span></button>`;
        }).join("") + `</div>`
      : "";

    openSheet(`聊天信息 · ${room.name}`, `
      <div class="card">
        <strong>${room.pinned ? "📌 " : ""}${esc(room.name)}</strong>
        <div class="meta">第 ${room.round} 轮 · ${room.discussing ? "讨论中" : "自由执行"}${room.modeName ? " · " + esc(room.modeName) : ""}${room.paused ? " · 已暂停" : ""}</div>
        ${room.topic ? `<div class="meta">主题：${esc(room.topic)}</div>` : ""}
      </div>
      ${memCards}
      <div class="section-hd">控场与工具</div>
      <div class="sheet-grid">${tiles.join("")}</div>
    `, rid);

    const bind = (id, fn) => { const b = $("#" + id); if (b) b.onclick = fn; };
    bind("rm-act-guard", () => openGuardSheet(rid));
    bind("rm-act-search", () => openSearchSheet(rid));
    bind("rm-act-ctrl", () => { closeSheet(true); $("#btn-control").click(); });
    bind("rm-act-disc", () => { closeSheet(true); $("#btn-discussion").click(); });
    bind("rm-act-reopen", () => { closeSheet(true); $("#btn-reopen").click(); });
    bind("rm-act-edit", () => openRoomSettingsSheet(rid));
    bind("rm-act-export", () => { closeSheet(true); $("#btn-export").click(); });
    bind("rm-act-ops", () => openOperationsSheet(rid));
    bind("rm-act-todo", () => { closeSheet(true); setNav("todo"); });
    bind("rm-act-arts", () => { closeSheet(true); setNav("artifacts"); });
  }

  function openPcStatusSheet() {
    const online = $("#connection")?.dataset?.online === "true";
    const host = st.device?.hostName || "本机电脑";
    const devLbl = st.device?.label || "我的手机";
    const remSec = st.expiresAt > Date.now() ? (st.expiresAt - Date.now()) / 1000 : 0;
    const remTxt = remSec > 0 ? fmtRemain(remSec) : "有效";
    const ka = st.keepAlive;
    const kaTxt = ka?.enabled
      ? (ka.permanent ? "已开启 · 一直保持（允许息屏）" : `已开启 · 剩余 ${fmtRemain(ka.remainingSec)}`)
      : "未开启（电脑空闲时可能休眠）";
    openSheet("电脑端连接与授权", `
      <div class="card">
        <div class="row-gap" style="justify-content:space-between">
          <strong>💻 ${esc(host)}</strong>
          <span class="badge ${online ? "run" : "warn"}">${online ? "在线" : "离线"}</span>
        </div>
        <div class="meta">当前设备：${esc(devLbl)}</div>
        <div class="meta">本次授权剩余：<strong>${esc(remTxt)}</strong></div>
        <div class="meta">电脑外出防休眠：${esc(kaTxt)}</div>
      </div>
      <div class="sheet-grid">
        <button type="button" class="sheet-tile" id="pc-sh-probe">🩺 测通电脑延迟</button>
        <button type="button" class="sheet-tile" id="pc-sh-sync">🔄 立即同步数据</button>
        <button type="button" class="sheet-tile" id="pc-sh-follow">${st.followDesktop ? "✓ 已开启跟随电脑" : "🎯 跟随电脑空间"}</button>
        <button type="button" class="sheet-tile" id="pc-sh-me">👤 前往「我」设置</button>
      </div>
    `);
    if ($("#pc-sh-probe")) $("#pc-sh-probe").onclick = () => { closeSheet(true); probeHealth(); };
    if ($("#pc-sh-sync")) $("#pc-sh-sync").onclick = () => { closeSheet(true); refresh(); connectSSE(); showNotice("正在重新同步…"); };
    if ($("#pc-sh-follow")) $("#pc-sh-follow").onclick = () => { closeSheet(true); $("#follow-btn").click(); };
    if ($("#pc-sh-me")) $("#pc-sh-me").onclick = () => { closeSheet(true); setNav("me"); };
  }

  const closePlusMenu = () => {
    const m = $("#top-plus-menu");
    const b = $("#top-plus-btn");
    if (m) m.hidden = true;
    if (b) b.setAttribute("aria-expanded", "false");
  };
  if ($("#top-plus-btn")) {
    $("#top-plus-btn").onclick = (ev) => {
      ev.stopPropagation();
      const m = $("#top-plus-menu");
      if (!m) return;
      const next = m.hidden;
      m.hidden = !next;
      $("#top-plus-btn").setAttribute("aria-expanded", String(next));
    };
    document.addEventListener("click", (ev) => {
      if (!$("#top-plus-wrap")?.contains(ev.target)) closePlusMenu();
    });
  }
  if ($("#plus-refresh-btn")) $("#plus-refresh-btn").onclick = () => { closePlusMenu(); refresh(); showNotice("正在刷新同步…"); };
  if ($("#chat-back-btn")) $("#chat-back-btn").onclick = () => setNav("spaces");
  if ($("#btn-room-more")) $("#btn-room-more").onclick = () => st.selectedRoom && openRoomMoreSheet(st.selectedRoom);
  if ($("#pc-banner-main")) $("#pc-banner-main").onclick = () => openPcStatusSheet();
  if ($("#offline-banner")) $("#offline-banner").onclick = () => { probeHealth(); refresh(); connectSSE(); };
  if ($("#btn-at-toggle")) {
    $("#btn-at-toggle").onclick = () => {
      const bar = $("#quick-at-bar");
      if (bar && bar.children.length) {
        bar.hidden = !bar.hidden;
      } else {
        const inp = $("#entry");
        if (inp) { inp.value += "@"; inp.focus(); }
      }
    };
  }
  if ($("#composer-more-btn")) {
    $("#composer-more-btn").onclick = () => {
      const dr = $("#composer-drawer");
      if (!dr) return;
      const next = dr.hidden;
      dr.hidden = !next;
      $("#composer-more-btn").setAttribute("aria-expanded", String(next));
    };
  }
  if ($("#me-conn-row")) $("#me-conn-row").onclick = () => { probeHealth(); refresh(); connectSSE(); };
  if ($("#me-follow-row")) $("#me-follow-row").onclick = () => $("#follow-btn").click();
  if ($("#me-workboard-row")) $("#me-workboard-row").onclick = () => openWorkboardSheet();
  if ($("#me-fuse-row")) $("#me-fuse-row").onclick = () => $("#btn-global-fuse").click();

  if ($("#btn-new-space")) $("#btn-new-space").onclick = () => { closePlusMenu(); openNewSpaceSheet(); };
  if ($("#btn-workboard")) $("#btn-workboard").onclick = () => { closePlusMenu(); openWorkboardSheet(); };
  if ($("#btn-global-fuse")) {
    $("#btn-global-fuse").onclick = async () => {
      closePlusMenu();
      const next = !st.globalPaused;
      if (!confirm(next ? "确认开启「全局总熔断」？将立即冻结所有空间的全部 Agent 并停止托管进程！" : "确认解除全局总熔断，恢复 Agent 响应？")) return;
      try {
        const res = await api("/global-pause", { paused: next });
        st.globalPaused = Boolean(res.globalPaused);
        showNotice(st.globalPaused ? "🛑 已开启全局总熔断" : "▶ 已解除全局总熔断");
        await refresh();
      } catch (err) { showNotice(err.message); }
    };
  }
  if ($("#btn-guard")) $("#btn-guard").onclick = () => { if (st.selectedRoom) openGuardSheet(st.selectedRoom); };
  if ($("#btn-search")) $("#btn-search").onclick = () => { if (st.selectedRoom) openSearchSheet(st.selectedRoom); };
  if ($("#btn-room-edit")) $("#btn-room-edit").onclick = () => { if (st.selectedRoom) openRoomSettingsSheet(st.selectedRoom); };
  if ($("#btn-export")) {
    $("#btn-export").onclick = async () => {
      const rid = st.selectedRoom;
      if (!rid) return;
      const roomName = st.rooms.get(rid)?.info?.room?.name || rid;
      const fname = `${roomName.replace(/[\\/:*?"<>|]+/g, "_")}.md`;
      try {
        if (NATIVE?.openExternalFile) {
          showNotice("正在导出 Markdown 并调起手机应用打开…");
          await NATIVE.openExternalFile(`/spaces/${encodeURIComponent(rid)}/export`, fname);
        } else {
          window.open(`${apiBase()}/spaces/${encodeURIComponent(rid)}/export`, "_blank", "noopener");
        }
      } catch (err) { showNotice(err?.message || "导出失败"); }
    };
  }

  // 委托点击
  document.addEventListener("click", async (ev) => {
    if (ev.isTrusted) touchActivity();
    const el = ev.target.closest("[data-space],[data-open-job],[data-open-member],[data-bridge-all],[data-jump-msg],[data-quick-at],[data-show-thought],[data-pin-msg],[data-recall-msg],[data-delete-task],[data-register-ws],[data-preview-art],[data-preview-ws],[data-open-ws],[data-download-art],[data-compare-pick],[data-reply],[data-supplement],[data-final-preview],[data-decide],[data-resolve]");
    if (!el) return;
    if (el.dataset.space) { closeSheet(true); return enterRoom(el.dataset.space, true, "chat"); }
    if (el.dataset.openMember) {
      const [rid, aid] = el.dataset.openMember.split(":");
      return openMemberSheet(rid, aid);
    }
    if (el.dataset.bridgeAll) {
      const [rid, act] = el.dataset.bridgeAll.split(":");
      if (act === "stop_all" && !confirm("确认停止本空间所有托管成员的后台值守进程？")) return;
      try {
        showNotice(act === "start_all" ? "正在启动全员值守…" : "正在停止全员值守…");
        const res = await api(`/spaces/${rid}/members/bridge`, { action: act }, { roomId: rid });
        showNotice(act === "start_all"
          ? ((res.started || []).length ? `已启动：${res.started.join("、")}` : "所有已配置成员均已在运行")
          : `已停止 ${res.stopped || 0} 个托管进程`);
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.jumpMsg) {
      const node = document.getElementById("m-" + el.dataset.jumpMsg);
      if (node) node.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    if (el.dataset.quickAt) {
      const inp = $("#entry");
      inp.value = (inp.value ? inp.value + " " : "") + `@${el.dataset.quickAt} `;
      if ($("#quick-at-bar")) $("#quick-at-bar").hidden = true;
      inp.focus();
      return;
    }
    if (el.dataset.showThought) {
      const [rid, mid] = el.dataset.showThought.split(":");
      return openThoughtSheet(rid, mid);
    }
    if (el.dataset.pinMsg) {
      const [rid, mid] = el.dataset.pinMsg.split(":");
      try {
        const res = await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/pin`, {}, { roomId: rid });
        showNotice(res.pinned ? "已置顶消息" : "已取消置顶");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.recallMsg) {
      const [rid, mid] = el.dataset.recallMsg.split(":");
      if (!confirm("确认撤回此消息？")) return;
      try {
        await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/recall`, {}, { roomId: rid });
        showNotice("消息已撤回");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.deleteTask) {
      const [rid, tid] = el.dataset.deleteTask.split(":");
      if (!confirm("确认删除此动态任务？")) return;
      try {
        await api(`/spaces/${rid}/tasks/${Number(tid)}/delete`, {}, { roomId: rid });
        showNotice("已删除动态任务");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.registerWs) {
      const parts = el.dataset.registerWs.split("|");
      const [rid, dirId, jobId, messageId] = parts;
      const relPath = parts.slice(4).join("|");
      try {
        showNotice("正在将工作区原件登记为正式留存版本…");
        await api(`/spaces/${rid}/artifacts/register`, { dirId, path: relPath, jobId, messageId }, { roomId: rid });
        showNotice("✅ 已登记为正式成果版本，现在可直接看稿核审与对比版本！");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.openWs) {
      const parts = el.dataset.openWs.split("|");
      const [rid, did] = parts;
      const rel = parts.slice(2).join("|");
      const caps = new Set((st.rooms.get(rid)?.info?.capabilities) || []);
      if (!caps.has("download")) {
        showNotice("请先在电脑端「远程手机控制 → 修改权限」中勾选「允许手机用 WPS/外部应用打开原件」后再试");
        return;
      }
      try {
        showNotice("正在经私网下载原件并调起 WPS/外部应用…");
        const q = new URLSearchParams({ dirId: did, path: rel }).toString();
        await NATIVE.openExternalFile(`/spaces/${encodeURIComponent(rid)}/workspace-file/download?${q}`, rel);
      } catch (err) {
        showNotice(err?.message || "打开文件失败，请重试");
      }
      return;
    }
    if (el.dataset.downloadArt) {
      const [rid, vid, fname] = el.dataset.downloadArt.split(":");
      const caps = new Set((st.rooms.get(rid)?.info?.capabilities) || []);
      if (!caps.has("download")) {
        showNotice("请先在电脑端「远程手机控制 → 修改权限」中勾选「允许手机用 WPS/外部应用打开原件」后再试");
        return;
      }
      try {
        if (NATIVE?.openExternalFile) {
          showNotice("正在经私网下载原件并调起 WPS/外部应用…");
          await NATIVE.openExternalFile(`/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}`, fname || "artifact");
          return;
        }
        showNotice("正在安全下载原件…");
        const blobUrl = await fetchAuthedBlobUrl(`/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}`, rid);
        const a = document.createElement("a");
        a.href = blobUrl;
        a.download = (fname || "artifact").replace(/.*\//, "");
        document.body.appendChild(a);
        a.click();
        a.remove();
      } catch (err) { showNotice(err?.message || "下载或打开文件失败"); }
      return;
    }
    if (el.dataset.openJob) {
      const [rid, jid] = el.dataset.openJob.split(":");
      if (rid !== st.selectedRoom) await enterRoom(rid, true, st.layout === "triple" ? "chat" : "todo");
      return openJobSheet(rid, jid);
    }
    if (el.dataset.previewArt) {
      const [rid, vid, aid] = el.dataset.previewArt.split(":");
      return openArtifactPreviewSheet(rid, vid, aid, 0, 0);
    }
    if (el.dataset.previewWs) {
      const parts = el.dataset.previewWs.split("|");
      return openWorkspacePreviewSheet(parts[0], parts[1], parts.slice(2).join("|"), 0, 0);
    }
    if (el.dataset.comparePick) {
      const [rid, aid] = el.dataset.comparePick.split(":");
      const card = el.closest(".card");
      const v1 = card?.querySelector(".cmp-sel-a")?.value;
      const v2 = card?.querySelector(".cmp-sel-b")?.value;
      if (!v1 || !v2 || v1 === v2) return showNotice("请选择两个不同的版本进行对比");
      return openCompareSheet(rid, v1, v2);
    }
    if (el.dataset.reply) {
      const [mid, seq] = el.dataset.reply.split(":");
      const r = st.rooms.get(st.selectedRoom);
      if (r) {
        r.replyTo = { id: mid, seq };
        $("#reply-preview-text").textContent = `↩ 回复 #${seq}`;
        $("#reply-preview").hidden = false;
        $("#entry").focus();
      }
      return;
    }
    if (el.dataset.supplement) {
      const [mid, aid] = el.dataset.supplement.split(":");
      try {
        const res = await api(`/spaces/${st.selectedRoom}/supplement`, {
          operationId: opId(), msgId: mid, agentIds: [aid],
        }, { roomId: st.selectedRoom });
        showNotice(res.created?.length ? "已补派缺项" : "该成员已有有效任务，未重复派单");
        await refresh();
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.finalPreview) {
      return openFinalConfirmSheet(st.selectedRoom, el.dataset.finalPreview);
    }
    if (el.dataset.decide) {
      const [rid, jid, did, choice] = el.dataset.decide.split("|");
      try {
        await api(`/spaces/${rid}/decisions/${encodeURIComponent(did)}`, {
          operationId: opId(), jobId: jid, choice,
        }, { roomId: rid });
        showNotice("已记录拍板决定");
        closeSheet(true);
        await refresh();
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.resolve) {
      const [rid, jid, aid, mver, act] = el.dataset.resolve.split("|");
      if (act === "redispatch" && !confirm("请确认原任务确实未送达，重新派发可能造成重复执行，继续？")) return;
      try {
        await api(`/spaces/${rid}/jobs/${encodeURIComponent(jid)}/resolve`, {
          operationId: opId(), attemptId: aid, memberConfigVer: Number(mver), action: act,
        }, { roomId: rid });
        showNotice("已更新任务核实结果");
        closeSheet(true);
        await refresh();
      } catch (err) { showNotice(err.message); }
    }
  });

  // Android 返回手势栈 + 软键盘 visualViewport + 前后台恢复
  window.addEventListener("popstate", () => {
    if ($("#sheet").open) { closeSheet(true); return; }
    if (st.layout === "single" && st.nav !== "spaces") setNav("spaces", false);
  });
  window.addEventListener("resize", scheduleSyncLayout);
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", scheduleSyncLayout);
  }
  function onResumeVisible() {
    if (document.hidden) return;
    if (st.pendingPair) {
      finishPair();
    } else if (st.device) {
      refresh();
      connectSSE();
    }
  }
  document.addEventListener("visibilitychange", onResumeVisible);
  window.addEventListener("pageshow", onResumeVisible);
  window.addEventListener("online", onResumeVisible);

  // 启动（审计 §三.3：严禁在核实会话前提前清 sessionStorage/localStorage！）
  syncLayout();
  (async () => {
    if (NATIVE?.ready) {
      try {
        await NATIVE.ready;
      } catch (err) {
        signedOut(err.message || "设备无法读取配对记录，请重新扫码。", false);
        return;
      }
      // 若 native-bridge 从 pairUrl 深度链接写入了 #pair=...，在此补读
      if (!pairCode) {
        pairCode = new URLSearchParams(location.hash.slice(1)).get("pair");
        if (pairCode) history.replaceState(null, "", location.pathname);
      }
    }
    if (pairCode) {
      signedOut("已识别配对二维码，请确认设备名称后点击「申请配对」。", false);
    } else if (NATIVE?.hasOrigin && !NATIVE.hasOrigin()) {
      signedOut("请点击上方「📷 扫码配对」扫描电脑二维码，或粘贴包含 #pair= 的完整配对链接。", false);
    } else if (NATIVE?.hasSession && !NATIVE.hasSession()) {
      signedOut("已记录电脑入口，请扫描电脑端新生成的配对二维码完成配对。", false);
    } else if (NATIVE?.hasPairSecret?.() && !NATIVE?.hasToken?.()) {
      st.pendingPair = true;
      await finishPair({ fromBoot: true });
    } else {
      await tryBootSignedIn();
    }
  })();
  // 前台 1 秒实时计时与活跃任务增量刷新（切到后台时完全休眠，保持原省电规律）
  function tickForegroundLive() {
    if (document.hidden || !st.device) return;
    const now = Date.now();
    const nowServerMs = now + (st.serverSkewMs || 0);
    const lpEls = document.querySelectorAll("#live-progress .lp-sec");
    if (lpEls.length) {
      for (const el of lpEls) {
        const startMs = Number(el.dataset.lpStart || 0);
        let sec;
        if (startMs > 0) {
          sec = Math.max(0, Math.floor((nowServerMs - startMs) / 1000));
        } else {
          const base = Number(el.dataset.lpBase || 0);
          const at = Number(el.dataset.lpAt || now);
          sec = Math.max(0, base + Math.floor((now - at) / 1000));
        }
        const txt = fmtElapsed(sec);
        if (el.textContent !== txt) el.textContent = txt;
      }
    }
    const rid = st.selectedRoom;
    if (rid && !st.roomLoading) {
      const r = st.rooms.get(rid);
      const info = r?.info;
      const hasActive = Boolean(
        (info?.liveProgress && info.liveProgress.length) ||
        (info?.jobs && info.jobs.some((j) => j.status === "active" || j.status === "pending"))
      );
      if (hasActive && !r.syncing && (now - (r.lastSyncLocal || 0)) >= 2000) {
        syncRoom(rid);
      }
    }
  }
  setInterval(tickForegroundLive, 1000);
  setInterval(() => {
    if (st.pendingPair && !document.hidden && !st.finishingPair) {
      finishPair();
      return;
    }
    if (st.device && st.expiresAt && Date.now() >= st.expiresAt) {
      signedOut("手机会话已到期，请在电脑端重新配对。", true);
      return;
    }
    if (st.device && (!st.sse || st.sse.readyState !== 1) && !st.sseAbort) refresh();
  }, 5000);
})();

"use strict";

(() => {
  const NATIVE = window.AgentChatNative || null;
  const apiBase = () => (NATIVE?.getApiBase ? NATIVE.getApiBase() : "/api/mobile/v1");
  const currentOrigin = () => (NATIVE?.getOrigin ? (NATIVE.getOrigin() || "") : location.origin);
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtTime = (ms) => ms ? new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" }).format(new Date(ms)) : "";
  const fmtTimeSec = (ms) => ms ? new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(new Date(ms)) : "";
  const fmtDate = (ms) => {
    if (!ms) return "";
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  };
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
  const formatConfirmCode = (raw) => String(raw ?? "").trim();
  const MODE_LBL = { headless_cli: "A·托管", window_push: "B·桌面", long_poll: "C·长轮询" };
  const EMPTY_PREFS = () => ({ model: "", effort: "", context: "", historyMode: "", output: "", selectedSeqs: "" });
  const normalizePrefs = (p) => {
    const d = EMPTY_PREFS();
    if (!p || typeof p !== "object") return d;
    d.model = String(p.model || "").trim();
    d.effort = String(p.effort || "").trim();
    d.context = p.context ? String(p.context) : "";
    d.historyMode = String(p.historyMode || "").trim();
    d.output = String(p.output || "").trim();
    d.selectedSeqs = String(p.selectedSeqs || "").trim();
    return d;
  };
  const hasNonDefaultPrefs = (p) => Boolean(p && (p.model || p.effort || p.context || p.historyMode || p.output || p.selectedSeqs));
  const EFFORT_LBL = { low: "低", medium: "中", high: "高", xhigh: "极高", max: "最高" };
  const HIST_LBL = { auto: "按预算自动", focus: "精简旧回复", stage: "本阶段", recent: "最近窗口", all: "全部历史", selected: "指定消息" };
  const OUT_LBL = { short: "群内简答", summary: "摘要附全文" };

  let pairCode = new URLSearchParams(location.hash.slice(1)).get("pair");
  if (pairCode) history.replaceState(null, "", location.pathname);

  const st = {
    device: null,
    pendingPair: false,
    expiresAt: 0,
    keepAlive: null,
    lastSyncAt: 0,
    lastProbeMs: null,
    lastActivityAt: 0,
    epoch: "",
    catalogVersion: -1,
    sessionEpoch: 1,
    authEpoch: 1,
    opAttemptSeq: 0,
    inFlightSubmitOps: new Map(), // "${deviceId}|${rid}|${opId}" -> count
    sheetRoomId: "",
    sheetAbortCtrl: null,
    previewReqGen: 0,
    spaces: [],
    inbox: [],
    globalPaused: false,
    canGlobalPause: false,
    canCreateSpace: false,
    roomModes: [],
    spaceQuery: "",
    spaceGroupFilter: "",
    desktopFocus: null,
    followDesktop: false,
    deferredFocus: null,
    selectedRoom: "",
    todoRoomId: "",
    todoSeg: "inbox",     // inbox | running | tasks
    artScope: "all",      // all | room
    artTypeFilter: "all", // all | retained | workspace | delivery
    artQuery: "",
    artReturnToChat: false,
    artCache: new Map(),  // rid -> { status, error, catalog, fetchedAt, stale }
    artRoomSeq: new Map(), // rid -> monotonic per-room request seq
    artInFlight: new Map(), // rid -> { seq, ctrl }
    outputScan: null,
    outputOnly: false,
    artQueue: [],         // ordered unique roomIds pending fetch
    spaceActivitySig: new Map(), // rid -> revision; fall back to stateVersion on older desktops
    seenArtVersions: new Set(),
    artSeeded: false,
    hasUnseenArt: false,
    roomSwitchGen: 0,
    roomLoading: false,
    roomError: "",
    nav: "spaces",        // spaces | chat | todo | artifacts | me
    returnNav: "spaces",
    inspTab: "todo",
    layout: "single",
    rooms: new Map(),
    roomAborts: new Map(),
    expandedTaskCards: new Set(),
    blobUrls: [],
    uploadPickSeq: 0,
    latestPickId: 0,
    pickLocks: new Map(), // pickId -> { pickId, authEpoch, origin, deviceId, roomId, roomSwitchGen, active, invalidated, el }
    activeUploadCount: 0,
    resolvingJobBusy: false,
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
    lastTypingAt: 0,
    deferredRenderRid: "",
    backupTimer: 0,
    backupPendingRid: "",
    lastVvh: 0,
    lastLayout: "",
    lastNav: "",
    layoutRaf: 0,
    listScrollTop: 0,
    artScrollTop: 0,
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
    }, 500);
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

  function normalizePendingUploads(bk) {
    const out = [];
    const seen = new Set();
    const pushOne = (item) => {
      if (!item || typeof item !== "object") return;
      const uid = String(item.uploadId || "").trim();
      const fname = String(item.filename || item.relPath || "").trim();
      if (!uid && !fname) return;
      const key = uid || `name:${fname}`;
      if (seen.has(key)) return;
      seen.add(key);
      out.push({
        uploadId: uid,
        filename: fname || "文件",
        relPath: String(item.relPath || "").trim(),
        size: Number(item.size || 0),
        status: String(item.status || "unconfirmed"),
        at: Number(item.at || Date.now()),
      });
    };
    if (Array.isArray(bk?.pendingUploads)) {
      for (const u of bk.pendingUploads) pushOne(u);
    }
    if (bk?.pendingUpload) pushOne(bk.pendingUpload);
    return out;
  }

  function saveRoomBackup(rid) {
    try {
      const r = st.rooms.get(rid);
      if (!r || !st.device?.id) return false;
      // 落盘的 pendingOp 永远只存「未核实 (unconfirmed)」态，绝不把易过期的 missing 持久化跨会话！
      const persistedOp = r.pendingOp ? {
        body: r.pendingOp.body,
        createdAt: r.pendingOp.createdAt,
        submittedDraftRev: r.pendingOp.submittedDraftRev,
        submittedText: r.pendingOp.submittedText,
        submittedReplyToId: r.pendingOp.submittedReplyToId,
        busy: false,
        checkedMissing: false,
        checkedInSession: false,
        phase: "unconfirmed",
      } : null;
      const uploads = Array.isArray(r.pendingUploads) ? r.pendingUploads.map((u) => ({ ...u })) : [];
      const payload = JSON.stringify({
        draft: r.draft || "",
        handoffVersion: r.handoffVersion || "",
        draftRev: Number(r.draftRev || 0),
        prefs: normalizePrefs(r.prefs),
        evidence: r.evidence || null,
        replyTo: r.replyTo || null,
        pendingOp: persistedOp,
        taskDraft: r.taskDraft || "",
        pendingTask: r.pendingTask || null,
        pendingUploads: uploads,
        pendingUpload: uploads.length ? { ...uploads[uploads.length - 1] } : null,
        savedAt: Date.now(),
      });
      localStorage.setItem(storageKey(rid), payload);
      try { sessionStorage.setItem("ac_mob_last_room_" + st.device.id, st.selectedRoom || ""); } catch (_) {}
      return true;
    } catch (_) {
      return false;
    }
  }

  function upsertPendingUpload(rid, entry) {
    const r = st.rooms.get(rid);
    if (!r || !entry) return false;
    if (!Array.isArray(r.pendingUploads)) r.pendingUploads = [];
    const uid = String(entry.uploadId || "").trim();
    const norm = {
      uploadId: uid,
      filename: String(entry.filename || entry.relPath || "文件").trim(),
      relPath: String(entry.relPath || "").trim(),
      size: Number(entry.size || 0),
      status: String(entry.status || "unconfirmed"),
      at: Number(entry.at || Date.now()),
    };
    const idx = uid ? r.pendingUploads.findIndex((x) => x.uploadId === uid) : -1;
    const prevList = r.pendingUploads.map((x) => ({ ...x }));
    if (idx >= 0) r.pendingUploads[idx] = { ...r.pendingUploads[idx], ...norm };
    else r.pendingUploads.push(norm);
    r.pendingUpload = r.pendingUploads.length ? { ...r.pendingUploads[r.pendingUploads.length - 1] } : null;
    const ok = saveRoomBackup(rid);
    if (!ok) {
      r.pendingUploads = prevList;
      r.pendingUpload = prevList.length ? { ...prevList[prevList.length - 1] } : null;
      return false;
    }
    return true;
  }

  function removePendingUpload(rid, uploadId) {
    const r = st.rooms.get(rid);
    if (!r || !Array.isArray(r.pendingUploads)) return;
    if (uploadId) r.pendingUploads = r.pendingUploads.filter((x) => x.uploadId !== uploadId);
    else r.pendingUploads = [];
    r.pendingUpload = r.pendingUploads.length ? { ...r.pendingUploads[r.pendingUploads.length - 1] } : null;
    saveRoomBackup(rid);
  }

  function loadRoomBackup(rid) {
    try {
      if (!st.device?.id) return null;
      const raw = localStorage.getItem(storageKey(rid));
      return raw ? JSON.parse(raw) : null;
    } catch (_) { return null; }
  }

  function clearRoomActionOps(rid) {
    try {
      if (!rid) return;
      const needle = `_${rid}_`;
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith("ac_mob_act_") && k.includes(needle)) localStorage.removeItem(k);
      }
    } catch (_) {}
  }

  function clearRoomBackup(rid) {
    try {
      if (st.device?.id) localStorage.removeItem(storageKey(rid));
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith("ac_mob_v2_") && k.endsWith("_" + rid)) localStorage.removeItem(k);
      }
      clearRoomActionOps(rid);
    } catch (_) {}
  }

  function actionOpKey(rid, jid) {
    const did = st.device?.id || "anon";
    return `ac_mob_act_${did}_${rid}_${jid}`;
  }

  function loadPendingActionOp(rid, jid) {
    try {
      if (!st.device?.id || !rid || !jid) return null;
      const raw = localStorage.getItem(actionOpKey(rid, jid));
      const obj = raw ? JSON.parse(raw) : null;
      return obj && obj.operationId ? obj : null;
    } catch (_) { return null; }
  }

  function savePendingActionOp(rid, jid, obj) {
    try {
      if (!st.device?.id || !rid || !jid || !obj) return;
      localStorage.setItem(actionOpKey(rid, jid), JSON.stringify(obj));
    } catch (_) {}
  }

  function clearPendingActionOp(rid, jid) {
    try {
      if (!st.device?.id || !rid || !jid) return;
      localStorage.removeItem(actionOpKey(rid, jid));
    } catch (_) {}
  }

  async function reconcilePendingActionOp(rid, jid) {
    const pending = loadPendingActionOp(rid, jid);
    if (!pending || st.resolvingJobBusy) return;
    const myEpoch = st.authEpoch;
    const myDevId = st.device?.id || "";
    const stillValid = () => st.authEpoch === myEpoch && (st.device?.id || "") === myDevId && hasSpace(rid);
    st.resolvingJobBusy = true;
    try {
      // 36-05: 恢复先用 get_operation 查原单，确认未受理才以原参数重试
      const chk = await api(`/spaces/${rid}/operations/${encodeURIComponent(pending.operationId)}`, undefined, { roomId: rid });
      if (!stillValid()) return;
      if (chk.found) {
        clearPendingActionOp(rid, jid);
        const rc = chk.receipt || {};
        const downNote = rc.downstreamStarted ? " · 下游已开工" : (rc.decisionReceived ? " · 下游暂未开工" : "");
        showNotice("已核实原单受理成功，无需重发" + downNote);
        await openJobSheet(rid, jid);
        await refresh();
        return;
      }
      if (chk.cancelled) {
        clearPendingActionOp(rid, jid);
        showNotice("原单已作废，已刷新原任务");
        await openJobSheet(rid, jid);
        await refresh();
        return;
      }
      // 确认未受理，以原 operationId 和原参数重试
      const res = await api(pending.url, pending.body, { roomId: rid });
      if (!stillValid()) return;
      clearPendingActionOp(rid, jid);
      const downNote = res?.downstreamStarted ? " · 下游已开工" : (res?.decisionReceived ? " · 下游暂未开工" : "");
      showNotice("已按原单号完成续办" + downNote);
      await openJobSheet(rid, jid);
      await refresh();
    } catch (err) {
      if (!stillValid()) return;
      if (err.status === 403) {
        clearPendingActionOp(rid, jid);
        await handleRoomForbidden(rid, err, { clearPendingOp: false });
        return;
      }
      if (err.status >= 400 && err.status < 500) {
        clearPendingActionOp(rid, jid);
        showNotice(err.message + "（已回到原任务核对最新状态）");
        await openJobSheet(rid, jid);
        await refresh();
      } else {
        showNotice("网络暂不可达，原单仍保留待核实：" + err.message);
      }
    } finally {
      st.resolvingJobBusy = false;
    }
  }

  function scrubSharedText(r) {
    if (!r) return false;
    let changed = false;
    if (r.evidence) {
      r.evidence = null;
      changed = true;
    }
    if (r.handoffVersion) {
      r.handoffVersion = "";
      r.draft = "";
      r.draftRev = (r.draftRev || 0) + 1;
      changed = true;
    }
    const pending = r.pendingOp;
    if (pending?.body?.handoffVersion) {
      // An uncertain operation still needs a receipt, even when its text is
      // no longer accessible. Never retry a redacted request.
      pending.body = {operationId:pending.body.operationId, round:pending.body.round, redacted:true};
      pending.submittedText = "";
      changed = true;
    }
    return changed;
  }

  function applyRoomGrants(spaces, allowed, force) {
    const writable = new Set(spaces.filter(s => s.capabilities?.includes("write")).map(s => s.id));
    const decidable = new Set(spaces.filter(s => s.capabilities?.includes("decide")).map(s => s.id));
    const stamp = JSON.stringify([st.device.id, [...allowed], [...writable], [...decidable]]);
    if (force || st.backupGrants !== stamp) {
      const prefix = storageKey("");
      const actPrefix = `ac_mob_act_${st.device.id}_`;
      try {
        for (let i=localStorage.length-1; i>=0; i--) {
          const key = localStorage.key(i);
          if (key?.startsWith(actPrefix)) {
            const rest = key.slice(actPrefix.length);
            const rid = [...allowed].find((r) => rest.startsWith(r + "_")) || "";
            if (!rid || !decidable.has(rid)) localStorage.removeItem(key);
            continue;
          }
          if (!key?.startsWith(prefix)) continue;
          const rid = key.slice(prefix.length);
          if (!allowed.has(rid)) localStorage.removeItem(key);
          else if (!writable.has(rid)) {
            const bk = loadRoomBackup(rid);
            if (scrubSharedText(bk)) {
              try {localStorage.setItem(key,JSON.stringify(bk));} catch (_) {localStorage.removeItem(key);}
            }
          }
        }
        st.backupGrants = stamp;
      } catch (_) {}
    }
    for (const [rid,r] of st.rooms) {
      if (!allowed.has(rid) || writable.has(rid)) continue;
      const hadShared = !!r.handoffVersion;
      if (scrubSharedText(r)) {
        if (hadShared && rid === st.selectedRoom) $("#entry").value="";
        saveRoomBackup(rid);
      }
    }
    if (st.sheetRoomId && $("#sheet-body [data-review-send]")) {
      const caps = getRoomCaps(st.sheetRoomId);
      if (!caps.has("write") || !caps.has("decide")) closeSheet(true);
    }
    if (st.sheetRoomId && $("#sheet-body [data-task-target]") && !getRoomCaps(st.sheetRoomId).has("dispatch"))
      closeSheet(true);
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
    if (!el) return;
    el.textContent = txt || "";
    el.hidden = !txt;
    clearTimeout(st.noticeTimer);
    if (txt) st.noticeTimer = setTimeout(() => { el.hidden = true; }, 4500);
  }

  // 克制的低饱和工作色系（5 色，确保白字对比度 >= 4.5:1）
  const avColor = (name) => {
    let h = 0;
    const s = String(name || "");
    for (let i = 0; i < s.length; i++) h = ((h << 5) - h + s.charCodeAt(i)) | 0;
    return "avatar-tone-" + (Math.abs(h) % 5);
  };
  const avChar = (name) => {
    const clean = String(name || "").trim();
    const chars = Array.from(clean);
    return chars[0] || "空";
  };
  const fileBadgeInfo = (relPath, isDelivery = false) => {
    if (isDelivery) return { cls: "txt", lbl: "正文" };
    const ext = String(relPath || "").split(".").pop().toLowerCase();
    if (["doc", "docx"].includes(ext)) return { cls: "doc", lbl: "DOC" };
    if (["xls", "xlsx", "csv"].includes(ext)) return { cls: "xls", lbl: "XLS" };
    if (ext === "pdf") return { cls: "pdf", lbl: "PDF" };
    if (["png", "jpg", "jpeg", "webp", "gif"].includes(ext)) return { cls: "doc", lbl: "IMG" };
    if (["md", "txt", "json", "py", "js"].includes(ext)) return { cls: "txt", lbl: ext.toUpperCase().slice(0, 3) };
    return { cls: "", lbl: "FILE" };
  };

  function getRoomCaps(rid) {
    const rCaps = st.rooms.get(rid)?.info?.capabilities;
    const spCaps = st.spaces.find((s) => s.id === rid)?.capabilities;
    if (Array.isArray(rCaps)) return new Set(rCaps.filter(cap => spCaps?.includes(cap)));
    if (Array.isArray(spCaps)) return new Set(spCaps);
    return new Set();
  }

  function updateSyncMeta(ok) {
    const isOnline = Boolean(ok);
    const now = Date.now();
    const remSec = st.expiresAt > now ? Math.max(0, (st.expiresAt - now) / 1000) : 0;
    const remTxt = remSec > 0 ? fmtRemain(remSec) : "";
    const lowAuth = remSec > 0 && remSec < 3 * 86400;
    const criticalAuth = remSec > 0 && remSec < 86400;
    const host = st.device?.hostName || "本机电脑";
    const devLbl = st.device?.label || "我的手机";
    const ka = st.keepAlive;
    const kaTxt = ka?.enabled
      ? (ka.permanent ? "已开启 · 一直保持" : (ka.remainingSec > 0 ? `已开启 · 剩余 ${fmtRemain(ka.remainingSec)}` : "已开启"))
      : "未开启";

    const el = $("#sync-meta");
    if (el) {
      const parts = [];
      if (st.lastSyncAt) parts.push(`${isOnline ? "已同步" : "最后同步"} ${fmtTimeSec(st.lastSyncAt)}`);
      else parts.push("等待同步");
      if (remTxt) parts.push(`授权余 ${remTxt}`);
      el.textContent = parts.join(" · ");
    }

    // 微信式「电脑已登录」通栏条
    const pcTxt = $("#pc-banner-text");
    if (pcTxt) {
      if (!isOnline) {
        pcTxt.textContent = `${host} 已断线${st.lastSyncAt ? " · 最后同步 " + fmtTimeSec(st.lastSyncAt) : ""}`;
      } else if (lowAuth) {
        pcTxt.textContent = `${host} 已在线 · 授权余 ${remTxt}（注意续期）`;
      } else {
        pcTxt.textContent = `${host} 已在线${remTxt ? " · 授权余 " + remTxt : ""}`;
      }
    }

    const offBar = $("#offline-banner");
    if (offBar) {
      offBar.hidden = !(st.device && !isOnline);
      const offTxt = $("#offline-banner-text");
      if (offTxt) {
        offTxt.textContent = st.lastSyncAt
          ? `当前已断线（最后同步 ${fmtTimeSec(st.lastSyncAt)}），轻触重连并核实待办`
          : "当前无法连接电脑，轻触重新检测";
      }
    }
    if ($("#top-plus-wrap")) $("#top-plus-wrap").hidden = !st.device;
    if ($("#top-search-btn")) $("#top-search-btn").hidden = !(st.device && st.nav === "spaces" && st.layout === "single");

    // Tab 4「我」页面实时信息
    if ($("#me-device-name")) $("#me-device-name").textContent = devLbl;
    if ($("#me-avatar")) $("#me-avatar").textContent = avChar(devLbl);
    const mePill = $("#me-online-pill");
    if (mePill) {
      mePill.textContent = isOnline ? "在线" : "离线";
      mePill.classList?.toggle("offline", !isOnline);
    }
    const meConn = $("#me-conn-val");
    if (meConn) {
      const msTxt = st.lastProbeMs != null ? ` · ${st.lastProbeMs}ms` : "";
      meConn.textContent = isOnline ? `已连接${msTxt}` : "未连接 · 点击测通";
      meConn.className = "me-row-val " + (isOnline ? "ok" : "warn");
    }
    if ($("#me-access-val")) {
      $("#me-access-val").textContent = st.device?.readOnly ? "临时只读" : st.spaces.length + " 个空间";
    }
    const meAuth = $("#me-auth-remain");
    if (meAuth) {
      meAuth.textContent = remTxt ? `剩余 ${remTxt}` : (st.device ? "有效" : "未连接");
      meAuth.className = "me-row-val" + (criticalAuth ? " danger" : lowAuth ? " warn" : "");
    }
    const meKa = $("#me-keepalive-val");
    if (meKa) {
      meKa.textContent = kaTxt;
      meKa.className = "me-row-val" + (ka?.enabled ? " ok" : "");
    }
    const meFol = $("#me-follow-val");
    if (meFol) meFol.textContent = st.followDesktop ? "已开启" : "关闭";
    const meFolSw = $("#me-follow-switch");
    if (meFolSw) meFolSw.dataset.on = String(Boolean(st.followDesktop));

    const fuseBtn = $("#btn-global-fuse");
    const meFuseVal = $("#me-fuse-val");
    const meFuseSw = $("#me-fuse-switch");
    if (fuseBtn) fuseBtn.hidden = !st.canGlobalPause;
    if (meFuseVal) {
      meFuseVal.textContent = st.globalPaused ? "已熔断" : "正常";
      meFuseVal.className = "me-row-val " + (st.globalPaused ? "danger" : "ok");
    }
    if (meFuseSw) meFuseSw.dataset.on = String(Boolean(st.globalPaused));

    // 底栏「我」红点：发现新版本或授权剩余 < 3 天
    const updBadge = $("#me-update-badge");
    const hasUpd = Boolean(updBadge && !updBadge.hidden);
    const navMeDot = $("#nav-me-dot");
    if (navMeDot) navMeDot.hidden = !(hasUpd || lowAuth);
  }

  function setOnline(ok, labelOverride = "") {
    if (ok) st.lastSyncAt = Date.now();
    const el = $("#connection");
    if (el) {
      el.dataset.online = String(Boolean(ok));
      if (el.lastElementChild) el.lastElementChild.textContent = labelOverride || (ok ? "在线" : "电脑离线");
    }
    updateSyncMeta(ok);
  }

  async function api(path, body, { roomId = "", rawBody = null, extraHeaders = null, timeoutMs = 25000, signal = null } = {}) {
    const ctrl = new AbortController();
    trackRoomAbort(roomId, ctrl);
    const onExtAbort = () => ctrl.abort();
    if (signal) {
      if (signal.aborted) ctrl.abort();
      else signal.addEventListener("abort", onExtAbort, { once: true });
    }
    let timedOut = false;
    const t = setTimeout(() => { timedOut = true; ctrl.abort(); }, timeoutMs);
    try {
      const headers = { ...(extraHeaders || {}) };
      if (NATIVE?.getHeaders) Object.assign(headers, await NATIVE.getHeaders(path));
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
      const session = st.sessionEpoch;
      const res = await fetch(apiBase() + path, opts);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (session === st.sessionEpoch && data.code === "device_suspended") {
          showSuspension();
        }
        throw Object.assign(new Error(data.error || "电脑端暂不可用"), { status: res.status, code: data.code, data });
      }
      return data;
    } catch (err) {
      if (timedOut) {
        throw new Error("请求超时（手机到电脑网络延迟较高，请检查私网连接后重试）");
      }
      throw err;
    } finally {
      clearTimeout(t);
      if (signal) signal.removeEventListener("abort", onExtAbort);
      untrackRoomAbort(roomId, ctrl);
    }
  }

  function hasSpace(rid) {
    return Boolean(rid && st.spaces.some((s) => s.id === rid));
  }

  function invalidateAllPickLocks(onlyRoomId = "") {
    for (const [pid, lk] of [...st.pickLocks.entries()]) {
      if (onlyRoomId && lk.roomId !== onlyRoomId) continue;
      lk.invalidated = true;
      lk.active = false;
      if (lk.el && lk.el.parentNode) {
        try { lk.el.remove(); } catch (_) {}
      }
      st.pickLocks.delete(pid);
    }
  }

  function hasActivePickLock() {
    for (const lk of st.pickLocks.values()) {
      if (lk.active && !lk.invalidated && lk.pickId === st.latestPickId) return true;
    }
    return false;
  }

  function abortSheetRequest() {
    if (st.sheetAbortCtrl) {
      try { st.sheetAbortCtrl.abort(); } catch (_) {}
      st.sheetAbortCtrl = null;
    }
  }

  function abortRoomArtifactFetch(rid) {
    const inf = st.artInFlight.get(rid);
    if (inf) {
      st.artRoomSeq.set(rid, (st.artRoomSeq.get(rid) || 0) + 1);
      try { inf.ctrl.abort(); } catch (_) {}
      st.artInFlight.delete(rid);
    }
    st.artQueue = st.artQueue.filter((x) => x !== rid);
  }

  function abortAllArtifactFetches() {
    for (const [rid, inf] of [...st.artInFlight.entries()]) {
      st.artRoomSeq.set(rid, (st.artRoomSeq.get(rid) || 0) + 1);
      try { inf.ctrl.abort(); } catch (_) {}
    }
    st.artInFlight.clear();
    st.artQueue = [];
  }

  // 跟随让位判定：凡用户正在输入、选文件、上传、看稿、查回执或看旧消息，绝不强行切走！
  function isUserBusyForFollow() {
    if (mobileKit?.isOpen()) return true;
    if (st.entryComposing || st.roomLoading) return true;
    if (hasActivePickLock() || st.activeUploadCount > 0) return true;
    if ($("#sheet")?.open) return true;
    const act = document.activeElement;
    if (act && act.matches && act.matches("#entry, #pref-model, #pref-seqs, #task-new-text, #space-filter, #art-search-input")) {
      return true;
    }
    if (st.lastTypingAt && Date.now() - st.lastTypingAt < 4000) return true;
    const curR = st.selectedRoom ? st.rooms.get(st.selectedRoom) : null;
    if (curR?.pendingOp) return true;
    if (st.nav === "chat" && curR && curR.atBottom === false) return true;
    if (st.nav === "todo" || st.nav === "artifacts" || st.nav === "me") return true;
    return false;
  }

  function showFollowHint(focus) {
    st.deferredFocus = focus;
    const bar = $("#follow-hint-bar");
    const txt = $("#follow-hint-text");
    if (!bar || !txt || !focus?.roomId) return;
    txt.textContent = `电脑已切到「${focus.roomName || "另一空间"}」，点此切换`;
    bar.hidden = false;
  }

  function hideFollowHint() {
    st.deferredFocus = null;
    if ($("#follow-hint-bar")) $("#follow-hint-bar").hidden = true;
  }

  function closeMsgCtxMenu() {
    const m = $("#msg-ctx-menu");
    if (m) { m.hidden = true; m.innerHTML = ""; }
  }

  // 撤权瞬间立刻清空一切相关状态、缓存、弹窗、预览、对象 URL 与待传文件锁
  function purgeSpaceData(rid, reason = "") {
    mobileKit?.close();
    st.authEpoch += 1;
    st.previewReqGen += 1;
    abortSheetRequest();
    invalidateAllPickLocks(rid || "");
    abortRoomArtifactFetch(rid);
    abortRoomRequests(rid);
    clearRoomBackup(rid);
    if (rid) {
      for (const k of [...st.inFlightSubmitOps.keys()]) {
        if (k.includes(`|${rid}|`)) st.inFlightSubmitOps.delete(k);
      }
    }
    st.rooms.delete(rid);
    st.artCache.delete(rid);
    if (st.outputScan?.rid === rid) clearRoomOutputs();
    st.spaceActivitySig.delete(rid);
    closeMsgCtxMenu();
    if (st.sheetRoomId === rid || !rid) {
      closeSheet(true);
    }
    if (st.selectedRoom === rid) {
      st.selectedRoom = "";
      if ($("#room-name")) $("#room-name").textContent = "";
      if ($("#room-status")) $("#room-status").textContent = "";
      if ($("#messages-list")) $("#messages-list").innerHTML = "";
      if ($("#live-progress")) $("#live-progress").innerHTML = "";
      if ($("#jobs-list")) $("#jobs-list").innerHTML = "";
      if ($("#tasks-list")) $("#tasks-list").innerHTML = "";
      if ($("#entry")) $("#entry").value = "";
      applyRoomComposerToDom("");
      if ($("#pending-op-bar")) $("#pending-op-bar").hidden = true;
      if ($("#pending-upload-bar")) $("#pending-upload-bar").hidden = true;
      if ($("#reply-preview")) $("#reply-preview").hidden = true;
      if ($("#room-stage")) $("#room-stage").hidden = true;
      if ($("#empty-stage")) $("#empty-stage").hidden = false;
      setNav("spaces", false);
      if (reason) showNotice(reason);
    }
    if (st.todoRoomId === rid) {
      st.todoRoomId = "";
      $("#task-new-text").value = "";
      $("#task-new-text").dataset.rid = "";
      $("#tasks-list").replaceChildren();
      $("#task-add-row").hidden = true;
    }
    if (st.desktopFocus?.roomId === rid) st.desktopFocus = null;
    if (st.deferredFocus?.roomId === rid) hideFollowHint();
    renderArtifactsTab();
  }

  const NAV_TITLES = { spaces: "消息", chat: "对话", todo: "待办", artifacts: "成果", me: "我" };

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
      setIfDiff($("#brand-title"), "textContent", NAV_TITLES[st.nav] || "消息");
    }
    if ($("#top-search-btn")) {
      setIfDiff($("#top-search-btn"), "hidden", !(st.device && st.nav === "spaces" && layout === "single"));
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
    closeMsgCtxMenu();
    closePlusMenu();
    // 切换页面即刻作废任何延迟返回中的预览/详情弹窗请求，防止旧稿弹回新页面！
    if (st.nav !== target) {
      st.previewReqGen += 1;
      abortSheetRequest();
      if ($("#sheet")?.open) closeSheet(true);
    }
    if (st.nav === "spaces" && $("#rail-pane")) st.listScrollTop = $("#rail-pane").scrollTop;
    if (st.nav === "artifacts" && $("#artifacts-view")) st.artScrollTop = $("#artifacts-view").scrollTop;

    st.nav = target;
    st.lastNav = target;
    document.body.dataset.nav = target;
    const activeTab = target === "chat" ? "spaces" : target;
    document.querySelectorAll("#bottom-nav [data-nav]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.nav === activeTab));
    });
    if ($("#me-pane")) $("#me-pane").hidden = target !== "me";
    if ($("#brand-title")) $("#brand-title").textContent = NAV_TITLES[target] || "消息";
    if ($("#top-search-btn")) {
      $("#top-search-btn").hidden = !(st.device && target === "spaces" && st.layout === "single");
    }
    const hideNav = !st.device || st.layout === "triple" || (st.layout === "single" && target === "chat");
    setIfDiff($("#bottom-nav"), "hidden", hideNav);

    // 统一由 setInspectorTab 触发一次待办/成果渲染与加载，杜绝一次点击触发两批请求！
    if (target === "todo" || target === "artifacts") {
      if (target === "artifacts") {
        st.hasUnseenArt = false;
        if ($("#nav-art-dot")) $("#nav-art-dot").hidden = true;
      }
      setInspectorTab(target);
      if (target === "artifacts" && $("#artifacts-view")) {
        requestAnimationFrame(() => { $("#artifacts-view").scrollTop = st.artScrollTop; });
      }
    } else if (target === "spaces" && $("#rail-pane")) {
      requestAnimationFrame(() => { $("#rail-pane").scrollTop = st.listScrollTop; });
    }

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
    if ($("#todo-view")) $("#todo-view").hidden = tab !== "todo";
    if ($("#artifacts-view")) $("#artifacts-view").hidden = tab !== "artifacts";
    if (tab === "artifacts") {
      renderArtifactsTab();
      if (st.artScope === "all") loadGlobalArtifacts();
      else if (st.selectedRoom) loadSingleRoomArtifacts(st.selectedRoom);
    } else if (tab === "todo") {
      renderTodoTab();
    }
  }

  function openSheet(title, html, roomId = "") {
    closeMsgCtxMenu();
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
    st.previewReqGen += 1;
    abortSheetRequest();
    if ($("#sheet")?.open) $("#sheet").close();
    if (wipe) {
      revokeBlobUrls();
      if ($("#sheet-title")) $("#sheet-title").textContent = "";
      if ($("#sheet-body")) $("#sheet-body").innerHTML = "";
      st.sheetRoomId = "";
    }
  }

  async function fetchAuthedBlobUrl(path, rid = "") {
    const hdrs = NATIVE?.getHeaders ? await NATIVE.getHeaders(path) : {};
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
        if (evType === "rights_changed") {
          mobileKit?.close();
          st.authEpoch += 1;
          clearRoomOutputs();
          renderArtifactsTab();
        }
      } catch (_) {}
      // New desktops publish an independent artifact revision. Progress alone is not a file change.
      if (evType !== "progress") {
        for (const sp of st.spaces) {
          if (sp.artifactRevision || (evRid && evRid !== sp.id)) continue;
          const cached = st.artCache.get(sp.id);
          if (cached) cached.stale = true;
        }
      }
      if (evType === "progress" && evRid && evRid === st.selectedRoom && !st.roomLoading && !document.hidden) {
        syncRoom(evRid);
      } else {
        refresh("sse", evRid);
      }
    } else if (evName === "resync") {
      if (st.selectedRoom && st.rooms.has(st.selectedRoom)) {
        st.rooms.get(st.selectedRoom).epoch = "";
      }
      for (const c of st.artCache.values()) c.stale = true;
      refresh("resync");
    } else if (evName === "suspended") {
      showSuspension();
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

    if (NATIVE?.getHeaders) {
      const ctrl = new AbortController();
      st.sseAbort = ctrl;
      (async () => {
        try {
          const hdrs = await NATIVE.getHeaders("/stream");
          if (st.sseLastId) hdrs["Last-Event-ID"] = String(st.sseLastId);
          const res = await fetch(url, { headers: hdrs, redirect: "error", signal: ctrl.signal, cache: "no-store" });
          if (ctrl.signal.aborted || st.sseAbort !== ctrl) return;
          if (res.status === 423) { showSuspension(); return; }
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
              if (dataLines.length || evName === "suspended" || evName === "revoked" || evName === "resync") {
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
      es.addEventListener("suspended", () => { if (st.sse === es) showSuspension(); });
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

  function showSuspension() {
    pairCode = null;
    signedOut("电脑端已暂停此设备。请在电脑端恢复访问后，点下方按钮重新连接，无需再次扫码。");
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
    setOnline(false, "已暂停");
  }

  function signedOut(msg, wipeStorage = false) {
    mobileKit?.close();
    st.sessionEpoch += 1;
    st.authEpoch += 1;
    st.previewReqGen += 1;
    abortSheetRequest();
    abortAllArtifactFetches();
    invalidateAllPickLocks();
    st.activeUploadCount = 0;
    stopSSE();
    stopPairPoll();
    closeMsgCtxMenu();
    closeSheet(true);
    for (const rid of [...st.roomAborts.keys()]) abortRoomRequests(rid);
    st.device = null;
    st.pendingPair = false;
    st.finishingPair = false;
    st.selectedRoom = "";
    st.todoRoomId = "";
    st.inFlightSubmitOps.clear();
    st.rooms.clear();
    st.backupGrants = "";
    $("#task-new-text").value = "";
    $("#task-new-text").dataset.rid = "";
    $("#todo-room-select").replaceChildren();
    st.artCache.clear();
    clearRoomOutputs();
    st.artRoomSeq.clear();
    st.spaceActivitySig.clear();
    st.seenArtVersions.clear();
    st.artSeeded = false;
    st.hasUnseenArt = false;
    st.spaces = [];
    st.inbox = [];
    st.spaceQuery = "";
    st.spaceGroupFilter = "";
    st.artQuery = "";
    st.desktopFocus = null;
    st.followDesktop = false;
    st.deferredFocus = null;
    st.expiresAt = 0;
    st.keepAlive = null;
    st.lastProbeMs = null;
    document.body.dataset.signedIn = "false";
    if (wipeStorage) {
      clearAllBackups();
      if (NATIVE?.clearToken) NATIVE.clearToken().catch((err) => { $("#pair-help").textContent = err.message; });
    }
    if ($("#messages-list")) $("#messages-list").innerHTML = "";
    if ($("#artifacts-list")) $("#artifacts-list").innerHTML = "";
    if ($("#rounds-list")) $("#rounds-list").innerHTML = "";
    if ($("#jobs-list")) $("#jobs-list").innerHTML = "";
    if ($("#tasks-list")) $("#tasks-list").innerHTML = "";
    if ($("#inbox-list")) $("#inbox-list").innerHTML = "";
    if ($("#space-filter")) $("#space-filter").value = "";
    if ($("#art-search-input")) $("#art-search-input").value = "";
    applyRoomComposerToDom("");
    $("#app-shell").hidden = true;
    $("#bottom-nav").hidden = true;
    if ($("#follow-btn")) $("#follow-btn").hidden = true;
    if ($("#top-plus-wrap")) $("#top-plus-wrap").hidden = true;
    if ($("#top-search-btn")) $("#top-search-btn").hidden = true;
    if ($("#offline-banner")) $("#offline-banner").hidden = true;
    if ($("#me-pane")) $("#me-pane").hidden = true;
    if ($("#composer-drawer")) $("#composer-drawer").hidden = true;
    hideFollowHint();
    $("#pair-screen").hidden = false;
    $("#pair-help").hidden = false;
    $("#pair-form").hidden = !pairCode;
    $("#pair-pending").hidden = true;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
    $("#confirmation").textContent = "";
    $("#pair-help").textContent = msg || "请在电脑端打开「远程手机控制」，扫描配对二维码完成连接。";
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
      if (info.expiresAt || info.expiresIn) {
        st.expiresAt = Date.now() + info.expiresIn * 1000;
      }
      st.keepAlive = info.keepAlive || st.keepAlive;
      updateSyncMeta(true);
    } catch (err) {
      st.lastActivityAt = 0;
      handleError(err);
    }
  }

  // ==================== Tab 1：消息列表（置顶优先、同组沿用电脑顺序、分组筛选常可达、同名标分组） ====================
  function renderSpaces() {
    const hostEl = $("#host-name");
    if (hostEl) hostEl.textContent = "主机：" + (st.device?.hostName || "本机电脑");
    if ($("#btn-new-space")) $("#btn-new-space").hidden = !st.canCreateSpace;

    const f = st.desktopFocus;
    const cont = $("#continue-card");
    if (f && f.roomId && st.spaces.some((s) => s.id === f.roomId)) {
      cont.hidden = false;
      $("#continue-title").textContent = `${f.roomName}（第 ${f.roundId || 1} 轮）`;
      if ($("#follow-btn")) {
        $("#follow-btn").hidden = false;
        $("#follow-btn").setAttribute("aria-pressed", String(st.followDesktop));
      }
    } else {
      cont.hidden = true;
      if ($("#follow-btn")) $("#follow-btn").hidden = true;
    }
    updateSyncMeta($("#connection")?.dataset?.online === "true");

    // 分组筛选条常可达（有至少 1 个具名分组即展示）
    const groups = [...new Set(st.spaces.map((s) => (s.groupName || "").trim()).filter(Boolean))];
    const grpBar = $("#group-filter-bar");
    if (grpBar) {
      if (st.spaceGroupFilter && !groups.includes(st.spaceGroupFilter)) st.spaceGroupFilter = "";
      grpBar.hidden = groups.length === 0;
      if (groups.length > 0) {
        grpBar.innerHTML = [`<button type="button" class="filter-chip" data-group-filter="" aria-pressed="${String(!st.spaceGroupFilter)}">全部分组 (${st.spaces.length})</button>`]
          .concat(groups.map((g) => `<button type="button" class="filter-chip" data-group-filter="${esc(g)}" aria-pressed="${String(st.spaceGroupFilter === g)}">${esc(g)}</button>`))
          .join("");
      }
    }

    // 异常空间数与待处理事项数严格分开，绝不伪装成「未读消息」
    const excSpacesCount = st.spaces.filter((sp) => Number(sp.activity?.exceptions || 0) > 0).length;
    const anyExec = st.spaces.some((sp) => (sp.activity?.executing || []).length > 0);
    const navMsgDot = $("#nav-msg-dot");
    if (navMsgDot) {
      if (excSpacesCount > 0) {
        navMsgDot.className = "nav-badge";
        navMsgDot.textContent = excSpacesCount > 99 ? "99+" : String(excSpacesCount);
        navMsgDot.setAttribute("aria-label", `${excSpacesCount} 个异常空间`);
        navMsgDot.hidden = false;
      } else if (anyExec) {
        navMsgDot.className = "nav-badge dot green";
        navMsgDot.textContent = "";
        navMsgDot.setAttribute("aria-label", "有空间执行中");
        navMsgDot.hidden = false;
      } else {
        navMsgDot.hidden = true;
      }
    }

    const q = (st.spaceQuery || "").trim().toLowerCase();
    const gFilter = st.spaceGroupFilter;
    const visibleSpaces = st.spaces.filter((sp) => {
      if (gFilter && (sp.groupName || "").trim() !== gFilter) return false;
      if (!q) return true;
      return (sp.name || "").toLowerCase().includes(q)
        || (sp.groupName || "").toLowerCase().includes(q)
        || (sp.topic || "").toLowerCase().includes(q);
    });

    const ul = $("#spaces-list");
    if (!visibleSpaces.length) {
      ul.innerHTML = `<li class="wx-empty">${q || gFilter ? "当前筛选条件下暂无匹配的空间。" : "暂无已授权空间，请在电脑端勾选授权。"}</li>`;
      return;
    }

    // 统计同名项目，同名空间强制显示分组以防混淆
    const nameFreq = new Map();
    for (const sp of st.spaces) {
      const key = (sp.name || "").trim();
      nameFreq.set(key, (nameFreq.get(key) || 0) + 1);
    }

    // 置顶优先，同组内严格沿用电脑返回顺序（绝不伪造时间戳排序）
    const ordered = [
      ...visibleSpaces.filter((sp) => sp.pinned),
      ...visibleSpaces.filter((sp) => !sp.pinned),
    ];

    const isOnline = $("#connection")?.dataset?.online === "true";
    ul.innerHTML = ordered.map((sp) => {
      const a = sp.activity || {};
      const execList = Array.isArray(a.executing) ? a.executing : [];
      const execCnt = execList.length;
      const excCnt = Number(a.exceptions || 0);
      const inboxCnt = Number(a.inbox || 0);
      const grp = (sp.groupName || "").trim();
      const dupName = (nameFreq.get((sp.name || "").trim()) || 0) > 1;
      const showGrp = Boolean(grp && (dupName || !gFilter));

      let rightTag = "";
      if (execCnt > 0) {
        rightTag = `<span class="conv-tag run"><span class="spin-sm" aria-hidden="true"></span>执行中</span>`;
      } else if (sp.paused) {
        rightTag = `<span class="conv-tag warn">已暂停</span>`;
      } else if (f?.roomId === sp.id) {
        rightTag = `<span class="conv-tag">电脑正看</span>`;
      } else if (!isOnline && st.lastSyncAt) {
        rightTag = `<span class="conv-tag">${esc(fmtTime(st.lastSyncAt))}</span>`;
      } else if (sp.status === "done") {
        rightTag = `<span class="conv-tag">已完成</span>`;
      } else if (sp.modeName) {
        rightTag = `<span class="conv-tag">${esc(sp.modeName)}</span>`;
      }

      const subParts = [];
      if (excCnt > 0) subParts.push(`<span class="sub-alert">[${excCnt}项异常]</span>`);
      if (inboxCnt > 0) subParts.push(`<span class="sub-todo">[待处理 ${inboxCnt}]</span>`);
      if (execCnt > 0) {
        const names = execList.slice(0, 2).map((x) => (typeof x === "string" ? x : (x?.name || x?.agentName || ""))).filter(Boolean).join("、");
        subParts.push(esc(names ? `${names} 协作中` : `${execCnt} 位成员执行中`));
      }
      if (!subParts.length) {
        if (sp.topic) subParts.push(esc(sp.topic.slice(0, 36)));
        else subParts.push(esc(a.artifacts ? `已有 ${a.artifacts} 份留存成果` : "进入协作对话"));
      } else if (a.artifacts) {
        subParts.push(esc(`成果 ${a.artifacts}`));
      }

      const avBadge = excCnt > 0
        ? `<span class="av-badge" title="异常项">${excCnt > 99 ? "99+" : excCnt}</span>`
        : "";
      const runDot = execCnt > 0 ? `<span class="av-run-dot" aria-hidden="true"></span>` : "";

      return `<li><button type="button" class="conv-row" data-space="${esc(sp.id)}" data-pinned="${String(Boolean(sp.pinned))}" data-active="${String(sp.id === st.selectedRoom)}">` +
        `<span class="conv-av ${avColor(sp.name)}">${esc(avChar(sp.name))}${avBadge}${runDot}</span>` +
        `<span class="conv-body">` +
          `<span class="conv-top">` +
            `<span class="conv-name-wrap"><span class="conv-name">${esc(sp.name)}</span>${showGrp ? `<span class="conv-grp-tag">${esc(grp)}</span>` : ""}</span>` +
            `${rightTag}` +
          `</span>` +
          `<span class="conv-sub">${subParts.join(" · ")}</span>` +
        `</span></button></li>`;
    }).join("");
  }

  // ==================== Tab 2：全局待办（待我处理 / 执行中 / 空间任务） ====================
  function renderInbox() {
    const cnt = st.inbox.length;
    if ($("#todo-badge")) $("#todo-badge").textContent = cnt ? `(${cnt})` : "";
    if ($("#todo-seg-inbox-cnt")) $("#todo-seg-inbox-cnt").textContent = cnt ? `(${cnt})` : "";
    const navDot = $("#nav-todo-dot");
    if (navDot) {
      navDot.textContent = cnt > 99 ? "99+" : (cnt ? String(cnt) : "");
      navDot.hidden = cnt === 0;
    }
    const ul = $("#inbox-list");
    if (!ul) return;
    if (!cnt) {
      ul.innerHTML = '<li class="wx-empty">所有授权空间暂无待你拍板或核实的事项。</li>';
      return;
    }
    ul.innerHTML = st.inbox.map((it) => {
      const caps = new Set(it.capabilities || getRoomCaps(it.roomId));
      const canAct = it.providerAttention
        ? (caps.has("ops") && caps.has("dispatch")) || (it.action==="核实发送状态" && caps.has("decide"))
        : caps.has("decide") || caps.has("dispatch");
      const actRaw = String(it.action || "");
      let kindCls = "warn";
      let kindLbl = actRaw || "待处理";
      if (it.needsDesktop || actRaw.includes("电脑")) { kindCls = "err"; kindLbl = "须回电脑"; }
      else if (actRaw.includes("补") || actRaw.includes("正文")) { kindLbl = "B 待补正文"; }
      else if (actRaw.includes("核实") || actRaw.includes("未知")) { kindCls = "err"; kindLbl = "结果未知待核实"; }
      else if (actRaw.includes("拍板")) { kindLbl = "待拍板"; }
      else if (actRaw.includes("异常") || actRaw.includes("失败")) { kindCls = "err"; }
      const tv = it.taskView || null;
      const tierLbl = it.delivery?.label || tv?.delivery?.label || (tv ? "" : "未核实");
      const blkList = it.blockers || tv?.blockers || [];
      const blkMeta = blkList.length ? ` · 阻塞：${blkList.map((b) => b.label).join("/")}` : "";
      const revInfo = it.review || tv?.review || null;
      const flowBits = [];
      if (revInfo?.decisionReceived) flowBits.push("已收到决定");
      if (revInfo?.downstreamStarted) flowBits.push("下游已开工");
      const artMeta = Number(it.artifactCount || 0) > 0 ? ` · 成果 ${it.artifactCount}` : "";
      return `<li class="wx-item">` +
        `<div class="row-gap row-between">` +
          `<strong>${esc(it.roomName || "空间")} · ${esc(it.agentName || "")}</strong>` +
          `<span class="badges"><span class="badge ${kindCls}">${esc(kindLbl)}</span>${tierLbl ? `<span class="badge">${esc(tierLbl)}</span>` : ""}<span class="badge">${canAct ? "可操作" : "仅查看"}</span></span>` +
        `</div>` +
        (it.providerAttention ? `<div class="mtc-err">${esc(it.providerAttention.title)} · 暂存 ${Number(it.providerAttention.queued)} 单</div>` : "") +
        `<div class="meta">${esc(it.question || it.title || "")}${esc(artMeta)}${esc(blkMeta)}${flowBits.length ? " · " + esc(flowBits.join(" / ")) : ""}</div>` +
        `<div class="row-gap">` +
          `<button type="button" class="sm-btn primary" data-open-job="${esc(it.roomId)}:${esc(it.jobId)}">${canAct ? "查看并处理" : "回原详情"}</button>` +
          `<button type="button" class="sm-btn" data-space="${esc(it.roomId)}">进入对话</button>` +
        `</div></li>`;
    }).join("");
  }

  function renderTodoTab() {
    renderInbox();
    const runningSpaces = st.spaces.filter((sp) => (sp.activity?.executing || []).length > 0);
    if ($("#todo-seg-run-cnt")) $("#todo-seg-run-cnt").textContent = runningSpaces.length ? `(${runningSpaces.length})` : "";
    const runUl = $("#todo-running-list");
    if (runUl) {
      runUl.innerHTML = runningSpaces.length ? runningSpaces.map((sp) => {
        const execs = (sp.activity?.executing || []).map((x) => (typeof x === "string" ? x : (x?.name || x?.agentName || "成员")));
        return `<li class="wx-item">` +
          `<div class="row-gap row-between"><strong>${esc(sp.name)}</strong><span class="badge run"><span class="spin-sm" aria-hidden="true"></span> 执行中 (${execs.length})</span></div>` +
          `<div class="meta">运行成员：${esc(execs.join("、"))}</div>` +
          `<div class="row-gap"><button type="button" class="sm-btn" data-space="${esc(sp.id)}">查看实时进度</button></div></li>`;
      }).join("") : '<li class="wx-empty">当前没有正在执行的空间。</li>';
    }

    // 空间任务选择器：明确绑定目标空间
    const sel = $("#todo-room-select");
    if (sel) {
      if (!st.todoRoomId || !hasSpace(st.todoRoomId)) {
        st.todoRoomId = hasSpace(st.selectedRoom) ? st.selectedRoom : (st.spaces[0]?.id || "");
      }
      sel.innerHTML = st.spaces.length
        ? st.spaces.map((sp) => `<option value="${esc(sp.id)}" ${sp.id === st.todoRoomId ? "selected" : ""}>${esc(sp.name)}${sp.groupName ? "（" + esc(sp.groupName) + "）" : ""}</option>`).join("")
        : '<option value="">暂无已授权空间</option>';
      renderTodoRoomTasks(st.todoRoomId);
    }

    // 分段显示控制
    document.querySelectorAll("#todo-seg-bar [data-todo-seg]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.todoSeg === st.todoSeg));
    });
    if ($("#todo-sec-inbox")) $("#todo-sec-inbox").hidden = st.todoSeg !== "inbox";
    if ($("#todo-sec-running")) $("#todo-sec-running").hidden = st.todoSeg !== "running";
    if ($("#todo-sec-tasks")) $("#todo-sec-tasks").hidden = st.todoSeg !== "tasks";
  }

  function renderTodoRoomTasks(rid) {
    const r = rid && hasSpace(rid) ? ensureRoomState(rid) : null;
    const caps = getRoomCaps(rid);
    const field = $("#task-new-text"), pending = r?.pendingTask;
    const editable = !!r && caps.has("write");
    $("#task-add-row").hidden = !editable;
    if (field.dataset.rid !== (editable ? rid : "")) {
      field.dataset.rid = editable ? rid : "";
      field.value = editable ? r.taskDraft : "";
    }
    field.readOnly = !!pending;
    $("#task-add-btn").disabled = !!r?.taskBusy;
    $("#task-add-btn").textContent = pending ? "核实取消" : "记待办";
    const send = $("#task-dispatch-btn");
    send.hidden = !(pending ? !pending.dispatch || caps.has("dispatch") : caps.has("dispatch"));
    send.disabled = !!r?.taskBusy || !r?.info;
    send.textContent = r?.taskBusy ? "核实中…" : pending ? "原单重试" : "派给…";
    const ul = $("#tasks-list");
    if (!ul) return;
    if (!rid) {
      ul.innerHTML = '<li class="wx-empty">暂无已授权空间。</li>';
      return;
    }
    if (!r?.info) {
      ul.innerHTML = '<li class="wx-empty">正在读取该空间动态任务…</li>';
      fetchRoomTasksOnly(rid);
      return;
    }
    if (pending && !r.taskBusy && r.checkedTask !== pending.operationId && editable) {
      queueMicrotask(() => settleTask(rid, r, "check"));
    }
    const tasks = r.info.tasks || [];
    ul.innerHTML = tasks.length ? tasks.map((t) =>
      `<li class="wx-item"><div class="row-gap row-between-start">` +
      `<label class="row-gap task-label">` +
      `<input type="checkbox" ${t.done ? "checked" : ""} ${caps.has("write") ? "" : "disabled"} data-toggle-task="${esc(rid)}:${t.id}">` +
      `<span class="${t.done ? "task-done" : ""}">${esc(t.text)}${t.assignee ? ` <span class="meta">(@${esc(t.assignee)})</span>` : ""}</span></label>` +
      (caps.has("write") ? `<button type="button" class="sm-btn" data-delete-task="${esc(rid)}:${t.id}" aria-label="删除任务">删除</button>` : "") +
      `</div></li>`
    ).join("") : '<li class="wx-empty">所选空间暂无动态任务。</li>';
  }

  async function fetchRoomTasksOnly(rid) {
    if (!rid || !st.device) return;
    const myEpoch = st.authEpoch;
    const target = ensureRoomState(rid);
    const seq = target.tasksFetch = (target.tasksFetch || 0) + 1;
    try {
      const info = await api(`/spaces/${rid}/sync?after=0&catalog=defer`, undefined, { roomId: rid });
      if (st.authEpoch !== myEpoch || !hasSpace(rid)) return;
      const r = st.rooms.get(rid);
      if (r !== target || seq !== r.tasksFetch) return;
      // A background to-do response must not replace the foreground message cursor or catalog.
      if (r.info) {
        r.info.tasks = info.tasks;
        r.info.members = info.members;
      } else {
        r.info = info;
      }
      if (st.todoRoomId === rid) renderTodoRoomTasks(rid);
    } catch (err) {
      if (st.authEpoch === myEpoch && target.tasksFetch === seq && err.name !== "AbortError" && st.todoRoomId === rid && $("#tasks-list")) {
        $("#tasks-list").innerHTML = `<li class="wx-empty">加载失败：${esc(err.message)}</li>`;
      }
    }
  }

  // ==================== Tab 3：跨空间 / 本空间成果库（统一单队列调度，硬上限 3 并发，逐空间独立序号，重试不废弃其余在途空间） ====================
  const MAX_ART_CONCURRENCY = 3;

  function recordObservedArtifactVersions(rid, cat) {
    const newIds = [];
    for (const a of (cat?.artifacts || [])) {
      for (const v of (a.versions || [])) {
        const key = `${rid}|${a.id}|${v.id}`;
        if (!st.seenArtVersions.has(key)) {
          st.seenArtVersions.add(key);
          newIds.push(key);
        }
      }
    }
    if (st.artSeeded && newIds.length && st.nav !== "artifacts") {
      st.hasUnseenArt = true;
      if ($("#nav-art-dot")) $("#nav-art-dot").hidden = false;
    }
  }

  function acceptRoomCatalog(rid, cat) {
    recordObservedArtifactVersions(rid, cat);
    st.artCache.set(rid, { status: "ok", error: "", catalog: cat, fetchedAt: Date.now(), stale: false });
  }

  function observeChatCatalog(rid, info) {
    const cache = st.artCache.get(rid);
    if (!info.catalogDeferred) {
      // Classic desktops still send the complete snapshot, including authoritative empty lists.
      if (!st.artInFlight.has(rid)) acceptRoomCatalog(rid, {
        artifacts: info.artifacts || [], rounds: info.rounds || [], candidates: info.candidates || [],
        artifactRevision: info.artifactRevision, hasReviewLinks: info.hasReviewLinks,
      });
      return;
    }
    const changed = !cache?.catalog || cache.catalog.artifactRevision !== info.artifactRevision;
    if (!changed && !cache.stale) return;
    if (cache?.status === "error" && Date.now() - (cache.failedAt || 0) < 10000) return;
    const active = st.artInFlight.get(rid);
    if (active) {
      active.wanted = info.artifactRevision;
      return;
    }
    if (cache) cache.stale = true;
    loadSingleRoomArtifacts(rid);
  }

  function drainArtifactsQueue() {
    if (!st.device) { st.artQueue = []; return; }
    while (st.artInFlight.size < MAX_ART_CONCURRENCY && st.artQueue.length > 0) {
      const rid = st.artQueue.shift();
      if (!rid || !hasSpace(rid) || st.artInFlight.has(rid)) continue;
      const mySeq = (st.artRoomSeq.get(rid) || 0) + 1;
      st.artRoomSeq.set(rid, mySeq);
      const myEpoch = st.authEpoch;
      const ctrl = new AbortController();
      const request = { seq: mySeq, ctrl };
      st.artInFlight.set(rid, request);
      const prev = st.artCache.get(rid);
      st.artCache.set(rid, {
        status: "loading", error: "", catalog: prev?.catalog || null,
        fetchedAt: prev?.fetchedAt || 0, stale: false,
      });
      renderArtifactsTab();

      (async () => {
        try {
          const cat = await api(`/spaces/${rid}/artifacts`, undefined, {
            // Catalog requests belong to their own queue. Changing chats must not cancel other rooms.
            timeoutMs: 25000, signal: ctrl.signal,
          });
          if (st.authEpoch !== myEpoch || st.artInFlight.get(rid) !== request || !hasSpace(rid)) return;
          if (cat.changedDuringRead || (request.wanted && cat.artifactRevision && cat.artifactRevision !== request.wanted)) {
            request.refresh = true;
            return;
          }
          acceptRoomCatalog(rid, cat);
          const current = st.rooms.get(rid);
          if (rid === st.selectedRoom && !st.roomLoading && current?.info?.catalogDeferred) renderRoom(rid);
          setOnline(true);
        } catch (err) {
          if (st.authEpoch !== myEpoch || st.artInFlight.get(rid) !== request) return;
          if (err.status === 403) {
            purgeSpaceData(rid);
            return;
          }
          if (!hasSpace(rid)) return;
          const prev2 = st.artCache.get(rid);
          st.artCache.set(rid, {
            status: "error",
            error: err.name === "AbortError" ? "请求已取消，请重试" : (err.message || "请求失败"),
            catalog: prev2?.catalog || null,
            fetchedAt: prev2?.fetchedAt || 0, failedAt: Date.now(),
            stale: true,
          });
        } finally {
          if (st.artInFlight.get(rid) === request) {
            st.artInFlight.delete(rid);
            // A concurrent decision or authorization refresh invalidates the in-flight snapshot.
            if ((request.refresh || st.authEpoch !== myEpoch) && st.device && hasSpace(rid)
                && !st.artQueue.includes(rid)) st.artQueue.push(rid);
          }
          if (st.artInFlight.size === 0 && st.artQueue.length === 0) st.artSeeded = true;
          drainArtifactsQueue();
          renderArtifactsTab();
        }
      })();
    }
  }

  function enqueueArtifactsFetch(rids, { force = false, onlyFailed = false, prioritize = false } = {}) {
    if (!st.device) return;
    const clean = [];
    for (const rid of rids) {
      if (!rid || !hasSpace(rid) || clean.includes(rid)) continue;
      const cur = st.artCache.get(rid);
      const inFlight = st.artInFlight.has(rid);
      if (onlyFailed) {
        if (cur?.status !== "error" || inFlight) continue;
      } else if (!force) {
        if (inFlight || st.artQueue.includes(rid)) continue;
        if (cur?.status === "ok" && !cur.stale && Date.now() - cur.fetchedAt < 25000) continue;
      } else if (inFlight) {
        // 仅中断当前这一空间自身的旧请求，绝不影响其他在途空间！
        abortRoomArtifactFetch(rid);
      }
      clean.push(rid);
    }
    if (!clean.length) {
      renderArtifactsTab();
      return;
    }
    // 将新入队空间置为 loading，绝不改动其他未入队空间的状态
    for (const rid of clean) {
      const prev = st.artCache.get(rid);
      st.artCache.set(rid, {
        status: "loading", error: "", catalog: prev?.catalog || null,
        fetchedAt: prev?.fetchedAt || 0, stale: false,
      });
      st.artQueue = st.artQueue.filter((x) => x !== rid);
    }
    if (prioritize) st.artQueue = [...clean, ...st.artQueue];
    else st.artQueue.push(...clean);
    renderArtifactsTab();
    drainArtifactsQueue();
  }

  function loadSingleRoomArtifacts(rid, force = false) {
    if (!rid || !st.device || !hasSpace(rid)) return;
    enqueueArtifactsFetch([rid], { force, prioritize: true });
  }

  function loadGlobalArtifacts({ force = false, onlyFailed = false } = {}) {
    if (!st.device) return;
    const allowed = st.spaces.map((s) => s.id);
    if (!allowed.length) { renderArtifactsTab(); return; }
    const priority = [];
    if (st.selectedRoom && allowed.includes(st.selectedRoom)) priority.push(st.selectedRoom);
    if (st.desktopFocus?.roomId && allowed.includes(st.desktopFocus.roomId) && !priority.includes(st.desktopFocus.roomId)) {
      priority.push(st.desktopFocus.roomId);
    }
    const ordered = [...priority, ...allowed.filter((id) => !priority.includes(id))];
    enqueueArtifactsFetch(ordered, { force, onlyFailed });
  }

  function clearRoomOutputs() {
    st.outputScan?.ctrl?.abort();
    st.outputScan = null;
    st.outputOnly = false;
    if ($("#art-output-bar")) $("#art-output-bar").hidden = true;
  }

  // Only user-initiated visits or refreshes read a folder. SSE and chat polling do not walk the disk.
  async function loadRoomOutputs(rid) {
    if (st.artScope !== "room" || rid !== st.selectedRoom || !st.device ||
        !st.spaces.some(s => s.id === rid && s.outputListing)) return;
    st.outputScan?.ctrl?.abort();
    const ctrl = new AbortController();
    const scan = { rid, epoch: st.authEpoch, ctrl, busy: true };
    st.outputScan = scan;
    const current = () => st.outputScan === scan && scan.epoch === st.authEpoch &&
      st.selectedRoom === rid && hasSpace(rid) && st.artScope === "room";
    renderArtifactsTab();
    try {
      const data = await api(`/spaces/${rid}/artifacts/outputs`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!current()) return;
      if (data.roomId !== rid || !Array.isArray(data.files)) throw new Error("未能核对成果所属空间，请刷新");
      scan.result = data;
    } catch (err) {
      if (!current()) return;
      if (err.status === 403 && err.data?.scope === "room") return purgeSpaceData(rid, err.message);
      scan.error = err.name === "AbortError" ? "已停止读取，请刷新" : err.message;
    } finally {
      if (current()) {
        scan.busy = false;
        renderArtifactsTab();
      }
    }
  }

  function renderRoomOutputs() {
    const bar = $("#art-output-bar"), toggle = $("#art-output-toggle");
    const rid = st.selectedRoom;
    const supported = st.artScope === "room" && rid && st.spaces.some(s => s.id === rid && s.outputListing);
    if (!bar || !toggle || !supported) {
      if (bar) bar.hidden = true;
      return null;
    }
    bar.hidden = false;
    const scan = st.outputScan?.rid === rid && st.outputScan.epoch === st.authEpoch ? st.outputScan : null;
    const result = scan?.result;
    $("#art-output-title").textContent = "电脑成果文件夹" + (result ? " · " + result.files.length + " 份" : "");
    const notes = [];
    if (result) {
      if (!result.roots?.length) notes.push("该空间还没有映射目录");
      else if (!result.files.length) notes.push("未找到可预览文件");
      else notes.push("按修改时间排序");
      if (result.roots?.some(d => d.state === "shared")) notes.push("共用目录请在电脑核对");
      if (result.roots?.some(d => d.state === "unavailable") || result.skipped) notes.push("部分路径未能读取");
      if (result.tooLarge) notes.push(`${result.tooLarge} 份超过 64 MiB`);
      if (result.truncated) notes.push("仅列出部分文件，请在电脑查看全部");
    } else {
      notes.push(scan?.busy ? "正在查找…" : (scan?.error || "点击读取本空间交付文件"));
    }
    $("#art-output-note").textContent = notes.join(" · ");
    toggle.disabled = !!scan?.busy;
    toggle.textContent = result ? (st.outputOnly ? "查看全部成果" : "只看文件夹") : (scan?.error ? "重试" : "读取");
    toggle.setAttribute("aria-pressed", String(!!result && st.outputOnly));
    return result || null;
  }

  function renderArtifactsTab() {
    const scopeAllBtn = $("#art-scope-all");
    const scopeRoomBtn = $("#art-scope-room");
    const backChatBtn = $("#art-back-chat");
    const curRoomName = st.spaces.find((s) => s.id === st.selectedRoom)?.name || "";
    if (scopeRoomBtn) {
      scopeRoomBtn.hidden = !st.selectedRoom;
      scopeRoomBtn.textContent = curRoomName ? `本空间 · ${curRoomName.slice(0, 8)}` : "本空间";
      scopeRoomBtn.setAttribute("aria-pressed", String(st.artScope === "room"));
    }
    if (scopeAllBtn) scopeAllBtn.setAttribute("aria-pressed", String(st.artScope === "all"));
    if (backChatBtn) backChatBtn.hidden = !(st.artReturnToChat && st.selectedRoom && st.layout === "single");

    document.querySelectorAll("#art-filter-bar [data-art-type]").forEach((b) => {
      b.setAttribute("aria-pressed", String(!st.outputOnly && b.dataset.artType === st.artTypeFilter));
    });

    const output = renderRoomOutputs();
    const targetRids = st.artScope === "room"
      ? (hasSpace(st.selectedRoom) ? [st.selectedRoom] : [])
      : st.spaces.map((s) => s.id);

    const changes = $("#review-changes");
    if (changes) {
      const rid = st.selectedRoom;
      const hasLinks = st.rooms.get(rid)?.info?.hasReviewLinks ?? st.artCache.get(rid)?.catalog?.hasReviewLinks;
      changes.hidden = st.artScope !== "room" || !hasSpace(rid) || !hasLinks;
      changes.onclick = changes.hidden ? null : () => openReviewSheet(rid);
    }
    const progBar = $("#art-progress-bar");
    const roundsEl = $("#rounds-list");
    const listEl = $("#artifacts-list");
    if (!listEl) return;

    if (!targetRids.length) {
      if (progBar) progBar.hidden = true;
      if (roundsEl) roundsEl.innerHTML = "";
      listEl.innerHTML = '<li class="wx-empty">暂无已授权空间，无法查询成果。</li>';
      return;
    }

    let okCount = 0;
    let errCount = 0;
    let loadCount = 0;
    const isOnline = $("#connection")?.dataset?.online === "true";

    // 合并三类成果（严格按复合键隔离，绝不按文件名跨空间或新旧混并）
    const mergedCards = [];
    const seenRetained = new Set();  // rid|artId
    const seenWorkspace = new Set(); // rid|dirId|relPathLower
    const seenDelivery = new Set();  // rid|jobId|msgId

    for (const rid of targetRids) {
      const sp = st.spaces.find((s) => s.id === rid);
      const spName = sp?.name || rid;
      const caps = getRoomCaps(rid);
      const cached = st.artCache.get(rid);
      // 单空间刚同步过也可复用 r.info 中的目录作为首帧
      const synced = st.rooms.get(rid)?.info;
      const rInfo = synced?.catalogDeferred ? null : synced;
      const cat = cached?.catalog || (rInfo ? { artifacts: rInfo.artifacts || [], rounds: rInfo.rounds || [], candidates: rInfo.candidates || [] } : null);
      if (cached?.status === "ok" || (!cached && rInfo)) okCount += 1;
      else if (cached?.status === "error") errCount += 1;
      else loadCount += 1;
      if (!cat && !output) continue;

      const arts = cat?.artifacts || [];
      const rounds = cat?.rounds || [];
      const candidates = cat?.candidates || [];
      const deliveryByJob = new Map();
      const retainedByDirPath = new Map();

      for (const a of arts) {
        const vers = a.versions || [];
        const curVid = a.currentVersionId || vers[0]?.id || "";
        if (!curVid) continue;
        if (a.dirId === "@delivery") {
          for (const v of vers) {
            for (const s of (v.submissions || [])) {
              if (s.jobId && !deliveryByJob.has(s.jobId)) deliveryByJob.set(s.jobId, { art: a, vid: curVid });
            }
          }
          if (String(a.id || "").startsWith("delivery_")) {
            const jid = String(a.id).slice("delivery_".length);
            if (jid && !deliveryByJob.has(jid)) deliveryByJob.set(jid, { art: a, vid: curVid });
          }
          const sub0 = vers[0]?.submissions?.[0] || {};
          const dKey = `${rid}|${sub0.jobId || a.id}|${sub0.messageId || ""}`;
          if (!seenDelivery.has(dKey)) {
            seenDelivery.add(dKey);
            mergedCards.push({
              kind: "delivery",
              rid, spName, caps,
              title: a.displayTitle || "本轮交付正文",
              path: a.path || "",
              author: sub0.agentName || a.authorName || "",
              ts: vers[0]?.at || 0,
              art: a,
              curVid,
              msgId: sub0.messageId || "",
            });
          }
        } else {
          const rKey = `${rid}|${a.id}`;
          retainedByDirPath.set(`${a.dirId}|${String(a.path || "").toLowerCase()}`, { art: a, curVid });
          if (!seenRetained.has(rKey)) {
            seenRetained.add(rKey);
            const sub0 = vers[0]?.submissions?.[0] || {};
            mergedCards.push({
              kind: "retained",
              rid, spName, caps,
              title: a.displayTitle || a.path,
              path: a.path,
              author: sub0.agentName || "",
              ts: vers[0]?.at || 0,
              art: a,
              curVid,
              msgId: sub0.messageId || "",
            });
          }
        }
      }

      // 合并 rounds 中的未登记工作区原件 & 无留存交付轮次
      for (const rd of rounds) {
        const rdJob = rd.jobId || rd.job || "";
        const rdMid = rd.messageId || rd.message || "";
        for (const f of (rd.files || [])) {
          if (!f.dirId || !f.path || f.status === "missing") continue;
          const wsKey = `${rid}|${f.dirId}|${String(f.path).toLowerCase()}`;
          if (seenWorkspace.has(wsKey)) continue;
          seenWorkspace.add(wsKey);
          // 即使存在历史留存版，工作区原件仍可能继续变化，明确区分来源，不把旧留存版标成当前原件
          const retained = retainedByDirPath.get(`${f.dirId}|${String(f.path).toLowerCase()}`);
          const current = retained?.art.versions?.find(v => v.id === retained.curVid);
          if (current && (f.sha256 ? f.sha256 === current.sha256 : current.working?.state === "same")) continue;
          mergedCards.push({
            kind: "workspace",
            rid, spName, caps,
            title: f.path,
            path: f.path,
            dirId: f.dirId,
            dirLabel: f.dirLabel || "",
            size: f.size || 0,
            author: rd.agentName || "",
            ts: rd.ts || 0,
            jobId: rdJob,
            msgId: rdMid,
            seq: rd.seq || 0,
          });
        }
        // 仅有交付正文轮次且未在 artifacts 中出现
        if (!(rd.files || []).length && !deliveryByJob.has(rdJob) && rd.summary) {
          const dKey = `${rid}|${rdJob}|${rdMid}`;
          if (!seenDelivery.has(dKey)) {
            seenDelivery.add(dKey);
            mergedCards.push({
              kind: "delivery",
              rid, spName, caps,
              title: `#${rd.seq || ""} ${rd.agentName || ""} 交付摘要`,
              summary: rd.summary,
              author: rd.agentName || "",
              ts: rd.ts || 0,
              msgId: rdMid,
              seq: rd.seq || 0,
            });
          }
        }
      }

      // 合并 candidates（未登记工作区候选原件）
      for (const cand of candidates) {
        if (!cand.dirId || !cand.path) continue;
        const wsKey = `${rid}|${cand.dirId}|${String(cand.path).toLowerCase()}`;
        if (seenWorkspace.has(wsKey)) continue;
        seenWorkspace.add(wsKey);
        mergedCards.push({
          kind: "workspace",
          rid, spName, caps,
          title: cand.path,
          path: cand.path,
          dirId: cand.dirId,
          dirLabel: cand.dirLabel || "",
          size: cand.size || 0,
          author: cand.agentName || "",
          ts: cand.mtime || cand.ts || 0,
          jobId: cand.jobId || "",
          msgId: cand.messageId || cand.message || "",
        });
      }
      for (const file of (output?.files || [])) {
        const localKey = `${file.dirId}|${file.path.toLowerCase()}`;
        const retained = retainedByDirPath.get(localKey);
        if (!st.outputOnly && (retained || seenWorkspace.has(`${rid}|${localKey}`))) continue;
        mergedCards.push({
          kind: "workspace", folder: true, rid, spName, caps,
          title: file.displayPath, path: file.path, dirId: file.dirId, dirLabel: file.dirLabel,
          size: file.size, ts: file.mtimeMs, savedPath: !!(retained || file.retainedVersionId),
        });
      }
    }

    // 进度与状态栏（清晰区分加载中、部分失败、离线）
    if (progBar) {
      if (loadCount > 0 || errCount > 0 || !isOnline) {
        progBar.hidden = false;
        const bits = [];
        if (st.artScope === "all") bits.push(`已查 ${okCount}/${targetRids.length} 个空间`);
        if (loadCount > 0) bits.push(`加载中 ${loadCount}`);
        if (errCount > 0) bits.push(`${errCount} 个失败`);
        if (!isOnline) bits.push("当前离线");
        progBar.innerHTML = `<span>${esc(bits.join(" · "))}</span>` +
          (errCount > 0 ? `<button type="button" class="text-link-btn sm-link" id="art-retry-failed">重试失败空间</button>` : "");
        if ($("#art-retry-failed")) {
          $("#art-retry-failed").onclick = () => {
            if (st.artScope === "room" && st.selectedRoom) loadSingleRoomArtifacts(st.selectedRoom, true);
            else loadGlobalArtifacts({ onlyFailed: true });
          };
        }
      } else {
        progBar.hidden = true;
      }
    }

    const q = (st.artQuery || "").trim().toLowerCase();
    const filtered = mergedCards.filter((c) => {
      if (output && st.outputOnly && !c.folder) return false;
      if (st.artTypeFilter !== "all" && c.kind !== st.artTypeFilter) return false;
      if (!q) return true;
      return (c.title || "").toLowerCase().includes(q)
        || (c.path || "").toLowerCase().includes(q)
        || (c.dirLabel || "").toLowerCase().includes(q)
        || (c.spName || "").toLowerCase().includes(q)
        || (c.author || "").toLowerCase().includes(q);
    });
    // 按已知真实时间倒序（无时间排后）
    filtered.sort((a, b) => (Number(b.ts || 0) - Number(a.ts || 0)));

    if ($("#art-badge")) $("#art-badge").textContent = filtered.length ? `(${filtered.length})` : "";
    if (roundsEl) roundsEl.innerHTML = "";

    if (!filtered.length) {
      if (st.artScope === "room" && st.outputScan?.busy) {
        listEl.innerHTML = '<li class="wx-empty">正在读取电脑成果文件夹…</li>';
      } else if (loadCount > 0) {
        listEl.innerHTML = `<li class="wx-empty">正在分批查询已授权空间成果（已查 ${okCount}/${targetRids.length}）…</li>`;
      } else if (!isOnline && okCount === 0) {
        listEl.innerHTML = '<li class="wx-empty">当前离线，未能拉取成果列表，联网后点击重试。</li>';
      } else if (errCount > 0 && okCount === 0) {
        listEl.innerHTML = '<li class="wx-empty">查询成果失败，请点击上方「重试失败空间」。</li>';
      } else if (q || st.artTypeFilter !== "all") {
        listEl.innerHTML = `<li class="wx-empty">已加载范围内未找到匹配成果${errCount > 0 ? `（另有 ${errCount} 个空间未加载成功）` : ""}。</li>`;
      } else {
        listEl.innerHTML = `<li class="wx-empty">${errCount > 0 ? `已查 ${okCount} 个空间暂无成果，仍有 ${errCount} 个空间查询失败。` : st.artScope === "room" ? "本空间暂未找到可显示的成果。" : "暂无已登记成果。进入具体空间可查找电脑成果文件夹。"}</li>`;
      }
      return;
    }

    listEl.innerHTML = filtered.map((c) => {
      const badge = fileBadgeInfo(c.path || c.title, c.kind === "delivery");
      const srcLbl = c.kind === "retained" ? "已留存" : c.kind === "workspace" ? "工作区原件" : "交付正文";
      const metaBits = [c.spName];
      if (c.author) metaBits.push(c.author);
      if (c.ts) metaBits.push(fmtDate(c.ts));
      metaBits.push(c.folder ? "成果文件夹" : srcLbl);
      if (c.savedPath) metaBits.push("同路径有留存");
      const workingState = c.art?.versions?.find(v => v.id === c.curVid)?.working?.state;
      if (workingState === "changed") metaBits.push("工作原件已改动");
      if (workingState === "unreadable") metaBits.push("工作原件已移走或未授权");
      const lastAcc = c.art?.sideBySide?.lastAccepted;
      if (lastAcc) metaBits.push(`上次验收 ${String(lastAcc.versionId || "").slice(0, 10)}`);

      if (c.kind === "retained" || (c.kind === "delivery" && c.art)) {
        const a = c.art;
        const vers = a.versions || [];
        const cur = c.curVid;
        const verRows = vers.map((v, idx) => {
          const vLbl = v.id === cur ? "当前版" : `历史版 #${vers.length - idx}`;
          let dlBtn = "";
          if (c.caps.has("download")) {
            if (NATIVE?.openExternalFile) {
              dlBtn = `<button type="button" class="sm-btn" data-download-art="${esc(c.rid)}:${esc(v.id)}:${esc(a.path || a.displayTitle || "file")}">用WPS打开 (${esc(fmtSize(v.size))})</button>`;
            } else if (NATIVE) {
              dlBtn = `<button type="button" class="sm-btn" data-download-art="${esc(c.rid)}:${esc(v.id)}:${esc(a.path || "file")}">下载 (${esc(fmtSize(v.size))})</button>`;
            } else {
              dlBtn = `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(c.rid)}/artifacts/${encodeURIComponent(v.id)}" target="_blank" rel="noopener">下载 (${esc(fmtSize(v.size))})</a>`;
            }
          }
          return `<div class="row-gap version-row">` +
            `<span class="meta flex-fill">${vLbl} · ${esc(fmtDate(v.at))} · ${esc((v.sha256 || "").slice(0, 8))}</span>` +
            `<button type="button" class="sm-btn primary" data-preview-art="${esc(c.rid)}:${esc(v.id)}:${esc(a.id)}">看稿/核审</button>` +
            dlBtn + `</div>`;
        }).join("");
        const cmpBar = vers.length > 1
          ? `<div class="row-gap version-row">` +
            `<select class="cmp-sel-a compare-picker">${vers.map((v, idx) => `<option value="${esc(v.id)}" ${idx === 1 ? "selected" : ""}>${v.id === cur ? "当前版" : "历史#" + (vers.length - idx)}</option>`).join("")}</select>` +
            `<span class="meta">→</span>` +
            `<select class="cmp-sel-b compare-picker">${vers.map((v, idx) => `<option value="${esc(v.id)}" ${idx === 0 ? "selected" : ""}>${v.id === cur ? "当前版" : "历史#" + (vers.length - idx)}</option>`).join("")}</select>` +
            `<button type="button" class="sm-btn" data-compare-pick="${esc(c.rid)}:${esc(a.id)}">对比两版</button></div>`
          : "";
        const jumpBtn = c.msgId ? `<button type="button" class="text-link-btn sm-link" data-jump-room-msg="${esc(c.rid)}:${esc(c.msgId)}">回原消息</button>` : "";
        return `<li class="wx-item art-entry-card">` +
          `<div class="artifact-header">` +
            `<span class="wx-file-badge ${badge.cls}">${esc(badge.lbl)}</span>` +
            `<div class="artifact-details">` +
              `<strong class="artifact-heading">${esc(c.title)}</strong>` +
              `<div class="meta">${esc(metaBits.join(" · "))} · 共 ${vers.length} 版 ${jumpBtn}</div>` +
            `</div>` +
          `</div>` +
          (workingState === "changed" ? `<div class="row-gap"><button type="button" class="sm-btn" data-preview-ws="${esc(c.rid)}|${esc(a.dirId)}|${esc(a.path)}">核对当前工作原件</button></div>` : "") +
          verRows + cmpBar + `</li>`;
      }

      if (c.kind === "workspace") {
        let openBtn = "";
        if (c.caps.has("download")) {
          if (NATIVE?.openExternalFile) {
            openBtn = `<button type="button" class="sm-btn primary" data-open-ws="${esc(c.rid)}|${esc(c.dirId)}|${esc(c.path)}">用WPS打开</button>`;
          } else {
            const dlQ = new URLSearchParams({ dirId: c.dirId, path: c.path }).toString();
            openBtn = `<a class="btn-link sm-btn primary" href="${apiBase()}/spaces/${encodeURIComponent(c.rid)}/workspace-file/download?${dlQ}" target="_blank" rel="noopener">下载原件</a>`;
          }
        }
        const regBtn = c.caps.has("write") && !c.folder
          ? `<button type="button" class="sm-btn" data-register-ws="${esc(c.rid)}|${esc(c.dirId)}|${esc(c.jobId || "")}|${esc(c.msgId || "")}|${esc(c.path)}">核对并留存</button>`
          : "";
        const jumpBtn = c.msgId ? `<button type="button" class="text-link-btn sm-link" data-jump-room-msg="${esc(c.rid)}:${esc(c.msgId)}">回原消息</button>` : "";
        return `<li class="wx-item">` +
          `<div class="artifact-header">` +
            `<span class="wx-file-badge ${badge.cls}">${esc(badge.lbl)}</span>` +
            `<div class="artifact-details">` +
              `<strong class="artifact-heading">${esc(c.dirLabel ? c.dirLabel + " / " : "")}${esc(c.folder ? c.title : c.path)}</strong>` +
              `<div class="meta">${esc(metaBits.join(" · "))}${c.size ? " · " + esc(fmtSize(c.size)) : ""} ${jumpBtn}</div>` +
            `</div>` +
          `</div>` +
          `<div class="row-gap">` +
            `<button type="button" class="sm-btn" data-preview-ws="${esc(c.rid)}|${esc(c.dirId)}|${esc(c.path)}">${c.folder && c.caps.has("write") ? "查看并留存" : "在线预览"}</button>` +
            openBtn + regBtn +
          `</div></li>`;
      }

      // 纯摘要交付轮次
      const jumpBtn = c.msgId ? `<button type="button" class="sm-btn" data-jump-room-msg="${esc(c.rid)}:${esc(c.msgId)}">回原消息</button>` : "";
      return `<li class="wx-item">` +
        `<strong>${esc(c.title)}</strong>` +
        `<div class="meta">${esc(metaBits.join(" · "))}</div>` +
        `<div class="meta summary-text">${esc((c.summary || "").slice(0, 220))}</div>` +
        `<div class="row-gap">${jumpBtn}<button type="button" class="sm-btn" data-copy-text="${esc(c.summary || "")}">复制摘要</button></div></li>`;
    }).join("");
  }

  // ==================== Per-space 参数与草稿隔离 ====================
  function updateEvidence(rid,value) {
    const r = st.rooms.get(rid);
    if (!r || rid!==st.selectedRoom || !getRoomCaps(rid).has("write")) return;
    if (r.pendingOp) { showNotice("请先核实上一次发送，再调整依据。"); return; }
    if (value && !getRoomCaps(rid).has("dispatch")) { showNotice("当前没有派单权限。"); return; }
    r.evidence = value;
    saveRoomBackup(rid);
    renderPrefsSummary(rid);
  }
  function renderPrefsSummary(rid) {
    if (!rid || rid===st.selectedRoom) {
      AgentChatWorkspace.renderEvidence(rid,st.rooms.get(rid)?.evidence,v=>updateEvidence(rid,v));
    }
    const bar = $("#prefs-summary-bar");
    const r = rid ? st.rooms.get(rid) : null;
    if (!bar) return;
    if (!r || !hasNonDefaultPrefs(r.prefs)) {
      bar.hidden = true;
      bar.textContent = "";
      return;
    }
    const p = r.prefs;
    const bits = [];
    if (p.model) bits.push(`模型 ${p.model}`);
    if (p.effort) bits.push(`强度 ${EFFORT_LBL[p.effort] || p.effort}`);
    if (p.context) bits.push(`预算 ${Math.round(Number(p.context) / 1000)}k`);
    if (p.historyMode) bits.push(`历史 ${HIST_LBL[p.historyMode] || p.historyMode}`);
    if (p.output) bits.push(`输出 ${OUT_LBL[p.output] || p.output}`);
    if (p.selectedSeqs) {
      try {
        const picks=AgentChatWorkspace.selectionNumbers(p.selectedSeqs);
        bits.push(`补入 ${picks.length} 条`);
      } catch (_) {bits.push("请核对消息号");}
    }
    bar.hidden = false;
    bar.textContent = `已选参数：${bits.join(" · ")}（点击修改）`;
  }

  function renderPrefRuntimeInfo(rid) {
    const el = $("#pref-runtime-info");
    if (!el) return;
    const jobs = st.rooms.get(rid)?.info?.jobs || [];
    const latest = jobs.find((j) => j.model && j.modelSource === "runtime");
    el.textContent = latest
      ? `最近一次实际运行值：${latest.agentName} · 模型 ${latest.model}`
      : "最近一次实际运行值：未核实（发出后以电脑回执为准）";
  }

  function getRoomApprovedModels(rid) {
    const r = rid ? st.rooms.get(rid) : null;
    if (!r) return [];
    const seen = new Set();
    const out = [];
    const push = (val) => {
      const s = String(val || "").trim();
      if (s && !seen.has(s)) { seen.add(s); out.push(s); }
    };
    for (const m of (r.approvedModels || [])) push(m);
    for (const m of (r.info?.approvedModels || [])) push(m);
    for (const mem of (r.info?.members || [])) push(mem.model);
    return out;
  }

  function renderApprovedModels(rid) {
    const errEl = $("#pref-model-error");
    const box = $("#pref-approved-models");
    const inp = $("#pref-model");
    const r = rid ? st.rooms.get(rid) : null;
    const caps = getRoomCaps(rid);
    const curModel = String(r?.prefs?.model || "").trim();
    if (errEl) {
      errEl.textContent = r?.modelError || "";
      errEl.hidden = !r?.modelError;
    }
    if (inp?.classList) inp.classList.toggle("input-err", Boolean(r?.modelError));
    if (!box) return;
    const models = getRoomApprovedModels(rid);
    if (!r || !caps.has("control") || !models.length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = `<span>已批准可用模型：</span>` + models.slice(0, 12).map((m) =>
      `<button type="button" class="pref-model-chip" data-pick-model="${esc(m)}" aria-pressed="${String(curModel === m)}">${esc(m)}</button>`
    ).join("") + `<button type="button" class="pref-model-chip" data-pick-model="" aria-pressed="${String(!curModel)}">沿用默认</button>`;
  }

  function applyRoomComposerToDom(rid) {
    const r = rid ? st.rooms.get(rid) : null;
    const p = r ? normalizePrefs(r.prefs) : EMPTY_PREFS();
    if ($("#pref-model")) $("#pref-model").value = p.model;
    if ($("#pref-effort")) $("#pref-effort").value = p.effort;
    if ($("#pref-context")) $("#pref-context").value = p.context;
    if ($("#pref-history")) $("#pref-history").value = p.historyMode;
    if ($("#pref-output")) $("#pref-output").value = p.output;
    if ($("#pref-seqs")) $("#pref-seqs").value = p.selectedSeqs;
    renderSelectionNumbers(p.selectedSeqs);
    renderPrefsSummary(rid);
    renderPrefRuntimeInfo(rid);
    renderApprovedModels(rid);
    if ($("#reply-preview")) {
      if (r?.replyTo) {
        $("#reply-preview-text").textContent = `回复 #${r.replyTo.seq}`;
        $("#reply-preview").hidden = false;
      } else {
        $("#reply-preview").hidden = true;
      }
    }
  }

  function renderPendingOpBar(rid) {
    const r = st.rooms.get(rid);
    const upBar = $("#pending-upload-bar");
    if (upBar) {
      const ups = Array.isArray(r?.pendingUploads) ? r.pendingUploads : [];
      if (ups.length) {
        upBar.hidden = false;
        const first = ups[ups.length - 1];
        $("#pending-upload-msg").textContent = ups.length === 1
          ? `上传待核实：「${first.filename || "文件"}」（上传号 ${first.uploadId || "未知"}）提交请求已发出但未确认写入草稿，请先确认原空间是否已有该文件，再决定是否重新上传。`
          : `当前空间有 ${ups.length} 项待核实上传（提交请求已发出但未确认写入草稿），请核对原空间后再决定是否重新上传：`;
        const listEl = $("#pending-upload-list");
        if (listEl) {
          listEl.innerHTML = ups.map((u) => {
            const stTxt = u.status === "committed_uninserted" ? "已提交待确认" : (u.status === "committing" ? "提交中/断连待核" : "结果待核实");
            return `<div class="pending-upload-item"><span>「${esc(u.filename || "文件")}」· 上传号 ${esc(u.uploadId || "未知")}（${stTxt}）</span>` +
              `<button type="button" class="sm-btn" data-clear-upload-id="${esc(u.uploadId || "")}">清除</button></div>`;
          }).join("");
        }
        if ($("#pending-upload-clear")) {
          $("#pending-upload-clear").textContent = ups.length > 1 ? "全部已核实清除" : "已核实清除";
        }
      } else {
        upBar.hidden = true;
        if ($("#pending-upload-list")) $("#pending-upload-list").innerHTML = "";
      }
    }
    const bar = $("#pending-op-bar");
    if (!bar) return;
    if (!r || !r.pendingOp) {
      bar.hidden = true;
      return;
    }
    const op = r.pendingOp;
    const room = r.info?.room;
    const caps = getRoomCaps(rid);
    const stillInFlight = isOpInFlight(rid, op.body?.operationId);
    const confirmedMissing = Boolean(!stillInFlight && op.checkedMissing && op.checkedInSession && !op.busy && op.phase === "missing");
    const phase = op.busy
      ? (op.phase === "checking" ? "checking" : op.phase === "cancelling" ? "cancelling" : "sending")
      : (confirmedMissing ? "missing" : "unconfirmed");
    bar.hidden = false;
    const staleRound = Boolean(room && op.body?.round && op.body.round !== room.round);
    const noCap = !caps.has("write");
    const chkBtn = $("#pending-op-check");
    const retBtn = $("#pending-op-retry");
    const dropBtn = $("#pending-op-drop");

    if (phase === "sending") {
      $("#pending-op-msg").textContent = "正在发送并等待电脑确认送达，发送中禁止丢弃原单以防重复派单…";
      chkBtn.hidden = true;
      chkBtn.disabled = true;
      retBtn.hidden = true;
      retBtn.disabled = true;
      dropBtn.hidden = true;
      dropBtn.disabled = true;
    } else if (phase === "checking") {
      $("#pending-op-msg").textContent = "正在向电脑核实上次提交是否已送达…";
      chkBtn.hidden = false;
      chkBtn.disabled = true;
      retBtn.hidden = true;
      retBtn.disabled = true;
      dropBtn.hidden = true;
      dropBtn.disabled = true;
    } else if (phase === "cancelling") {
      $("#pending-op-msg").textContent = "正在向电脑申请原子作废旧单，防止迟到提交重复派单…";
      chkBtn.hidden = true;
      chkBtn.disabled = true;
      retBtn.hidden = true;
      retBtn.disabled = true;
      dropBtn.hidden = false;
      dropBtn.disabled = true;
    } else if (phase === "missing") {
      if (op.body?.redacted) {
        $("#pending-op-msg").textContent = "共享稿已因权限变化清除，原单未送达，可放弃旧单后重新编辑。";
        retBtn.hidden = retBtn.disabled = true;
      } else if (staleRound || noCap) {
        $("#pending-op-msg").textContent = staleRound
          ? "已核实电脑未收到上次提交，但空间已进入新一轮，禁止按旧单号重试，可放弃旧单后重新发送。"
          : "已核实电脑未收到上次提交，且当前设备已失去发言权限。";
        retBtn.hidden = true;
        retBtn.disabled = true;
      } else if (op.serverCancelUnsupported) {
        $("#pending-op-msg").textContent = "电脑端版本暂不支持服务端作废旧单，为防迟到提交重复派单，请保留原单号重试或继续核实。";
        retBtn.hidden = false;
        retBtn.disabled = false;
      } else {
        $("#pending-op-msg").textContent = "已核实电脑尚未收到上次提交（原单号已保留），可按原单号重试或放弃旧单另发。";
        retBtn.hidden = false;
        retBtn.disabled = false;
      }
      chkBtn.hidden = true;
      chkBtn.disabled = true;
      dropBtn.hidden = Boolean(op.serverCancelUnsupported);
      dropBtn.disabled = Boolean(op.serverCancelUnsupported);
    } else if (stillInFlight) {
      // 原请求仍在传输中：允许编辑新草稿和反复查询，但严禁放弃旧单换号！
      $("#pending-op-msg").textContent = "原请求仍在网络传输中，暂未收到电脑回执（可编辑新草稿或点击查询；传输结束前禁止放弃旧单换号以防重复派单）。";
      chkBtn.hidden = false;
      chkBtn.disabled = false;
      retBtn.hidden = true;
      retBtn.disabled = true;
      dropBtn.hidden = true;
      dropBtn.disabled = true;
    } else {
      // unconfirmed：结果未知时必须先查原单，禁止直接放弃另发导致重复派单！
      $("#pending-op-msg").textContent = "上次提交尚未收到电脑回执（已保留原单号，须先核实是否送达，未确认前禁止放弃另发）。";
      chkBtn.hidden = false;
      chkBtn.disabled = false;
      retBtn.hidden = true;
      retBtn.disabled = true;
      dropBtn.hidden = true;
      dropBtn.disabled = true;
    }
  }

  function updateJumpLatestBtn(rid) {
    const btn = $("#btn-jump-latest");
    const txt = $("#btn-jump-latest-txt");
    const r = rid ? st.rooms.get(rid) : null;
    if (!btn || !txt) return;
    if (!r || r.atBottom || st.nav !== "chat") {
      btn.hidden = true;
      return;
    }
    btn.hidden = false;
    txt.textContent = r.unseenNewCount > 0 ? `新增 ${r.unseenNewCount} 条 · 回到最新` : "回到最新";
  }

  // ==================== Level 2：微信群聊风格对话渲染 ====================
  function renderRoom(rid, page = "") {
    const r = st.rooms.get(rid);
    if (!r || !r.info) return;
    const info = r.info;
    const room = info.room;
    const caps = getRoomCaps(rid);
    $("#empty-stage").hidden = true;
    $("#room-stage").hidden = false;

    const mems = info.members || [];
    $("#room-name").textContent = room.name + (mems.length ? `(${mems.length})` : "");
    const modeBadge = $("#room-mode-badge");
    if (modeBadge) {
      modeBadge.hidden = !room.modeName;
      modeBadge.textContent = room.modeName || "";
    }
    const activeLps = info.liveProgress || [];
    if (activeLps.length) {
      $("#room-status").textContent = `${activeLps.map((x) => x.agentName).slice(0, 2).join("、")} 执行中…`;
    } else {
      const statusBits = [`第 ${room.round} 轮`, room.discussing ? "讨论中" : "自由执行"];
      if (room.status === "done") statusBits.push("已完成");
      if (room.paused) statusBits.push("已暂停");
      if (room.globalPaused) statusBits.push("全局熔断中");
      if (room.locked) statusBits.push(`终稿锁定 #${room.finalDeliverySeq}`);
      $("#room-status").textContent = statusBits.join(" · ");
    }

    // 轻量条件状态微条（自由执行且正常态时完全隐藏，零噪音）
    const stBar = $("#room-state-bar");
    const stTxt = $("#room-state-text");
    const stAct = $("#room-state-action");
    if (stBar && stTxt && stAct) {
      if (room.globalPaused) {
        stBar.hidden = false;
        stTxt.textContent = "全局总熔断已开启，所有空间暂停派发";
        stAct.hidden = true;
      } else if (room.paused) {
        stBar.hidden = false;
        stTxt.textContent = "当前空间已暂停派发";
        stAct.hidden = !caps.has("control");
        stAct.textContent = "恢复空间";
        stAct.onclick = () => $("#btn-control").click();
      } else if (room.locked || room.status === "ended") {
        stBar.hidden = false;
        stTxt.textContent = room.locked ? `终稿已锁定（#${room.finalDeliverySeq}）` : "本轮协作已结束";
        stAct.hidden = !caps.has("control");
        stAct.textContent = "开启新一轮";
        stAct.onclick = () => $("#btn-reopen").click();
      } else if (room.discussing) {
        stBar.hidden = false;
        stTxt.textContent = "讨论阶段 · 成员可互 @ 讨论，不提前改文件";
        stAct.hidden = !(caps.has("control") && caps.has("dispatch"));
        stAct.textContent = "结束讨论开干 ›";
        stAct.onclick = () => $("#btn-discussion").click();
      } else {
        stBar.hidden = true;
      }
    }

    const btnCtrl = $("#btn-control");
    if (btnCtrl) { btnCtrl.hidden = !caps.has("control"); btnCtrl.textContent = room.paused ? "恢复空间" : "暂停空间"; }
    if ($("#btn-export")) $("#btn-export").hidden = !caps.has("download");
    if ($("#btn-room-edit")) $("#btn-room-edit").hidden = !caps.has("control");
    if ($("#btn-discussion")) {
      $("#btn-discussion").hidden = !(caps.has("control") && !room.locked && room.status !== "ended");
      $("#btn-discussion").disabled = room.discussing && !caps.has("dispatch");
    }
    if ($("#btn-reopen")) $("#btn-reopen").hidden = !(caps.has("control") && (room.locked || room.status === "ended"));

    // 置顶消息横条
    const pinBar = $("#pinned-bar");
    if (pinBar) {
      const pinnedMsgs = r.messages.filter((m) => m.pinned);
      pinBar.hidden = !pinnedMsgs.length;
      if (pinnedMsgs.length) {
        pinBar.innerHTML = `<span class="pin-label">置顶(${pinnedMsgs.length})</span>` + pinnedMsgs.slice(-3).map((pm) =>
          `<button type="button" class="text-link-btn sm-link flex-fixed" data-jump-msg="${esc(pm.id)}">#${pm.seq} ${esc((pm.text || "").slice(0, 16))}</button>`
        ).join("");
      }
    }

    // A path can change between deliveries. Only the submission ties a snapshot to its message.
    const chatCatalog = info.catalogDeferred ? st.artCache.get(rid)?.catalog : info;
    if (!r._fileIndex || r._fileIndex.catalog !== chatCatalog) {
      const byMessage = new Map(), bySeq = new Map(), byRound = new Map();
      for (const rd of (chatCatalog?.rounds || [])) {
        const id = rd.messageId || rd.message;
        if (id) byRound.set(id, rd);
        else if (rd.seq != null) bySeq.set(Number(rd.seq), rd);
      }
      for (const art of (chatCatalog?.artifacts || [])) {
        for (const v of (art.versions || [])) {
          if (!art.id || !v.id) continue;
          for (const s of (v.submissions || [])) {
            const mid = s.messageId;
            if (!mid) continue;
            const rd = byRound.get(mid);
            const job = rd?.jobId || rd?.job;
            if (job && s.jobId && s.jobId !== job) continue;
            if (!byMessage.has(mid)) byMessage.set(mid, new Map());
            byMessage.get(mid).set(v.id, { artId: art.id, vid: v.id, art, size: v.size, digest: v.sha256 });
          }
        }
      }
      // Constant-time on normal progress pulses. Compute a rendering stamp once per fetched catalog.
      const stamp = JSON.stringify([
        (chatCatalog?.rounds || []).map(rd => [rd.messageId || rd.message || rd.seq, rd.jobId || rd.job, rd.files]),
        [...byMessage].map(([mid, files]) => [mid, [...files.values()].map(v =>
          [v.vid, v.art.currentVersionId, v.art.path, v.art.displayTitle, v.digest, v.size])]),
      ]);
      const generation = r._fileIndex?.stamp === stamp ? r._fileIndex.generation : (r._fileIndex?.generation || 0) + 1;
      r._fileIndex = { catalog: chatCatalog, byMessage, bySeq, byRound, stamp, generation };
    }
    const { byMessage, byRound, bySeq } = r._fileIndex;

    const chatPane = $("#chat-view");
    const oldH = chatPane.scrollHeight;
    const oldTop = chatPane.scrollTop;
    const prevMaxSeq = r.lastMsgSeq || 0;
    const newMaxSeq = r.messages.length ? Number(r.messages[r.messages.length - 1].seq || 0) : 0;
    if (page !== "before" && prevMaxSeq > 0 && newMaxSeq > prevMaxSeq && !r.atBottom) {
      const added = r.messages.filter((m) => Number(m.seq || 0) > prevMaxSeq).length;
      r.unseenNewCount = (r.unseenNewCount || 0) + added;
    }
    r.lastMsgSeq = Math.max(prevMaxSeq, newMaxSeq);

    setIfDiff($("#btn-older"), "hidden", !r.older);
    const starter = (!r.messages.length || (r.messages[0].seq===1 && r.messages.every(m=>m.authorType==="system")))
      && !r.older && !room.paused && !room.globalPaused && !room.locked && room.status!=="ended"
      && caps.has("write") && caps.has("dispatch")
      ? (mems.find(m=>m.isLead) || mems.find(m=>m.mode!=="unconfirmed")) : null;
    const cardMap = r.taskCards || {};
    const cardSig = r.messages.map((m) => {
      const c = cardMap[m.id];
      return c ? `${m.id}:${c.revision}:${(c.tasks || []).map((t) => `${t.jobId}:${t.revision}:${t.execution?.step || ""}`).join(",")}` : "";
    }).filter(Boolean).join("|");
    const msgSig = [
      starter ? JSON.stringify([starter.id,starter.name,starter.mode,starter.isLead]) : "",
      rid, room.locked ? 1 : 0, caps.has("write") ? 1 : 0, caps.has("dispatch") ? 1 : 0, caps.has("decide") ? 1 : 0, caps.has("control") ? 1 : 0, caps.has("download") ? 1 : 0,
      r.epoch, r.history, r.messages.length, r._fileIndex.generation, cardSig,
      r.messages.map((m) => `${m.id}:${m.seq}:${m.pinned ? 1 : 0}:${m.hasThought ? 1 : 0}:${m.text?.length || 0}:${m.routing ? JSON.stringify(m.routing) : ""}`).join("|"),
    ].join("#");

    if (r._msgSig !== msgSig) {
      const prevActive = document.activeElement;
      const keepEntryFocus = prevActive === $("#entry");
      const prevSelStart = keepEntryFocus ? prevActive.selectionStart : null;
      const prevSelEnd = keepEntryFocus ? prevActive.selectionEnd : null;
      r._msgSig = msgSig;
      const renderInlineDeliverables = (m) => {
        if (m.authorType === "system") return "";
        const rd = byRound.get(m.id) || bySeq.get(Number(m.seq)) || null;
        const rdJob = rd?.jobId || rd?.job || "";
        const bound = [...(byMessage.get(m.id)?.values() || [])];
        const retained = bound.filter(x => x.art.dirId !== "@delivery");
        const keyOf = f => `${f.dirId || ""}|${String(f.path || "").replaceAll("\\", "/").toLowerCase()}`;
        const seenKeys = new Set(retained.map(x => keyOf(x.art)));
        const cards = [];
        for (const f of (rd?.files || [])) {
          const k = keyOf(f);
          if (seenKeys.has(k)) continue;
          seenKeys.add(k);
          const bInfo = fileBadgeInfo(f.path, false);
          const tag = f.status === "missing" ? "原件已移走或未找到" :
            f.status === "ambiguous" ? "多个同名文件，请在电脑确认" : "当前工作原件 · 未绑定本条消息";
          const acts = [];
          if (f.dirId && f.path && f.status !== "missing" && f.status !== "ambiguous") {
            acts.push(`<button type="button" data-preview-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">在线预览</button>`);
            if (caps.has("download")) {
              if (NATIVE?.openExternalFile) acts.push(`<button type="button" data-open-ws="${esc(rid)}|${esc(f.dirId)}|${esc(f.path)}">用WPS打开</button>`);
              else {
                const dlQ = new URLSearchParams({ dirId: f.dirId, path: f.path }).toString();
                acts.push(`<a class="btn-link" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/workspace-file/download?${dlQ}" target="_blank" rel="noopener">下载原件</a>`);
              }
            }
            if (caps.has("write")) {
              acts.push(`<button type="button" data-register-ws="${esc(rid)}|${esc(f.dirId)}|${esc(rdJob)}|${esc(m.id)}|${esc(f.path)}">核对并留存</button>`);
            }
          }
          cards.push(
            `<div class="wx-file-card">` +
              `<div class="wx-file-top">` +
                `<div class="wx-file-meta"><div class="wx-file-title">${esc(f.path)}</div>` +
                `<div class="wx-file-sub">${f.size ? esc(fmtSize(f.size)) + " · " : ""}${tag}</div></div>` +
                `<span class="wx-file-badge ${bInfo.cls}">${esc(bInfo.lbl)}</span>` +
              `</div>` +
              (acts.length ? `<div class="wx-file-acts">${acts.join("")}</div>` : "") +
            `</div>`
          );
        }
        for (const ma of retained) {
          const historical = ma.art.currentVersionId && ma.vid !== ma.art.currentVersionId;
          const bInfo = fileBadgeInfo(ma.art.path, false);
          const acts = [`<button type="button" data-preview-art="${esc(rid)}:${esc(ma.vid)}:${esc(ma.artId)}">看稿核审</button>`];
          if (caps.has("download")) {
            if (NATIVE?.openExternalFile) acts.push(`<button type="button" data-download-art="${esc(rid)}:${esc(ma.vid)}:${esc(ma.art.path)}">用WPS打开</button>`);
            else acts.push(`<a class="btn-link" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(ma.vid)}" target="_blank" rel="noopener">下载</a>`);
          }
          cards.push(
            `<div class="wx-file-card">` +
              `<div class="wx-file-top">` +
                `<div class="wx-file-meta"><div class="wx-file-title">${esc(ma.art.displayTitle || ma.art.path)}</div>` +
                `<div class="wx-file-sub">${ma.size != null ? esc(fmtSize(ma.size)) + " · " : ""}${historical ? "本轮留存 · 历史版" : "本轮留存"}${ma.digest ? " · " + esc(ma.digest.slice(0, 8)) : ""}</div></div>` +
                `<span class="wx-file-badge ${bInfo.cls}">${esc(bInfo.lbl)}</span>` +
              `</div>` +
              `<div class="wx-file-acts">${acts.join("")}</div>` +
            `</div>`
          );
        }
        for (const delRef of bound.filter(x => x.art.dirId === "@delivery")) {
          cards.push(
            `<div class="wx-file-card">` +
              `<div class="wx-file-top">` +
                `<div class="wx-file-meta"><div class="wx-file-title">本轮交付正文快照</div><div class="wx-file-sub">交付正文 · ${esc(m.authorName || "")}</div></div>` +
                `<span class="wx-file-badge txt">正文</span>` +
              `</div>` +
              `<div class="wx-file-acts"><button type="button" data-preview-art="${esc(rid)}:${esc(delRef.vid)}:${esc(delRef.artId)}">查看交付正文</button></div>` +
            `</div>`
          );
        }
        return cards.length ? `<div class="deliverable-box">${cards.join("")}</div>` : "";
      };

      const moreDotsSvg = '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><circle cx="6" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="18" cy="12" r="1.6"/></svg>';

      $("#messages-list").innerHTML = r.messages.length ? r.messages.map((m) => {
        const cls = m.authorType === "human" ? "human" : m.authorType === "system" ? "system" : "agent";
        if (cls === "system") {
          return `<li class="msg system" id="m-${esc(m.id)}"><div class="msg-col"><div class="msg-body">${esc(m.text)}</div></div></li>`;
        }
        const rt = m.routing || null;
        let rtSimple = "";
        let rtActionHtml = "";
        if (rt) {
          if ((rt.dispatched || []).length) {
            rtSimple = `<div class="routing-note-inline">派单记录 ${rt.dispatched.map((x) => esc(AgentChatWorkspace.receipt(x))).join("、")}</div>`;
          } else if (m.authorType === "human" && rt.note === "no_default_lead") {
            rtSimple = `<div class="routing-note-inline">本条仅保存，未指定唯一牵头人（请在电脑端指定牵头或直接 @ 成员）</div>`;
          }
          const lines = [];
          // 拦截（如达到讨论/接力跳数上限）支持直接放行，绝不藏进长按！
          for (const b of (rt.blocked || [])) {
            const relBtn = (b.canRelease && caps.has("dispatch") && b.agentId)
              ? `<button type="button" class="sm-btn primary" data-supplement="${esc(m.id)}:${esc(b.agentId)}">放行继续 ${esc(b.name || "")}</button>`
              : "";
            lines.push(`<div class="meta">${esc(b.name || "")}：${esc(b.reason || "未派发")}</div>${relBtn ? `<div class="row-gap">${relBtn}</div>` : ""}`);
          }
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
              : (!caps.has("dispatch") ? '<span class="meta">（无派单权限，请在电脑端授权）</span>' : "");
            lines.push(`<div>未匹配点名：${uTxt}</div><div class="row-gap">${supBtns}</div>`);
          }
          if (rt.finalIntent === "final_candidate" && !room.locked) {
            lines.push(`<div class="row-gap"><span class="meta">候选终稿（未自动锁群）</span>` +
              (caps.has("decide")
                ? `<button type="button" class="sm-btn primary" data-final-preview="${esc(m.id)}">核对并确认终稿…</button>`
                : '<span class="meta">需拍板权限</span>') + `</div>`);
          }
          if (lines.length) rtActionHtml = `<div class="routing-box">${lines.join("")}</div>`;
        }

        const delivHtml = renderInlineDeliverables(m);
        const mCard = cardMap[m.id];
        let taskCardHtml = "";
        if (mCard && Array.isArray(mCard.tasks) && mCard.tasks.length) {
          const sum = mCard.summary || {};
          const open = st.expandedTaskCards.has(m.id);
          const owners = mCard.tasks.map((t) => esc(t.agentName || t.agentId)).join("、");
          const partialLine = sum.partialFailure && (sum.failedMembers || []).length
            ? `<div class="mtc-err">⚠ 部分失败：${sum.failedMembers.map((fm) => esc(fm.agentName || fm.agentId)).join("、")}</div>` : "";
          const rows = mCard.tasks.map((t) => {
            const stage = t.delivery?.label || t.execution?.label || t.label || "未核实";
            const blks = (t.blockers || []).map((b) => `<span class="badge warn">${esc(b.label)}</span>`).join("");
            const revBits = [];
            if (t.review?.decisionReceived) revBits.push('<span class="badge ok">已收到决定</span>');
            if (t.review?.downstreamStarted) revBits.push('<span class="badge run">下游已开工</span>');
            const stepTxt = t.execution?.step ? `<div class="meta">${esc(t.execution.step)}</div>` : "";
            const notReady = t.delivery?.tier === "awaiting_files" ? '<div class="mtc-err">缺必交文件 · 不可交付</div>' : "";
            return `<div class="mtc-row">` +
              `<div class="row-gap row-between"><strong>${esc(t.agentName || t.agentId)}</strong><span class="badges"><span class="badge">${esc(stage)}</span>${blks}${revBits.join("")}</span></div>` +
              (t.diagnosis ? `<div class="mtc-err">${esc(t.diagnosis.title)}</div>` : "") +
              `${notReady}${stepTxt}` +
              `<div class="row-gap"><button type="button" class="sm-btn" data-open-job="${esc(rid)}:${esc(t.jobId)}">原单详情</button></div>` +
            `</div>`;
          }).join("");
          const detRows = mCard.tasks.map((t) => {
            const atts = (t.attempts || []).map((a) => `<li>${esc(a.status)} · ${esc(a.id)}${a.reason ? " · " + esc(a.reason) : ""}</li>`).join("");
            const relBtn = t.resultMessage
              ? `<div><button type="button" class="text-link-btn sm-link" data-jump-msg="${esc(t.resultMessage.id)}">关联回复 #${Number(t.resultMessage.seq || 0)}：${esc(t.resultMessage.preview || "")}</button></div>` : "";
            return `<div class="mtc-det-item"><div class="meta">${esc(t.agentName)} · ${esc(t.jobId)}</div>${relBtn}${atts ? `<ul class="mtc-atts">${atts}</ul>` : ""}</div>`;
          }).join("");
          taskCardHtml = `<div class="m-task-card" data-mtc-mid="${esc(m.id)}">` +
            `<div class="row-gap row-between">` +
              `<strong>任务卡 · ${owners}</strong>` +
              `<span class="badges"><span class="badge">${esc(sum.summaryLabel || "处理中")}</span>` +
              `${Number(mCard.todoCount || 0) ? `<span class="badge warn">待办 ${Number(mCard.todoCount)}</span>` : ""}` +
              `${Number(mCard.artifactCount || 0) ? `<span class="badge">成果 ${Number(mCard.artifactCount)}</span>` : ""}</span>` +
            `</div>${partialLine}${rows}` +
            `<button type="button" class="text-link-btn sm-link" data-toggle-mtc="${esc(m.id)}" aria-expanded="${open}">${open ? "收起尝试与关联" : "展开尝试与关联"}</button>` +
            `<div class="mtc-details" ${open ? "" : "hidden"}>${detRows}</div>` +
          `</div>`;
        }
        const avBtn = cls === "agent"
          ? `<button type="button" class="msg-av ${avColor(m.authorName)}" data-open-member="${esc(rid)}:${esc(m.authorId || "")}" aria-label="查看成员 ${esc(m.authorName)}">${esc(avChar(m.authorName))}</button>`
          : `<span class="msg-av" aria-hidden="true">${esc(avChar(st.device?.label || "我"))}</span>`;

        return `<li class="msg ${cls}" id="m-${esc(m.id)}" data-msg-id="${esc(m.id)}">` +
          avBtn +
          `<div class="msg-col">` +
            `<div class="msg-head"><strong>${m.pinned ? "[置顶] " : ""}${esc(m.authorName)}</strong><span>#${m.seq}</span><span>${esc(fmtDate(m.ts))}</span></div>` +
            `<div class="msg-bubble-wrap">` +
              `<div class="msg-body" data-msg-bubble="${esc(m.id)}">${esc(m.text)}</div>` +
              `<button type="button" class="msg-more-btn" data-msg-menu="${esc(m.id)}" aria-label="消息操作">${moreDotsSvg}</button>` +
            `</div>` +
            `${delivHtml}${rtSimple}${rtActionHtml}${taskCardHtml}` +
          `</div></li>`;
      }).join("") : (starter ? "" : '<li class="wx-empty">此空间暂无消息。</li>');
      if (starter) {
        const hint = starter.mode==="unconfirmed" ? "请先在电脑端为成员选择接入方式" :
          `<button type="button" class="sm-btn primary" data-first-job="${esc(starter.id)}" data-space-id="${esc(rid)}">点名${starter.isLead?"牵头人 ":""}${esc(starter.name)}</button>
             <p>填好目标和交付要求，再点发送。</p>`;
        $("#messages-list").insertAdjacentHTML("beforeend",'<li class="wx-empty wx-start-job">'+hint+'</li>');
      }

      if (page === "before") {
        chatPane.scrollTop = oldTop + chatPane.scrollHeight - oldH;
      } else if (page === "reset") {
        if (r.atBottom === false) {
          chatPane.scrollTop = r.scrollTop;
        } else {
          r.atBottom = true;
          r.unseenNewCount = 0;
          chatPane.scrollTop = chatPane.scrollHeight;
        }
      } else if (r.atBottom) {
        chatPane.scrollTop = chatPane.scrollHeight;
      } else {
        chatPane.scrollTop = oldTop;
      }
      if (keepEntryFocus && document.activeElement !== $("#entry")) {
        $("#entry")?.focus({ preventScroll: true });
        if (prevSelStart != null && prevSelEnd != null) {
          try { $("#entry")?.setSelectionRange(prevSelStart, prevSelEnd); } catch (_) {}
        }
      }
      updateJumpLatestBtn(rid);
    }

    // 实时执行进度（前台 1 秒计时原地更新，绝不重建消息）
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
        return `<div class="lp-card"><div class="lp-head"><span class="spin-sm" aria-hidden="true"></span><strong>${esc(lp.agentName)}</strong>` +
          `<span>· ${esc(lp.phase || "执行中")} ·</span>` +
          `<span class="lp-sec" data-lp-start="${startMs}" data-lp-base="${Number(lp.elapsedSec || 0)}" data-lp-at="${r.lastSyncLocal || Date.now()}">${esc(fmtElapsed(sec))}</span></div>` +
          `<div class="meta">${esc(lp.step || "正在处理…")}</div></div>`;
      }).join("");
      if (r.atBottom && lps.length) chatPane.scrollTop = chatPane.scrollHeight;
    }

    // 输入区（先判待核回执 -> 再判发送权限 -> 保留有字时加附件和调模型；IME 组合态绝不扰动输入属性）
    const blocked = st.roomLoading || room.paused || room.globalPaused || room.locked || room.status === "ended";
    const wantComposerHidden = !caps.has("write");
    updateMobileKit();
    const wantReadOnly = st.roomLoading || Boolean(r.pendingOp?.busy);
    if (!st.entryComposing || wantComposerHidden || wantReadOnly) {
      setIfDiff($("#composer"), "hidden", wantComposerHidden);
      setIfDiff($("#btn-upload"), "hidden", !caps.has("upload"));
      setIfDiff($("#btn-upload"), "disabled", st.roomLoading || !caps.has("upload"));
      setIfDiff($("#entry"), "readOnly", wantReadOnly);
      const sendDisabled = st.roomLoading || Boolean(r.pendingOp?.busy) || (!r.pendingOp && blocked);
      setIfDiff($("#btn-send"), "disabled", sendDisabled);
      const stillInFlight = Boolean(r.pendingOp && isOpInFlight(rid, r.pendingOp.body?.operationId));
      const opConfirmedMissing = Boolean(!stillInFlight && r.pendingOp?.checkedMissing && r.pendingOp?.checkedInSession && !r.pendingOp?.busy && r.pendingOp?.phase === "missing");
      const opPhase = r.pendingOp?.busy
        ? (r.pendingOp.phase === "checking" ? "checking" : r.pendingOp.phase === "cancelling" ? "cancelling" : "sending")
        : (opConfirmedMissing ? "missing" : (r.pendingOp ? "unconfirmed" : ""));
      const sendLabel = st.roomLoading
        ? "切换中…"
        : (opPhase === "sending" ? "发送中…"
          : opPhase === "checking" ? "核实中…"
          : opPhase === "cancelling" ? "作废中…"
          : opPhase === "missing" ? "按原单号重试"
          : opPhase === "unconfirmed" ? "查上次提交结果" : "发送");
      setIfDiff($("#btn-send"), "textContent", sendLabel);

      if ($("#pref-model")) {
        setIfDiff($("#pref-model"), "disabled", st.roomLoading || !caps.has("control"));
        setIfDiff($("#pref-model"), "placeholder", caps.has("control") ? "仅填电脑端已批准模型（留空默认）" : "需控场权限方可指定模型");
      }
      if ($("#pref-effort")) {
        setIfDiff($("#pref-effort"), "disabled", st.roomLoading || !caps.has("control"));
      }
      applyRoomComposerToDom(rid);
      renderPendingOpBar(rid);

      const sel = $("#mention-select");
      setIfDiff(sel, "disabled", !caps.has("dispatch") || blocked);
      const quickBar = $("#quick-at-bar");
      const membersSig = mems.map((m) => `${m.name}:${m.mode}`).join("|");
      if (r._membersSig !== membersSig) {
        r._membersSig = membersSig;
        const curVal = sel.value;
        sel.innerHTML = '<option value="">@ 选择成员…</option>' + mems.map((m) =>
          `<option value="${esc(m.name)}">${esc(m.name)} (${esc(MODE_LBL[m.mode] || m.mode)})</option>`
        ).join("");
        sel.value = curVal;
        if (quickBar) {
          quickBar.innerHTML = mems.map((m) =>
            `<button type="button" class="at-chip" data-quick-at="${esc(m.name)}">@${esc(m.name)}</button>`
          ).join("");
        }
      }
      if (quickBar && (!caps.has("dispatch") || blocked || !mems.length)) {
        setIfDiff(quickBar, "hidden", true);
      }
    } else {
      st.deferredRenderRid = rid;
    }

    // 同步近期派单回执（供待办 -> 执行中子项展示）
    const jobsUl = $("#jobs-list");
    if (jobsUl) {
      jobsUl.innerHTML = (info.jobs || []).length ? info.jobs.map((j) => {
        const mText = j.model ? `${j.modelSource === "runtime" ? "运行回报 " : "配置 "}${j.model}` : "模型未核实";
        const deskTag = j.needsDesktop ? '<span class="badge warn">待电脑操作</span>' : "";
        const stCls = j.group === "attention" ? "warn" : j.status === "completed" ? "" : "run";
        return `<li class="wx-item"><div class="row-gap row-between"><strong>${esc(j.agentName)} · #${j.triggerSeq}</strong><span class="badges"><span class="badge ${stCls}">${esc(j.label)}</span>${deskTag}</span></div>` +
          `<div class="meta">${esc(MODE_LBL[j.mode] || j.mode)} · ${esc(mText)} · ${esc(fmtDate(j.updatedAt))}</div>` +
          (j.step || j.reason ? `<div class="meta">${esc(j.step || j.reason)}</div>` : "") +
          `<div class="row-gap"><button type="button" class="sm-btn" data-open-job="${esc(rid)}:${esc(j.jobId)}">查看回执与操作</button></div></li>`;
      }).join("") : '<li class="wx-empty">当前空间暂无近期派单。</li>';
    }

    if (st.todoRoomId === rid) renderTodoRoomTasks(rid);
    // Rendering a draft or progress timer must never overwrite a newer catalog or reset its age.
    if (st.nav === "artifacts" || st.layout === "triple") renderArtifactsTab();
  }

  function ensureRoomState(rid) {
    if (!st.rooms.has(rid)) {
      const bk = loadRoomBackup(rid);
      // 任何从本地存储恢复的待核单（含旧版留下的 missing）在本次打开时一律按 unconfirmed 重查电脑！
      const pending = bk?.pendingOp ? {
        ...bk.pendingOp,
        busy: false,
        checkedMissing: false,
        checkedInSession: false,
        phase: "unconfirmed",
        attemptToken: 0,
        inFlightEpoch: 0,
      } : null;
      const uploads = normalizePendingUploads(bk);
      st.rooms.set(rid, {
        messages: [], older: false, epoch: "", history: 0, stateVersion: 0, info: null, taskCards: {},
        draft: bk?.draft || "",
        handoffVersion: bk?.handoffVersion || "",
        draftRev: Number(bk?.draftRev || 0),
        prefs: normalizePrefs(bk?.prefs),
        evidence: Array.isArray(bk?.evidence?.refs) && bk.evidence.refs.length &&
          bk.evidence.refs.every(x=>Number.isSafeInteger(x?.seq) && typeof x.id==="string")
          ? bk.evidence : null,
        replyTo: bk?.replyTo || null,
        pendingOp: pending,
        taskDraft: String(bk?.taskDraft || ""),
        pendingTask: bk?.pendingTask?.operationId ? bk.pendingTask : null,
        pendingUploads: uploads,
        pendingUpload: uploads.length ? { ...uploads[uploads.length - 1] } : null,
        approvedModels: [],
        modelError: "",
        lastConfirmedText: "",
        lastConfirmedAt: 0,
        scrollTop: 0,
        atBottom: true,
        unseenNewCount: 0,
        lastMsgSeq: 0,
      });
    }
    return st.rooms.get(rid);
  }

  function inFlightOpKey(rid, oid, devId = st.device?.id || "") {
    return `${devId}|${rid}|${oid}`;
  }

  function isOpInFlight(rid, oid) {
    if (!st.device?.id || !rid || !oid) return false;
    return (st.inFlightSubmitOps.get(inFlightOpKey(rid, oid)) || 0) > 0;
  }

  function beginInFlightSubmit(meta) {
    if (!meta?.myDeviceId || !meta?.myRoomId || !meta?.myOpId) return;
    const k = inFlightOpKey(meta.myRoomId, meta.myOpId, meta.myDeviceId);
    st.inFlightSubmitOps.set(k, (st.inFlightSubmitOps.get(k) || 0) + 1);
  }

  function endInFlightSubmit(meta) {
    if (!meta?.myDeviceId || !meta?.myRoomId || !meta?.myOpId) return;
    const k = inFlightOpKey(meta.myRoomId, meta.myOpId, meta.myDeviceId);
    const n = (st.inFlightSubmitOps.get(k) || 0) - 1;
    if (n <= 0) st.inFlightSubmitOps.delete(k);
    else st.inFlightSubmitOps.set(k, n);
  }

  // 旧请求在权限刷新或超时后迟到返回：若仍属同一设备、同一会话、同一操作号且空间仍具授权，立即触发当前会话权威再核实，绝不覆盖新单或恢复已撤权内容！
  function onStaleSubmitSettled(rid, meta, { succeeded = false } = {}) {
    if (!meta || !st.device || st.device.id !== meta.myDeviceId) return;
    if (st.sessionEpoch !== meta.mySessionEpoch) return;
    if (!hasSpace(rid)) return;
    const curR = st.rooms.get(rid);
    const op = curR?.pendingOp;
    if (!op || op.body?.operationId !== meta.myOpId) return;
    if (succeeded) {
      if (op.busy) {
        op.recheckRequested = true;
      } else {
        reconcilePendingOp(rid, { autoOnly: true });
      }
      return;
    }
    if (rid === st.selectedRoom) renderRoom(rid);
  }

  // 按错误码与当前授权分流 HTTP 403：明确模型拒收绝不误判撤权也不丢草稿；真正撤权立即清场；授权不明先遮蔽再复核！
  async function handleRoomForbidden(rid, err, { clearPendingOp = false, fromUpload = false } = {}) {
    const code = String(err?.code || "").trim();
    const r = st.rooms.get(rid);

    if (code === "model_not_approved") {
      if (r) {
        if (clearPendingOp) r.pendingOp = null;
        if (Array.isArray(err?.data?.approvedModels)) r.approvedModels = err.data.approvedModels;
        r.modelError = err?.message || "所填模型未获电脑端批准，请改用已批准模型或恢复默认。";
        saveRoomBackup(rid);
      }
      showNotice(err?.message || "模型未获电脑端批准，请改用已批准模型或恢复默认。");
      if (rid === st.selectedRoom) {
        renderRoom(rid);
        if ($("#composer-drawer")) $("#composer-drawer").hidden = false;
        if ($("#prefs-panel")) $("#prefs-panel").hidden = false;
        if ($("#composer-more-btn")) $("#composer-more-btn").setAttribute("aria-expanded", "true");
        renderApprovedModels(rid);
        const inp = $("#pref-model");
        if (inp && !inp.disabled) {
          try { inp.focus(); inp.select(); } catch (_) {}
        }
      }
      return "model_not_approved";
    }

    if (code === "no_access" && err?.data?.scope !== "capability") {
      purgeSpaceData(rid, err?.message || "该空间的手机权限已变更或撤回。");
      await loadOverview();
      return "revoked";
    }

    if (code === "no_capability" || code === "upload_forbidden" || (code === "no_access" && err?.data?.scope === "capability")) {
      if (r && clearPendingOp) {
        r.pendingOp = null;
        saveRoomBackup(rid);
      }
      showNotice(err?.message || "当前设备缺少该操作所需权限");
      try { await loadOverview(); } catch (e) { handleError(e); return "capability"; }
      if (hasSpace(rid) && rid === st.selectedRoom) {
        renderRoom(rid);
        await syncRoom(rid);
      }
      return "capability";
    }

    // 授权不明的 403：先遮蔽当前房间画面（不提前删本地草稿），再向电脑复核当前授权！
    if (st.sheetRoomId === rid) closeSheet(true);
    if (rid === st.selectedRoom) {
      st.roomLoading = true;
      renderRoomSwitching(rid, "正在向电脑复核该空间权限…");
    }
    try {
      await loadOverview();
    } catch (e) {
      handleError(e);
      return "unknown_403";
    }
    if (!hasSpace(rid)) {
      return "revoked";
    }
    if (r && clearPendingOp) {
      r.pendingOp = null;
      saveRoomBackup(rid);
    }
    showNotice(err?.message || (fromUpload ? "上传被电脑端拒绝" : "请求被电脑端拒绝，请核对权限后重试"));
    if (rid === st.selectedRoom) {
      await syncRoom(rid);
    }
    return "verified_allowed";
  }

  function isSamePendingAttempt(rid, meta) {
    if (!meta || !st.device || st.device.id !== meta.myDeviceId) return false;
    if (st.sessionEpoch !== meta.mySessionEpoch) return false;
    if (!hasSpace(rid)) return false;
    const curR = st.rooms.get(rid);
    const op = curR?.pendingOp;
    if (!op || op.body?.operationId !== meta.myOpId) return false;
    if (op.attemptToken !== meta.token) return false;
    return true;
  }

  // 首发与原单重试共用提交前持久化步骤：先作废旧 missing 结论并同步落盘为 unconfirmed，失败则拒绝静默进入易重派状态！
  function prepareAndPersistPendingSubmit(rid, opObj) {
    const r = st.rooms.get(rid);
    if (!r || !opObj || !opObj.body?.operationId) return null;
    const token = ++st.opAttemptSeq;
    const myEpoch = st.authEpoch;
    const mySessionEpoch = st.sessionEpoch;
    const myDeviceId = st.device?.id || "";
    const prevOp = r.pendingOp;
    const prevSnapshot = prevOp ? {
      busy: prevOp.busy,
      phase: prevOp.phase,
      checkedMissing: prevOp.checkedMissing,
      checkedInSession: prevOp.checkedInSession,
      attemptToken: prevOp.attemptToken,
      inFlightEpoch: prevOp.inFlightEpoch,
    } : null;
    opObj.busy = true;
    opObj.phase = "sending";
    opObj.checkedMissing = false;
    opObj.checkedInSession = false;
    opObj.attemptToken = token;
    opObj.inFlightEpoch = myEpoch;
    r.pendingOp = opObj;
    const persisted = saveRoomBackup(rid);
    if (!persisted) {
      if (prevOp && prevOp === opObj && prevSnapshot) {
        Object.assign(opObj, prevSnapshot);
      } else {
        r.pendingOp = prevOp || null;
      }
      showNotice("无法保存本机恢复记录（本地存储不可用或已满），为防止断网重复派单已暂停提交，请清理空间后重试。");
      if (rid === st.selectedRoom) renderRoom(rid);
      return null;
    }
    if (rid === st.selectedRoom) renderRoom(rid);
    return { token, myEpoch, mySessionEpoch, myDeviceId, myRoomId: rid, myOpId: opObj.body.operationId };
  }

  // 权限变化后逐空间恢复仍具授权空间的在途待核单：把旧权限世代的失效请求转为可核实状态并立即按当前授权重查原单！
  function recoverPendingOpsAfterRightsChange() {
    if (!st.device) return;
    const toReconcile = [];
    for (const [rid, r] of st.rooms.entries()) {
      if (!r?.pendingOp || !hasSpace(rid)) continue;
      const op = r.pendingOp;
      if (op.busy && op.inFlightEpoch && op.inFlightEpoch !== st.authEpoch) {
        op.busy = false;
        op.inFlightEpoch = 0;
        op.checkedMissing = false;
        op.checkedInSession = false;
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq; // 作废旧请求回调，防晚回执覆盖新状态
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        toReconcile.push(rid);
      }
    }
    for (const rid of toReconcile) {
      reconcilePendingOp(rid, { autoOnly: true, afterRightsChange: true });
    }
  }

  // 仅当草稿未被用户在提交后改写时，才清理已送达的原提交快照（绝不误删新草稿！）
  function clearSubmittedDraftIfUnchanged(rid, pending) {
    const r = st.rooms.get(rid);
    if (!r || !pending) return false;
    const sent = pending.body?.preferences;
    if (r.evidence && sent?.evidenceRefs &&
        JSON.stringify(sent.evidenceRefs)===JSON.stringify(r.evidence.refs) &&
        (!r.evidence.compact || sent.historyMode==="focus")) {
      r.evidence = null;
      if (rid===st.selectedRoom) renderPrefsSummary(rid);
    }
    const submittedText = String(pending.submittedText ?? pending.body?.text ?? "").trim();
    const curDraft = String(r.draft ?? "").trim();
    if (pending.body?.handoffVersion && r.handoffVersion===pending.body.handoffVersion &&
        curDraft===submittedText) r.handoffVersion="";
    const sameRev = (pending.submittedDraftRev == null) || (Number(r.draftRev || 0) === Number(pending.submittedDraftRev));
    const unchanged = sameRev && curDraft === submittedText;
    if (!unchanged) {
      saveRoomBackup(rid);
      return false;
    }
    r.draft = "";
    r.draftRev = (r.draftRev || 0) + 1;
    if (!pending.submittedReplyToId || r.replyTo?.id === pending.submittedReplyToId) {
      r.replyTo = null;
    }
    if (rid === st.selectedRoom) {
      if ($("#entry")) {
        $("#entry").value = "";
        $("#entry").style.height = "auto";
      }
      if ($("#reply-preview") && !r.replyTo) $("#reply-preview").hidden = true;
    }
    saveRoomBackup(rid);
    return true;
  }

  async function reconcilePendingOp(rid, { autoOnly = false, afterRightsChange = false, passive = false } = {}) {
    const r = st.rooms.get(rid);
    if (!r || !r.pendingOp || r.pendingOp.busy || !hasSpace(rid)) return;
    const meta = {
      token: ++st.opAttemptSeq,
      myEpoch: st.authEpoch,
      mySessionEpoch: st.sessionEpoch,
      myDeviceId: st.device?.id || "",
      myRoomId: rid,
      myOpId: r.pendingOp.body?.operationId,
    };
    r.pendingOp.busy = true;
    r.pendingOp.phase = "checking";
    r.pendingOp.attemptToken = meta.token;
    r.pendingOp.inFlightEpoch = meta.myEpoch;
    r.pendingOp.recheckRequested = false;
    if (rid === st.selectedRoom) renderRoom(rid);
    let triggerFollowupRecheck = false;
    try {
      const chk = await api(`/spaces/${rid}/operations/${encodeURIComponent(meta.myOpId)}`, undefined, { roomId: rid });
      if (!isSamePendingAttempt(rid, meta)) return;
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      // 若查单期间发生权限变更，但本空间仍在授权内，用当前授权重新核实，绝不卡死在忙态
      if (st.authEpoch !== meta.myEpoch) {
        op.busy = false;
        op.inFlightEpoch = 0;
        op.checkedMissing = false;
        op.checkedInSession = false;
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true, afterRightsChange: true });
        return;
      }
      if (chk.found) {
        const snap = curR.pendingOp;
        curR.pendingOp = null;
        curR.lastConfirmedText = String(snap.submittedText ?? snap.body?.text ?? "").trim();
        curR.lastConfirmedAt = Date.now();
        const cleared = clearSubmittedDraftIfUnchanged(rid, snap);
        showNotice(cleared
          ? "已核实回执：上次提交已到达电脑并生效，无需重发。"
          : "已核实前一条提交已到达电脑并生效，当前新草稿已完整保留。");
        if (rid === st.selectedRoom) {
          renderRoom(rid);
          await syncRoom(rid);
        }
        return;
      }
      if (chk.cancelled) {
        curR.pendingOp = null;
        saveRoomBackup(rid);
        if (!autoOnly) showNotice("已核实该旧单已在电脑端作废，当前草稿可直接重新发送。");
        if (rid === st.selectedRoom) renderRoom(rid);
        return;
      }
      const stillInFlight = isOpInFlight(rid, meta.myOpId);
      if (stillInFlight || afterRightsChange || passive) {
        // 原请求仍在途 / 权限刚变更 / 后台被动查单：绝不提前置 missing 开放弃单换号！
        op.checkedMissing = false;
        op.checkedInSession = false;
        op.busy = false;
        op.inFlightEpoch = 0;
        op.phase = "unconfirmed";
        saveRoomBackup(rid);
        if (!autoOnly && stillInFlight) {
          showNotice("原请求仍在网络传输中，暂未到达电脑；可编辑新草稿或稍后再查，传输结束前禁止放弃旧单换号。");
        }
        if (rid === st.selectedRoom) renderRoom(rid);
        return;
      }
      op.checkedMissing = true;
      op.checkedInSession = true;
      op.busy = false;
      op.inFlightEpoch = 0;
      op.phase = "missing";
      saveRoomBackup(rid);
      if (!autoOnly) showNotice("已核实电脑尚未收到上次提交，可点击「按原单号重试」或「放弃旧单另发」。");
      if (rid === st.selectedRoom) renderRoom(rid);
    } catch (err) {
      if (!isSamePendingAttempt(rid, meta)) return;
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      op.busy = false;
      op.inFlightEpoch = 0;
      op.checkedMissing = false;
      op.checkedInSession = false;
      op.phase = "unconfirmed";
      if (err.status === 401) {
        handleError(err);
        return;
      }
      if (err.status === 403) {
        await handleRoomForbidden(rid, err, { clearPendingOp: false });
        return;
      }
      if (st.authEpoch !== meta.myEpoch && hasSpace(rid)) {
        op.attemptToken = ++st.opAttemptSeq;
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true, afterRightsChange: true });
        return;
      }
      if (!autoOnly) showNotice(err.message);
      handleError(err);
      if (rid === st.selectedRoom) renderRoom(rid);
    } finally {
      if (isSamePendingAttempt(rid, meta)) {
        const curR = st.rooms.get(rid);
        const op = curR.pendingOp;
        op.busy = false;
        op.inFlightEpoch = 0;
        if (op.phase === "checking") {
          op.phase = (!isOpInFlight(rid, meta.myOpId) && op.checkedMissing && op.checkedInSession) ? "missing" : "unconfirmed";
        }
        if (op.recheckRequested) {
          op.recheckRequested = false;
          triggerFollowupRecheck = true;
        }
        if (rid === st.selectedRoom) renderRoom(rid);
      }
      if (triggerFollowupRecheck) {
        setTimeout(() => reconcilePendingOp(rid, { autoOnly: true }), 0);
      }
    }
  }

  // 原子放弃旧单：让电脑在同一数据库事务锁内检查并写入作废墓碑，若原单已先一步到达则直接返回原回执，杜绝迟到提交产生第二张单！
  async function cancelPendingOp(rid) {
    const r = st.rooms.get(rid);
    if (!r || !r.pendingOp) return;
    const op = r.pendingOp;
    const oid = op.body?.operationId;
    if (isOpInFlight(rid, oid)) {
      showNotice("原请求仍在网络传输中，传输结束前禁止放弃旧单换号以防重复派单，请先查询结果或等待传输完成。");
      if (rid === st.selectedRoom) renderRoom(rid);
      return;
    }
    if (op.busy || !op.checkedMissing || !op.checkedInSession || op.phase !== "missing") {
      showNotice("尚未在本次会话核实原单是否已送达，禁止放弃原单以防重复派单，请先点「查上次提交结果」。");
      return;
    }
    const meta = {
      token: ++st.opAttemptSeq,
      myEpoch: st.authEpoch,
      mySessionEpoch: st.sessionEpoch,
      myDeviceId: st.device?.id || "",
      myRoomId: rid,
      myOpId: oid,
    };
    op.busy = true;
    op.phase = "cancelling";
    op.attemptToken = meta.token;
    op.inFlightEpoch = meta.myEpoch;
    if (rid === st.selectedRoom) renderRoom(rid);
    try {
      const res = await api(`/spaces/${rid}/operations/${encodeURIComponent(oid)}/cancel`, {}, { roomId: rid });
      if (!isSamePendingAttempt(rid, meta)) return;
      const curR = st.rooms.get(rid);
      const curOp = curR.pendingOp;
      if (res.found) {
        // 原单在作废前已先一步送达并入库：直接按已受理核回，绝不重复派单！
        const snap = curR.pendingOp;
        curR.pendingOp = null;
        curR.lastConfirmedText = String(snap.submittedText ?? snap.body?.text ?? "").trim();
        curR.lastConfirmedAt = Date.now();
        const cleared = clearSubmittedDraftIfUnchanged(rid, snap);
        showNotice(cleared
          ? "已核实回执：原单已先一步送达电脑并生效，无需另发。"
          : "已核实原单已先一步送达电脑并生效，当前新草稿已完整保留。");
        if (rid === st.selectedRoom) {
          renderRoom(rid);
          await syncRoom(rid);
        }
        return;
      }
      if (res.cancelled) {
        curR.pendingOp = null;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        showNotice("已在电脑端作废旧单（草稿文字已保留，可直接发送新消息）");
        return;
      }
      curOp.busy = false;
      curOp.inFlightEpoch = 0;
      curOp.checkedMissing = false;
      curOp.checkedInSession = false;
      curOp.phase = "unconfirmed";
      saveRoomBackup(rid);
      if (rid === st.selectedRoom) renderRoom(rid);
      showNotice("电脑未确认旧单作废状态，请先重新查询原单结果。");
    } catch (err) {
      if (!isSamePendingAttempt(rid, meta)) return;
      const curR = st.rooms.get(rid);
      const curOp = curR.pendingOp;
      curOp.busy = false;
      curOp.inFlightEpoch = 0;
      if (err.status === 401) {
        handleError(err);
        return;
      }
      if (err.status === 403) {
        await handleRoomForbidden(rid, err, { clearPendingOp: false });
        return;
      }
      if (err.status === 404) {
        // 旧版电脑端不支持原子作废接口：保留原单号允许原号重试并提示结果待核，绝不盲目换号！
        curOp.serverCancelUnsupported = true;
        curOp.phase = "missing";
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        showNotice("当前电脑端版本不支持服务端作废旧单，为防迟到提交造成重复派单，已保留原单号，请按原单号重试或继续核实。");
        return;
      }
      curOp.checkedMissing = false;
      curOp.checkedInSession = false;
      curOp.phase = "unconfirmed";
      saveRoomBackup(rid);
      showNotice("作废旧单未收到电脑回执（结果待核实），请先重新查询原单状态。");
      handleError(err);
      if (rid === st.selectedRoom) renderRoom(rid);
    } finally {
      if (isSamePendingAttempt(rid, meta)) {
        const curR = st.rooms.get(rid);
        const curOp = curR.pendingOp;
        curOp.busy = false;
        curOp.inFlightEpoch = 0;
        if (curOp.phase === "cancelling") {
          curOp.phase = (!isOpInFlight(rid, meta.myOpId) && curOp.checkedMissing && curOp.checkedInSession) ? "missing" : "unconfirmed";
        }
        if (rid === st.selectedRoom) renderRoom(rid);
      }
    }
  }

  function renderRoomSwitching(rid, errorMsg = "") {
    const sp = st.spaces.find((s) => s.id === rid);
    $("#empty-stage").hidden = true;
    const curR = st.rooms.get(rid);
    if (curR) { curR._msgSig = ""; curR._liveSig = ""; curR._membersSig = ""; }
    st.entryComposing = false;
    $("#room-stage").hidden = false;
    $("#room-name").textContent = sp ? sp.name : "正在切换空间…";
    $("#room-status").textContent = errorMsg ? "同步失败 · 已锁定发送" : "正在同步最新状态…";
    if ($("#room-state-bar")) $("#room-state-bar").hidden = true;
    if ($("#pinned-bar")) $("#pinned-bar").hidden = true;
    if ($("#btn-jump-latest")) $("#btn-jump-latest").hidden = true;
    if ($("#btn-older")) $("#btn-older").hidden = true;
    $("#live-progress").innerHTML = "";
    $("#reply-preview").hidden = true;
    $("#pending-op-bar").hidden = true;
    if ($("#pending-upload-bar")) $("#pending-upload-bar").hidden = true;
    // 切换瞬间立即把表单切换到目标空间隔离参数，绝不残留上一个空间的草稿或参数！
    applyRoomComposerToDom(rid);
    $("#entry").value = curR?.draft || "";
    $("#entry").readOnly = true;
    $("#btn-send").disabled = true;
    $("#btn-send").textContent = errorMsg ? "请重试" : "同步中…";
    if ($("#btn-upload")) $("#btn-upload").disabled = true;
    if ($("#mention-select")) $("#mention-select").disabled = true;
    $("#messages-list").innerHTML = errorMsg
      ? `<li class="card"><strong>加载空间失败</strong><div class="meta">${esc(errorMsg)}</div><div class="row-gap"><button type="button" class="sm-btn primary" id="btn-retry-room">重新加载此空间</button></div></li>`
      : '<li class="wx-empty">正在同步所选空间内容，同步完成前已锁定发送、上传与审批…</li>';
    if ($("#btn-retry-room")) {
      $("#btn-retry-room").onclick = () => enterRoom(rid, true, st.nav);
    }
  }

  async function syncRoom(rid = st.selectedRoom, older = false, expectedGen = null) {
    if (!rid || rid !== st.selectedRoom || !st.device || !hasSpace(rid)) return;
    const myEpoch = st.authEpoch;
    const myGen = expectedGen == null ? st.roomSwitchGen : expectedGen;
    if (myGen !== st.roomSwitchGen) return;
    const r = ensureRoomState(rid);
    const current = r.syncing;
    if (current && current.gen === myGen && current.epoch === myEpoch) {
      // Never lose the last notification during a slow page. Serialize older-page requests too.
      if (!older) { current.followUp = true; return; }
      await current.done;
      if (current.older || !r.older || st.authEpoch !== myEpoch || st.rooms.get(rid) !== r) return;
      return syncRoom(rid, true, myGen);
    }
    let finish;
    const active = {
      gen: myGen, epoch: myEpoch, older, followUp: false,
      done: new Promise(resolve => { finish = resolve; }),
    };
    r.syncing = active;
    const q = new URLSearchParams({catalog: "defer"});
    const cursor = r.messages.at(-1)?.seq || 0;
    if (r.epoch) {
      q.set("epoch", r.epoch);
      q.set("history", String(r.history));
      if (!older && kitSpace(rid)?.composeTools) {
        const seqs=[];
        for(let i=r.messages.length-1;i>=0&&seqs.length<32&&i>=r.messages.length-120;i--){
          const m=r.messages[i];
          if(m.seq&&(m.routing||m.authorType==="human"))seqs.push(m.seq);
        }
        if(seqs.length)q.set("receipts",seqs.join(","));
      }
      q.set(older ? "before" : "after", String(older ? (r.messages[0]?.seq || 0) : (r.messages.at(-1)?.seq || 0)));
    }
    try {
      const info = await api(`/spaces/${rid}/sync?` + q.toString(), undefined, { roomId: rid, timeoutMs: 40000 });
      if (st.authEpoch !== myEpoch || !st.device || r.syncing !== active || st.rooms.get(rid) !== r) return;
      if (rid !== st.selectedRoom || myGen !== st.roomSwitchGen) return;
      if (info.room?.id && info.room.id !== rid) return;
      // 36-06: Drop stale out-of-order incremental stateVersion responses within the same epoch/history.
      if (info.page === "after" && r.epoch && info.epoch === r.epoch && info.history === r.history
          && Number(info.stateVersion || 0) < Number(r.stateVersion || 0)) {
        return;
      }
      if (info.serverTime) st.serverSkewMs = Number(info.serverTime) - Date.now();
      r.lastSyncLocal = Date.now();
      r.tasksFetch = (r.tasksFetch || 0) + 1;
      r.info = info;
      if (info.page === "reset") {
        r.taskCards = { ...(info.taskCards || {}) };
      } else if (info.taskCards && typeof info.taskCards === "object") {
        if (!r.taskCards) r.taskCards = {};
        for (const [mid, card] of Object.entries(info.taskCards)) {
          const prev = r.taskCards[mid];
          if (!prev || Number(card.revision || 0) !== Number(prev.revision || 0)) {
            r.taskCards[mid] = card;
          }
        }
      }
      if (!getRoomCaps(rid).has("write") && scrubSharedText(r)) {
        $("#entry").value = r.draft;
        saveRoomBackup(rid);
        updateMobileKit();
      }
      if (Array.isArray(info.approvedModels)) r.approvedModels = info.approvedModels;
      r.epoch = info.epoch;
      r.history = info.history;
      r.stateVersion = info.stateVersion;
      if (info.desktopFocus !== undefined) st.desktopFocus = info.desktopFocus;
      if (info.page === "reset") {
        r.messages = info.messages;
        r.older = info.more;
      } else {
        const merged = new Map(r.messages.map((m) => [m.id, m]));
        for (const [mid,routing] of Object.entries(info.routingUpdates || {})) {
          if (merged.has(mid)) merged.set(mid,{...merged.get(mid),routing});
        }
        for (const m of info.messages) merged.set(m.id, m);
        r.messages = [...merged.values()].sort((a, b) => a.seq - b.seq);
        if (info.page === "before") r.older = info.more;
        if (info.page === "after" && info.more && Number(r.messages.at(-1)?.seq || 0) > Number(cursor)) {
          active.followUp = true;
        }
      }
      observeChatCatalog(rid, info);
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
      if (err.name === "AbortError" || st.authEpoch !== myEpoch || r.syncing !== active || st.rooms.get(rid) !== r) return;
      if (rid !== st.selectedRoom || myGen !== st.roomSwitchGen) return;
      if (err.status === 403) {
        st.roomLoading = false;
        await handleRoomForbidden(rid, err, { clearPendingOp: false });
        return;
      }
      if (st.roomLoading) {
        st.roomError = err.message || "网络异常，未能加载目标空间";
        renderRoomSwitching(rid, st.roomError);
      }
      handleError(err);
    } finally {
      finish();
      if (r.syncing === active) {
        r.syncing = null;
        if (active.followUp) {
          setTimeout(() => {
            if (st.authEpoch === myEpoch && st.rooms.get(rid) === r && !document.hidden) {
              syncRoom(rid, false, myGen);
            }
          }, 0);
        }
      }
    }
  }

  async function enterRoom(rid, manual = true, targetNav = "chat") {
    if (!rid) return;
    const prevRid = st.selectedRoom;
    // 切换空间立即作废先前空间的文件选择锁与任何延迟预览请求！
    if (prevRid !== rid) {
      mobileKit?.close();
      invalidateAllPickLocks();
      st.previewReqGen += 1;
      abortSheetRequest();
    }
    if (prevRid && prevRid !== rid) {
      const prevR = st.rooms.get(prevRid);
      if (prevR && !st.roomLoading) {
        prevR.draft = $("#entry")?.value || "";
        if ($("#chat-view")) prevR.scrollTop = $("#chat-view").scrollTop;
        flushRoomBackup(prevRid);
      }
      abortRoomRequests(prevRid);
      closeSheet(true);
    }
    if (manual && st.followDesktop) {
      st.followDesktop = false;
      if ($("#follow-btn")) $("#follow-btn").setAttribute("aria-pressed", "false");
    }
    hideFollowHint();
    if (st.nav === "spaces" || st.nav === "todo" || st.nav === "artifacts") st.returnNav = st.nav;
    else if (st.nav === "me") st.returnNav = "spaces";
    st.artReturnToChat = false;

    const myGen = ++st.roomSwitchGen;
    if (st.outputScan && st.outputScan.rid !== rid) clearRoomOutputs();
    st.selectedRoom = rid;
    st.todoRoomId = rid;
    st.roomLoading = true;
    st.roomError = "";
    const r = ensureRoomState(rid);
    try { if (st.device?.id) sessionStorage.setItem("ac_mob_last_room_" + st.device.id, rid); } catch (_) {}
    renderSpaces();
    setNav(targetNav);
    renderRoomSwitching(rid);
    await syncRoom(rid, false, myGen);
    if (rid === st.selectedRoom && myGen === st.roomSwitchGen && !st.roomLoading && r.pendingOp && !r.pendingOp.checkedInSession && !r.pendingOp.busy) {
      reconcilePendingOp(rid, { autoOnly: true });
    }
  }

  async function loadOverview(reason = "", hintRid = "") {
    if (!st.device) return;
    const myEpoch = st.authEpoch;
    const [sp, ib] = await Promise.all([api("/spaces"), api("/inbox")]);
    if (!st.device || st.authEpoch !== myEpoch) return;
    const newSpaces = sp.spaces || [];
    const allowedSet = new Set(newSpaces.map((s) => s.id));
    const evicted = [];
    for (const oldRid of [...st.rooms.keys()]) {
      if (!allowedSet.has(oldRid)) evicted.push(oldRid);
    }
    for (const oldArtRid of [...st.artCache.keys()]) {
      if (!allowedSet.has(oldArtRid) && !evicted.includes(oldArtRid)) evicted.push(oldArtRid);
    }
    if (st.selectedRoom && !allowedSet.has(st.selectedRoom) && !evicted.includes(st.selectedRoom)) {
      evicted.push(st.selectedRoom);
    }
    if (st.sheetRoomId && !allowedSet.has(st.sheetRoomId) && !evicted.includes(st.sheetRoomId)) {
      evicted.push(st.sheetRoomId);
    }
    // Compare per-room catalog revisions; old desktops fall back to state/version counts.
    const changedArtRids = [];
    for (const s of newSpaces) {
      const sig = s.artifactRevision || `${s.stateVersion ?? ""}:${s.activity?.artifacts ?? 0}`;
      const prevSig = st.spaceActivitySig.get(s.id);
      if ((prevSig !== undefined && prevSig !== sig) ||
          (prevSig === undefined && st.artSeeded && !st.artCache.has(s.id))) {
        changedArtRids.push(s.id);
        const c = st.artCache.get(s.id);
        if (c) c.stale = true;
      }
      st.spaceActivitySig.set(s.id, sig);
    }
    st.spaces = newSpaces;
    if (sp.expiresAt && sp.serverTime) st.expiresAt = Date.now() + sp.expiresAt - sp.serverTime;
    Object.assign(st.device, { scopeMode: sp.scopeMode || st.device.scopeMode,
      readOnly: Boolean(sp.readOnly), idleHours: sp.idleHours, hardExpiresAt: sp.hardExpiresAt });
    applyRoomGrants(newSpaces, allowedSet, reason==="rights" || reason==="resume");
    if (["resume","online","manual"].includes(reason)) {
      for (const r of st.rooms.values()) if (!r.taskBusy) r.checkedTask = "";
    }
    updateMobileKit();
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
    // 若其他空间权限变化或被撤权，逐空间恢复仍具授权空间的在途待核单（绝不卡死在发送中！）
    recoverPendingOpsAfterRightsChange();
    renderSpaces();
    renderTodoTab();
    setOnline(true);

    // 若当前在成果页（或三栏模式），针对变动空间或网络恢复/回前台/SSE更新按需补读成果目录（保留搜索与滚动位）
    if (st.nav === "artifacts" || st.layout === "triple") {
      const forceAllReasons = ["online", "resume", "manual", "resync"].includes(reason);
      const legacyHint = reason === "sse" && !newSpaces.some(s => s.artifactRevision);
      if (st.artScope === "room" && st.selectedRoom && hasSpace(st.selectedRoom)) {
        if (forceAllReasons || changedArtRids.includes(st.selectedRoom) || (legacyHint && (!hintRid || hintRid === st.selectedRoom))) {
          loadSingleRoomArtifacts(st.selectedRoom, true);
        }
      } else {
        if (forceAllReasons) {
          loadGlobalArtifacts({ force: true });
        } else if (changedArtRids.length) {
          enqueueArtifactsFetch(changedArtRids, { force: true });
        } else if (legacyHint) {
          enqueueArtifactsFetch(hintRid && hasSpace(hintRid) ? [hintRid] : newSpaces.map((s) => s.id), { force: true });
        }
      }
    }

    // P1-3：跟随严格让位给手头工作（选文件/输入/组词/看稿/查回执/浏览旧消息时不强跳，仅轻量提示）
    if (st.authEpoch === myEpoch && st.followDesktop && st.desktopFocus?.roomId
        && allowedSet.has(st.desktopFocus.roomId) && st.desktopFocus.roomId !== st.selectedRoom) {
      if (isUserBusyForFollow()) {
        showFollowHint(st.desktopFocus);
      } else {
        await enterRoom(st.desktopFocus.roomId, false, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
      }
    }
  }

  async function refresh(reason = "", hintRid = "") {
    if (document.hidden) return;
    if (st.polling) {
      st.refreshQueued = true;
      st.refreshQueuedReason = reason || st.refreshQueuedReason || "";
      st.refreshQueuedRid = hintRid || st.refreshQueuedRid || "";
      return;
    }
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
        await loadOverview(reason, hintRid);
        if (st.selectedRoom && hasSpace(st.selectedRoom)) {
          await syncRoom(st.selectedRoom);
          const curR = st.rooms.get(st.selectedRoom);
          if ((reason === "online" || reason === "resume") && curR?.pendingOp && !curR.pendingOp.busy && !curR.pendingOp.checkedInSession) {
            reconcilePendingOp(st.selectedRoom, { autoOnly: true, passive: true });
          }
        }
      }
    } catch (err) {
      handleError(err);
    } finally {
      st.polling = false;
      if (st.refreshQueued && !document.hidden) {
        const nextReason = st.refreshQueuedReason || "";
        const nextRid = st.refreshQueuedRid || "";
        st.refreshQueued = false;
        st.refreshQueuedReason = "";
        st.refreshQueuedRid = "";
        setTimeout(() => refresh(nextReason, nextRid), 60);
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
        st.lastProbeMs = ms;
        updateSyncMeta(true);
        const msg = `电脑端连通正常（延迟 ${ms} ms）。若尚未进入工作台，请点击「重试连接电脑」或重新扫码配对。`;
        if ($("#pair-help")) $("#pair-help").textContent = msg;
        showNotice(`电脑端连通正常（${ms} ms）`);
        return true;
      }
      const msg = `电脑端返回 HTTP ${res.status}（请确认电脑已开启「远程手机控制」）。`;
      if ($("#pair-help")) $("#pair-help").textContent = msg;
      showNotice(msg);
      return false;
    } catch (err) {
      const msg = err.name === "AbortError"
        ? "连接电脑超时（8 秒无响应）：请确认手机私网已连接且电脑未休眠。"
        : `无法连接电脑（${err.message || "网络错误"}）：请检查私网连接与 DNS 设置。`;
      if ($("#pair-help")) $("#pair-help").textContent = msg;
      showNotice(msg);
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  function showConnectFailure(err) {
    setOnline(false, "连接失败");
    document.body.dataset.signedIn = "false";
    $("#app-shell").hidden = true;
    $("#pair-screen").hidden = false;
    $("#pair-help").hidden = false;
    $("#pair-form").hidden = !pairCode;
    $("#pair-pending").hidden = !st.pendingPair;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
    const reason = err?.message || "请确认手机私网已连接、电脑 AgentChat 已开启「远程手机控制」";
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
        document.body.dataset.signedIn = "false";
        $("#pair-screen").hidden = false;
        $("#app-shell").hidden = true;
        $("#pair-pending").hidden = false;
        $("#pair-help").hidden = true;
        $("#pair-form").hidden = true;
        if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
        // 严格按字符串原样展示 8 位确认码（保留前导零！）
        $("#confirmation").textContent = formatConfirmCode(res.confirmation);
        if (statusEl) {
          statusEl.textContent = `电脑核对确认码并批准后自动进入（上次检测 ${fmtTime(Date.now())}）`;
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
    st.expiresAt = Date.now() + (dev.expiresIn || 3600) * 1000;
    st.keepAlive = dev.keepAlive || null;
    st.desktopFocus = dev.desktopFocus || null;
    document.body.dataset.signedIn = "true";
    $("#pair-screen").hidden = true;
    if ($("#pair-retry-row")) $("#pair-retry-row").hidden = true;
    $("#app-shell").hidden = false;
    syncLayout();
    await loadOverview();
    let lastRid = "";
    try { lastRid = sessionStorage.getItem("ac_mob_last_room_" + dev.id) || ""; } catch (_) {}
    if (!lastRid) {
      for (const sp of st.spaces) {
        const bk = loadRoomBackup(sp.id);
        if (bk?.pendingOp || bk?.pendingUpload || (Array.isArray(bk?.pendingUploads) && bk.pendingUploads.length)) {
          lastRid = sp.id;
          break;
        }
      }
    }
    if (lastRid && hasSpace(lastRid)) {
      await enterRoom(lastRid, false, "chat");
    }
    connectSSE();
  }

  async function tryBootSignedIn() {
    document.body.dataset.signedIn = "false";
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
      if (err.code === "device_suspended") return;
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

  // ==================== 安全发送 & 幂等重试（先判待核，先落盘再发，在途禁换号，明确拒收即刻退出忙态，绝不误清用户新草稿） ====================
  async function retryPendingMessage(rid) {
    const r = st.rooms.get(rid);
    if (!r || !r.pendingOp || r.pendingOp.busy) return;
    if (isOpInFlight(rid, r.pendingOp.body?.operationId)) {
      return reconcilePendingOp(rid);
    }
    if (!r.pendingOp.checkedMissing || !r.pendingOp.checkedInSession) {
      return reconcilePendingOp(rid);
    }
    if (r.pendingOp.body?.redacted) { showNotice("授权已变化，请放弃旧单后重新编辑"); return; }
    if ((r.pendingOp.body?.handoffVersion || r.pendingOp.body?.checkMentions) && !kitReady(rid)) {
      showNotice("请先同步支持本次操作的电脑端并核对权限"); return;
    }
    if (r.info?.room && r.pendingOp.body?.round && r.pendingOp.body.round !== r.info.room.round) {
      showNotice("空间已进入新一轮，禁止按旧单号重试，请放弃旧单后重新发送。");
      return;
    }
    // 共用提交前持久化步骤：清除旧 missing 结论并落盘 unconfirmed 后再发同一 operationId！
    const meta = prepareAndPersistPendingSubmit(rid, r.pendingOp);
    if (!meta) return;
    beginInFlightSubmit(meta);
    let inFlightEnded = false;
    const finishInFlight = () => { if (!inFlightEnded) { inFlightEnded = true; endInFlightSubmit(meta); } };
    try {
      const res = await api(`/spaces/${rid}/messages`, r.pendingOp.body, { roomId: rid });
      finishInFlight();
      if (!isSamePendingAttempt(rid, meta)) {
        onStaleSubmitSettled(rid, meta, { succeeded: true });
        return;
      }
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      // 若重试期间发生权限变更，把失效请求转为可核实并用当前授权重查原单
      if (st.authEpoch !== meta.myEpoch) {
        op.busy = false;
        op.inFlightEpoch = 0;
        op.checkedMissing = false;
        op.checkedInSession = false;
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true });
        return;
      }
      const snap = curR.pendingOp;
      curR.pendingOp = null;
      curR.modelError = "";
      curR.lastConfirmedText = String(snap.submittedText ?? snap.body?.text ?? "").trim();
      curR.lastConfirmedAt = Date.now();
      const cleared = clearSubmittedDraftIfUnchanged(rid, snap);
      showNotice(cleared
        ? (res.jobIds?.length ? `已按原单号送达并派单 ${res.jobIds.length} 项` : "消息已按原单号送达")
        : "原单已送达电脑，你正在编辑的新草稿已完整保留。");
      if (rid === st.selectedRoom) {
        renderRoom(rid);
        await syncRoom(rid);
      }
    } catch (err) {
      finishInFlight();
      if (!isSamePendingAttempt(rid, meta)) {
        onStaleSubmitSettled(rid, meta, { succeeded: false });
        return;
      }
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      op.busy = false;
      op.inFlightEpoch = 0;
      op.checkedMissing = false;
      op.checkedInSession = false;
      if (err.status === 401) {
        handleError(err);
        return;
      }
      if (err.status === 403) {
        await handleRoomForbidden(rid, err, { clearPendingOp: true });
        return;
      }
      if (st.authEpoch !== meta.myEpoch && hasSpace(rid)) {
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true });
        return;
      }
      if (err.status && err.status >= 400 && err.status < 500) {
        curR.pendingOp = null;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        if (err.code==="review_mentions"&&kitReady(rid)&&!mobileKit?.isOpen()&&
            $("#entry").value.trim()===op.body.text.trim()){
          mobileKit.review();return;
        }
        showNotice(err.message);
        handleError(err);
        if (rid === st.selectedRoom && hasSpace(rid)) await syncRoom(rid);
        return;
      }
      op.phase = "unconfirmed";
      saveRoomBackup(rid);
      showNotice(err.message);
      handleError(err);
      if (rid === st.selectedRoom) renderRoom(rid);
    } finally {
      finishInFlight();
      if (isSamePendingAttempt(rid, meta)) {
        const curR = st.rooms.get(rid);
        const op = curR.pendingOp;
        op.busy = false;
        op.inFlightEpoch = 0;
        if (op.phase === "sending") op.phase = "unconfirmed";
        if (rid === st.selectedRoom) renderRoom(rid);
      }
    }
  }

  async function sendComposerMessage(routeStamp) {
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (st.roomLoading || !r || !r.info || r.info.room?.id !== rid) {
      showNotice("目标空间仍在同步中，同步完成前禁止发送");
      return;
    }
    if (r.pendingOp?.busy) return;
    if (r.pendingOp) {
      if (isOpInFlight(rid, r.pendingOp.body?.operationId) || !r.pendingOp.checkedMissing || !r.pendingOp.checkedInSession) {
        // 结果未知或仍在途时一律先查原单（且查单不会清掉已改写的新草稿！）
        return reconcilePendingOp(rid);
      }
      const curTxt = $("#entry").value.trim();
      const oldTxt = String(r.pendingOp.body?.text || "").trim();
      if (curTxt && oldTxt && curTxt !== oldTxt) {
        showNotice("原单已核实未送达且你已修改草稿：请点「按原单号重试」发原单，或点「放弃旧单另发」后发送新草稿。");
        return;
      }
      return retryPendingMessage(rid);
    }

    const text = $("#entry").value.trim();
    if (!text) return;
    if (!getRoomCaps(rid).has("write")) { showNotice("发言权限已变化，请刷新后再试"); return; }
    if (r.handoffVersion && !kitReady(rid)) {
      showNotice("请先同步支持接力的电脑端，暂不发送共享稿"); return;
    }
    // 若刚才已成功送达完全相同的内容，明确提示重复派单风险（不阻止用户有意重发）
    if (r.lastConfirmedText && r.lastConfirmedText === text && (Date.now() - (r.lastConfirmedAt || 0)) < 120000) {
      if (!confirm("刚才已成功向电脑送达完全相同的内容，确认再发送一份新指令？")) return;
    }

    const caps = getRoomCaps(rid);
    const rp = normalizePrefs(r.prefs);
    const prefs = {};
    if (caps.has("control") && rp.model) prefs.model = rp.model;
    if (caps.has("control") && rp.effort) prefs.effort = rp.effort;
    if (rp.context) prefs.context = Number(rp.context);
    if (rp.historyMode) prefs.historyMode = rp.historyMode;
    if (rp.output) prefs.output = rp.output;
    if (rp.selectedSeqs) {
      try {prefs.selectedSeqs=AgentChatWorkspace.selectionNumbers(rp.selectedSeqs);}
      catch (err) {
        $("#prefs-summary-bar")?.click();
        renderSelectionNumbers(rp.selectedSeqs);
        $("#pref-seqs")?.focus();
        return;
      }
    }
    if (r.evidence) {
      prefs.evidenceRefs = r.evidence.refs;
      if (r.evidence.compact) prefs.historyMode = "focus";
    }

    const myOpId = opId();
    const leads = (r.info?.members || []).filter((m) => m.isLead);
    const unconfirmedLead = leads.length === 1 && leads[0].mode === "unconfirmed";
    const checked = mobileKit?.takeCheckedRoute?.(rid,text);
    if (checked && !(typeof routeStamp==="string" && routeStamp)) routeStamp=checked;
    const body = {
      operationId: myOpId,
      round: r.info.room.round,
      text,
      ...(r.handoffVersion ? { handoffVersion:r.handoffVersion } : {}),
      ...(kitReady(rid)&&!r.replyTo&&!r.pendingUploads?.length&&(/[@＠]/.test(text)||unconfirmedLead||r.info?.guardSummary?.heldCount)?{checkMentions:true}:{}),
      ...(typeof routeStamp==="string"&&routeStamp?{routeStamp,checkMentions:true}:{}),
      ...(r.replyTo ? { replyTo: r.replyTo.id } : {}),
      ...(Object.keys(prefs).length ? { preferences: prefs } : {}),
    };
    r.draft = text;
    r.modelError = "";
    const newOp = {
      body,
      busy: false,
      phase: "unconfirmed",
      checkedMissing: false,
      checkedInSession: false,
      createdAt: Date.now(),
      submittedDraftRev: Number(r.draftRev || 0),
      submittedText: text,
      submittedReplyToId: r.replyTo?.id || "",
      attemptToken: 0,
      inFlightEpoch: 0,
    };
    // 共用提交前持久化步骤：落盘失败则不发送
    const meta = prepareAndPersistPendingSubmit(rid, newOp);
    if (!meta) return;
    beginInFlightSubmit(meta);
    let inFlightEnded = false;
    const finishInFlight = () => { if (!inFlightEnded) { inFlightEnded = true; endInFlightSubmit(meta); } };
    try {
      const res = await api(`/spaces/${rid}/messages`, body, { roomId: rid });
      finishInFlight();
      if (!isSamePendingAttempt(rid, meta)) {
        onStaleSubmitSettled(rid, meta, { succeeded: true });
        return;
      }
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      // 若发送期间其他空间权限变更导致 authEpoch 递增，把失效请求转为可核实并用当前授权重查原单
      if (st.authEpoch !== meta.myEpoch) {
        op.busy = false;
        op.inFlightEpoch = 0;
        op.checkedMissing = false;
        op.checkedInSession = false;
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true });
        return;
      }
      const snap = curR.pendingOp;
      curR.pendingOp = null;
      curR.modelError = "";
      curR.lastConfirmedText = text;
      curR.lastConfirmedAt = Date.now();
      const cleared = clearSubmittedDraftIfUnchanged(rid, snap);
      showNotice(cleared
        ? (res.jobIds?.length ? `已派单 ${res.jobIds.length} 项` : "消息已发送")
        : "前一条消息已送达电脑，当前新草稿已完整保留。");
      if (rid === st.selectedRoom) {
        renderRoom(rid);
        await syncRoom(rid);
      }
    } catch (err) {
      finishInFlight();
      if (!isSamePendingAttempt(rid, meta)) {
        onStaleSubmitSettled(rid, meta, { succeeded: false });
        return;
      }
      const curR = st.rooms.get(rid);
      const op = curR.pendingOp;
      op.busy = false;
      op.inFlightEpoch = 0;
      op.checkedMissing = false;
      op.checkedInSession = false;
      if (err.status === 401) {
        handleError(err);
        return;
      }
      if (err.status === 403) {
        await handleRoomForbidden(rid, err, { clearPendingOp: true });
        return;
      }
      if (st.authEpoch !== meta.myEpoch && hasSpace(rid)) {
        op.phase = "unconfirmed";
        op.attemptToken = ++st.opAttemptSeq;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        reconcilePendingOp(rid, { autoOnly: true });
        return;
      }
      if (err.status && err.status >= 400 && err.status < 500) {
        // 明确业务拒收（如 409 paused / stale_round / closed_round）：立即退出忙态、保留草稿并同步最新空间状态！
        curR.pendingOp = null;
        saveRoomBackup(rid);
        if (rid === st.selectedRoom) renderRoom(rid);
        if (err.code==="review_mentions"&&kitReady(rid)&&!mobileKit?.isOpen()&&
            $("#entry").value.trim()===op.body.text.trim()){
          mobileKit.review();return;
        }
        showNotice(err.message);
        handleError(err);
        if (rid === st.selectedRoom && hasSpace(rid)) await syncRoom(rid);
        return;
      }
      op.phase = "unconfirmed";
      saveRoomBackup(rid);
      showNotice("未收到电脑回执（已保留原单号，请先点「查上次提交结果」，绝不盲目重发）。");
      handleError(err);
      if (rid === st.selectedRoom) renderRoom(rid);
    } finally {
      finishInFlight();
      if (isSamePendingAttempt(rid, meta)) {
        const curR = st.rooms.get(rid);
        const op = curR.pendingOp;
        op.busy = false;
        op.inFlightEpoch = 0;
        if (op.phase === "sending") op.phase = "unconfirmed";
        if (rid === st.selectedRoom) renderRoom(rid);
      }
    }
  }

  // ==================== P1-1 & P1-4 & P2-1：每次选择独立闭包锁 + commit 发出后结果待核实 ====================
  function isUploadLockValid(lock) {
    if (!lock || lock.invalidated) return false;
    if (lock.pickId !== st.latestPickId) return false;
    if (!st.device || st.device.id !== lock.deviceId) return false;
    if (st.authEpoch !== lock.authEpoch) return false;
    if (currentOrigin() !== lock.origin) return false;
    if (st.selectedRoom !== lock.roomId) return false;
    if (st.roomSwitchGen !== lock.roomSwitchGen) return false;
    if (st.roomLoading || !hasSpace(lock.roomId)) return false;
    if (st.rooms.get(lock.roomId)?.info?.room?.id !== lock.roomId) return false;
    return true;
  }

  async function handleFileUpload(file, lock) {
    if (!file) return;
    if (!isUploadLockValid(lock)) {
      showNotice(`已切换空间或启动了新的文件选择，已忽略「${file.name}」，请在目标空间重新选择。`);
      return;
    }
    const rid = lock.roomId;
    st.activeUploadCount += 1;
    let commitSent = false;
    let committed = false;
    let uploadId = "";
    showNotice(`正在安全上传「${file.name}」…`);
    try {
      const buf = await file.arrayBuffer();
      if (!isUploadLockValid(lock)) {
        showNotice(`已切换空间，已取消「${file.name}」上传，未发送到新空间。`);
        return;
      }
      let hexSha = "";
      if (crypto?.subtle) {
        const dig = await crypto.subtle.digest("SHA-256", buf);
        hexSha = Array.from(new Uint8Array(dig), (b) => b.toString(16).padStart(2, "0")).join("");
      }
      if (!isUploadLockValid(lock)) {
        showNotice(`已切换空间，已取消「${file.name}」上传，未发送到新空间。`);
        return;
      }
      const init = await api(`/spaces/${rid}/uploads/init`, {
        filename: file.name, size: buf.byteLength, expectedSha256: hexSha,
      }, { roomId: rid });
      uploadId = init.uploadId || "";
      const chunkSize = init.chunkSize || 524288;
      let offset = 0;
      while (offset < buf.byteLength) {
        if (!isUploadLockValid(lock)) {
          showNotice(`上传中断：已切离原空间，「${file.name}」未提交。`);
          return;
        }
        const slice = buf.slice(offset, offset + chunkSize);
        await api(`/spaces/${rid}/uploads/${encodeURIComponent(uploadId)}/chunk`, undefined, {
          roomId: rid,
          rawBody: slice,
          extraHeaders: { "Content-Type": "application/octet-stream", "X-Upload-Offset": String(offset) },
          timeoutMs: 20000,
        });
        offset += slice.byteLength;
      }
      if (!isUploadLockValid(lock)) {
        showNotice(`上传中断：已切离原空间，「${file.name}」未提交。`);
        return;
      }
      // P2-2：发 commit 前先按设备、空间、上传号同步持久化待核记录（多文件互不覆盖），存储失败则暂停提交并明确提示！
      const preSaved = upsertPendingUpload(rid, {
        uploadId,
        filename: file.name,
        relPath: "",
        size: buf.byteLength,
        status: "committing",
        at: Date.now(),
      });
      if (!preSaved) {
        showNotice(`无法保存本机上传恢复记录（本地存储不可用或已满），已暂停提交「${file.name}」，请清理空间后重试。`);
        return;
      }
      if (rid === st.selectedRoom) renderPendingOpBar(rid);
      commitSent = true;
      const done = await api(`/spaces/${rid}/uploads/${encodeURIComponent(uploadId)}/commit`, {}, { roomId: rid });
      committed = true;
      if (!st.device || st.device.id !== lock.deviceId || !hasSpace(rid)) {
        return;
      }
      if (!isUploadLockValid(lock)) {
        upsertPendingUpload(rid, {
          uploadId,
          filename: done.relPath || file.name,
          relPath: done.relPath || "",
          size: done.size || buf.byteLength,
          status: "committed_uninserted",
          at: Date.now(),
        });
        showNotice(`「${done.relPath}」已提交至原空间（上传号 ${uploadId}），结果待核实，请切回原空间确认，未写入当前草稿。`);
        return;
      }
      removePendingUpload(rid, uploadId);
      const inp = $("#entry");
      const tag = `[已上传文件：${done.relPath}（${fmtSize(done.size)}）]`;
      inp.value = inp.value ? `${inp.value}\n${tag}` : tag;
      const r = st.rooms.get(rid);
      if (r) {
        r.draft = inp.value;
        r.draftRev = (r.draftRev || 0) + 1;
        saveRoomBackup(rid);
      }
      if (rid === st.selectedRoom) renderPendingOpBar(rid);
      showNotice(`上传完成：${done.relPath}（未自动派单，请确认后发送）`);
    } catch (err) {
      if (err.status === 401) {
        handleError(err);
        return;
      }
      if (err.status === 403) {
        if (commitSent && !committed && err.code === "upload_forbidden" && hasSpace(rid)) {
          removePendingUpload(rid, uploadId);
          if (rid === st.selectedRoom) renderPendingOpBar(rid);
        }
        await handleRoomForbidden(rid, err, { clearPendingOp: false, fromUpload: true });
        return;
      }
      if (commitSent && !committed) {
        if (!st.device || st.device.id !== lock.deviceId || !hasSpace(rid)) return;
        if (err.status && err.status >= 400 && err.status < 500) {
          removePendingUpload(rid, uploadId);
          if (rid === st.selectedRoom) renderPendingOpBar(rid);
          showNotice(err.message || `「${file.name}」提交被电脑端拒绝`);
          handleError(err);
          return;
        }
        upsertPendingUpload(rid, {
          uploadId,
          filename: file.name,
          relPath: "",
          size: Number(file.size || 0),
          status: "unconfirmed",
          at: Date.now(),
        });
        if (rid === st.selectedRoom) renderPendingOpBar(rid);
        showNotice(`「${file.name}」提交请求已发出但未确认回执（上传号 ${uploadId || "未知"}），结果待核实，请回原空间核对，切勿盲目重复上传。`);
        return;
      }
      if (err.name === "AbortError" || !isUploadLockValid(lock)) {
        showNotice(`已取消「${file.name}」的上传。`);
        return;
      }
      showNotice(err.message || "上传失败");
      handleError(err);
    } finally {
      st.activeUploadCount = Math.max(0, st.activeUploadCount - 1);
      if (lock) {
        lock.active = false;
        st.pickLocks.delete(lock.pickId);
      }
    }
  }

  // ==================== 微信式气泡上下文菜单（长按 + 轻量触点并存） ====================
  function openMsgCtxMenu(mid, anchorRect) {
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    const m = r?.messages?.find((x) => x.id === mid);
    if (!m || m.authorType === "system") return;
    const caps = getRoomCaps(rid);
    const menu = $("#msg-ctx-menu");
    if (!menu) return;
    const items = [];
    items.push(`<button type="button" data-ctx-copy="${esc(mid)}">复制</button>`);
    if (caps.has("write") && caps.has("dispatch")) {
      const chosen = r.evidence?.refs.some(x=>x.id===mid);
      items.push(`<button type="button" data-ctx-evidence="${esc(mid)}">${chosen?"移除本次依据":"选作本次依据"}</button>`);
    }
    if (caps.has("write")) items.push(`<button type="button" data-ctx-reply="${esc(mid)}:${m.seq}">回复</button>`);
    if (m.hasThought) items.push(`<button type="button" data-ctx-thought="${esc(rid)}:${esc(mid)}">过程记录</button>`);
    if (caps.has("write")) items.push(`<button type="button" data-ctx-pin="${esc(rid)}:${esc(mid)}">${m.pinned ? "取消置顶" : "置顶"}</button>`);
    if (caps.has("control") || (m.authorType === "human" && caps.has("write"))) {
      items.push(`<button type="button" class="danger-item" data-ctx-recall="${esc(rid)}:${esc(mid)}">撤回</button>`);
    }
    menu.innerHTML = items.join("");
    menu.hidden = false;
    const mw = menu.offsetWidth || 220;
    const mh = menu.offsetHeight || 48;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = Math.max(10, Math.min(vw - mw - 10, (anchorRect.left + anchorRect.right) / 2 - mw / 2));
    let top = anchorRect.top - mh - 8;
    if (top < 56) top = Math.min(vh - mh - 14, anchorRect.bottom + 8);
    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  }

  // 长按检测（滑动 >10px、取消或选中文本时不触发）
  let lpTimer = 0;
  let lpStart = null;
  document.addEventListener("pointerdown", (ev) => {
    const bubble = ev.target.closest("[data-msg-bubble]");
    if (!bubble || ev.button === 2) return;
    lpStart = { x: ev.clientX, y: ev.clientY, mid: bubble.dataset.msgBubble, el: bubble };
    clearTimeout(lpTimer);
    lpTimer = setTimeout(() => {
      if (!lpStart) return;
      const sel = window.getSelection?.()?.toString()?.trim();
      if (sel) { lpStart = null; return; }
      const rect = lpStart.el.getBoundingClientRect();
      try { navigator.vibrate?.(10); } catch (_) {}
      openMsgCtxMenu(lpStart.mid, rect);
      lpStart = null;
    }, 480);
  });
  document.addEventListener("pointermove", (ev) => {
    if (!lpStart) return;
    if (Math.hypot(ev.clientX - lpStart.x, ev.clientY - lpStart.y) > 10) {
      clearTimeout(lpTimer);
      lpStart = null;
    }
  });
  const cancelLongPress = () => { clearTimeout(lpTimer); lpStart = null; };
  document.addEventListener("pointerup", cancelLongPress);
  document.addEventListener("pointercancel", cancelLongPress);

  function beginSheetRequest() {
    abortSheetRequest();
    const ctrl = new AbortController();
    st.sheetAbortCtrl = ctrl;
    return ctrl;
  }

  function sheetStillActive(myEpoch, myPrevGen, myNav, rid = "") {
    if (st.authEpoch !== myEpoch || st.previewReqGen !== myPrevGen) return false;
    if (st.nav !== myNav) return false;
    if (!$("#sheet")?.open) return false;
    if (rid && !hasSpace(rid)) return false;
    return true;
  }

  // ==================== 详情抽屉（派单/看稿/版本对比/终稿确认/成员/聊天信息/电脑详情） ====================
  function queueNotice(queue, caps) {
    if (!queue) return "";
    const allowed = queue.queueStamp && caps.has("ops") && caps.has("dispatch") && caps.has("control");
    const timing = queue.until ? fmtDate(queue.until)+" 自动恢复排队。" : "处理后请恢复队列。";
    const act = allowed
      ? `<button id="mob-resume-queue" class="sm-btn" type="button">${queue.until?"提前恢复队列":"恢复队列"}</button>`
      : "请在电脑端处理。手机恢复需有成员运维和派单权限。";
    return `<div class="meta">该成员暂存 ${Number(queue.queued)} 单。${esc(timing)}原单不会自动重发。</div>
      <div class="row-gap gap-section">${act}</div>`;
  }

  async function resumeProviderQueue(rid, job, btn, active) {
    const q = job.providerQueue;
    if (!q?.queueStamp || btn.disabled || !active()) return;
    if (!confirm(`已核实「${q.title}」并准备恢复 ${q.agentName} 的队列？\n暂存 ${q.queued} 单，可能产生费用。原单 #${q.triggerSeq} 不会自动重发。`)) return;
    btn.disabled = true;
    const id = opId();
    let receipt,notice="";
    try {
      receipt = await api(`/spaces/${rid}/jobs/${encodeURIComponent(q.jobId)}/resume-provider`,
        {operationId:id,attemptId:q.attemptId,queueStamp:q.queueStamp,confirmed:true},{roomId:rid});
    } catch (e) {
      if (!active()) return;
      if (e.status===401 || e.status===403) { handleError(e); return; }
      if (e.status && e.status<500) {
        notice = e.message;
      } else {
        // The connection may have failed after commit. Query, never resend.
        try {
          const check = await api(`/spaces/${rid}/operations/${encodeURIComponent(id)}`,undefined,{roomId:rid});
          if (check.found) receipt = check.receipt;
        } catch (_) {}
        if (!receipt) notice = "未收到恢复回执，请核对本设备操作记录和队列状态。";
      }
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
    if (!active()) return;
    await openJobSheet(rid,job.jobId,{receipt,notice});
    refresh("provider_resume").catch(handleError);
  }

  async function openJobSheet(rid, jobId, queueResult={}) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("派单详情与回执", '<p class="meta">正在读取…</p>', rid);
    try {
      const { job } = await api(`/spaces/${rid}/jobs/${encodeURIComponent(jobId)}`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const caps = getRoomCaps(rid);
      const rep = job.report || {};
      const pref = job.preferences || {};
      const decHtml = (job.decisions || []).map(d => {
        const e = d.evidence;
        const excerpts = new Map();
        for (const entry of e?.entries || []) {
          if (entry.original) excerpts.set(entry.location,entry);
        }
        const proof = e ? `<div class="mob-proof">
          <div class="meta">${esc(e.status)} · 依据版本 ${esc(e.versionId.slice(-10))}</div>
          ${[...excerpts.values()].map(v=>`<div class="preview-pre"><strong>留存原文 · ${esc(v.location)}</strong><br>${esc(v.original)}${v.originalTruncated?'…（原文较长，请查看完整留存版）':''}</div>`).join('')}
          <div class="row-gap"><button type="button" class="sm-btn" data-preview-art="${esc(rid)}:${esc(e.versionId)}">查看留存版</button></div>
          ${e.entries.map(v=>`<div class="meta">${esc(v.agentName)} · ${esc(v.value+v.unit)} · ${esc(v.basis)} · ${esc(v.location)}</div>
            <div>引文　${esc(v.quote || '未提供')}</div>`).join('')}
          <details><summary>查看核对原因</summary><div class="meta">${esc(e.reason)}</div></details>
        </div>` : '';
        const decide = `data-decide="${esc(rid)}|${esc(job.jobId)}|${esc(d.id)}" data-pack="${esc(e?.packHash || '')}"`;
        const actions = d.answer
          ? `<div class="meta">电脑已收到决定 · ${esc(d.answer)}</div>`
          : (caps.has("decide") && caps.has("write"))
            ? (e ? `<label>人工核定口径与依据<textarea rows="2" maxlength="200" class="manual-evidence" placeholder="例如，采用含税口径，依据第 2 段"></textarea></label>
              <div class="row-gap"><button type="button" class="sm-btn primary" ${decide} data-manual="yes">提交人工决定</button></div>` : '') +
              `<div class="row-gap">${(d.options || []).map(o =>
                `<button type="button" class="sm-btn" ${decide} data-choice="${esc(o)}">${esc(o)}</button>`
              ).join('')}</div><div class="meta">提交后电脑记录决定，下游开工状态另行核实。</div>`
            : '<div class="meta">当前设备无拍板权限，请在电脑端操作。</div>';
        return `<div class="card"><strong>${d.answer?'已拍板':'【待拍板】'} ${esc(d.question)}</strong>${proof}${actions}</div>`;
      }).join("");

      const bodyForm = job.subState === "awaiting_human_body"
        ? (caps.has("decide")
          ? `<div class="card"><strong>补交外部正文</strong><textarea id="mob-body-txt" rows="4" placeholder="粘贴外部答复正文…"></textarea>` +
            `<button type="button" class="primary sm-btn" id="mob-body-submit">提交正文</button></div>`
          : '<div class="warn-box">需要拍板权限才可补交外部正文。</div>')
        : "";

      const unknownBox = (job.status === "sent_unknown" && job.subState !== "awaiting_human_body")
        ? `<div class="warn-box"><strong>结果未知，请先核实（核实与重派互斥，严禁自动重发）</strong>` +
          (caps.has("decide")
            ? `<div class="row-gap gap-section"><button type="button" class="sm-btn primary" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|human_confirmed">核实已完成</button>` +
              (!job.providerHold && caps.has("dispatch") ? `<button type="button" class="sm-btn" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|redispatch">确认未送达，重派</button>` : "") +
              `<button type="button" class="sm-btn danger" data-resolve="${esc(rid)}|${esc(job.jobId)}|${esc(job.attemptId)}|${job.memberConfigVer}|cancel">取消</button></div>`
            : '<div class="meta">当前设备无拍板权限，请回电脑端核实。</div>') + `</div>`
        : "";

      const deskNote = job.needsDesktop
        ? '<div class="warn-box"><strong>须回电脑操作</strong>：该任务属于 B 模式外部桌面粘贴，请在电脑端完成复制发送或回传。</div>' : "";

      const tv = job.taskView || null;
      const deliv = tv?.delivery || job.delivery || null;
      const revSum = tv?.review || job.reviewSummary || null;
      const blks = tv?.blockers || job.blockers || [];
      const pendingAct = loadPendingActionOp(rid, job.jobId);
      const pendingActHtml = pendingAct
        ? `<div class="warn-box"><strong>存在未核实的提交（单号 ${esc(pendingAct.operationId.slice(0, 10))}…）</strong>` +
          `<div class="meta">先查电脑回执，确认未受理才以原参数重试。</div>` +
          `<div class="row-gap"><button type="button" class="sm-btn primary" data-reconcile-act="${esc(rid)}|${esc(job.jobId)}">查原单并续办</button></div></div>` : "";
      const tierInfoHtml = `<div class="card">` +
        `<strong>任务状态与流转核实</strong>` +
        `<div class="meta">完成层级：<strong>${esc(deliv?.label || (tv ? "未完成" : "未核实"))}</strong>${deliv?.tier === "awaiting_files" ? "（缺必交文件，暂不可交付）" : ""}${Number(deliv?.artifactCount || 0) ? " · 留存文件 " + Number(deliv.artifactCount) + " 份" : ""}</div>` +
        `<div class="meta">决定状态：${revSum ? (revSum.decisionReceived ? "已收到决定" : "尚未收到决定") : "未核实"} ｜ 下游状态：${revSum ? (revSum.downstreamStarted ? "下游已开工（" + esc((revSum.downstreamJobs || []).map((x) => x.agentName || x.jobId).join("、")) + "）" : "下游未开工") : "未核实"}</div>` +
        (blks.length ? `<div class="meta">异常阻塞：${blks.map((b) => `<strong>${esc(b.label)}</strong>（${esc(b.detail || "")}）`).join("；")}</div>` : "") +
        `</div>`;

      const issue = job.diagnosis || job.providerHold || job.providerQueue;
      const html = `
        ${queueResult.receipt?.ok ? `<div class="queue-receipt" role="status"><strong>电脑已确认恢复队列</strong>
          <div>恢复时暂存 ${Number(queueResult.receipt.queued)} 单。原单未重发，执行进度请查看任务卡。</div></div>` : ""}
        ${queueResult.notice ? `<div class="warn-box" role="alert">${esc(queueResult.notice)}</div>` : ""}
        <div class="card">
          <strong>${esc(job.roomName)} · ${esc(job.agentName)}</strong>
          <div class="meta">${esc(MODE_LBL[job.mode] || job.mode)} · ${esc(job.label)}${job.triggerSeq?" · #"+Number(job.triggerSeq):""}</div>
          ${issue?'<details class="queue-technical"><summary>查看运行参数和用量</summary>':''}
          <div class="meta">派单 ${esc(job.jobId)}${job.revision ? " · 修订 " + esc(job.revision) : " · 未核实修订"}</div>
          <div class="meta">历史范围：${esc(rep.historyRange || HIST_LBL[pref.historyMode] || pref.historyMode || "按预算自动扩展")}</div>
          <div class="meta">输入预算：${esc(rep.inputBudget || (pref.context || 32000) + " 字")}${esc(window.AgentChatWorkspace.inputSize(rep))}</div>
          <div class="meta">模型窗口：${esc(rep.modelWindow || pref.contextWindow || "客户端默认")}${rep.windowStatus ? "（" + esc(rep.windowStatus) + "）" : ""}</div>
          <div class="meta">实传参数：${esc(rep.sent || "未核实")}</div>
          <div class="meta">实际运行模型：${esc(job.modelSource === "runtime" ? job.model : "未核实")}</div>
          ${rep.memoryDelivery ? `<div class="meta">确认记忆 ${Number(rep.memoryDelivery.count)} 条 · ${rep.memoryDelivery.written ? "已写入客户端，采用情况未核实" : "已组装，写入未核实"}</div>` : ""}
          ${rep.errorCode === "context_memory_conflict" ? '<div class="warn-box">记忆口径需核对，本次未调用模型。请在电脑端打开派单详情，选择本单口径后重派。</div>' : ""}
          ${job.triggerUsage && rep.reportedUsage ? '<div class="meta">当前尝试</div>' : ''}
          ${tokenReceipt(rep.reportedUsage)}
          ${issue?'</details>':''}
          ${window.AgentChatWorkspace?.triggerUsage?.(job.triggerUsage,esc)||''}
        </div>
        ${[issue].filter(Boolean).map(d =>
          `<div class="warn-box"><strong>${esc(d.title)}</strong><div>${esc(rep.errorDetail || d.advice)}</div>
          ${queueNotice(job.providerQueue,caps) || '<div class="meta">请核实原单和已生成的文件，避免重复执行。</div>'}</div>`).join("")}
        ${pendingActHtml}${tierInfoHtml}${deskNote}${unknownBox}${decHtml}${bodyForm}
        ${job.trigger ? `<div class="card"><strong>触发原文 #${job.trigger.seq}</strong><div class="preview-pre">${esc(job.trigger.text)}</div></div>` : ""}
        ${job.result ? `<div class="card"><strong>结果原文 #${job.result.seq}</strong><div class="preview-pre">${esc(job.result.text)}</div></div>` : ""}
      `;
      openSheet(`派单详情 · ${job.agentName}`, html, rid);
      const resume = $("#mob-resume-queue");
      if (resume) resume.onclick = () => resumeProviderQueue(rid,job,resume,
        () => resume.isConnected && sheetStillActive(myEpoch,myPrevGen,myNav,rid));
      if ($("#mob-body-submit")) {
        $("#mob-body-submit").onclick = async () => {
          const btn = $("#mob-body-submit");
          const txt = $("#mob-body-txt").value.trim();
          if (!txt || btn.disabled) return showNotice("请填写正文");
          btn.disabled = true;
          try {
            await api(`/spaces/${rid}/jobs/${encodeURIComponent(job.jobId)}/submit-body`, {
              operationId: opId(), attemptId: job.attemptId, memberConfigVer: job.memberConfigVer, text: txt,
            }, { roomId: rid });
            showNotice("已补交外部正文");
            closeSheet(true);
            await refresh();
          } catch (e) {
            btn.disabled = false;
            showNotice(e.message);
          }
        };
      }
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      if (err.status === 403) { purgeSpaceData(rid, err.message); return; }
      openSheet("派单详情", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  // 直接看稿（不要求先打开聊天；关闭/返回/换页即废止旧请求，绝不弹回！）
  function reviewPoint(point, label) {
    if (!point) return `<p class="meta">${label}无法定位，请在电脑核对。</p>`;
    const meta = [point.file, point.key, !point.header && point.location !== point.key && point.location].filter(Boolean);
    const conditions = [point.rowLabel, point.header || point.scope, point.numFmt].filter(Boolean);
    return `<div class="review-point">
      <b>${label}</b> · ${esc(meta.join(" · "))}
      ${conditions.length ? `<div class="meta">${esc(conditions.join(" · "))}</div>` : ""}
      <div class="review-quote">${esc(point.quote) || "（空白）"}</div>
      <small>修订 ${Number(point.revision)} · ${esc(point.sha256.slice(0,10))}${point.hasFormula ? " · 公式缓存值" : ""}
      ${point.truncated ? " · 片段已截短或隐去敏感内容" : ""}</small>
      ${point.problem ? `<div class="meta">${esc(point.problem)}</div>` : ""}</div>`;
  }

  function reviewSummary(card, key) {
    const brief = p => p ? (p.value !== "" ? [p.value,p.unit].filter(Boolean).join(" ") :
      p.quote.slice(0,40)+(p.quote.length>40?"…":"") || "空白") : "无法定位";
    const a=card.was[key], b=card.now[key], old=brief(a), now=brief(b);
    const changed = ["header","rowLabel","numFmt"].filter(k=>a?.[k]!==b?.[k]);
    if (a?.scope!==b?.scope && !changed.length) changed.push("scope");
    const context = p => changed.map(k=>p?.[k]).filter(Boolean).join(" · ");
    const diff = a && b && changed.length>0;
    return `<div class="review-line"><span>${key==="source"?"依据":"成果"}</span>
      <div>${old!==now ? `<span class="meta">${esc(old)} → </span>` : ""}<strong>${esc(now)}</strong>
      ${diff ? `<div class="meta">${esc(context(a)||"未标明")} → ${esc(context(b)||"未标明")}</div>` : ""}</div></div>`;
  }

  function reviewCard(card, index, canSend) {
    const adjacent = (links,count,label) => links.length ? `<div class="row-gap">${label} ${Number(count)} 处
      ${links.map(x=>`<button type="button" data-review-link="${esc(x.id)}" class="sm-btn">${esc(x.field)} · ${esc(x.file)} ${esc(x.key)} ›</button>`).join("")}
      ${count>links.length ? `<span class="meta">仅列前 ${links.length} 处，其余请在清单中查看。</span>` : ""}</div>` : "";
    return `<section class="card mob-review" data-review-index="${index}" tabindex="-1">
      <header><strong>${esc(card.field)}</strong><span>${card.status==="blocked"?"待定位":"待复核"}</span></header>
      <div class="meta">原口径 · ${esc(card.basis)}</div>
      <div class="review-reason">${esc(card.reasons.join("，"))}</div>
      ${reviewSummary(card,"source")}${reviewSummary(card,"target")}
      ${adjacent(card.upstream,card.upstreamCount,"先看依据")}${adjacent(card.affected,card.affectedCount,"影响")}
      <details class="review-evidence"><summary>查看前后原文</summary>
        ${["source","target"].map(k=>{
          const name = k==="source" ? "依据" : "成果";
          return reviewPoint(card.was[k],"原"+name)+reviewPoint(card.now[k],"现"+name);
        }).join("")}</details>
      ${card.feedback ? `<div class="review-last">${card.feedback.current?"最近意见":"历史意见，材料或关联已变"} · ${card.feedback.readAt?"电脑已阅":"电脑已收件"} · ${esc(fmtDate(card.feedback.at))}
        <div>${esc(card.feedback.note)}</div>
        ${card.feedback.resolution ? `<div class="meta">处理结论 · ${esc(card.feedback.resolution.issueNo)} ${esc(card.feedback.resolution.statusLabel)}：${esc(card.feedback.resolution.conclusion)}${card.feedback.resolution.evidenceVersionId ? "（证据版本 " + esc(card.feedback.resolution.evidenceVersionId.slice(-8)) + "）" : ""}</div>` : ""}
      </div>` : ""}
      ${canSend ? `<details class="review-form"><summary>请主笔复核</summary>
        <textarea aria-label="复核意见" maxlength="400" rows="2" placeholder="写下需要复核的内容（最多 400 字）"></textarea>
        <p class="meta">仅送到电脑待办，不会改稿、拍板或调用模型。</p>
        <button type="button" class="sm-btn primary" data-review-send>发送复核意见</button>
        <div role="status" class="review-response"></div></details>`:""}
    </section>`;
  }

  async function openReviewSheet(rid, options={}) {
    if (!hasSpace(rid) || rid !== st.selectedRoom) return;
    const epoch=st.authEpoch, nav=st.nav, gen=++st.previewReqGen, ctrl=beginSheetRequest();
    const active=()=>sheetStillActive(epoch,gen,nav,rid) && rid===st.selectedRoom && st.sheetRoomId===rid;
    const base=`/spaces/${rid}/artifacts/review-links`;
    const request={roomId:rid,signal:ctrl.signal,timeoutMs:40000};
    const title="只看材料变化";
    const q=new URLSearchParams();
    for (const k of ["link","stamp","offset"]) if (options[k]) q.set(k,options[k]);
    openSheet(title,'<p class="meta">正在核对已关联的位置…</p>',rid);
    try {
      const page=await api(base+(q.size?"?"+q:""),undefined,request);
      if (!active() || page.roomId!==rid) return;
      const caps=getRoomCaps(rid), canSend=page.canFeedback && caps.has("write") && caps.has("decide");
      const last=page.offset+page.items.length;
      openSheet(title,`<div class="review-overview">
        <div><b>${Number(page.pending)} 处待复核</b> · ${page.active-page.pending} 处可沿用</div>
        <button type="button" class="sm-btn" id="review-reload">刷新</button></div>
        <div class="meta">只检查已关联的位置。${!canSend ? "当前只读。":""}${page.pending>page.size?`第 ${page.offset+1}–${last} 处`:""}</div>
        ${page.items.map((c,i)=>reviewCard(c,i,canSend)).join("") || '<p class="meta">当前没有待复核的关联。</p>'}
        <div class="row-gap">
          ${page.offset?'<button class="sm-btn" id="review-prev" type="button">上一页</button>':""}
          ${last<page.pending?'<button class="sm-btn" id="review-next" type="button">下一页</button>':""}
        </div>`,rid);
      const body=$("#sheet-body");
      body.scrollTop=0;
      let sending=false;
      function go(next) {
        if (!active() || sending) return;
        if (Array.from(body.querySelectorAll(".review-form textarea")).some(t=>t.value.trim()) &&
             !confirm("切换后会清空未发送的意见，继续吗？")) return;
        openReviewSheet(rid,next);
      }
      $("#review-reload").onclick=()=>go({});
      if ($("#review-prev")) $("#review-prev").onclick=()=>go({stamp:page.stamp,offset:page.offset-page.size});
      if ($("#review-next")) $("#review-next").onclick=()=>go({stamp:page.stamp,offset:last});
      const focusCard=i=>{
        const el=body.querySelector(`[data-review-index="${i}"]`);
        if (el) { el.focus({preventScroll:true}); el.scrollIntoView({block:"start"}); }
      };
      if (options.link) focusCard(page.items.findIndex(c=>c.id===options.link));
      for (const el of body.querySelectorAll("[data-review-link]")) {
        el.onclick=()=>{
          const link=el.dataset.reviewLink, index=page.items.findIndex(c=>c.id===link);
          if (index>=0) focusCard(index);
          else go({link,stamp:page.stamp});
        };
      }
      for (const el of body.querySelectorAll("[data-review-index]")) {
        const item=page.items[Number(el.dataset.reviewIndex)], btn=el.querySelector("[data-review-send]");
        if (!btn) continue;
        const field=el.querySelector("textarea"), status=el.querySelector(".review-response");
        let pending;
        btn.onclick=async()=>{
          if (sending || !active() || btn.disabled) return;
          if (!field.value.trim()) {status.textContent="请填写复核意见。";field.focus();return;}
          pending ||= {operationId:opId(),stamp:item.stamp,note:field.value.trim()};
          // On a lost response, verify the original operation. Never generate a new ID to retry.
          sending=true; btn.disabled=true; field.readOnly=true; status.textContent="正在等电脑确认收件…";
          let ack, problem;
          try {
            ack=await api(base+"/"+encodeURIComponent(item.id)+"/feedback",pending,request);
          } catch (err) {
            problem=err;
            if (active() && (!err.status || err.status>=500)) {
              try {
                const check=await api(`/spaces/${rid}/operations/${encodeURIComponent(pending.operationId)}`,undefined,request);
                if (check.found) ack=check.receipt;
              } catch (verify) {
                if (verify.status===403 || verify.status===401) problem=verify;
              }
            }
          }
          if (!active()) return;
          sending=false;
          if (ack?.operationId===pending.operationId && ack.linkId===item.id && ack.feedbackSeq) {
            // Keep other unsubmitted opinions and the scroll position. This operation
            // never changes the evidence, and a concurrent edit invalidates the cursor.
            if (ack.previousStamp===page.stamp && ack.pageStamp) page.stamp=ack.pageStamp;
            const done=document.createElement("div");
            done.className="review-confirm";
            done.setAttribute("role","status");
            done.textContent=`电脑已收到复核意见 #${Number(ack.feedbackSeq)}。未改稿或拍板。刷新可查看已阅状态。`;
            el.querySelector(".review-last")?.remove();
            el.querySelector(".review-form").replaceWith(done);
            done.scrollIntoView({block:"nearest"});
            return;
          }
          if (problem?.status===401 || problem?.status===403) {closeSheet(true);handleError(problem);return;}
          if (problem?.status && problem.status<500) {
            status.textContent=problem.message || "未提交，请刷新后重新核对。";
            if (problem.status===409) return;
            pending=null; field.readOnly=false;
          } else {
            status.textContent="暂未确认收件。可用原编号重试，或查看本设备操作记录。";
            btn.textContent="用原编号重试";
          }
          btn.disabled=false;
        };
      }
    } catch (err) {
      if (!active() || err.name==="AbortError") return;
      if (err.status===401 || err.status===403) {closeSheet(true);handleError(err);return;}
      openSheet(title,`<p role="status">${esc(err.message || "暂时无法核对材料")}</p><button id="review-reload" type="button">重新读取首页</button>`,rid);
      $("#review-reload").onclick=()=>openReviewSheet(rid);
    }
  }

  async function openArtifactPreviewSheet(rid, vid, artId, offset = 0, sheet = 0) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    const pageLimit = 100;
    openSheet("成果只读看稿与核审", '<p class="meta">正在由电脑生成只读预览…</p>', rid);
    try {
      const q = new URLSearchParams({ offset: String(offset), limit: String(pageLimit), sheet: String(sheet) });
      const p = await api(`/spaces/${rid}/artifacts/${encodeURIComponent(vid)}/preview?${q}`, undefined, { roomId: rid, timeoutMs: 40000, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const caps = getRoomCaps(rid);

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
            `<div class="table-scroll"><table class="preview-table"><thead><tr><th>#</th>${headCols}</tr></thead><tbody>${bodyRows}</tbody></table></div>`;
        } else {
          bodyHtml = `${sheetTabs}<p class="meta">工作表为空或不可读。</p>`;
        }
      } else if (p.kind === "media") {
        if (p.canDownload && caps.has("download")) {
          let mediaSrc = p.inlineUrl;
          if (NATIVE?.getHeaders) {
            mediaSrc = await fetchAuthedBlobUrl(`/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}?disposition=inline`, rid);
            if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) { revokeBlobUrls(); return; }
          }
          bodyHtml = p.mediaType === "pdf"
            ? `<iframe class="preview-frame" title="PDF 预览" src="${esc(mediaSrc)}"></iframe>`
            : `<img class="preview-img" alt="成果图片" src="${esc(mediaSrc)}">`;
        } else {
          bodyHtml = '<div class="warn-box">查看图片/PDF 原件流需要下载权限，请在电脑端授权。</div>';
        }
      } else {
        bodyHtml = `<div class="warn-box">${esc(p.coverageNote)}</div>`;
      }

      if (["text", "docx", "xlsx"].includes(p.kind) && p.totalItems > 0) {
        const rem = Math.max(0, p.totalItems - p.shownEnd);
        pagerHtml = `<div class="pager-bar">` +
          `<span class="flex-fill">当前展示第 <strong>${p.shownStart}–${p.shownEnd}</strong> / 共 <strong>${p.totalItems}</strong>${rem > 0 ? `（尚有 ${rem} 处未展示）` : "（已到末尾）"}</span>` +
          (p.offset > 0 ? `<button type="button" class="sm-btn" id="pv-prev">上一页</button>` : "") +
          (p.hasMore ? `<button type="button" class="sm-btn primary" id="pv-next">下一页</button><button type="button" class="sm-btn" id="pv-end">跳到末尾</button>` : "") +
          `</div>`;
      }

      const warnBoxes = [];
      if (!p.isLatest) {
        warnBoxes.push(`<div class="warn-box"><strong>已有新版本（${esc(p.currentVersionId)}）</strong>：当前正在查看历史版本 ${esc(p.versionId)}，提交仅绑定当前所看版本与摘要，不会自动转到新版。</div>`);
      }
      if (p.approvalBlocked || p.kind === "media") {
        const note = p.kind === "media" ? "图片和 PDF 仅支持留意见或退回修改。"
          : p.kind === "xlsx" ? "未能完整核对表格，请下载原件查看。"
          : p.kind === "text" ? "文字预览不完整，仍可留意见或退回修改。" : "请在电脑上核对完整原件。";
        warnBoxes.push(`<div class="warn-box"><strong>已禁止整份批准</strong> · ${note}</div>`);
      } else if (!p.viewedComplete) {
        warnBoxes.push(`<div class="warn-box"><strong>内容尚未核对完整</strong>：翻阅完当前版本的全部页/工作表前已禁用正式批准；可随时留意见或退回修改。</div>`);
      }
      if ((p.warnings || []).length) {
        warnBoxes.push(`<div class="warn-box">${p.warnings.map((w) => `<div>• ${esc(w)}</div>`).join("")}</div>`);
      }

      const canApprove = caps.has("decide") && p.viewedComplete && !p.approvalBlocked && p.kind !== "media";
      const decideHtml = (caps.has("decide") || caps.has("write"))
        ? `<div class="card"><strong>绑定本版本核审（版本 ${esc(p.versionId)} · SHA-256 ${esc(p.sha256.slice(0, 12))}）</strong>` +
          `<textarea id="art-dec-note" rows="2" placeholder="输入核稿意见或退回修改要求…"></textarea>` +
          `<div class="row-gap">` +
          (caps.has("decide") ? `<button type="button" class="primary sm-btn" id="art-approve-btn" ${canApprove ? "" : "disabled"}>正式批准此版本</button>` : "") +
          (caps.has("decide") ? `<button type="button" class="danger sm-btn" id="art-return-btn">退回修改</button>` : "") +
          (caps.has("write") ? `<button type="button" class="sm-btn" id="art-comment-btn">留意见</button>` : "") +
          `</div></div>`
        : '<div class="meta">当前设备仅可只读查看。</div>';

      const dlAction = (p.canDownload && caps.has("download"))
        ? (NATIVE?.openExternalFile
          ? `<button type="button" class="sm-btn primary" data-download-art="${esc(rid)}:${esc(vid)}:${esc(p.path)}">用 WPS/外部应用打开 (${esc(fmtSize(p.size))})</button>`
          : (NATIVE
            ? `<button type="button" class="sm-btn" data-download-art="${esc(rid)}:${esc(vid)}:${esc(p.path)}">下载留存原件 (${esc(fmtSize(p.size))})</button>`
            : `<a class="btn-link sm-btn" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/artifacts/${encodeURIComponent(vid)}" target="_blank" rel="noopener">下载留存原件 (${esc(fmtSize(p.size))})</a>`))
        : "";
      const copyBodyBtn = p.kind === "text" && p.text
        ? `<button type="button" class="sm-btn" data-copy-text="${esc(p.text)}">复制正文</button>` : "";

      const spName = st.spaces.find((s) => s.id === rid)?.name || "";
      openSheet(`看稿 · ${p.path}`, `
        ${warnBoxes.join("")}
        <div class="meta">${spName ? esc(spName) + " · " : ""}当前查看版本：<strong>${esc(p.versionId)}</strong>${p.isLatest ? "（最新版）" : "（历史版）"} · ${esc(fmtSize(p.size))} · SHA-256 <code>${esc(p.sha256.slice(0, 16))}…</code></div>
        <div class="meta">${esc(p.coverageNote || "")} ${esc(p.recallNotice || "")}</div>
        ${pagerHtml}
        ${bodyHtml}
        <div class="row-gap">${dlAction}${copyBodyBtn}</div>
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
          showNotice(kind === "approve" ? "已绑定所看版本与摘要正式批准" : kind === "return" ? "已提交退回修改意见" : "已记录核稿意见");
          closeSheet(true);
          await refresh();
        };
        try {
          await submit(null);
        } catch (e) {
          if (e.status === 409 && e.data?.working && confirm(`${e.message}\n\n确认仍仅对当前所看留存版（${vid.slice(0, 10)}）提交？`)) {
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
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      if (err.status === 403) { purgeSpaceData(rid, err.message); return; }
      openSheet("成果预览", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  function workspaceChangedSheet(rid, dirId, relPath, source) {
    openSheet("请重新核对原件", `
      <div class="warn-box">电脑上的文件已变化，本次操作已停止。</div>
      <p class="meta">${esc(relPath)}</p>
      <button type="button" class="sm-btn primary" id="ws-reload">从第一页重新查看</button>`, rid);
    $("#ws-reload").onclick = () => openWorkspacePreviewSheet(rid, dirId, relPath, 0, 0, source);
  }

  async function openWorkspacePreviewSheet(rid, dirId, relPath, offset = 0, sheet = 0, source = {}, expected = "") {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    const pageLimit = 100;
    openSheet("工作区只读预览", '<p class="meta">正在由电脑生成工作区原件预览…</p>', rid);
    try {
      const q = new URLSearchParams({ dirId, path: relPath, offset: String(offset), limit: String(pageLimit), sheet: String(sheet) });
      if (expected) q.set("expectedSha256", expected);
      const p = await api(`/spaces/${rid}/workspace-file/preview?${q}`, undefined, { roomId: rid, timeoutMs: 40000, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      if (expected && p.sha256 !== expected) return workspaceChangedSheet(rid, dirId, relPath, source);
      const caps = getRoomCaps(rid);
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
            `<div class="table-scroll"><table class="preview-table"><thead><tr><th>#</th>${headCols}</tr></thead><tbody>${bodyRows}</tbody></table></div>`;
        } else {
          bodyHtml = `${sheetTabs}<p class="meta">工作表为空或不可读。</p>`;
        }
      } else {
        bodyHtml = `<div class="warn-box">${esc(p.coverageNote)}</div>`;
      }
      if (["text", "docx", "xlsx"].includes(p.kind) && p.totalItems > 0) {
        const rem = Math.max(0, p.totalItems - p.shownEnd);
        pagerHtml = `<div class="pager-bar">` +
          `<span class="flex-fill">当前展示第 <strong>${p.shownStart}–${p.shownEnd}</strong> / 共 <strong>${p.totalItems}</strong>${rem > 0 ? `（尚有 ${rem} 处未展示）` : "（已到末尾）"}</span>` +
          (p.offset > 0 ? `<button type="button" class="sm-btn" id="pv-prev">上一页</button>` : "") +
          (p.hasMore ? `<button type="button" class="sm-btn primary" id="pv-next">下一页</button><button type="button" class="sm-btn" id="pv-end">跳到末尾</button>` : "") +
          `</div>`;
      }
      const warnHtml = (p.warnings || []).length
        ? `<div class="warn-box">${p.warnings.map((w) => `<div>• ${esc(w)}</div>`).join("")}</div>` : "";
      let wsOpenBtn = "";
      if (caps.has("download") && (!p.supportsIdentity || p.canDownload !== false)) {
        if (NATIVE?.openExternalFile) {
          wsOpenBtn = `<button type="button" class="sm-btn primary" data-open-ws="${esc(rid)}|${esc(dirId)}|${esc(relPath)}" data-sha="${esc(p.sha256)}">用 WPS/外部应用打开 (${esc(fmtSize(p.size))})</button>`;
        } else {
          const dlQ = new URLSearchParams({ dirId, path: relPath, expectedSha256: p.sha256 }).toString();
          wsOpenBtn = `<a class="btn-link sm-btn primary" href="${apiBase()}/spaces/${encodeURIComponent(rid)}/workspace-file/download?${dlQ}" target="_blank" rel="noopener">下载原件 (${esc(fmtSize(p.size))})</a>`;
        }
      }
      const canRegister = caps.has("write") && p.canRegister !== false;
      const retainBtn = canRegister ? `<button type="button" class="sm-btn" id="ws-retain">${p.supportsIdentity ? "留存所看版本" : "登记电脑当前原件"}</button>` : "";
      const linkSource = source.messageId && canRegister
        ? `<label class="meta"><input type="checkbox" id="ws-link-source"> 确认是这条消息引用的文件，并关联留存</label>` : "";
      openSheet(`预览 · ${p.path}`, `
        <div class="warn-box"><strong>工作原件</strong> · ${p.supportsIdentity
          ? "电脑上改稿后需重新核对。下载的副本无法远程收回。"
          : "此电脑版本无法锁定内容，下载或登记前请在电脑确认原件未改动。"}</div>
        ${linkSource}
        <div class="row-gap">${wsOpenBtn}${retainBtn}</div>
        <div id="ws-retain-status" class="meta" role="status"></div>
        ${warnHtml}
        <div class="meta">相对路径：<strong>${esc(p.path)}</strong> · ${esc(fmtSize(p.size))} · SHA-256 <code>${esc(p.sha256.slice(0, 16))}…</code></div>
        <div class="meta">${esc(p.coverageNote || "")}</div>
        ${pagerHtml}
        ${bodyHtml}
      `, rid);
      const next = (pos, idx) => openWorkspacePreviewSheet(rid, dirId, relPath, pos, idx, source, p.sha256);
      if ($("#pv-prev")) $("#pv-prev").onclick = () => next(Math.max(0, p.offset - p.limit), sheet);
      if ($("#pv-next")) $("#pv-next").onclick = () => next(p.offset + p.limit, sheet);
      if ($("#pv-end")) $("#pv-end").onclick = () => next(Math.max(0, Math.floor((p.totalItems - 1) / p.limit) * p.limit), sheet);
      document.querySelectorAll("#sheet-body [data-pv-sheet]").forEach((b) => {
        b.onclick = () => next(0, Number(b.dataset.pvSheet));
      });
      const retain = $("#ws-retain");
      const link = $("#ws-link-source");
      const status = $("#ws-retain-status");
      let pending = null;
      if (retain) retain.onclick = async () => {
        if (retain.disabled || !sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
        if (!p.supportsIdentity && !pending && !confirm("旧版电脑不能核对文件变化。已确认电脑当前原件与所看版本一致，继续登记？")) return;
        pending ||= {
          dirId, path: relPath, registrationId: opId(), expectedSha256: p.sha256,
          ...(link?.checked ? { messageId: source.messageId, jobId: source.jobId || "" } : {}),
        };
        retain.disabled = true;
        if (link) link.disabled = true;
        status.textContent = "正在核对电脑原件…";
        try {
          const out = await api(`/spaces/${rid}/artifacts/register`, pending, { roomId: rid, timeoutMs: 40000 });
          if (myEpoch !== st.authEpoch || !hasSpace(rid)) return;
          loadSingleRoomArtifacts(rid, true);
          if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
          if (out.sha256 !== p.sha256 || !out.versionId) {
            status.textContent = "电脑回执与预览不符，请先核对成果列表，暂勿审批。";
            return;
          }
          showNotice("已留存所看版本");
          await openArtifactPreviewSheet(rid, out.versionId, out.artifactId, 0, 0);
        } catch (err) {
          if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
          if (err.status === 409) return workspaceChangedSheet(rid, dirId, relPath, source);
          if (err.status === 403 && err.data?.scope === "room") return purgeSpaceData(rid, err.message);
          status.textContent = err.message || "未收到登记回执，请核对后重试。";
          if (err.status === 403) return;
          retain.disabled = false;
          retain.textContent = "重试本次留存";
        }
      };
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      if (err.status === 403 && err.data?.scope === "room") { purgeSpaceData(rid, err.message); return; }
      if (err.status === 409) return workspaceChangedSheet(rid, dirId, relPath, source);
      openSheet("工作区预览失败", `<div class="warn-box">${esc(err.message)}</div>`, rid);
    }
  }

  async function openCompareSheet(rid, firstVid, secondVid) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("版本差异对比", '<p class="meta">正在对比版本…</p>', rid);
    try {
      const diff = await api(`/spaces/${rid}/artifacts/compare?first=${encodeURIComponent(firstVid)}&second=${encodeURIComponent(secondVid)}`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const changes = (diff.changes || []).slice(0, 60).map((c) =>
        `<div class="card"><div class="meta">${esc(c.location || c.kind || "")}${c.numbers ? " · " + esc(c.numbers) : ""}</div>` +
        (c.note ? `<div class="meta">${esc(c.note)}</div>` : "") +
        (c.before !== null && c.before !== undefined ? `<div class="meta">- ${esc(c.before)}${c.beforeFormula ? " [=" + esc(c.beforeFormula) + "]" : ""}</div>` : "") +
        (c.after !== null && c.after !== undefined ? `<div>+ ${esc(c.after)}${c.afterFormula ? " [=" + esc(c.afterFormula) + "]" : ""}</div>` : "") + `</div>`
      ).join("") || '<p class="meta">两个版本提取范围内无差异。</p>';
      const hintHtml = diff.desktopHint ? `<div class="warn-box">${esc(diff.desktopHint)}</div>` : "";
      const downHtml = diff.downgradeGuidance ? `<div class="warn-box">${esc(diff.downgradeGuidance)}</div>` : "";
      openSheet("版本差异对比", `<div class="meta">${esc(diff.coverage || "")}</div><div class="meta">对照 ${esc(firstVid)} → ${esc(secondVid)}</div>${hintHtml}${downHtml}${changes}`, rid);
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("版本差异对比", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openFinalConfirmSheet(rid, msgId) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("终稿确认（绑定任务快照）", '<p class="meta">正在拉取受影响任务清单…</p>', rid);
    try {
      const p = await api(`/spaces/${rid}/final-delivery/preview?msgId=${encodeURIComponent(msgId)}`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const caps = getRoomCaps(rid);
      const aff = p.affectedTasks || [];
      const listHtml = aff.length
        ? `<div class="warn-box">当前有 ${aff.length} 条未完成任务（快照版本 <code>${esc(p.previewVersion)}</code>）：<ul>` +
          aff.map((t) => `<li>#${t.triggerSeq} ${esc(t.agentName)}（${esc(t.status)}）· ${esc(t.triggerText)}</li>`).join("") + `</ul></div>`
        : '<p class="meta">当前无其他未完成任务。</p>';
      const btns = aff.length
        ? `<button type="button" class="primary sm-btn" id="mob-fd-keep">保留未完任务继续执行（推荐默认）</button>` +
          (caps.has("control")
            ? `<button type="button" class="danger sm-btn" id="mob-fd-cancel">确认收尾并取消上述未开始任务</button>`
            : '<span class="meta">取消他人任务需额外授予控场权限</span>')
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
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("终稿确认", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openOperationsSheet(rid) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("本设备近期操作回执", '<p class="meta">正在向电脑查询回执…</p>', rid);
    try {
      const { operations } = await api(`/spaces/${rid}/operations?limit=20`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const html = (operations || []).length ? operations.map((op) =>
        `<div class="card"><strong>${esc(op.action==="review_feedback"?"材料复核意见":op.action==="provider_resume"?"恢复成员队列":op.action)}</strong><div class="meta">${esc(fmtDate(op.at))} · ${esc(op.operationId)}</div>` +
        `<div class="meta">${esc(op.action==="review_feedback" ? "电脑已收件 #"+op.receipt.feedbackSeq+" · 未改稿或拍板" : op.action==="provider_resume" && op.receipt?.message || JSON.stringify(op.receipt).slice(0, 180))}</div></div>`
      ).join("") : '<p class="meta">本空间暂无此设备的历史操作回执。</p>';
      openSheet("本设备近期操作回执", html, rid);
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("操作回执", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  async function openMemberSheet(rid, aid) {
    const info = st.rooms.get(rid)?.info;
    const m = (info?.members || []).find((x) => x.id === aid);
    if (!m) return;
    const caps = getRoomCaps(rid);
    const opsBtns = caps.has("ops") && (m.hasBridgeCfg || m.bridgeRunning)
      ? `<div class="row-gap">` +
        (!m.bridgeRunning ? `<button type="button" class="sm-btn primary" id="mem-br-start">启动值守</button>` : "") +
        (m.bridgeRunning ? `<button type="button" class="sm-btn danger" id="mem-br-stop">停止值守</button>` : "") +
        `<button type="button" class="sm-btn" id="mem-br-restart">重启值守</button>` +
        `</div>`
      : (!m.hasBridgeCfg ? '<div class="meta">该成员未配置 A 模式托管命令（需在电脑端配置）。</div>' : "");
    const ctrlBtn = caps.has("control")
      ? `<button type="button" class="sm-btn ${m.muted ? "primary" : "danger"}" id="mem-mute-btn">${m.muted ? "解除单成员熔断" : "熔断此成员"}</button>`
      : "";
    openSheet(`成员 · ${m.name}`, `
      <div class="card">
        <div class="row-gap row-between">
          <strong>${m.isLead ? "[牵头] " : ""}${esc(m.name)}</strong>
          <span class="badge ${m.muted ? "err" : m.online ? "run" : ""}">${esc(m.muted ? "已熔断" : (m.liveness?.label || "离线"))}</span>
        </div>
        <div class="meta">角色：${esc(m.role || "未设置")} · 接入：${esc(MODE_LBL[m.mode] || m.mode)}${m.model ? " · 配置模型 " + esc(m.model) : ""}</div>
        <div class="meta">托管值守：${m.bridgeRunning ? "运行中" : (m.hasBridgeCfg ? "已停止" : "未配置")}</div>
        ${opsBtns}
        <div class="row-gap">
          ${caps.has("dispatch") ? `<button type="button" class="sm-btn" id="mem-at-btn">@ 提及 ${esc(m.name)}</button>` : ""}
          ${ctrlBtn}
          <button type="button" class="sm-btn" id="mem-log-btn">查看运行日志</button>
        </div>
      </div>
      <div id="mem-log-box" hidden><div class="section-hd">最近运行日志</div><pre id="mem-log-pre" class="thought-pre"></pre></div>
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
      insertMentionAtCursor(m.name);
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

  function tokenReceipt(u,calls) {
    if (!u) return '';
    const coverage = calls == null ? '' : '（覆盖 ' + Number(u.calls) + '/' + Number(calls) + ' 次）';
    const cache = u.cacheRead == null ? '' : '，其中缓存读取 ' + Number(u.cacheRead);
    return `<div class="meta client-tokens">客户端回报${coverage}　${Number(u.total)} Token · 输入 ${Number(u.input)}${cache} · 输出 ${Number(u.output)}</div>`;
  }

  async function openGuardSheet(rid) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("本群 Token 与进程监控", '<p class="meta">正在读取监控数据…</p>', rid);
    try {
      const g = await api(`/spaces/${rid}/guard`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      const caps = getRoomCaps(rid);
      const rows = (g.members || []).map((m) =>
        `<div class="card"><div class="row-gap row-between">` +
        `<strong>${esc(m.name)}</strong><span class="badge ${m.muted ? "err" : m.bridgeRunning ? "run" : ""}">${m.muted ? "已熔断" : (m.bridgeRunning ? "值守运行中" : "未运行")}</span></div>` +
        `<div class="meta">调用 ${m.calls} 次 · 约 ${m.tokens} tokens${m.lastMs ? ` · 上次耗时 ${(m.lastMs / 1000).toFixed(1)}s` : ""}</div>` +
        tokenReceipt(m.reportedUsage,m.calls) +
        `<div class="row-gap"><button type="button" class="sm-btn" data-open-member="${esc(rid)}:${esc(m.id)}">管理值守与日志</button></div></div>`
      ).join("") || '<p class="meta">当前空间暂无成员。</p>';
      openSheet("本群 Token 与进程监控", `
        <div class="card">
          <strong>本群累计：${g.totalCalls} 次调用 · 估算 ${g.totalTokens} Token</strong>
          ${tokenReceipt(g.reportedUsage,g.totalCalls) || '<div class="meta">客户端未回报 Token 数</div>'}
          ${g.departedCalls ? `<div class="meta">含已离开成员 ${Number(g.departedCalls)} 次调用，估算 ${Number(g.departedTokens)} Token</div>` : ''}
          <div class="meta">上限沿用字符估算。费用和剩余额度以服务商账单为准。</div>
          <div class="meta">省 Token 拦截：${g.blockedCount} 次 · 全局总熔断：${g.globalPaused ? "已开启" : "正常"}</div>
          ${caps.has("ops") ? `<div class="row-gap"><button type="button" class="sm-btn primary" data-bridge-all="${esc(rid)}:start_all">全员启动值守</button><button type="button" class="sm-btn danger" data-bridge-all="${esc(rid)}:stop_all">全员停止值守</button></div>` : ""}
        </div>
        ${rows}
      `, rid);
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("监控读取失败", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  function openSearchSheet(rid) {
    openSheet("搜索本群历史消息", `
      <form id="mob-search-form" class="row-gap">
        <input id="mob-search-inp" type="search" required placeholder="输入关键词搜索本群消息…" class="search-term">
        <button type="submit" class="sm-btn primary">搜索</button>
      </form>
      <div id="mob-search-out" class="search-items"><p class="meta">输入关键词后点击搜索。</p></div>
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
          `<div class="card"><div class="row-gap row-between"><strong>#${m.seq} ${esc(m.authorName || m.author_name || "")}</strong><span class="meta">${esc(fmtDate(m.ts))}</span></div>` +
          `<div class="meta search-body">${esc((m.text || "").slice(0, 260))}</div></div>`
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
      <form id="mob-room-edit-form" class="room-edit-fields">
        <label class="room-edit-label">空间名称<input id="ed-rm-name" required maxlength="80" value="${esc(room.name)}"></label>
        <label class="room-edit-label">项目分组<input id="ed-rm-grp" maxlength="40" value="${esc(room.groupName || "")}" placeholder="如：干活、项目"></label>
        <label class="room-edit-label">协作模式<select id="ed-rm-mode">${modeOpts}</select></label>
        <label class="room-edit-label">主题/说明<textarea id="ed-rm-topic" rows="2" maxlength="300">${esc(room.topic || "")}</textarea></label>
        <label class="row-gap room-check"><input type="checkbox" id="ed-rm-pin" ${room.pinned ? "checked" : ""}> 置顶到空间列表顶部</label>
        <label class="row-gap room-check"><input type="checkbox" id="ed-rm-done" ${room.status === "done" ? "checked" : ""}> 标记本项目已完成</label>
        <div class="row-gap">
          <button type="submit" class="primary sm-btn flex-fill">保存空间设置</button>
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
      <form id="mob-new-room-form" class="room-edit-fields">
        <label class="room-edit-label">空间名称<input id="new-rm-name" required maxlength="80" placeholder="例如：新项目评审"></label>
        <label class="room-edit-label">项目分组<input id="new-rm-grp" maxlength="40" placeholder="例如：干活"></label>
        <label class="room-edit-label">协作模式<select id="new-rm-mode">${modeOpts}</select></label>
        <label class="room-edit-label">主题说明（可选）<textarea id="new-rm-topic" rows="2" maxlength="300" placeholder="简述本空间目标或背景…"></textarea></label>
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
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("近期派单与消耗总览", '<p class="meta">正在加载近期派单…</p>');
    try {
      const wb = await api("/workboard", undefined, { signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      const activeJobs = (wb.items || []).slice(0, 30).map((j) =>
        `<div class="card"><div class="row-gap row-between"><strong>${esc(j.roomName)} · ${esc(j.agentName)}</strong><span class="badge ${j.status === "completed" ? "" : "run"}">${esc(j.label || j.status)}</span></div>` +
        `<div class="meta">#${j.triggerSeq} · ${esc(j.step || j.reason || fmtDate(j.updatedAt))}</div>` +
        `<div class="row-gap"><button type="button" class="sm-btn" data-open-job="${esc(j.roomId)}:${esc(j.jobId)}">查看回执</button></div></div>`
      ).join("") || '<p class="meta">暂无近期派单记录。</p>';
      const roomStats = (wb.rooms || []).map((r) =>
        `<div class="card"><div class="row-gap row-between"><strong>${esc(r.name)}</strong><span class="meta">${r.calls}次 · ${r.tokens} tok</span></div>` +
        `<div class="row-gap"><button type="button" class="sm-btn" data-space="${esc(r.id)}">进入空间</button></div></div>`
      ).join("");
      openSheet("近期派单与消耗总览", `
        <div class="meta">全局状态：${wb.globalPaused ? "已开启总熔断" : "正常运行"} · 已授权空间 ${(wb.rooms || []).length} 个（仅展示近期 80 条按授权过滤结果）</div>
        <div class="section-hd">近期派单</div>${activeJobs}
        <div class="section-hd">各空间消耗统计</div>${roomStats}
      `);
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("总览加载失败", `<p class="meta">${esc(err.message)}</p>`);
    }
  }

  async function openThoughtSheet(rid, mid) {
    const myEpoch = st.authEpoch;
    const myNav = st.nav;
    const myPrevGen = ++st.previewReqGen;
    const ctrl = beginSheetRequest();
    openSheet("过程记录", '<p class="meta">正在加载过程记录…</p>', rid);
    try {
      const res = await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/thought`, undefined, { roomId: rid, signal: ctrl.signal });
      if (!sheetStillActive(myEpoch, myPrevGen, myNav, rid)) return;
      openSheet(`过程记录 · #${res.seq} ${res.authorName}`, `<pre class="thought-pre">${esc(res.thought || "（无过程记录内容）")}</pre>`, rid);
    } catch (err) {
      if (err.name === "AbortError" || !sheetStillActive(myEpoch, myPrevGen, myNav)) return;
      openSheet("过程记录", `<p class="meta">${esc(err.message)}</p>`, rid);
    }
  }

  // Level 3：微信群聊风格「聊天信息」页（成员头像网格 + 分组控场列表）
  function openRoomMoreSheet(rid) {
    const info = st.rooms.get(rid)?.info;
    if (!info) return;
    const room = info.room;
    const caps = getRoomCaps(rid);
    const mems = info.members || [];
    const hasOps = caps.has("ops") && mems.some((m) => m.hasBridgeCfg || m.bridgeRunning);
    const gs = info.guardSummary || {};

    const memGrid = mems.length
      ? `<div class="member-grid">` + mems.map((m) => {
          const stKey = m.muted ? "muted" : (m.liveness?.state || (m.online ? "online" : "offline"));
          return `<button type="button" class="member-cell" data-open-member="${esc(rid)}:${esc(m.id)}" data-state="${esc(stKey)}" data-muted="${String(Boolean(m.muted))}">` +
            `<span class="member-cell-av ${avColor(m.name)}">${esc(avChar(m.name))}<span class="member-cell-dot" aria-hidden="true"></span></span>` +
            `<span class="member-cell-name">${m.isLead ? "★" : ""}${esc(m.name)}</span></button>`;
        }).join("") + `</div>`
      : "";

    const rows1 = [];
    rows1.push(`<button type="button" class="sheet-row" id="rm-act-arts"><span>本空间成果</span><span class="meta">查看 ›</span></button>`);
    rows1.push(`<button type="button" class="sheet-row" id="rm-act-search"><span>查找聊天记录</span><span class="meta">›</span></button>`);
    rows1.push(`<button type="button" class="sheet-row" id="rm-act-todo"><span>本空间待办与任务</span><span class="meta">›</span></button>`);
    rows1.push(`<button type="button" class="sheet-row" id="rm-act-guard"><span>监控与 Token 统计</span><span class="meta">${gs.calls || 0} 次 ›</span></button>`);

    const rows2 = [];
    if (caps.has("control")) {
      if (!room.locked && room.status !== "ended") {
        rows2.push(`<button type="button" class="sheet-row" id="rm-act-disc"><span>${room.discussing ? "结束讨论 · 直接开干" : "重新进入讨论"}</span><span class="meta">${room.discussing ? "当前讨论中" : "当前自由执行"} ›</span></button>`);
      } else {
        rows2.push(`<button type="button" class="sheet-row" id="rm-act-reopen"><span>开启新一轮</span><span class="meta">›</span></button>`);
      }
      rows2.push(`<button type="button" class="sheet-row" id="rm-act-ctrl"><span>${room.paused ? "恢复本空间" : "暂停本空间"}</span><span class="meta">${room.paused ? "已暂停" : "运行中"} ›</span></button>`);
      rows2.push(`<button type="button" class="sheet-row" id="rm-act-edit"><span>空间名称、分组与归档</span><span class="meta">›</span></button>`);
    }
    if (hasOps) {
      rows2.push(`<button type="button" class="sheet-row" data-bridge-all="${esc(rid)}:start_all"><span>全员启动值守</span><span class="meta">›</span></button>`);
      rows2.push(`<button type="button" class="sheet-row" data-bridge-all="${esc(rid)}:stop_all"><span class="danger-text">全员停止值守</span><span class="meta">›</span></button>`);
    }

    const rows3 = [];
    if (caps.has("download")) rows3.push(`<button type="button" class="sheet-row" id="rm-act-export"><span>导出对话 Markdown</span><span class="meta">›</span></button>`);
    rows3.push(`<button type="button" class="sheet-row" id="rm-act-ops"><span>本设备操作回执</span><span class="meta">›</span></button>`);

    openSheet(`聊天信息 (${mems.length})`, `
      ${memGrid}
      <div class="sheet-group">${rows1.join("")}</div>
      ${rows2.length ? `<div class="sheet-group">${rows2.join("")}</div>` : ""}
      <div class="sheet-group">${rows3.join("")}</div>
    `, rid);

    const bind = (id, fn) => { const b = $("#" + id); if (b) b.onclick = fn; };
    bind("rm-act-arts", () => { closeSheet(true); openRoomArtifactsView(rid); });
    bind("rm-act-search", () => openSearchSheet(rid));
    bind("rm-act-todo", () => { closeSheet(true); st.todoRoomId = rid; st.todoSeg = "tasks"; setNav("todo"); });
    bind("rm-act-guard", () => openGuardSheet(rid));
    bind("rm-act-ctrl", () => { closeSheet(true); $("#btn-control").click(); });
    bind("rm-act-disc", () => { closeSheet(true); $("#btn-discussion").click(); });
    bind("rm-act-reopen", () => { closeSheet(true); $("#btn-reopen").click(); });
    bind("rm-act-edit", () => openRoomSettingsSheet(rid));
    bind("rm-act-export", () => { closeSheet(true); $("#btn-export").click(); });
    bind("rm-act-ops", () => openOperationsSheet(rid));
  }

  function openRoomArtifactsView(rid) {
    if (!rid) return;
    st.artScope = "room";
    st.artReturnToChat = (st.nav === "chat");
    st.outputOnly = false;
    resetArtFilters();
    st.artScrollTop = 0;
    setNav("artifacts");
    loadRoomOutputs(rid);
  }

  function openPcStatusSheet() {
    const online = $("#connection")?.dataset?.online === "true";
    const host = st.device?.hostName || "本机电脑";
    const devLbl = st.device?.label || "我的手机";
    const remSec = st.expiresAt > Date.now() ? (st.expiresAt - Date.now()) / 1000 : 0;
    const remTxt = remSec > 0 ? fmtRemain(remSec) : "有效";
    const ka = st.keepAlive;
    const kaTxt = ka?.enabled
      ? (ka.permanent ? "已开启 · 一直保持" : `已开启 · 剩余 ${fmtRemain(ka.remainingSec)}`)
      : "未开启";
    openSheet("电脑连接与授权状态", `
      <div class="card">
        <div class="row-gap row-between">
          <strong>${esc(host)}</strong>
          <span class="badge ${online ? "run" : "err"}">${online ? "在线" : "离线"}</span>
        </div>
        <div class="meta">当前设备：${esc(devLbl)}</div>
        <div class="meta">本次授权剩余：<strong>${esc(remTxt)}</strong></div>
        <div class="meta">电脑外出防休眠：${esc(kaTxt)}</div>
        ${st.lastSyncAt ? `<div class="meta">上次同步时间：${esc(fmtTime(st.lastSyncAt))}</div>` : ""}
      </div>
      <div class="sheet-group">
        <button type="button" class="sheet-row" id="pc-sh-probe"><span>测通电脑延迟</span><span class="meta">${st.lastProbeMs != null ? st.lastProbeMs + "ms ›" : "测通 ›"}</span></button>
        <button type="button" class="sheet-row" id="pc-sh-sync"><span>立即同步数据</span><span class="meta">›</span></button>
        <button type="button" class="sheet-row" id="pc-sh-follow"><span>持续跟随电脑当前空间</span><span class="meta">${st.followDesktop ? "已开启" : "关闭"} ›</span></button>
        <button type="button" class="sheet-row" id="pc-sh-me"><span>前往「我」查看全部设置</span><span class="meta">›</span></button>
      </div>
    `);
    if ($("#pc-sh-probe")) $("#pc-sh-probe").onclick = () => { closeSheet(true); probeHealth(); };
    if ($("#pc-sh-sync")) $("#pc-sh-sync").onclick = () => { closeSheet(true); refresh(); connectSSE(); showNotice("正在重新同步…"); };
    if ($("#pc-sh-follow")) $("#pc-sh-follow").onclick = () => { closeSheet(true); toggleFollowDesktop(); };
    if ($("#pc-sh-me")) $("#pc-sh-me").onclick = () => { closeSheet(true); setNav("me"); };
  }

  // ==================== 辅助交互（光标保留 @ 插入、跟随开关、顶栏菜单） ====================
  function insertMentionAtCursor(name) {
    const inp = $("#entry");
    if (!inp) return;
    const val = inp.value;
    const start = typeof inp.selectionStart === "number" ? inp.selectionStart : val.length;
    const end = typeof inp.selectionEnd === "number" ? inp.selectionEnd : val.length;
    const before = val.slice(0, start);
    const after = val.slice(end);
    const replaceTrailingAt = before.endsWith("@");
    const prefix = replaceTrailingAt ? before.slice(0, -1) : (before && !/\s$/.test(before) ? before + " " : before);
    const inserted = `@${name} `;
    inp.value = prefix + inserted + after;
    const nextPos = prefix.length + inserted.length;
    inp.focus();
    try { inp.setSelectionRange(nextPos, nextPos); } catch (_) {}
    if ($("#quick-at-bar")) $("#quick-at-bar").hidden = true;
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (r) { r.draft = inp.value; r.draftRev = (r.draftRev || 0) + 1; scheduleRoomBackup(rid); }
  }

  async function toggleFollowDesktop() {
    st.followDesktop = !st.followDesktop;
    if (st.followDesktop) st.lastTypingAt = 0;
    if ($("#follow-btn")) $("#follow-btn").setAttribute("aria-pressed", String(st.followDesktop));
    updateSyncMeta($("#connection")?.dataset?.online === "true");
    if (st.followDesktop && st.desktopFocus?.roomId && hasSpace(st.desktopFocus.roomId)) {
      await enterRoom(st.desktopFocus.roomId, false, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
      showNotice("已开启持续跟随（操作中不会打断，手动切空间即解除）");
    } else if (!st.followDesktop) {
      hideFollowHint();
      showNotice("已关闭持续跟随");
    }
  }

  function closePlusMenu() {
    const m = $("#top-plus-menu");
    const b = $("#top-plus-btn");
    if (m) m.hidden = true;
    if (b) b.setAttribute("aria-expanded", "false");
  }

  // ==================== 事件绑定 ====================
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
        $("#pair-help").textContent = `申请配对失败：${err.message || "无法连接电脑端，请检查私网连接后重试"}`;
        if ($("#pair-retry-row")) $("#pair-retry-row").hidden = false;
      }
      showNotice(err.message || "申请配对失败");
      handleError(err);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = prevTxt || "申请配对"; }
    }
  };

  if ($("#pair-check-now")) $("#pair-check-now").onclick = () => finishPair({ manual: true });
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
  if ($("#pair-probe-btn")) $("#pair-probe-btn").onclick = () => probeHealth();

  $("#connection").onclick = () => {
    if (st.pendingPair) finishPair({ manual: true });
    else if (st.device) { showNotice("正在重新同步电脑状态…"); refresh(); connectSSE(); }
    else if (!pairCode && (!NATIVE?.hasSession || NATIVE.hasSession())) tryBootSignedIn();
    else if (!NATIVE?.hasOrigin || NATIVE.hasOrigin()) probeHealth();
  };

  if ($("#home-btn")) $("#home-btn").onclick = () => { if (st.device) setNav("spaces"); };
  if ($("#rail-toggle")) $("#rail-toggle").onclick = () => {
    document.body.dataset.railCollapsed = String(document.body.dataset.railCollapsed !== "true");
  };
  if ($("#follow-btn")) $("#follow-btn").onclick = () => toggleFollowDesktop();
  if ($("#continue-btn")) {
    $("#continue-btn").onclick = () => {
      if (st.desktopFocus?.roomId && hasSpace(st.desktopFocus.roomId)) {
        enterRoom(st.desktopFocus.roomId, true, st.desktopFocus.view === "artifacts" ? "artifacts" : "chat");
      }
    };
  }
  if ($("#follow-hint-go")) {
    $("#follow-hint-go").onclick = () => {
      const f = st.deferredFocus;
      hideFollowHint();
      if (f?.roomId && hasSpace(f.roomId)) {
        enterRoom(f.roomId, false, f.view === "artifacts" ? "artifacts" : "chat");
      }
    };
  }
  if ($("#follow-hint-close")) $("#follow-hint-close").onclick = () => hideFollowHint();

  if ($("#refresh-all")) $("#refresh-all").onclick = () => refresh("manual");
  if ($("#me-refresh-row")) $("#me-refresh-row").onclick = () => { refresh("manual"); showNotice("正在刷新同步…"); };

  // 断网退出诚实提示：必须区分电脑撤销成功与未确认！
  $("#logout-btn").onclick = async () => {
    if (!confirm("确认退出登录并撤销本机授权？")) return;
    let revokedOnPc = false;
    try {
      await api("/logout", {}, { timeoutMs: 8000 });
      revokedOnPc = true;
    } catch (_) {
      revokedOnPc = false;
    }
    signedOut(
      revokedOnPc
        ? "已退出登录，电脑端授权已撤销，下次使用请重新扫码配对。"
        : "本机已退出，电脑端撤销未确认，请在电脑端核对。",
      true
    );
  };

  $("#sheet-close").onclick = () => closeSheet(true);
  if ($("#sheet")) {
    $("#sheet").addEventListener("cancel", () => {
      st.previewReqGen += 1;
      abortSheetRequest();
      revokeBlobUrls();
      st.sheetRoomId = "";
    });
  }
  $("#btn-older").onclick = () => syncRoom(st.selectedRoom, true);
  $("#btn-ops").onclick = () => st.selectedRoom && openOperationsSheet(st.selectedRoom);
  $("#prefs-toggle").onclick = () => { $("#prefs-panel").hidden = !$("#prefs-panel").hidden; };
  if ($("#prefs-summary-bar")) {
    $("#prefs-summary-bar").onclick = () => {
      if ($("#composer-drawer")) $("#composer-drawer").hidden = false;
      if ($("#prefs-panel")) $("#prefs-panel").hidden = false;
      if ($("#composer-more-btn")) $("#composer-more-btn").setAttribute("aria-expanded", "true");
    };
  }
  if ($("#pref-clear-btn")) {
    $("#pref-clear-btn").onclick = () => {
      const rid = st.selectedRoom;
      const r = st.rooms.get(rid);
      if (!r) return;
      r.prefs = EMPTY_PREFS();
      r.modelError = "";
      applyRoomComposerToDom(rid);
      saveRoomBackup(rid);
      showNotice("已恢复当前空间默认参数");
    };
  }
  if ($("#pref-approved-models")) {
    $("#pref-approved-models").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-pick-model]");
      if (!btn) return;
      const rid = st.selectedRoom;
      const r = st.rooms.get(rid);
      if (!r || st.roomLoading) return;
      r.prefs.model = btn.dataset.pickModel || "";
      r.modelError = "";
      applyRoomComposerToDom(rid);
      saveRoomBackup(rid);
      showNotice(r.prefs.model ? `已选用已批准模型：${r.prefs.model}（请确认后手动发送）` : "已恢复沿用默认模型（请确认后手动发送）");
    });
  }

  // 绑定每个参数输入框到当前空间隔离态
  const bindPrefInput = (id, key) => {
    const el = $(id);
    if (!el) return;
    const sync = () => {
      const rid = st.selectedRoom;
      const r = st.rooms.get(rid);
      if (!r || st.roomLoading) return;
      r.prefs[key] = el.value.trim ? el.value.trim() : el.value;
      if (key === "model" && r.modelError) {
        r.modelError = "";
        renderApprovedModels(rid);
      } else if (key === "model") {
        renderApprovedModels(rid);
      }
      renderPrefsSummary(rid);
      scheduleRoomBackup(rid);
    };
    el.addEventListener("input", sync);
    el.addEventListener("change", sync);
  };
  bindPrefInput("#pref-model", "model");
  bindPrefInput("#pref-effort", "effort");
  bindPrefInput("#pref-context", "context");
  bindPrefInput("#pref-history", "historyMode");
  bindPrefInput("#pref-output", "output");
  function renderSelectionNumbers(value) {
    const el=$("#pref-seq-count");
    if (!el) return;
    try {
      const picks=AgentChatWorkspace.selectionNumbers(value);
      el.removeAttribute("data-error");
      $("#pref-seqs")?.removeAttribute("aria-invalid");
      el.textContent=picks.length ? `指定 ${picks.length} 条 · `+picks.slice(0,4).map(n=>"#"+n).join("、")+(picks.length>4?"…":"") : "";
    } catch(err) {
      el.textContent=err.message;
      el.setAttribute("data-error","");
      $("#pref-seqs")?.setAttribute("aria-invalid","true");
    }
  }
  bindPrefInput("#pref-seqs", "selectedSeqs");
  $("#pref-seqs")?.addEventListener("input",e=>renderSelectionNumbers(e.target.value));

  // P1-4：每次选择使用独立临时 input 元素及独立回调闭包，旧回调绝不读取/清除/消费新锁！
  $("#btn-upload").onclick = () => {
    const rid = st.selectedRoom;
    if (!rid || st.roomLoading || st.rooms.get(rid)?.info?.room?.id !== rid) {
      showNotice("目标空间仍在同步中，同步完成前禁止上传");
      return;
    }
    // 发起新选择时立刻作废所有历史未完成的旧选择锁
    invalidateAllPickLocks();
    const pickerEl = document.createElement("input");
    pickerEl.type = "file";
    pickerEl.hidden = true;
    document.body.appendChild(pickerEl);
    const myLock = {
      pickId: ++st.uploadPickSeq,
      authEpoch: st.authEpoch,
      origin: currentOrigin(),
      deviceId: st.device?.id || "",
      roomId: rid,
      roomSwitchGen: st.roomSwitchGen,
      active: true,
      invalidated: false,
      el: pickerEl,
    };
    st.latestPickId = myLock.pickId;
    st.pickLocks.set(myLock.pickId, myLock);
    const cleanupPicker = () => {
      myLock.active = false;
      st.pickLocks.delete(myLock.pickId);
      if (pickerEl.parentNode) {
        try { pickerEl.remove(); } catch (_) {}
      }
    };
    pickerEl.addEventListener("cancel", cleanupPicker, { once: true });
    pickerEl.addEventListener("change", (ev) => {
      const f = ev.target.files?.[0];
      myLock.active = false;
      if (pickerEl.parentNode) {
        try { pickerEl.remove(); } catch (_) {}
      }
      if (!f) {
        st.pickLocks.delete(myLock.pickId);
        return;
      }
      handleFileUpload(f, myLock);
    }, { once: true });
    pickerEl.click();
  };

  $("#pending-op-check").onclick = () => st.selectedRoom && reconcilePendingOp(st.selectedRoom);
  $("#pending-op-retry").onclick = () => st.selectedRoom && retryPendingMessage(st.selectedRoom);
  $("#pending-op-drop").onclick = () => st.selectedRoom && cancelPendingOp(st.selectedRoom);
  if ($("#pending-upload-clear")) {
    $("#pending-upload-clear").onclick = () => {
      const rid = st.selectedRoom;
      const r = st.rooms.get(rid);
      if (!r || !(r.pendingUploads?.length)) return;
      removePendingUpload(rid, "");
      renderPendingOpBar(rid);
      showNotice("已清除待核实上传提示");
    };
  }
  if ($("#pending-upload-list")) {
    $("#pending-upload-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-clear-upload-id]");
      if (!btn) return;
      const rid = st.selectedRoom;
      if (!rid) return;
      removePendingUpload(rid, btn.dataset.clearUploadId || "");
      renderPendingOpBar(rid);
      showNotice("已清除该条待核实上传提示");
    });
  }
  $("#reply-clear").onclick = () => {
    const r = st.rooms.get(st.selectedRoom);
    if (r) { r.replyTo = null; r.draftRev = (r.draftRev || 0) + 1; saveRoomBackup(st.selectedRoom); }
    $("#reply-preview").hidden = true;
  };

  // All shared data is read on demand; rights and room generation are rechecked
  // before a delayed response may touch a draft. No raw notes enter /sync.
  const kitSpace=rid=>st.spaces.find(s=>s.id===rid);
  const kitReady=rid=>!!st.device && st.selectedRoom===rid && !st.roomLoading &&
    !!kitSpace(rid)?.composeTools && kitSpace(rid).capabilities?.includes("write") &&
    st.rooms.get(rid)?.info?.room?.id===rid && st.rooms.get(rid).info.capabilities?.includes("write");
  const kitCount=()=>st.spaces.reduce((n,s)=>n+(s.activity?.newResults||0),0);
  const mobileKit=window.AgentChatWorkspace?.create({
    context(feed) {
      const rid=st.selectedRoom;
      if(!feed&&!kitReady(rid)){showNotice("请先同步已获发言权限的空间");return null;}
      return {rid,name:kitSpace(rid)?.name,gen:st.roomSwitchGen,device:st.device?.id,epoch:st.authEpoch,
        count:kitCount(),spaces:st.spaces.map(s=>[s.id,s.capabilities?.includes("write")])};
    },
    valid:(c,feed)=>!!st.device && c.device===st.device.id && c.epoch===st.authEpoch &&
      (feed?c.spaces.every(([id,write])=>kitSpace(id) && (!write||kitSpace(id).capabilities?.includes("write"))):
        c.gen===st.roomSwitchGen&&kitReady(c.rid)),
    spaces:()=>st.spaces, op:opId,
    feed:q=>api("/returns?"+new URLSearchParams(q)),
    forecast:(rid,body)=>api(`/spaces/${rid}/compose/preview`,body,{roomId:rid}),
    read:rid=>api(`/spaces/${rid}/compose`,undefined,{roomId:rid}),
    change:(rid,body)=>api(`/spaces/${rid}/compose`,body,{roomId:rid}),
    refresh:()=>refresh("compose"),
    submit:stamp=>sendComposerMessage(stamp),
    error:err=>{
      if(err.status===401) handleError(err);
      else if(err.status===403) {mobileKit.close();showNotice(err.message);refresh("rights");}
      else if(!mobileKit.isOpen())showNotice(err.message);
    },
    jump:i=>jumpToRoomMessage(i.roomId,i.id),
    snapshot(c){
      const r=st.rooms.get(c.rid);
      const block=r?.pendingOp?"请先核实上一次发送。":r?.replyTo||r?.pendingUploads?.length?
        "请先处理附件和引用。接力只共享文字。":"";
      return {text:$("#entry").value,version:r?.handoffVersion||"",block,hasPicks:!!r?.evidence};
    },
    set(c,text,version){
      if(!kitReady(c.rid)) throw Error("空间已变化，请刷新后再试");
      const r=st.rooms.get(c.rid);
      if(r.pendingOp) throw Error("请先核实上一次发送。");
      r.handoffVersion=version;
      $("#entry").value=text;
      $("#entry").dispatchEvent(new Event("input",{bubbles:true}));
      if(!saveRoomBackup(c.rid)) showNotice("本机存储不可用，请保持页面打开，文字仍在输入框。");
      updateMobileKit();
    },
    focus:()=>$("#entry").focus(),
  });
  function updateBroadcast(){
    const rid = st.selectedRoom;
    mobileKit?.showBroadcast?.(rid,kitReady(rid) && st.rooms.get(rid)?.info?.members?.length>1);
  }
  function updateMobileKit(){
    updateBroadcast();
    if(!mobileKit) return;
    mobileKit.check();
    const current=st.selectedRoom, s=kitSpace(current), r=st.rooms.get(current);
    const available=st.spaces.some(x=>x.composeTools);
    $("#wtDeliveryMobile").hidden=!available;
    const n=kitCount();
    $("#wtDeliveryMobile b").textContent=n?`${n} 未看`:"全部回帖";
    $("#wtCards").hidden=!kitReady(current);
    const flag=$("#wtHandoff");
    flag.hidden=!kitReady(current)||!(r?.handoffVersion||s?.activity?.hasHandoff);
    flag.textContent=r?.handoffVersion?"接力编辑中 · 查看或更新共享稿":"本空间有接力草稿 · 查看";
  }
  if(mobileKit){
    $("#wtCards").onclick=()=>{
      $("#composer-drawer").hidden=true;
      $("#composer-more-btn").setAttribute("aria-expanded","false");
      mobileKit.compose();
    };
    $("#wtDeliveryMobile").onclick=()=>mobileKit.feed();
    $("#wtHandoff").onclick=()=>mobileKit.compose("draft");
  }

  const entryEl = $("#entry");
  entryEl.addEventListener("compositionstart", () => { st.entryComposing = true; });
  entryEl.addEventListener("compositionend", () => {
    st.entryComposing = false;
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (r) {
      r.draft = entryEl.value;
      r.draftRev = (r.draftRev || 0) + 1;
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
    updateBroadcast();
    st.lastTypingAt = Date.now();
    entryEl.style.height = "auto";
    entryEl.style.height = Math.min(entryEl.scrollHeight, 140) + "px";
    const rid = st.selectedRoom;
    const r = st.rooms.get(rid);
    if (r) {
      r.draft = entryEl.value;
      r.draftRev = (r.draftRev || 0) + 1;
      if (!st.entryComposing && !ev?.isComposing) scheduleRoomBackup(rid);
    }
    // 键入 @ 自动轻弹快捷选人条（不抢焦点、保留光标）
    if (!st.entryComposing && !ev?.isComposing) {
      const pos = typeof entryEl.selectionStart === "number" ? entryEl.selectionStart : entryEl.value.length;
      const bar = $("#quick-at-bar");
      if (bar && bar.children.length && pos > 0 && entryEl.value[pos - 1] === "@") {
        bar.hidden = false;
      }
      touchActivity();
    }
  };
  $("#mention-select").onchange = (ev) => {
    if (!ev.target.value) return;
    insertMentionAtCursor(ev.target.value);
    ev.target.value = "";
  };
  $("#composer").onsubmit = (ev) => { ev.preventDefault(); sendComposerMessage(); };

  // 聊天滚动监听：记录位置、离开底部绝不抢滚、回底恢复跟滚
  if ($("#chat-view")) {
    $("#chat-view").addEventListener("scroll", () => {
      closeMsgCtxMenu();
      const rid = st.selectedRoom;
      const r = rid ? st.rooms.get(rid) : null;
      if (!r) return;
      const pane = $("#chat-view");
      r.scrollTop = pane.scrollTop;
      const nearBottom = (pane.scrollHeight - pane.scrollTop - pane.clientHeight) < 64;
      r.atBottom = nearBottom;
      if (nearBottom && r.unseenNewCount > 0) r.unseenNewCount = 0;
      updateJumpLatestBtn(rid);
    }, { passive: true });
  }
  if ($("#btn-jump-latest")) {
    $("#btn-jump-latest").onclick = () => {
      const rid = st.selectedRoom;
      const r = rid ? st.rooms.get(rid) : null;
      const pane = $("#chat-view");
      if (r && pane) {
        r.atBottom = true;
        r.unseenNewCount = 0;
        pane.scrollTop = pane.scrollHeight;
        updateJumpLatestBtn(rid);
      }
    };
  }

  // Keep a single durable request per room. A dropped reply is not evidence
  // of a failed submission. Only an explicit tap can resend the original ID.
  async function settleTask(rid, r, mode) {
    const body = r.pendingTask;
    if (!body || r.taskBusy || st.rooms.get(rid) !== r || !hasSpace(rid)) return;
    const device = st.device?.id;
    const same = () => device && st.device?.id === device && hasSpace(rid) &&
      st.rooms.get(rid) === r && r.pendingTask === body;
    const redraw = () => { if (st.todoRoomId === rid) renderTodoRoomTasks(rid); };
    const note = msg => showNotice(st.todoRoomId === rid ? msg : `${kitSpace(rid)?.name || "原空间"} · ${msg}`);
    const path = `/spaces/${rid}/operations/${encodeURIComponent(body.operationId)}`;
    let result, refresh = false;
    const canSubmit = () => getRoomCaps(rid).has("write") &&
      (!body.dispatch || (kitSpace(rid)?.taskTargeting && getRoomCaps(rid).has("dispatch")));
    r.taskBusy = true;
    r.checkedTask = body.operationId;
    redraw();
    try {
      if (mode !== "add") {
        const cancel = mode === "cancel";
        const state = await api(path + (cancel ? "/cancel" : ""), cancel ? {} : undefined, {roomId:rid});
        if (!same()) return;
        if (state.found && state.action === "task") result = state.receipt;
        else if (state.cancelled) {
          r.pendingTask = null;
          note("原单已取消，任务文字已保留");
          return;
        } else if (mode !== "retry" || state.found !== false) {
          note("暂未核到回执，已保留原单");
          return;
        }
      }
      if (!result) {
        if (!canSubmit()) { note("请先核对电脑版本与派单权限，原单已保留"); return; }
        try {
          result = await api(`/spaces/${rid}/task`, body, {roomId:rid});
        } catch (err) {
          if (!same()) return;
          if (err.code && [400,403,404,409,422,429].includes(err.status) && mode === "add") {
            r.pendingTask = null;
            refresh = err.code === "task_changed";
            note(err.message || "未派出，文字已保留");
            return;
          }
          // Resolve a lost response without automatically issuing a second POST.
          const state = await api(path, undefined, {roomId:rid});
          if (state.found && state.action === "task") result = state.receipt;
        }
      }
      if (!same()) return;
      if (!result?.taskId || !Array.isArray(result.jobIds)) {
        note("暂未核到回执，已保留原单");
        return;
      }
      r.pendingTask = null;
      if (r.taskDraft.trim() === body.text) {
        r.taskDraft = "";
        const field = $("#task-new-text");
        if (field.dataset.rid === rid && field.value.trim() === body.text) field.value = "";
      }
      note(body.dispatch && result.jobIds.length ? `已派出 ${result.jobIds.length} 单` :
        body.dispatch ? "已记待办，未派出" : "已记待办");
      refresh = true;
    } catch (_) {
      if (same()) note("连接中断，已保留原单，恢复后可核实");
    } finally {
      if (st.device?.id === device && st.rooms.get(rid) === r && hasSpace(rid)) {
        r.taskBusy = false;
        saveRoomBackup(rid);
        redraw();
        if (refresh) {
          if (rid === st.selectedRoom) syncRoom(rid).catch(() => {});
          else fetchRoomTasksOnly(rid);
        }
      }
    }
  }

  function submitNewTask(dispatch) {
    const field = $("#task-new-text");
    const rid = field.dataset.rid, r = st.rooms.get(rid);
    if (!r || r.taskBusy || rid !== st.todoRoomId || !getRoomCaps(rid).has("write")) return;
    if (r.pendingTask) return settleTask(rid, r, dispatch ? "retry" : "cancel");
    const text = field.value.trim();
    if (!text) { field.focus(); showNotice("请先填写任务"); return; }
    const members = r.info?.members || [];
    const roster = members.map(m => [m.id, m.name, m.mode]);
    const round = r.info?.room?.round;
    const send = extra => {
      if (r.taskBusy || r.pendingTask || st.rooms.get(rid) !== r || st.todoRoomId !== rid ||
          field.dataset.rid !== rid || field.value.trim() !== text || !getRoomCaps(rid).has("write")) return;
      if (dispatch && (!kitSpace(rid)?.taskTargeting || !getRoomCaps(rid).has("dispatch"))) {
        showNotice("请更新电脑端或核对派单权限，也可先记待办"); return;
      }
      r.taskDraft = field.value;
      r.pendingTask = {operationId:opId(), taskAction:"add", text, dispatch,
        ...(dispatch ? {taskRoster:roster, taskRound:round} : {}), ...extra};
      if (!saveRoomBackup(rid)) {
        r.pendingTask = null;
        showNotice("无法保存回执编号，请检查存储后再试");
        return;
      }
      return settleTask(rid, r, "add");
    };
    if (!dispatch) return send({});
    if (!kitSpace(rid)?.taskTargeting) { showNotice("请先更新电脑端再派单，也可只记待办"); return; }
    if (!members.length) { showNotice("请先在电脑上接入执行成员，也可只记待办"); return; }
    const all = /[@＠]\**(?:all|全体|所有人)/i.test(text);
    if (!all && /(?:^|[^a-zA-Z0-9._%+-])[@＠]/.test(text)) return send({});
    const available = m => m.mode && m.mode !== "unconfirmed";
    const row = (index, label, hint, disabled) =>
      `<button type="button" class="task-target" data-task-target="${index}" ${disabled ? "disabled" : ""}>` +
      `<b>${esc(label)}</b><span>${esc(hint)}</span></button>`;
    openSheet("选择执行人", `<p class="task-preview">${esc(kitSpace(rid)?.name || "")} · ${esc(text)}</p>` +
      (!all ? members.map((m,i) => row(i, m.name, [m.isLead?"牵头":"", MODE_LBL[m.mode]||"待接入", m.role]
        .filter(Boolean).join(" · "), !available(m))).join("") : "") +
      row("team",`发给全部 ${members.length} 人`, members.every(available) ?
        `每人 1 单，共 ${members.length} 单` : "仍有成员未接入", !members.every(available)),rid);
    $("#sheet-body").querySelectorAll("[data-task-target]").forEach(btn => {
      btn.onclick = () => {
        const id = btn.dataset.taskTarget;
        closeSheet(true);
        send(id === "team" ? {team:true} : {assignee:members[Number(id)].id});
      };
    });
  }

  $("#task-new-text").oninput = ev => {
    const rid = ev.target.dataset.rid, r = st.rooms.get(rid);
    if (r && rid === st.todoRoomId && !r.pendingTask) {
      r.taskDraft = ev.target.value;
      saveRoomBackup(rid);
    }
  };
  $("#task-add-btn").onclick = () => submitNewTask(false);
  $("#task-dispatch-btn").onclick = () => submitNewTask(true);

  if ($("#todo-room-select")) {
    $("#todo-room-select").onchange = (ev) => {
      st.todoRoomId = ev.target.value;
      renderTodoRoomTasks(st.todoRoomId);
    };
  }
  document.querySelectorAll("#todo-seg-bar [data-todo-seg]").forEach((b) => {
    b.onclick = () => { st.todoSeg = b.dataset.todoSeg; renderTodoTab(); };
  });

  function resetArtFilters() {
    st.artTypeFilter = "all";
    st.artQuery = "";
    if ($("#art-search-input")) $("#art-search-input").value = "";
  }
  if ($("#art-output-toggle")) $("#art-output-toggle").onclick = () => {
    if (!st.outputScan?.result || st.outputScan.epoch !== st.authEpoch) return loadRoomOutputs(st.selectedRoom);
    st.outputOnly = !st.outputOnly;
    resetArtFilters();
    renderArtifactsTab();
  };
  if ($("#art-scope-all")) {
    $("#art-scope-all").onclick = () => {
      clearRoomOutputs();
      st.artScope = "all";
      renderArtifactsTab();
      loadGlobalArtifacts();
    };
  }
  if ($("#art-scope-room")) {
    $("#art-scope-room").onclick = () => {
      if (!st.selectedRoom) return;
      st.artScope = "room";
      st.outputOnly = false;
      renderArtifactsTab();
      loadSingleRoomArtifacts(st.selectedRoom);
      loadRoomOutputs(st.selectedRoom);
    };
  }
  if ($("#art-back-chat")) {
    $("#art-back-chat").onclick = () => {
      st.artReturnToChat = false;
      setNav("chat", false);
    };
  }
  if ($("#art-refresh-btn")) {
    $("#art-refresh-btn").onclick = () => {
      if (st.artScope === "room" && st.selectedRoom) {
        loadSingleRoomArtifacts(st.selectedRoom, true);
        loadRoomOutputs(st.selectedRoom);
      } else loadGlobalArtifacts({ force: true });
      showNotice("正在刷新成果目录…");
    };
  }
  document.querySelectorAll("#art-filter-bar [data-art-type]").forEach((b) => {
    b.onclick = () => { st.outputOnly = false; st.artTypeFilter = b.dataset.artType; renderArtifactsTab(); };
  });
  if ($("#art-search-input")) {
    $("#art-search-input").oninput = (ev) => { st.artQuery = ev.target.value || ""; renderArtifactsTab(); };
  }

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
    b.onclick = () => {
      if (b.dataset.nav === "artifacts") {
        clearRoomOutputs();
        st.artScope = "all";
        st.artReturnToChat = false;
      }
      setNav(b.dataset.nav);
    };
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
      if (rid === st.selectedRoom) await syncRoom(rid);
      else await fetchRoomTasksOnly(rid);
    } catch (err) {
      chk.checked = !chk.checked;
      showNotice(err.message);
    }
  });

  if ($("#top-search-btn")) {
    $("#top-search-btn").onclick = () => {
      const wrap = $("#search-bar-wrap");
      if (!wrap) return;
      const next = wrap.hidden;
      wrap.hidden = !next;
      $("#top-search-btn").setAttribute("aria-expanded", String(next));
      if (next && $("#space-filter")) $("#space-filter").focus();
      else if (!next && st.spaceQuery) {
        st.spaceQuery = "";
        if ($("#space-filter")) $("#space-filter").value = "";
        renderSpaces();
      }
    };
  }
  if ($("#space-filter")) {
    $("#space-filter").oninput = (ev) => { st.spaceQuery = ev.target.value || ""; renderSpaces(); };
  }

  if ($("#top-plus-btn")) {
    $("#top-plus-btn").onclick = (ev) => {
      ev.stopPropagation();
      const m = $("#top-plus-menu");
      if (!m) return;
      const next = m.hidden;
      m.hidden = !next;
      $("#top-plus-btn").setAttribute("aria-expanded", String(next));
    };
  }
  document.addEventListener("click", (ev) => {
    if (!$("#top-plus-wrap")?.contains(ev.target)) closePlusMenu();
    if (!$("#msg-ctx-menu")?.contains(ev.target) && !ev.target.closest("[data-msg-menu]")) closeMsgCtxMenu();
  });

  if ($("#plus-refresh-btn")) $("#plus-refresh-btn").onclick = () => { closePlusMenu(); refresh("manual"); showNotice("正在刷新同步…"); };
  if ($("#chat-back-btn")) {
    $("#chat-back-btn").onclick = () => {
      const dest = st.returnNav && st.returnNav !== "chat" ? st.returnNav : "spaces";
      setNav(dest);
    };
  }
  if ($("#btn-room-artifacts")) $("#btn-room-artifacts").onclick = () => st.selectedRoom && openRoomArtifactsView(st.selectedRoom);
  if ($("#drawer-room-arts")) $("#drawer-room-arts").onclick = () => { if ($("#composer-drawer")) $("#composer-drawer").hidden = true; if (st.selectedRoom) openRoomArtifactsView(st.selectedRoom); };
  if ($("#drawer-search-btn")) $("#drawer-search-btn").onclick = () => { if ($("#composer-drawer")) $("#composer-drawer").hidden = true; if (st.selectedRoom) openSearchSheet(st.selectedRoom); };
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
  if ($("#me-access-row")) $("#me-access-row").onclick = () => {
    const device = st.device;
    if (!device) return;
    const caps = { view: "查看", write: "发言", dispatch: "派单", control: "控场", decide: "拍板",
      download: "下载预览", upload: "上传", ops: "成员运维" };
    const scope = device.scopeMode === "all_spaces" ? "同步现有和今后新建的非私密空间" : "仅同步指定空间";
    const deadline = device.hardExpiresAt ? "授权最晚于 " + new Date(device.hardExpiresAt).toLocaleString() + " 失效。" : "";
    const idle = device.idleHours ? "空闲 " + Number(device.idleHours) + " 小时后失效。" : "";
    const items = st.spaces.map(space => {
      const rights = Object.keys(caps).filter(k => space.capabilities?.includes(k)).map(k => caps[k]);
      return `<li class="card"><strong>${esc(space.name)}</strong><div class="meta">${esc(rights.join(" · ") || "暂无可用操作")}</div></li>`;
    });
    openSheet("本机访问权限", `<div class="card"><strong>${device.readOnly ? "全局临时只读" : scope}</strong>
      <div class="meta">${esc(deadline + idle)}</div><div class="meta">调整权限或暂停设备，请在电脑端打开「远程手机控制」。</div></div>
      <ul class="access-list">${items.join("")}</ul>`);
  };
  if ($("#me-conn-row")) $("#me-conn-row").onclick = () => { probeHealth(); refresh(); connectSSE(); };
  if ($("#me-follow-row")) $("#me-follow-row").onclick = () => toggleFollowDesktop();
  if ($("#me-workboard-row")) $("#me-workboard-row").onclick = () => openWorkboardSheet();
  if ($("#btn-new-space")) $("#btn-new-space").onclick = () => { closePlusMenu(); openNewSpaceSheet(); };
  if ($("#btn-workboard")) $("#btn-workboard").onclick = () => { closePlusMenu(); openWorkboardSheet(); };

  // 全局总熔断仅在「我」页、按电脑授权显示，等电脑回执成功后再更新状态
  if ($("#btn-global-fuse")) {
    $("#btn-global-fuse").onclick = async () => {
      const next = !st.globalPaused;
      const msg = next
        ? "确认开启「全局总熔断」？\n\n此操作将立即影响电脑上的全部协作空间，冻结所有 Agent 派发并停止托管进程（按电脑端当前授予的控场权限执行）。"
        : "确认解除「全局总熔断」？\n\n解除后将恢复电脑上全部空间的正常响应。";
      if (!confirm(msg)) return;
      try {
        const res = await api("/global-pause", { paused: next });
        st.globalPaused = Boolean(res.globalPaused);
        updateSyncMeta($("#connection")?.dataset?.online === "true");
        showNotice(st.globalPaused ? "已开启全局总熔断" : "已解除全局总熔断");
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
          showNotice("正在导出 Markdown 并调起外部应用打开…");
          await NATIVE.openExternalFile(`/spaces/${encodeURIComponent(rid)}/export`, fname);
        } else {
          window.open(`${apiBase()}/spaces/${encodeURIComponent(rid)}/export`, "_blank", "noopener");
        }
      } catch (err) { showNotice(err?.message || "导出失败"); }
    };
  }

  // ==================== 统一委托点击 ====================
  document.addEventListener("click", async (ev) => {
    if (ev.isTrusted) touchActivity();
    const el = ev.target.closest(
      "[data-group-filter],[data-space],[data-open-job],[data-open-member],[data-bridge-all]," +
      "[data-jump-msg],[data-jump-room-msg],[data-quick-at],[data-first-job],[data-msg-menu]," +
      "[data-ctx-evidence],[data-ctx-copy],[data-ctx-reply],[data-ctx-thought],[data-ctx-pin],[data-ctx-recall],[data-copy-text]," +
      "[data-delete-task],[data-register-ws],[data-preview-art],[data-preview-ws],[data-open-ws]," +
      "[data-download-art],[data-compare-pick],[data-supplement],[data-final-preview],[data-decide],[data-resolve],[data-toggle-mtc],[data-reconcile-act]"
    );
    if (!el) return;

    if (el.dataset.groupFilter !== undefined) {
      st.spaceGroupFilter = el.dataset.groupFilter;
      renderSpaces();
      return;
    }
    if (el.dataset.space) { closeSheet(true); return enterRoom(el.dataset.space, true, "chat"); }
    if (el.dataset.msgMenu) {
      ev.stopPropagation();
      openMsgCtxMenu(el.dataset.msgMenu, el.getBoundingClientRect());
      return;
    }
    if (el.dataset.ctxEvidence) {
      closeMsgCtxMenu();
      const rid = st.selectedRoom;
      const r = st.rooms.get(rid);
      const m = r?.messages?.find(x=>x.id===el.dataset.ctxEvidence);
      if (m) updateEvidence(rid,AgentChatWorkspace.toggleEvidence(r.evidence,m,showNotice));
      return;
    }
    if (el.dataset.ctxCopy) {
      const mid = el.dataset.ctxCopy;
      const m = st.rooms.get(st.selectedRoom)?.messages?.find((x) => x.id === mid);
      closeMsgCtxMenu();
      if (m?.text) {
        try { await navigator.clipboard.writeText(m.text); showNotice("已复制消息正文"); }
        catch (_) { showNotice("当前环境不支持自动复制，请长按正文手动选择"); }
      }
      return;
    }
    if (el.dataset.copyText !== undefined) {
      try { await navigator.clipboard.writeText(el.dataset.copyText); showNotice("已复制到剪贴板"); }
      catch (_) { showNotice("当前环境不支持自动复制"); }
      return;
    }
    if (el.dataset.ctxReply) {
      const [mid, seq] = el.dataset.ctxReply.split(":");
      closeMsgCtxMenu();
      const r = st.rooms.get(st.selectedRoom);
      if (r) {
        r.replyTo = { id: mid, seq };
        r.draftRev = (r.draftRev || 0) + 1;
        saveRoomBackup(st.selectedRoom);
        $("#reply-preview-text").textContent = `回复 #${seq}`;
        $("#reply-preview").hidden = false;
        $("#entry").focus();
      }
      return;
    }
    if (el.dataset.ctxThought) {
      const [rid, mid] = el.dataset.ctxThought.split(":");
      closeMsgCtxMenu();
      return openThoughtSheet(rid, mid);
    }
    if (el.dataset.ctxPin) {
      const [rid, mid] = el.dataset.ctxPin.split(":");
      closeMsgCtxMenu();
      try {
        const res = await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/pin`, {}, { roomId: rid });
        showNotice(res.pinned ? "已置顶消息" : "已取消置顶");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.ctxRecall) {
      const [rid, mid] = el.dataset.ctxRecall.split(":");
      closeMsgCtxMenu();
      if (!confirm("确认撤回此消息？")) return;
      try {
        await api(`/spaces/${rid}/messages/${encodeURIComponent(mid)}/recall`, {}, { roomId: rid });
        showNotice("消息已撤回");
        await syncRoom(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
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
          ? [(res.started || []).length ? "已启动 " + res.started.join("、") :
                (res.running || []).length ? "已配置的成员正在值守" : "没有启动新成员",
             ...(res.skipped || []).map(x => x.name + " " + x.reason)].join("。")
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
    if (el.dataset.jumpRoomMsg) {
      const [rid, mid] = el.dataset.jumpRoomMsg.split(":");
      await jumpToRoomMessage(rid, mid);
      return;
    }
    if (el.dataset.firstJob) {
      const rid=st.selectedRoom, entry=$("#entry");
      const member=st.rooms.get(rid)?.info?.members?.find(m=>m.id===el.dataset.firstJob);
      if (!member || rid!==el.dataset.spaceId || entry.disabled || st.roomLoading ||
          !getRoomCaps(rid).has("dispatch") || !getRoomCaps(rid).has("write")) return;
      const prefix="@"+member.name+" ";
      if (!entry.value.startsWith(prefix)) {
        entry.value=prefix+entry.value;
        entry.dispatchEvent(new Event("input",{bubbles:true}));
      }
      entry.focus();
      entry.setSelectionRange(entry.value.length,entry.value.length);
      return;
    }
    if (el.dataset.quickAt) {
      insertMentionAtCursor(el.dataset.quickAt);
      return;
    }
    if (el.dataset.deleteTask) {
      const [rid, tid] = el.dataset.deleteTask.split(":");
      if (!confirm("确认删除此动态任务？")) return;
      try {
        await api(`/spaces/${rid}/tasks/${Number(tid)}/delete`, {}, { roomId: rid });
        showNotice("已删除动态任务");
        if (rid === st.selectedRoom) await syncRoom(rid);
        else await fetchRoomTasksOnly(rid);
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.registerWs) {
      const parts = el.dataset.registerWs.split("|");
      const [rid, dirId, jobId, messageId] = parts;
      const relPath = parts.slice(4).join("|");
      return openWorkspacePreviewSheet(rid, dirId, relPath, 0, 0, { jobId, messageId });
    }
    if (el.dataset.openWs) {
      const parts = el.dataset.openWs.split("|");
      const [rid, did] = parts;
      const rel = parts.slice(2).join("|");
      if (!getRoomCaps(rid).has("download")) {
        showNotice("请先在电脑端「远程手机控制 → 修改权限」中勾选允许下载与外部打开原件");
        return;
      }
      try {
        showNotice("正在经私网下载原件并调起外部应用…");
        const q = new URLSearchParams({ dirId: did, path: rel });
        if (el.dataset.sha) q.set("expectedSha256", el.dataset.sha);
        await NATIVE.openExternalFile(`/spaces/${encodeURIComponent(rid)}/workspace-file/download?${q}`, rel);
      } catch (err) { showNotice(err?.message || "打开文件失败，请重试"); }
      return;
    }
    if (el.dataset.downloadArt) {
      const [rid, vid, fname] = el.dataset.downloadArt.split(":");
      if (!getRoomCaps(rid).has("download")) {
        showNotice("请先在电脑端「远程手机控制 → 修改权限」中勾选允许下载与外部打开原件");
        return;
      }
      try {
        if (NATIVE?.openExternalFile) {
          showNotice("正在经私网下载原件并调起外部应用…");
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
      return openJobSheet(rid, jid);
    }
    if (el.dataset.previewArt) {
      const [rid, vid, aid] = el.dataset.previewArt.split(":");
      return openArtifactPreviewSheet(rid, vid, aid, 0, 0);
    }
    if (el.dataset.previewWs) {
      const parts = el.dataset.previewWs.split("|");
      const ref = el.closest(".wx-file-card, .wx-item")?.querySelector("[data-register-ws]")?.dataset.registerWs?.split("|");
      const source = ref && ref[0] === parts[0] && ref[1] === parts[1] && ref.slice(4).join("|") === parts.slice(2).join("|")
        ? { jobId: ref[2], messageId: ref[3] } : {};
      return openWorkspacePreviewSheet(parts[0], parts[1], parts.slice(2).join("|"), 0, 0, source);
    }
    if (el.dataset.comparePick) {
      const [rid] = el.dataset.comparePick.split(":");
      const card = el.closest(".art-entry-card, .card, .wx-item");
      const v1 = card?.querySelector(".cmp-sel-a")?.value;
      const v2 = card?.querySelector(".cmp-sel-b")?.value;
      if (!v1 || !v2 || v1 === v2) return showNotice("请选择两个不同的版本进行对比");
      return openCompareSheet(rid, v1, v2);
    }
    if (el.dataset.supplement) {
      const [mid, aid] = el.dataset.supplement.split(":");
      try {
        const rid=st.selectedRoom,original=st.rooms.get(rid);
        const res = await api(`/spaces/${rid}/supplement`, {
          operationId: opId(), msgId: mid, agentIds: [aid],
        }, { roomId: rid });
        if (!original || st.rooms.get(rid)!==original || st.selectedRoom!==rid) return;
        const item=original.messages.find(m=>m.id===mid);
        if(item&&res.routing){item.routing=res.routing;renderRoom(rid);}
        showNotice(res.created?.length ? "已放行并补派" : res.rejected?.[0]?.reason ||
          (res.skippedExisting?.[0]?.status==="cancelled" ? "原任务已取消，本次未补派" : "已有任务记录，未重复派单"));
        await refresh();
      } catch (err) { showNotice(err.message); }
      return;
    }
    if (el.dataset.finalPreview) {
      return openFinalConfirmSheet(st.selectedRoom, el.dataset.finalPreview);
    }
    if (el.dataset.toggleMtc) {
      const mid = el.dataset.toggleMtc;
      const open = !st.expandedTaskCards.has(mid);
      if (open) st.expandedTaskCards.add(mid);
      else st.expandedTaskCards.delete(mid);
      const cardEl = document.querySelector(`.m-task-card[data-mtc-mid="${CSS.escape(mid)}"]`);
      const det = cardEl?.querySelector(".mtc-details");
      if (det) det.hidden = !open;
      el.setAttribute("aria-expanded", String(open));
      el.textContent = open ? "收起尝试与关联" : "展开尝试与关联";
      return;
    }
    if (el.dataset.reconcileAct) {
      const [rid, jid] = el.dataset.reconcileAct.split("|");
      return reconcilePendingActionOp(rid, jid);
    }
    if (el.dataset.decide) {
      if (st.resolvingJobBusy) return;
      const [rid, jid, did] = el.dataset.decide.split("|");
      const manual = el.dataset.manual === 'yes';
      const choice = manual ? el.closest('.card').querySelector('.manual-evidence').value.trim() : el.dataset.choice;
      if (!choice) return showNotice("请填写人工核定的口径与依据。");
      const myEpoch = st.authEpoch;
      const myDevId = st.device?.id || "";
      const stillValid = () => st.authEpoch === myEpoch && (st.device?.id || "") === myDevId && hasSpace(rid);
      const url = `/spaces/${rid}/decisions/${encodeURIComponent(did)}`;
      const existing = loadPendingActionOp(rid, jid);
      if (existing) return showNotice("上次操作尚待核实，请先查原单并续办。");
      const oid = opId();
      const payload = {operationId:oid, jobId:jid, choice, manual, packHash:el.dataset.pack || ""};
      savePendingActionOp(rid, jid, { operationId: oid, rid, jobId: jid, kind: "decision", url, body: payload, createdAt: Date.now() });
      st.resolvingJobBusy = true;
      try {
        const res = await api(url, payload, { roomId: rid });
        if (!stillValid()) return;
        clearPendingActionOp(rid, jid);
        const downNote = res?.downstreamStarted ? " · 下游已开工" : " · 下游暂未开工";
        showNotice((res?.decisionReceived ? "电脑已收到拍板决定" : "需核对电脑回执") + downNote);
        await openJobSheet(rid, jid);
        await refresh();
      } catch (err) {
        if (!stillValid()) return;
        if (err.status === 403) {
          clearPendingActionOp(rid, jid);
          await handleRoomForbidden(rid, err, { clearPendingOp: false });
          return;
        }
        if (err.status >= 400 && err.status < 500) {
          clearPendingActionOp(rid, jid);
          showNotice(err.message);
          await openJobSheet(rid, jid);
          await refresh();
        } else {
          showNotice("网络异常，回执未确认；恢复后将先查原单再决定是否重试。");
        }
      } finally { st.resolvingJobBusy = false; }
      return;
    }
    if (el.dataset.resolve) {
      if (st.resolvingJobBusy) return;
      const [rid, jid, aid, mver, act] = el.dataset.resolve.split("|");
      if (act === "redispatch" && !confirm("请确认原任务确实未送达，重新派发可能造成重复执行，继续？")) return;
      const myEpoch = st.authEpoch;
      const myDevId = st.device?.id || "";
      const stillValid = () => st.authEpoch === myEpoch && (st.device?.id || "") === myDevId && hasSpace(rid);
      const url = `/spaces/${rid}/jobs/${encodeURIComponent(jid)}/resolve`;
      const existing = loadPendingActionOp(rid, jid);
      const oid = (existing && existing.url === url && existing.body?.action === act) ? existing.operationId : opId();
      const payload = { operationId: oid, attemptId: aid, memberConfigVer: Number(mver), action: act };
      savePendingActionOp(rid, jid, { operationId: oid, rid, jobId: jid, kind: "resolve", url, body: payload, createdAt: Date.now() });
      st.resolvingJobBusy = true;
      // 互斥锁定全部核实/重派按钮，防止双击并派
      document.querySelectorAll("#sheet-body [data-resolve]").forEach((b) => { b.disabled = true; });
      try {
        await api(url, payload, { roomId: rid });
        if (!stillValid()) return;
        clearPendingActionOp(rid, jid);
        showNotice("已更新任务核实结果");
        await openJobSheet(rid, jid);
        await refresh();
      } catch (err) {
        if (!stillValid()) return;
        if (err.status === 403) {
          clearPendingActionOp(rid, jid);
          await handleRoomForbidden(rid, err, { clearPendingOp: false });
          return;
        }
        if (err.status >= 400 && err.status < 500) {
          clearPendingActionOp(rid, jid);
          showNotice(err.message);
          await openJobSheet(rid, jid);
          await refresh();
        } else {
          document.querySelectorAll("#sheet-body [data-resolve]").forEach((b) => { b.disabled = false; });
          showNotice("网络异常，回执未确认；恢复后请先查原单核实。");
        }
      } finally {
        st.resolvingJobBusy = false;
      }
    }
  });

  // ==================== 分层返回栈（菜单 -> 抽屉 -> 预览/详情 -> 返回来源列表） ====================
  window.addEventListener("popstate", () => {
    if(mobileKit?.isOpen()) { $("#workspaceTools").dispatchEvent(new Event("cancel"));return; }
    if ($("#msg-ctx-menu") && !$("#msg-ctx-menu").hidden) { closeMsgCtxMenu(); return; }
    if ($("#top-plus-menu") && !$("#top-plus-menu").hidden) { closePlusMenu(); return; }
    if ($("#composer-drawer") && !$("#composer-drawer").hidden) { $("#composer-drawer").hidden = true; return; }
    if ($("#sheet")?.open) { closeSheet(true); return; }
    if (st.layout === "single") {
      if (st.nav === "artifacts" && st.artReturnToChat && st.selectedRoom) {
        st.artReturnToChat = false;
        setNav("chat", false);
        return;
      }
      if (st.nav === "chat") {
        const dest = st.returnNav && st.returnNav !== "chat" ? st.returnNav : "spaces";
        setNav(dest, false);
        return;
      }
      if (st.nav !== "spaces") setNav("spaces", false);
    }
  });
  window.addEventListener("resize", scheduleSyncLayout);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", scheduleSyncLayout);

  // P2-3：回原消息分页补取历史定位，不在首屏继续向上拉取，缺失时明确告知
  async function jumpToRoomMessage(rid, mid) {
    if (!rid || !mid) return;
    await enterRoom(rid, true, "chat");
    const myGen = st.roomSwitchGen;
    const myEpoch = st.authEpoch;
    const r = st.rooms.get(rid);
    if (!r || st.selectedRoom !== rid || st.roomSwitchGen !== myGen) return;
    let steps = 0;
    while (!r.messages.some((m) => m.id === mid) && r.older && steps < 15) {
      steps += 1;
      const beforeCount = r.messages.length;
      const beforeFirstSeq = r.messages[0]?.seq || 0;
      await syncRoom(rid, true, myGen);
      if (st.selectedRoom !== rid || st.roomSwitchGen !== myGen || st.authEpoch !== myEpoch) return;
      if (r.messages.length === beforeCount && (r.messages[0]?.seq || 0) === beforeFirstSeq) break;
    }
    const found = r.messages.some((m) => m.id === mid);
    if (!found) {
      showNotice("未找到原消息（可能已被撤回或超出当前可回溯历史范围）");
      return;
    }
    requestAnimationFrame(() => {
      if (st.selectedRoom !== rid || st.roomSwitchGen !== myGen) return;
      const node = document.getElementById("m-" + mid);
      if (node) {
        r.atBottom = false;
        node.scrollIntoView({ behavior: "smooth", block: "center" });
        node.classList.add("msg-jump-highlight");
        setTimeout(() => node.classList.remove("msg-jump-highlight"), 2200);
        updateJumpLatestBtn(rid);
      }
    });
  }

  function onResumeVisible(reason = "resume") {
    if (document.hidden) return;
    if (st.pendingPair) finishPair();
    else if (st.device) { refresh(reason); connectSSE(); }
  }
  document.addEventListener("visibilitychange", () => onResumeVisible("resume"));
  window.addEventListener("pageshow", () => onResumeVisible("resume"));
  window.addEventListener("online", () => onResumeVisible("online"));

  // ==================== 启动 ====================
  syncLayout();
  (async () => {
    if (NATIVE?.ready) {
      try {
        await NATIVE.ready;
      } catch (err) {
        signedOut(err.message || "设备无法读取配对记录，请重新扫码。", false);
        return;
      }
      if (!pairCode) {
        pairCode = new URLSearchParams(location.hash.slice(1)).get("pair");
        if (pairCode) history.replaceState(null, "", location.pathname);
      }
    }
    if (pairCode) {
      signedOut("已识别配对二维码，请确认设备名称后点击「申请配对」。", false);
    } else if (NATIVE?.hasOrigin && !NATIVE.hasOrigin()) {
      signedOut("请点击下方「扫码连接电脑」扫描电脑二维码，或选择手动粘贴配对链接。", false);
    } else if (NATIVE?.hasSession && !NATIVE.hasSession()) {
      signedOut("已记录电脑入口，请扫描电脑端新生成的配对二维码完成配对。", false);
    } else if (NATIVE?.hasPairSecret?.() && !NATIVE?.hasToken?.()) {
      st.pendingPair = true;
      await finishPair({ fromBoot: true });
    } else {
      await tryBootSignedIn();
    }
  })();

  // 前台 1 秒局部计时更新（绝不重建消息或触发全量轮询）
  function tickForegroundLive() {
    if (document.hidden || !st.device) return;
    const now = Date.now();
    const nowServerMs = now + (st.serverSkewMs || 0);
    const lpEls = document.querySelectorAll("#live-progress .lp-sec");
    if (lpEls.length) {
      for (const el of lpEls) {
        const startMs = Number(el.dataset.lpStart || 0);
        let sec;
        if (startMs > 0) sec = Math.max(0, Math.floor((nowServerMs - startMs) / 1000));
        else {
          const base = Number(el.dataset.lpBase || 0);
          const at = Number(el.dataset.lpAt || now);
          sec = Math.max(0, base + Math.floor((now - at) / 1000));
        }
        const txt = fmtElapsed(sec);
        if (el.textContent !== txt) el.textContent = txt;
      }
    }
    const rid = st.selectedRoom;
    if (rid && !st.roomLoading && st.nav === "chat") {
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

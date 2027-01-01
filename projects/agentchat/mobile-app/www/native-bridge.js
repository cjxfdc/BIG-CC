"use strict";
/**
 * AgentChat Capacitor 原生认证与网络桥接层（审计 §四.2 / §六）：
 * - 独立管理 HTTPS 私网入口与设备 Bearer 令牌（令牌绝不进入 URL query）；
 * - 统一为 API、fetch() SSE 事件流、分片上传与文件下载注入 Authorization + X-AgentChat-Native 头；
 * - 外部文档/链接通过系统浏览器或隔离容器打开，绝不暴露原生桥给第三方页面；
 * - 诚实声明：具体设备的硬件密钥库保护与卸载清理行为随 Android/iOS 机型与系统版本而异，
 *   须按真机实测结果签收，不统一承诺跨机型一致的硬件级抹除。
 */
(() => {
  const ORIGIN_KEY = "ac_native_origin";
  const TOKEN_KEY = "ac_native_token";
  const PAIR_KEY = "ac_native_pair_secret";
  const FALLBACK_APP_VERSION = "3.3.0.0";
  const cap = window.Capacitor;
  const CapUpdater = cap?.Plugins?.AgentChatUpdater;
  const vault = cap?.Plugins?.AgentChatVault;
  const iosPrefs = cap?.getPlatform?.() === "ios" && cap?.Plugins?.Preferences;
  const IS_CAP_NATIVE = Boolean(cap?.isNativePlatform?.());

  // Web storage must never override a failed vault read or supply a different destination.
  if (IS_CAP_NATIVE) {
    for (const key of [TOKEN_KEY, PAIR_KEY, ORIGIN_KEY]) {
      try { localStorage.removeItem(key); } catch (_) {}
    }
  }

  let cachedOrigin = "";
  let cachedToken = "";
  let cachedPairSecret = "";
  let switching = false;

  function normalizeOrigin(raw) {
    const u = new URL(String(raw || "").trim());
    const input = String(raw || "").trim();
    if (u.protocol !== "https:" || u.username || u.password || u.search || u.pathname !== "/" ||
        !/^https:\/\/[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?\/?(?:#pair=[A-Za-z0-9_-]{1,160})?$/i.test(input)) {
      throw new Error("仅允许连接 HTTPS 私网入口，请使用电脑生成的原始链接");
    }
    return u.origin;
  }

  function requireVault() {
    if (!vault || !IS_CAP_NATIVE) throw new Error("设备安全存储未就绪，已停止配对。请检查应用版本。");
    return vault;
  }

  let checkedOrigin = "", checkedAt = 0, checking = null;
  async function verifyPrivate(origin) {
    if (cap?.getPlatform?.() !== "android") return;
    const age = Date.now() - checkedAt;
    if (checkedOrigin === origin && age >= 0 && age < 8000) return;
    if (checking?.origin === origin) return checking.promise;
    const current = { origin, promise: requireVault().verifyPrivate({ origin }) };
    checking = current;
    try {
      await current.promise;
      if (checking === current) {
        checkedOrigin = origin;
        checkedAt = Date.now();
      }
    } finally {
      if (checking === current) checking = null;
    }
  }

  async function loadPairing() {
    // Keep the existing iOS bridge isolated. Android has no Preferences fallback.
    if (iosPrefs) {
      const get = async key => (await iosPrefs.get({ key })).value || "";
      return { origin: await get(ORIGIN_KEY), token: await get(TOKEN_KEY), pairSecret: await get(PAIR_KEY) };
    }
    return requireVault().loadPairing();
  }

  async function savePairing(token, pairSecret) {
    await readyPromise;
    if (switching || !cachedOrigin) throw new Error("请重新扫码配对。");
    if (iosPrefs) {
      await iosPrefs.remove({ key: TOKEN_KEY });
      await iosPrefs.remove({ key: PAIR_KEY });
      if (token) await iosPrefs.set({ key: TOKEN_KEY, value: token });
      if (pairSecret) await iosPrefs.set({ key: PAIR_KEY, value: pairSecret });
    } else {
      await requireVault().savePairing({ origin: cachedOrigin, token, pairSecret });
    }
    if (switching) throw new Error("电脑入口已切换，请重新配对。");
    cachedToken = token;
    cachedPairSecret = pairSecret;
  }

  async function beginPairing(link, reload) {
    if (switching) throw new Error("正在切换电脑入口，请稍候。");
    const u = new URL(link);
    const origin = normalizeOrigin(link);
    const pair = new URLSearchParams(u.hash.slice(1)).get("pair");
    switching = true;
    try {
      await verifyPrivate(origin);
      cachedToken = cachedPairSecret = cachedOrigin = "";
      if (iosPrefs) {
        await iosPrefs.remove({ key: TOKEN_KEY });
        await iosPrefs.remove({ key: PAIR_KEY });
        await iosPrefs.set({ key: ORIGIN_KEY, value: origin });
      } else {
        await requireVault().beginPairing({ origin });
      }
      history.replaceState(null, "", location.pathname + (pair ? "#pair=" + encodeURIComponent(pair) : ""));
      if (reload) {
        location.reload();
      } else {
        cachedOrigin = origin;
        switching = false;
      }
    } catch (err) {
      switching = false;
      throw err;
    }
  }

  async function applyPairUrl(rawInput, { requirePairCode = false } = {}) {
    const raw = String(rawInput || "").trim();
    const matched = raw.match(/https:\/\/[^\s]+/i);
    const link = matched ? matched[0] : raw;
    const u = new URL(link);
    normalizeOrigin(link);
    const pair = new URLSearchParams(u.hash.slice(1)).get("pair");
    if (requirePairCode && !pair) {
      throw new Error("该链接缺少配对码（#pair=...）。请先在电脑点「生成 5 分钟配对二维码」后扫码，或复制完整配对链接。");
    }
    await beginPairing(link, true);
  }

  async function decodeImageDataQr(imgData) {
    if (typeof window.jsQR === "function") {
      const hit = window.jsQR(imgData.data, imgData.width, imgData.height, { inversionAttempts: "attemptBoth" });
      if (hit?.data) return String(hit.data).trim();
    }
    return "";
  }

  async function decodeFileQr(file) {
    const url = URL.createObjectURL(file);
    try {
      const img = await new Promise((resolve, reject) => {
        const el = new Image();
        el.onload = () => resolve(el);
        el.onerror = () => reject(new Error("图片读取失败"));
        el.src = url;
      });
      const maxDim = 1200;
      const scale = Math.min(1, maxDim / Math.max(img.naturalWidth || 1, img.naturalHeight || 1));
      const w = Math.max(1, Math.round(img.naturalWidth * scale));
      const h = Math.max(1, Math.round(img.naturalHeight * scale));
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(img, 0, 0, w, h);
      if ("BarcodeDetector" in window) {
        try {
          const det = new window.BarcodeDetector({ formats: ["qr_code"] });
          const hits = await det.detect(canvas);
          if (hits?.[0]?.rawValue) return String(hits[0].rawValue).trim();
        } catch (_) {}
      }
      const data = ctx.getImageData(0, 0, w, h);
      return await decodeImageDataQr(data);
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  function openQrScanner(onResult) {
    if (document.querySelector("#qr-scan-overlay")) return;
    let stream = null;
    let rafTimer = 0;
    let closed = false;
    let detector = null;
    if ("BarcodeDetector" in window) {
      try { detector = new window.BarcodeDetector({ formats: ["qr_code"] }); } catch (_) { detector = null; }
    }

    const overlay = document.createElement("div");
    overlay.id = "qr-scan-overlay";
    overlay.style.cssText = [
      "position:fixed;inset:0;z-index:9999;background:#08100f;color:#eef6f3;",
      "display:flex;flex-direction:column;align-items:center;justify-content:space-between;",
      "padding:max(18px,env(safe-area-inset-top)) 16px max(22px,env(safe-area-inset-bottom));box-sizing:border-box;"
    ].join("");
    overlay.innerHTML = `
      <div style="width:100%;max-width:460px;display:flex;align-items:center;justify-content:space-between;gap:10px">
        <strong style="font-size:16px">📷 扫描电脑端配对二维码</strong>
        <button id="qr-scan-close" type="button" class="sm-btn" style="background:rgba(255,255,255,.12);color:#fff;border-color:rgba(255,255,255,.2)">关闭</button>
      </div>
      <div style="position:relative;width:100%;max-width:360px;aspect-ratio:1/1;border-radius:16px;overflow:hidden;background:#000;border:2px solid #2ab37a;box-shadow:0 0 0 1px rgba(42,179,122,.25)">
        <video id="qr-scan-video" playsinline autoplay muted style="width:100%;height:100%;object-fit:cover"></video>
        <div style="position:absolute;inset:16%;border:2px solid rgba(255,255,255,.78);border-radius:12px;box-shadow:0 0 0 999px rgba(0,0,0,.38);pointer-events:none"></div>
      </div>
      <div style="width:100%;max-width:460px;display:grid;gap:10px;text-align:center">
        <div id="qr-scan-status" style="font-size:13px;color:#b8d0c7">正在打开摄像头，请对准电脑屏幕上的配对二维码…</div>
        <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap">
          <input id="qr-file-input" type="file" accept="image/*" hidden>
          <button id="qr-pick-img" type="button" class="sm-btn" style="background:rgba(255,255,255,.12);color:#fff;border-color:rgba(255,255,255,.2)">🖼️ 从相册/截图识别</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);

    const video = overlay.querySelector("#qr-scan-video");
    const statusEl = overlay.querySelector("#qr-scan-status");
    const fileInput = overlay.querySelector("#qr-file-input");
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d", { willReadFrequently: true });

    const cleanup = () => {
      if (closed) return;
      closed = true;
      clearTimeout(rafTimer);
      if (stream) {
        try { stream.getTracks().forEach((t) => t.stop()); } catch (_) {}
        stream = null;
      }
      overlay.remove();
    };

    const handleFound = async (text) => {
      const val = String(text || "").trim();
      if (!val) return;
      const m = val.match(/https:\/\/[^\s]+/i);
      if (!m || !new URLSearchParams(new URL(m[0]).hash.slice(1)).get("pair")) {
        statusEl.textContent = "已识别二维码，但不是有效的 AgentChat 配对二维码（缺少 #pair= 参数），请对准电脑配对二维码";
        return;
      }
      try { navigator.vibrate?.(60); } catch (_) {}
      cleanup();
      await onResult(m[0]);
    };

    overlay.querySelector("#qr-scan-close").onclick = cleanup;
    overlay.querySelector("#qr-pick-img").onclick = () => fileInput.click();
    fileInput.onchange = async (ev) => {
      const f = ev.target.files?.[0];
      ev.target.value = "";
      if (!f) return;
      statusEl.textContent = "正在识别图片中的二维码…";
      try {
        const res = await decodeFileQr(f);
        if (res) {
          await handleFound(res);
        } else {
          statusEl.textContent = "未在所选图片中识别到二维码，请换一张清晰截图或对准屏幕扫码";
        }
      } catch (err) {
        statusEl.textContent = err.message || "图片识别失败，请重试";
      }
    };

    const scanTick = async () => {
      if (closed) return;
      try {
        if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) {
          let found = "";
          if (detector) {
            try {
              const hits = await detector.detect(video);
              if (hits?.[0]?.rawValue) found = String(hits[0].rawValue).trim();
            } catch (_) { detector = null; }
          }
          if (!found && typeof window.jsQR === "function") {
            const scale = Math.min(1, 640 / Math.max(video.videoWidth, video.videoHeight));
            const w = Math.max(1, Math.round(video.videoWidth * scale));
            const h = Math.max(1, Math.round(video.videoHeight * scale));
            if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
            ctx.drawImage(video, 0, 0, w, h);
            const imgData = ctx.getImageData(0, 0, w, h);
            found = await decodeImageDataQr(imgData);
          }
          if (found) {
            await handleFound(found);
            return;
          }
        }
      } catch (_) {}
      if (!closed) rafTimer = setTimeout(scanTick, 140);
    };

    (async () => {
      if (!navigator.mediaDevices?.getUserMedia) {
        statusEl.textContent = "当前环境不支持直接调用摄像头，请点下方「从相册/截图识别」或粘贴链接";
        return;
      }
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
          audio: false,
        });
        if (closed) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        video.srcObject = stream;
        await video.play().catch(() => {});
        statusEl.textContent = "请将电脑上的配对二维码放入绿色框内，自动识别…";
        rafTimer = setTimeout(scanTick, 180);
      } catch (err) {
        statusEl.textContent = "无法打开摄像头（请授予相机权限），也可点下方「从相册/截图识别」";
      }
    })();
  }

  let previewBuild = false;
  async function getCurrentAppVersion() {
    if (CapUpdater?.getAppVersion) {
      try {
        const res = await CapUpdater.getAppVersion();
        previewBuild = !!res?.preview;
        if (res?.versionName) return String(res.versionName).trim();
      } catch (_) {}
    }
    return FALLBACK_APP_VERSION;
  }

  async function fetchUpdateInfo(force = false) {
    const base = cachedOrigin;
    if (!base || !cachedToken) throw new Error("尚未连接电脑端，请先扫码配对后再在应用内检查更新");
    const curVer = await getCurrentAppVersion();
    if (previewBuild) throw new Error("测试版不接收正式版更新");
    const headers = await window.AgentChatNative.getHeaders("/app-update/check");
    if (!headers.Authorization || base !== cachedOrigin || switching) throw new Error("配对已变化，请重试");
    const q = `currentVersion=${encodeURIComponent(curVer)}${force ? "&force=1" : ""}`;
    const res = await fetch(`${base}/api/mobile/v1/app-update/check?${q}`, { cache: "no-store", redirect: "error", headers });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 404) {
        throw new Error("电脑端 AgentChat 尚未升级到支持手机在线更新的版本（需 v2.6.29.4+），请先替换电脑端新版");
      }
      const rawErr = String(data.error || "");
      if (/getaddrinfo failed|Errno 11001/i.test(rawErr)) {
        throw new Error("电脑端当前无法解析 GitHub 域名（网络未连接或代理未开启），请检查电脑网络后点「重新检查」");
      }
      if (/timed out|10060/i.test(rawErr)) {
        throw new Error("电脑端连接 GitHub 超时，请检查电脑网络或代理状态后点「重新检查」");
      }
      throw new Error(rawErr || `检查更新失败（HTTP ${res.status}）`);
    }
    if (data.verified !== true || !/^[0-9a-f]{64}$/.test(data.sha256 || "") ||
        !Number.isSafeInteger(data.size) || data.size <= 0 || data.size > 80 * 1024 * 1024 ||
        typeof data.hasUpdate !== "boolean" || data.currentVersion !== curVer ||
        !/^[1-9][0-9]{0,2}(?:[.](?:0|[1-9][0-9]?)){3}$/.test(data.latestVersion || "") ||
        data.assetName !== "AgentChat-" + data.latestVersion + "-android-release.apk" ||
        data.versionCode !== data.latestVersion.split(".").reduce((n,s) => 100*n + Number(s), 0)) {
      throw new Error("电脑未返回已验证的正式版清单，请先将电脑端更新至 2.6.35.0 或更高版本。");
    }
    return { ...data, pairedOrigin: base };
  }

  function fmtBytesMb(n) {
    const v = Number(n || 0);
    if (v >= 1048576) return (v / 1048576).toFixed(2) + " MB";
    if (v >= 1024) return (v / 1024).toFixed(1) + " KB";
    return v + " B";
  }

  function openAppUpdateDialog() {
    if (document.querySelector("#app-update-overlay")) return;
    let progressHandle = null;
    let latestInfo = null;
    let downloading = false;

    const overlay = document.createElement("div");
    overlay.id = "app-update-overlay";
    overlay.style.cssText = [
      "position:fixed;inset:0;z-index:9998;background:rgba(6,12,11,.76);backdrop-filter:blur(4px);",
      "display:flex;align-items:center;justify-content:center;padding:16px;box-sizing:border-box;"
    ].join("");
    overlay.innerHTML = `
      <div style="width:100%;max-width:440px;max-height:86vh;overflow:auto;background:var(--panel,#141f1d);color:var(--ink,#eef6f3);border:1px solid var(--line,rgba(255,255,255,.12));border-radius:16px;padding:16px;display:grid;gap:12px;box-shadow:0 16px 40px rgba(0,0,0,.45)">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <strong style="font-size:16px">🔄 检查与更新 AgentChat</strong>
          <button id="upd-close" type="button" class="sm-btn">关闭</button>
        </div>
        <div id="upd-status" style="font-size:13px;color:var(--muted,#9ab3ab)">正在通过电脑端安全查询 GitHub 最新版本…</div>
        <div id="upd-meta" hidden style="display:grid;gap:8px;padding:10px 12px;border-radius:12px;background:var(--bg,#0d1514);border:1px solid var(--line,rgba(255,255,255,.1))">
          <div id="upd-ver-line" style="font-size:14px;font-weight:600"></div>
          <div id="upd-file-line" style="font-size:12px;color:var(--muted,#9ab3ab)"></div>
          <pre id="upd-notes" style="margin:0;max-height:180px;overflow:auto;white-space:pre-wrap;word-break:break-word;font-family:inherit;font-size:12px;line-height:1.5;color:var(--ink,#eef6f3);padding-top:6px;border-top:1px dashed var(--line,rgba(255,255,255,.12))"></pre>
        </div>
        <div id="upd-prog-wrap" hidden style="display:grid;gap:6px">
          <div style="height:8px;border-radius:999px;background:rgba(255,255,255,.1);overflow:hidden">
            <div id="upd-prog-bar" style="height:100%;width:0%;background:#2ab37a;transition:width .15s linear"></div>
          </div>
          <div id="upd-prog-text" style="font-size:12px;color:var(--muted,#9ab3ab)">准备下载…</div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button id="upd-install-btn" type="button" class="primary" style="flex:1;min-width:160px" hidden>⬇️ 立即下载并安装</button>
          <button id="upd-recheck-btn" type="button" class="sm-btn">重新检查</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);

    const statusEl = overlay.querySelector("#upd-status");
    const metaEl = overlay.querySelector("#upd-meta");
    const verLine = overlay.querySelector("#upd-ver-line");
    const fileLine = overlay.querySelector("#upd-file-line");
    const notesEl = overlay.querySelector("#upd-notes");
    const progWrap = overlay.querySelector("#upd-prog-wrap");
    const progBar = overlay.querySelector("#upd-prog-bar");
    const progText = overlay.querySelector("#upd-prog-text");
    const installBtn = overlay.querySelector("#upd-install-btn");
    const recheckBtn = overlay.querySelector("#upd-recheck-btn");

    const closeModal = () => {
      if (progressHandle?.remove) {
        try { progressHandle.remove(); } catch (_) {}
        progressHandle = null;
      }
      overlay.remove();
    };
    overlay.querySelector("#upd-close").onclick = closeModal;

    const runCheck = async (force) => {
      if (downloading) return;
      statusEl.textContent = "正在通过电脑端查询 GitHub 最新版本…";
      latestInfo = null;
      metaEl.hidden = true;
      installBtn.hidden = true;
      recheckBtn.disabled = true;
      try {
        const info = await fetchUpdateInfo(force);
        latestInfo = info;
        metaEl.hidden = false;
        verLine.textContent = info.hasUpdate
          ? `发现新版本：v${info.currentVersion} → v${info.latestVersion}`
          : `当前已是最新版本：v${info.currentVersion}`;
        fileLine.textContent = `${info.assetName} · ${fmtBytesMb(info.size)} · SHA-256 ${String(info.sha256 || "").slice(0, 12)}…`;
        notesEl.textContent = info.releaseNotes || "暂无更新说明";
        statusEl.textContent = info.hasUpdate
          ? "电脑已核对发布签名。安装前还将检查文件摘要、应用包名、版本和签名。"
          : "未发现更高版本，无需安装。";
        installBtn.hidden = !info.hasUpdate;
        installBtn.disabled = !info.hasUpdate;
        installBtn.textContent = "下载并安装 v" + info.latestVersion;
        const updBadge = document.querySelector("#me-update-badge");
        const navMeDot = document.querySelector("#nav-me-dot");
        const verVal = document.querySelector("#me-version-val");
        if (verVal && info.currentVersion) verVal.textContent = "v" + info.currentVersion;
        if (updBadge) updBadge.hidden = !info.hasUpdate;
        if (navMeDot) navMeDot.hidden = !info.hasUpdate;
      } catch (err) {
        statusEl.textContent = err.message || "检查更新失败";
      } finally {
        recheckBtn.disabled = false;
      }
    };

    installBtn.onclick = async () => {
      if (!latestInfo?.hasUpdate || downloading) return;
      if (!CapUpdater?.downloadAndInstall) {
        statusEl.textContent = "当前设备无法使用 Android 原生更新器，已停止下载。";
        return;
      }
      downloading = true;
      installBtn.disabled = true;
      recheckBtn.disabled = true;
      progWrap.hidden = false;
      progBar.style.width = "4%";
      progText.textContent = "电脑端正在拉取并校验 GitHub 安装包，请稍候…";
      try {
        if (CapUpdater.addListener && !progressHandle) {
          progressHandle = await CapUpdater.addListener("updateProgress", (ev) => {
            const pct = Number(ev?.percent ?? -1);
            if (pct >= 0) {
              progBar.style.width = `${Math.max(4, Math.min(100, pct))}%`;
              progText.textContent = `正在下载更新包：${pct}%（${fmtBytesMb(ev.downloaded)} / ${fmtBytesMb(ev.total)}）`;
            } else {
              progText.textContent = `正在下载更新包：${fmtBytesMb(ev?.downloaded || 0)}…`;
            }
          });
        }
        if (latestInfo.pairedOrigin !== cachedOrigin || !cachedToken || switching) throw new Error("配对已变化，请重新检查");
        if (latestInfo.downloadPath !== "/app-update/apk") {
          throw new Error("电脑端返回的安装包路径无效。");
        }
        const res = await CapUpdater.downloadAndInstall({
          url: window.AgentChatNative.getApiBase() + "/app-update/apk",
          expectedSha256: latestInfo.sha256,
          expectedSize: latestInfo.size,
          expectedVersion: latestInfo.latestVersion,
          expectedCode: latestInfo.versionCode,
        });
        progBar.style.width = "100%";
        if (res?.needsInstallPermission) {
          progText.textContent = "已下载并校验完成！请在系统设置开启「允许来自此来源的应用」后返回再点一次按钮，无需重新下载。";
          installBtn.textContent = "✅ 已授权，立即启动安装";
          installBtn.disabled = false;
        } else {
          progText.textContent = "SHA-256 校验通过，已拉起系统安装界面！";
          installBtn.textContent = "重新拉起安装界面";
          installBtn.disabled = false;
        }
      } catch (err) {
        progText.textContent = err?.message || "下载或校验更新包失败，请重试";
        installBtn.disabled = false;
      } finally {
        downloading = false;
        recheckBtn.disabled = false;
      }
    };

    recheckBtn.onclick = () => runCheck(true);
    runCheck(true);
  }

  function mountNativeEndpointBox() {
    const pairCard = document.querySelector("#pair-screen .pair-card");
    if (!pairCard) return;
    let box = document.querySelector("#native-endpoint-box");
    if (!box) {
      box = document.createElement("div");
      box.id = "native-endpoint-box";
      box.style.cssText = "display:grid;gap:12px";
      box.innerHTML = `
        <div id="native-bound-bar" hidden style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 12px;border-radius:8px;background:var(--bg-surface-2,#f7f7f7);font-size:13px">
          <span id="native-bound-text" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1;color:var(--ink-2,#4a4a4a)"></span>
          <button id="native-health-btn" type="button" class="text-link-btn sm-link" style="flex:0 0 auto">测通</button>
        </div>
        <button id="native-scan-qr" type="button" class="primary pair-cta" style="width:100%">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 8V6a2 2 0 0 1 2-2h2M16 4h2a2 2 0 0 1 2 2v2M20 16v2a2 2 0 0 1-2 2h-2M8 20H6a2 2 0 0 1-2-2v-2M7 12h10"/></svg>
          <span>扫码连接电脑</span>
        </button>
        <details id="native-manual-wrap" style="text-align:center">
          <summary style="cursor:pointer;font-size:14px;color:var(--link,#2f5485);list-style:none;padding:6px 0">手动粘贴配对链接</summary>
          <div style="display:grid;gap:10px;margin-top:10px;text-align:left">
            <input id="native-pair-url" type="url" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false"
              placeholder="https://你的电脑.tailnet.ts.net/#pair=..."
              style="width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid var(--hairline-strong,rgba(0,0,0,.14));background:var(--bg-surface-2,#f7f7f7);color:var(--ink-1,#191919);font-size:14px">
            <button id="native-apply-url" type="button" class="sm-btn" style="width:100%;min-height:44px">载入配对链接并开始配对</button>
          </div>
        </details>
        <div id="native-endpoint-err" class="meta" hidden style="color:var(--red,#c92a2a);text-align:center"></div>
      `;
      const form = pairCard.querySelector("#pair-form");
      if (form) pairCard.insertBefore(box, form);
      else pairCard.appendChild(box);
      const showBoxErr = (txt) => {
        const errEl = box.querySelector("#native-endpoint-err");
        if (!errEl) return;
        errEl.textContent = txt || "";
        errEl.hidden = !txt;
      };
      box.querySelector("#native-health-btn").onclick = async () => {
        const btn = box.querySelector("#native-health-btn");
        if (!cachedOrigin) return;
        showBoxErr("");
        btn.disabled = true;
        btn.textContent = "测通中…";
        const t0 = Date.now();
        const ctrl = typeof AbortController === "function" ? new AbortController() : null;
        const timer = ctrl ? setTimeout(() => ctrl.abort(), 8000) : null;
        try {
          const res = await fetch(cachedOrigin + "/api/mobile/v1/health", {
            cache: "no-store", redirect: "error", ...(ctrl ? { signal: ctrl.signal } : {}),
          });
          const data = await res.json().catch(() => ({}));
          const ms = Date.now() - t0;
          if (res.ok && data.ok) {
            btn.textContent = `✅ ${ms}ms`;
          } else {
            btn.textContent = `⚠ HTTP ${res.status}`;
            showBoxErr(`电脑端返回 HTTP ${res.status}，请确认电脑 AgentChat 已开启「远程手机控制」。`);
          }
        } catch (err) {
          btn.textContent = "❌ 不可达";
          showBoxErr(err?.name === "AbortError"
            ? "连接电脑超时（8 秒），请确认手机 Tailscale 已开启且电脑未休眠。"
            : `无法连接电脑：${err?.message || "请检查 Tailscale 与手机私人 DNS 设置"}`);
        } finally {
          if (timer) clearTimeout(timer);
          btn.disabled = false;
        }
      };
      box.querySelector("#native-scan-qr").onclick = () => {
        showBoxErr("");
        openQrScanner(async (scannedUrl) => {
          const inp = box.querySelector("#native-pair-url");
          if (inp) inp.value = scannedUrl;
          try {
            await applyPairUrl(scannedUrl, { requirePairCode: true });
          } catch (err) {
            showBoxErr(err.message || "扫描到的链接无效，请重新扫码");
          }
        });
      };
      box.querySelector("#native-apply-url").onclick = async () => {
        showBoxErr("");
        try {
          await applyPairUrl(box.querySelector("#native-pair-url").value, { requirePairCode: true });
        } catch (err) {
          showBoxErr(err.message || "请输入有效的 https://.../#pair=... 完整配对链接");
        }
      };
    }
    const boundBar = box.querySelector("#native-bound-bar");
    const boundText = box.querySelector("#native-bound-text");
    if (boundBar && boundText) {
      boundBar.hidden = !cachedOrigin;
      if (cachedOrigin) boundText.textContent = "已绑定入口：" + cachedOrigin;
    }

    // 微信式收纳：扫一扫放到右上角「+」菜单与「我」页；检查更新放到「我」页并展示当前版本号与红点
    const triggerScan = () => {
      const plusMenu = document.querySelector("#top-plus-menu");
      if (plusMenu) plusMenu.hidden = true;
      openQrScanner(async (scannedUrl) => {
        try {
          await applyPairUrl(scannedUrl, { requirePairCode: true });
        } catch (err) {
          alert(err.message || "扫描到的链接无效，请重新扫码");
        }
      });
    };
    const plusScan = document.querySelector("#plus-scan-btn");
    if (plusScan) {
      plusScan.hidden = false;
      plusScan.onclick = triggerScan;
    }
    const meScan = document.querySelector("#native-rail-scan");
    if (meScan) {
      meScan.hidden = false;
      meScan.onclick = triggerScan;
    }
    const meUpd = document.querySelector("#native-rail-update");
    if (meUpd) {
      meUpd.hidden = false;
      meUpd.onclick = openAppUpdateDialog;
      getCurrentAppVersion().then((v) => {
        const verEl = document.querySelector("#me-version-val");
        if (verEl && v) verEl.textContent = "v" + v + (previewBuild ? " 测试" : "");
        if (previewBuild) {
          meUpd.hidden = true;
          meUpd.onclick = null;
        }
      }).catch(() => {});
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountNativeEndpointBox, { once: true });
  } else {
    mountNativeEndpointBox();
  }

  async function initNativeBridge() {
    const pairLink = new URLSearchParams(location.search).get("pairUrl");
    if (pairLink) {
      history.replaceState(null, "", location.pathname);
      await beginPairing(pairLink, false);
    } else {
      const record = await loadPairing();
      if (record.origin && !switching) {
        cachedOrigin = normalizeOrigin(record.origin);
        cachedPairSecret = record.pairSecret || "";
        cachedToken = cachedPairSecret ? "" : record.token || "";
      }
    }

    if (document.readyState !== "loading") {
      mountNativeEndpointBox();
    }

    // 静默检查一次新版（不弹窗打扰，有新版时像微信一样在「我」Tab 与「检查更新」行亮起红点 New）
    if (cachedOrigin && cachedToken) {
      setTimeout(async () => {
        try {
          const info = await fetchUpdateInfo(false);
          const verEl = document.querySelector("#me-version-val");
          if (verEl && info?.currentVersion) verEl.textContent = "v" + info.currentVersion;
          if (info?.hasUpdate) {
            const updBadge = document.querySelector("#me-update-badge");
            const navMeDot = document.querySelector("#nav-me-dot");
            if (updBadge) updBadge.hidden = false;
            if (navMeDot) navMeDot.hidden = false;
          }
        } catch (_) {}
      }, 4000);
    }
  }

  const readyPromise = initNativeBridge();

  window.AgentChatNative = {
    isNative: true,
    ready: readyPromise,
    openQrScanner,
    openAppUpdateDialog,
    getCurrentAppVersion,
    async openExternalFile(apiRelPath, filename) {
      await readyPromise;
      if (switching || !cachedOrigin || !cachedToken) {
        throw new Error("尚未连接电脑端，请先配对后再打开文件");
      }
      if (!CapUpdater?.openExternalFile) {
        throw new Error("当前 App 版本暂不支持直接调用手机外部应用打开，请先升级到最新 APK");
      }
      return await CapUpdater.openExternalFile({
        url: cachedOrigin + "/api/mobile/v1" + apiRelPath,
        filename: String(filename || "document").replace(/.*\//, ""),
      });
    },
    hasOrigin() {
      return Boolean(cachedOrigin);
    },
    getOrigin() {
      return cachedOrigin;
    },
    hasToken() {
      return Boolean(cachedToken);
    },
    hasPairSecret() {
      return Boolean(cachedPairSecret);
    },
    hasSession() {
      return Boolean(cachedToken || cachedPairSecret);
    },
    getApiBase() {
      return cachedOrigin + "/api/mobile/v1";
    },
    async getHeaders(path = "") {
      await readyPromise;
      const origin = cachedOrigin;
      if (switching || !origin) throw new Error("请重新扫码配对。");
      await verifyPrivate(origin);
      if (switching || cachedOrigin !== origin) throw new Error("电脑入口已切换，请重新配对。");
      const h = { "X-AgentChat-Native": "1", "X-AgentChat-Mobile": "1" };
      if (cachedToken && path !== "/pair" && path !== "/pair/finish") h.Authorization = "Bearer " + cachedToken;
      if (cachedPairSecret && path === "/pair/finish") h["X-AgentChat-Pair"] = cachedPairSecret;
      return h;
    },
    async savePairSecret(secret) {
      await savePairing("", String(secret || ""));
    },
    async saveToken(token) {
      await savePairing(String(token || ""), "");
    },
    async clearToken() {
      cachedToken = cachedPairSecret = "";
      await savePairing("", "");
    },
  };
})();

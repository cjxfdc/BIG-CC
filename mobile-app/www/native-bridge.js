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

  const CapPrefs = window.Capacitor?.Plugins?.Preferences || null;
  const IS_CAP_NATIVE = Boolean(window.Capacitor?.isNativePlatform?.());

  // 审计 §五.3：原生容器下清除旧版明文 localStorage 凭据，禁止无安全存储时静默回退到明文 localStorage
  if (IS_CAP_NATIVE) {
    try {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(PAIR_KEY);
    } catch (_) {}
  }

  async function storeGet(key) {
    if (CapPrefs) {
      const r = await CapPrefs.get({ key });
      return r?.value || "";
    }
    if (IS_CAP_NATIVE && (key === TOKEN_KEY || key === PAIR_KEY)) {
      throw new Error("原生安全存储插件未就绪，已拒绝明文回退");
    }
    return localStorage.getItem(key) || "";
  }

  async function storeSet(key, value) {
    if (CapPrefs) {
      if (value) await CapPrefs.set({ key, value: String(value) });
      else await CapPrefs.remove({ key });
      return;
    }
    if (IS_CAP_NATIVE && (key === TOKEN_KEY || key === PAIR_KEY)) {
      throw new Error("原生安全存储插件未就绪，已拒绝明文保存凭据");
    }
    if (value) localStorage.setItem(key, String(value));
    else localStorage.removeItem(key);
  }

  let cachedOrigin = localStorage.getItem(ORIGIN_KEY) || "";
  let cachedToken = "";
  let cachedPairSecret = "";

  function normalizeOrigin(raw) {
    const u = new URL(String(raw || "").trim());
    if (u.protocol !== "https:") throw new Error("仅允许连接 HTTPS 私网入口");
    return u.origin;
  }

  async function applyPairUrl(rawInput) {
    const raw = String(rawInput || "").trim();
    const matched = raw.match(/https:\/\/[^\s]+/i);
    const val = matched ? matched[0] : raw;
    const u = new URL(val);
    const orig = normalizeOrigin(u.origin);
    cachedOrigin = orig;
    await storeSet(ORIGIN_KEY, orig);
    localStorage.setItem(ORIGIN_KEY, orig);
    if (u.hash) {
      location.hash = u.hash;
    } else {
      history.replaceState(null, "", location.pathname);
    }
    location.reload();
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
      if (!/https:\/\/[^\s]+/i.test(val)) {
        statusEl.textContent = "已识别二维码，但不是有效的 AgentChat 配对链接，请对准电脑配对二维码";
        return;
      }
      try { navigator.vibrate?.(60); } catch (_) {}
      cleanup();
      await onResult(val);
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

  function mountNativeEndpointBox() {
    const pairCard = document.querySelector("#pair-screen .pair-card");
    if (!pairCard) return;
    let box = document.querySelector("#native-endpoint-box");
    if (!box) {
      box = document.createElement("div");
      box.id = "native-endpoint-box";
      box.style.cssText = "display:grid;gap:10px;margin:12px 0;padding:12px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line)";
      box.innerHTML = `
        <button id="native-scan-qr" type="button" class="primary" style="width:100%">📷 扫码配对（扫电脑二维码）</button>
        <label for="native-pair-url" style="font-size:13px;font-weight:600;margin-top:2px">或手动粘贴电脑端配对链接（HTTPS）</label>
        <input id="native-pair-url" type="url" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false"
          placeholder="https://你的电脑.tailnet.ts.net/#pair=..."
          style="width:100%;box-sizing:border-box;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink);font-size:14px">
        <button id="native-apply-url" type="button" class="sm-btn" style="width:100%;padding:10px 12px">载入电脑入口并开始配对</button>
      `;
      const form = pairCard.querySelector("#pair-form");
      if (form) pairCard.insertBefore(box, form);
      else pairCard.appendChild(box);
      box.querySelector("#native-scan-qr").onclick = () => {
        openQrScanner(async (scannedUrl) => {
          const inp = box.querySelector("#native-pair-url");
          if (inp) inp.value = scannedUrl;
          try {
            await applyPairUrl(scannedUrl);
          } catch (err) {
            alert(err.message || "扫描到的链接无效，请重新扫码");
          }
        });
      };
      box.querySelector("#native-apply-url").onclick = async () => {
        try {
          await applyPairUrl(box.querySelector("#native-pair-url").value);
        } catch (err) {
          alert(err.message || "请输入有效的 https:// 配对链接");
        }
      };
    }
    const inp = box.querySelector("#native-pair-url");
    if (inp && !inp.value && cachedOrigin) inp.value = cachedOrigin;

    // 在已登录侧栏顶部补充「📷 扫码」快捷入口（方便切换电脑或重新配对）
    const railActions = document.querySelector(".rail-head .row-gap");
    if (railActions && !document.querySelector("#native-rail-scan")) {
      const btn = document.createElement("button");
      btn.id = "native-rail-scan";
      btn.type = "button";
      btn.className = "sm-btn";
      btn.textContent = "📷 扫码";
      btn.title = "扫描电脑端配对二维码";
      btn.onclick = () => {
        openQrScanner(async (scannedUrl) => {
          try {
            await applyPairUrl(scannedUrl);
          } catch (err) {
            alert(err.message || "扫描到的链接无效，请重新扫码");
          }
        });
      };
      railActions.insertBefore(btn, railActions.firstChild);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountNativeEndpointBox, { once: true });
  } else {
    mountNativeEndpointBox();
  }

  async function initNativeBridge() {
    try {
      cachedOrigin = (await storeGet(ORIGIN_KEY)) || cachedOrigin;
      cachedToken = await storeGet(TOKEN_KEY);
      cachedPairSecret = await storeGet(PAIR_KEY);
    } catch (_) {}

    // 若从深度链接/二维码带入完整配对链接，自动解析私网 Origin 与配对码
    const params = new URLSearchParams(location.search);
    const pairLink = params.get("pairUrl");
    if (pairLink) {
      try {
        const u = new URL(pairLink);
        if (u.protocol === "https:") {
          cachedOrigin = u.origin;
          await storeSet(ORIGIN_KEY, cachedOrigin);
          localStorage.setItem(ORIGIN_KEY, cachedOrigin);
          if (u.hash && u.hash.includes("pair=")) {
            history.replaceState(null, "", location.pathname + u.hash);
          }
        }
      } catch (_) {}
    }

    if (document.readyState !== "loading") {
      mountNativeEndpointBox();
    }
  }

  const readyPromise = initNativeBridge();

  window.AgentChatNative = {
    isNative: true,
    ready: readyPromise,
    openQrScanner,
    hasOrigin() {
      return Boolean(cachedOrigin || localStorage.getItem(ORIGIN_KEY));
    },
    getApiBase() {
      return (cachedOrigin || localStorage.getItem(ORIGIN_KEY) || "") + "/api/mobile/v1";
    },
    async getHeaders() {
      await readyPromise;
      if (!cachedToken) cachedToken = await storeGet(TOKEN_KEY);
      if (!cachedPairSecret) cachedPairSecret = await storeGet(PAIR_KEY);
      const h = { "X-AgentChat-Native": "1", "X-AgentChat-Mobile": "1" };
      if (cachedToken) h["Authorization"] = "Bearer " + cachedToken;
      if (cachedPairSecret) h["X-AgentChat-Pair"] = cachedPairSecret;
      return h;
    },
    async savePairSecret(secret) {
      cachedPairSecret = String(secret || "");
      await storeSet(PAIR_KEY, cachedPairSecret);
    },
    async saveToken(token) {
      cachedToken = String(token || "");
      cachedPairSecret = "";
      await storeSet(TOKEN_KEY, cachedToken);
      await storeSet(PAIR_KEY, "");
    },
    async clearToken() {
      cachedToken = "";
      cachedPairSecret = "";
      await storeSet(TOKEN_KEY, "");
      await storeSet(PAIR_KEY, "");
    },
  };
})();

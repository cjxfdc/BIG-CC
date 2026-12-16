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

  function mountNativeEndpointBox() {
    const pairCard = document.querySelector("#pair-screen .pair-card");
    if (!pairCard) return;
    let box = document.querySelector("#native-endpoint-box");
    if (!box) {
      box = document.createElement("div");
      box.id = "native-endpoint-box";
      box.style.cssText = "display:grid;gap:10px;margin:12px 0;padding:12px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line)";
      box.innerHTML = `
        <label for="native-pair-url" style="font-size:13px;font-weight:600">粘贴电脑端配对链接（HTTPS）</label>
        <input id="native-pair-url" type="url" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false"
          placeholder="https://你的电脑.tailnet.ts.net/#pair=..."
          style="width:100%;box-sizing:border-box;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink);font-size:14px">
        <button id="native-apply-url" type="button" class="primary" style="width:100%">载入电脑入口并开始配对</button>
      `;
      const form = pairCard.querySelector("#pair-form");
      if (form) pairCard.insertBefore(box, form);
      else pairCard.appendChild(box);
      box.querySelector("#native-apply-url").onclick = async () => {
        const raw = box.querySelector("#native-pair-url").value.trim();
        const matched = raw.match(/https:\/\/[^\s]+/i);
        const val = matched ? matched[0] : raw;
        try {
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
        } catch (err) {
          alert(err.message || "请输入有效的 https:// 配对链接");
        }
      };
    }
    const inp = box.querySelector("#native-pair-url");
    if (inp && !inp.value && cachedOrigin) inp.value = cachedOrigin;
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

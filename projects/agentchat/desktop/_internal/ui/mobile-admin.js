"use strict";

(() => {
  const dlg = document.createElement("dialog");
  dlg.id = "mobile-admin";
  dlg.setAttribute("aria-label", "远程手机控制与独立 App 接入");
  dlg.innerHTML = `
    <div class="acm-head">
      <h2>远程手机控制</h2>
      <button type="button" class="ghost" id="mobile-close">关闭</button>
    </div>
    <p class="acm-meta" id="mobile-admin-state">正在读取手机网关状态…</p>
    <div class="acm-box acm-autostart" id="mobile-autostart-box">
      <label class="acm-autostart-label">
        <input type="checkbox" id="mobile-autostart-chk">
        <strong>启动 AgentChat 时默认开启远程手机控制</strong>
      </label>
      <span class="acm-meta" id="mobile-autostart-hint" style="margin:0">正在读取自启设置…</span>
      <span class="acm-meta" id="mobile-autostart-err" style="margin:2px 0 0;color:var(--warn,#d97706)" hidden></span>
    </div>
    <div id="mobile-rollback-warn" class="acm-box" style="border-color:var(--danger,#e5484d)" hidden></div>
    <div class="acm-box" id="mobile-config">
      <div class="acm-row">
        <button type="button" class="ghost" id="mobile-detect-ts">🔍 自动检测 Tailscale Serve</button>
        <button type="button" class="ghost" id="mobile-ts-start">⚡ 一键启用 Tailscale Serve</button>
        <span class="acm-meta" id="mobile-ts-hint" style="margin:0;flex:1">使用 Tailscale Serve 提供私网 HTTPS。请勿启用公网 Funnel。</span>
      </div>
      <form id="mobile-enable-form">
        <div class="acm-row">
          <input type="url" id="mobile-origin" required placeholder="私网 HTTPS 地址，例如 https://my-pc.tailnet.ts.net">
          <input type="number" id="mobile-port" min="1024" max="65535" value="7380" style="max-width:110px;min-width:90px" title="仅监听 127.0.0.1">
          <button type="submit" class="primary">开启手机网关</button>
        </div>
      </form>
      <p class="acm-meta" style="margin-bottom:0">移动端口严格仅绑定 <code>127.0.0.1</code>。请在 Tailscale 中仅放行本人设备，先核对地址和映射端口，再配对手机。</p>
    </div>
    <div id="mobile-manage" hidden>
      <div class="acm-box" id="mobile-listener">
        <div class="acm-row">
          <span>私网入口：<strong id="mobile-private"></strong></span>
          <button type="button" class="primary" id="mobile-invite">生成 5 分钟配对二维码</button>
          <button type="button" class="ghost" id="mobile-probe-btn">🩺 探活自检</button>
          <button type="button" class="ghost" id="mobile-pause-btn">暂停服务（保留已配对设备）</button>
          <button type="button" class="ghost" id="mobile-revoke-all-btn" style="color:var(--danger,#e5484d)">关闭并撤销全部设备</button>
        </div>
        <div class="acm-row" style="margin-top:8px;padding-top:8px;border-top:1px dashed var(--line,rgba(128,128,128,.25))">
          <span id="mobile-ka-state" style="font-size:12.5px">外出值守防休眠：未开启</span>
          <select id="mobile-ka-hours" style="max-width:145px">
            <option value="24">24 小时</option>
            <option value="168">7 天</option>
            <option value="720" selected>30 天（一个月）</option>
            <option value="2160">90 天</option>
            <option value="0">一直保持</option>
          </select>
          <button type="button" class="ghost" id="mobile-ka-toggle">开启外出保活</button>
        </div>
        <p id="mobile-ka-warn" class="acm-meta" style="color:var(--warn,#d97706);margin:4px 0 0" hidden></p>
        <div id="mobile-code" class="acm-qr" hidden>
          <img id="mobile-qr" alt="配对二维码">
          <div style="flex:1;min-width:200px">
            <p class="acm-meta">手机扫码打开后输入设备名，将在下方出现 8 位确认码；核对一致并配置同步范围与权限后批准。</p>
            <input type="text" id="mobile-link" aria-label="临时配对链接" readonly style="width:100%">
            <div class="acm-row"><span id="mobile-qr-ttl"></span><button type="button" class="ghost" id="mobile-cancel-qr">作废二维码</button></div>
          </div>
        </div>
      </div>
      <div id="mobile-policy-hint" class="acm-meta"></div>
      <h3 id="mobile-check-title">待核对确认的设备</h3>
      <div id="mobile-pending"></div>
      <div id="mobile-editor"></div>
      <h3>已配对设备</h3>
      <div id="mobile-devices"></div>
      <details style="margin-top:10px">
        <summary style="cursor:pointer;font-size:12.5px;color:var(--ink2)">空间隐私排除（勾选「仅限本机」后对所有手机完全隐藏）</summary>
        <div id="mobile-privacy-list" style="margin-top:6px;display:grid;gap:4px"></div>
      </details>
      <details style="margin-top:8px">
        <summary style="cursor:pointer;font-size:12.5px;color:var(--ink2)">最近手机操作审计记录</summary>
        <ul id="mobile-audit" class="acm-audit"></ul>
      </details>
    </div>
    <div id="mobile-admin-feedback" class="acm-feedback" role="status" style="position:sticky;bottom:0;margin-top:10px;padding:8px 10px;border-radius:8px;background:var(--panel,var(--bg,#fff));border:1px solid var(--line,rgba(128,128,128,.2));empty-cells:hide"></div>
  `;
  document.body.append(dlg);
  let mBackDown = false;
  dlg.addEventListener("pointerdown", (e) => { mBackDown = (e.target === dlg); });
  dlg.addEventListener("click", (e) => { if (mBackDown && e.target === dlg) dlg.close(); mBackDown = false; });

  const $m = (id) => dlg.querySelector("#" + id);
  const PERMS = [
    { id: "view", label: "查看", tip: "查看消息、公开进度、任务状态、成果与复核清单" },
    { id: "write", label: "发言", tip: "发送不触发模型调用的普通文字说明与备忘任务" },
    { id: "dispatch", label: "派单", tip: "触发模型调用（@点名、讨论唤醒牵头、补派缺项、任务派发）" },
    { id: "control", label: "控场", tip: "暂停/恢复、讨论↔开干、重开轮次、取消未完任务" },
    { id: "decide", label: "拍板", tip: "回答【待拍板】（含放行已批准后继）、审稿退回、核实待确认任务、终稿确认与核稿批准" },
    { id: "download", label: "下载预览", tip: "预览与断点续传下载已留存快照（下载后无法远程收回）" },
    { id: "upload", label: "上传资料", tip: "分片上传文档/图片到空间隔离区（不覆盖原件、不自动派单）" },
    { id: "ops", label: "成员运维", tip: "查看 A 模式托管成员脱敏状态与受控启停（严禁改命令/提权）" },
  ];
  let state = null;
  let edit = null;
  let timer = null;
  let busy = false;

  const feedback = (txt) => {
    const el = $m("mobile-admin-feedback");
    el.textContent = txt || "";
    el.hidden = !txt;
  };
  const postAdmin = (action, body = {}) => api("/api/human/mobile/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

  function mkBtn(label, cls, fn) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = cls || "ghost";
    b.textContent = label;
    b.onclick = fn;
    return b;
  }

  function wireCapDeps(line, inp) {
    const byVal = (v) => line.querySelector(`[value="${v}"]`);
    const view = byVal("view"), write = byVal("write"), control = byVal("control");
    const dispatch = byVal("dispatch"), decide = byVal("decide"), upload = byVal("upload"), ops = byVal("ops");
    if (inp.checked && inp !== view && view) view.checked = true;
    if ((inp === dispatch || inp === decide || inp === upload) && inp.checked && write) write.checked = true;
    if (inp === ops && inp.checked && control) control.checked = true;
    if (inp === write && !inp.checked) {
      if (dispatch) dispatch.checked = false;
      if (decide) decide.checked = false;
      if (upload) upload.checked = false;
    }
    if (inp === control && !inp.checked && ops) ops.checked = false;
    if (view && !view.checked) line.querySelectorAll("input").forEach((c) => { c.checked = false; });
  }

  function permissionForm(existing, rows = null) {
    const wrap = document.createElement("div");
    const visibleSpaces = rows || (state.spaces || []).filter((r) => !r.mobilePrivate);
    for (const room of visibleSpaces) {
      const line = document.createElement("div");
      line.className = "acm-room";
      line.dataset.room = room.id;
      const title = document.createElement("strong");
      title.textContent = (room.groupName ? `[${room.groupName}] ` : "") + room.name;
      line.append(title);
      const caps = Object.hasOwn(existing, room.id) && Array.isArray(existing[room.id]) ? existing[room.id] : [];
      for (const p of PERMS) {
        const lbl = document.createElement("label");
        lbl.title = p.tip;
        const inp = document.createElement("input");
        inp.type = "checkbox";
        inp.value = p.id;
        inp.setAttribute("aria-label", title.textContent + " " + p.label);
        inp.checked = caps.includes(p.id);
        inp.onchange = () => wireCapDeps(line, inp);
        lbl.append(inp, document.createTextNode(p.label));
        line.append(lbl);
      }
      wrap.append(line);
    }
    if (!rows && !visibleSpaces.length) {
      const p = document.createElement("p");
      p.className = "acm-meta";
      p.textContent = "暂无可授权的开放空间（已归档或设为「仅限本机」的空间不在此列）。";
      wrap.append(p);
    }
    return wrap;
  }

  function closeEditor() {
    edit = null;
    $m("mobile-editor").replaceChildren();
  }

  function clearCode() {
    $m("mobile-code").hidden = true;
    $m("mobile-link").value = "";
    $m("mobile-qr").removeAttribute("src");
  }

  function showEditor(item, isApproval) {
    feedback("");
    edit = { id: item.id, isApproval };
    const host = $m("mobile-editor");
    const box = document.createElement("div");
    box.className = "acm-box";
    box.style.borderColor = "var(--accent, #07c160)";
    box.style.boxShadow = "0 0 0 2px rgba(7,193,96,.18)";
    const h3 = document.createElement("h3");
    h3.textContent = isApproval
      ? `核对并授权设备：${item.label}（确认码 ${item.confirmation}）`
      : `修改「${item.label}」的同步范围与权限`;

    const scopeRow = document.createElement("div");
    scopeRow.className = "acm-row";
    scopeRow.innerHTML = `
      <label>同步范围
        <select id="ed-scope-mode">
          <option value="allowlist">仅指定空间</option>
          <option value="all_spaces">所有非私密空间，含今后新建的空间</option>
        </select>
      </label>
      <label>有效期
        <select id="ed-ttl-hours">
          ${isApproval ? "" : '<option value="">保留原到期时间</option>'}
          <option value="1">1 小时</option><option value="8">8 小时</option>
          <option value="24">24 小时</option><option value="168">7 天</option>
          <option value="720">30 天</option><option value="2160">90 天</option>
        </select>
      </label>`;
    const scope = scopeRow.querySelector("#ed-scope-mode");
    scope.value = item.scopeMode || "allowlist";
    scopeRow.querySelector("#ed-ttl-hours").value = isApproval ? "24" : "";
    const grpBox = document.createElement("div");
    const defaults = permissionForm({ common: item.defaultCaps || ["view"] }, [{ id: "common", name: "默认权限" }]);
    const quick = document.createElement("div");
    quick.className = "acm-row";
    const mark = full => defaults.querySelectorAll("input").forEach(c => { c.checked = full || c.value === "view"; });
    quick.append(mkBtn("默认只读", "ghost", () => mark(false)), mkBtn("选择全部权限", "ghost", () => mark(true)));
    const groupIds = [...new Set([...(state.groups || []), ...Object.keys(item.groupGrants || {})])];
    const groups = permissionForm(item.groupGrants || {}, groupIds.map(g => ({ id: g, name: "项目组 · " + g })));
    const note = document.createElement("p");
    note.className = "acm-meta";
    const form = permissionForm(item.grants || {});
    const label = document.createElement("p");
    label.className = "acm-meta";
    label.textContent = "默认权限也适用于今后新建的非私密空间。项目组设置覆盖默认权限，单个空间设置优先。";
    grpBox.append(label, quick, defaults, groups);
    scope.onchange = () => {
      grpBox.hidden = scope.value !== "all_spaces";
      note.textContent = grpBox.hidden
        ? "勾选要授权的空间，未勾选的空间不可见。派单可能产生模型费用，下载的文件无法远程收回。"
        : "单个空间未勾选时继承上方权限。要彻底隐藏空间，请改为「仅指定空间」或将空间设为仅限本机。";
    };
    scope.onchange();
    function collect(container) {
      const grants = Object.create(null);
      for (const line of container.querySelectorAll("[data-room]")) {
        const picked = [...line.querySelectorAll("input:checked")].map(c => c.value);
        if (picked.length) grants[line.dataset.room] = picked;
      }
      return grants;
    }
    const acts = document.createElement("div");
    acts.className = "acm-actions";
    acts.append(
      mkBtn(isApproval ? "确认配对并生效" : "保存权限变更", "primary", () => run(async () => {
        const grants = collect(form);
        const scopeMode = scope.value;
        const all = scopeMode === "all_spaces";
        if (!all && !Object.keys(grants).length) return feedback("请至少选择一个空间。要停止访问，可暂停或撤销设备。");
        const defaultCaps = all ? collect(defaults).common : ["view"];
        if (!defaultCaps) return feedback("请为新空间选择默认权限，至少需要查看权限。");
        const groupGrants = all ? collect(groups) : {};
        const ttl = box.querySelector("#ed-ttl-hours").value;
        const powerful = new Set([...Object.values(grants).flat(), ...Object.values(groupGrants).flat(), ...defaultCaps]);
        const names = PERMS.filter(p => p.id !== "view" && powerful.has(p.id)).map(p => p.label);
        const desc = all ? "所有现有及今后新建的非私密空间" : Object.keys(grants).length + " 个指定空间";
        if ((all || names.length) && !confirm(`请核对设备「${item.label}」\n范围为${desc}。\n${names.length ? "包含以下额外权限：" + names.join("、") : "仅查看"}。\n确认保存？`)) return;
        state = await postAdmin(isApproval ? "approve" : "grants", {
          grants, scopeMode, defaultCaps, groupGrants, ...(ttl ? { ttlHours: Number(ttl) } : {}),
          [isApproval ? "pairId" : "deviceId"]: item.id,
        });
        if (isApproval) clearCode();
        closeEditor();
        render();
        feedback(isApproval ? "已批准配对！正在等待手机自动领取凭据（通常 2 秒内自动进入工作台）。" : "同步范围与空间权限已即时生效。");
      })),
      mkBtn("取消", "ghost", closeEditor),
    );
    box.append(h3, scopeRow, grpBox, note, form, acts);
    host.replaceChildren(box);
    requestAnimationFrame(() => {
      try { box.scrollIntoView({ behavior: "smooth", block: "nearest" }); } catch (_) {}
    });
  }

  function syncMobileChrome(s) {
    if (!s) return;
    const badge = document.getElementById("mobileStatusBadge");
    if (badge) {
      badge.dataset.on = s.enabled ? "1" : "0";
      badge.textContent = s.enabled ? "已开启" : "未开启";
    }
    const setChk = document.getElementById("setMobileAutoStart");
    if (setChk) setChk.checked = s.autoStart !== false;
  }

  function render() {
    if (!state) return;
    syncMobileChrome(state);
    $m("mobile-admin-state").textContent = state.enabled
      ? `已开启 · 127.0.0.1:${state.port} · 本机 ${state.hostName || ""} · 已配对 ${state.devices.length} 台设备`
      : `手机网关未开启（上次配置：${state.origin || "未设置"} · 端口 ${state.port || 7380}）`;

    const autoOn = state.autoStart !== false;
    const autoChk = $m("mobile-autostart-chk");
    if (autoChk) autoChk.checked = autoOn;
    const autoHint = $m("mobile-autostart-hint");
    if (autoHint) {
      autoHint.textContent = autoOn
        ? "已启用：每次启动 AgentChat 将自动开启远程手机控制；取消勾选后改为手动开启。"
        : "已关闭自动开启：启动 AgentChat 时不会自动开启远程手机控制（需手动点击开启）。";
    }
    const autoErr = $m("mobile-autostart-err");
    if (autoErr) {
      if (state.serveWarning || (!state.enabled && state.autoStartError)) {
        autoErr.hidden = false;
        autoErr.textContent = state.serveWarning || ("本次自启未完成，" + state.autoStartError);
      } else {
        autoErr.hidden = true;
        autoErr.textContent = "";
      }
    }

    const rb = $m("mobile-rollback-warn");
    if (state.rollbackDetected) {
      rb.hidden = false;
      rb.innerHTML = "";
      const txt = document.createElement("span");
      txt.textContent = "⛔ 安全告警：" + (state.rollbackReason || "检测到数据库回档，历史授权已自动作废，请重新核验后配对。");
      const btn = mkBtn("确认恢复并重新配对", "primary", () => run(async () => {
        state = await postAdmin("confirm-recovery");
        render();
        feedback("已切换至新授权代次并永久保留历史撤销记录，现在可开启网关并配对新设备。");
      }));
      btn.style.marginLeft = "10px";
      rb.append(txt, btn);
    } else {
      rb.hidden = true;
    }

    $m("mobile-config").hidden = state.enabled;
    $m("mobile-listener").hidden = !state.enabled;
    $m("mobile-manage").hidden = false;
    $m("mobile-check-title").hidden = $m("mobile-pending").hidden = !state.enabled;
    $m("mobile-policy-hint").textContent = (state.serveVerified ? "已核对本机 Serve 映射 · " : "") + (state.readOnly ? "全局只读生效中 · " : "") +
      "空闲 " + state.idleHours + " 小时后过期 · 单次配对最长 90 天。暂停设备不会延长授权。";
    if (!state.inviteActive) clearCode();
    else $m("mobile-qr-ttl").textContent = "剩余 " + state.inviteExpiresIn + " 秒，勿转发链接";
    if (!state.enabled) {
      if (state.origin && !$m("mobile-origin").value) $m("mobile-origin").value = state.origin;
      if (state.port && !$m("mobile-port").dataset.changed && document.activeElement !== $m("mobile-port")) {
        $m("mobile-port").value = state.port;
      }
      clearCode();
    }
    if (edit && !(edit.isApproval ? state.pending : state.devices).some((x) => x.id === edit.id)) {
      closeEditor();
    }
    $m("mobile-private").textContent = state.origin;

    // 外出值守防休眠状态
    const ka = state.keepAlive || {};
    const fmtDur = (sec) => {
      const s = Math.max(60, Number(sec || 0));
      if (s >= 86400 * 2) return `${Math.floor(s / 86400)} 天 ${Math.floor((s % 86400) / 3600)} 小时`;
      if (s >= 3600) return `${Math.ceil(s / 3600)} 小时`;
      return `${Math.max(1, Math.ceil(s / 60))} 分钟`;
    };
    $m("mobile-ka-state").textContent = ka.enabled
      ? (ka.permanent
        ? "外出值守防休眠：已开启（一直保持直到手动关闭 · 允许息屏）"
        : `外出值守防休眠：已开启（剩余约 ${fmtDur(ka.remainingSec)} · 允许息屏）`)
      : "外出值守防休眠：未开启（电脑空闲后可能自动休眠断网）";
    $m("mobile-ka-toggle").textContent = ka.enabled ? "关闭外出保活" : "开启外出保活";
    const kw = $m("mobile-ka-warn");
    if (ka.lidWarning) { kw.hidden = false; kw.textContent = "⚠ " + ka.lidWarning; }
    else kw.hidden = true;

    function reject(item) {
      return mkBtn("拒绝", "ghost", () => run(async () => {
        state = await postAdmin("reject", { pairId: item.id });
        render();
        feedback("已拒绝该设备的本次配对。");
      }));
    }
    const pend = $m("mobile-pending");
    const pendNodes = (state.pending || []).map((item) => {
      const card = document.createElement("div");
      card.className = "acm-request";
      const txt = document.createElement("span");
      txt.innerHTML = `<strong>${esc(item.label)}</strong> · 8 位确认码 <code style="font-size:15px">${esc(item.confirmation)}</code>`;
      card.append(txt, mkBtn("核对并授权", "primary", () => showEditor(item, true)), reject(item));
      return card;
    });
    for (const item of (state.approving || [])) {
      const card = document.createElement("div");
      card.className = "acm-request";
      card.style.borderColor = "var(--accent, #07c160)";
      const txt = document.createElement("span");
      txt.innerHTML = `✅ <strong>${esc(item.label)}</strong>（确认码 <code>${esc(item.confirmation)}</code>）已批准，正等待手机自动领取凭据（余 ${Number(item.expiresIn || 0)} 秒；若手机停在等待页，请在手机点「立即检查授权状态」）`;
      card.append(txt, reject(item));
      pendNodes.push(card);
    }
    pend.replaceChildren(...(pendNodes.length ? pendNodes : [
      Object.assign(document.createElement("p"), { className: "acm-meta", textContent: "暂无待确认的配对请求。" }),
    ]));

    const devs = $m("mobile-devices");
    devs.replaceChildren(...((state.devices || []).length ? state.devices.map((item) => {
      const card = document.createElement("div");
      card.className = "acm-request";
      const spCount = Object.keys(item.grants || {}).length;
      const defaults = PERMS.filter(p => (item.defaultCaps || []).includes(p.id)).map(p => p.label);
      const scopeTag = item.scopeMode === "all_spaces"
        ? "全部开放空间 · 默认" + defaults.join("、") + " · " + Object.keys(item.groupGrants || {}).length + " 个项目组、" + spCount + " 个空间另设权限"
        : `指定 ${spCount} 个空间`;
      const txt = document.createElement("div");
      txt.className = "acm-device-info";
      const name = document.createElement("strong");
      name.textContent = item.label;
      const badge = document.createElement("span");
      badge.textContent = item.suspended ? "已暂停" : item.originMismatch ? "入口不符" : item.inUse ? "连接中" : "未连接";
      badge.className = "acm-status" + (item.suspended || item.originMismatch ? " acm-attention" : item.inUse ? " acm-connected" : "");
      const sub = document.createElement("div");
      sub.className = "acm-meta";
      const date = ms => new Date(ms).toLocaleString("zh-CN", { hour12: false });
      sub.textContent = scopeTag + "\n最近使用 " + date(item.lastActiveAt) + " · 授权至 " + date(item.expiresAt) +
        (item.idleExpiresAt < item.expiresAt ? "\n若保持空闲，将于 " + date(item.idleExpiresAt) + " 失效" : "");
      txt.append(name, badge, sub);
      const ops = document.createElement("span");
      ops.className = "acm-device-actions";
      ops.append(
        mkBtn(item.suspended ? "恢复访问" : "暂停访问", "ghost", () => run(async () => {
          if (item.suspended && !confirm(`恢复「${item.label}」的已有授权？`)) return;
          state = await postAdmin(item.suspended ? "resume" : "suspend", { deviceId: item.id });
          render();
          feedback(item.suspended ? "已恢复授权，请在手机上重新连接。" : "已暂停该设备，其他手机不受影响。");
        })),
        mkBtn("修改权限", "ghost", () => showEditor(item, false)),
        mkBtn("撤销设备", "ghost", () => run(async () => {
          if (!confirm(`确认立即撤销「${item.label}」的远程权限并断开其连接？`)) return;
          state = await postAdmin("revoke", { deviceId: item.id });
          render();
          feedback("已撤销设备，其事件流与后续下载将立即中断，且脱库账本已记录防回档。");
        })),
      );
      card.append(txt, ops);
      return card;
    }) : [Object.assign(document.createElement("p"), { className: "acm-meta", textContent: "暂无已配对设备。" })]));

    // 空间隐私排除列表
    const privHost = $m("mobile-privacy-list");
    privHost.replaceChildren(...(state.spaces || []).map((rm) => {
      const row = document.createElement("label");
      row.style.cssText = "display:flex;align-items:center;gap:8px;font-size:12.5px";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = Boolean(rm.mobilePrivate);
      chk.onchange = () => run(async () => {
        await api("/api/human/rooms/mobile-private", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ roomId: rm.id, mobilePrivate: chk.checked }),
        });
        await load();
        feedback(chk.checked ? `已将「${rm.name}」设为仅限本机，所有手机端已即时移除。` : `已解除「${rm.name}」的仅限本机锁定。`);
      });
      row.append(chk, document.createTextNode(`${rm.mobilePrivate ? "🔒 " : ""}${rm.groupName ? `[${rm.groupName}] ` : ""}${rm.name}`));
      return row;
    }));

    const aud = $m("mobile-audit");
    aud.replaceChildren(...(state.recentAudit || []).slice(0, 20).map((a) => {
      const li = document.createElement("li");
      li.textContent = `${new Date(a.at).toLocaleString()} · ${a.action} · ${a.roomId || "全局"} · ${a.targetId}${a.detail ? " (" + a.detail + ")" : ""}`;
      return li;
    }));
  }

  async function run(fn) {
    if (busy) return;
    busy = true;
    try { await fn(); } catch (err) { feedback(err.message || String(err)); }
    finally { busy = false; }
  }

  async function load() {
    const prevApproving = (state?.approving || []).length;
    const prevDevices = (state?.devices || []).length;
    const cur = await api("/api/human/mobile");
    if (JSON.stringify(cur) === JSON.stringify(state) && $m("mobile-admin-state").textContent) return;
    state = cur;
    render();
    if (prevApproving > 0 && (cur.devices || []).length > prevDevices) {
      feedback("🎉 手机已完成凭据领取并成功连接工作台！");
    }
  }

  window.openMobileAdmin = () => {
    if (!dlg.open) dlg.showModal();
    feedback("");
    run(load);
    clearInterval(timer);
    timer = setInterval(() => run(load), 2500);
  };

  window.toggleMobileAutoStart = (enabled) => {
    const flag = Boolean(enabled);
    run(async () => {
      state = await postAdmin("auto-start", { enabled: flag });
      render();
      const msg = flag
        ? "已开启：下次启动 AgentChat 将默认自动开启远程手机控制。"
        : "已关闭启动自动开启：下次启动 AgentChat 不会自动开启远程手机控制。";
      if (dlg.open) feedback(msg);
      else if (typeof toast === "function") toast(msg);
    });
  };

  async function refreshMobileBadge() {
    if (document.hidden || dlg.open) return;
    try {
      const cur = await api("/api/human/mobile");
      syncMobileChrome(cur);
    } catch (_) {}
  }
  setTimeout(refreshMobileBadge, 900);
  setInterval(refreshMobileBadge, 15000);

  $m("mobile-autostart-chk").onchange = (ev) => {
    const flag = Boolean(ev.target.checked);
    run(async () => {
      state = await postAdmin("auto-start", { enabled: flag });
      render();
      feedback(flag
        ? "已开启：下次启动 AgentChat 将默认自动开启远程手机控制。"
        : "已关闭启动自动开启：下次启动 AgentChat 不会自动开启（如需立即关闭当前连接，请点下方「暂停服务」）。");
    });
  };

  window.publishDesktopFocus = (info) => {
    if (!info || !info.roomId) return;
    api("/api/human/mobile/focus", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(info),
    }).catch(() => {});
  };

  $m("mobile-close").onclick = () => dlg.close();
  dlg.onclose = () => { clearInterval(timer); timer = null; clearCode(); closeEditor(); };
  $m("mobile-port").oninput = () => { $m("mobile-port").dataset.changed = "1"; };
  $m("mobile-cancel-qr").onclick = () => run(async () => {
    state = await postAdmin("cancel-invite");
    clearCode();
    render();
    feedback("已作废本次配对链接及尚未批准的请求。");
  });

  $m("mobile-detect-ts").onclick = () => run(async () => {
    $m("mobile-ts-hint").textContent = "正在检测本机 Tailscale Serve…";
    const info = await postAdmin("diagnostics", { port: Number($m("mobile-port").value || 7380) });
    if (info.serveUrl) $m("mobile-origin").value = info.serveUrl;
    $m("mobile-ts-hint").textContent = info.serveReady
      ? `✅ 已就绪：${info.serveUrl}（可直接开启手机网关）`
      : (info.hint || (info.installed ? "已检测到 Tailscale，请登录并点击「一键启用 Tailscale Serve」。" : "未安装 Tailscale，请先安装并登录同一 Tailscale 账号。"));
  });

  $m("mobile-ts-start").onclick = () => run(async () => {
    const port = Number($m("mobile-port").value || 7380);
    if (!confirm(`仅为 127.0.0.1:${port} 启用 Tailscale Serve？请先核对 Tailscale 访问规则。`)) return;
    const res = await postAdmin("tailscale-serve", { port, enable: true });
    if (res.serveUrl) $m("mobile-origin").value = res.serveUrl;
    feedback(res.ok ? `Tailscale Serve 已指向 127.0.0.1:${port}` : ("启用失败：" + (res.stderr || "请先登录 Tailscale")));
  });

  $m("mobile-enable-form").onsubmit = (ev) => {
    ev.preventDefault();
    run(async () => {
      state = await postAdmin("enable", {
        origin: $m("mobile-origin").value.trim(),
        port: Number($m("mobile-port").value || 7380),
        channel: "tailscale",
      });
      render();
      feedback("手机独立网关已开启，点击「生成 5 分钟配对二维码」开始扫码配对。");
    });
  };

  $m("mobile-invite").onclick = () => run(async () => {
    const inv = await postAdmin("invite", {});
    if (!dlg.open) return;
    $m("mobile-qr").src = inv.qr;
    $m("mobile-link").value = inv.url;
    $m("mobile-code").hidden = false;
    await load();
    feedback("已生成 5 分钟单次配对二维码（配对确认后原码自动失效）。");
  });

  $m("mobile-probe-btn").onclick = () => run(async () => {
    feedback("正在通过私网 HTTPS 入口探活…");
    const r = await postAdmin("health-probe", { origin: state?.origin });
    feedback(r.ok ? `✅ 入口通畅（延迟 ${r.latencyMs} ms）` : `⚠ 入口暂不可达：${r.error || ("HTTP " + r.status)}`);
  });

  $m("mobile-ka-toggle").onclick = () => run(async () => {
    const next = !(state?.keepAlive?.enabled);
    const rawH = $m("mobile-ka-hours").value;
    const hours = rawH === "0" ? 0 : Number(rawH || 720);
    await postAdmin("keepalive", { enabled: next, hours });
    await load();
    const label = hours === 0 ? "一直保持防休眠" : (hours >= 24 && hours % 24 === 0 ? `${hours / 24} 天` : `${hours} 小时`);
    feedback(next ? `已开启外出值守防休眠（${label}，允许屏幕熄灭）。` : "已关闭外出防休眠，系统恢复默认电源策略。");
  });

  $m("mobile-pause-btn").onclick = () => run(async () => {
    if (!confirm("暂停手机远程连接？已配对设备将保留，下次开启后无需重新扫码。")) return;
    state = await postAdmin("disable", { revokeAll: false });
    clearCode();
    closeEditor();
    render();
    feedback(state?.autoStart !== false
      ? "手机网关已暂停（已配对设备保留）。如希望下次启动也不自动开启，请取消勾选上方「启动 AgentChat 时默认开启远程手机控制」。"
      : "手机网关已暂停（已配对设备保留）。");
  });

  $m("mobile-revoke-all-btn").onclick = () => run(async () => {
    if (!confirm("关闭手机网关并立即撤销所有已配对设备？下次需要重新扫码确认。")) return;
    state = await postAdmin("disable", { revokeAll: true });
    clearCode();
    closeEditor();
    render();
    feedback("已关闭手机网关并撤销全部设备授权（脱库账本已记录）。");
  });
})();

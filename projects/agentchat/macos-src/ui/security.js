"use strict";

(() => {
  const root = document.getElementById("security-center");
  const feedback = document.getElementById("security-feedback");
  const base = "/api/human/security";
  const labels = { desktop: "电脑会话", mobile: "手机私网", agent: "Agent", update: "软件更新" };
  const actions = {
    session: "桌面会话已建立", denied: "身份或权限校验未通过", request: "已拒绝异常请求",
    settings: "安全策略已调整", export: "已导出安全记录", rotated: "已重置电脑会话",
    invalid_policy: "设置损坏，已启用限制", legacy: "使用了兼容凭据", joined: "成员已接入",
    rotation: "已轮换成员凭据", pair_blocked: "已阻止配对", limited: "已限制操作",
    permission: "已移除成员授权", enabled: "已开启私网", disabled: "已关闭私网",
    paired: "设备已配对", expired: "授权已到期", revoked: "已撤销授权", suspended: "已暂停设备",
    resumed: "已恢复设备", rights: "设备权限已调整", invite: "已生成配对码", rejected: "已取消配对",
    rollback: "检测到授权回档", origin: "入口不匹配", verified: "已验证更新签名", current: "无需更新",
    failed: "更新检查或校验未通过", downloaded: "更新包已校验", apk_verified: "已验证安卓更新",
    apk_blocked: "安卓更新校验未通过", budget: "已调整远程派单限额"
  };
  let data = null, active = "desktop", filter = "all", pending = false, shown = 20;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  };
  const post = (path, body = {}) => api(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  });
  function button(label, fn, id, cls = "") {
    const el = node("button", cls, label);
    el.type = "button";
    if (id) el.id = "sc-" + id;
    el.onclick = fn;
    return el;
  }
  function announce(text = "", error = false) {
    feedback.textContent = text;
    if (text && !error) toast(text);
    if (text && error) requestAnimationFrame(() => feedback.scrollIntoView({block: "center"}));
    feedback.classList.toggle("sc-alert", error);
  }
  async function work(run, success = "") {
    if (pending) return;
    pending = true;
    const focused = root.contains(document.activeElement) && document.activeElement.id;
    root.setAttribute("aria-busy", "true");
    root.inert = true;
    announce();
    try {
      await run();
      announce(success);
    } catch (err) {
      announce(err.message || "操作未完成，请刷新重试", true);
      try { data = await api(base); } catch { data = null; }
    } finally {
      pending = false;
      root.inert = false;
      root.setAttribute("aria-busy", "false");
      render();
      if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
    }
  }
  async function reload() { data = await api(base); }
  function apply(key, value) {
    const old = data.policy[key];
    let prompt = "";
    if (key === "headersOnly" && value) prompt = "仅允许空间或任务凭据通过请求头接入。旧版客户端可能需要更新连接指令。确认启用？";
    if (key === "mobileReadOnly" && !value) prompt = "关闭只读后，各台手机将恢复原有的空间权限。确认继续？";
    if (key === "mobileIdleHours" && value < old && data.mobile.devices)
      prompt = "已超过新空闲期限的设备将失效，需要重新扫码配对。确认调整？";
    if (key === "cliLimit" && (value === "member" || old === "read"))
      prompt = "后续任务可按新的上限使用成员原有授权。确认放宽？";
    if (prompt && !confirm(prompt)) return render();
    work(async () => {
      data = await post(base, { revision: data.revision, policy: { ...data.policy, [key]: value } });
    }, "已保存，后续请求按新设置处理。");
  }
  function toggle(key, title, message) {
    const el = node("input", "sc-switch");
    el.type = "checkbox";
    el.setAttribute("role", "switch");
    el.setAttribute("aria-label", title);
    el.id = "sc-" + key;
    el.checked = data.policy[key];
    el.onchange = () => apply(key, el.checked);
    return row(title, message, el, "label");
  }
  function select(key, title, map, value, fn) {
    const el = node("select");
    el.id = "sc-" + key;
    el.setAttribute("aria-label", title);
    for (const [k, v] of Object.entries(map)) el.add(new Option(v, k, false, String(value) === k));
    el.onchange = () => fn(el.value);
    return el;
  }
  function row(title, message, control, tag = "div") {
    const el = node(tag, "sc-row"), copy = node("div", "sc-copy");
    copy.append(node("b", "", title));
    if (message) copy.append(node("span", "", message));
    el.append(copy);
    if (control) el.append(control);
    return el;
  }
  function note(msg, alert = false) {
    return node("div", "sc-note" + (alert ? " sc-alert" : ""), msg);
  }
  function desktop(panel) {
    panel.append(
      row("仅限本机访问", "电脑接口监听回环地址，验证来源和会话。启动链接 2 分钟内仅可兑换一次。"),
      row("让其他电脑窗口退出", "刷新本窗口凭据，断开旧窗口的实时连接。手机与 Agent 保持原有授权。",
        button("重置会话", () => {
          if (!confirm("其他桌面窗口将无法继续访问。已显示的内容不会被远程清除。确认重置？")) return;
          work(async () => {
            const next = await post(base + "/rotate");
            SESSION_TOKEN = next.token;
            sessionStorage.setItem("acSession", SESSION_TOKEN);
            document.querySelector('meta[name="x-ac-session"]')?.remove();
            await reload();
          }, "会话已重置，请从桌面程序重新打开其他窗口。");
        }, "rotate")),
      row("外出前检查", "不需要远程访问时，关闭手机入口并取消自动开启。已配对设备将保留。",
        button("关闭入口", disable, "disable", "danger"))
    );
    panel.querySelector("#sc-disable").disabled = !(data.mobile.active || data.mobile.auto);
  }
  function disable() {
    if (!confirm("立即关闭手机入口，并取消开机自动恢复？正在运行的任务会继续执行。")) return;
    work(async () => {
      await post("/api/human/mobile/disable", { disableAutoStart: true, revokeAll: false });
      await reload();
    }, "已关闭入口并取消自动开启。");
  }
  function budget(panel, guard) {
    const box = node("details", "sc-budget");
    const desc = guard.tripped ? "已停止新增派单" : guard.enabled
      ? "已用 " + guard.usedCalls + (guard.maxCalls ? " / " + guard.maxCalls : "") + " 次" +
        (guard.maxMinutes ? " · 剩余约 " + guard.remainingMinutes + " 分钟" : "")
      : "未设限";
    box.append(node("summary", "", "远程派单限额　" + desc));
    const form = node("form", "sc-form");
    function input(id, title, initial, max) {
      const el = node("input"), label = node("label", "", title);
      Object.assign(el, { id: "sc-" + id, type: "number", min: "0", max: String(max), required: true, value: initial });
      label.append(el);
      form.append(label);
      return el;
    }
    const calls = input("calls", "调用次数", guard.maxCalls || (guard.enabled ? 0 : 20), 10000);
    const mins = input("minutes", "有效分钟", guard.maxMinutes || (guard.enabled ? 0 : 60), 129600);
    function save(enabled) {
      if (guard.enabled && !confirm(enabled ? "重新计时和计数，将立即恢复新增派单。确认继续？" : "移除派单限额后，手机可按空间权限继续派单。确认移除？")) return;
      work(async () => {
        await post("/api/human/mobile/remote-guard", { enabled, maxCalls: enabled ? calls.valueAsNumber : 0, maxMinutes: enabled ? mins.valueAsNumber : 0 });
        await reload();
      }, enabled ? "派单限额已生效，电脑重启后继续累计。" : "已移除手机派单限额。");
    }
    form.onsubmit = ev => { ev.preventDefault(); save(true); };
    const submit = node("button", "primary", guard.enabled ? "重新计数" : "启用限额");
    submit.type = "submit"; submit.id = "sc-budget";
    form.append(submit);
    if (guard.enabled) form.append(button("移除", () => save(false), "remove-budget", "ghost"));
    if (guard.tripped) box.append(note(guard.tripReason, true));
    box.append(note("全部手机共用。填 0 跳过该项。任一项达上限即停止新增派单，已有任务继续运行。"), form);
    panel.append(box);
  }
  function mobile(panel) {
    const m = data.mobile;
    panel.append(row(m.active ? (m.serveVerified ? "已核对本机 Serve" : m.tailnet ? "Serve 映射待核对" : "私网 HTTPS") : "手机入口已关闭",
      `${m.online} 台连接中 · ${m.suspended} 台暂停 · ${m.pending} 台待完成配对 · 自启${m.auto ? "已开" : "已关"}`,
      button("管理设备", () => {
        const dlg = document.getElementById("mobile-admin");
        dlg.addEventListener("close", () => work(reload), { once: true });
        window.openMobileAdmin();
      }, "devices")),
      toggle("mobileReadOnly", "全部手机临时只读", "保留原授权，禁止发言、派单、下载和其他写操作。"),
      toggle("tailnetOnly", "严格核验 Tailscale Serve", "只接受本机的私网 HTTPS 根路径映射。每分钟复查，无法核实时会关闭入口。"),
      row("空闲后失效", "以实际使用时间为准，到期后需重新配对。",
        select("idle", "设备空闲期限", { 1: "1 小时", 8: "8 小时", 24: "1 天", 168: "7 天", 720: "30 天" },
          data.policy.mobileIdleHours, val => apply("mobileIdleHours", Number(val)))));
    budget(panel, m.guard);
  }
  function agent(panel) {
    const d = data;
    panel.append(toggle("headersOnly", "仅接受请求头凭据", "要求空间或任务令牌，拒绝链接及正文传令牌。使用旧指令的客户端请先更新。"),
      toggle("pairingClosed", "暂停 Agent 邀请接入", "阻止新成员使用邀请码配对，已授权成员仍可连接。"),
      row("托管 CLI 授权上限", "限制后续启动参数，不中止现有进程。外部程序仍由操作系统和自身权限控制。",
        select("limit", "托管 CLI 授权上限", { member: "按成员设置", edit: "禁用任意执行", read: "不给予编辑和执行" }, d.policy.cliLimit, val => apply("cliLimit", val))));
    if (d.elevated.length) panel.append(note("以下是保存的成员授权，实际授予的权限还受上限约束。"));
    else panel.append(note("当前没有被授予编辑或任意执行权限的托管成员。"));
    d.elevated.forEach((m, i) => {
      const text = [m.edit && "编辑", m.execute && "任意执行"].filter(Boolean).join("、");
      panel.append(row(m.name, m.roomName + " · " + text, button("收回授权", () => {
        if (!confirm("收回「" + m.roomName + "」中「" + m.name + "」的编辑与任意执行授权？已经启动的任务会继续。")) return;
        work(async () => { data = await post(base + "/restrict", { room: m.room, agent: m.agent }); }, "已收回成员授权。");
      }, "restrict-" + i, "ghost")));
    });
  }
  function update(panel) {
    const u = data.update;
    panel.append(
      row("电脑端 " + (u.installed || "开发版"), u.signedInstallAvailable ? "支持签名校验安装，自动更新" + (u.automatic ? "已开启" : "已关闭") + "。" : "当前环境未启用程序内安装。",
        button("关于与更新", () => openDesktopUpdates(false), "updates")),
      row("最近一次检查", u.verified ? "更新清单签名已验证。" : u.status === "current" ? "没有更高版本。" : u.status === "error" ? "上次检查未完成，请重新检查。" : "暂未取得已验证的更新清单。"),
      row("安装前检查", "核对发布者签名、版本、大小和文件摘要。安卓端还会比对应用包名与安装签名。")
    );
  }
  function history() {
    const header = node("div", "sc-heading"), logs = node("div", "sc-log");
    header.append(node("b", "", "安全记录"),
      select("filter", "筛选安全记录", { all: "全部事件", alerts: "需关注", ...labels }, filter, val => {
        filter = val; shown = 20; render(); document.getElementById("sc-filter")?.focus({ preventScroll: true });
      }), button("导出", () => work(async () => {
        const result = await post(base + "/export");
        const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2)], { type: "application/json" }));
        const link = node("a");
        link.href = url; link.download = "AgentChat-security-" + new Date().toISOString().slice(0, 10) + ".json";
        document.body.append(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 30000);
        await reload();
      }, "已请求导出全部安全记录。"), "export", "ghost"),
      button("刷新", () => work(reload), "refresh", "ghost"));
    const rows = data.activity.filter(e => filter === "all" || (filter === "alerts" ? e.attention : e.channel === filter));
    for (const e of rows.slice(0, shown)) {
      const line = node("div", "sc-event");
      const date = new Date(e.at);
      const time = node("time", "", date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }));
      time.title = date.toLocaleString();
      line.append(time, node("span", "", labels[e.channel]), node("span", e.attention ? "sc-attention" : "", (actions[e.action] || "其他") + (e.count > 1 ? " × " + e.count : "")));
      logs.append(line);
    }
    if (!rows.length) logs.append(note("暂无匹配的记录。"));
    if (rows.length > shown) logs.append(button("加载更多", () => { shown += 50; render(); }, "more", "ghost"));
    root.append(header, logs, note("仅本机保存近 30 天内最多 512 条。导出全部记录，不含消息、设备名、路径和凭据。"));
  }
  function render() {
    root.replaceChildren();
    if (!data) {
      root.append(button("重新加载安全设置", () => work(reload), "retry"));
      return;
    }
    const nav = node("div", "sc-nav"), panel = node("div", "sc-panel"), m = data.mobile;
    if (data.needsReview) root.append(note("配置无法读取，已按严格策略限制。请重新确认各项设置。", true));
    if (data.logDegraded) root.append(note("部分安全记录未能写入，请检查本机磁盘空间。", true));
    if (m.rollback) root.append(note("检测到授权回档。请在手机私网中确认恢复后重新配对。", true));
    const status = {
      desktop: "本机访问", mobile: m.active ? (data.policy.mobileReadOnly ? "只读" : m.devices + " 台设备") : "已关闭",
      agent: data.elevated.length ? data.elevated.length + " 项成员授权" : "无额外授权",
      update: data.update.installed || "版本信息"
    };
    for (const key of Object.keys(labels)) {
      const b = button(labels[key], () => {
        active = key; announce(); render(); document.getElementById("sc-" + key).focus({ preventScroll: true });
      }, key);
      b.setAttribute("aria-pressed", String(key === active));
      b.append(node("small", "", status[key]));
      nav.append(b);
    }
    root.append(nav, panel);
    ({ desktop, agent, mobile, update })[active](panel);
    history();
  }
  window.showSecurityCenter = () => work(reload);
})();

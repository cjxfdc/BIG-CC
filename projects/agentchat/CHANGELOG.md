# AgentChat 稳定版更新记录

查看 [项目说明与版本演进脉络](README.md) · [AgentChat 使用指南](docs/USER_GUIDE.md) · [专门操作指南（SOP）](docs/OPERATION_GUIDE.md)。

> 说明：本目录同步维护 AgentChat Windows 桌面正式版与 Capacitor 手机独立 App 工程（云端 GitHub Actions 自动构建永久签名 Android Release APK）。

## v2.6.34.3 (2026-12-28)

- **修复跨电脑检查更新误报「当前已是最新版本」**：修复检查更新失败（超时/网络异常）时未清除旧 `current` 状态、后台 3 秒轮询与手动点击「检查更新」并发导致点击被静默丢弃、代理未缓存导致多轮请求超长等待、以及代理返回缓存列表的问题；同步放宽清单体积上限与轻微时钟偏差容错。
- **微信图标浅绿配色与图标焕新（`#07C160`）**：全端应用图标（`agentchat.ico` 与预览图）、桌面端主按钮/发送钮/徽标/气泡/托盘强调色及手机端暗色主色统一升级为清爽明亮的微信图标浅绿（高对比度深字，告别压抑深绿）。
- **牵头人发布任务在岗巡检与超时 `@我` 唤醒**：新增 `GET /api/room_status` 与牵头人实时在岗状态提示词注入，发任务前即可看清哪些角色在线/离线/未启动/未接入；新增后台巡检看门狗，当被派单角色迟迟未响应时，牵头人自动核查实时状态并 `@我` 唤醒人类（同单去重不刷屏、零多余派单），桌面端 `@你提醒` 横幅附带一键启动待接单 A 成员按钮。
- **审计缺陷全面修复**：彻底消除 `room_collaboration.lead_id` 与 `room_members.is_lead` 牵头人状态脑裂；修复已收尾空间带旧 `routeStamp` 绕过预览重开派单、未接入默认牵头漏检、手机端 `check_submission` 越权顺序及 `no_default_lead` 提示缺失；补齐 PyInstaller `hiddenimports`。

**升级方式**。Windows 用户可在「设置 → 更新」检查更新，或下载 Windows x64 压缩包。手动升级前请退出托盘并保留原有的 `app-data/`。Android 用户可在「我 → 检查应用更新」升级，或下载正式签名 APK。

## v2.6.34.2 (2026-12-28)

- **聊天与阅读**。桌面端点击右上角「协作」打开侧栏。长回复可从顶部或底部折叠，再展开时会在当前窗口按空间和消息恢复阅读位置。复制和引用仍保留全文。
- **派单与回执**。发送前可核对接收人。明确点名时只向指定成员派单。未点名时优先交给空间牵头人，普通空间没有指定牵头人时，仅在有唯一核心牵头成员的情况下自动选用。暂停、监听和手机授权设置继续生效。
- **电脑与手机接续**。两端可交接草稿和指令卡，按实际任务核对成员回执与交付。工作看板和 Matrix 分页加载，减少打开长任务列表时的等待。
- **协作配置与恢复**。改进组队、后台 CLI 唤醒和模型配置检查。模型被明确拒绝时，可针对失败任务恢复。更新检查失败时提供更具体的提示。

**升级方式**。Windows 用户可在「设置 → 更新」检查更新，或下载 Windows x64 压缩包。手动升级前请退出托盘并备份、保留原有的 `app-data/`。Android 用户可在「我 → 检查应用更新」升级，或下载正式签名 APK。独立测试版与正式版包名不同。

## v2.6.33.2 (2026-12-27)

- **彻底修复 WorkBuddy / CodeBuddy 跨电脑读不到最新模型或读出老模型表（兼容 CLI `2.185.0`）**：
  - 新增 `_workbuddy_product_config_models()` 实时缓存读取器，自动扫描 `~/.workbuddy/cache/acc-product-config-v3-*.json`、`~/.workbuddy/product-snapshots/` 及 `~/.workbuddy|~/.codebuddy/local_storage/*.info`（仅读模型 ID 与 `isDefault`，绝不触碰任何令牌或隐私字段），按最新时间戳直接提取客户端同步下来的 `agents[name="cli"].models` 实时清单与默认模型。
  - `detect_live_models("workbuddy")` 同步接入实时缓存与 `workbuddy.db` 最近使用模型；放宽 `_codebuddy_supported_models()` 正则窗口至 2000 字符并兼容多种 `--help` 输出格式；修正 `probe_local_models()` 去重保序逻辑。
  - 前端成员配置与运行参数弹窗（`modals.js`、`workbench.js`）在实时探测拿到有效模型后，不再把写死的旧参考表拼接进候选项，彻底消除老模型表污染。
- **桌面端一键可视化更新（下载进度条 + 原生安装进度窗 + 自动重启新版）**：
  - 「设置 → 更新」新增 **「立即下载并重启安装」** 按钮（`POST /api/human/update/install-now`）与实时下载进度条（展示已下载 MB、总大小与百分比），下载阶段自动加速轮询至 600ms。
  - 退出安装阶段弹出置顶原生 **「AgentChat 正在更新」进度窗**，全程可视化展示验签、解压、备份 `app-data`、健康检查与目录切换进度，完成后**自动重新启动新版 `AgentChat.exe`**；若异常失败则自动回滚并弹窗告知，不再静默消失。
  - 若更新进行中用户再次双击桌面图标，明确弹窗提示正在安装且完成后自动打开（不再静默闪退无反应）；`Installer.worker()` 自动随版本同步刷新，并修复托盘延期提示回调参数。

## v2.6.33.1 (2026-12-27)

- **Windows 桌面端正式签名应用内自动更新**：
  - Release 正式附带离线根公钥可验证的 Ed25519 签名清单（`agentchat-keyring.json/.sig` 与 `agentchat-update.json/.sig`）；其他电脑运行的旧版 Windows 桌面端（`v2.6.20.0 – v2.6.33.0`）可直接在「设置 → 更新」检测、验签下载并在退出后自动无损升级，保留全部 `app-data/` 数据。
- **修复跨电脑 WorkBuddy / CodeBuddy CLI 探测失败与未读到模型**：
  - `wrap_cli_argv()` 在 Windows 上自动为 `.cmd` / `.bat` 入口补齐 `cmd.exe /c` 调用，`check_cli_start()` 超时放宽至 6 秒并支持 `--version → -V → --help` 逐级回退，前端探测超时同步放宽至 12 秒。
  - 修复 `_codebuddy_supported_models()` 经 `resolve_cli_executable("codebuddy")` 定位可执行文件并使用多行正则解析模型列表；补充 Windows 注册表 Uninstall 路径扫描与 `session_model_switch_events` 默认模型回退，解决新机提示「CLI 版本检查失败」与读不到模型的问题。
- **新增本机绑定 Agent 实时刷新（免重启桌面端）**：
  - 新增 `POST /api/human/local-agents/refresh` 接口，刷新时主动重读 Windows 注册表最新用户/系统 `PATH` 与多关键词已安装应用目录，并在「新建协作」「邀请 Agent」和「成员配置」弹窗增加 **「🔄 刷新」** 按钮（打开弹窗时同步静默刷新），装好或配置好本机 CLI 后点击即可立即识别。
- **全量隐私脱敏**：
  - 清除所有历史个人默认项目标题、目录占位符、角色预设模板及硬编码本机路径，新电脑全新安装呈现纯净中性默认配置。

## v2.6.33.0 (2026-12-27)

- **映射本机目录工作产出隔离规则（`中间文件和成果`）**：
  - 所有新建空间或追加映射的本机目录自动建置 `中间文件和成果/中间文件` 与 `中间文件和成果/成果` 双子目录，保护项目根目录与原始文件不受工作产物污染。
  - 模式 A/B/C 派单提示词、超长回复落盘路径（迁至 `中间文件和成果/中间文件/agentchat-output/`）、空间模式说明、内置模板及向导文案统一注入目录隔离铁律。
- **成果文件夹直达浏览（免依赖发言点名）**：
  - 新增有界只读扫描模块 `agentchat_outputs.py` 及 `/api/human/artifacts/outputs`、`/api/mobile/v1/spaces/{rid}/artifacts/outputs` 接口，直接列出映射目录下 `中间文件和成果/成果/` 中的最新文档（受条数/深度/时长/64MB 体积严格限制），自动跳过符号链接/Windows Junction、隐藏/临时锁文件与超限文件。
  - 严格隔离跨空间共享目录（手机端默认屏蔽共用目录，桌面端仅在单空间显式勾选后临时展示），绝不泄露本机绝对路径，也不静默自动登记或归属消息；支持手机端「成果 → 只看文件夹」筛选与桌面成果面板一键核对登记。
- **手机端聊天同步与成果目录解耦（`catalog=defer` + `artifactRevision`）**：
  - 手机聊天增量同步启用 `?catalog=defer`，跳过大体积成果遍历，大幅降低弱网环境下的对话刷新耗时与流量占用。
  - 新增 `mobile_room_versions.artifact_version` 独立字段与 `artifactRevision` 修订号（普通聊天与跨空间操作不触发递增，仅成果留存或变更时推进），旧版 `v2.6.32.0` SQLite 数据库启动时自动无损迁移。
- **远程工作原件指纹一致锁与幂等登记**：
  - 工作原件分页预览、下载与手机端登记留存均支持 `expectedSha256` 一致性校验：核对后若原件被修改（即便路径与长度相同）一律返回 `409` 拦截，杜绝静默错登或跨版下载。
  - 手机端登记留存支持 `registrationId` 幂等重放，多并发提交只留存一版，且延迟重放不会将最新版本回滚为旧版；超长单行文本（>8MB）明确截断且不产生幽灵分页、不允许盲目批准。
- **全端完整日期时间戳（`YYYY-MM-DD HH:mm`）**：
  - 桌面端对话消息（悬停提示含秒 `YYYY-MM-DD HH:mm:ss`）、手机端消息/任务/记录、Markdown 导出及 Tkinter 回退界面全面升级为完整年份日期时间戳，彻底解决跨日/跨年上翻时时间重复混淆的问题。
- **Android 独立测试预览包隔离（`--preview`）与内联样式清理**：
  - `prepare-android.mjs` 新增 `--preview` 模式，生成独立包名 `com.cc.agentchat.mobile.preview`（应用名「AgentChat 测试」），严禁携带正式签名密钥并移除 `REQUEST_INSTALL_PACKAGES` 权限；`AgentChatUpdaterPlugin.java` 与 `native-bridge.js` 同步拦截测试版接收正式版更新。
  - 清理移动端 `mobile.html` / `index.html` 中残留内联 `style` 属性并迁移至 `mobile.css`。
- **新增原生 macOS 版（`AgentChat.app` / `.dmg`，按需手动发布）**：
  - 基于原生 Cocoa / WebKit WKWebView 与跨平台后端引擎补齐 macOS 适配（标准用户数据目录 `~/Library/Application Support/AgentChat/`、原生 Finder 目录选择与定位、Homebrew/nvm/Tailscale.app 自动寻路、`caffeinate` 防休眠、`pbcopy` 剪贴板、`flock` 单实例锁、进程组清理与 `Fernet` 凭据加密），支持完整本地多 Agent 协作与 Tailscale 远程手机操控。
  - 新增仅手动触发（`workflow_dispatch`）的云端 macOS 构建工作流 `.github/workflows/agentchat-macos-app.yml`，在 `v2.6.33.0` Release 附带 Apple Silicon (`arm64`) 与 Intel (`x86_64`) 原生 `.dmg`；日常更新仍仅构建 Windows 桌面版与 Android APK。

## v2.6.32.0 (2026-12-25)

- **启动 AgentChat 默认开启远程手机控制（可随时关闭）**：新增 `auto_start` 持久化配置（默认开启），每次启动桌面端自动按已保存入口与端口恢复远程手机网关（新环境后台静默检测 Tailscale Serve 就绪后自动开启），左侧栏「远程手机控制」展示实时 **已开启 / 未开启** 状态胶囊，并在「远程手机控制」弹窗顶部及「设置 → 对话与窗口」提供一键关闭默认自启开关；检测到回档告警或主机指纹异常时仍严格 `fail-closed` 禁止自动开启。
- **微信 8.x 风格手机端全面重构（通过四轮独立安全与正确性审计签收）**：按「消息 / 对话 / 待办 / 成果 / 我」清晰层级重排信息结构，保留浅色与深色模式，优化气泡、文件直达卡片、顶部状态条与输入面板层次；支持直板、折叠屏与宽屏自适应布局。
- **发送幂等与防重复派单闭环（P1 级加固）**：
  - 新增服务端原子作废墓碑接口 `POST /api/mobile/v1/spaces/{rid}/operations/{operationId}/cancel`，与 `submit()` 共享同一数据库事务锁：已受理返回原回执，未受理写入作废墓碑并以 `409 operation_cancelled` 拦截迟到提交，彻底杜绝网络抖动或换号重发产生重复派单；旧版电脑端不支持时自动回退为保留原单号重试。
  - 前端按设备/空间/操作号追踪在途提交，在途期间允许编辑新草稿与查询但禁止换号放弃；其他空间权限变化（`rights_changed`）触发逐空间自愈核实而不卡死当前空间；重开/升级后历史未确认单均强制先查电脑再决策，绝不误清用户已编辑的新草稿。
- **未批准模型拒收保稿与 403 精细分流**：`403 model_not_approved` 不再误判为撤权清场，留在原空间完整保留文字、引用、参数与待核上传，标红定位模型输入并在面板旁列出电脑已批准可用模型（含「沿用默认」）供人工选择；真正撤权立即清场，未知 403 先遮蔽再复核。
- **明确拒收立即退出忙态**：收到 `409 paused` / `stale_round` / `closed_round` 等明确业务拒绝后立刻退出「发送中…」与只读态、同步最新空间状态条，暂停期间允许继续编辑草稿，恢复后即刻解锁。
- **上传防丢与跨空间文件选择隔离**：每次选文件独立闭包锁彻底隔离跨空间误投；发 `commit` 前即按 `(deviceId, roomId, uploadId)` 持久化多条待核上传记录，关页重开或切空间不丢上传号、多文件互不覆盖，支持逐条/全部清除与撤权清空。
- **成果目录按需刷新与延迟预览防串页**：冷启动全局成果分批限流加载，网络恢复/电脑登记新成果免重载刷新，关闭或切换页立即作废旧预览请求。
- **仓库目录重构**：将 AgentChat 整体迁入独立项目空间 `projects/agentchat/`，与 `BIG-CC` 仓库后续新增的其他项目完全隔离。

## v2.6.31.5 (2026-12-24)

- **修复重新进入讨论后成员间互 `@` 无反应**：结束讨论开干后再次点击「重新进入讨论」时，成员间互相 `@` 现已恢复正常只读讨论接力，并保留跳数上限拦截与一键「放行继续」能力。

## v2.6.31.4

- **微信风格移动端界面重构**：重新设计信息层级与视觉排版，提升日常阅读与操作舒适度。
- **登录页层次重构**：全新品牌卡片与清晰 3 步连接引导，默认突出「扫码连接电脑」，手动地址折叠至高级选项。
- **消息 / 对话清晰分级**：一级「消息」列表采用彩色圆角头像、未读红点与运行绿点；点入二级沉浸式对话页自动隐藏底栏，顶部精简为返回箭头与右上角 `⋯` 聊天信息与控制抽屉。
- **扫码、更新与工具合理收纳**：主界面彻底清理堆叠按钮；扫码收至右上角 `+` 菜单与「我」页；「检查应用更新」移至「我」页并配版本号与红点 `New` 提醒；聊天内上传/模型参数收入输入框 `+` 面板。
- **在线状态与授权时长透明提醒**：顶部新增微信式轻量「电脑已在线」状态条（点击直达详情），并在全新「我」Tab 中集中展示延迟测速、剩余授权倒计时（临期自动琥珀色预警）、防休眠状态与全局熔断控制。
- **底栏与字体体系升级**：升级为线性 SVG 图标 4 Tab（消息 / 待办 / 成果 / 我）及微信标准红点与数字角标。

## v2.6.31.3

- **手机对话流直达成果**：任务完成后，产出的文件与交付正文直接以「📎 成果直达」卡片内嵌显示在对应对话气泡下方，支持一键在线预览、用 WPS 打开或登记留存，无需再切去「成果」页查找。
- **前台每秒实时计时与极速增量刷新**：前台展示时每秒原地刷新任务已运行耗时（零闪烁、不干扰输入法），活跃任务 1–2 秒自动增量同步并修复 SSE 并发刷新丢包；切至后台自动休眠省电。
- **桌面端彻底根治死锁**：修复 `store.lock ↔ server.cond / runner.lock` 锁顺序反转死锁与托管进程重试持锁拉子进程隐患。

## v2.6.31.1

- 修复手机进入含思考过程的空间时因 `thought` 字典对象调用 .strip() 导致 HTTP 500 加载失败并误报「电脑离线」的问题，同时格式化手机端思考链展示。
- 手机连接默认有效期与空闲超时延长至 **30 天**（最长 90 天），电脑外出防休眠默认 **30 天** 并新增 **90 天 / 一直保持** 选项。
- 优化手机端异常状态判定：仅网络不可达或网关 502/503/504 才显示「电脑离线」。

## v2.6.31.0 (2026-12-23)

### Mobile Desktop-Parity Remote Control
- **Member & Bridge Process Control**: Top member status strip with live state dots, tap-to-manage member sheet (start/stop/restart managed CLI bridges individually or all at once, view live sanitized bridge logs, mute/unmute individual member guard, quick @mention), room Token/calls monitor (⚡ 监控), and global fuse (🛡️ 总熔断).
- **Full Space Lifecycle & Search**: Search/filter spaces by name/group/topic, pinned spaces first, create new spaces from mobile, edit room name/group/topic/mode/pin/done/archive, search room history (🔍), and export Markdown (📤) directly into WPS/external apps.
- **Chat, Tasks & Artifact Closure**: Quick @成员 bar above composer, on-demand AI thought viewer (💭 思考), pin/unpin & recall messages with pinned banner, toggle & delete dynamic tasks, and 1-tap 📌 登记留存 for workspace files right from mobile.
- **1-Click Desktop Full-Control Preset**: Added ⚡ 主力全权操控 preset in desktop mobile-admin.js granting full daily remote-control capabilities in one click while keeping high-risk CLI command edits and arbitrary host paths desktop-only.
- **Updater Reliability**: Added automatic retry in MobileApkUpdater for transient GitHub DNS/network blips.
## v2.6.30.5 (2026-12-22)

### Native Mobile External File Opener (WPS / System Apps)
- **Open artifacts & workspace files in WPS Office / native Android apps**: Added openExternalFile in AgentChatUpdaterPlugin.java + mobileFileUrl / prepareFileDownload in AgentChatPairing.java (using FileProvider cacheDir/shared_docs/ + Intent.ACTION_VIEW chooser with accurate MIME types for .docx, .xlsx, .pptx, .pdf, .md, .txt, images, etc.).
- **Secure workspace binary download API**: Added GET /api/mobile/v1/spaces/<rid>/workspace-file/download gated by download capability and strict _workspace_file path validation with audit logging.
- **1-click PC permission toggle**: Added "允许手机用 WPS/外部应用打开原件（全空间下载）" checkbox in desktop mobile-admin.js so users can enable WPS opening across all spaces in one click.
## v2.6.30.4 (2026-12-22)

### Mobile Workspace File Preview & Performance
- **Tappable workspace files & delivery bodies in Mobile Artifacts**: Added read-only /api/mobile/v1/spaces/<rid>/workspace-file/preview endpoint (strictly bounded to room-mapped directories, supporting .txt/.md/.csv/.json/.py/.docx/.xlsx pagination) and clickable **「在线预览」/「看稿/核审」/「查看本轮交付正文」** buttons on every round card in the mobile Artifacts tab.
- **23× faster delivery.catalog() + 10× HTTP gzip**: Cached per-call directory walk & file inspection in `agentchat_delivery.py` (4029ms -> 171ms on large rooms) and enabled automatic gzip compression (450KB -> 42KB) + 45s socket timeout in `agentchat_mobile_http.py`.
## v2.6.30.3 (2026-12-22)

### Mobile Pairing & Connection Overhaul
- **Fix mobile pending-pair auto-poll**: Fixed mobile.js timer missing st.pendingPair polling so the phone now automatically polls /pair/finish every 1.5s and enters the workbench immediately once the PC approves (and survives transient network drops without dropping pending state).
- **Eliminate blank "正在连接" dead-end screen**: Fixed startup 401 fallback and bare-origin submission in `mobile.js` + `native-bridge.js`; added inline health probe (🩺 测通), retry button, manual check button (立即检查授权状态), cancel button, and clickable topbar connection status.
- **Fix native SSE EOF reconnect**: Reconnect and resync automatically when Tailscale/proxy closes an idle fetch SSE stream cleanly.
- **Desktop pairing approval UX**: Moved #mobile-editor directly under pending requests with smooth auto-scroll, defaulted new approvals to `all_spaces`, made feedback banner sticky, and added `approving` state in `admin_state()` so approved devices never vanish between PC approval and phone token pickup.


## 2.6.30.2（2026-12-21 活跃心跳型超时防误杀 + 失败/超时群内可见提示 + 大上下文预警）

- **活跃心跳型超时（彻底告别长思考任务满 600s 被强杀）**：
  - `agentchat_bridge.py` 将原写死的 600 秒总时长硬上限拆分为 **空闲超时 `--idle-timeout 300`**（连续 5 分钟无任何 stdout/stderr 输出才判定卡死）与 **总时长上限 `--timeout 1800`**（30 分钟），只要 CLI 正在持续输出思考步骤或调用工具，就不会在中途被一刀强杀；同时每 45 秒向桌面端回传实时进度心跳，防止长思考期间底部思考卡片提前消失。
- **失败与超时全量在聊天区可见（告别“大思考完突然啥都没有”）**：
  - `cli_stream_error`、`invalid_model`、`cli_timeout`、`cli_idle_timeout`、`cli_permission_denied`、`cli_exit_*` 等 CLI 异常/超时发生时，服务端自动向聊天区写入简洁脱敏的系统提示（不触发下游派单），清晰展示失败类型、已运行耗时与最后进度步骤，并引导人工在顶栏黄条或「总览」一键重派。
- **超大上下文前置预警**：
  - 单次拼装 Prompt 超过 8 万字时，在实时思考进度条、任务回执及超时提示中主动提醒“当前携带上下文偏长，建议先使用「截断」归档旧阶段”。

## 2.6.30.1（2026-12-21 全栈安全加固、外观交互重构、增量性能优化与 Android Release 签名）

- **外观与交互全面升级（v15 统一设计体系）**：
  - 统一主界面、跨空间工作台（Workbench）、协作栏、远程手机控制弹窗与手机端视觉令牌；成员栏改为单行紧凑胶囊并保护任务抽屉展开时的空间主标题；全界面单色 SVG 图标；新增 `Ctrl+P` Spotlight 快捷命令面板、`Alt+↑/↓` 极速切群、Markdown 表格排版与代码块一键复制。
  - 修复前端首屏 CSS 加载顺序、补齐内联 SVG favicon 实现零 404/零控制台错误，新增无会话直接打开浏览器时的中文引导空态卡片，并升级 SSE 解析器兼容多行标准帧。
- **桌面端与移动端深度安全加固**：
  - **严格文件边界与防 RCE**：附件与 `open-file` 强制空间授权根目录校验，封禁 UNC/网络盘/跨空间访问；禁止 `.svg`/`.html` 内联渲染并强制 `CSP: sandbox` + `nosniff`；可执行脚本仅允许资源管理器定位。
  - **全接口会话强制鉴权与严格 CSP**：移除本机非浏览器绕过豁免，`/api/human/*` 与 `/api/stream` 全面要求 `X-AgentChat-Token`；采用一次性 `#launch=` 兑换会话；全 UI 零内联 `onclick`，开启 `script-src 'self'; script-src-attr 'none'` 严格 CSP，语义化重构 `actions.js`。
  - **凭据加密与更新根公钥**：空间凭据改用 SHA-256 存库 + Windows DPAPI 保险箱，新创建/禁用旧全局令牌不再留明文；注入离线生成的 Ed25519 生产更新根公钥（`PRODUCTION_ROOT`）。
  - **Android 原生安全保险箱与 Release 签名 APK**：新增 `AgentChatVaultPlugin`（AndroidKeyStore AES-256-GCM + AAD，禁止 Android 降级明文 `Preferences`）与 `AgentChatPairing`；APK 更新器严格钉死已配对私网域名并禁用重定向；关闭 Android 12+ 云备份与换机迁移；GitHub Actions 切换至持久密钥签名的 **Release APK**（支持无卸载覆盖升级）。
- **稳定性与性能跃升**：
  - SQLite 升级为每线程独立连接 + `WAL` + `busy_timeout=5000` + `foreign_keys=ON` + `BEGIN IMMEDIATE` 显式写事务；全量清除 74 处静默吞异常改为脱敏轮转结构化日志；修复 `delete_room()` 外键删除顺序并彻底清理 30+ 关联子表，杜绝孤儿记录。
  - 桌面端拆分 `bootstrap` + `delta` 增量快照，新增基于 `write_rev` 与运行态签名的**零 SQL 空闲快路径**；SSE 直接推送消息并跳过普通消息的多余 80ms 轮询；手机端大文件下载改为按变更版本/1 MiB 复核授权，大幅降低全局锁争抢。

## 2.6.29.4（2026-12-17 手机 App 内置一键更新 + 桌面代理校验分发 + 微信输入法底层加固）

- **手机 App 内置「🔄 更新」与一键下载安装**：
  - 手机 App 侧栏顶部新增 **「🔄 更新」** 按钮，并支持登录后静默检查一次 GitHub 最新版本（有新版时自动高亮为 **「🔄 有新版」**）。
  - 桌面端新增鉴权接口 `/api/mobile/v1/app-update/check` 与 `/api/mobile/v1/app-update/apk`：由电脑端代手机查询 GitHub 最新 Release、拉取 APK 并先完成一轮 SHA-256 指纹校验，再通过 Tailscale 私网加密流式下发到手机（**手机端全程无需翻墙、无需手动传包**）。
  - Android 原生壳新增 `AgentChatUpdaterPlugin`（内置 `FileProvider` 与 `REQUEST_INSTALL_PACKAGES` 权限）：手机端展示实时下载进度条，落盘后二次复核 SHA-256，首次自动引导开启「允许安装未知应用」（返回后免重下直接安装），随后一键拉起安卓系统安装界面完成覆盖升级。
  - GitHub Actions 构建工作流支持从仓库 Secrets 读取持久签名密钥（`ANDROID_KEYSTORE_BASE64` 等），配置后未来所有版本均可无卸载直接覆盖更新并保留配对状态。
- **微信输入法底层兼容性再加固**：关闭 Capacitor 实验性 `captureInput` 按键劫持，让 Android WebView 原生 `InputConnection` 直接对接微信输入法语音听写与长按连续删除。

## 2.6.29.3（2026-12-17 手机内置扫码配对 + 修复微信输入法语音中断与长按删除）

- **手机独立 App 内置「📷 扫码配对」与相册识码（零 Google Play 依赖）**：
  - 在配对界面与已登录侧栏顶部新增 **「📷 扫码配对 / 📷 扫码」** 按钮，内置后置摄像头实时取景扫码（优先调用硬件 `BarcodeDetector` 并内置离线 `jsQR` 兜底，无 GMS 的国产安卓手机亦可离线秒扫），同时支持 **「🖼️ 从相册/截图识别」** 兜底；扫码识别后自动载入电脑入口并直接进入确认配对页，不再需要手动复制粘贴长链接。
  - Android 打包清单新增相机权限声明（`android.permission.CAMERA`）。
- **彻底修复微信输入法（WeType）语音输入中断与长按删除不能连续删除**：
  - 改为严格差异化更新 DOM（仅当消息列表、成员列表、进度或权限状态真正变化时才更新），取消轮询/SSE 刷新期间对 `#entry.readOnly`、`#composer` 与 `#mention-select` 的无条件覆写，杜绝安卓 WebView 反复触发 `InputMethodManager.restartInput()` 导致语音听写断线；
  - 语音/拼音组合输入期间（`compositionstart` ~ `compositionend`）冻结非紧急输入栏 DOM 改动，并将草稿持久化改为 `650ms` 防抖异步落盘（避免在每次删除/听写回调里同步阻塞 `localStorage` 导致长按退格无法连续删除）；
  - 稳定 `visualViewport` 布局更新（忽略 `<6px` 的输入法语音栏微幅抖动并移除 `visualViewport.scroll` 高频重排）。
- **弱网/5G 超时体验优化**：将手机端默认请求超时由 `10s` 放宽至 `25s`，并将超时错误替换为清晰中文提示。

## 2.6.29.2（2026-12-17 Android 真机配对输入框时序修复）

- **修复 Android 独立 App 配对界面缺少输入框与按钮**：修复 `mobile-app/www/native-bridge.js` 等待原生安全存储异步回调后再监听 `DOMContentLoaded` 导致的真机竞态漏挂载问题，现在无论 `Capacitor Preferences` 耗时多久均立即显示「粘贴电脑端配对链接（HTTPS）」输入框与「载入电脑入口并开始配对」按钮，并支持从整段粘贴文本中自动提取 `https://...` 链接。
- **启动同步等待原生存储就绪**：`mobile.js` 启动前等待 `AgentChatNative.ready` 完成，避免已配对手机重开 App 时误判未配置入口。

## 2.6.29.1（2026-12-17 双端架构全项审计整改、模型切换兜底与协作体验升级）

### 模型切换与错误回执彻底闭环（终结“400 模型不存在仍被当成功回复”）
- **结构化错误拦截 + 零误发群聊**：模式 A CLI 流式输出优先识别结构化错误事件（`is_error` / `type=error` / `turn.failed`）及 exit-0 模型拒绝诊断正文（严格匹配本次请求的模型名，绝不误伤引用或代码块里的示例报错）；拦截后原子回报 `/api/dispatch/fail`（或 `/api/dispatch/unknown`），不再把 `400 model ... service info not found` 贴进聊天室当成“已完成回复”，也不会触发下游误派单。
- **新建单配置冻结快照（`snapshot_queued`）**：排队中的任务在建单瞬间即固化当时的空间与成员默认模型、思考强度与上下文配置；中途修改成员默认模型不会篡改已排队任务，且不影响显式「本单设置」修改。
- **实时模型直选与大小写纠偏**：成员配置「🧠 模型与上下文」页提供实时探测模型直选下拉框（含自定义模型输入与命令 `--model` 冲突提示），自动对同提供商唯一大小写差异做规范化（例如 `DeepSeek-v4.1-flash` → `deepseek-v4.1-flash`）；任务详情清晰展示失败类型、请求模型与诊断摘要。

### 桌面端高频协作与界面修复
- **彻底修复切换空间跨群串显（选 B 群却显示 A 群内容）**：切换侧栏空间时立即清理选中态、清空旧群消息与进度条、收起已完成提示条，并以房间代次（`reqRoom` / `sseGen`）阻断旧群迟到刷新与 SSE 回写，杜绝串群。
- **成员配置弹窗分类重构 + 对比度修复**：将值守配置弹窗重组为 **「🔌 接入与模式」「🧠 模型与上下文」「🛡️ 触发与预算限额」** 三大分类标签页，按模式动态显隐无关控件，底部统一 `💾 保存配置`；修复绿色人类气泡中未匹配点名芯片浅灰白字模糊看不清的问题（对比度提升至 `14.8:1+`）。
- **讨论阶段支持明确 `@` 邀请成员发言（方案 A）**：未点名消息仍仅由牵头响应；讨论阶段明确 `@成员` 或 `@all` 可邀请被点名成员参与讨论（强制只读、禁止文件编辑与命令执行、禁止 Agent 间乒乓接力，支持未匹配点名「仅补派缺项」）。
- **所有触发与预算限额默认设为 `0`（不限）+ 人工放行派发**：将冷却时间、Agent 间接力跳数、单次回复字数、每小时调用次数、单群 Token 上限出厂默认值全部设为 `0`（不限，用户按需自填）；内置一次性幂等迁移升级历史默认值并保留自定义值；自定义跳数拦截时支持消息下方一键 **「▶ 人工放行派发」** 重置跳数继续流转。

### 桌面端与手机端共用架构 8 项独立审计全量闭环
- **鉴权通道严格分离与本机路径脱敏**：原生 App 走 `Authorization: Bearer` + `X-AgentChat-Native: 1`，浏览器 PWA 走 `__Host-agentchat-mobile` Cookie，混传立即拒返回 `400`；手机端所有接口递归剥离宿主机本地路径字段与 Windows 盘符路径。
- **手机端令牌零明文降级与禁用云备份**：Capacitor 原生壳启动自动清除历史明文 `localStorage` 令牌，原生安全存储插件缺失时拒绝静默回退明文；Android Manifest 强制声明 `android:allowBackup="false"`。
- **手机端模型白名单与原子成果拍板事务**：手机端单条消息覆盖模型/强度需具备 `control` 权限且严格校验目标成员白名单（越权返回 `403`）；成果拍板禁止静默默认 `approve`，正式批准强制核对 `expectedSha256` 并将权限、完整核阅覆盖、指纹核验、消息写入、拍板状态、幂等回执与审计日志合入**单一原子 SQLite 事务**（高并发同 `opId` 严格去重）。
- **远程调用独立防失控护栏（`remoteGuard`）**：在保持本地桌面默认不限额的前提下，为手机远程触发提供独立的次数/时长硬熔断护栏（超限返 `429 remote_guard_tripped`）。
- **手机端切群防错发、核阅区间合并与目录实时推送**：手机切群先清空旧 DOM 并锁定发言/上传/控场/拍板直到新群同步就绪；文本/Word/Excel 核阅按连续区间合并记录（防跳末漏读），PDF/图片标明暂不支持直接完整批准（留意见/退回仍开放）；SSE 在唤醒后实时重算授权空间并立即推送新非私密空间目录变更（`mobile_private` 零泄露）。
- **撤销账本分域与同机恢复闭环**：将永久撤销设备（`revokedIds`）与当期有效设备（`epochActiveIds`）分离；护栏文件丢失且库内存在有效设备时 fail-closed 拦截，并新增桌面端「确认本机已恢复」人工确认闭环（重新启用网关时自动完成核认，解决备份回档后的重开死锁）。

## 2.6.29.0（2026-12-16 手机远程同步、独立 App 工程与全项审计闭环）

### 手机远程控制与独立 App（Android / iPhone / 折叠屏）
- **独立监听、进程内逻辑隔离网关**：移动端口严格仅绑定 `127.0.0.1`（不暴露 `/api/human/*` 桌面管理面），同时支持浏览器 PWA（`__Host-` HttpOnly Cookie）与 Capacitor 独立手机 App（`Authorization: Bearer` + `X-AgentChat-Native: 1`，令牌绝不进 URL query，支持跨域 SSE 事件流与鉴权文件/媒体流）。
- **全空间自动同步与「🔒 仅限本机」隐私排除**：主力机支持按「自动同步现有及今后新建空间（新空间默认只读）」或「指定空间白名单」授权，可对可信项目组预授 `查看+发言+派单`；新建空间时即可勾选「仅限本机」，从创建事务起即排除在所有手机同步、搜索、聚焦与推送之外（零推送）。
- **脱库授权代次与撤销账本（防同机备份回档复活）**：将授权代次与撤销记录独立于业务 SQLite 备份保管，正常重启保留有效设备，同机恢复旧备份或换机时自动拦截并作废回档库旧授权。
- **看稿安全加固（Excel 精确坐标对齐 + Word/文本连续翻页 + 完整核阅门禁）**：
  - Excel 预览严格按单元格坐标补齐空行与空列，展示 `A/B/C` 列头、行号、工作表名、合并单元格与公式缓存提示，杜绝空列导致的金额错列；
  - Word/文本/Excel 支持连续翻页与直达末尾，未核对完整所选版本前禁用「正式批准」（服务端同步强拦 `409 incomplete_preview`），随时可提交「留意见」或「退回修改」；展示全部历史版本并支持任意两版对比。
- **撤权秒清与断网重载回执对账**：撤掉空间权限后立即关闭已打开的看稿弹窗、清空 DOM 与草稿并丢弃迟到异步响应；写操作发前按设备+空间持久化，断网重载后自动查询服务端 `/operations/{opId}` 明确区分已送达/未送达并支持按原单号安全重试。
- **隔离安全分片上传（`upload` 权限）与外出值守保活**：暂存区位于工作目录之外，拒绝路径穿越、可执行后缀与压缩炸弹，落盘至 `_mobile_uploads/` 且绝不自动派单；桌面端支持 Tailscale Serve 一键托管检测/启停与 Windows `SetThreadExecutionState` 外出防休眠（允许息屏、只读合盖提醒）。
- **5 视口折叠屏适配与云端 APK 构建**：完整覆盖直板机、矮横屏、阔折叠与中折叠三档布局，新增 `mobile-app/` Capacitor 工程与 GitHub Actions Android APK 自动构建工作流。

### 桌面端成果面板与目录体验升级（含 2.6.27.4 / 2.6.28.0）
- 移除对话成果单条 6 项上限，支持中英文弯引号路径解析，右上角「成果」新增按对话轮次倒序展示，右上角映射目录支持点击一键打开本地文件夹。
- 双端共用终稿确认快照版本锁 `previewVersion`（默认 `keep_running` 保留在途任务，清单变动返 `409` 且零取消）。

## 2.6.27.3（2026-12-15 独立审计全项闭环与界面体验修复）

### 三项 P1 独立审计阻断全量修复

- **P1-1 拆解终稿锁群，杜绝文本关键词误锁与静默取消任务**：
  - 终稿锁群改为仅认有权限的显式结构化标记或人工结构化确认；普通回复里的“请拍板 / 还没有终稿 / 最终结论待确认”等词仅提示候选意图，绝不再自动锁群或静默取消其他排队任务。
  - 若群内仍有未完成任务，结构化确认前明确列出受影响任务清单，由人工选择「保留未完成任务继续执行」或「确认收尾并取消未开始任务」，并持久化写入 `final_delivery_records`。
  - 新增只读 **「终稿锁群与取消复核」** 面板（右上角「更多」、工作总览及成果面板均可进入，兼容旧版本锁群取消记录）：支持按终稿消息、触发时间、受影响任务复核并勾选恢复**未启动/未送达**的被取消任务，严格禁止自动重发已送达或待核实（`sent_unknown`）任务。
- **P1-2 修复 Markdown 加粗/斜体/列表点名漏派与路由补派闭环**：
  - 升级 `@` 解析器（`parse_mentions_detailed`）：先剥离代码块、引用行、行内代码与引号区，再支持 `**@审核员**`、`__@复核__`、`*@经办*` 及列表前缀；优先精确成员名与角色名。
  - 别名冲突（如多位 `-WorkBuddy` 成员时的 `@WorkBuddy`）与紧连中文（如 `@审核员请核对`）不做猜测式群发，在消息下方展示「已派给谁 / 未匹配原因 / 候选勾选 / **仅补派缺项**」，与正常派单共用 `(room_id, agent_id, trigger_msg_id)` 幂等键，已存在有效任务不重复生成。
- **P1-3 成果候选完整保留相对路径与登记前二次核对**：
  - 修复成果文件提取与去重逻辑：完整保留经校验的相对子目录路径（兼容 `/`、`\`、含空格路径及多映射目录），按 `(roomId, dirId, 规范化相对路径)` 与 `(来源消息, SHA-256)` 区分成果，不再按裸文件名去重，同名多路径标为待确认，绝不静默退回根目录旧稿。
  - 新增登记前原件核查（展示完整相对路径、映射目录、大小、修改时间与 SHA-256），提交登记时二次校验原件指纹，原件变动返回 `409` 拦截。

### P2 上下文预算透明化与日常高频交互修复

- **P2 对齐输入预算与历史取样、实传参数透明回执**：默认 `auto` 历史模式按输入字数预算动态扩展历史取样上限（高预算如 40 万字不再硬截断在最近 12 条），新增「历史范围（按预算自动扩展 / 本阶段 / 仅最近窗口 / 全部历史 / 指定消息补入）」；设置面板与派单回执分开展示「历史范围 / 输入字数预算 / 模型窗口 / 实传参数 / 省略情况」，不支持窗口参数的接入端直接标明未下发及原因。
- **修复运行中成员误报「卡死」**：修复 `probe_agent_liveness` 在上一轮重任务结束后新任务子进程 CPU 低于旧峰值时误判「卡死」的缺陷；空闲归零基线，子进程变更、CPU 变化或近 3 分钟有实时进度上报均正常显示「后台工作中」，仅同一子进程树连续超 10 分钟零变动才标疑似卡死。
- **修复通知条插在「自由执行中」标题栏上方及叠堆问题**：将协作状态栏与置顶栏固定在 `<header>` 下方，所有瞬态通知条统一移至对话流顶部；出现新 `@你` 提醒时自动收起旧的「已完成回复」提示条并清理 Markdown 符号。
- **修复动态任务抽屉按钮裁剪**：优化任务抽屉宽度与弹性布局，`🚀 发布并 @` 按钮完整显示不裁边。

## 2.6.27.2（2026-12-15 CLI 兼容与默认不限额）

- **修复旧版 CLI `unknown option '--context-window'` 报错**：调整子进程 `PATH` 优先级（优先使用用户环境中的新版原生 `codebuddy.EXE`）并新增静默 `--help` 能力探测（零黑框闪窗），不支持 `--context-window` 的旧版 CLI 自动跳过并在回执标注原因；非零退出时透出真实 `stderr` 首行错误。
- **默认放开调用次数与 Token 上限**：新建与默认出厂配置的每小时调用上限、单群 Token 上限调整为 `0`（不限），并内置一次性幂等迁移升级历史出厂默认限额（保留用户自定义限额）。

## 2.6.27.1（2026-12-15 模型思考强度与上下文长度全入口补齐）

- 在新建向导第 3 步、邀请 Agent 弹窗、值守配置弹窗与输入框「强度与上下文」四处统一补齐**思考强度**（`minimal / low / medium / high / xhigh / max`）与**上下文长度 / 模型上下文窗口**（`--context-window`）配置，并透传至 WorkBuddy/CodeBuddy、Codex（`model_reasoning_effort`）与 Claude CLI。

## 2.6.27.0（2026-12-15 重大质量与体验升级）

### 交付质量与上下文链路根治（P1 独立审计全项修复）

- **历史硬约束不再被截断**：移除模式 A 历史消息 300 字硬截断（`HIST_CLIP`）；人类置顶消息作为固定硬约束优先保留在本次输入预算内；必需材料超出预算时明确报错并提示调高输入预算，绝不静默丢弃关键条件。
- **上游长稿全文直传下游**：超长回帖落盘留存全文的同时，不再把群回执正文截断为 900 字摘要（改为聊天界面自动折叠展示，点击可展开全文）；下游 `pipelineInput` 完整接收上游全文，彻底解决长稿末尾约束在接力中丢失的问题。
- **独立核对（盲审）真正物理隔离**：模式 A 执行独立核对时改走专用纯净输入清单与独立临时工作目录，不再拉取群历史、后续消息、无关映射目录或复用先前会话；普通消息继续完整保留思考与工作过程折叠展示。
- **正式交付与成果清单打通**：群聊顶栏新增常驻 **「成果 N」** 快捷入口；A / B / C 的有效任务交付正文自动留存进成果清单，支持「全部 / 正文 / 文件 / 拍板」筛选；正文提及但尚未登记的本地文件列为「待确认」支持一键填入登记；已交付、已登记、已验收三态独立追溯。

### 派单可靠性、零黑框弹窗与界面交互升级

- **彻底消除桌面跳黑框**：为所有 `spawn_in_job` 子进程及 `taskkill` 进程树回收补齐 `CREATE_NO_WINDOW` 与 `STARTF_USESHOWWINDOW + SW_HIDE`，成员重启、异常退出恢复或超时清理期间不再弹出黑色控制台窗口或抢占前台焦点。
- **「邀请 Agent」界面与新建向导统一 + 模式 A 一键自动入场**：重构已有空间内的「邀请 Agent 进群」弹窗，与新建协作向导第 3 步完全对齐（团队/角色预设下拉 + 紧凑角色标签池 + 本机客户端自动联动模式与实时模型探测 + 按模式动态显隐字段 + 接入说明折叠收纳）；选模式 A 时内置初始权限勾选（授权 CLI 文件编辑 / 任意命令），点击 **「🚀 登记并自动启动 CLI 入场」** 直接完成登记并拉起后台 CLI 挂机进程，无需二次打开值守弹窗。
- **派活与牵头 `@` 稳定性全面加固**：
  - 强化 `@` 解析：兼容全角 `＠`、`、` `：` 等标点、精准+角色+别名混合匹配；自动排除代码块、引用块与邮箱里的假 `@`；牵头同一条消息同时含 `@我` 与 `@同事`（非显式终稿）时不再误锁群吞掉派单。
  - 放宽模式 A 默认 CLI 超时至 **600 秒（10 分钟）**，避免大型 PDF / 多文件深度复核在 5 分钟被误杀转待核实而反复手动「重新派发」。
  - 牵头派单免冷却误拦；暂停成员保留 `pending` 交接单；重启立即回收未启动的 `claimed` 单；托管进程异常退出自动恢复一次并回收孤儿单；任务详情新增派单路由说明。
- **新增「↓ 滚动到最新」悬浮按钮**：上翻阅读历史或点击来源跳转时自动锁定阅读位置（不被轮询和流式进度拽回底部），并实时提示 `↓ 滚动到最新 · N 条新消息`；点击一键回到真实底部并恢复跟随。
- **左侧项目名真执行小转圈与待办角标**：按有效执行口径区分「执行中（小环转动 + `执行中 N`）」「在线待命（静态点，不误转）」「排队」「待人工处理（橙色数字角标，含模式 B 待复制/待代传）」与异常态，支持折叠分组汇总与减少动态效果。
- **模型、思考强度与上下文预算独立设置**：支持按「空间默认 / 成员 / 本次派单 / 未领单」分层设置模型、思考强度（不支持或客户端拒绝时明确提示，不静默降级）、本次输入范围（精简 8k / 标准 32k / 深入 96k / 自定义）与输出要求（群内简答 / 完整交付 / 摘要附全文），任务详情展示「模型回执与本次材料」。

## 2.6.26.6

- 修复多角色回报 `@主笔`（`hop = 2`）被默认 `hopLimit = 2` 静默拦截（`blocked_hop`）及并发回帖被默认 `cooldown = 30s` 误杀（`blocked_cooldown`）的问题：默认接力上限调整为 `8` 跳、默认冷却调整为 `0s`。
- 修复模式 A 通过 `/api/dispatch/claim` 领取人类发言时未清零本地 `agent_hops` 计数的问题；编排任务豁免客户端防乒乓误拦；触发跳数或冷却拦截时在群内明确输出系统提示。

## 2.6.26.5（相对 2.6.20.1 累计正式更新）

### 讨论态与开干态双向一键切换（2.6.26.4 – 2.6.26.5）

- 解决空间处于「讨论阶段」时，用户要求主笔直接开干却仍被讨论态规则拦截、在群内反复兜圈不派活的问题。
- 在讨论阶段条中新增一键 **「🚀 结束讨论 · 直接开干」** 按钮，点击后立即解除讨论锁定并切换至自由/可派单状态，随后即可直接 `@` 成员派活或继续流转。
- 在自由与已派单阶段新增 **「💬 重新进入讨论」** 按钮，并在顶栏「更多」菜单中同步提供入口，支持开干后随时重新进入讨论阶段；同时优化讨论态牵头提示词，避免机械兜圈。

### 界面防遮挡与顶栏自由缩放（2.6.26.2 – 2.6.26.3）

- **消息操作浮条防遮挡**：将消息气泡的悬停操作条（回复、置顶、转任务、复制、撤回）移至气泡下方并增加隐形防断触过渡区，同时将消息序号（`#xx`）设为默认柔和可见，彻底避免操作浮条遮挡消息序号和头像行。
- **顶栏成员状态栏可自由拖拽与收起**：为顶栏成员状态栏新增水平/垂直拖拽手柄，可按需自由拉长拉宽并自动记住偏好尺寸，同时提供一键折叠/展开按钮，解决成员多时遮挡正文对话区的问题。

### 独立审计修复与安全加固（2.6.26.2）

- 修复金额/数值解析（`supports_amount` 与 `comparison.number_change`）对货币符号（`¥`/`$`/`€`/`£`/`RMB`/`USD`）、负号（`-`/`−`）及会计括号负数（`($1,234.50)`）的识别盲区，避免报价变化漏报或误判。
- 修复模式 B 成员窗口绑定（`bindMemberWindow`）在旧调用路径下的变量缺失，并自动补回成员标识与窗口标题提示。
- 修复局部重做在暂停态升级恢复时的血缘重建与空间暂停/结束态校验。
- 扩展数据库清点覆盖全部新增 8 张业务表，对 Word/更新包 ZIP 解析增加流式字节上限防护（防 Zip-bomb），加固 Matrix 快照索引，并自动清理残留的 `agentchat-review-*` 临时目录。

## 2.6.26.0 – 2.6.26.1

### 成果版本对照、独立交叉核对、定位批注与局部重做

- **成果指纹与按位置对比**：成果登记实时追踪工作原件与留存版指纹关系；支持 `.docx`（顶层段落 `P`、表格单元格 `T#R#C#`）与 UTF-8 文本（行号 `L#`）按位置对照与数值变化提示，换稿需重新登记并拍板。
- **独立交叉核对（盲审）**：派单草稿支持对同一份已登记 Word/文本材料配置 2–8 名不同成员独立取数；各成员交齐前以占位消息隔离答案与进度，字段、数值、单位、口径与引文定位完全一致才自动通过，分歧自动汇入「待我处理」由人工裁定或退回单人补证。
- **定位批注与受控局部重做**：支持在差异行或留存版上「批注此处」，通过只读「预览受影响任务」核对依赖、成员与额度后创建新批次，仅重做选定项及其依赖后继，复用未受影响前置的已交正文与决定，交付后逐项复审放行。

## 2.6.25.0 – 2.6.25.4

### 协作中心 · Matrix、独立审计与团队流程模板

- **协作中心 · Matrix**：侧栏新增跨空间任务监控中心，按空间和 6 类状态筛选，面板可见时每 2 秒自动刷新；运行满 3 分钟无新步骤标注为「长时间无进展」，等待中的分工可一键直达阻塞它的前置任务或待拍板问题。
- **独立审计与整改闭环**：派单草稿单项任务可展开配置「独立审计与拍板节点」，指定不同于负责人的独立审计成员，设置最大整改轮次（1–10）和流程派单预算（1–50）。首次交付及每次整改均按 SHA-256 留存正文版本，按结构化 JSON 审计结论（`pass` / `return` / `human`）逐条追踪未关闭问题；通过后由人工验收归档该项定稿并向后继放行。
- **团队与流程模板**：支持将已确认的团队分工草稿保存为可复用模板，自动清洗常见凭据格式与项目专属材料，并内置升级后的模板来源补查与安全保护（来源不明或脱敏冲突的旧节点自动停用并提示重填，已确认批次的历史与拍板不可误撤回）。新建空间时可一键套用并换入新材料。

## 2.6.24.0 – 2.6.24.2

### 「待我处理」收件箱、结构化拍板门禁与接入证据

- **「待我处理」收件箱**：侧栏集中展示需人工介入的事项（空间、成员、原消息号与动作），涵盖外部窗口送达核实、补交正文、待拍板决策、审计转人工与核对分歧处理。
- **结构化 `【待拍板】` 门禁**：支持 A、B、C 与接力在正式回复中按 `【待拍板】问题｜选项1｜选项2`（或 `【待拍板:后继编号】` 限定目标后继）发起拍板；严格校验格式、选项去重与跨回复冲突，自动阻塞受影响后继直至人工决策；校验失败时保留原尝试补交更正入口。
- **真实接入与模型证据**：A/B/C 成员状态按空间、成员、接入方式和配置版本分别记录并展示本机配置/缓存/支持列表来源、绑定窗口、实际回报模型及最近成功回传时间，避免误把未验证配置当成真实运行模型。

## 2.6.23.0 – 2.6.23.2

### 桌面更新检查与离线可验证更新体系

- 托盘菜单与「设置 → 关于与更新」新增当前版本与更新检查入口，默认以提醒模式检测新版本并打开官方发布页。
- 内建 Ed25519 密钥/清单离线验签、同盘原子切换、SQLite Backup API 一致性备份与启动健康检查失败自动回退机制（当前桌面包未预置生产签名根，自动安装开关默认禁用）。
- 真正退出应用时支持在途回执与模式 B 人工补交的有序收尾，防止关停打断已在进行中的外部交付。

## 2.6.22.0 – 2.6.22.3

### 协作向导升级、讨论拟稿与对话派单

- **先讨论 / 直接派发双路径**：发起多 Agent 协作向导第一步可选「先讨论」（任务描述允许留空，先在群内由唯一牵头澄清需求）或「直接派发」（支持并行与串行，带事务回执防重复派单）。
- **结构化分工草稿与依赖释放**：讨论阶段消息默认只路由给牵头，牵头根据现有成员拟定含目标、范围、验收条件、分项负责人、独立 Prompt、材料、交付物和依赖关系的草稿；人工编辑确认后定向派发，自动拒绝循环依赖并在所需前置正文到齐后自动释放后继任务。
- **协作模式与常用 Prompt 预设**：新建空间新增任务澄清、风险评估、编辑定稿、进度复盘、多方材料汇编模式（支持自定义并保存个人预设）；新增 6 组常用任务 Prompt 模板（材料缺口盘点、多稿差异对比、同角色独立复核、风险及补救措施、会议纪要拆行动项、主笔汇总定稿），支持预览、插入或替换。
- **成员同页管理与本机模型实读**：向导第三步支持直接指定牵头、改名、手填模型或移除成员；选中本机客户端时只读探测本机配置、缓存与 CLI 支持模型并标明来源。

## 2.6.20.1

- 修复模式 A 中同一条指令第一次被人类 @ 时可能静默结单的问题。人类直接点名要求回帖，模式 A 会优先处理该条指令。CLI 返回 PASS 或空白时，任务会显示为「结果待核实」。同事接力的无新增结论仍可静默。

## 2.6.20.0

- 拍板须关联本人独立发送的确认意见，人工代传可保留为依据。
- 恢复原文件的旧内容并重新登记后，当前版本和默认 Word 比较目标会指向该版本。重复请求不会回退当前版本。
- 模式 C 静默 180 秒后提示「无新步骤」，继续接受正式回帖。

## 2.6.19.0

- 新增跨空间任务总览、派单详情和托盘入口，可定位历史消息、查看模型来源、回填指令并保存模板。
- 支持 A、B、C 混合接力。需要正文的步骤在收到有效正文后推进。重启核实期间可以继续补交。
- 新增成果登记、版本快照、Word 正文段落比较、PDF 预览和与文件版本关联的人工拍板。

## 2.6.18.0

- 重排 Windows 托盘菜单，显示当前版本，新增新建空间、当前空间任务、值守与预算、设置和日志入口。

## 2.6.17.0

- 修复模式 A 被防重复接力规则拦截后执行线程退出的问题。空闲时才领取下一项任务，避免重复入队。

## 2.6.16.0 与 2.6.15.0

- 顶栏成员随窗口宽度换行，映射目录单列，狭窄窗口可通过成员菜单查看完整名单。
- 区分进行中与已完成的状态颜色，显示模式 A 模型，并提供成员级文件编辑和命令授权。

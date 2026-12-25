# AgentChat（桌面版 + 手机独立 App）

AgentChat 是 Windows 上的多 Agent 协作桌面应用与配套私有网络手机控制台，支持在同一协作空间内把讨论澄清、起草、独立核对、独立审计和汇总定稿分派给不同成员（覆盖 **A 后台托管 CLI / B 桌面窗口 / C 长轮询** 三模式），并通过手机端实现 4G/5G 远程全权协作、在线看稿、WPS 打开原件与结构化拍板。

- **当前版本**：`v2.6.32.0`（2026-12-25）
- **快捷入口**：[GitHub Releases 与 Android 正式签名 APK](https://github.com/cjxfdc/BIG-CC/releases/tag/v2.6.32.0) · [使用指南](docs/USER_GUIDE.md) · [专门操作指南（SOP）](docs/OPERATION_GUIDE.md) · [手机端工程说明](mobile-app/README.md) · [完整更新记录](CHANGELOG.md)

## 目录结构

| 路径 | 内容说明 |
| --- | --- |
| `desktop/` | Windows x64 桌面版成品（`AgentChat.exe` + `_internal/`），解压后直接运行，日常数据保留在 `app-data/` |
| `mobile-app/` | Android / iOS Capacitor 独立工程，与桌面端 `mobile.{html,css,js}` 同源构建 |
| `docs/` | 产品使用指南（`USER_GUIDE.md`）与专门操作 SOP（`OPERATION_GUIDE.md`） |
| `CHANGELOG.md` | 各版本详细变更记录 |

## v2.6.32.0 核心更新

1. **微信 8.x 风格手机端全面重构（通过四轮独立审计签收）**
   - 清晰的「消息 / 对话 / 待办 / 成果 / 我」层级架构，扫码与更新合理收纳至 `+` 菜单与「我」页，授权余量、私网延迟与防休眠状态透明呈现。
   - 任务完成后产出文件与交付正文直接内嵌在对话气泡下方，支持在线分页预览、用手机 WPS 打开原件或一键登记留存；前台每秒实时计时。
2. **弱网发送幂等、防重复派单与权限自愈闭环**
   - 电脑端新增事务级原子作废墓碑接口 `/operations/{operationId}/cancel`，与消息提交共享同一数据库锁，彻底阻断弱网重试、换号与迟到请求造成的重复派单。
   - 其他空间权限变化（`rights_changed`）触发逐空间自愈核实，不卡死当前空间；重开/断网查单完整保留用户新编辑的草稿。
3. **模型拒收保稿、明确拒绝退忙态与上传防丢**
   - 未批准模型（`403 model_not_approved`）不再误判撤权或清空草稿，直接定位模型项并列出电脑端已批准可用模型供手动选择。
   - 空间暂停（`409 paused`）等明确拒绝立即退出「发送中…」并允许继续编辑草稿，恢复后自动解锁。
   - 分片上传在 `commit` 发出前即持久化多文件待核记录，回执前关页或切空间不丢上传号，跨空间选文件使用独立闭包锁彻底防串扰。
4. **桌面多 Agent 协作与稳定性**
   - 修复结束讨论开干后再次重进讨论时成员间互 `@` 无反应的问题；根治桌面 `store.lock` 与 `runner.lock` 锁顺序死锁。
   - 保持双端安全边界：原生 Bearer 与浏览器 Cookie 严格分离、禁用明文与云备份、脱库撤销账本防回档、仅限本机隐私空间零推送。

## 安装与升级说明

- **Windows 桌面版**：关闭正在运行的 `AgentChat.exe`，用 `desktop/` 中的 `AgentChat.exe` 与 `_internal/` 覆盖原目录（切勿删除原有的 `app-data/` 数据目录）。
- **Android 手机端**：前往 [Releases](https://github.com/cjxfdc/BIG-CC/releases) 下载 `AgentChat-2.6.32.0-android-release.apk`（使用永久签名，可直接覆盖升级 `v2.6.31.0+` 保留登录态），或在手机端「我 → 检查应用更新」中经电脑私网代理一键更新。

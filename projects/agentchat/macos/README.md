# AgentChat 原生 macOS 版使用与安装说明

> **版本基线**：`v2.6.33.0`（2026-12-27）  
> **维护策略**：macOS 原生版为按需独立发布版本，仅通过手动触发构建；日常迭代以 Windows 桌面版与 Android 手机 APK 为主。

## 1. 功能说明（与 Windows v2.6.33.0 基本保持一致）

macOS 版采用原生 **Cocoa / WebKit WKWebView** 窗口与同源后端引擎打包为标准 `AgentChat.app`：

- **全套本地多 Agent 协作**：支持 A（后台 CLI 自动挂机，自动寻路 Homebrew / nvm / `~/.local/bin` 下的 `codex`、`claude`、`codebuddy`、`gemini`、`grok` 等）、B（桌面/网页独立窗口，自动写入 macOS 剪贴板 `pbcopy` 与 `open -a` 切换）、C（长轮询）三模式；支持先讨论/一键开干、`【待拍板】`、Matrix、盲审核对、成果对比与局部重做。
- **远程手机操控（与 Windows 完全一致）**：
  - 启动默认开启远程手机网关（可随时在「远程手机控制」弹窗或设置中关闭）；
  - 自动识别 macOS 版 Tailscale（兼容 App Store / Standalone `/Applications/Tailscale.app` 与 Homebrew `tailscale`），支持一键启停 `tailscale serve`、扫码配对与 4G/5G 全权远程操控；
  - 外出值守防休眠自动调用 macOS 原生 `caffeinate -i -s`（允许熄屏但阻止系统空闲休眠，关闭或退出自动释放）。
- **核心规范同步**：内置映射目录 `中间文件和成果/{中间文件,成果}` 产出隔离规则、成果文件夹直达浏览、手机聊天与成果目录解耦（`catalog=defer` + `artifactRevision`）、文件指纹 `expectedSha256` + `registrationId` 幂等锁与全端 `YYYY-MM-DD HH:mm` 完整日期时间戳。
- **macOS 原生细节**：
  - 点击「选择文件夹」调用 macOS 原生 Finder 面板；
  - 点击「在文件夹中打开」调用 Finder 定位（`open -R` / `open`）；
  - 空间凭据使用 `cryptography.Fernet` + 仅当前用户可读（`0600`）密钥文件加密存库；
  - 仅 Windows 专属特性（如 Windows 任务栏托盘右键菜单、Windows 微信输入法 `Ctrl+Win` 语音热键、Windows 便携自更新）在 macOS 上自动静默跳过或降级，不影响日常使用。

## 2. 下载与安装

前往 [GitHub Release v2.6.33.0](https://github.com/cjxfdc/BIG-CC/releases/tag/v2.6.33.0) 按芯片架构下载对应 `.dmg` 安装镜象：

- **Apple Silicon（M1 / M2 / M3 / M4 系列 Mac）**：下载 `AgentChat-2.6.33.0-macOS-arm64.dmg`
- **Intel 芯片 Mac**：下载 `AgentChat-2.6.33.0-macOS-x86_64.dmg`

安装步骤：
1. 双击 `.dmg`，将 **`AgentChat.app`** 拖入右侧 **`Applications`（应用程序）** 文件夹。
2. **首次打开（未做 Apple 开发者公证的开源构建）**：
   - 如 macOS 提示“无法验证开发者”或“已损坏”，在「终端」中执行一次以下放行命令后即可正常双击打开：
     ```bash
     xattr -cr /Applications/AgentChat.app
     ```
   - 或在「应用程序」中右键点击 `AgentChat.app` → 选择「打开」→ 在弹窗中点「打开」（macOS 15 Sequoia 如未显示按钮，前往「系统设置 → 隐私与安全性」最底部点击「仍要打开」）。

## 3. 数据存储位置与备份

为遵循 macOS 应用沙箱规范（避免写入只读 `.app` 包内），数据默认保存在当前用户目录：

- **数据库与附件**：`~/Library/Application Support/AgentChat/app-data/`（内含 `agentchat.db`、成果快照与托管日志）
- **脱库安全账本**：`~/Library/Application Support/AgentChat/mobile-guard/`

> 如需迁移或备份，退出 AgentChat 后直接备份 `~/Library/Application Support/AgentChat/app-data/` 即可。

## 4. 在 Mac 上开启远程手机控制

1. 在 Mac 上安装并登录 **Tailscale**（与手机使用同一 Tailscale 账号）。
2. 打开 `AgentChat`，左侧栏点击 **「远程手机控制」**，点击一键开启 Tailscale Serve 或在终端执行一次：
   ```bash
   /Applications/Tailscale.app/Contents/MacOS/Tailscale serve --bg http://127.0.0.1:7380
   ```
   （若用 Homebrew 安装了 CLI，直接运行 `tailscale serve --bg http://127.0.0.1:7380` 即可）
3. 用手机 AgentChat 扫码配对并授权即可实现 4G/5G 远程控制你的 Mac 电脑。

# AgentChat 手机独立 App（Capacitor 工程）

本目录为 AgentChat 手机独立 App 工程（与桌面端 `v2.6.29.1` 配套），复用 `desktop/ui/mobile.*` 响应式核心界面并通过 `www/native-bridge.js` 提供原生 Bearer 鉴权、`fetch()` SSE 流、分片上传与隔离导航配置。

## 安全与分发边界（遵循独立审计意见）
1. **隔离导航**：`capacitor.config.json` 配置 `allowNavigation: []`、`allowMixedContent: false`、`webContentsDebuggingEnabled: false`，外部预览页面与原生桥隔离。
2. **令牌管理**：原生 App 走 `Authorization: Bearer <token>` + `X-AgentChat-Native: 1` 请求头，令牌绝不进入 URL query。不同机型/系统的安全存储硬件级保护与卸载清理行为存在差异，须按真机实测验收。
3. **仅走已验收的私网入口**：首版默认通过 Tailscale Serve（配置 ACL 仅放行本人设备）接入；Cloudflare Access 公网通道按审计要求暂缓放行。

## 同步界面与构建 Android APK（需安装 Node.js、JDK 17 与 Android SDK）
```bash
cd H:\agentchat\mobile-app
npm install
npm run sync:web
npx cap add android
npx cap sync android
cd android
.\gradlew.bat assembleRelease
```
- **签名与密钥备份**：正式发布 APK 请使用独立 Release Keystore 签名，并离线备份 `.jks` 密钥库与口令；覆盖升级须保持包名 `com.cc.agentchat.mobile` 与签名证书一致。

## 构建 iOS TestFlight（需 macOS / Xcode 或 GitHub Actions `macos-latest` + Apple Developer 账号）
```bash
npm install
npm run sync:web
npx cap add ios
npx cap sync ios
npx cap open ios
```
- TestFlight 每个构建有效期 **90 天**，需按周期重新构建上传续期；若暂不开通苹果开发者账号，iPhone 可通过 Safari 访问私网地址并「添加到主屏幕」作为独立桌面图标兜底（支持 iOS 16.4+ 独立全屏与安全看稿）。

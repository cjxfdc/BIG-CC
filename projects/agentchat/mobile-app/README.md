# AgentChat 手机独立 App（Capacitor 工程）

本目录为 AgentChat 手机独立 App 工程（与桌面端 `v3.6.0.0` 配套），复用 `macos-src/ui/mobile.*` 响应式核心界面并通过 `www/native-bridge.js` 提供原生 Bearer 鉴权、`fetch()` SSE 流、分片上传、原生安全保险箱与隔离导航配置。

## 安全与分发边界（遵循独立审计意见）
1. **隔离导航**：`capacitor.config.json` 配置 `allowNavigation: []`、`allowMixedContent: false`、`webContentsDebuggingEnabled: false`，外部预览页面与原生桥隔离。
2. **令牌管理**：原生 App 走 `Authorization: Bearer <token>` + `X-AgentChat-Native: 1` 请求头，令牌绝不进入 URL query。不同机型/系统的安全存储硬件级保护与卸载清理行为存在差异，须按真机实测验收。
3. **仅走已验收的私网入口**：首版默认通过 Tailscale Serve（配置 ACL 仅放行本人设备）接入；Cloudflare Access 公网通道按审计要求暂缓放行。

## 同步界面与构建 Android APK（需安装 Node.js、JDK 17 与 Android SDK）
```bash
cd mobile-app
npm ci --ignore-scripts
npm run sync:web
npx cap add android
npx cap sync android
node scripts/prepare-android.mjs
cd android
.\gradlew.bat assembleRelease
```
本地 assembleRelease 产生未签名文件。正式发布在独立的签名作业内完成，编译作业无权访问正式密钥。下载更新前，建议将电脑和安卓都升到 2.6.35.0 或以上版本。应用内安装要求同包名、同签名、非调试且版本更高。

- **签名与密钥备份**：正式发布 APK 请使用独立 Release Keystore 签名，并离线备份 `.jks` 密钥库与口令；覆盖升级须保持包名 `com.cc.agentchat.mobile` 与签名证书一致。
- **独立测试预览包**：在干净 Android 壳下可执行 `node scripts/prepare-android.mjs --preview` 生成独立包名 `com.cc.agentchat.mobile.preview`（「AgentChat 测试」），严格禁止混入正式签名密钥且自动关闭应用内正式版更新，防止测试包覆盖正式版。

## 构建 iOS TestFlight（需 macOS / Xcode 或 GitHub Actions `macos-latest` + Apple Developer 账号）
```bash
npm ci --ignore-scripts
npm run sync:web
npx cap add ios
npx cap sync ios
npx cap open ios
```
- TestFlight 每个构建有效期 **90 天**，需按周期重新构建上传续期；若暂不开通苹果开发者账号，iPhone 可通过 Safari 访问私网地址并「添加到主屏幕」作为独立桌面图标兜底（支持 iOS 16.4+ 独立全屏与安全看稿）。

import fs from "node:fs";
import path from "node:path";

const VERSION_CODE = 2062904;
const VERSION_NAME = "2.6.29.4";

// 1. Copy native AgentChatUpdaterPlugin & MainActivity
const pkgDir = path.resolve("android/app/src/main/java/com/cc/agentchat/mobile");
fs.mkdirSync(pkgDir, { recursive: true });
fs.copyFileSync(path.resolve("android-extras/AgentChatUpdaterPlugin.java"), path.join(pkgDir, "AgentChatUpdaterPlugin.java"));
fs.copyFileSync(path.resolve("android-extras/MainActivity.java"), path.join(pkgDir, "MainActivity.java"));

// 2. Ensure FileProvider exposes cacheDir/updates/ for in-app APK installation
const fpXml = path.resolve("android/app/src/main/res/xml/file_paths.xml");
if (fs.existsSync(fpXml)) {
  let fp = fs.readFileSync(fpXml, "utf8");
  if (!fp.includes("updates_cache")) {
    fp = fp.replace("</paths>", '    <cache-path name="updates_cache" path="updates/" />\n</paths>');
    fs.writeFileSync(fpXml, fp, "utf8");
  }
}

// 3. Harden AndroidManifest.xml (HTTPS-only, allowBackup=false, CAMERA, REQUEST_INSTALL_PACKAGES)
const mf = path.resolve("android/app/src/main/AndroidManifest.xml");
let xml = fs.readFileSync(mf, "utf8");
if (!xml.includes("android.permission.CAMERA")) {
  xml = xml.replace(
    "<application",
    '<uses-permission android:name="android.permission.CAMERA" />\n    <uses-feature android:name="android.hardware.camera" android:required="false" />\n    <application'
  );
}
if (!xml.includes("android.permission.REQUEST_INSTALL_PACKAGES")) {
  xml = xml.replace(
    "<application",
    '<uses-permission android:name="android.permission.REQUEST_INSTALL_PACKAGES" />\n    <application'
  );
}
if (!xml.includes("usesCleartextTraffic")) {
  xml = xml.replace("<application", '<application android:usesCleartextTraffic="false"');
}
if (xml.includes("android:allowBackup=")) {
  xml = xml.replace(/android:allowBackup="[^"]*"/, 'android:allowBackup="false"');
} else {
  xml = xml.replace("<application", '<application android:allowBackup="false"');
}
fs.writeFileSync(mf, xml, "utf8");

// 4. Set version + optional persistent keystore signing (for seamless in-app overwrite updates)
const bg = path.resolve("android/app/build.gradle");
let gr = fs.readFileSync(bg, "utf8");
gr = gr.replace(/versionCode\s+\d+/, `versionCode ${VERSION_CODE}`);
gr = gr.replace(/versionName\s+"[^"]+"/, `versionName "${VERSION_NAME}"`);

const ksB64 = (process.env.ANDROID_KEYSTORE_BASE64 || "").trim();
if (ksB64) {
  const ksPath = path.resolve("android/app/agentchat-signing.jks");
  fs.writeFileSync(ksPath, Buffer.from(ksB64, "base64"));
  const ksPass = (process.env.ANDROID_KEYSTORE_PASS || "").replace(/"/g, '\\"');
  const keyAlias = (process.env.ANDROID_KEY_ALIAS || "agentchat").replace(/"/g, '\\"');
  const keyPass = (process.env.ANDROID_KEY_PASS || ksPass).replace(/"/g, '\\"');
  const signingBlock = [
    "signingConfigs {",
    "        persistent {",
    '            storeFile file("agentchat-signing.jks")',
    `            storePassword "${ksPass}"`,
    `            keyAlias "${keyAlias}"`,
    `            keyPassword "${keyPass}"`,
    "        }",
    "    }",
    "    buildTypes {",
    "        debug {",
    "            signingConfig signingConfigs.persistent",
    "        }",
  ].join("\n");
  gr = gr.replace(/buildTypes\s*\{/, signingBlock);
  console.log("Configured persistent Android signing keystore from GitHub Secrets.");
} else {
  console.log("ANDROID_KEYSTORE_BASE64 not set; using ephemeral debug keystore.");
}
fs.writeFileSync(bg, gr, "utf8");
console.log(`Prepared Android project v${VERSION_NAME} (${VERSION_CODE}) successfully.`);

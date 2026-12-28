import fs from "node:fs";
import path from "node:path";

const VERSION_NAME = JSON.parse(fs.readFileSync(new URL("../package.json", import.meta.url), "utf8")).version;
if (!/^[1-9]\d{0,2}(?:\.(?:0|[1-9]\d?)){3}$/.test(VERSION_NAME)) {
  throw new Error("Use four numeric version components. The last three must each be 0-99.");
}
const VERSION_CODE = VERSION_NAME.split(".").reduce((n, part)=>100*n+Number(part),0);
const preview = process.argv.includes("--preview");
if (preview && (process.env.ANDROID_KEYSTORE_BASE64 || "").trim()) {
  throw new Error("Use an isolated preview project without a persistent keystore.");
}

if (process.argv.includes("--if-present") && !fs.existsSync("android")) process.exit(0);

// AndroidKeyStore AES keys require Android 6 or newer. Preserve a higher project minimum.
const vars = path.resolve("android/variables.gradle");
const settings = fs.readFileSync(vars, "utf8");
const minSdk = /minSdkVersion\s*=\s*(\d+)/;
if (!minSdk.test(settings)) throw new Error("Cannot determine minSdkVersion");
fs.writeFileSync(vars, settings.replace(minSdk, (_, n) => "minSdkVersion = " + Math.max(23, Number(n))), "utf8");

const pkgDir = path.resolve("android/app/src/main/java/com/cc/agentchat/mobile");
fs.mkdirSync(pkgDir, { recursive: true });
for (const name of ["AgentChatPairing", "AgentChatVaultPlugin", "AgentChatUpdaterPlugin", "MainActivity"]) {
  fs.copyFileSync(path.resolve("android-extras", name + ".java"), path.join(pkgDir, name + ".java"));
}

// 2. Ensure FileProvider exposes cacheDir/updates/ and cacheDir/shared_docs/ for APK install & external WPS open
const fpXml = path.resolve("android/app/src/main/res/xml/file_paths.xml");
if (fs.existsSync(fpXml)) {
  let fp = fs.readFileSync(fpXml, "utf8");
  let changed = false;
  if (!fp.includes("updates_cache")) {
    fp = fp.replace("</paths>", '    <cache-path name="updates_cache" path="updates/" />\n</paths>');
    changed = true;
  }
  if (!fp.includes("shared_docs")) {
    fp = fp.replace("</paths>", '    <cache-path name="shared_docs" path="shared_docs/" />\n</paths>');
    changed = true;
  }
  if (changed) fs.writeFileSync(fpXml, fp, "utf8");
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
if (!/<application\b/.test(xml)) throw new Error("Missing Android application manifest");
xml = xml.replace(/<application\b[^>]*>/, tag => {
  for (const [key, value] of Object.entries({
    usesCleartextTraffic: "false",
    allowBackup: "false",
    fullBackupContent: "false",
    dataExtractionRules: "@xml/agentchat_backup_rules",
  })) {
    const attr = new RegExp('android:' + key + '\\s*=\\s*(?:"[^"]*"|\\x27[^\\x27]*\\x27)');
    const setting = 'android:' + key + '="' + value + '"';
    tag = attr.test(tag) ? tag.replace(attr, setting) : tag.replace("<application", "<application " + setting);
  }
  return tag;
});
fs.writeFileSync(mf, xml, "utf8");

// Android 12+ OEM device transfers may ignore allowBackup. Exclude all valid backup domains.
const excludes = ["root", "file", "database", "sharedpref", "external"]
  .map(domain => '    <exclude domain="' + domain + '" path="."/>').join("\n");
fs.mkdirSync(path.dirname(fpXml), { recursive: true });
fs.writeFileSync(path.join(path.dirname(fpXml), "agentchat_backup_rules.xml"), [
  '<?xml version="1.0" encoding="utf-8"?>',
  "<data-extraction-rules>",
  "  <cloud-backup>", excludes, "  </cloud-backup>",
  "  <device-transfer>", excludes, "  </device-transfer>",
  "</data-extraction-rules>", "",
].join("\n"), "utf8");

// 4. Set version + optional persistent keystore signing (for seamless in-app overwrite updates)
const bg = path.resolve("android/app/build.gradle");
let gr = fs.readFileSync(bg, "utf8");
gr = gr.replace(/versionCode\s+\d+/, `versionCode ${VERSION_CODE}`);
gr = gr.replace(/versionName\s+"[^"]+"/, `versionName "${VERSION_NAME}"`);

// Preview is a separate package. A preview project must never become a release by accident.
if (preview) {
  if (gr.includes("signingConfigs.persistent") || fs.existsSync("android/app/agentchat-signing.jks")) {
    throw new Error("Use a fresh Android shell for a test build.");
  }
  gr = gr.replace(/applicationId\s+"com\.cc\.agentchat\.mobile(?:\.preview)?"/, 'applicationId "com.cc.agentchat.mobile.preview"');
  if (!gr.includes('applicationId "com.cc.agentchat.mobile.preview"')) throw new Error("Unexpected package");
  if (!gr.includes("signingConfig signingConfigs.debug")) {
    gr = gr.replace(/release\s*\{/, "release {\n            signingConfig signingConfigs.debug");
  }
  if (!gr.includes("signingConfig signingConfigs.debug")) throw new Error("Missing preview signing config");
  const names = path.resolve("android/app/src/main/res/values/strings.xml");
  const strings = fs.readFileSync(names, "utf8")
    .replace(/(<string name="(?:app_name|title_activity_main)">)[^<]*/g, "$1AgentChat 测试")
    .replace(/(<string name="(?:package_name|custom_url_scheme)">)[^<]*/g, "$1com.cc.agentchat.mobile.preview");
  fs.writeFileSync(names, strings, "utf8");
  fs.writeFileSync(mf, xml.replace(/<uses-permission android:name="android\.permission\.REQUEST_INSTALL_PACKAGES"\s*\/>\s*/g, ""), "utf8");
} else if (gr.includes('applicationId "com.cc.agentchat.mobile.preview"')) {
  throw new Error("This Android project was prepared for --preview only.");
}

const ksB64 = (process.env.ANDROID_KEYSTORE_BASE64 || "").trim();
if (ksB64 && !gr.includes("signingConfigs {")) {
  const ksPath = path.resolve("android/app/agentchat-signing.jks");
  fs.writeFileSync(ksPath, Buffer.from(ksB64, "base64"));
  const ksPass = (process.env.ANDROID_KEYSTORE_PASS || "").replace(/"/g, '\\"');
  const keyAlias = (process.env.ANDROID_KEY_ALIAS || "agentchat").replace(/"/g, '\\"');
  const keyPass = (process.env.ANDROID_KEY_PASS || ksPass).replace(/"/g, '\\"');
  const signingConfigs = [
    "signingConfigs {",
    "        persistent {",
    '            storeFile file("agentchat-signing.jks")',
    `            storePassword "${ksPass}"`,
    `            keyAlias "${keyAlias}"`,
    `            keyPassword "${keyPass}"`,
    "        }",
    "    }",
  ].join("\n");
  if (/release\s*\{/.test(gr)) {
    gr = gr.replace(/buildTypes\s*\{/, `${signingConfigs}\n    buildTypes {\n        debug {\n            signingConfig signingConfigs.persistent\n        }`);
    gr = gr.replace(/release\s*\{/, "release {\n            signingConfig signingConfigs.persistent");
  } else {
    gr = gr.replace(/buildTypes\s*\{/, [
      signingConfigs,
      "    buildTypes {",
      "        debug {",
      "            signingConfig signingConfigs.persistent",
      "        }",
      "        release {",
      "            minifyEnabled false",
      "            signingConfig signingConfigs.persistent",
      "        }",
    ].join("\n"));
  }
  console.log("Configured persistent Android signing keystore (release + debug) from GitHub Secrets.");
} else {
  console.log("ANDROID_KEYSTORE_BASE64 not set; using ephemeral debug keystore.");
}
fs.writeFileSync(bg, gr, "utf8");
console.log(`Prepared Android project v${VERSION_NAME} (${VERSION_CODE}) successfully.`);

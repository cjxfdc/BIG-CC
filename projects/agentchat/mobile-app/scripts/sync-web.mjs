import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const uiDir = path.resolve(root, "..", "macos-src", "ui");
const wwwDir = path.join(root, "www");
const check = process.argv.includes("--check");
if (!check) fs.mkdirSync(wwwDir, { recursive: true });

function emit(name, content) {
  const target = path.join(wwwDir, name);
  if (check) {
    if (!fs.existsSync(target) || !fs.readFileSync(target).equals(content)) {
      throw new Error(name + " differs from macos-src/ui. Run npm run sync:web.");
    }
  } else {
    fs.writeFileSync(target, content);
  }
}

let html = fs.readFileSync(path.join(uiDir, "mobile.html"), "utf8");
for (const [before, after] of [
  ['href="/manifest.webmanifest"', 'href="./mobile-manifest.json"'],
  ['href="/mobile.css"', 'href="./mobile.css"'],
  ['href="/workspace-tools.css"', 'href="./workspace-tools.css"'],
  ['src="/workspace-tools.js"', 'src="./workspace-tools.js"'],
  ['<script src="/mobile.js" defer></script>',
    '<script src="./jsqr.js" defer></script>\n  <script src="./native-bridge.js"></script>\n  <script src="./mobile.js" defer></script>'],
]) {
  if (html.split(before).length !== 2) throw new Error("Unexpected mobile.html reference " + before);
  html = html.replace(before, after);
}
emit("index.html", Buffer.from(html));
for (const name of ["mobile.css", "mobile.js", "mobile-manifest.json", "workspace-tools.css", "workspace-tools.js"]) {
  emit(name, fs.readFileSync(path.join(uiDir, name)));
}
console.log((check ? "Verified " : "Synced ") + "macos-src/ui/mobile.* -> mobile-app/www/.");

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");
const uiDir = path.resolve(root, "..", "desktop", "ui");
const wwwDir = path.join(root, "www");
fs.mkdirSync(wwwDir, { recursive: true });

for (const name of ["mobile.css", "mobile.js", "mobile-manifest.json"]) {
  fs.copyFileSync(path.join(uiDir, name), path.join(wwwDir, name));
}

let html = fs.readFileSync(path.join(uiDir, "mobile.html"), "utf-8");
html = html
  .replace('href="/manifest.webmanifest"', 'href="./mobile-manifest.json"')
  .replace('href="/mobile.css"', 'href="./mobile.css"')
  .replace(
    '<script src="/mobile.js" defer></script>',
    '<script src="./jsqr.js" defer></script>\n  <script src="./native-bridge.js"></script>\n  <script src="./mobile.js" defer></script>'
  );
fs.writeFileSync(path.join(wwwDir, "index.html"), html, "utf-8");
console.log("Synced desktop/ui/mobile.* -> mobile-app/www/ successfully.");

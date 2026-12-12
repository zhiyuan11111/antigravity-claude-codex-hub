import fs from "node:fs";
import path from "node:path";
import * as esbuild from "esbuild";

const rootDir = path.resolve(import.meta.dirname);
const outHtml = path.resolve(rootDir, "..", "monitor.html");

const bundle = await esbuild.build({
  entryPoints: [path.join(rootDir, "app.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: ["es2022"],
  write: false,
});

const jsCode = bundle.outputFiles[0].text.replace(/\n\t\n/g, "\n\\t\n").replace(/<\/(body|head|html)>/gi, "<\\/$1>");
const cssCode = ["node_modules/@xterm/xterm/css/xterm.css", "terminal.css", "workspace-editor.css", "styles.css", "review.css", "forge.css", "member-actions.css", "model-center.css"]
  .map(file => fs.readFileSync(path.join(rootDir, file), "utf8")).join("\n");
const template = fs.readFileSync(path.join(rootDir, "template.html"), "utf8");
const bootSplashArt = fs.readFileSync(path.join(rootDir, "assets", "personas", "atelier-opening.webp"));

const notices = Object.keys(JSON.parse(fs.readFileSync(path.join(rootDir, "package-lock.json"), "utf8")).packages)
  .filter(p => p.startsWith("node_modules/") && !p.includes("esbuild"))
  .map(p => {
    const file = ["LICENSE","LICENSE.md","LICENSE.txt","LICENSE-MIT"].find(name=>fs.existsSync(path.join(rootDir,p,name)));
    return file ? p+"\n"+fs.readFileSync(path.join(rootDir,p,file), "utf8") : "";
  }).join("\n").replace(/[ \t]+$/gm,"").replaceAll("-->", "-- >");
const finalHtml = template
  .replace("<head>", () => "<head>\n<!-- Third-party licenses\n" + notices + "\n-->")
  .replace("__BOOT_SPLASH_ART__", () => `data:image/webp;base64,${bootSplashArt.toString("base64")}`)
  .replace("/* INJECT_CSS */", () => cssCode)
  .replace("/* INJECT_JS */", () => jsCode);

fs.writeFileSync(outHtml, finalHtml, "utf8");
console.log(`Built ${outHtml} (${Buffer.byteLength(finalHtml, "utf8")} bytes)`);

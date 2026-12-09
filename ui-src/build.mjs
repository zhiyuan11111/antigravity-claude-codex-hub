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

const jsCode = bundle.outputFiles[0].text;
const cssCode = fs.readFileSync(path.join(rootDir, "styles.css"), "utf8");
const template = fs.readFileSync(path.join(rootDir, "template.html"), "utf8");
const bootSplashArt = fs.readFileSync(path.join(rootDir, "assets", "personas", "atelier-opening.webp"));

const finalHtml = template
  .replace("__BOOT_SPLASH_ART__", () => `data:image/webp;base64,${bootSplashArt.toString("base64")}`)
  .replace("/* INJECT_CSS */", () => cssCode)
  .replace("/* INJECT_JS */", () => jsCode);

fs.writeFileSync(outHtml, finalHtml, "utf8");
console.log(`Built ${outHtml} (${Buffer.byteLength(finalHtml, "utf8")} bytes)`);

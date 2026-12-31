import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const outDir = path.resolve(__dirname, "../src/obd2_mcp/ui_assets");
const outFile = path.join(outDir, "dashboard.html");
const maxBytes = 10 * 1024 * 1024;

const result = await esbuild.build({
  entryPoints: [path.join(__dirname, "src/main.ts")],
  bundle: true,
  format: "iife",
  platform: "browser",
  target: "es2022",
  write: false,
  minify: true,
  legalComments: "none",
});

const js = result.outputFiles[0].text;
const css = fs.readFileSync(path.join(__dirname, "src/styles.css"), "utf8");
const template = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");

if (!template.includes("/*__INLINE_CSS__*/") || !template.includes("/*__INLINE_JS__*/")) {
  throw new Error("ui/index.html is missing required inline placeholders.");
}

// Use function replacers so literal '$' sequences inside minified JS are untouched.
const html = template
  .replace("/*__INLINE_CSS__*/", () => css)
  .replace("/*__INLINE_JS__*/", () => js);

const byteLength = Buffer.byteLength(html, "utf8");
if (byteLength === 0) {
  throw new Error("Generated dashboard.html is empty.");
}
if (byteLength > maxBytes) {
  throw new Error(`Generated dashboard.html exceeds 10 MiB limit (${byteLength} bytes).`);
}

fs.mkdirSync(outDir, { recursive: true });
fs.writeFileSync(outFile, html, "utf8");
const kb = (byteLength / 1024).toFixed(1);
console.log(`Built ${path.relative(path.resolve(__dirname, ".."), outFile)} (${kb} KiB)`);

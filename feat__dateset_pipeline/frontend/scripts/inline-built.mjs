/* global console -- build-time script, console is the only output */
/**
 * Inline the built bundle into dist/index.html.
 *
 * The maiya preview gateway serves each service under a path prefix it owns
 * (multi-service previews do not expose /preview/<id>), so absolute
 * "/assets/index.js" references resolve to the gateway root and 404, leaving a
 * blank iframe with no visible error. Inlining CSS and JS makes the SPA a
 * single self-contained document: one request, correct under any prefix.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const dist = path.resolve(here, "..", "dist");
const htmlPath = path.join(dist, "index.html");

let html = fs.readFileSync(htmlPath, "utf8");

// No asset requests at all once inlined: drop the tag-injection block so the
// bundle cannot be evaluated twice (React would mount twice).
html = html.replace(
  /[ \t]*\/\* @inline-strip-start[\s\S]*?@inline-strip-end \*\/\n?/,
  "",
);

const cssTag = /<link[^>]+rel="stylesheet"[^>]*href="\/(assets\/[^"]+\.css)"[^>]*>/;
const jsTag = /<script[^>]*type="module"[^>]*src="\/(assets\/[^"]+\.js)"[^>]*><\/script>/;

const cssMatch = html.match(cssTag);
if (cssMatch) {
  const css = fs.readFileSync(path.join(dist, cssMatch[1]), "utf8");
  html = html.replace(cssTag, () => `<style>${css.replace(/<\/style/gi, "<\\/style")}</style>`);
}

const jsMatch = html.match(jsTag);
if (jsMatch) {
  const js = fs.readFileSync(path.join(dist, jsMatch[1]), "utf8");
  // "</script" inside a string literal would terminate the inline block early.
  const safe = js.replace(/<\/script/gi, "<\\/script");
  html = html.replace(jsTag, () => `<script type="module">${safe}</script>`);
}

if (!cssMatch || !jsMatch) {
  console.warn("[inline-built] expected absolute asset tags missing; check dist/index.html");
}

fs.writeFileSync(htmlPath, html);
console.log(`[inline-built] dist/index.html is now self-contained (${Math.round(html.length / 1024)} KiB)`);

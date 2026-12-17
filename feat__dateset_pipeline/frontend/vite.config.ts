import { defineConfig, type Plugin } from "vitest/config";
import react from "@vitejs/plugin-react";
import type { IncomingMessage, ServerResponse } from "node:http";
import fs from "node:fs";
import path from "node:path";

// The preview platform runs `npm run dev` for the web service and caches that
// command, but this frontend only ships a built bundle: in dev, serve the
// built assets from dist so /assets/index.js is JavaScript, not the SPA
// fallback (which browsers reject with a MIME error and render a blank page).
const serveBuiltBundle: Plugin = {
  name: "serve-built-bundle",
  configureServer(server) {
    server.middlewares.use((req: IncomingMessage, res: ServerResponse, next: () => void) => {
      const url = (req.url || "").split("?")[0];
      if (url.startsWith("/assets/")) {
        const file = path.join(__dirname, "dist", url);
        if (fs.existsSync(file)) {
          res.setHeader("Content-Type", url.endsWith(".css") ? "text/css" : "text/javascript");
          fs.createReadStream(file).pipe(res);
          return;
        }
      }
      next();
    });
  },
};

// API proxy target: the maiya preview backend pane serves the API on the same
// host (port 30133); local dev-linux runs the API on 8004 and exports
// S4_API_PROXY explicitly. Absolute-IP fallback keeps local behavior unchanged.
const API_PROXY = process.env.S4_API_PROXY || "http://127.0.0.1:30133";

export default defineConfig({
  plugins: [react(), serveBuiltBundle],
  // Stable output names: the preview-gateway bootstrap in index.html references
  // assets/index.js and assets/index.css directly, so content hashes must not
  // leak into filenames (preview iframes reload per signature, caching is not
  // a concern for this internal tool).
  build: {
    rollupOptions: {
      output: {
        entryFileNames: "assets/index.js",
        chunkFileNames: "assets/[name].js",
        assetFileNames: (info) => (info.names?.[0]?.endsWith(".css") ? "assets/index.css" : "assets/[name][extname]"),
      },
    },
  },
  server: {
    port: 5174,
    proxy: { "/api": API_PROXY },
    watch: { ignored: ["**/coverage/**", "**/dist/**"] },
  },
  // The preview platform runs `npm run dev` for the web service; this project
  // only works from a built bundle, so dev serves dist via vite preview.
  preview: {
    port: 5174,
    proxy: { "/api": API_PROXY },
  },
  test: {
    maxWorkers: 1,
    environment: "jsdom",
    setupFiles: ["./src/tests/setup.ts"],
    css: true,
    coverage: {
      provider: "v8",
      include: ["src/**/*.{ts,tsx}"],
      exclude: ["src/tests/**", "src/**/*.d.ts", "src/types.ts"],
      reporter: ["text", "json-summary", "lcov"],
      thresholds: { lines: 80 },
    },
  },
});

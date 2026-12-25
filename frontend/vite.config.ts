import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { defineConfig, type Connect, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

const labSnapshot: Connect.NextHandleFunction = async (req, res, next) => {
  if (req.url !== "/lab-snapshot" && req.url !== "/lab-momentum") return next();
  res.setHeader("Cache-Control", "no-store");
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  const local = /^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$/i.test(req.headers.host ?? "");
  if (!local || req.method !== "GET" || !["same-origin", "none", undefined].includes(req.headers["sec-fetch-site"])) {
    res.writeHead(403).end("{}");
    return;
  }
  try {
    if (req.url === "/lab-momentum") {
      const file = resolve(__dirname, "../backend/data/shadow_momentum/latest.json");
      const report = JSON.parse(await readFile(file, "utf8"));
      if (report.model !== "H60-4h-v1" || !Number.isFinite(report.cursor)) throw new Error();
      delete report.pid;
      res.end(JSON.stringify(report));
      return;
    }
    const file = resolve(__dirname, "../backend/data/shadow_ema/state.json");
    const state = JSON.parse(await readFile(file, "utf8"));
    const fields = ["cursor", "start", "starts", "observed_minutes", "accounts", "signals", "equity", "filters",
      "history", "price", "decisions", "params", "controls"];
    if (!state.accounts?.original || !state.accounts?.filtered || !Number.isFinite(state.cursor)) throw new Error();
    res.end(JSON.stringify(Object.fromEntries(fields.map((key) => [key, state[key]]))));
  } catch {
    res.writeHead(503).end("{}");
  }
};

const labPlugin: Plugin = {
  name: "local-shadow-snapshot",
  configureServer(server) { server.middlewares.use(labSnapshot); },
  configurePreviewServer(server) { server.middlewares.use(labSnapshot); },
};

export default defineConfig({
  plugins: [react(), labPlugin],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/health": "http://127.0.0.1:8000",
      "/gold-api": {
        target: "http://127.0.0.1:8001",
        rewrite: (path) => path.replace(/^\/gold-api/, ""),
      },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: 5173,
  },
});

import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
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

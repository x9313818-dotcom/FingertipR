import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    // 仅用于「脱离 Electron 单独调 UI」：先把 sidecar 起在 8030 再 npm run dev。
    // 正常开发走 desktop/ 的 npm run dev（Electron 直接加载 sidecar，不经此代理）。
    proxy: { "/api": "http://127.0.0.1:8030" },
  },
});

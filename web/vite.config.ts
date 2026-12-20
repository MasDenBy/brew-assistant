import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Development proxy: the browser origin is the Vite server (e.g.
// http://localhost:5173) and /api is forwarded to the Go server with the Host
// header preserved, so the server's same-origin check accepts it.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8080",
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "../server/internal/webui/dist",
    emptyOutDir: false,
  },
});

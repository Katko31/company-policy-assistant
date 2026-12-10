import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The API runs separately (`make dev`, port 8000). In development Vite proxies
// the API paths to it, so the browser sees one origin and the backend needs no
// CORS configuration. In the image, FastAPI serves the built files itself:
// again one origin.
const API_TARGET = process.env.API_TARGET ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": API_TARGET,
      "/health": API_TARGET,
    },
  },
  // `vite preview` would inherit the proxy above and send any API call the UI
  // tests forgot to mock to a real API on :8000. Without a proxy such a call
  // reaches no backend, and the test fixture fails the test for it.
  preview: {
    proxy: {},
  },
  build: {
    outDir: "dist",
    // Source maps would publish the original source next to the bundle.
    sourcemap: false,
  },
});

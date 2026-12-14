import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 网关地址：默认走同源代理 /api -> 127.0.0.1:8766
const API_TARGET = process.env.FLOWMORY_GATEWAY_TARGET ?? 'http://127.0.0.1:8766';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: API_TARGET,
        changeOrigin: true,
      },
    },
  },
});

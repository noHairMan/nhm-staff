import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 前后端分离：dev 时把 /api 代理到 FastAPI，生产由静态服务器/网关转发
export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.NHM_API ?? 'http://127.0.0.1:8765',
        changeOrigin: true,
      },
    },
  },
})

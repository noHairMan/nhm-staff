import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'

// 前后端分离：dev 时把 /api 代理到 FastAPI，生产由静态服务器/网关转发。
// 配置只认 LOVELESS_* 前缀（应用唯一的环境变量命名空间）。loadEnv 指到仓库根，
// 这样 .env 里改 LOVELESS_PORT / LOVELESS_FRONTEND_PORT 不会再静默失效。
const REPO_ROOT = fileURLToPath(new URL('../..', import.meta.url))

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, REPO_ROOT, '')
  const apiPort = env.LOVELESS_PORT ?? '8765'
  const target = env.LOVELESS_API_ORIGIN ?? `http://127.0.0.1:${apiPort}`
  return {
    plugins: [vue()],
    // 只把后端地址交给浏览器：vite 默认只注入 VITE_*，LOVELESS_API_ORIGIN 到不了前端，
    // 所以在这里显式 bridge 一个常量。其余 LOVELESS_* / ANTHROPIC_* 一律不进 bundle。
    define: { __API_ORIGIN__: JSON.stringify(env.LOVELESS_API_ORIGIN ?? '') },
    server: {
      port: Number(env.LOVELESS_FRONTEND_PORT ?? 5173),
      proxy: {
        '/api': {
          target,
          changeOrigin: true,
        },
      },
    },
  }
})

/// <reference types="vite/client" />

// 后端地址：由 vite.config.ts 从 .env 的 LOVELESS_API_ORIGIN 注入（define）。
// 留空 = 走相对路径 /api，dev 由 vite 代理。前端只认这一个应用命名空间。
declare const __API_ORIGIN__: string

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<{}, {}, any>
  export default component
}

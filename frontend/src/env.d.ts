// 文件路径: frontend/src/env.d.ts
// 用途: 环境变量与 .vue 单文件组件的类型声明（供 tsc / vue-tsc / IDE 使用）。
//
// 说明
// ------------------------------------------------------------------
// 【为什么还需要 declare module '*.vue'】
//   vue-tsc 能直接理解 .vue 文件，但普通 tsc（以及部分编辑器的 TS 服务）
//   不认识，会把 `import App from './App.vue'` 报成「找不到模块」。
//   加上这个 shim 后两边都安。它是官方脚手架的标准内容。

/// <reference types="vite/client" />

// ---- .vue 单文件组件 ----
declare module '*.vue' {
  import type { DefineComponent } from 'vue'

  // 组件实例类型不好精确表达，这里用宽松定义即可（模板内部有完整类型检查）
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}

// ---- 静态资源 ----
declare module '*.svg' {
  const src: string
  export default src
}
declare module '*.png' {
  const src: string
  export default src
}
declare module '*.jpg' {
  const src: string
  export default src
}
declare module '*.webp' {
  const src: string
  export default src
}

// ---- 环境变量 ----
// 与前端 .env.example 一一对应。
// ⚠️ 只有 VITE_ 前缀的变量会被 Vite 注入到客户端；因此这里**不得**声明
//    任何后端密钥类变量（JWT_SECRET / DATABASE_URL 等一律不进前端）。
interface ImportMetaEnv {
  /** 后端 REST 基础地址。开发默认 '/api'（走 Vite 代理），生产为同域或完整域名 */
  readonly VITE_API_BASE_URL?: string
  /** 后端 WebSocket 基础地址。开发默认由当前页面推导（走 Vite 代理） */
  readonly VITE_WS_BASE_URL?: string
  /** 页面标题 */
  readonly VITE_APP_TITLE?: string
  /** 匿名存档加密的盐（前端本地加密，非强密码学防护） */
  readonly VITE_ANON_SALT?: string
  /** 开发代理目标（仅 vite.config.ts 使用，浏览器端拿不到） */
  readonly VITE_PROXY_TARGET?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}

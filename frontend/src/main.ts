/**
 * 文件路径: frontend/src/main.ts
 * 用途: 应用入口 —— 装配 Pinia / Router / Element Plus、注入全局提示、挂载根组件。
 *
 * 装配顺序（很重要，顺序错了会有难查的初始化问题）
 * ------------------------------------------------------------------
 *   1) 样式（CSS）
 *   2) Pinia    —— 必须早于 Router：路由守卫里会用 useUserStore()
 *   3) Element Plus 的暗色主题变量（在挂载前引入，避免首帧闪亮色）
 *   4) 全局提示注入 —— 把 ElMessage 接到 request.ts 的通知钩子上
 *   5) Router
 *   6) mount
 *
 * 【Element Plus 按需引入说明】
 *   模板里的组件（<el-button> 等）由 vite.config.ts 的 unplugin-vue-components
 *   自动注册并按需引样式；script 里显式 import 的 JS API（ElMessage 等）由
 *   unplugin-element-plus 补样式。因此这里**不需要** `app.use(ElementPlus)`，
 *   也就不会把整套组件库打进产物。
 *   ⚠️ 唯一必须手动引入的是**暗色主题变量文件**（dark/css-vars.css）：
 *      它是全局 CSS 变量，不属于某个组件，插件无法按需发现。
 *
 * 【为什么提示钩子在这里注入】
 *   utils/request.ts 属于基础设施层，不应依赖 element-plus（UI 层）。
 *   它只提供 setErrorNotifier()，由入口决定「提示长什么样、出现在哪里」。
 */

import { createPinia } from 'pinia'
import { ElMessage } from 'element-plus'
import { createApp } from 'vue'

// ---- Element Plus 暗色主题变量（必须在 element-plus 组件样式之前/同时生效）----
import 'element-plus/theme-chalk/dark/css-vars.css'

// ---- 本项目样式：Tailwind 入口 → 主题变量与基础样式 ----
// ⚠️ 顺序不能反：先 Tailwind（含 preflight），再 global。
//    详见 assets/styles/tailwind.css 的说明。
import '@/assets/styles/tailwind.css'
import '@/assets/styles/global.css'

import App from '@/App.vue'
import router from '@/router'
import { setErrorNotifier, setSessionExpiredHandler } from '@/utils/request'
import type { ApiError } from '@/utils/request'

// ===========================================================================
// Pinia
// ===========================================================================
const pinia = createPinia()

// ===========================================================================
// 全局错误提示：接上 ElMessage
// ===========================================================================
/**
 * request.ts 的所有错误提示都会走这里。
 *
 * 分级策略（与 request.ts 里的判定保持一致）：
 *   · warning —— 服务暂不可用 / 网络抖动 / 登录过期：不是玩家的错，语气要温和
 *   · error   —— 业务拒绝（余额不足、杠杆超限）与服务端故障：需要玩家注意
 *   · success —— 成功类操作由调用方自己发（这里不需要）
 *   · info    —— 中性信息
 *
 * 去重：同一条文案 2 秒内只弹一次。
 *   交易页常出现「一次点击触发多个并发请求同时失败」的情况（如余额+持仓一起 503），
 *   不去重会叠出好几条一模一样的提示，像是卡住了。
 */
let lastNotice = { text: '', at: 0 }
const NOTICE_DEDUPE_MS = 2_000

setErrorNotifier((message, type, error: ApiError) => {
  const now = Date.now()
  if (message === lastNotice.text && now - lastNotice.at < NOTICE_DEDUPE_MS) {
    return
  }
  lastNotice = { text: message, at: now }

  ElMessage({
    message,
    // 服务不可用类错误从 error 降级为 warning：它属于「稍后再试」而非「你错了」
    type: error?.isUnavailable && type === 'error' ? 'warning' : type,
    duration: type === 'error' ? 4_000 : 3_000,
    showClose: true,
    grouping: true,
  })
})

// ===========================================================================
// 会话失效：统一提示（跳转交给路由守卫，见 App.vue 的说明）
// ===========================================================================
setSessionExpiredHandler((reason) => {
  // ElMessage 而不是 alert：alert 会阻塞渲染，在行情页面里会明显卡一下
  ElMessage({ message: reason || '登录已过期，请重新登录', type: 'warning', duration: 4_000 })
})

// ===========================================================================
// 挂载
// ===========================================================================
const app = createApp(App)

app.use(pinia)
app.use(router)

// 全局未捕获错误：至少记录下来，避免「点了没反应且控制台空白」
app.config.errorHandler = (error, _instance, info) => {
  // eslint-disable-next-line no-console
  console.error('[vue] 未捕获的组件错误：', info, error)
}

/**
 * ★ 挂载前先等一次路由就绪。
 *
 * 为什么：首屏是 '/'，守卫里会 await userStore.restore()（可能发起 /auth/me 请求）。
 * 若不等它就 mount，会先渲染出一个「未登录」的顶栏，等 restore 完成后数据才跳回来，
 * 视觉上就是「余额闪一下从 — 变成数字」。
 * router.isReady() 会在首次导航（含守卫）完成后 resolve。
 */
router.isReady().then(() => {
  app.mount('#app')
})

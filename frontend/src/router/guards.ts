/**
 * 文件路径: frontend/src/router/guards.ts
 * 用途: 全局路由守卫 —— 登录态校验、标题设置、加载进度。
 *
 * 设计说明
 * ------------------------------------------------------------------
 * 【为什么守卫里必须先 await restore()】
 *   登录令牌在 localStorage 里，刷新页面后 pinia 是全新的（内存态为空）。
 *   若守卫只看 `userStore.isLoggedIn`，刷新页面会被判定为「未登录」→
 *   直接跳登录页。玩家会觉得「一刷新就掉登录」，而这只是启动时序问题。
 *   因此：
 *     · 首次导航时先 await userStore.restore()（它会用 /auth/me 校准）
 *     · restore() 内部保证无论成功失败都会置 restored = true，不会卡住导航
 *
 * 【为什么可以不写成动态 import】
 *   之前担心「模块顶层 import 会让 pinia 未安装时报错」。实际上：
 *     · `import { useUserStore }` 只是引入模块，**不会**创建 store；
 *     · 真正创建发生在守卫回调里的 useUserStore()，而回调一定在
 *       main.ts 的 app.use(pinia) 之后才执行。
 *   因此静态导入是安全的，还能避免 Vite 输出
 *   「is dynamically imported by ... but also statically imported by ...」这类噪声警告
 *   （警告多了会淹没真正的问题）。
 *
 * 【为什么不做「已登录还去登录页就跳回首页」】
 *   那会让「我想换个账号登录」变得很别扭（必须先登出）。本系统在教室里多人共用设备，
 *   允许直接访问 /login 更实用；登录成功后由页面自己跳转。
 *   但这带来一个小问题：已登录状态下点登录页，表单是空的，玩家可能重复登录。
 *   因此改为「**提示 + 提供跳转**」而不是强制重定向 —— 见下面第 1.5 步。
 */

import type { Router } from 'vue-router'

import { useUserStore } from '@/stores/user'

/** 公开页面（不需要登录）：已登录访问这些页面时给出「可直接进入游戏」的提示 */
const PUBLIC_ONLY_ROUTES = new Set(['login', 'register'])

/**
 * 安装全局守卫。
 *
 * @param router 路由实例
 */
export function setupGuards(router: Router): void {
  router.beforeEach(async (to) => {
    // 在回调**内部**创建 store（此时 pinia 一定已安装），而不是模块顶层
    const userStore = useUserStore()

    // ---- 1. 启动恢复：保证 isLoggedIn 反映真实状态 ----
    if (!userStore.restored) {
      await userStore.restore()
    }

    // ---- 1.5 已登录时访问登录/注册页 ----
    // 不强制跳走（见文件头说明），但如果带了一个 redirect 且用户已登录，
    // 那就是「被拦下来的用户登录后又回到登录页」这类回环的典型症状，
    // 直接送去目标页，避免玩家困在登录页。
    if (
      userStore.isLoggedIn &&
      typeof to.name === 'string' &&
      PUBLIC_ONLY_ROUTES.has(to.name) &&
      typeof to.query.redirect === 'string' &&
      to.query.redirect
    ) {
      return to.query.redirect
    }

    // ---- 2. 登录校验 ----
    if (to.meta.requiresAuth && !userStore.isLoggedIn) {
      // 登录页已在本步落地并注册（routes.ts），因此直接跳。
      // 仍保留 hasRoute 判断：万一以后有人重命名/移除该路由，
      // 也不会因为「No match for {name: 'login'}」而让**整次导航失败**（页面空白），
      // 而是优雅退回首页。这类「路由名写错导致整站白屏」的代价太大，值得多一层判断。
      if (router.hasRoute('login')) {
        // 记录来源，登录后可跳回（仅为了体验，不涉及安全）
        return {
          name: 'login',
          query: { redirect: to.fullPath },
        }
      }
      // 登录页尚未就绪：回首页并带上提示标记
      // （首页不要求登录，因此不会形成重定向死循环）
      return { name: 'home', query: { needLogin: '1' } }
    }

    // ---- 3. 角色校验（导演控制台 / 超级导演后台）----
    const allowed = to.meta.roles
    if (allowed && allowed.length > 0) {
      const role = userStore.role
      if (!allowed.includes(role)) {
        // 不用 403 页面：直接回首页并带上提示，路径上更简单
        return { name: 'home', query: { denied: '1' } }
      }
    }

    return true
  })

  // ---- 导航后：设置页面标题 ----
  router.afterEach((to) => {
    const base = import.meta.env.VITE_APP_TITLE || '均分期货模拟交易系统'
    // 拍摄时需要从标题就能看出是哪个页面，因此「页面名 · 系统名」
    document.title = to.meta.title ? `${to.meta.title} · ${base}` : base
  })

  // ---- 导航出错：打印出来，避免静默失败 ----
  router.onError((error) => {
    // eslint-disable-next-line no-console
    console.error('[router] 导航失败：', error)
  })
}

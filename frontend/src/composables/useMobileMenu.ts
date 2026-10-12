/**
 * 文件路径: frontend/src/composables/useMobileMenu.ts
 * 用途: **手机端 ☰ 菜单的开关状态**（模块级单例）。
 *
 * ★★ 为什么需要它（不放进页面的 ref）
 *   ☰ 按钮在**顶栏**（AppHeader），而菜单面板挂在**根组件**（App.vue）——
 *   两者是兄弟分支，没有父子关系可以传参。
 *   若把状态放进某一个组件，另一个就够不着（要么用事件层层转发，
 *   要么用 provide/inject，但 inject 必须由共同祖先提供 —— 根组件可以做，
 *   可 AppHeader 是根组件的**孙子**，布局切换时还会重建）。
 *
 *   模块级 ref 最简单、也最稳：两个组件直接读同一个值。
 *   这与 `useMobileLayout` 的 `isMobile` 是同一个模式（本项目已在用）。
 *
 * ★★ 为什么不用 pinia store
 *   它不是业务状态（不参与任何数据流），也不需要在 devtools 里观察；
 *   而且 pinia 必须在 `app.use(pinia)` 之后才能用 —— 顶栏在极早期就会渲染，
 *   多一个隐式的“调用时机”约束没有收益。
 *
 * ⚠️ 切换路由时应当自动关闭（见 `closeMenu` 的调用方）：否则点完菜单项跳转后，
 *    抽屉还盖在新页面上 —— 玩家会以为“点了没用”。
 */

import { ref } from 'vue'

/** 菜单是否打开（模块级单例，见文件头说明） */
export const mobileMenuOpen = ref(false)

/** 打开菜单 */
export function openMenu(): void {
  mobileMenuOpen.value = true
}

/** 关闭菜单 */
export function closeMenu(): void {
  mobileMenuOpen.value = false
}

/** 切换（☰ 按钮点击用；再次点击可收起） */
export function toggleMenu(): void {
  mobileMenuOpen.value = !mobileMenuOpen.value
}

/**
 * 组合式入口（与项目其它 composable 保持一致的调用风格）。
 *
 * ★ 返回的是同一份 ref 与同一组函数（不是副本）——
 *   所以无论在哪个组件里调用，操作的都是同一个状态。
 */
export function useMobileMenu() {
  return {
    mobileMenuOpen,
    openMenu,
    closeMenu,
    toggleMenu,
  }
}

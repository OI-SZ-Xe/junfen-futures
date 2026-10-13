/**
 * 文件路径: frontend/src/utils/motion.ts
 * 用途: 「减少动态效果」（`prefers-reduced-motion`）的**单一真源** + 组件可诊断。
 *
 * ★★ 为什么需要它（2026-10-13，回应彩排 P2 #3「强平弹窗没有震动」）
 *
 *   彩排报告的原话是「弹窗内所有元素 `animationName` 均为 `none`」，
 *   据此看起来像“震动功能没做”。但实际代码里震动一直在：
 *
 *     .liq-shaking { animation: liq-shake 0.45s … 2 }   ← 挂在弹窗**根元素**
 *     @media (prefers-reduced-motion: reduce) { .liq-shaking { animation: none } }
 *
 *   两个可能的原因，**表现完全一样**（都看不到抖动）：
 *     1) 浏览器处于「减少动态效果」→ 无障碍规则主动关掉了它（**这是正确行为**）；
 *     2) 采样的是弹窗**内部**元素，而抖动挂在**根元素**上（`.liq-root`）。
 *   ⚠️ 无头浏览器/自动化环境经常报告 `reduce`（动画会干扰截图与稳定性），
 *      所以 (1) 在彩排场景里概率不低。
 *
 *   本模块把这件事变成**可读的事实**：组件的根元素会带 `data-motion="reduced|full"`，
 *   现场一眼就能分清“坏了”还是“被无障碍关掉了”。
 *
 * ★ 为什么做成函数而不是常量：
 *   用户可以在页面打开期间改系统设置（`matchMedia` 会发 change 事件）。
 *   但**不要**为它建立全局监听器：本项目只有两个组件需要它，
 *   各自在渲染时求值即可，避免为了一个布尔值常驻一个全局监听。
 *   （代价：改系统设置后需要重新挂载/重新渲染，这对本用途完全够用。）
 */

/** 媒体查询串（与 CSS 里的 `@media (prefers-reduced-motion: reduce)` 必须一致） */
export const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)'

/**
 * 当前是否要求「减少动态效果」。
 *
 * :return: true = 用户/环境要求减少动态（此时 CSS 会关掉震动与缩放动画）；
 *          false = 正常播放动画。
 *
 * ★ 判据只认**这个媒体查询**（不自己造开关）：
 *   因为 CSS 那边用的就是它 —— 如果 JS 用别的条件（例如自己存一个偏好），
 *   就会出现「JS 以为在抖、CSS 其实没抖」（同一事实两套口径，docs/09 S8）。
 */
export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    // 没有 matchMedia（SSR / 极老环境）→ 按“不减少”处理：
    // 动画由 CSS 决定，JS 只是汇报事实，不该反过来影响表现。
    return false
  }
  try {
    return window.matchMedia(REDUCED_MOTION_QUERY).matches === true
  } catch {
    return false
  }
}

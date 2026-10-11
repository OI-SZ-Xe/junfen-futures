/**
 * 文件路径: frontend/src/components/Mobile/index.ts
 * 用途: 手机端专用组件的统一出口（与其它 components 子目录保持一致的写法）。
 *
 * ★★ 目录约定（本轮「手机端特化」大改造建立）
 *   · 手机端专用组件一律放在 `components/Mobile/` 下，命名 `MobileXxx.vue`；
 *   · PC 端既有组件**保留不动**（`components/OrderPanel/`、`components/Position/` 等）；
 *   · 页面用 `v-if="isMobile"` 切换两套（**不用 CSS 隐藏**）——
 *     否则会挂载两份 K 线实例、两份表单、两条 WS 连接。
 *
 * ⚠️ 只导出**组件**，不导出 utils/stores：
 *   那些在各自目录里（`utils/haptics`、`utils/orderMath`、`utils/prefs`），
 *   放到这里会让人以为它们是“手机专用”（其实 PC 也能用）。
 */

export { default as MobileOrderPanel } from './MobileOrderPanel.vue'
export { default as MobilePositionCard } from './MobilePositionCard.vue'
export { default as MobilePositionList } from './MobilePositionList.vue'

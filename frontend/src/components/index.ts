/**
 * 文件路径: frontend/src/components/index.ts
 * 用途: 组件统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   · vite.config.ts 里配了 `Components({ dirs: ['src/components'] })`，
 *     因此模板中可以直接写 <AppHeader /> 而无需 import —— 这也是
 *     components.d.ts 会自动生成的原因。
 *   · 那为什么还要这个 barrel？
 *       1) TS/JS 里需要**以类型方式**引用组件时（如 defineProps<{ item: PositionItem }>()），
 *          模板自动导入帮不上忙，必须能 import 到；
 *       2) 明确列出「已实现」的组件，等价于一份进度清单。
 *
 *   ⚠️ 只导出**已实现**的组件。脚手架里 Dividend /
 *      News（仅 index.ts 为空）等目录下仍有空文件 ——
 *      现在导出它们，编译能过但运行时会渲染空白并告警
 *      「Component is missing template or render function」。
 *      等对应模块落地后再在这里补一行。
 *
 *   ⚠️ 仍未实现的：common/ConfirmDialog.vue、common/Loading.vue（使用方尚未落地）。
 */

// ---- 通用 ----
export { default as AppHeader } from './common/AppHeader.vue'
export { default as AppFooter } from './common/AppFooter.vue'
export { default as DisclaimerBar } from './common/DisclaimerBar.vue'
export { default as ThemeToggle } from './common/ThemeToggle.vue'

// ---- 新闻 ----
export { default as NewsTicker } from './News/NewsTicker.vue'

// ---- K 线 ----
export { default as KLineChart } from './KLine/KLineChart.vue'
export type { KLinePeriodKey, KlineBar } from './KLine'

// ---- 下单面板 ----
export { default as OrderPanel } from './OrderPanel/OrderPanel.vue'
export { default as LeverageSlider } from './OrderPanel/LeverageSlider.vue'
export { default as OrderTypeTabs } from './OrderPanel/OrderTypeTabs.vue'

// ---- 持仓 ----
export { default as PositionList } from './Position/PositionList.vue'
export { default as PositionItem } from './Position/PositionItem.vue'

// ---- 强平 / 上天台（全屏画面，均在 App.vue 里全局挂载）----
export { default as LiquidationModal } from './Liquidation/LiquidationModal.vue'
export { default as RooftopScreen } from './Rooftop/RooftopScreen.vue'

// ---- 资金曲线（ECharts）----
export { default as AssetCurve } from './AssetChart/AssetCurve.vue'

// ---- 贷款 ----
export { default as LoanPanel } from './Loan/LoanPanel.vue'
export { default as LoanForm } from './Loan/LoanForm.vue'
export { default as LoanModal } from './Loan/LoanModal.vue'

// ---- 成就（列表 + 解锁 toast）----
export { default as AchievementList } from './Achievement/AchievementList.vue'
export { default as AchievementToast } from './Achievement/AchievementToast.vue'

// ---- 排行榜 ----
export { default as Leaderboard } from './Leaderboard/Leaderboard.vue'

// ---- 结算单 ----
export { default as SettlementList } from './Settlement/SettlementList.vue'

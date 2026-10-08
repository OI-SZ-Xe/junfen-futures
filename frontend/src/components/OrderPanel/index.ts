/**
 * 文件路径: frontend/src/components/OrderPanel/index.ts
 * 用途: 下单面板的统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   默认导出主组件，便于 `import OrderPanel from '@/components/OrderPanel'`。
 *   同时把两个子组件与常用类型转出：
 *     · 子组件转出是给「只想用杠杆滑条」的场景（如频道设置页）
 *     · 类型转出让调用方不必记「OrderType 在 types/model 还是 types/api」
 */

export { default as OrderPanel } from './OrderPanel.vue'
export { default } from './OrderPanel.vue'

export { default as LeverageSlider } from './LeverageSlider.vue'
export { default as OrderTypeTabs } from './OrderTypeTabs.vue'

// 常用类型
export type { OrderSide, OrderType, OrderResult } from '@/types/model'
export type { OrderCreateRequest, TradeRules, LeverageTier } from '@/types/api'

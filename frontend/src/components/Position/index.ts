/**
 * 文件路径: frontend/src/components/Position/index.ts
 * 用途: 持仓组件的统一出口。
 */

export { default as PositionList } from './PositionList.vue'
export { default as PositionItem } from './PositionItem.vue'
export { default } from './PositionList.vue'

// 常用类型与工具（调用方不必记它们在哪一层）
export type { Position } from '@/types/model'
export {
  assessMarginRatio,
  estimateAccountLiquidationPrice,
  liquidationDistance,
  riskColor,
  riskTextClass,
  type MarginRatioInfo,
  type RiskLevel,
} from '@/utils/risk'

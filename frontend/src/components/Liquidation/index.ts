/**
 * 文件路径: frontend/src/components/Liquidation/index.ts
 * 用途: 强平相关组件的统一出口。
 */

export { default as LiquidationModal } from './LiquidationModal.vue'
export { default } from './LiquidationModal.vue'

export type {
  WsLiquidationData,
  WsLiquidationClosedItem,
  WsLiquidationAction,
} from '@/types/ws'

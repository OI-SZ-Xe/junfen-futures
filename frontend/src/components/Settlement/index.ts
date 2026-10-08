/**
 * 文件路径: frontend/src/components/Settlement/index.ts
 * 用途: 结算单组件的统一出口。
 */

export { default as SettlementList } from './SettlementList.vue'
export { default } from './SettlementList.vue'

export type { Settlement, SettlementList as SettlementListPayload } from '@/types/model'
export { getSettlements } from '@/api/position'

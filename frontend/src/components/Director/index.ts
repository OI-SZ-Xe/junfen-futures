/**
 * 文件路径: frontend/src/components/Director/index.ts
 * 用途: 导演控制台组件的统一出口。
 */

export { default as StatusControl } from './StatusControl.vue'
export { default as PriceControl } from './PriceControl.vue'
export { default as EventTrigger } from './EventTrigger.vue'
export { default as PlayerTable } from './PlayerTable.vue'
export { default as OperationPanel } from './OperationPanel.vue'
export { default as DirectorLogs } from './DirectorLogs.vue'

// ⚠️ 类型 `DirectorLogs` 与组件 `DirectorLogs` **同名**。
//    直接在同一个 barrel 里同时导出会报 TS2300（Duplicate identifier）——
//    因为它们进的是同一个模块作用域。
//    因此把**类型**改名为 `DirectorLogsPayload`（组件才是那个名字的「正主」，
//    与 Leaderboard / Achievement 的命名习惯一致：响应体带 Payload 后缀）。

export { default as SensitiveActionDialog } from './SensitiveActionDialog.vue'
export type { SensitiveMode } from './SensitiveActionDialog.vue'

// 类型再导出（调用方不必回到 api 目录找）
export type {
  DirectorActionOut,
  DirectorBalanceResult,
  DirectorChannelState,
  DirectorEventResult,
  DirectorEventType,
  DirectorKickResult,
  DirectorLiquidateResult,
  DirectorLogEntry,
  DirectorLogs as DirectorLogsPayload,
  DirectorPriceResult,
  DirectorPrices,
  DirectorStatusAction,
  DirectorSymbolPrice,
} from '@/api/director'

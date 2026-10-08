/**
 * 文件路径: frontend/src/components/Dividend/index.ts
 * 用途: 分红相关组件的统一出口。
 */

export { default as DividendPanel } from './DividendPanel.vue'

// 类型再导出（调用方不必回到 api 目录找）
export type {
  DividendMine,
  DividendRecord,
  DividendRule,
  DividendSchedule,
  DividendStatus,
} from '@/api/dividend'

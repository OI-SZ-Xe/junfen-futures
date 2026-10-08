/**
 * 文件路径: frontend/src/components/Loan/index.ts
 * 用途: 贷款组件的统一出口。
 */

export { default as LoanPanel } from './LoanPanel.vue'
export { default } from './LoanPanel.vue'

export type { Loan, LoanStatusResponse, LoanRepayResult } from '@/types/model'
export type {
  LoanBorrowResult,
  LoanRepayOut,
  LoanUnlockedAchievement,
} from '@/api/loan'
export { describeLoanError } from '@/api/loan'

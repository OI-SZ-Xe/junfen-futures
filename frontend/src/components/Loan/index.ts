/**
 * 文件路径: frontend/src/components/Loan/index.ts
 * 用途: 贷款组件的统一出口。
 *
 * 三个组件的分工（本轮拆出，避免“一个文件既做表单又做外壳”）：
 *   LoanForm  —— 表单**主体**（概览/借款/还款/明细/规则），不含遮罩与标题栏；
 *                被 LoanModal（桌面）与 AppDrawer（手机）共用。
 *   LoanModal —— 弹窗外壳（Teleport + 遮罩 + 卡片/底部抽屉形态）。
 *   LoanPanel —— 侧边栏的**概览卡**（默认导出）：大号数字 + 一个按钮打开弹窗。
 *
 * ⚠️ 默认导出仍然是 LoanPanel —— AppSidebar 用 `import LoanPanel from '...'` 引它，
 *    改默认导出会静默换掉整个组件的语义（编辑期不一定报错）。
 */

export { default as LoanPanel } from './LoanPanel.vue'
export { default } from './LoanPanel.vue'
export { default as LoanForm } from './LoanForm.vue'
export { default as LoanModal } from './LoanModal.vue'

export type { Loan, LoanStatusResponse, LoanRepayResult } from '@/types/model'
export type {
  LoanBorrowResult,
  LoanRepayOut,
  LoanUnlockedAchievement,
} from '@/api/loan'
export { describeLoanError } from '@/api/loan'

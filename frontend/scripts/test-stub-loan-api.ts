/**
 * 文件路径: frontend/scripts/test-stub-loan-api.ts
 * 用途: 测试替身 —— 把 `@/api/loan` 换成**可断言**的记录器。
 *
 * ★★ 为什么这是本轮测试的关键件
 *   用户报告的现象是「点了借款**没有请求**」。
 *   要判定到底是"前端拦住了"还是"发了但没提示"，唯一可靠的办法是：
 *   在**真实组件**里点一下按钮，然后数一数 `borrow` 到底被调了几次、参数是多少。
 *   这正是本替身记录的东西。
 *
 * ★ 还能模拟后端行为
 *   `setBorrowBehavior` 可以：
 *     · 'ok'         —— 成功（返回一个合理的贷款对象）
 *     · 'error:XXX'  —— 抛出一个带错误码的 ApiError（例如 LOAN_LIMIT_EXCEEDED）
 *     · 'network'    —— 抛一个非 ApiError（模拟网络异常）
 *   用来验证「后端拒绝时前端必须显示错误」。
 *
 * ⚠️ 这是测试替身，不是产品代码。
 */

import { ApiError, ERROR_CODES, type ErrorCodeValue } from '@/utils/request'
import type { LoanStatusResponse } from '@/types/model'

/** 一次借款调用记录 */
export interface RecordedBorrow {
  amount: number
}

/** 一次还款调用记录 */
export interface RecordedRepay {
  amount: number
}

export const borrowCalls: RecordedBorrow[] = []
export const repayCalls: RecordedRepay[] = []
export const statusCalls: number[] = []

/** 借款行为：ok / 抛错 */
export let borrowBehavior: { kind: 'ok' } | { kind: 'rethrow'; error: unknown } = { kind: 'ok' }

export function setBorrowBehavior(
  behavior: { kind: 'ok' } | { kind: 'rethrow'; error: unknown },
): void {
  borrowBehavior = behavior
}

/** 便捷：让借款抛出某个错误码（模拟后端 400/4xx） */
export function setBorrowErrorCode(code: ErrorCodeValue, message = '后端拒绝', status = 400): void {
  borrowBehavior = {
    kind: 'rethrow',
    error: new ApiError({ code, message, status }),
  }
}

/** 便捷：让借款抛出一个**非 ApiError**（模拟网络层异常） */
export function setBorrowNetworkError(message = 'Network Error'): void {
  borrowBehavior = { kind: 'rethrow', error: new Error(message) }
}

export function resetLoanApiStub(): void {
  borrowCalls.length = 0
  repayCalls.length = 0
  statusCalls.length = 0
  borrowBehavior = { kind: 'ok' }
}

/** 后端状态响应的可配置默认值（测试里按需覆盖） */
export const defaultStatus: LoanStatusResponse = {
  has_loan: false,
  loan: null,
  accrued_interest: 0,
  total_debt: 0,
  due_at: null,
  is_overdue: false,
  seconds_left: null,
  max_amount: 200_000,
  interest_rate: 0.05,
  interest_interval_s: 30,
  due_threshold: 100_000,
  due_seconds: 3600,
}

let statusOverride: Partial<LoanStatusResponse> | null = null

/** 覆盖 `/loan/status` 的返回（例如 has_loan = true） */
export function setStatusOverride(value: Partial<LoanStatusResponse> | null): void {
  statusOverride = value
}

export function getLoanStatus(): Promise<LoanStatusResponse> {
  statusCalls.push(Date.now())
  return Promise.resolve({ ...defaultStatus, ...(statusOverride ?? {}) })
}

export function borrow(amount: number) {
  borrowCalls.push({ amount })
  if (borrowBehavior.kind === 'rethrow') return Promise.reject(borrowBehavior.error)
  const now = new Date().toISOString()
  return Promise.resolve({
    id: 1,
    user_id: 1,
    principal: amount,
    remaining: amount,
    interest: 0,
    total_debt: amount,
    borrowed_at: now,
    due_at: amount > defaultStatus.due_threshold ? now : null,
    repaid_at: null,
    status: 'active' as const,
    unlocked: [],
  })
}

export function repay(amount: number) {
  repayCalls.push({ amount })
  const now = new Date().toISOString()
  return Promise.resolve({
    loan: {
      id: 1,
      user_id: 1,
      principal: amount,
      remaining: 0,
      interest: 0,
      total_debt: 0,
      borrowed_at: now,
      due_at: null,
      repaid_at: now,
      status: 'repaid' as const,
    },
    paid_principal: amount,
    paid_interest: 0,
    balance_after: 100000,
    is_cleared: true,
    message: '已还清',
    unlocked: [],
  })
}

export { ERROR_CODES }

/**
 * ★ 错误文案映射**直接复用产品实现**（相对路径引入，绕过 alias 避免自引用）。
 *
 * 为什么不在这里另写一份：
 *   `describeLoanError` 是「错误码 → 用户看到的那句话」的唯一真源。
 *   测试里另写一份，就会出现「测试通过、线上文案不一样」这种最难发现的分叉。
 *   它本身是纯函数（只读 error 与 status），复用没有任何副作用。
 */
export { describeLoanError } from '../src/api/loan'

/**
 * 文件路径: frontend/src/api/loan.ts
 * 用途: 贷款接口封装 —— 借款、还款、贷款状态。
 *
 * 对应后端：backend/app/api/loan.py
 *   GET  /api/loan/status → LoanStatusResponse
 *   POST /api/loan/borrow → LoanBorrowResponse（**201**，不是 200）
 *   POST /api/loan/repay  → LoanRepayOut（200）
 *
 * ★ 四条必须知道的规则（都来自后端 services/loan.py，前端不得自行判断）
 *
 *   1) **最高借款 200000**（settings.LOAN_MAX）。规则参数由 `/status` 下发
 *      （max_amount / interest_rate / interest_interval_s / due_threshold / due_seconds），
 *      前端**不要**写死这些数字 —— 后端调参后界面会自动跟着变。
 *
 *   2) **同一时刻最多一笔未结清贷款**。已有贷款时再借会被拒
 *      （`LOAN_ALREADY_ACTIVE`）→ 因此界面在 has_loan 时应隐藏借款表单，
 *      而不是让玩家填完再报错。
 *
 *   3) **还款先还本金，本金还完利息冻结**（不再计息）。还款金额不得超过应还总额
 *      （`LOAN_REPAY_EXCEEDED`）；余额不足会被拒（`INSUFFICIENT_BALANCE`）。
 *
 *   4) **超过 100000 的大额借款必须在 1 小时内还清**，否则会被强制平仓
 *      （`LOAN_OVERDUE`）。这是本项目最贵的规则之一，界面必须把倒计时做得显眼。
 *
 * ★ 响应里为什么额外带 unlocked
 *   借款/还款可能解锁成就，后端直接把「本次解锁的成就」放在响应里
 *   （而不是只依赖 WebSocket 推送）。理由：WS 推送可能因断线丢失，
 *   而成就一旦解锁不该让人看不到。前端两路都接（响应 + WS 去重）。
 */

import { request, isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type { Loan, LoanRepayResult, LoanStatusResponse } from '@/types/model'

/**
 * 借款响应。
 *
 * 它继承 Loan 的字段并额外带 `unlocked`（后端 LoanBorrowResponse 如此定义）。
 * 直接写成交叉类型，不必再声明一遍 Loan 的全部字段。
 */
export type LoanBorrowResult = Loan & {
  /** 本次借款新解锁的成就（可直接弹 toast） */
  unlocked: LoanUnlockedAchievement[]
}

/** 还款响应：标准还款结果 + 解锁成就 */
export type LoanRepayOut = LoanRepayResult & {
  unlocked: LoanUnlockedAchievement[]
}

/** 一条新解锁的成就（后端 UnlockedOut） */
export interface LoanUnlockedAchievement {
  code: string
  name: string
  description: string
}

// ===========================================================================
// 查询
// ===========================================================================
/**
 * 贷款状态。
 *
 * 含：当前贷款、按当前时间重算的应付利息、总欠款、是否逾期、剩余秒数，
 * 以及全部规则参数。**界面上的所有贷款数字都应来自这个响应**，
 * 不要在本地用利率自己算利息 —— 后端的计息是「按剩余本金重算而非累加」，
 * 本地累加会算出不一致的数字（见 schemas/loan.py 文件头说明）。
 */
export function getLoanStatus(): Promise<LoanStatusResponse> {
  return request.get<LoanStatusResponse>('/loan/status', undefined, { _silent: true })
}

// ===========================================================================
// 借款
// ===========================================================================
/**
 * 借款。
 *
 * @param amount 借款金额（上限由后端按 settings.LOAN_MAX 校验）
 *
 * 成功码是 **201**。
 * `_silent: false`：贷款是玩家的主动资金操作，失败必须让他看到原因
 * （额度超限 / 已有未结清贷款 / 金额非法），不能静默吞掉。
 */
export function borrow(amount: number): Promise<LoanBorrowResult> {
  return request.post<LoanBorrowResult>('/loan/borrow', { amount })
}

// ===========================================================================
// 还款
// ===========================================================================
/**
 * 还款。
 *
 * @param amount 还款金额（不得超过应还总额）
 *
 * 规则：**先还本金，剩余还利息**；本金还完即结清（利息冻结）。
 */
export function repay(amount: number): Promise<LoanRepayOut> {
  return request.post<LoanRepayOut>('/loan/repay', { amount })
}

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把贷款类错误翻成一句带数字的人话。
 *
 * 为什么不用后端 message 直接显示：后端的 message 是概括性的
 * （如「借款金额超过上限」），而 detail / 前端已知的规则参数里
 * 有「上限多少、现在欠多少、还能还多少」这些玩家真正需要的信息。
 */
export function describeLoanError(error: unknown, status?: LoanStatusResponse | null): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>
  const num = (key: string): number | null => {
    const value = detail[key]
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }
  const money = (value: number): string =>
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

  switch (apiError.code) {
    case ERROR_CODES.LOAN_LIMIT_EXCEEDED: {
      const limit = num('limit') ?? status?.max_amount ?? null
      return limit === null
        ? '借款金额超过上限'
        : `借款金额超过上限（最高 ${money(limit)}）`
    }

    case ERROR_CODES.LOAN_ALREADY_ACTIVE:
      // 这条最容易被玩家撞到：上一笔没还清就借第二笔
      return status?.total_debt
        ? `已有未结清贷款（当前欠款 ${money(status.total_debt)}），请先还清`
        : '已有未结清贷款，请先还清上一笔'

    case ERROR_CODES.LOAN_NOT_FOUND:
      return '当前没有未结清的贷款'

    case ERROR_CODES.LOAN_REPAY_EXCEEDED: {
      const limit = num('total_debt') ?? status?.total_debt ?? null
      return limit === null
        ? '还款金额超过应还总额'
        : `还款金额超过应还总额（应还 ${money(limit)}）`
    }

    case ERROR_CODES.LOAN_OVERDUE:
      return '贷款已逾期'

    case ERROR_CODES.INSUFFICIENT_BALANCE: {
      const required = num('required')
      const available = num('available')
      if (required !== null && available !== null) {
        return `余额不足：需要 ${money(required)}，当前可用 ${money(available)}`
      }
      return '可用资金不足'
    }

    case ERROR_CODES.USER_BANNED:
      return '账号已被封禁，无法操作'

    case ERROR_CODES.FORBIDDEN:
      // ⚠️【A122】断线冻结不再阻止任何业务操作，因此不再写死「账号已冻结」，
      //   改为透传后端文案（否则玩家会被引去重新登录，而问题不在登录态）。
      return apiError.message || '没有操作权限'

    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'

    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

/** 贷款接口集合 */
export const loanApi = {
  getLoanStatus,
  borrow,
  repay,
  describeLoanError,
}

export default loanApi

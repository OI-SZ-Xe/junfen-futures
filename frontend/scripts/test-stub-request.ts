/**
 * 文件路径: frontend/scripts/test-stub-request.ts
 * 用途: 测试替身 —— `@/utils/request` 的**无 axios 版**。
 *
 * ★★ 为什么需要一个桩（而不是直接用真的 request.ts）
 *   真 request.ts 会 `axios.create(...)`。axios 在 ESM 打包下会
 *   `Dynamic require of "util"`（Node 的 ESM/CJS 互操作限制），而且它的
 *   拦截器、令牌刷新、toast 提示都不该出现在组件级测试里。
 *   本测试只关心「组件有没有调用 api 层」，所以 request 只需要提供**类型与错误类**，
 *   `request.get/post` 本身给一个会抛错的实现即可（被 alias 掉的 api 模块不会走到它）。
 *
 * ⚠️ 这是测试替身，不是产品代码。错误码表 `ERROR_CODES` 与产品保持一致
 *   （它是业已冻结的契约，改这里不会掩盖问题；反而两边不一致才会）。
 */

export const ERROR_CODES = {
  // 认证
  UNAUTHORIZED: 'UNAUTHORIZED',
  FORBIDDEN: 'FORBIDDEN',
  TOKEN_EXPIRED: 'TOKEN_EXPIRED',
  REFRESH_FAILED: 'REFRESH_FAILED',
  USER_BANNED: 'USER_BANNED',
  // 通用
  VALIDATION_ERROR: 'VALIDATION_ERROR',
  NOT_FOUND: 'NOT_FOUND',
  RATE_LIMITED: 'RATE_LIMITED',
  DATABASE_UNAVAILABLE: 'DATABASE_UNAVAILABLE',
  REDIS_UNAVAILABLE: 'REDIS_UNAVAILABLE',
  INTERNAL_ERROR: 'INTERNAL_ERROR',
  // 交易
  INSUFFICIENT_BALANCE: 'INSUFFICIENT_BALANCE',
  INSUFFICIENT_MARGIN: 'INSUFFICIENT_MARGIN',
  LIQUIDATION_IMMINENT: 'LIQUIDATION_IMMINENT',
  LEVERAGE_EXCEEDED: 'LEVERAGE_EXCEEDED',
  INVALID_QUANTITY: 'INVALID_QUANTITY',
  INVALID_PRICE: 'INVALID_PRICE',
  LIMIT_ORDER_EXPIRED: 'LIMIT_ORDER_EXPIRED',
  SYMBOL_NOT_FOUND: 'SYMBOL_NOT_FOUND',
  POSITION_NOT_FOUND: 'POSITION_NOT_FOUND',
  POSITION_LIQUIDATED: 'POSITION_LIQUIDATED',
  // 贷款
  LOAN_ALREADY_ACTIVE: 'LOAN_ALREADY_ACTIVE',
  LOAN_LIMIT_EXCEEDED: 'LOAN_LIMIT_EXCEEDED',
  LOAN_NOT_FOUND: 'LOAN_NOT_FOUND',
  LOAN_REPAY_EXCEEDED: 'LOAN_REPAY_EXCEEDED',
  LOAN_OVERDUE: 'LOAN_OVERDUE',
  // 其它
  ALREADY_EXISTS: 'ALREADY_EXISTS',
  CHANNEL_FULL: 'CHANNEL_FULL',
  CHANNEL_NOT_FOUND: 'CHANNEL_NOT_FOUND',
  // ★ 本步补上：产品 ERROR_CODES 里早就有它（utils/request.ts）
  //   而本桩漏了 —— 若漏，describeChannelError() 的 CHANNEL_JOIN_FAILED
  //   分支永远命中不到，会把「你已在该频道内」归到“操作失败”里（假阴性）。
  CHANNEL_JOIN_FAILED: 'CHANNEL_JOIN_FAILED',
  CHANNEL_KICKED: 'CHANNEL_KICKED',
  // ★ 本步补上（频道资金独立改造新增的两个错误码）：
  //   · CHANNEL_ACCOUNT_NOT_FOUND      你在频道里但钱包行丢了（数据不一致）
  //   · LOAN_NOT_AVAILABLE_IN_CHANNEL  频道内不支持贷款（D1）
  //   ⚠️ 若本桩漏掉它们，api/channel.ts 的 describeChannelError 里两个 case
  //      会变成 `case undefined` —— **永远不命中**，静默落到默认文案。
  //      那类“错误文案被静默降级”的缺陷在本项目已出现过（docs/09 S2）。
  CHANNEL_ACCOUNT_NOT_FOUND: 'CHANNEL_ACCOUNT_NOT_FOUND',
  LOAN_NOT_AVAILABLE_IN_CHANNEL: 'LOAN_NOT_AVAILABLE_IN_CHANNEL',
  DIRECTORS_ONLY: 'DIRECTORS_ONLY',
} as const

export type ErrorCodeValue = (typeof ERROR_CODES)[keyof typeof ERROR_CODES]

export const SERVICE_UNAVAILABLE_MESSAGE = '服务暂不可用，请稍后重试'
export const NETWORK_ERROR_MESSAGE = '网络异常，请检查网络连接'

interface ApiErrorInit {
  code: string
  message: string
  status?: number
  detail?: Record<string, unknown> | null
}

export class ApiError extends Error {
  code: string
  status?: number
  detail?: Record<string, unknown> | null

  constructor(init: ApiErrorInit) {
    super(init.message)
    this.name = 'ApiError'
    this.code = init.code
    this.status = init.status
    this.detail = init.detail ?? null
  }
}

export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError
}

export function toApiError(error: unknown): ApiError {
  if (isApiError(error)) return error
  const message = error instanceof Error ? error.message : String(error)
  return new ApiError({ code: ERROR_CODES.INTERNAL_ERROR, message })
}

export function setErrorNotifier(): void {}
export function setSessionExpiredHandler(): void {}
export function notify(): void {}
export function resetRefreshState(): void {}
export function isRefreshing(): boolean {
  return false
}
export function waitForRefresh(): Promise<void> {
  return Promise.resolve()
}
export function getAccessToken(): string | null {
  return 'test-token'
}
export function saveTokens(): void {}

/** 不该被调用到（api 层已被替身接管）；真被调用会立刻暴露 */
function notStubbed(method: string): never {
  throw new Error(
    `测试替身 request.${method} 被调用了 —— 说明某个 api 模块没有被替身接管，请检查 alias`,
  )
}

export const request = {
  get: () => notStubbed('get'),
  post: () => notStubbed('post'),
  put: () => notStubbed('put'),
  patch: () => notStubbed('patch'),
  delete: () => notStubbed('delete'),
  raw: () => notStubbed('raw'),
}

export const http = { get: () => notStubbed('http.get'), post: () => notStubbed('http.post') }

export default http

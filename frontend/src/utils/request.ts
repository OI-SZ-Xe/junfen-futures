/**
 * 文件路径: frontend/src/utils/request.ts
 * 用途: Axios 封装 —— 统一 baseURL、自动带令牌、401 自动刷新、错误标准化与提示。
 *
 * 对应后端约定
 * ------------------------------------------------------------------
 *   · 前缀     /api（后端 settings.API_PREFIX，开发期由 Vite 代理转发到 :8000）
 *   · 错误体   {code, message, detail}（core/exceptions.AppException.to_dict）
 *   · 链路追踪 响应头 X-Request-ID（core/logging.REQUEST_ID_HEADER）
 *   · 令牌     请求头 `Authorization: Bearer <access_token>`
 *
 * 【401 自动刷新：为什么必须做「单飞 + 排队」，而不是各自刷新】
 *   页面首屏往往并发多个请求（余额 / 持仓 / 排行）。令牌过期时它们会**同时**收到 401。
 *   若每个请求各自去刷新：
 *     · 后端刷新是「一次性」的（旧 refresh 会被加入黑名单，见 api/auth.py 的轮换策略），
 *       并发的第二次刷新必然失败 → 把用户踢下线；
 *     · 于是出现「明明还能刷新，却被登出」的随机性 bug。
 *   正确做法（本文件的实现）：
 *     第一个 401 触发刷新，其余 401 全部 await **同一个 Promise**；
 *     刷新成功后统一重放各自的原请求，全部只重放一次（打标记防死循环）。
 *
 * 【为什么用「通知钩子」而不是直接 import ElMessage】
 *   utils/ 属于基础设施层，UI 组件库属于表现层。若这里直接 import element-plus：
 *     · 单测/Node 环境里引入会连带整个组件库；
 *     · 将来换 UI 库要改工具层；
 *     · 提示的展示位置（顶部/右下/控制台）应由应用层决定。
 *   因此通过 setErrorNotifier() 注入，main.ts 里接上 ElMessage。
 *   未注入时退化为 console.warn —— 保证任何环境下错误都不会被静默吞掉。
 *
 * 【为什么 503 单独处理】
 *   后端 DB/Redis 熔断时返回 503 DATABASE_UNAVAILABLE（预期内的降级，不是 bug）。
 *   对玩家而言这不是「你操作错了」，而是「服务暂时不可用，稍后再试」，
 *   因此**不弹红色错误**，而是给一条温和提示 + 可重试（见 isServiceUnavailable）。
 */

import axios, {
  AxiosError,
  type AxiosInstance,
  type AxiosRequestConfig,
  type AxiosResponse,
  type InternalAxiosRequestConfig,
} from 'axios'

import type { ApiErrorBody } from '@/types/api'
import {
  clearAuth,
  getAccessToken,
  getRefreshToken,
  saveTokens,
} from '@/utils/storage'

// ===========================================================================
// 配置
// ===========================================================================
/** 后端 REST 基础地址 */
const BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api'

/** 链路追踪响应头名（与后端 core/logging.REQUEST_ID_HEADER 一致） */
export const REQUEST_ID_HEADER = 'x-request-id'

/** 请求超时（毫秒）。交易类操作都是毫秒级，15s 已经属于「体验上像卡死」的边界 */
const DEFAULT_TIMEOUT_MS = 15_000

/**
 * 与后端 ErrorCode 对应的关键错误码。
 *
 * 为什么在前端再写一遍常量：
 *   后端明确要求「前端按 code 分支，不要依赖 message 文案」。
 *   把 code 写成常量可以避免各处手敲 'DATABASE_UNAVAILABLE' 敲错而不报错。
 */
export const ERROR_CODES = {
  VALIDATION_ERROR: 'VALIDATION_ERROR',
  NOT_FOUND: 'NOT_FOUND',
  CONFLICT: 'CONFLICT',
  FORBIDDEN: 'FORBIDDEN',
  RATE_LIMITED: 'RATE_LIMITED',
  /** 基础设施不可用（DB 熔断）→ 温和提示 + 可重试 */
  DATABASE_UNAVAILABLE: 'DATABASE_UNAVAILABLE',
  AUTH_FAILED: 'AUTH_FAILED',
  TOKEN_EXPIRED: 'TOKEN_EXPIRED',
  TOKEN_INVALID: 'TOKEN_INVALID',
  USER_NOT_FOUND: 'USER_NOT_FOUND',
  USERNAME_TAKEN: 'USERNAME_TAKEN',
  INSUFFICIENT_BALANCE: 'INSUFFICIENT_BALANCE',
  INSUFFICIENT_MARGIN: 'INSUFFICIENT_MARGIN',
  LEVERAGE_EXCEEDED: 'LEVERAGE_EXCEEDED',
  /**
   * 开仓后保证金率会低于强平线（一开仓就会被强平）。
   *
   * ⚠️ 与 `INSUFFICIENT_MARGIN` 是两回事：
   *   · 保证金不足 = “钱不够，你根本下不了这一单”
   *   · 本码         = “钱够，但这一单开完你立刻会被强平” → 再多钱也不该开
   *   混用会让玩家以为“再充点钱/借点款就行了”。
   */
  LIQUIDATION_IMMINENT: 'LIQUIDATION_IMMINENT',
  INVALID_QUANTITY: 'INVALID_QUANTITY',
  INVALID_PRICE: 'INVALID_PRICE',
  LIMIT_ORDER_EXPIRED: 'LIMIT_ORDER_EXPIRED',
  SYMBOL_NOT_FOUND: 'SYMBOL_NOT_FOUND',
  MARKET_CLOSED: 'MARKET_CLOSED',
  POSITION_NOT_FOUND: 'POSITION_NOT_FOUND',
  POSITION_LIQUIDATED: 'POSITION_LIQUIDATED',
  ORDER_NOT_FOUND: 'ORDER_NOT_FOUND',
  LOAN_NOT_FOUND: 'LOAN_NOT_FOUND',
  LOAN_LIMIT_EXCEEDED: 'LOAN_LIMIT_EXCEEDED',
  LOAN_REPAY_EXCEEDED: 'LOAN_REPAY_EXCEEDED',
  LOAN_OVERDUE: 'LOAN_OVERDUE',
  LOAN_ALREADY_ACTIVE: 'LOAN_ALREADY_ACTIVE',
  CHANNEL_NOT_FOUND: 'CHANNEL_NOT_FOUND',
  CHANNEL_JOIN_FAILED: 'CHANNEL_JOIN_FAILED',
  CHANNEL_KICKED: 'CHANNEL_KICKED',
  /**
   * 频道钱包不存在（数据不一致）。
   *
   * ★ 与 CHANNEL_NOT_FOUND 区分开：那个是「频道/邀请码不存在」，
   *   这个是你**已在频道里、但钱包行丢了**（迁移/清库/手工删表的事）。
   *   两者的排查方向完全不同，提示文案也必须不同。
   */
  CHANNEL_ACCOUNT_NOT_FOUND: 'CHANNEL_ACCOUNT_NOT_FOUND',
  /**
   * 频道内不支持贷款（用户拍板规则 D1）。
   *
   * ★ 后端在**服务层**直接拒（borrow / repay / status 三个入口都拒），
   *   前端也会在频道页把贷款入口藏起来（双保险：前端不展示 + 后端不执行）。
   *   仍保留这个码，是因为“入口藏起来”不能应对所有路径
   *   （比如手输 URL、旧页面缓存、将来新增的入口）。
   */
  LOAN_NOT_AVAILABLE_IN_CHANNEL: 'LOAN_NOT_AVAILABLE_IN_CHANNEL',
  /** 导演申请不存在（超管后台审批时可能已被其他管理员处理） */
  DIRECTOR_APPLICATION_NOT_FOUND: 'DIRECTOR_APPLICATION_NOT_FOUND',
  /**
   * 禁止对自己操作（后台封禁自己）。
   * ⚠️ 超级导演全系统唯一 —— 封了自己就再没人能解封。
   *    因此这个码的提示文案必须讲清后果，不能笼统说「无权限」。
   */
  SELF_OPERATION_FORBIDDEN: 'SELF_OPERATION_FORBIDDEN',
  /**
   * 批量删除命中数超过单次上限（400）。
   *
   * ★ 与 VALIDATION_ERROR 分开：这条不是“参数格式错”，而是
   *   “请把前缀改得更精确” —— 前端要保留预览结果并高亮上限提示，
   *   而不是把人当成表单填错。
   */
  BULK_DELETE_LIMIT_EXCEEDED: 'BULK_DELETE_LIMIT_EXCEEDED',
  /**
   * 超级导演账号受保护（不可删除）。
   *
   * ★ 与 SELF_OPERATION_FORBIDDEN 区分：
   *   · 前者 = 「你不能删你自己」
   *   · 本码 = 「这个/这些账号是超管，不可删」
   *   ⚠️ 批量清理时本码意味着**整批被拒、一个都没删**，
   *      提示里必须说清这一点（否则操作者会以为“剩下的是已清干净了”）。
   */
  SUPER_DIRECTOR_PROTECTED: 'SUPER_DIRECTOR_PROTECTED',
  /**
   * 目标用户还有未平仓持仓（、409）。
   *
   * ★ 单独一个码而不是 CONFLICT：前端要据此弹“他还有 N 个仓，
   *   确认要连仓一起删吗？”并带 `force=true` 重试，
   *   而不是笼统地说“操作冲突，请刷新”。
   */
  USER_HAS_ACTIVE_POSITIONS: 'USER_HAS_ACTIVE_POSITIONS',
  /**
   * 二次确认的用户名与目标不一致。
   *
   * ★ 与 INVALID_PASSWORD 分开：那个是**密码**错（聚焦密码框），
   *   这个是**用户名打错**（聚焦用户名输入框）。
   */
  USER_CONFIRMATION_MISMATCH: 'USER_CONFIRMATION_MISMATCH',
  /** 运营封禁（与断线冻结 FORBIDDEN 区分，提示文案不同） */
  USER_BANNED: 'USER_BANNED',
  /**
   * 修改密码时旧密码错误（403）。
   *
   * ⚠️ 与 AUTH_FAILED 区分开：AUTH_FAILED 是「登录失败」（没有登录态，
   *    应引导去登录页）；而这个错误发生在**已登录**状态下的一次确认，
   *    应当聚焦在「旧密码」输入框上原地报错，**不能**把人踢到登录页。
   */
  INVALID_PASSWORD: 'INVALID_PASSWORD',

  // ---------- AI 量化策略（2026-10-16）----------
  /** 策略不存在（含“存在但不是你的” —— 后端统一 404，不暴露存在性） */
  STRATEGY_NOT_FOUND: 'STRATEGY_NOT_FOUND',
  /** 已解锁过（重复购买）—— 应把按钮切成“已解锁”而不是弹错误 */
  STRATEGY_ALREADY_UNLOCKED: 'STRATEGY_ALREADY_UNLOCKED',
  /** 未解锁就创建 —— 引导去解锁 */
  STRATEGY_NOT_UNLOCKED: 'STRATEGY_NOT_UNLOCKED',
  /** 参数越界（详情里带哪个参数错了） */
  PARAMS_INVALID: 'PARAMS_INVALID',
  /** 已有活跃策略（每人同时最多 1 个） */
  ACTIVE_STRATEGY_EXISTS: 'ACTIVE_STRATEGY_EXISTS',
  /**
   * 策略池余额不足。
   *
   * ★★ 与 INSUFFICIENT_BALANCE **严格区分**：
   *   · INSUFFICIENT_BALANCE     = 主账户的钱不够 → 玩家该去充值/还款；
   *   · STRATEGY_POOL_INSUFFICIENT = 策略池的钱不够 → 玩家该给**策略入金**。
   *   两者提示的动作完全不同。混用会让玩家往主账户里充钱，白忙一场。
   */
  STRATEGY_POOL_INSUFFICIENT: 'STRATEGY_POOL_INSUFFICIENT',
  /** 当前状态不允许启动（stopped / liquidated 是终态） */
  STRATEGY_CANNOT_START: 'STRATEGY_CANNOT_START',
  /** 池子太小（< 单次算力 × 2）—— 提示玩家先入金 */
  POOL_TOO_SMALL: 'POOL_TOO_SMALL',
  /** 还有持仓时不允许出金 / 停止 */
  STRATEGY_HAS_POSITION: 'STRATEGY_HAS_POSITION',

  INTERNAL_ERROR: 'INTERNAL_ERROR',
  /** 前端自造的码：请求根本没到后端（网络断开、超时、被 CORS 拦截） */
  NETWORK_ERROR: 'NETWORK_ERROR',
  /** 前端自造的码：刷新令牌失败 */
  REFRESH_FAILED: 'REFRESH_FAILED',
} as const

export type ErrorCodeValue = (typeof ERROR_CODES)[keyof typeof ERROR_CODES]

/** 服务暂不可用时的统一文案（需求要求：503 显示「服务暂不可用」） */
export const SERVICE_UNAVAILABLE_MESSAGE = '服务暂不可用，请稍后重试'
/** 网络异常文案 */
export const NETWORK_ERROR_MESSAGE = '网络异常，请检查网络连接'

// ===========================================================================
// 标准化错误
// ===========================================================================
/**
 * 前端统一错误对象。
 *
 * 所有非 2xx 都会被转成它，调用方只需：
 *   catch (e) { if (isApiError(e) && e.code === ERROR_CODES.INSUFFICIENT_MARGIN) ... }
 */
export class ApiError extends Error {
  /** 业务错误码（见 ERROR_CODES） */
  readonly code: string
  /** HTTP 状态码；网络异常时为 0 */
  readonly status: number
  /** 后端返回的 detail（结构随 code 不同） */
  readonly detail: unknown
  /** 链路追踪 ID（排查线上问题时要把它提供给后端） */
  readonly requestId: string | null

  constructor(params: {
    code: string
    message: string
    status: number
    detail?: unknown
    requestId?: string | null
  }) {
    super(params.message)
    this.name = 'ApiError'
    this.code = params.code
    this.status = params.status
    this.detail = params.detail ?? null
    this.requestId = params.requestId ?? null
  }

  /** 是否为「服务不可用」类错误（DB/Redis 熔断，或网络不通） */
  get isUnavailable(): boolean {
    return (
      this.code === ERROR_CODES.DATABASE_UNAVAILABLE ||
      this.code === ERROR_CODES.NETWORK_ERROR ||
      this.status === 503 ||
      this.status === 0
    )
  }
}

/** 类型守卫：配合 catch 使用（TS 4.4+ 的 unknown catch 变量） */
export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError
}

/** 把任意异常转成 ApiError（保证调用方拿到的永远是同一种东西） */
export function toApiError(error: unknown): ApiError {
  if (isApiError(error)) {
    return error
  }
  if (error instanceof Error) {
    return new ApiError({
      code: ERROR_CODES.INTERNAL_ERROR,
      message: error.message || '未知错误',
      status: 0,
    })
  }
  return new ApiError({
    code: ERROR_CODES.INTERNAL_ERROR,
    message: String(error ?? '未知错误'),
    status: 0,
  })
}

// ===========================================================================
// 提示钩子（由应用层注入，见文件头说明）
// ===========================================================================
export type NoticeType = 'success' | 'warning' | 'error' | 'info'

export type ErrorNotifier = (message: string, type: NoticeType, error: ApiError) => void

/** 未注入时的兜底：至少让它出现在控制台，不会被静默吞掉 */
const defaultNotifier: ErrorNotifier = (message, type) => {
  const method = type === 'error' ? 'error' : 'warn'
  // eslint-disable-next-line no-console
  console[method]('[request]', message)
}

let errorNotifier: ErrorNotifier = defaultNotifier

/** 注入错误提示实现（main.ts 里接 ElMessage） */
export function setErrorNotifier(notifier: ErrorNotifier): void {
  errorNotifier = notifier
}

/** 直接调用当前提示实现（供 websocket 等模块复用，避免两套提示风格） */
export function notify(message: string, type: NoticeType = 'info'): void {
  errorNotifier(message, type, new ApiError({ code: 'NOTICE', message, status: 0 }))
}

// ===========================================================================
// 会话失效钩子
// ===========================================================================
/**
 * 刷新失败 / 被踢时的回调（清理路由跳转属于表现层，因此由应用层注入）。
 *
 * 为什么不让 request.ts 自己 router.push('/login')：
 *   · 会与 router 形成循环依赖（router 里的守卫又要用 request 判断登录态）；
 *   · 有些页面（如匿名玩家模式）压根不希望被强制跳转。
 */
export type SessionExpiredHandler = (reason: string) => void

let onSessionExpired: SessionExpiredHandler | null = null

export function setSessionExpiredHandler(handler: SessionExpiredHandler): void {
  onSessionExpired = handler
}

function handleSessionExpired(reason: string): void {
  // ★★ 【P0-1 修复】游客没有会话可失效 —— 直接返回。
  //
  //   为什么这一层也要拦（而不只在拦截器里拦）：
  //     本函数是**唯一**会触发 `onSessionExpired`（进而 `gameStore.disconnect()`）的出口，
  //     把它守在最里层，任何调用路径都不可能“顺手把游客的行情断掉”。
  //   ⚠️ 注意这里**不调 clearAuth()**：游客本来就没有令牌可清，
  //     而 clearAuth 还会清 `jf:user` 等键（虽为空，但无谓的写操作）。
  if (!hasStoredSession()) {
    return
  }
  clearAuth()
  if (onSessionExpired) {
    onSessionExpired(reason)
  } else {
    // eslint-disable-next-line no-console
    console.warn('[request] 会话已失效：', reason)
  }
}

// ===========================================================================
// Axios 实例
// ===========================================================================
/** 主实例：业务请求都走它 */
export const http: AxiosInstance = axios.create({
  baseURL: BASE_URL,
  timeout: DEFAULT_TIMEOUT_MS,
  headers: { 'Content-Type': 'application/json' },
  // 让后端能收到跨域时的自定义头（开发期同源经代理，生产看部署方式）
  withCredentials: false,
})

/**
 * 刷新专用实例。
 *
 * ★ 必须与主实例分开：刷新请求也会经过拦截器，
 *   若共用实例，刷新本身返回 401 时会再次触发刷新 → 无限递归。
 *   这个实例**不挂任何拦截器**。
 */
const refreshClient: AxiosInstance = axios.create({
  baseURL: BASE_URL,
  timeout: DEFAULT_TIMEOUT_MS,
  headers: { 'Content-Type': 'application/json' },
})

// ===========================================================================
// 请求拦截器：自动带令牌
// ===========================================================================
/** 扩展的请求配置（自定义字段用 _ 前缀，避免与 axios 自身字段冲突） */
interface RetryableConfig extends InternalAxiosRequestConfig {
  /** 是否已因 401 重放过一次（防止死循环） */
  _retried?: boolean
  /** 本次请求是否静默（不弹错误提示，由调用方自己处理，如登出接口） */
  _silent?: boolean
}

http.interceptors.request.use(
  (config: InternalAxiosRequestConfig) => {
    const token = getAccessToken()
    if (token) {
      // 用 set 而不是直接改 headers，兼容 AxiosHeaders 类型
      config.headers.set?.('Authorization', `Bearer ${token}`)
    }
    return config
  },
  (error) => Promise.reject(error),
)

// ===========================================================================
// 401 刷新：单飞 + 排队
// ===========================================================================
/**
 * 正在进行的刷新 Promise。
 * 第一个 401 创建它；后续 401 直接 await 同一个 Promise，实现「单飞」。
 */
let refreshPromise: Promise<string> | null = null

/** 哪些路径**不应**触发刷新（登录/注册/刷新自身：它们的 401 是业务结果，不是令牌过期） */
const NO_REFRESH_PATHS = ['/auth/login', '/auth/register', '/auth/refresh']

function shouldSkipRefresh(url: string | undefined): boolean {
  if (!url) return false
  return NO_REFRESH_PATHS.some((path) => url.includes(path))
}

/**
 * ★★ 当前是否**持有会话**（= storage 里至少有一个令牌）。
 *
 * 【为什么需要它 —— 修的是一个静默 P0】
 *   「会话失效」这个概念的**前提是本来有会话**。而游客（从来没登录过）
 *   没有任何令牌，此时任何需要登录的接口都会正常返回 401（后端对“没带令牌”
 *   也返回 `TOKEN_INVALID`，见 `api/deps.get_current_user`）。
 *
 *   修复前的后果链（实测于彩排）：
 *     游客打开首页 → `GET /api/trade/rules` 401
 *       → 拦截器误判为“令牌过期”，走刷新
 *       → 无 refresh token → `REFRESH_FAILED`
 *       → `handleSessionExpired()` → `App.vue` 注入的处理器调 `gameStore.disconnect()`
 *       → 而 `disconnect()` **不触发自动重连** → 界面永久「未连接」、价格静止
 *   即：**游客的公共行情（匿名 WS 是允许的）被一个私有接口的 401 连坐断掉了**。
 *   而且全程不报错 —— 只是价格不动（属于典型的静默失效）。
 */
function hasStoredSession(): boolean {
  return Boolean(getAccessToken() || getRefreshToken())
}

/**
 * 是否**具备刷新条件**。
 *
 * ★ 必须单列一个判断：刷新的前提是**持有 refresh token**。
 *   没有 refresh token 时去调 `doRefresh()` 是**注定失败**的
 *   （它下一行就抛 `REFRESH_FAILED`），白白多一次报错与一次会话失效判定。
 *   两者语义不同：
 *     · `hasStoredSession()` —— 「有没有会话可失效」
 *     · `canRefresh()`      —— 「能不能靠刷新救回来」
 */
function canRefresh(): boolean {
  return Boolean(getRefreshToken())
}

/**
 * 执行刷新，返回新的 access token。
 *
 * 成功后把新令牌写回 storage（后端会轮换 refresh，旧的同时失效 —— 必须覆盖保存）。
 * 失败则视为会话失效：清空认证信息并触发回调。
 */
async function doRefresh(): Promise<string> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) {
    throw new ApiError({
      code: ERROR_CODES.REFRESH_FAILED,
      message: '没有可用的刷新令牌',
      status: 401,
    })
  }

  const response = await refreshClient.post('/auth/refresh', {
    refresh_token: refreshToken,
  })

  const data = response.data as { access_token?: string; refresh_token?: string }
  if (!data?.access_token || !data?.refresh_token) {
    throw new ApiError({
      code: ERROR_CODES.REFRESH_FAILED,
      message: '刷新接口返回的令牌不完整',
      status: 500,
    })
  }

  saveTokens(data.access_token, data.refresh_token)
  return data.access_token
}

/** 获取（或复用）刷新 Promise —— 「单飞」的核心就在这里 */
function ensureRefresh(): Promise<string> {
  if (!refreshPromise) {
    refreshPromise = doRefresh()
      .catch((error) => {
        // 刷新失败：会话彻底失效
        const apiError = toApiError(error)
        handleSessionExpired(`刷新令牌失败（${apiError.code}）`)
        throw apiError
      })
      .finally(() => {
        // ★ 无论成败都要清空，否则失败的 Promise 会被后续请求反复 await（永远失败）
        refreshPromise = null
      })
  }
  return refreshPromise
}

// ===========================================================================
// 响应拦截器：错误标准化 + 401 重放 + 提示
// ===========================================================================
http.interceptors.response.use(
  // ---- 成功：直接返回 response，业务代码用 unwrap 取 data ----
  (response: AxiosResponse) => response,

  // ---- 失败 ----
  async (error: AxiosError) => {
    const config = error.config as RetryableConfig | undefined
    const response = error.response

    // ---------- 1) 无响应：网络层问题 ----------
    if (!response) {
      const isTimeout = error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT'
      const apiError = new ApiError({
        code: ERROR_CODES.NETWORK_ERROR,
        message: isTimeout ? '请求超时，请稍后重试' : NETWORK_ERROR_MESSAGE,
        status: 0,
      })
      if (!config?._silent) {
        errorNotifier(apiError.message, 'warning', apiError)
      }
      return Promise.reject(apiError)
    }

    const status = response.status
    const requestId = (response.headers?.[REQUEST_ID_HEADER] as string | undefined) ?? null
    const body = response.data as Partial<ApiErrorBody> | undefined

    // ---------- 2) 401：尝试刷新并重放一次 ----------
    // ★★ 【P0-1 修复】`canRefresh()` 是新增的守卫：
    //   没有 refresh token（游客 / 会话已被清）时**根本不进刷新流程**，
    //   让 401 原样走到下面第 3 步按普通错误处理。
    //   旧行为：无 refresh token 也去刷新 → REFRESH_FAILED → 会话失效 → 断行情。
    if (
      status === 401 &&
      config &&
      !config._retried &&
      !shouldSkipRefresh(config.url) &&
      canRefresh()
    ) {
      config._retried = true
      try {
        const newToken = await ensureRefresh()
        config.headers.set?.('Authorization', `Bearer ${newToken}`)
        // 重放原请求（用的是同一个 http 实例，因此会再次带拦截器）
        return await http.request(config)
      } catch (refreshError) {
        // 刷新失败已在 ensureRefresh 里清理会话；这里把错误原样抛出即可
        const apiError = toApiError(refreshError)
        if (!config._silent) {
          errorNotifier('登录已过期，请重新登录', 'warning', apiError)
        }
        return Promise.reject(apiError)
      }
    }

    // ---------- 3) 令牌确实无效（无 refresh 或已重放过）→ 清会话 ----------
    // ★★ 【P0-1 修复】加 `hasStoredSession()` 守卫：
    //   游客的 401 不该被当成“令牌已失效”（后端对“没带令牌”也返回 TOKEN_INVALID，
    //   见 api/deps.get_current_user），否则会再触发一次断行情。
    if (status === 401 && hasStoredSession()) {
      const code = body?.code ?? ERROR_CODES.AUTH_FAILED
      if (code === ERROR_CODES.TOKEN_EXPIRED || code === ERROR_CODES.TOKEN_INVALID) {
        handleSessionExpired('令牌已失效')
      }
    }

    // ---------- 4) 其它错误：标准化 ----------
    const apiError = buildApiError(status, body, requestId)

    // ---------- 5) 提示策略 ----------
    if (!config?._silent) {
      if (apiError.isUnavailable) {
        // 503 / 网络不可用：温和提示（不是玩家的错，也不是代码 bug）
        errorNotifier(SERVICE_UNAVAILABLE_MESSAGE, 'warning', apiError)
      } else if (status === 403 && apiError.code === ERROR_CODES.USER_BANNED) {
        errorNotifier('账号已被封禁，暂时无法操作', 'error', apiError)
      } else if (status >= 500) {
        // 真正的服务端故障：红色提示 + 带上 requestId 便于排查
        errorNotifier(
          requestId ? `${apiError.message}（追踪号 ${requestId}）` : apiError.message,
          'error',
          apiError,
        )
      } else if (status !== 401 && status !== 422) {
        // 4xx 业务错误：后端 message 已经是给玩家看的中文，直接用
        errorNotifier(apiError.message, 'error', apiError)
      }
      // 422 不弹全局提示：表单类页面会自己把字段错误标在输入框上，
      // 再弹一个 toast 属于重复打扰（调用方可用 _silent: true 自行处理）。
    }

    return Promise.reject(apiError)
  },
)

/**
 * 把「HTTP 状态 + 响应体」合成为 ApiError。
 *
 * 优先信任响应体里的 code/message（后端有统一错误体）；
 * 只有在响应体不是预期形状时（如网关返回 HTML 错误页）才按状态码兜底，
 * 否则会出现 message = "<html>..." 这种把 HTML 弹给玩家的情况。
 */
function buildApiError(
  status: number,
  body: Partial<ApiErrorBody> | undefined,
  requestId: string | null,
): ApiError {
  const hasProperBody = !!body && typeof body === 'object' && typeof body.code === 'string'

  if (hasProperBody) {
    return new ApiError({
      code: body.code as string,
      message: body.message || fallbackMessage(status),
      status,
      detail: body.detail,
      requestId,
    })
  }

  return new ApiError({
    code: status >= 500 ? ERROR_CODES.INTERNAL_ERROR : `HTTP_${status}`,
    message: fallbackMessage(status),
    status,
    detail: null,
    requestId,
  })
}

/** 按状态码给兜底文案（响应体不可信时用） */
function fallbackMessage(status: number): string {
  if (status === 400) return '请求参数有误'
  if (status === 401) return '登录已过期，请重新登录'
  if (status === 403) return '没有权限执行该操作'
  if (status === 404) return '请求的资源不存在'
  if (status === 409) return '操作冲突，请刷新后重试'
  if (status === 422) return '提交的内容不合法'
  if (status === 429) return '操作过于频繁，请稍后再试'
  if (status === 503) return SERVICE_UNAVAILABLE_MESSAGE
  if (status >= 500) return '服务器开小差了，请稍后重试'
  return '请求失败'
}

// ===========================================================================
// 便捷方法（自动解包 data，省去到处 .data）
// ===========================================================================
/** 请求配置扩展：_silent 表示不弹全局错误提示 */
export interface RequestOptions extends AxiosRequestConfig {
  /** true = 不弹全局错误提示（由调用方自行处理错误展示） */
  _silent?: boolean
}

/**
 * 查询参数类型。
 *
 * ⚠️ 为什么是 `object` 而不是 `Record<string, unknown>`：
 *   TS 的 **interface 没有隐式索引签名**，因此一个具名的查询参数接口
 *   （如 `interface SymbolQuery { type?: 'subject' | 'class' }`）
 *   **不能**赋给 `Record<string, unknown>` —— 会报 TS2345。
 *   若在这里收紧类型，每个调用方都得手写一个类型断言，反而更容易出错。
 *   Axios 本身对 params 也是宽松处理（交给序列化器），因此用 `object` 表达
 *   「任何键值对象」的意图即可。
 */
export type QueryParams = object

/** 发起请求并解包响应体 */
async function requestData<T>(config: RequestOptions): Promise<T> {
  const response = await http.request<T>(config as AxiosRequestConfig)
  return response.data
}

export const request = {
  get<T>(url: string, params?: QueryParams, options?: RequestOptions): Promise<T> {
    return requestData<T>({ method: 'GET', url, params, ...options })
  },

  post<T>(url: string, data?: unknown, options?: RequestOptions): Promise<T> {
    return requestData<T>({ method: 'POST', url, data, ...options })
  },

  put<T>(url: string, data?: unknown, options?: RequestOptions): Promise<T> {
    return requestData<T>({ method: 'PUT', url, data, ...options })
  },

  patch<T>(url: string, data?: unknown, options?: RequestOptions): Promise<T> {
    return requestData<T>({ method: 'PATCH', url, data, ...options })
  },

  delete<T>(url: string, params?: QueryParams, options?: RequestOptions): Promise<T> {
    return requestData<T>({ method: 'DELETE', url, params, ...options })
  },
}

// ===========================================================================
// 令牌与刷新状态（供 store / websocket 使用）
// ===========================================================================
/** 是否有正在进行的刷新（WS 重连前可等它完成，避免带着旧令牌连） */
export function isRefreshing(): boolean {
  return refreshPromise !== null
}

/** 等待当前刷新完成（若没有刷新则立即返回） */
export async function waitForRefresh(): Promise<void> {
  if (refreshPromise) {
    try {
      await refreshPromise
    } catch {
      // 刷新失败由 ensureRefresh 处理；这里只负责「等」。
      // 必须吞掉异常：否则 WS 重连逻辑会因为刷新失败而抛出未处理拒绝。
    }
  }
}

/** 退出登录时要主动清空刷新态，否则残留的 Promise 会让下次 401 走到旧逻辑 */
export function resetRefreshState(): void {
  refreshPromise = null
}

export default http

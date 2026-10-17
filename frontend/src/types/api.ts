/**
 * 文件路径: frontend/src/types/api.ts
 * 用途: REST 接口的请求 / 响应类型与统一错误体 —— 与后端 app/schemas 严格对应。
 *
 * 对齐来源
 * ------------------------------------------------------------------
 *   · 路由与查询参数 → backend/app/api/*.py（路径前缀 settings.API_PREFIX = /api）
 *   · 响应字段      → backend/app/schemas/*.py
 *   · 错误体        → backend/app/core/exceptions.py 的 AppException.to_dict()
 *
 * ★ 统一错误体（所有非 2xx 响应都是这个形状）★
 *   { "code": "INSUFFICIENT_MARGIN", "message": "...", "detail": {...} }
 *   前端**按 code 分支**，不要匹配 message 文案（后端明确说明文案可能改动）。
 *   另：响应头会带 request_id（core/logging.REQUEST_ID_HEADER），排查线上问题时要它。
 *
 * ★ 分页形状（两种，别搞混）★
 *   · Page<T>          —— {"items": [...], "meta": {...}}：持仓/结算/订单/成交/排行
 *   · 带额外汇总字段的 —— PositionList / SettlementList / Leaderboard（见 model.ts）
 */

import type {
  Achievement,
  AchievementList,
  Channel,
  ChannelPlay,
  ChannelPlayer,
  CloseAllResult,
  CloseResult,
  DirectorApplicationStatus,
  Leaderboard,
  Loan,
  LoanRepayResult,
  /** 注意：这里是**响应模型** LoanStatusResponse，不是表示状态的联合类型 */
  LoanStatusResponse,
  /** 爆仓后去向 / 本轮结局的联合类型（'buji' | 'stay' | 'rooftop'） */
  LiquidationActionCode,
  Order,
  OrderResult,
  Position,
  PositionList,
  PositionSide,
  SettlementList,
  Trade,
  UnlockedAchievement,
  UserProfile,
  UserRole,
} from './model'

// ===========================================================================
// 通用结构
// ===========================================================================
/** 分页元信息（后端 schemas/common.PageMeta） */
export interface PageMeta {
  total: number
  limit: number
  offset: number
  has_more: boolean
}

/** 通用分页响应 Page<T> */
export interface Page<T> {
  items: T[]
  meta: PageMeta
}

/** 通用操作结果（MessageResponse） */
export interface MessageResponse {
  code: string
  message: string
}

/** 分页查询参数（所有列表接口通用；后端 limit ≤ 200） */
export interface PageQuery {
  limit?: number
  offset?: number
}

/** 列表查询参数：可按品种过滤 */
export interface SymbolFilterQuery extends PageQuery {
  symbol?: string
}

/**
 * 统一错误体。
 * `detail` 是 `unknown` 而不是具体类型：不同错误码的 detail 结构不同
 * （如 INSUFFICIENT_MARGIN 是 {required, available}，VALIDATION_ERROR 是 {errors: [...]}）。
 * 需要精确取值时用下面的辅助类型做窄化。
 */
export interface ApiErrorBody {
  code: string
  message: string
  detail?: unknown
}

/** 参数校验错误（VALIDATION_ERROR）的 detail */
export interface ValidationErrorDetail {
  errors: Array<{ field: string; message: string; type: string }>
}

/** 资金类错误（INSUFFICIENT_MARGIN / INSUFFICIENT_BALANCE）的 detail */
export interface FundErrorDetail {
  required?: number | null
  available?: number | null
}

/** 杠杆类错误（LEVERAGE_EXCEEDED）的 detail */
export interface LeverageErrorDetail {
  leverage?: number | null
  allowed_max?: number | null
}

/** 借款类错误（LOAN_LIMIT_EXCEEDED）的 detail */
export interface LoanLimitErrorDetail {
  amount?: number | null
  limit?: number | null
}

// ===========================================================================
// 认证（/api/auth）
// ===========================================================================
export interface RegisterRequest {
  /** 3~32 字符，不能含空格 */
  username: string
  /** 至少 6 位；UTF-8 编码后不得超过 72 字节（bcrypt 上限） */
  password: string
  email?: string | null
}

export interface LoginRequest {
  username: string
  password: string
}

export interface RefreshRequest {
  refresh_token: string
}

export interface LogoutRequest {
  /** 一并传入可同时把 refresh 加入黑名单 */
  refresh_token?: string | null
}

/** 令牌对（TokenPair） */
export interface TokenPair {
  access_token: string
  refresh_token: string
  token_type: string
  /** access 有效秒数 */
  expires_in: number
  /** refresh 有效秒数 */
  refresh_expires_in: number
}

/** 登录 / 注册的响应（注册也复用这个结构，可直接进游戏） */
export interface LoginResponse extends TokenPair {
  user: UserProfile
}

/**
 * 修改密码的响应（POST /api/auth/change-password）。
 *
 * ★ 多出来的两个字段不是「顺便给的」：
 *   · 令牌对：拿到新令牌才能让**当前设备不掉线**（见 api/auth.ts 的说明）
 *   · revoked_others：其它设备的旧登录是否真的失效了。
 *     Redis 不可用时为 false —— 此时必须**如实提示**
 *     「已改密码，但其它设备可能仍是登录状态」，而不是笼统说已安全登出。
 */
export interface ChangePasswordResponse extends TokenPair {
  /** 其它设备的旧登录是否已失效（Redis 不可用时为 false） */
  revoked_others: boolean
  message: string
}

// ===========================================================================
// 交易（/api/trade）
// ===========================================================================
export interface OrderCreateRequest {
  symbol: string
  side: 'buy' | 'sell'
  /** 默认市价 */
  type?: 'market' | 'limit'
  /** 最小 1，超过 1 可带小数 */
  quantity: number
  /** 0~1000；0 视作 1 倍（全额保证金） */
  leverage?: number
  /** 限价单委托价（市价单忽略） */
  price?: number | null
  /** 所属频道；Mode A 不传 */
  channel_id?: number | null
}

export interface CloseRequest {
  position_id: number
  /** 不传或传 null 表示全平该持仓 */
  quantity?: number | null
  reason?: 'manual' | 'liquidated'
}

export interface OrderCancelResponse {
  order_id: number
  status: Order['status']
  message: string
}

export type OrderListResponse = Page<Order>
export type TradeListResponse = Page<Trade>

// ===========================================================================
// 持仓与结算（/api/position）
// ===========================================================================
export type PositionDetailResponse = Position

// ===========================================================================
// 排行榜（/api/leaderboard）
// ===========================================================================
export type LeaderboardScope = 'balance' | 'profit'

// ===========================================================================
// 贷款（/api/loan）
// ===========================================================================
export interface LoanBorrowRequest {
  amount: number
}

export interface LoanRepayRequest {
  amount: number
}

export type LoanRepayResponse = LoanRepayResult

// ===========================================================================
// 成就（/api/achievement）
// ===========================================================================
export type AchievementListResponse = AchievementList
export type UnlockedAchievementListResponse = UnlockedAchievement[]

// ===========================================================================
// 频道（/api/channel）
// ===========================================================================
export interface ChannelCreateRequest {
  name: string
  mode: 'A' | 'B' | 'C'
}

export interface ChannelJoinRequest {
  /** 邀请码大小写不敏感，空格与连字符会被忽略 */
  invite_code: string
}

export interface ChannelListResponse {
  channels: Channel[]
  total: number
}

export interface ChannelPlayersResponse {
  channel_id: number
  players: ChannelPlayer[]
  total: number
  online_count: number
}

export interface ChannelLeaveResponse {
  channel_id: number
  left: boolean
  message: string
}

// ===========================================================================
// 导演控制台（/api/director）
// ===========================================================================
/** 所有导演接口都必带的频道定位 */
export interface DirectorChannelRequest {
  channel_id: number
}

export interface DirectorPriceRequest extends DirectorChannelRequest {
  symbol: string
  price: number
  /** 是否同时平移目标路径（Mode B） */
  shift_path?: boolean
}

export interface DirectorEventRequest extends DirectorChannelRequest {
  event_type: string
  magnitude?: number | null
  symbols?: string[] | null
}

export interface DirectorPinRequest extends DirectorChannelRequest {
  symbols: string[]
  magnitude: number
}

export interface DirectorLiquidateRequest extends DirectorChannelRequest {
  user_id: number
}

/** 改资金属于敏感操作，必须二次验证密码 */
export interface DirectorBalanceRequest extends DirectorChannelRequest {
  user_id: number
  amount: number
  reason?: string | null
  confirm_password: string
}

export interface DirectorAnnounceRequest extends DirectorChannelRequest {
  content: string
  confirm_password?: string | null
}

export interface DirectorKickRequest extends DirectorChannelRequest {
  user_id: number
  reason?: string | null
}

export interface DirectorChannelStateResponse {
  ok: boolean
  channel_id: number
  status: Channel['status']
  can_trade: boolean
  engine_mode?: string | null
  online_count: number
  /** 广播入队成功的连接数 */
  delivered: number
  message: string
}

/** 导演操作日志（DirectorLogOut） */
export interface DirectorLog {
  id: number
  director_id: number
  channel_id?: number | null
  action: string
  detail?: Record<string, unknown> | null
  ip?: string | null
  created_at: string
}

export interface DirectorLogsResponse {
  logs: DirectorLog[]
  total: number
}

// ===========================================================================
// 超级导演后台（/api/admin）
// ===========================================================================
export interface DirectorApplyRequest {
  username: string
  password: string
  reason?: string | null
}

/** 导演申请（**不含 password_hash**，后端 schema 里根本没这个字段） */
export interface DirectorApplication {
  id: number
  username: string
  reason?: string | null
  status: DirectorApplicationStatus
  reviewed_by?: number | null
  reviewed_at?: string | null
  reject_reason?: string | null
  created_user_id?: number | null
  applied_ip?: string | null
  created_at: string
}

export interface DirectorApplicationListResponse {
  applications: DirectorApplication[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export interface DirectorApproveRequest {
  application_id: number
}

export interface DirectorRejectRequest {
  application_id: number
  /** 拒绝理由必填（后端 min_length=1） */
  reason: string
}

export interface DirectorReviewResponse {
  application: DirectorApplication
  message: string
  created_user_id?: number | null
}

/** 后台用户视图（**同时**暴露 frozen 与 banned，便于区分两种冻结） */
export interface AdminUser {
  id: number
  username?: string | null
  role: UserRole
  email?: string | null
  balance: number
  /** 断线自动冻结（WS 维护，重连即解） */
  frozen: boolean
  /** 运营封禁（超级导演手动设置） */
  banned: boolean
  last_login?: string | null
  last_ip?: string | null
  reset_count: number
  created_at: string
}

export interface AdminUserListResponse {
  users: AdminUser[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export interface AdminFreezeRequest {
  /** true 封禁 / false 解封（幂等，不是「翻转」） */
  frozen: boolean
  reason?: string | null
}

export interface AdminFreezeResponse {
  user: AdminUser
  message: string
}

/** 审计日志（AuditLogOut） */
export interface AuditLog {
  id: number
  user_id?: number | null
  action?: string | null
  detail?: Record<string, unknown> | null
  ip?: string | null
  created_at: string
}

export interface AuditLogListResponse {
  logs: AuditLog[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

/** 审计日志查询参数 */
export interface AuditLogQuery extends PageQuery {
  action?: string
  user_id?: number
  /** ISO 8601；带时区会被后端转成 UTC 再比较 */
  start?: string
  end?: string
}

/** 频道总览（超级导演视角，含邀请码与导演名） */
export interface AdminChannel {
  id: number
  name: string
  mode: Channel['mode']
  status: Channel['status']
  invite_code: string
  director_id?: number | null
  director_username?: string | null
  initial_fund: number
  player_count: number
  online_count: number
  created_at: string
  ended_at?: string | null
}

export interface AdminChannelListResponse {
  channels: AdminChannel[]
  total: number
  running_count: number
  online_count: number
}

// ===========================================================================
// 品种（/api/symbols）
// =========================================================================
/**
 * 品种条目（后端 SymbolOut）。
 *
 * ★ initial / sigma 是 JSON **数字**（后端把 Decimal 序列化为 float），
 *   不是字符串。这一点有后端测试逐字钉住（test_api_symbols 的序列化组）。
 */
export interface ApiSymbol {
  /** 品种代码，如 CHN / MAT / CLS1 / PE */
  code: string
  /** 中文名，如「数学」 */
  name: string
  /** subject 科目 / class 班级 */
  type: 'subject' | 'class'
  /** 初始价格 */
  initial: number
  /** 收益率标准差（如 0.0005） */
  sigma: number
  /**
   * ★ 科目**当前均分**（考试后会变）；班级为 null。
   *
   * 旧后端没有这个字段 → undefined。统一用 `?? initial * 10` 兜底。
   */
  current_average?: number | null
  /**
   * ★ 班级**当前平均总分**（考试后会变）；科目为 null。
   *
   * 班级价格 = initial × (current_total ÷ 初始总分)。
   */
  current_total?: number | null
}

/**
 * 品种列表响应（后端 SymbolListResponse）。
 *
 * 后端用对象包一层而不是裸数组，与项目其它列表接口一致。
 * `type` 字段是**筛选条件的回显**（未筛选为 null）。
 */
export interface SymbolListResponse {
  symbols: ApiSymbol[]
  total: number
  type?: 'subject' | 'class' | null
}

/** 品种列表查询参数 */
export interface SymbolQuery {
  /** 按类型筛选；不传则返回全部 11 个 */
  type?: 'subject' | 'class'
}

// ===========================================================================
// 行情（K 线）/api/market/klines
// ===========================================================================
/**
 * 单根 K 线（后端 KlineBarOut）。
 *
 * ★★ `time` 是 **秒**，不是毫秒 ★★
 *   Lightweight Charts 的 UTCTimestamp 单位是秒，后端 `to_lightweight_bars()`
 *   已经把毫秒除了 1000。本系统其它地方（WS 信封 timestamp、ticks 表）一律是毫秒，
 *   因此这里是**唯一的秒**边界。
 *   前端常见的错误写法：`new Date(bar.time)`（会把秒当毫秒 → 1970 年）、
 *   `bar.time * 1000` 之后再传给图表（图表会画到 5 万年后）。
 *   传给图表时**原样传**，需要格式化时间时用 `dayjs(bar.time * 1000)`。
 *
 * 四个价格都是 number（后端已从 Decimal 转成 float，因为 canvas 只能吃 number）。
 */
export interface KlineBar {
  /** 时间桶起点，**秒**级 UTC */
  time: number
  open: number
  high: number
  low: number
  close: number
}

/** 后端 K 线周期（与 services/market.KLINE_PERIODS 的键一致） */
export type KlinePeriod = '1m' | '5m' | '15m' | '30m' | '1h' | '4h' | '1d'

/** K 线列表响应（KlineListResponse） */
export interface KlineListResponse {
  symbol: string
  /** 实际返回的周期（回显请求值） */
  period: KlinePeriod
  /** 按时间**升序**；最后一个元素是尚未收线的当前 K 线 */
  bars: KlineBar[]
  total: number
  /** 服务端落库的基础周期（'1m'）；长周期是现场聚合出来的 */
  base_period: string
}

/** K 线查询参数 */
export interface KlineQuery {
  symbol: string
  period?: KlinePeriod
  /** 返回根数上限（1~1500） */
  limit?: number
}

/**
 * 下一次事件触发时刻（后端 EventScheduleResponse，`GET /api/market/schedule`）。
 *
 * ★★ 单位是 **毫秒**（与 WS 信封 timestamp / ticks 表同一口径）★★
 *   与本文件上面的 `KlineBar.time`（**秒**）完全不同 —— 两者都在“行情”范畴里，
 *   弄混了会得到一个 1970 年或 5 万年后的时间。
 *   前端只需 `value - Date.now()` 就是剩余毫秒。
 *
 * ★ **没有 black_swan**：黑天鹅是“每 600s 掷 1% 骰子”，
 *   给出倒计时等于把它变成可预判事件（后端的 SCHEDULE_EVENT_TYPES 也已排除）。
 */
export interface EventSchedule {
  quiz: number
  monthly: number
  final: number
  adaptive: number
}

// ===========================================================================
// 交易规则（/api/trade/rules）
// =========================================================================
/**
 * 一个杠杆档位：纯资金 ≥ threshold 时，最高可用 max_leverage 倍。
 *
 * ★ 它是**后端业务规则的真源**（services/trade.LEVERAGE_TIERS 的投影）。
 *   前端只用它做展示（如「下一档还差多少」），**绝不自己判断档位后果**。
 */
export interface LeverageTier {
  /** 该档位的纯资金下限（含） */
  threshold: number
  /** 该档位允许的最高杠杆倍数 */
  max_leverage: number
}

/**
 * 维持保证金率（爆仓线）档位 —— A145 按杠杆分档。
 *
 * ★ 由后端下发（/api/trade/rules 的 maintenance_margins），前端**不自建表**：
 *   这是会被改的业务规则，前端再实现一遍就会出现
 *   「界面说 1%、实际按 0.5% 强平」这种两边都不报错的分歧。
 */
export interface MaintenanceMarginTier {
  /** 该档适用杠杆下限（含）；0 已被后端归一到 1 */
  min_leverage: number
  /** 该档适用杠杆上限（含）；null = 该杠杆及以上 */
  max_leverage: number | null
  /** 维持保证金率（小数比率，如 0.001 = 0.10%） */
  rate: number
}

/**
 * 交易规则与当前账户的杠杆上限（TradeRulesResponse）。
 *
 * ★★ 为什么这些值必须来自后端，而不是前端用余额算 ★★
 *   1) 纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈，需要跨账户/贷款/持仓三个模块；
 *   2) 「按纯资金分档」是一条**有后端单测覆盖的业务规则**。
 *      前端若再实现一遍，一旦两边不一致就会出现
 *      「滑块让选 500 倍、提交却被拒」这种最难向玩家解释的现象。
 *
 * ⚠️ 一个真实存在的体验陷阱（已在实测中复现，前端必须处理）：
 *   下单会扣保证金与手续费 → 余额下降 → **纯资金可能跌破档位门槛**
 *   → 下次刷新时 leverage_max 会变小。
 *   实测：新账号纯资金 100,000（500 倍档），下一笔 100 手 @500x 的单
 *   （保证金 1.62 + 手续费 0.081）后，纯资金变为 99,998.299，
 *   跌破 10 万门槛 → **杠杆上限直接降到 100 倍**。
 *   这是设计文档明确的规则（「纯资金降到门槛以下，杠杆上限立刻降，但已有高杠杆持仓不动」），
 *   不是 bug。因此前端必须在「上限变小」时**主动夹取滑块值并告知原因**，
 *   否则玩家会看到滑块突然只能拖到 100 而毫无提示。
 */
export interface TradeRules {
  // ---- 账户状态（纯资金及其算式）----
  /** 纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈；杠杆上限按它分档 */
  pure_capital: number
  /** 账户余额（纯资金算式的第一项） */
  balance: number
  /** 总欠款 = 剩余贷款本金 + 未付利息 */
  total_debt: number
  /**
   * 未平仓持仓的浮动盈亏合计（正为盈、负为亏）。
   * 注意算式里是**减**浮盈：盈利视作不可再放大敞口的收益。
   */
  floating_pnl: number

  // ---- 杠杆 ----
  /** 杠杆下限（恒为 0；0 表示不加杠杆 = 全额保证金） */
  leverage_min: number
  /** 当前纯资金允许的最高杠杆（按档位算出） */
  leverage_max: number
  /** 完整档位表（按纯资金从高到低） */
  leverage_tiers: LeverageTier[]

  // ---- 其它下单参数 ----
  /** 手续费率（成交金额的比例），如 0.0001 = 0.01% */
  fee_rate: number
  /**
   * 维持保证金率（爆仓线）—— **高杠杆档（101~1000 倍）**的值，
   * 同时是改制前旧持仓沿用的旧口径。如 0.005 = 0.5%
   *
   * ⚠️ 不要用它去判断“某个杠杆/某笔持仓”的门槛 —— 自 A145 起门槛按杠杆分档，
   *    请用 `maintenance_margins` 或 `positionStore.maintenanceMarginFor(leverage)`。
   *    直接用它会在低杠杆下静默偏高（把 0.10% 当成 0.50%，差 5 倍）。
   */
  maintenance_margin: number
  /**
   * 完整的维持保证金率分档表（低 → 高）。
   * `max_leverage = null` 表示“该杠杆及以上”。
   * 兼容说明：旧后端没有这个字段 → 前端回退到常量表（constants.MAINTENANCE_MARGIN_TIERS）。
   */
  maintenance_margins?: MaintenanceMarginTier[]
  /** 最小下单手数（1 手 = 1 币） */
  min_quantity: number
  /** 限价单有效期（秒），当前 180（3 分钟） */
  limit_order_ttl_s: number
  /** 杠杆填 0 时实际参与保证金计算的有效杠杆（= 1） */
  zero_leverage_effective: number
}

/**
 * 平仓请求体 —— **已在上方「交易（/api/trade）」区定义**（CloseRequest）。
 * 此处不再重复声明。
 *
 * ⚠️ 踩过的坑：我第一版在这里又写了一遍 `interface CloseRequest`，
 *    TS 报 `TS2717: Subsequent property declarations must have the same type`
 *    —— 同一模块内同名 interface 会**合并**，字段类型不一致就报错。
 *    这类错误信息指向的是「后一个声明」，很容易让人以为是新代码写错了，
 *    实际是重复定义。
 */

// ===========================================================================
// 账号重置（/api/account/reset）
// =========================================================================
/** 重置时顺带解锁的成就 */
export interface ResetUnlockedAchievement {
  code: string
  name: string
  description?: string | null
}

/**
 * 账号重置结果（AccountResetResponse）。
 *
 * ★ 为什么后端要返回这么多明细
 *   「重新开始」是玩家情绪最强的时刻（刚上天台）。只回一句「已重置」
 *   会让人不知道自己到底被清掉了什么。把清除的持仓数、结清的贷款数、
 *   免掉的欠款都返回，前端才能做出有交代的画面。
 */
export interface AccountResetResponse {
  user_id: number
  /** 重置前余额（⚠️ 可能为**负数**：穿仓后余额就是负的） */
  balance_before: number
  /** 重置后余额（= 初始资金 100000） */
  balance_after: number
  /** 这是第几次重置（累加后的值） */
  reset_count: number
  /** 被清除的未平仓持仓数 */
  closed_positions: number
  /** 被取消的挂单数 */
  cancelled_orders: number
  /** 被结清的贷款笔数 */
  cleared_loans: number
  /** 被免掉的欠款合计（本金 + 利息） */
  waived_debt: number
  /** 本次解锁的成就（可空） */
  unlocked: ResetUnlockedAchievement[]
  // ---- 本轮结局（★ 重置**前**的判定，见 EndingModal）----
  /** 本轮结局代码 */
  outcome_code: OutcomeCode
  /** 结局按钮文案（如「离开鹏城实验，前往布吉中学」） */
  outcome_label: string
  /** 判定时的总资产（= 重置前余额） */
  outcome_assets: number
  /** 判定时的总欠款（本金 + 利息） */
  outcome_debt: number
  /** 是否资不抵债（assets < debt） */
  outcome_insolvent: boolean
  message: string
}

/**
 * 本轮结局的联合类型
 *
 * ★ 为什么不重新写一遍 'buji' | 'stay' | 'rooftop'：
 *   同一组字面量在 model.ts 已经有 `LiquidationActionCode`。
 *   再声明一个同形状的类型，两处将来会分别演进
 *   （而且 TypeScript 对**同模块内同名 interface** 会静默合并，
 *     对同名 type 则报 TS2300 —— 曾经的 F 系列问题就是这么来的）。
 *   所以直接别名过去：一处定义，两处使用。
 */
export type OutcomeCode = LiquidationActionCode

/**
 * 本轮结局预览（GET /api/account/outcome）—— **只读，不重置**。
 *
 * ★ 为什么前端不自己算结局
 *   判定树是「余额 vs 欠款（本金 + 利息）」外加「还完是否正好归零」，
 *   真源在后端 services/liquidation.py。前端重算 = 第二个真源，
 *   后端一改就会出现「弹窗说去布吉、实际是上天台」这种**不报错**的不一致。
 */
export interface AccountOutcomeResponse {
  /** 结局代码：buji / stay / rooftop */
  code: OutcomeCode
  /** 结局按钮文案（与强平弹窗同一套文案表） */
  label: string
  /** 当前总资产（= 余额，可能为负） */
  total_assets: number
  /** 当前总欠款（本金 + 利息，无贷款时为 0） */
  total_debt: number
  /** 是否资不抵债（assets < debt） */
  is_insolvent: boolean
  /** 当前余额 */
  balance: number
  /** 若立刻还清全部欠款后的余额（负数 = 还不清） */
  net_after_repay: number
  /** 当前是否允许重置（唯一禁止原因：账号被封禁） */
  can_reset: boolean
}

// ===========================================================================
// 重新导出（让调用方只需 import from '@/types'）
// ===========================================================================
export type {
  Achievement,
  Channel,
  ChannelPlay,
  ChannelPlayer,
  CloseAllResult,
  CloseResult,
  Leaderboard,
  Loan,
  LoanRepayResult,
  /** 贷款状态的**响应模型**（注意与表示状态的联合类型 `LoanStatus` 区分） */
  LoanStatusResponse,
  Order,
  OrderResult,
  Position,
  PositionList,
  PositionSide,
  SettlementList,
  Trade,
  UserProfile,
  UserRole,
}

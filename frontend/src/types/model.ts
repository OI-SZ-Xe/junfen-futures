/**
 * 文件路径: frontend/src/types/model.ts
 * 用途: 领域模型与枚举 —— 与后端 SQLAlchemy 模型 / Pydantic schema 一一对应。
 *
 * 对齐来源（改前端类型前请先核对这三处，避免「前端以为的类型」和「后端真发的类型」不一致）
 * ------------------------------------------------------------------
 *   · 枚举取值      → backend/app/models/base.py（UserRole / OrderSide / ...）
 *   · 响应字段与可空 → backend/app/schemas/*.py
 *   · 品种表        → backend/app/services/engine/symbols.py 的 SYMBOLS
 *
 * ★ 金额与数量一律是 number，不是 string ★
 *   后端 schemas/common.py 里 Money 用 PlainSerializer(float) 把 Decimal 序列化成
 *   **JSON 数字**（例如 8.1000 → 8.1）。这是刻意的：ECharts / Lightweight Charts
 *   需要数字才能直接参与运算。
 *   ⚠️ 反向注意：正因为输出是 float，前端**不要**拿它做「必须分毫不差」的累加
 *      （例如自己算总保证金再和余额比较）。这类判断一律以后端返回为准。
 *
 * ★ 枚举用字符串字面量联合类型，而不是 TS enum ★
 *   后端返回的就是 "buy" / "long" 这类字符串；用联合类型可以：
 *     · 在 switch 里获得穷尽性检查（配 assertNever）
 *     · 免去 enum 在 JSON 往返时的额外转换
 */

// ===========================================================================
// 枚举（值必须与 backend/app/models/base.py 完全一致）
// ===========================================================================

/** 用户角色 */
export type UserRole = 'player' | 'director' | 'super_director'

/** 频道模式：A 纯随机沙盒 / B 导演趋势+扰动 / C 导演全手动 */
export type ChannelMode = 'A' | 'B' | 'C'

/** 频道状态：waiting → running ⇄ paused → ended */
export type ChannelStatus = 'waiting' | 'running' | 'paused' | 'ended'

/** 频道内角色：交易者 / 观察者（观察者不能下单） */
export type ChannelMemberRole = 'trader' | 'spectator'

/** 订单方向（下单时用 buy/sell） */
export type OrderSide = 'buy' | 'sell'

/** 订单类型 */
export type OrderType = 'market' | 'limit'

/** 订单状态 */
export type OrderStatus = 'pending' | 'filled' | 'cancelled' | 'expired'

/** 持仓方向（注意：与下单方向不同，持仓用 long/short） */
export type PositionSide = 'long' | 'short'

/** 持仓状态 */
export type PositionStatus = 'open' | 'closed'

/** 贷款状态 */
export type LoanStatus = 'active' | 'repaid'

/** 平仓原因：手动 / 强平 */
export type SettlementReason = 'manual' | 'liquidated'

/** 事件类型（与后端 EventType 一致） */
export type EventType = 'quiz' | 'monthly' | 'final' | 'adaptive' | 'black_swan'

/** 爆仓后去向 */
export type RooftopReason = 'liquidation_insufficient'

/** 导演申请审批状态 */
export type DirectorApplicationStatus = 'pending' | 'approved' | 'rejected'

/** 爆仓后去向按钮（后端 CloseResult/LiquidationOut 的 action_code） */
export type LiquidationActionCode = 'buji' | 'stay' | 'rooftop'

// ===========================================================================
// 品种
// ===========================================================================
/** 品种类别：科目（8 个）/ 班级（3 个） */
export type SymbolType = 'subject' | 'class'

/** 品种静态信息（来自后端 engine/symbols.py 的 SYMBOLS） */
export interface SymbolInfo {
  /** 品种代码，如 MAT / CLS1 */
  code: string
  /** 中文名，如「数学」 */
  name: string
  /** 初始价 */
  initial: number
  /** 类别 */
  type: SymbolType
  /** 每 tick 波动标准差（如 0.0005 = 0.05%） */
  sigma: number
  /**
   * ★ **当前分数**（科目 = 当前均分；班级 = 当前平均总分）。
   *
   * 来源：`/api/symbols` 的 current_average / current_total。
   * ⚠️ 它会在**考试时变化**，因此界面应当优先读实时帧
   *   （`marketStore.averageOf()`），本字段是“接口缓存的那一份”。
   */
  impliedAverage?: number | null
}

// ===========================================================================
// 用户与认证
// ===========================================================================
/** 用户公开信息（UserPublic） */
export interface UserPublic {
  id: number
  /** 匿名玩家为 null */
  username: string | null
  role: UserRole
  email?: string | null
  balance: number
  /** 断线超 30 秒被自动冻结（重连即解） */
  frozen: boolean
  created_at: string
}

/** 当前登录用户（UserProfile = UserPublic + 个人字段） */
export interface UserProfile extends UserPublic {
  last_login?: string | null
  last_ip?: string | null
  /** 账号重置次数（成就系统用） */
  reset_count: number
  /**
   * 统计起点（最近一次重置时间）；null = 从未重置。
   *
   * ★ 后端用它把**盈利榜**清零（只统计此刻之后的结算单），
   *   前端用它把**资金曲线**对齐到同一口径 ——
   *   否则会出现「盈利榜是 0、资金曲线却还在往上爬」这种自相矛盾的画面。
   *   结算单本身**不会**被删除（成就与战绩统计需要它）。
   *
   * ⚠️ 这是**无时区的 UTC 字符串**（后端 DateTime 列不存时区），
   *    解析时需补 Z（见 utils/assetCurve.parseServerTime 的说明）。
   */
  stats_reset_at?: string | null
  /** 运营封禁（超级导演手动设置；与 frozen 不同，需人工解封） */
  banned: boolean
  is_director: boolean
  is_super_director: boolean
  is_anonymous: boolean
}

// ===========================================================================
// 交易
// ===========================================================================
/** 订单（OrderOut） */
export interface Order {
  id: number
  user_id: number
  /** Mode A 为 null */
  channel_id?: number | null
  symbol: string
  side: OrderSide
  type: OrderType
  /** 委托价；市价单为 null */
  price?: number | null
  quantity: number
  leverage: number
  status: OrderStatus
  created_at: string
  filled_at?: string | null
  cancelled_at?: string | null
  /** 限价单过期时间（创建 + 3 分钟） */
  expires_at?: string | null
}

/** 成交记录（TradeOut） */
export interface Trade {
  id: number
  order_id: number
  user_id: number
  channel_id?: number | null
  symbol: string
  side: OrderSide
  price: number
  quantity: number
  fee: number
  created_at: string
}

/** 下单结果（OrderResultOut） */
export interface OrderResult {
  order_id: number
  symbol: string
  side: OrderSide
  type: OrderType
  status: OrderStatus
  /** 成交价（市价）/ 委托价（限价） */
  price: number
  quantity: number
  /** 请求的杠杆 */
  leverage: number
  /** 实际参与计算的杠杆（0 视作 1） */
  effective_leverage: number
  /** 占用保证金 = 价格 × 数量 ÷ 有效杠杆 */
  margin: number
  /** 手续费 = 成交金额 × 0.01% */
  fee: number
  /** 本次所需资金 = 保证金 + 手续费 */
  required: number
  /** 是否已成交（限价挂单时为 false） */
  is_filled: boolean
  position_id?: number | null
  trade_id?: number | null
  expires_at?: string | null
  message: string
}

/** 平仓结果（CloseResultOut） */
export interface CloseResult {
  position_id?: number | null
  symbol: string
  /** 持仓方向（long/short） */
  side: PositionSide
  quantity: number
  open_price: number
  close_price: number
  /** 已实现盈亏（不含手续费） */
  pnl: number
  fee: number
  released_margin: number
  remaining_quantity: number
  is_full_close: boolean
  reason: SettlementReason
}

/** 全平结果（CloseAllResponse） */
export interface CloseAllResult {
  closed: CloseResult[]
  closed_count: number
  total_pnl: number
  total_fee: number
  released_margin: number
  balance_after: number
  message: string
}

/** 强平结果（LiquidationOut） */
export interface LiquidationResult {
  triggered: boolean
  margin_ratio_before?: number | null
  margin_ratio_after?: number | null
  closed: CloseResult[]
  remaining_count: number
  balance_after: number
  total_pnl: number
  total_fee: number
  /** 强平后是否资不抵债（余额为负） */
  is_insolvent: boolean
  /** 爆仓后去向：buji / stay / rooftop */
  action_code?: LiquidationActionCode | null
  /** 去向按钮文案 */
  action_label?: string | null
}

// ===========================================================================
// 持仓与结算
// ===========================================================================
/** 持仓（PositionOut = 数据库字段 + 实时计算字段） */
export interface Position {
  id: number
  user_id: number
  channel_id?: number | null
  symbol: string
  side: PositionSide
  quantity: number
  entry_price: number
  leverage: number
  margin: number
  /**
   * 开仓时**锁定**的维持保证金率（爆仓线）—— A145 按杠杆分档。
   *
   * · 有值 → 这笔的爆仓线就是它（1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%）
   * · null → 改制前的旧持仓，按旧规则 0.5%（与后端 position_maintenance_margin 同语义）
   *
   * ⚠️ 不要用全局默认 0.5% 给每笔持仓着色 —— 1 倍持仓的门槛是 0.10%，
   *    会把它显示成“离爆仓还很远”
   */
  maintenance_margin_rate?: number | null
  status: PositionStatus
  opened_at: string
  closed_at?: string | null

  /**
   * 所属 AI 策略 ID（2026-10-16）。
   *
   * · null / undefined → **玩家手动仓**（可以手动平仓）
   * · 数字           → **AI 策略仓**（持仓页单独分组、**禁止手动平仓**）
   *
   * ★★ 为什么这个字段必须由后端下发（不能在前端推导）：
   *   策略仓与手动仓在其它字段上可能完全一样（同品种、1 倍杠杆、相近时间），
   *   推不出来。若一律当手动仓，玩家就能平掉 AI 的仓 ——
   *   而 AI 下一分钟还在按“我有仓”算信号，于是它会在错误的假设上继续操作。
   */
  strategy_id?: number | null

  // ---- 实时计算（随行情变化，后端每次查询时算）----
  current_price: number
  /** 浮动盈亏（不含手续费） */
  unrealized_pnl: number
  /** 浮盈 ÷ 占用保证金；保证金为 0 时为 null */
  roe?: number | null
  /** 名义价值 = 当前价 × 数量 */
  notional: number
}

/** 持仓列表（PositionListResponse，含账户汇总） */
export interface PositionList {
  items: Position[]
  count: number
  total_margin: number
  total_unrealized_pnl: number
  balance: number
  /** 账户权益（净值）= 可用余额 + 占用保证金 + 浮动盈亏 */
  account_equity: number
  /** 保证金率；无持仓时为 null（后端把 Infinity 转成了 null） */
  margin_ratio?: number | null
}

/** 结算单（SettlementOut；账号重置后部分字段为 null） */
export interface Settlement {
  id: number
  position_id?: number | null
  channel_id?: number | null
  symbol?: string | null
  side?: PositionSide | null
  open_price?: number | null
  close_price?: number | null
  quantity?: number | null
  /** 已实现盈亏（不含手续费） */
  pnl?: number | null
  fee?: number | null
  /** 净盈亏 = pnl − fee */
  net_pnl?: number | null
  reason?: SettlementReason | null
  settled_at: string
}

/** 结算列表（SettlementListResponse） */
export interface SettlementList {
  items: Settlement[]
  count: number
  total_pnl: number
  total_fee: number
  win_count: number
  loss_count: number
  win_rate?: number | null
  /**
   * 强平笔数（reason=liquidated）—— 即**生涯爆仓次数**。
   *
   * ⚠️ 重置账号**不会**让它归零：结算单是刻意保留的（成就与战绩统计需要），
   *    因此界面必须标注「生涯累计」。玩家会自然地以为「重新开始了就清零」，
   *    不标注就会被当成 bug。
   */
  liquidated_count: number
}

/** 结算单查询参数（GET /api/position/settlements） */
export interface SettlementQuery {
  /** 按品种过滤 */
  symbol?: string
  limit?: number
  offset?: number
}

// ===========================================================================
// 贷款
// ===========================================================================
/** 贷款（LoanOut） */
export interface Loan {
  id: number
  user_id: number
  /** 原始本金 */
  principal: number
  /** 剩余未还本金 */
  remaining: number
  /** 累计未付利息 */
  interest: number
  /** 总欠款 = 剩余本金 + 未付利息 */
  total_debt: number
  borrowed_at: string
  /** 应还期限（大额借款为借款 + 1 小时） */
  due_at?: string | null
  repaid_at?: string | null
  status: LoanStatus
}

/** 贷款状态（LoanStatusResponse，含规则参数供前端展示） */
/**
 * 贷款状态的**响应模型**（LoanStatusResponse）。
 *
 * ⚠️ 命名上的坑：本文件里有一个表示「贷款状态取值」的联合类型 `LoanStatus`（'active' | 'repaid'），
 *    与这个响应体是两个东西。之前两者同名会让 TS 报 TS2300 Duplicate identifier，
 *    因此响应体改名带上 Response 后缀，与后端 schemas/loan.py 的类名保持一致。
 */
export interface LoanStatusResponse {
  has_loan: boolean
  loan?: Loan | null
  /** 按当前时间重算出的应付利息 */
  accrued_interest: number
  total_debt: number
  due_at?: string | null
  is_overdue: boolean
  /** 距离逾期还剩多少秒；无期限时为 null */
  seconds_left?: number | null
  max_amount: number
  interest_rate: number
  interest_interval_s: number
  due_threshold: number
  due_seconds: number
}

/** 还款结果（LoanRepayResponse） */
export interface LoanRepayResult {
  loan: Loan
  paid_principal: number
  paid_interest: number
  balance_after: number
  is_cleared: boolean
  message: string
}

// ===========================================================================
// 频道
// ===========================================================================
/** 频道（导演视角，含邀请码） */
export interface Channel {
  id: number
  name: string
  mode: ChannelMode
  status: ChannelStatus
  invite_code: string
  director_id?: number | null
  initial_fund: number
  player_count: number
  online_count: number
  created_at: string
  ended_at?: string | null
}

/** 频道（玩家视角，**不含邀请码**） */
export interface ChannelPlay {
  id: number
  name: string
  mode: ChannelMode
  status: ChannelStatus
  initial_fund: number
  player_count: number
  online_count: number
  /** 当前是否允许交易（status === 'running'） */
  can_trade: boolean
  /** 我在本频道的角色；非成员为 null */
  member_role?: ChannelMemberRole | null
  created_at: string
  ended_at?: string | null
}

/** 频道内玩家（导演视角） */
export interface ChannelPlayer {
  user_id: number
  username?: string | null
  role: ChannelMemberRole
  balance: number
  /** 账户权益（净值）= 可用余额 + 占用保证金 + 浮动盈亏 */
  equity: number
  unrealized_pnl: number
  margin_used: number
  position_count: number
  is_online: boolean
  /** 是否被断线冻结 */
  frozen: boolean
  joined_at: string
}

/** 频道玩家列表（ChannelPlayersResponse） */
export interface ChannelPlayers {
  channel_id: number
  players: ChannelPlayer[]
  /** 玩家总数（含离线） */
  total: number
  online_count: number
}

/**
 * 我在某个频道的账户（ChannelAccountOut）—— 对应 `GET /api/channel/{id}/my_account`。
 *
 * ★★ 与 `PositionList`（大厅账户汇总）的字段名很像，但读的是**两个完全不同的钱包**：
 *     · `/api/position/list`            → `users.balance` + Mode A 持仓
 *     · `/api/channel/{id}/my_account`  → `channel_accounts.balance` + 本频道持仓
 *   频道页必须用后者；用前者会显示大厅的余额（而玩家明明在频道里）。
 *
 * ⚠️ 因此在频道页给玩家看余额时，**一律从这一支取初值**，
 *    再叠加频道 WS 的 player_update（那种推送已带 `channel_id`，见 stores/game.ts）。
 */
export interface ChannelAccount {
  /** 频道 ID（用于前端校验“这份数据确实是这个频道的”，防串页） */
  channel_id: number
  /** 频道内可用余额（初始值 = 频道初始资金） */
  balance: number
  /** 频道账户是否冻结（仅展示/会话状态，不禁止交易；当前后端无写入方） */
  frozen: boolean
  /** 频道内账户权益 = 频道余额 + 占用保证金 + 浮动盈亏 */
  equity: number
  /** 本频道占用保证金合计 */
  margin_used: number
  /** 本频道未平仓浮动盈亏合计 */
  unrealized_pnl: number
  /** 本频道未平仓持仓数 */
  position_count: number
  /** 本频道保证金率；无持仓时为 null（后端把 Infinity 转成了 null） */
  margin_ratio?: number | null
  /** 频道初始资金（展示“本场起点”用） */
  initial_fund: number
}

/** 离开频道的结果（ChannelLeaveResponse） */
export interface ChannelLeaveResult {
  ok: boolean
  channel_id: number
  /** 被平掉的持仓笔数（离开会平掉本频道全部持仓） */
  closed_count: number
  total_pnl: number
  total_fee: number
  balance_after: number
  message: string
}

// ===========================================================================
// 新闻（本轮新增：此前只有写入方与 WS 推送，没有读取接口）
// ===========================================================================
/**
 * 一条新闻（NewsOut）。
 *
 * ⚠️ `ts` 是 **epoch 毫秒**（与全系统 tick / WS 信封一致）。
 *    本项目唯一的「秒」边界是 K 线的 `time`（轻量图表要求），
 *    新闻不是 —— 两者不要混用。
 */
export interface NewsItemModel {
  id: number
  /** 所属频道；null 表示 Mode A 全局新闻 */
  channel_id?: number | null
  content: string
  symbol?: string | null
  /** system / event / director 等（自由文本，后端不做枚举校验） */
  source?: string | null
  ts: number
}

/** 频道新闻列表（NewsListResponse） */
export interface ChannelNewsList {
  items: NewsItemModel[]
  count: number
  channel_id: number
  /** 该频道新闻总数（不受 limit 影响） */
  total?: number | null
}

// ===========================================================================
// 排行榜与成就
// ===========================================================================
/** 排行榜条目 */
export interface LeaderboardEntry {
  rank: number
  user_id: number
  username?: string | null
  /** 展示名（匿名玩家统一为「匿名玩家」） */
  display_name: string
  role: UserRole
  value: number
  is_me: boolean
}

/** 排行榜（scope: balance 资金 / profit 盈利） */
export interface Leaderboard {
  scope: 'balance' | 'profit'
  items: LeaderboardEntry[]
  count: number
  me?: LeaderboardEntry | null
  updated_at_ms?: number | null
}

/** 成就（AchievementOut） */
export interface Achievement {
  /** 前端按 code 分支，不要依赖 name 文案 */
  code: string
  name: string
  description?: string | null
  hidden: boolean
  unlocked: boolean
  /**
   * 解锁条件（**后端翻译好的中文**，如「第一次爆仓时解锁」）。
   *
   * ★ 后端仍然**不下发原始 trigger**（那是判定用数据，会把玩梗成就剧透光）。
   *   下发的只是一句话 —— 文案真源在后端 `services/achievement_condition.py`，
   *   前端**只做展示**，不参与任何判定（否则就是第二套规则，会漂移）。
   *
   * ⚠️ 为 null 的唯一情形：**未解锁的隐藏成就**（那种成就不出现在列表里，
   *    该值只在下游有别的入口时才可能被看到）—— 此时界面显示「???」，
   *    不编造、不猜测。旧后端（没有这个字段）返回 undefined，同样显示「???」。
   */
  condition_text?: string | null
}

/** 已解锁成就 */
export interface UnlockedAchievement {
  code: string
  name: string
  description?: string | null
  unlocked_at: string
  /** 解锁条件（后端翻译好的中文）；已解锁成就必定有值（含隐藏成就） */
  condition_text?: string | null
}

/** 成就列表 */
export interface AchievementList {
  items: Achievement[]
  total: number
  unlocked_count: number
  /** 尚未解锁的隐藏成就数量（前端显示「?」占位） */
  locked_hidden_count: number
}

// ===========================================================================
// 币种显示（Mode A 全局频道 id = 0，与后端 ws/deps.GLOBAL_CHANNEL_ID 一致）
// ===========================================================================
export const GLOBAL_CHANNEL_ID = 0

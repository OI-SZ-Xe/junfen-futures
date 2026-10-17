/**
 * 文件路径: frontend/src/types/ws.ts
 * 用途: WebSocket 消息协议类型 —— 与 backend/app/schemas/ws.py 严格对应。
 *
 * 协议来源: 设计文档 15.2 / 15.3（后端 schemas/ws.py 里已标注「原文照抄」）。
 *
 * 信封格式
 * ------------------------------------------------------------------
 *   { "type": "tick", "channel_id": 0, "timestamp": 1780000000000, "data": { ... } }
 *
 *   · timestamp 单位是 **epoch 毫秒**（后端决策 W1 —— 曾写作 D1，与第十章的 D1 撞号，已统一）。
 *     ⚠️ 不要与 JS 的 `Date.now()` 混用又当成秒 —— 本系统全链路统一毫秒。
 *   · channel_id = 0 表示「Mode A 全局频道」（后端 ws/deps.GLOBAL_CHANNEL_ID）。
 *   · 后端补充了 6 个文档未定义但运行必需的类型（connected/snapshot/pong/
 *     subscribed/error），它们都是**增量**的：前端不认识某个 type 时忽略即可
 *     （所有消息都带 type，天然可扩展）。
 */

import type { Position } from './model'

// ===========================================================================
// 消息类型
// ===========================================================================
/** 全部消息类型（与后端 WsMessageType 的取值一一对应） */
export type WsMessageType =
  // ---- 文档 15.3 定义 ----
  | 'tick' //            行情推送    {prices: {symbol: price}}
  | 'event' //           事件触发    {event_type, symbols, magnitude, description}
  | 'news' //            新闻推送    {content, symbol, source}
  | 'player_update' //   玩家状态    {user_id, balance, positions}
  | 'liquidation' //     强平通知    {user_id, total_loss, reason}
  | 'announcement' //    导演公告    {content}
  | 'channel_status' //  频道状态    {status}
  | 'trade' //           C→S 交易请求（后端会拒绝并指向 REST，见下方说明）
  | 'trade_result' //    交易结果    {success, order_id, message}
  | 'achievement' //     成就解锁    {code, name, description}
  | 'price_set' //       导演改价    {symbol, price}
  // ---- 行情熔断（2026-10-13，后端 2026-10-13 新增）----
  | 'circuit_breaker' // 熔断状态变更 {symbol, locked_until, ...} / 解除 {symbol, released:true}
  // ---- 事件倒计时（2026-10-16）----
  | 'schedule_update' // 下一次事件时刻 {quiz, monthly, final, adaptive}（平铺，单位毫秒）
  // ---- 后端补充的系统消息 ----
  | 'connected' //       连接就绪
  | 'snapshot' //        首屏行情快照
  | 'pong' //            心跳回应
  | 'subscribed' //      订阅确认
  | 'error' //           非致命错误（不关连接）

/**
 * 支持的消息类型清单（运行时用）。
 *
 * 为什么保留一份运行时数组：TS 的联合类型在编译后就不存在了，
 * 但 websocket.ts 需要「按 type 分发」并在收到未知类型时给出可读告警。
 * 用 `satisfies` 保证这份清单与上面的联合类型**不脱节**（漏一个会编译报错）。
 */
export const WS_MESSAGE_TYPES = [
  'tick',
  'event',
  'news',
  'player_update',
  'liquidation',
  'announcement',
  'channel_status',
  'trade',
  'trade_result',
  'achievement',
  'price_set',
  // ★ 熔断必须加进这份运行时清单：
  //   websocket.ts 用 `WS_MESSAGE_TYPES.includes(type)` 判断“是不是已知类型”，
  //   漏了它 → 收到熔断消息会走「未知类型」分支（打告警且**不处理**）——
  //   而 TS 类型是编译后不存在的，所以漏掉这里不会有任何编译错误（静默）。
  'circuit_breaker',
  // ★ 同理：漏了这一行 → 收到 schedule_update 会走「未知类型」分支
  //   （打告警且**不处理**）→ 倒计时在事件触发后停在 00:00 不重置。
  //   而 TS 类型是编译后不存在的，所以漏掉这里不会有任何编译错误（静默）。
  'schedule_update',
  'connected',
  'snapshot',
  'pong',
  'subscribed',
  'error',
] as const satisfies readonly WsMessageType[]

// ===========================================================================
// 信封
// ===========================================================================
/** 服务端 → 客户端的统一信封 */
export interface WsEnvelope<T extends WsMessageType = WsMessageType, D = unknown> {
  type: T
  /** 0 表示 Mode A 全局频道 */
  channel_id: number
  /** epoch 毫秒 */
  timestamp: number
  data: D
}

/** 客户端 → 服务端的消息（后端只认 ping / subscribe / unsubscribe） */
export interface WsClientMessage {
  type: 'ping' | 'subscribe' | 'unsubscribe'
  data?: Record<string, unknown>
}

// ===========================================================================
// 各类型的载荷（字段名与后端 broadcast_* 的 payload 逐字对应）
// ===========================================================================
/** tick 与 snapshot 共用：{prices, event_tag, averages, locked} */
export interface WsPricesData {
  /** 品种代码 → 当前价 */
  prices: Record<string, number>
  /** 本帧是否受某事件影响（如 "quiz"），便于前端短暂高亮 */
  event_tag?: string | null
  /**
   * ★ 品种代码 → **当前分数**（科目均分 / 班级总分）。
   *
   * 【为什么每帧都带，而不是另开一条「分数变化」消息】
   *   ① 前端可能中途刷新/重连，只在变化时发的话它就永远不知道当前分数；
   *   ② 一条独立通道要额外处理乱序/丢失/重放，而分数本来就跟价格同属“市场状态”；
   *   ③ 11 个小数字相比 prices 的开销可以忽略。
   *
   * 旧后端不带该字段 → undefined；处理时**保留旧值**，不要把它当成“分数清空”。
   */
  averages?: Record<string, number> | null
  /**
   * ★ 行情熔断：品种代码 → **剩余锁定秒数**（0 或不存在 = 未锁定）。
   *
   * 【两条通道的分工（与后端 WsMessageType.CIRCUIT_BREAKER 的注释一致）】
   *   · 本字段（每帧）= **状态通道**：中途连上/刷新/重连靠它对齐状态，
   *     而且倒计时每 500ms 自我纠正一次（不依赖本地长计时，不会跑偏）；
   *   · 'circuit_breaker' 消息（只在变更时）= **事件通道**：用于弹提示、
   *     新闻播报与“按钮立刻解禁”。
   *
   * ⚠️ 关键语义：**只有键集非空才算“有锁定信息”**。
   *   传空对象 `{}` 表示“当前无锁定”，应当**清掉**本地的锁定集合；
   *   但旧后端根本不带这个字段（undefined）时**不能清**（否则升级期间会误清）。
   */
  locked?: Record<string, number> | null
  /**
   * ★ 事件倒计时：**首屏 snapshot 专用**（tick 帧不带这个字段）。
   *
   * 【为什么只在 snapshot 带】
   *   事件时刻是一个“事件级”变化量（几十分钟才变一次），不是 500ms 变化量；
   *   每帧带只是浪费。真正常态的更新走两条路：
   *     · WS `schedule_update`（事件刚触发时推一条）
   *     · REST `GET /api/market/schedule`（进页面 / 重连时兼底）
   *
   * ⚠️ 旧后端不带该字段 → undefined：此时**不要把 store 里的清空**，
   *   否则连着老后端的客户端会每帧把倒计时抹掉（与 locked 同一类陷阱）。
   */
  schedule?: WsScheduleData | null
}

/**
 * schedule_update：下一次事件触发时刻（单位 **epoch 毫秒**）。
 *
 * 与 REST `GET /api/market/schedule` 的响应**完全同形** —— 同一个东西两个
 * 出口用两种形状会让前端被迫写两套分支（且两边必然逐渐不一致）。
 *
 * ★ 只有 4 个键，**永远没有 black_swan**：
 *   黑天鹅是“每 600s 掷 1% 骰子”，给出倒计时等于把它变成可预判事件。
 */
export interface WsScheduleData {
  quiz: number
  monthly: number
  final: number
  adaptive: number
}

/** event：事件触发 */
export interface WsEventData {
  event_type: string
  /** 受影响的品种 */
  symbols: string[]
  /** 幅度（正数，方向在符号里） */
  magnitude: number
  /** 人类可读描述 */
  description: string
}

/**
 * news：新闻/公告一条。
 *
 * ★ 本轮新增 kind / event_type / direction / sentiment ——
 *   在此之前后端**只推送 content/symbol/source/ts**，
 *   前端无法分辨「小测」与「期末」，分级推送（Toast / 弹窗 / 滚动条）做不出来。
 *   详见 backend/app/services/broadcast.py::broadcast_news 的说明。
 */
export interface WsNewsData {
  content: string
  symbol?: string | null
  source?: string | null
  ts?: number | null
  /**
   * 分级：signal（影响判断）/ flavor（纯氛围）。
   *
   * ⚠️ **缺失或未知一律按 signal 处理**（与后端 models/news.py 的
   *    server_default 及 engine.news.news_kind 同一取呉）。
   *    把信号误当氛围会让玩家**不知情地持仓**；反向只是多看一个弹窗。
   *    因此本字段声明为可选，但消费方必须用 `kindOrDefault()` 取默认值。
   */
  kind?: NewsKind
  /**
   * 事件类型（quiz / monthly / final / adaptive / black_swan / pin /
   * announcement / dividend / dividend_deducted）—— 决定 Toast 还是弹窗
   *
   * ⚠️ 新增取值时**必须同时**在 `stores/signal.ts` 的 `SIGNAL_SPECS` 里注册，
   *    否则会落进「未知类型」默认规格（DEV 下只警告一次，不报错）——
   *    而表现是“能用但用错了方式”，属于 docs/09 那类静默失效。
   */
  event_type?: string | null
  /** 方向：up / down / neutral（后端故意用字符串，避免前端当数字渲染） */
  direction?: string | null
  /** 情绪词（从正文里命中），前端可据此上色 */
  sentiment?: string | null

  // =========================================================================
  // 分红专用字段（后端 `notify_dividend` 单发，**只有本人能收到**）
  // =========================================================================
  /**
   * 本轮该玩家的**净现金流**：正数 = 钱进，负数 = 钱出。
   *
   * ★ 契约：它**永远等于余额的真实变化**（= 收到分红 − 被扣分摊）。
   *   因此 `event_type` 的正负永远与它一致：
   *     `amount >= 0` → `dividend`（标题：分红到账）
   *     `amount < 0`  → `dividend_deducted`（标题：分红分摊）
   *   前端**不需要自己做减法**就能忠实展示。
   */
  amount?: number
  /** 本轮收到的分红（可能为 0；与 amount 不同，它永远是正数） */
  received?: number
  /** 本轮被扣的分摊（仅当确实有扣款时出现） */
  deducted?: number
  /** class / pe */
  scope?: string | null
}

/** 新闻分级（与后端 schemas/news.py 的 NewsKind 一致） */
export type NewsKind = 'signal' | 'flavor'

/**
 * circuit_breaker：行情熔断的状态变更（触发 / 解除）。
 *
 * 后端 `services/broadcast.broadcast_circuit_breaker` 的载荷：
 *   · 触发：{symbol, pct, locked_until, duration_s, direction, scope}
 *   · 解除：{symbol, released: true, reason, scope}
 *
 * ★ 为什么“解除”和“触发”共用同一条消息类型（而不用两个 type）：
 *   它们描述的是**同一个字段的两个方向**（locked），前端收到后都是
 *   “把本地状态改成服务端说的那样”。分成两个类型只会让分发代码多一倍。
 *   用 `released === true` 区分（缺失 = 触发）。
 */
export interface WsCircuitBreakerData {
  /** 品种代码 */
  symbol: string
  /**
   * 窗口内涨跌幅（正=涨 / 负=跌）。
   * ⚠️ 解除消息**不带**这个字段（它描述的是触发那一刻的事）。
   */
  pct?: number | null
  /** 解锁的绝对时间（epoch 毫秒）。前端可用它做不漂移的倒计时。 */
  locked_until?: number | null
  /** 锁定时长（秒），仅触发时带 */
  duration_s?: number | null
  /** 'up' / 'down'，仅触发时带 */
  direction?: string | null
  /**
   * 作用域：'global'（Mode A）或 'ch:{频道ID}'。
   * ⚠️ 前端**不应该**用它做路由判断 —— 消息本来就是按频道发的，
   *    信封里的 channel_id 才是可信的来源。它主要用于展示与排查。
   */
  scope?: string | null
  /** true = 解除；缺省 = 触发 */
  released?: boolean | null
  /** 解除原因：manual_director / manual_admin（仅解除时带） */
  reason?: string | null
}

/**
 * 取 kind，缺失/未知时回退 'signal'。
 *
 * ★ 单独抽成函数而不是 `data.kind ?? 'signal'`：
 *   还要挡住“后端将来加了第三种值”的情况 —— `??` 挡不住它，
 *   而未知值落到哪个分支必须显式决定（选安全侧）。
 */
export function kindOrDefault(kind?: string | null): NewsKind {
  return kind === 'flavor' ? 'flavor' : 'signal'
}

/** player_update：本人余额与持仓变化 */
export interface WsPlayerUpdateData {
  user_id: number
  balance: number
  positions: Position[]
  /**
   * ★ 钱包域（频道资金独立）：null / 缺省 = Mode A（大厅）；数字 = 该频道。
   *
   * 为什么必顶要区分：前端把余额按域存在 user store 的 `balances` 表里
   * （`'global'` / `'5'`）。不带这个字段就无法知道“这笔钱该进哪个格子”，
   * 而写错格子是**不会报错**的 —— 只是数字慢慢变得没道理。
   *
   * ⚠️ 全局 WS（/ws/game）的加载里**没有**这个字段（后端不发）→ undefined，
   *    前端统一 `?? null` 当归到大厅。
   */
  channel_id?: number | null
}

/** liquidation：强平通知（只发给当事玩家） */
export interface WsLiquidationData {
  user_id: number
  /**
   * 本次强平的**已实现盈亏**（亏损时为负数）。
   *
   * ⚠️ 后端曾把「强平后的余额」放在这个字段里（字段名与语义不符），
   *    已在补强平通知载荷时修正为真正的平仓盈亏。
   *    因此后端`balance_after` 可能为负数也不奇怪（资不抵债）。
   *
   * ★ 自 A140 起，这里给的是**净额**：账户真实变化额 =
   *   −(pnl − 平仓费 − 开仓费)，即把**开仓时收的那笔手续费也算进去**。
   *   以前只减平仓费，于是弹窗写「亏 5,585」而账户少了 6,525（差 = 开仓费），
   *   玩家会怀疑系统算错账。现在弹窗的大字与账户变化额**逐分对上**。
   */
  total_loss: number
  reason: string

  // ---- 后端在 detail 里附加的字段 ----
  balance_after?: number
  frozen?: boolean
  message?: string
  /** 平仓笔数 */
  closed_count?: number
  /**
   * 平仓**毛盈亏**（不含手续费）。
   *
   * ⚠️ `total_loss` 已是**含两份手续费的净额**；这三个字段只用于展示拆分。
   *    不要把 `pnl - fee - open_fee` 自行相减后当作净额 ——
   *    各值分别四舍五入后可能与 `total_loss` 差 0.01。**净额一律以 total_loss 为准**。
   */
  pnl?: number
  /** 本次强平的**平仓**手续费合计 */
  fee?: number
  /**
   * ★ 本次强平持仓的**开仓**手续费分摊合计（A140）。
   *
   * 开仓费在开仓时就已经从余额扣掉了，所以它不出现在“本次强平产生的手续费”里；
   * 但它同样是“这一把亏掉的钱”的一部分，因此单单独给出用于拆分展示。
   *（后端是**推导值**：开仓价 × 数量 × 费率，见 services/position.CloseResult。）
   */
  open_fee?: number
  /** 净额（含开仓 + 平仓两份手续费）；与 total_loss 同值 */
  net_pnl?: number
  /**
   * 被强平的持仓明细（含**强平价格**，弹窗要显示）。
   *
   * ⚠️ 这是自动强平路径（tick 巡检）新增的字段：以前只给 user_id，
   *    前端既不知道去了哪里、也拿不到强平价，弹窗只能写「—」。
   */
  closed?: WsLiquidationClosedItem[]
  /** 强平后是否资不抵债（余额 < 0） */
  is_insolvent?: boolean

  /**
   * ★ 钱包域（频道资金独立）：null / 缺省 = Mode A（大厅）；数字 = 该频道。
   *
   * 为什么强平通知必须带它：同一个人可能同时开着大厅与频道两个页面
   * （两条 WS 连接）。后端发给的是**他本人的所有连接** ——
   * 不分域的话两个页面都会弹窗，而玩家可能只是在大厅爆了一笔。
   * 前端按它过滤（见 stores/position.handleLiquidation）。
   *
   * ⚠️ 频道强平的 `action_code` **恒为 null**（频道不判去向，docs/08 A165）——
   *    因此频道页的弹窗不会出现“上天台 / 去布吉”按钮。
   */
  channel_id?: number | null

  /**
   * 爆仓后去向。
   *   buji    离开鹏城实验，前往布吉中学
   *   stay    留在深圳实验
   *   rooftop 上天台
   *
   * ⚠️ 如果后端**同时**给了嵌套的 `action` 对象，本字段优先；
   *    两者都没有时前端按降级处理（只弹强平信息，不判断去向）。
   */
  action_code?: 'buji' | 'stay' | 'rooftop' | null
  /** 去向按钮文案（后端给的中文，直接用） */
  action_label?: string | null
  /**
   * 嵌套的去向对象（导演强平/插针路径会给）。
   * 包含判定时的资产与欠款快照，供弹窗展示「为什么是上天台」。
   */
  action?: WsLiquidationAction | null
  /** 是否由导演手动强平（插针/手动强平路径带） */
  by_director?: boolean
}

/** 强平明细中的单笔持仓（后端 _compact_closed 的产物） */
export interface WsLiquidationClosedItem {
  symbol: string
  /** long / short */
  side: string
  quantity: number
  /** ★ 强平价格（弹窗要显示的就是它） */
  close_price: number
  open_price: number
  /** 该笔已实现盈亏（亏损为负） */
  pnl: number
}

/** 嵌套的去向对象（含判定依据） */
export interface WsLiquidationAction {
  code: 'buji' | 'stay' | 'rooftop'
  label: string
  /** 判定时的总资产（= 余额） */
  total_assets: number
  /** 判定时的总欠款 */
  total_debt: number
  is_insolvent: boolean
}

/** announcement：导演公告 */
export interface WsAnnouncementData {
  content: string
}

/** channel_status：频道状态变化 */
export interface WsChannelStatusData {
  status: string
  can_trade?: boolean
}

/** trade_result：交易结果（可能来自 REST 的补充推送，或 WS 下单的明确拒绝） */
export interface WsTradeResultData {
  success: boolean
  order_id?: number | null
  message: string
}

/** achievement：成就解锁 */
export interface WsAchievementData {
  code: string
  name: string
  description?: string | null
}

/** price_set：导演改价 */
export interface WsPriceSetData {
  symbol: string
  price: number
}

/** connected：连接就绪 */
export interface WsConnectedData {
  /** 已登录时为真实用户 ID；**匿名访客为 null**（/ws/game 改为可选鉴权） */
  user_id: number | null
  username?: string | null
  /** 匿名访客为 'guest'，其余为 player / director / super_director */
  role: string
  channel_id: number
  /** 是否在 Mode A 全局频道 */
  is_global: boolean
  /** ★ 是否为匿名访客。前端据此显示「游客模式」提醒（不必自己解析 role） */
  is_anonymous?: boolean
  /** 服务器时间（毫秒），客户端据此对齐倒计时/心跳，不依赖本地时钟 */
  server_time_ms: number
  /** 建议的心跳间隔（秒） */
  heartbeat_interval_s: number
}

/** subscribed：订阅确认 */
export interface WsSubscribedData {
  channel_id: number
  topics: string[]
}

/** pong：心跳回应 */
export interface WsPongData {
  server_time_ms: number
}

/** error：非致命错误（连接不关闭） */
export interface WsErrorData {
  code: string
  message: string
}

// ===========================================================================
// 载荷映射表（把 type 映射到 data 类型，供下面的联合类型使用）
// ===========================================================================
export interface WsPayloadMap {
  tick: WsPricesData
  snapshot: WsPricesData
  event: WsEventData
  news: WsNewsData
  player_update: WsPlayerUpdateData
  liquidation: WsLiquidationData
  announcement: WsAnnouncementData
  channel_status: WsChannelStatusData
  trade_result: WsTradeResultData
  achievement: WsAchievementData
  price_set: WsPriceSetData
  // ★ 行情熔断（2026-10-13）：必须加进这张映射表 ——
  //   websocket.ts 的 ws.on(type, handler) 用 `WsPayloadMap[T]` 推导 payload 类型，
  //   漏了它 → T 不满足约束并报错，**且** handler 里的 payload 退化成 unknown。
  //   TS 会直接报错，所以这个漏法不会静默（与 WS_MESSAGE_TYPES 那份
  //   **运行时**清单不同：那份漏了只在真收到消息时才暴露）。
  circuit_breaker: WsCircuitBreakerData
  // ★ 事件倒计时（2026-10-16）：payload 是“平铺的 4 个毫秒时间戳”
  schedule_update: WsScheduleData
  connected: WsConnectedData
  subscribed: WsSubscribedData
  pong: WsPongData
  error: WsErrorData
  /** trade 是 C→S 方向，服务端不会主动发；此处留宽松定义以免收信时类型报错 */
  trade: Record<string, unknown>
}

/**
 * 服务端消息的**可辨识联合**（discriminated union）。
 * 用法：`switch (msg.type) { case 'tick': msg.data.prices ... }` —— TS 会自动收窄 data 类型。
 */
export type WsServerMessage = {
  [K in keyof WsPayloadMap]: WsEnvelope<K, WsPayloadMap[K]>
}[keyof WsPayloadMap]

/** 按类型取载荷：`WsDataOf<'tick'>` = WsPricesData */
export type WsDataOf<T extends keyof WsPayloadMap> = WsPayloadMap[T]

// ===========================================================================
// 关闭码（与后端 schemas/ws.py 逐字一致）
// ===========================================================================
export const WS_CLOSE_NORMAL = 1000
/** 服务暂时不可用（DB / Redis 不可用）——适合「稍后自动重连」 */
export const WS_CLOSE_UNAVAILABLE = 1013
/** 认证失败：**不要重连**，应跳登录 */
export const WS_CLOSE_AUTH_FAILED = 4001
/** 已认证但无权限（非频道成员 / 非导演）：**不要重连** */
export const WS_CLOSE_FORBIDDEN = 4003
/** 频道不存在：**不要重连** */
export const WS_CLOSE_NOT_FOUND = 4004
/**
 * 被导演移出频道：**不要重连**。
 * 若自动重连会「重连→被踢→再重连」形成风暴（后端 schemas/ws.py 特意用 4005
 * 与连接层的 4008/4009 区分开，就是为了让前端能做出正确判断）。
 */
export const WS_CLOSE_KICKED = 4005
/** 客户端消费过慢（发送队列已满）：可重连 */
export const WS_CLOSE_SLOW_CONSUMER = 4008
/**
 * 同一账号在同一频道重复连接（新连接顶掉旧连接）：**不要自动重连**。
 * 否则两个标签页会无限互踢。
 */
export const WS_CLOSE_REPLACED = 4009

/** 终止性关闭码：命中其一就停止自动重连（需用户手动操作后才能再连） */
export const WS_TERMINAL_CLOSE_CODES: readonly number[] = [
  WS_CLOSE_AUTH_FAILED,
  WS_CLOSE_FORBIDDEN,
  WS_CLOSE_NOT_FOUND,
  WS_CLOSE_KICKED,
  WS_CLOSE_REPLACED,
]

/** 关闭码 → 面向玩家的文案（前端展示，不依赖后端 message） */
export const WS_CLOSE_MESSAGES: Record<number, string> = {
  [WS_CLOSE_NORMAL]: '连接已关闭',
  [WS_CLOSE_UNAVAILABLE]: '服务暂不可用，正在重连…',
  [WS_CLOSE_AUTH_FAILED]: '登录已失效，请重新登录',
  [WS_CLOSE_FORBIDDEN]: '没有访问该频道的权限',
  [WS_CLOSE_NOT_FOUND]: '频道不存在或已结束',
  [WS_CLOSE_KICKED]: '你已被导演移出频道',
  [WS_CLOSE_SLOW_CONSUMER]: '网络较慢，连接已重置，正在重连…',
  [WS_CLOSE_REPLACED]: '该账号已在其它位置登录',
}

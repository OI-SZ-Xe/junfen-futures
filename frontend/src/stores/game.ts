/**
 * 文件路径: frontend/src/stores/game.ts
 * 用途: Mode A 全局行情 store —— 持有**唯一**的 /ws/game 连接，并派生行情/新闻/事件状态。
 *
 * ★★ 为什么必须有一个「唯一的连接持有者」（这是本文件存在的核心理由）★★
 *   后端 ws/manager.connect() 的约定是：**同一用户在同一频道只保留一条连接**，
 *   新连接会以 4009 关闭旧连接（"该账号已在其它位置登录"）。
 *   如果 App.vue 建一条（为了新闻滚动条）、交易页再建一条（为了行情），
 *   两个连接会持续互踢 —— 表现是「行情一会儿有一会儿没有」，极难排查。
 *   因此：全应用只在这里创建一个 WSClient('/game')，页面通过本 store 读数据。
 *   频道端（/ws/channel/{id}）与导演端（/ws/director/{id}）后续各自有独立
 *   store，因为它们是**不同的频道 id**，与全局连接互不冲突。
 *
 * 数据来源（后端 services/broadcast.py 各函数的 payload）
 *   tick            {prices, event_tag, averages}
 *   snapshot        {prices, event_tag, averages}     ← 连上立刻给一份，不必等下一帧
 *   event           {event_type, symbols, magnitude, description}
 *   news            {content, symbol, source, ts}
 *   player_update   {user_id, balance, positions}
 *   liquidation     {user_id, total_loss, reason, ...}
 *                   ★ total_loss = **账户真实变化额**（含开仓 + 平仓两份手续费，A140）；
 *                     detail 里另有 pnl / fee / open_fee 供弹窗做拆分展示
 *   announcement    {content}
 *   achievement     {code, name, description}
 *   connected       服务器时间与心跳间隔
 *   error           非致命错误
 *
 * 与 user store 的关系：player_update 只携带 balance（不含完整 profile），
 * 因此这里用 patchProfile({ balance }) 增量更新，而不是重建整个用户对象
 * （重建会导致顶栏昵称等字段闪烁）。
 *
 * 与 position store 的关系（本轮新增）：每帧行情除了喂给 market（K 线），
 * 还会调 `positionStore.applyMarketPrices(prices, 行情域)` 把
 * 「当前价 / 浮盈亏 / 权益 / 保证金率」在本地重算 —— 否则持仓列一直显示
 * 开仓那一刻的快照（当前价不动、浮盈亏恒为 0）。
 * 行情域（Mode A 还是某个频道）由 channel store 通过 setPriceScope() 声明，
 * 以免频道价被算到 Mode A 的仓上。
 */

import { defineStore } from 'pinia'
import { computed, reactive, ref, shallowRef } from 'vue'

import { isMarketFrameForChannel, WSClient, type WsState } from '@/utils/websocket'
import { EVENT_HIGHLIGHT_MS } from '@/utils/constants'
// 大厅（Mode A）的频道 id —— 本 store 的连接就是 /ws/game（room 0）
import { GLOBAL_CHANNEL_ID } from '@/types/model'
import { nowMs } from '@/utils/format'
// 判断「现在是否应该以匿名身份连接」——需要读令牌（可能不存在）
import { getAccessToken } from '@/utils/storage'
import { useMarketStore } from '@/stores/market'
import { usePositionStore } from '@/stores/position'
import { useAchievementStore } from '@/stores/achievement'
import { useSignalStore } from '@/stores/signal'
import { useUserStore } from '@/stores/user'
// kindOrDefault：把「缺失/未知的 kind」统一成安全侧取值（signal）——
// 不直接用 ?? 是为了挡住后端将来新增第三种值的情况（见其定义处说明）。
import { kindOrDefault } from '@/types/ws'
import type {
  NewsKind,
  WsAchievementData,
  WsAnnouncementData,
  WsCircuitBreakerData,
  WsEventData,
  WsLiquidationData,
  WsNewsData,
  WsPlayerUpdateData,
  WsPricesData,
} from '@/types/ws'

// ===========================================================================
// 内部类型
// ===========================================================================
/** 新闻滚动条的一条（在 WS 载荷基础上补一个本地 id，供 v-for 的 key 使用） */
export interface NewsItem extends WsNewsData {
  /** 本地自增 id（WS 载荷里没有唯一键；用时间戳+序号做 Vue 的 key） */
  id: number
  /** 收到时间（毫秒） */
  receivedAt: number
  /**
   * 分级（来自后端）。
   *
   * ⚠️ 本字段以前是本地造的 `'news' | 'announcement'`（不看后端）——
   *    那种写法在本轮失效：后端现在下发的就是 signal / flavor，
   *    必须与契约同名；且未提供时按 signal 处理（见 kindOrDefault）。
   *    继续写 'news' 会与 WsNewsData 的 kind 类型冲突（TS 会报错，属好事）。
   */
  kind: NewsKind
}

/** 最近一次事件（用于顶部短暂高亮） */
export interface ActiveEvent extends WsEventData {
  id: number
  at: number
}

/** 强平通知（只发给当事玩家；前端弹窗用） */
export interface LiquidationNotice extends WsLiquidationData {
  at: number
}

/** 成就解锁通知（toast 队列） */
export interface AchievementNotice extends WsAchievementData {
  at: number
}

/** 新闻滚动条最多保留条数（避免长时间挂机后数组无限增长） */
const MAX_NEWS_ITEMS = 50

export const useGameStore = defineStore('game', () => {
  // =========================================================================
  // state
  // =========================================================================
  /**
   * WS 客户端实例。
   *
   * 用 shallowRef 而不是 ref：WSClient 是一个带内部状态与定时的普通对象，
   * 交给 Vue 做深层响应式代理会：
   *   · 代理 WebSocket 实例与定时器（可能出现难以预期的行为）；
   *   · 每次状态变化都触发深度遍历，纯属浪费。
   * 我们只关心它的「引用」与手动维护的 state，不关心其内部字段。
   */
  const client = shallowRef<WSClient | null>(null)

/**
 * 客户端「代号」：每次新建/拆除客户端时自增。
 *
 * 作用：识别**陈旧客户端的晚到回调**。
 *   socket 的关闭是异步的，被替换掉的客户端仍可能吐出状态事件；
 *   若不加区分地写入 store，就会出现「已经连上了却显示未连接」。
 *   回调里比对 `epoch !== clientEpoch` 即可丢弁。
 *
 * ⚠️ 与 WSClient 内部的「陈旧 socket 守卫」是**两层不同的防护**：
 *   内层管「一条 socket 被替换」（防止多建连接、防止 null 掉新 socket）；
 *   外层（本变量）管「一个 WSClient 实例被替换」（防止旧实例污染 store 状态）。
 *   两者缺一不可：内层保连接数正确，外层保界面状态正确。
 */
let clientEpoch = 0

  /** 连接状态（供 UI 显示「行情中断」等） */
  const connectionState = ref<WsState>('idle')
  /** 状态说明文案 */
  const connectionMessage = ref('未连接')

  /**
   * 当前这条连接是否为**匿名访客**连接。
   *
   * ★ 为什么要单独存一个 ref：
   *   · 它是「连接的身份」，而不是「用户是否登录」——
   *     登录后的那一瞬间，旧连接仍是匿名的，两者会短暂不一致；
   *   · 界面据此显示「游客模式」提醒（未登录可看行情、不能下单）。
   *   取值来源是 `WSClient.isAnonymous`（建 URL 时确定），不是 storage。
   */
  const anonymous = ref(true)

  /** 关闭码（调试与提示用） */
  const lastCloseCode = ref<number | undefined>(undefined)

  /**
   * 当前价（品种代码 → 价格）。
   * 用 reactive 对象而不是 ref<Map>：模板里 `prices['MAT']` 的写法更自然，
   * 且 Vue 3 对普通对象属性的增删也是响应式的。
   */
  const prices = reactive<Record<string, number>>({})

  /**
   * 上一帧价格（用于算涨跌方向与闪烁动画）。
   * 每次 tick 先把当前 prices 快照到这里，再覆盖 prices。
   */
  const prevPrices = reactive<Record<string, number>>({})

  /** 行情最后更新时间（毫秒） */
  const lastTickAt = ref(0)

  /** 当前帧是否带事件标记（如 "quiz"），供 UI 短暂高亮对应品种 */
  const eventTag = ref<string | null>(null)

  /** 新闻与公告（统一按时间倒序保留最近 N 条，滚动条取最新的若干条） */
  const news = ref<NewsItem[]>([])

  /** 最近一次事件（用于事件横幅） */
  const activeEvent = ref<ActiveEvent | null>(null)

  /** 待处理的强平通知（可能有多条，逐条弹） */
  const liquidations = ref<LiquidationNotice[]>([])

  /** 待展示的成就解锁（toast） */
  const achievements = ref<AchievementNotice[]>([])

  /** 服务器时间与本地的偏移（毫秒）—— 用于倒计时对齐，避免用玩家的本地时钟 */
  const serverTimeOffsetMs = ref(0)

  /**
   * 是否已让出行情源（频道模式）。
   *
   * 见 suspend() 的长说明：同一时刻只能有一个行情源拥有者，
   * 否则 Mode A 与频道两路 tick 会在同一个 prices 上互相覆盖。
   */
  const suspended = ref(false)

  /**
   * 当前这一路行情属于哪个「行情域」：
   *   null  → **Mode A 全局行情**（/ws/game）
   *   数字  → 某个**频道**（/ws/channel/{id}）
   *
   * ★★ 为什么需要它（它防的是一个真实的错账）★★
   *   持仓的「当前价 / 浮盈亏」现在会随 tick 本地重算（见
   *   position.applyMarketPrices）。而 prices 是**全局单例**：
   *   进频道后里面装的是**频道价**（导演可能把数学控在 3.00），
   *   而账户里可能还留着 Mode A 的仓（channel_id = null）。
   *   若不加区分地把当前 prices 套到**所有**持仓上，
   *   Mode A 的仓就会被频道价算出一个假的浮盈亏（而且不会报错）。
   *
   *   因此持仓侧在重算前先比对「持仓的 channel_id」与「这一路行情的域」：
   *   只有同域的持仓才被重算，其它持仓保持上一次的已知值（诚实：它是旧值，
   *   而不是一个用错价格算出来的好看数字）。
   *
   *   由 channel store 在 connect() 时调 setPriceScope(id)、disconnect() 时置回 null。
   */
  const priceScopeChannelId = ref<number | null>(null)

  /** 自增序号（news/event 的本地 id） */
  let seq = 0

  // =========================================================================
  // getters
  // =========================================================================
  /** 是否已连接（含「连着但行情静默」的情况） */
  const isConnected = computed(() => connectionState.value === 'open' || connectionState.value === 'stalled')

  /** 是否处于行情中断（需求要求 UI 显示「行情中断」） */
  const isMarketStalled = computed(() => connectionState.value === 'stalled')

  /** 是否需要显示连接层提示条（连接中/重连中/中断/失败） */
  const showConnectionBanner = computed(() =>
    ['reconnecting', 'stalled', 'failed', 'closed', 'connecting'].includes(connectionState.value),
  )

  /** 最近 10 条新闻（滚动条用） */
  const recentNews = computed(() => news.value.slice(0, 10))

  /** 行情是否已有数据（用于区分「首次加载」与「真没行情」） */
  const hasPrices = computed(() => Object.keys(prices).length > 0)

  /** 某品种的当前价（未收到行情时回退到本地初始价，避免界面出现空白） */
  function priceOf(symbol: string): number {
    return prices[symbol] ?? 0
  }

  /** 某品种相对上一帧的涨跌方向：1 涨 / -1 跌 / 0 平 */
  function directionOf(symbol: string): 1 | -1 | 0 {
    const current = prices[symbol]
    const previous = prevPrices[symbol]
    if (current === undefined || previous === undefined) return 0
    if (current > previous) return 1
    if (current < previous) return -1
    return 0
  }

  /** 某品种相对初始价的涨跌幅（小数比率） */
  function changePctOf(symbol: string, initial: number): number | null {
    const current = prices[symbol]
    if (current === undefined || !initial) return null
    return (current - initial) / initial
  }

  // =========================================================================
  // 消息处理
  // =========================================================================
  /**
   * 行情帧（tick 与 snapshot 共用同一处理器）。
   *
   * :param data  {prices, event_tag, averages, locked}
   * :param tsMs  这一帧的时间戳（epoch 毫秒，取自 WS 信封）。
   *              ★ 必须是**信封上的 timestamp**而不是本地 Date.now()：
   *                本地时钟可能偏快/偏慢，用它给 K 线分桶会让最后一根
   *                落到错误的时间桶里（表现：最后一根不停左右跳）。
   */
  function handlePrices(data: WsPricesData, tsMs?: number): void {
    if (!data || typeof data.prices !== 'object' || data.prices === null) return

    // 先把当前价快照进 prevPrices（用于算方向），再写入新价
    for (const key of Object.keys(prices)) {
      prevPrices[key] = prices[key]
    }

    for (const [symbol, value] of Object.entries(data.prices)) {
      if (typeof value === 'number' && Number.isFinite(value)) {
        prices[symbol] = value
      }
    }

    const stamp = typeof tsMs === 'number' && tsMs > 0 ? tsMs : nowMs()
    lastTickAt.value = stamp
    eventTag.value = data.event_tag ?? null

    // ★ 首屏 snapshot 可能带一份「下一次事件时刻」（tick 帧不带）——
    //   有就写进 market store（没就不动旧值，见 setSchedule 的容错说明）。
    //   没这一行 → 玩家一进页面倒计时就是空的，要等到下一轮事件触发（可能几十分钟）。
    if (data.schedule) {
      useMarketStore().setSchedule(data.schedule)
    }

    // ---- 把这一帧转交给行情 store 做 K 线分桶与缓存 ----
    // 为什么由 game store 主动调用、而不是 market 去 watch：
    //   tick 是每 500ms 一次的热路径，显式调用比 watch 一个含 11 个键的
    //   响应式对象更便宜、也更容易看出数据流向（单向依赖：game → market）。
    // ★ 一并传分数（averages）：考试后均分/总分不会变在本地，必须由后端告知。
    // ★ 一并传 locked（熔断剩余秒数）：熔断只在后端判定（它看的是滚动窗口），
    //   本地无从推算，只能由后端每帧告知。
    useMarketStore().ingestTick(prices, stamp, data.averages, data.locked)

    // ---- 再把这一帧转交给持仓 store：本地重算「当前价 / 浮盈亏 / 权益 / 保证金率」----
    //
    // ★★ 修的是一个真实 P0（持仓当前价与浮盈亏永远是 0 / 等于开仓价）★★
    //   修复前：持仓的 current_price / unrealized_pnl 只在 fetchPositions() 时
    //   赋值一次，而前端**没有任何轮询**（只在挂载、下单、平仓、强平、侧边栏
    //   导航时拉一次）—— 于是 K 线在跳、持仓的“当前价”却定在开仓价不动。
    //
    //   为什么在**前端重算**而不是每次 tick 发一个请求：
    //     · 500ms × 每次一个持仓列表请求，代价与收益完全不成比例；
    //     · 价格就在手里（同一帧的 prices），公式在后端也是**一行**：
    //         long : pnl = (当前价 − 开仓价) × 数量
    //         short: pnl = (开仓价 − 当前价) × 数量
    //         equity = 可用余额 + Σ保证金 + Σ浮盈；ratio = (equity − Σ保证金) ÷ Σ保证金
    //       与 services/position 逐项对应，属于「同一公式在前端的只读投影」。
    //
    //   ⚠️ 后端仍是**唯一权威**：爆仓判定、强平顺序、结算金额全在后端；
    //      这里算出来的只是显示值。fetchPositions() 回来后会用后端的权威值覆盖，
    //      两者若有差异，恰好是「前后端公式分叉了」的信号（值得当 bug 查）。
    //
    //   ⚠️ 必须带 priceScopeChannelId：只有与这一路行情同域的持仓才能被重算，
    //      否则频道价会算到 Mode A 的仓上（见 priceScopeChannelId 的说明）。
    usePositionStore().applyMarketPrices(prices, priceScopeChannelId.value)
  }

  /**
   * ★ 行情熔断：状态变更（触发 / 解除）。
   *
   * 为什么不能只依赖 tick 里的 `locked`（明明它每 500ms 就来一帧）：
   *   · **触发**时，玩家可能正对着下单面板 —— 让他先看到一帧旧的可点按钮、
   *     再变灰，体验上就是“点了没反应”；
   *   · **解除**时（尤其导演手动提前解除），本地倒计时还在走，
   *     不发这条事件按钮会**继续禁用**到本来的到期时间。
   * 因此这条消息的作用是“**立即生效**”，而 tick 里的 locked 负责“对齐状态”。
   *
   * ⚠️ 本函数**不**直接弹 Toast：触发时的提示由后端的**熔断新闻**
   *   （news，source='exchange'、kind='signal'）经现有信号通道展示；
   *   这里再弹一次就会重复。
   */
  function handleCircuitBreaker(data: WsCircuitBreakerData): void {
    const symbol = data?.symbol
    if (!symbol) return
    const market = useMarketStore()

    if (data.released) {
      // 解除：直接清掉（不必等下一帧 tick 才发现）
      market.clearLock(symbol)
      return
    }

    if (typeof data.locked_until === 'number' && data.locked_until > 0) {
      // 优先用**绝对时间**（locked_until，毫秒）—— 它不会因本地时钟漂移而偏。
      // ⚠️ 它来自服务端时钟，与本地时钟可能有偏差，因此先换算成
      //    “本机时钟下的解锁时刻”再存（与 applyLockSeconds 同一契约）。
      const offset = serverTimeOffsetMs.value || 0
      const remainMs = data.locked_until - (nowMs() - offset)
      if (remainMs > 0) {
        market.applyLockSeconds(symbol, Math.ceil(remainMs / 1000))
      }
    } else if (typeof data.duration_s === 'number') {
      market.applyLockSeconds(symbol, data.duration_s)
    }
  }

  function handleEvent(data: WsEventData): void {
    seq += 1
    activeEvent.value = { ...data, id: seq, at: nowMs() }
    // 高亮自动衰减：事件横幅只停留一会儿，不常驻（UI 文档的动效原则）
    setTimeout(() => {
      if (activeEvent.value && nowMs() - activeEvent.value.at >= EVENT_HIGHLIGHT_MS - 100) {
        activeEvent.value = null
      }
    }, EVENT_HIGHLIGHT_MS)
  }

  function pushNews(item: Omit<NewsItem, 'id' | 'receivedAt'>): void {
    seq += 1
    const entry: NewsItem = { ...item, id: seq, receivedAt: nowMs() }
    // 最新的放最前面，并裁剪长度
    news.value = [entry, ...news.value].slice(0, MAX_NEWS_ITEMS)
  }

  /**
   * 处理一条 news 消息（**分流点**）。
   *
   * ★ 本轮改成按 `kind` 分流（需求：按信号强度分级推送）：
   *     · flavor → 进底部滚动条（氛围，错过也无所谓）
   *     · signal → 交给 signal store（Toast / 全屏弹窗），**不进滚动条**
   *
   *   为什么 signal 不能也进滚动条：若重要事件同时“弹窗 + 滚过一条”，
   *   玩家关掉弹窗后会在滚动条里再看到一次，像是又发生了一次。
   *   两个渠道只应有一个负责「通知」，另一个负责「气氛」。
   *
   * ⚠️ kind 缺失/未知时按 **signal**（安全侧，见 types/ws.ts 的 kindOrDefault）。
   */
  function handleNews(data: WsNewsData): void {
    if (kindOrDefault(data.kind) === 'flavor') {
      pushNews({ ...data, kind: 'flavor' })
      return
    }

    // signal：交给 signal store —— 它是**唯一消费者**（避免同一条弹两次）
    useSignalStore().pushSignalNews(data, activeEventMagnitudeFor(data.event_type))
  }

  /**
   * 取当前事件幅度（%）供弹窗展示。
   *
   * ★ 为什么要从 `event` 消息里拿而不是从 news 里拿：
   *   news 载荷里**本来就没有**幅度 —— 这是刻意的
   *   （设计文档 5.3：新闻不得暴露具体数字，否则玩家能算出该不该加仓）。
   *   而 `event` 消息（broadcast_event）确实带着 magnitude，且早已在推送 ——
   *   所以弹窗展示它**没有泄露任何新信息**。
   *
   * ⚠️ 必须校验 event_type 匹配且足够新：
   *   若拿的是上一个事件的幅度，玩家会看到一个**完全错误**的百分比。
   *   宁可不显示（返回 null，弹窗隐藏该行），也不要显示错的。
   */
  function activeEventMagnitudeFor(eventType?: string | null): number | null {
    const event = activeEvent.value
    if (!event || !eventType) return null
    if (event.event_type !== eventType) return null
    // 事件高亮的存活窗口即时效窗口（见 EVENT_HIGHLIGHT_MS）
    if (nowMs() - event.at > EVENT_HIGHLIGHT_MS) return null
    return typeof event.magnitude === 'number' ? event.magnitude : null
  }

  /**
   * 处理导演公告（`announcement`）。
   *
   * ★ 本轮变更：不再进滚动条，改走 **signal store 的全屏弹窗**。
   *   理由：公告是导演主动要对所有人说的话（“这轮要搞事了”），
   *   滚过去没看见就等于没说 —— 它的意图与“氛围新闻”完全不同。
   */
  function handleAnnouncement(data: WsAnnouncementData): void {
    useSignalStore().pushAnnouncement(data.content)
  }

  function handlePlayerUpdate(data: WsPlayerUpdateData): void {
    // 直接调 user store 的余额入口（而不是整份替换）：
    // player_update 只携带 balance，重建整个 profile 会让顶栏昵称等字段闪烁。
    // 注意这里无法用 `const s = useUserStore()` 在模块顶层获取 ——
    // store 只能在 pinia 安装后创建，因此在函数内部取（此时一定已安装）。
    const userStore = useUserStore()

    /**
     * ★★ 按**钱包域**写入（频道资金独立）—— 这是本函数最关键的一行。
     *
     * 后端在频道 WS 的 player_update 里会带 `channel_id`；
     * Mode A 的全局 WS 不带（所以是 undefined → 当作大厅）。
     *
     * 旧写法（`patchProfile({balance})`）恒写大厅 —— 于是：
     *   玩家在频道里下单 → 频道 WS 推来“频道余额 49,919” →
     *   这一行把它当成**大厅余额**写进了 user store →
     *   顶栏（读大厅）显示 49,919，而回大厅一刷新又变回 10 万（“钱怎么自己回来了”）。
     *
     * ⚠️ `?? null` 把 undefined / null 归一为「大厅」：
     *   Mode A 与频道的信封差异就在这里，不归一会导致两边读到不同的键。
     */
    if (data && typeof data.balance === 'number') {
      userStore.setBalance(data.balance, data.channel_id ?? null)
    }
  }

  function handleLiquidation(data: WsLiquidationData): void {
    liquidations.value = [...liquidations.value, { ...data, at: nowMs() }]

    // ★ 转交给持仓 store（单向依赖：game → position）。
    //   它会立即刷新持仓与交易规则 —— 强平改变了持仓与余额，
    //   若只弹窗不刷新，玩家关掉弹窗后看到的还是强平前的持仓列表，
    //   会以为「我的仓位还在」，这是最危险的一种界面状态。
    usePositionStore().handleLiquidation(data)
  }

  function handleAchievement(data: WsAchievementData): void {
    achievements.value = [...achievements.value, { ...data, at: nowMs() }]

    // ★ 移交到成就 store 的**唯一 toast 队列**（单向：game → achievement）。
    //
    //   为什么不让 toast 组件直接监听本 store 的 achievements：
    //   成就解锁有两个来源（WS 推送 + 借款/还款响应体里的 unlocked），
    //   而 LoanPanel 只会把响应里的成就推给 achievement store。
    //   若两处各自展示，同一个成就会弹两次；若两处都试图"消费"同一份数据，
    //   还会出现谁先注册谁先消费的竞争（上一轮强平弹窗踩过这个坑，见 docs/08 F11）。
    //   因此统一由 achievement store 维护队列，去重也在那里做。
    useAchievementStore().pushToast({
      code: data.code,
      name: data.name,
      description: data.description ?? null,
    })
  }

  // =========================================================================
  // actions
  // =========================================================================
  /** 清空强平通知（弹窗消费掉后调用） */
  function shiftLiquidation(): LiquidationNotice | null {
    const [first, ...rest] = liquidations.value
    if (!first) return null
    liquidations.value = rest
    return first
  }

  /** 清空成就通知（toast 消费掉后调用） */
  function shiftAchievement(): AchievementNotice | null {
    const [first, ...rest] = achievements.value
    if (!first) return null
    achievements.value = rest
    return first
  }

  /** 连接（幂等）。
   *
   * ★ 鉴权是可选的（后端 /ws/game 已改为可选鉴权）：
   *   未登录也调用本函数，游客同样能看到实时行情（只是收不到私有消息）。
   *   能不能下单由后端决定（需要令牌），前端只在提交前给友好提示。
   */
  function connect(): void {
    // ★ 让出期间不允许被任何页面“抢回”连接。
    //
    //   为什么需要：频道页（Mode B/C）与全局 Mode A 是**两套行情**，
    //   而本 store 的 prices 是全局单例 —— 两路 tick 会互相覆盖，
    //   表现为「价格每秒在两个值之间跳」。
    //   因此进频道时由 channel store 调 suspend() 让出，
    //   本函数在让出期间直接返回（Home.vue 等页面在 onMounted 里
    //   无条件调 connect()，不拦的话它们会把连接又建回来）。
    if (suspended.value) return

    // ★ 幂等守卫（两层）：
    //   ① client 已存在 → 只调它的 connect()（WSClient 内部还有
    //      “已有 OPEN/CONNECTING 的 socket 就直接返回”的守卫）——
    //      因此**多次调用不会多建连接**。
    //   ② client 不存在 → 下面才新建。
    //
    //   ⚠️ 这里之所以**不需要**额外的“模块级 connecting 标志”：
    //     本函数与新建过程全是同步的（赋值 client.value 在同一次调用里完成），
    //     JS 单线程下不存在“两次调用交错到赋值之前”的窗口。
    //     真正会造成重复建连的是**异步的旧 socket 回调**（已在本轮修复：
    //     WSClient 的陈旧 socket 守卫 + dispose 移出 online 监听），
    //     而不是 connect() 自身的重入 —— 那类问题加标志位也盖不住。
    if (client.value) {
      client.value.connect()
      // 幂等：已连接时 connect() 是空操作，这里同步一次身份标记也无害
      anonymous.value = client.value.isAnonymous
      return
    }

    const ws = new WSClient({
      path: '/game',
      // tick 是 500ms 一帧；3 秒（6 帧）没动静就算行情中断，
      // 比默认的 5 秒更灵敏 —— 交易界面上「价格停住」比「转圈」更危险
      staleThresholdMs: 3_000,
      debug: import.meta.env.DEV,
    })

    // ★ 客户端代号守卫：状态回调只在“自己仍是最新客户端”时写入 store。
    //   否则被替换掉的旧客户端一旦晚到一次状态回调，
    //   就会把 store 的“已连接”改回“未连接”（界面报行情中断，实际好着呢，
    //   而且这种错乱很难复现）。
    const epoch = ++clientEpoch

    // ---- 状态订阅：统一写入 store，UI 只读 store ----
    ws.onStateChange((event) => {
      if (epoch !== clientEpoch) return // 陈旧客户端：忽略它的状态变更
      connectionState.value = event.state
      connectionMessage.value = event.message
      lastCloseCode.value = event.code
    })

    // ---- 绑定各类型处理器 ----
    // ⚠️ 这里**不再写 `payload as WsPricesData` 这类断言**：
    //   ws.on(type, handler) 的泛型会让 payload 自动收窄成对应类型的载荷
    //   （见 utils/websocket 的 WsHandler 定义），手写断言属于冗余噪声。
    // 注意 tick 处理器要用**第二个参数**（消息信封），才能拿到服务端时间戳。
    ws.on('snapshot', (payload, message) => {
      // ★ 只认本连接所属的域（大厅 = 0）：别域的行情帧一律丢弃，
      //   否则会被写进同一个 prices 表 → 与频道价每 500ms 交替（见 isMarketFrameForChannel 的说明）。
      if (!isMarketFrameForChannel(message, GLOBAL_CHANNEL_ID)) return
      handlePrices(payload, message.timestamp)
    })
    ws.on('tick', (payload, message) => {
      if (!isMarketFrameForChannel(message, GLOBAL_CHANNEL_ID)) return
      handlePrices(payload, message.timestamp)
    })
    ws.on('event', (payload) => handleEvent(payload))
    ws.on('news', (payload) => handleNews(payload))
    ws.on('announcement', (payload) => handleAnnouncement(payload))
    ws.on('player_update', (payload) => handlePlayerUpdate(payload))
    ws.on('liquidation', (payload) => handleLiquidation(payload))
    ws.on('achievement', (payload) => handleAchievement(payload))
    // ★ 行情熔断的状态变更（触发 / 解除）。
    //   注意：即使不处理这条消息，tick 里的 locked 字段也会在 500ms 内自动对齐；
    //   处理它只是为了**立刻**生效（弹提示、按钮马上变灰/解禁）。
    ws.on('circuit_breaker', (payload) => handleCircuitBreaker(payload))
    // ★ 事件倒计时：事件刚触发时服务端推一条新的「下一次时刻」。
    //   为何必须有它：前端自己能数到 00:00，但**数完之后不知道下一轮从哪开始** ——
    //   不处理这条消息，倒计时会永久停在“即将触发”。
    //   ⚠️ payload 是**平铺**的 4 个毫秒时间戳（与 REST 响应同形），直接交给 store。
    ws.on('schedule_update', (payload) => useMarketStore().setSchedule(payload))

    // connected：用服务器时间校准本地时钟偏移 + **立刻清除断线冻结标记**
    ws.on('connected', (payload) => {
      if (typeof payload?.server_time_ms === 'number') {
        serverTimeOffsetMs.value = payload.server_time_ms - nowMs()
      }

      // ★ 事件时刻：首屏 snapshot 虽然也带了一份，但**重连时不一定拿得到**
      //   （snapshot 只在建连那一刻发；若本连接在发 snapshot 后才建立监听就丢了）。
      //   这里主动拉一次（store 内部有 3 秒防抖 + 在途去重，不会重复请求）。
      //   兼底意义：倒计时不准比“没有倒计时”更让人怀疑系统坏了。
      void useMarketStore().refreshSchedule()

      // ★★【A122】连接一建立就清掉本地的 `frozen`。
      //
      //   修的是这个现象：WS 明明已经 101 连上，顶栏却一直显示
      //   「断线冻结中（重连后自动解除）」—— 因为本地的 `profile.frozen`
      //   以前只会被 `/auth/me` 刷新（登录 / 注册 / 整页刷新 / 进个人中心），
      //   而 **WS 重连不会重新拉 profile**，于是这条提示会一直挂到下次整页刷新。
      //
      //   为什么这里可以“自作主张”地清：
      //     · 后端在同一个端点的**鉴权之后、发 connected 之前**已经调了
      //       `manager.thaw_on_connect()`（内部会 commit），即服务端此刻已解冻；
      //       这里只是把事实同步到本地，**不是领先于后端**。
      //     · 语义上「我刚刚建立了连接」就等价于「我不再离线」，
      //       `frozen` 不可能仍为真。
      //
      //   ⚠️ 绝不能顺手把 `banned` 一起清掉 —— 封禁与连接完全无关，
      //      清了就等于“重连一次即解封”，这正是 A18 把两个位拆开要防的事。
      //   ⚠️ 匿名访客没有 profile，`patchProfile` 内部会直接返回（安全）。
      useUserStore().patchProfile({ frozen: false })
    })

    client.value = ws
    ws.connect()
    // 建 URL 的那一刻身份就定了（见 WSClient.isAnonymous 的说明）
    anonymous.value = ws.isAnonymous
  }

  /**
   * 登录/登出后同步连接身份。
   *
   * ★★ 为什么需要「换一次连接」而不能在连接内升级身份 ★★
   *   令牌是**在握手那一刻**放进 URL 的（浏览器 WebSocket 不能设请求头），
   *   服务端一旦接受了这条连接，它的身份（或匿名）就固定了。
   *   因此匿名 → 已登录必须重建连接。
   *
   * ★ 为什么重建**不会**触发关闭码 4009（“同一账号在别处登录”）：
   *   4009 的判据是 `(channel_id, user_id)` 相同。匿名连接用的是
   *   **负数合成 ID**（后端 manager 分配），与真实 user_id 不可能相同，
   *   所以新旧连接不互踢 —— 与「同一个账号开两个标签页」是两回事。
   */
  function syncAuth(): void {
    if (suspended.value) return

    const shouldBeAnonymous = !getAccessToken()

    // ① 还没连上（或已终止）→ 直接建立
    if (
      !client.value ||
      connectionState.value === 'idle' ||
      connectionState.value === 'closed' ||
      connectionState.value === 'failed'
    ) {
      connect()
      return
    }

    // ② 身份没变 → 什么都不用做（不重建，避免无意义的行情中断）
    if (anonymous.value === shouldBeAnonymous) return

    // ③ 身份变了 → 重建（见上方说明：握手时身份固定）
    reconnect()
  }

  /** 断开（登出/让出时调用；主动断开后不会再自动重连） */
  function disconnect(): void {
    teardownClient('用户登出')
    connectionState.value = 'idle'
    connectionMessage.value = '未连接'
    // 断开后与任何身份都无关；syncAuth() 会按当前令牌重新建立连接
    anonymous.value = !getAccessToken()
  }

  /**
   * 拆除当前客户端（替换/登出/让出的**唯一**收敛点）。
   *
   * ★ 为什么必须收敛到一处：
   *   以前 disconnect() 与 suspend() 各写一遍「close + 置 null」，
   *   而两处都**只 close 没有 dispose** → window 上的 online/offline 监听泄漏 →
   *   被弃用的客户端在网络恢复时自己重连 → 同一令牌两条连接 → **4009**。
   *   收敛后只有一个地方需要保证“拆干净”，以后新增拆连接场景也不会漏。
   *
   * ★ 代号自增的作用：让已拆掉的客户端**立刻失效**，
   *   即使它还有回调在路上也不会再写 store（见 connect 里的 epoch 检查）。
   */
  function teardownClient(reason: string): void {
    const stale = client.value
    client.value = null
    clientEpoch += 1
    // dispose（而不是 close）：额外移除 online/offline 全局监听
    stale?.dispose(reason)
  }

  /** 强制重连（用户点「重新连接」或令牌刷新成功后） */
  function reconnect(): void {
    client.value?.reconnectNow()
    // reconnectNow() 同步走完 connect()，因此这里能拿到本次连接的真实身份
    if (client.value) anonymous.value = client.value.isAnonymous
  }

  // =========================================================================
  // actions：市场源让出（频道模式）
  // =========================================================================
  /**
   * 让出行情源（进频道时由 channel store 调用）。
   *
   * ★★ 为什么必须让出（而不是两条连接共存）★★
   *   后端的 `manager.connect()` 是**按 (channel_id, user_id)** 去重的，
   *   因此同时连 /ws/game（频道 0）与 /ws/channel/5 并不会互相踢 ——
   *   技术上两条连接可以并存。
   *   但本 store 的 `prices` 是**全局单例**，两条流都会写它：
   *     Mode A 的价（如数学 8.10）与频道的价（导演拉到 3.00）
   *   会在同一张图上每秒互相覆盖 —— 这才是真正的问题。
   *
   *   因此：**同一时刻只能有一个行情源拥有者。**
   *   进频道 → 全局让出；离开频道 → 全局收回去。
   */
  function suspend(): void {
    suspended.value = true
    // 行情域交给频道（channel store 紧接着会调 setPriceScope(id)）。
    // 这里先置 null 的用意：**让出期间不存在任何“当前行情域”**，
    // 万一 setPriceScope 没被调到，也不会拿上一轮频道的价去算 Mode A 的仓。
    priceScopeChannelId.value = null
    // 断开全局连接（不再自动重连），并清掉 Mode A 的行情与 K 线缓存 ——
    // 残留的 Mode A 历史会被 K 线图当成频道历史画出来（见 market.historyEnabled）。
    // ⚠️ 走 teardownClient（含 dispose），不能用 close —— 否则监听泄漏。
    teardownClient('进入频道，行情源切换')
    connectionState.value = 'idle'
    connectionMessage.value = '未连接（频道模式）'
    resetPrices()
  }

  /** 收回行情源（离开频道时调用） */
  function resume(): void {
    if (!suspended.value) return
    suspended.value = false
    // 回到全局行情：行情域相应置回 Mode A（null）
    priceScopeChannelId.value = null
    connect()
  }

  /**
   * 声明「接下来这一路行情属于哪个域」（由 channel store 调用）。
   *
   * :param channelId 频道 ID；null 表示 Mode A 全局行情
   *
   * ★ 为什么不把它做成一个 getter（如“看 channel store 的当前频道”）
   *   game store 不 import channel store（依赖方向是 channel → game），
   *   反向 import 会形成循环依赖；而且“行情域”本来就该由**谁接的 WS**
   *   来声明，而不是由“当前在哪个频道页面”推断（两者在切换的瞬间会不一致）。
   */
  function setPriceScope(channelId: number | null): void {
    priceScopeChannelId.value = channelId
  }

  /** 清空行情与 K 线缓存（不清新闻/持仓 —— 那些由 reset() 负责） */
  function resetPrices(): void {
    Object.keys(prices).forEach((key) => delete prices[key])
    Object.keys(prevPrices).forEach((key) => delete prevPrices[key])
    lastTickAt.value = 0
    eventTag.value = null
    // K 线状态与本地桶一起清 —— 它属于「行情数据」，与上面的 prices 同生命周期
    useMarketStore().reset()
  }

  /**
   * 注入一帧行情（**供 channel store 转交频道 tick**）。
   *
   * 为什么频道行情也要写进本 store 而不是自建一份：
   *   K 线图、下单面板、行情列表都读本 store 的 prices。
   *   若频道另建一套价格，那些组件全都要改造成「双模式读两个源」——
   *   改动面大且容易漏。把频道 tick 喂进同一条管道，
   *   保住「页面只认一个价格源」这个简单结构。
   *   前提正是 suspend()：同一时刻只有一路 tick 在写。
   */
  function ingestPrices(data: WsPricesData, tsMs?: number): void {
    handlePrices(data, tsMs)
  }

  /** 清空所有行情状态（切换账号/重置时用，避免上一个账号的新闻残留） */
  function reset(): void {
    // 切换账号/重置时把「让出」状态也复位：
    // 否则登出后再登录会停留在「频道模式」，全局行情永远不连。
    suspended.value = false
    // 行情域一并复位（否则会把上一个账号的频道价当成本次行情域）
    priceScopeChannelId.value = null
    Object.keys(prices).forEach((key) => delete prices[key])
    Object.keys(prevPrices).forEach((key) => delete prevPrices[key])
    news.value = []
    activeEvent.value = null
    liquidations.value = []
    achievements.value = []
    lastTickAt.value = 0
    eventTag.value = null
    // K 线相关状态（历史缓存、实时桶）一并清掉 —— 属于「行情数据」，
    // 与本 store 的新闻/事件同生命周期。
    useMarketStore().reset()
    // 持仓/订单/规则也清掉：它们是**上一个账号的私有数据**，
    // 切换账号后残留会让玩家看到别人的持仓。
    usePositionStore().reset()
    // 成就与 toast 队列同样清（否则排队中的上一个人的成就会弹给下一个人）
    useAchievementStore().reset()
    // 信号通知（Toast / 弹窗）也必须清 —— 否则上一个人的事件
    // 会在新账号登录后突然弹出来（尤其是全屏弹窗，看起来像出了事）。
    useSignalStore().reset()
  }

  return {
    // state
    client,
    connectionState,
    connectionMessage,
    anonymous,
    lastCloseCode,
    prices,
    prevPrices,
    lastTickAt,
    eventTag,
    news,
    activeEvent,
    liquidations,
    achievements,
    serverTimeOffsetMs,
    suspended,
    priceScopeChannelId,
    // getters
    isConnected,
    isMarketStalled,
    showConnectionBanner,
    recentNews,
    hasPrices,
    priceOf,
    directionOf,
    changePctOf,
    // actions
    connect,
    disconnect,
    reconnect,
    syncAuth,
    suspend,
    resume,
    setPriceScope,
    resetPrices,
    ingestPrices,
    // ★ 行情熔断：暴露出来供测试直接调用（也便于将来 WS 之外的其他入口复用）。
    //   ⚠️ 它同时是 `ws.on('circuit_breaker', ...)` 的处理体 —— 不要在别处再实现一遍。
    handleCircuitBreaker,
    reset,
    shiftLiquidation,
    shiftAchievement,
  }
})

/**
 * 文件路径: frontend/src/stores/position.ts
 * 用途: 持仓与订单 store —— 持仓/订单列表、下单、平仓、全平、交易规则（杠杆上限）。
 *
 * 它为什么同时管「交易规则」
 * ------------------------------------------------------------------
 *   杠杆上限由**纯资金**决定，而纯资金 = 余额 − 贷款 − 利息 − 浮盈。
 *   也就是说「杠杆上限」不是静态配置，而是**账户状态的一部分** ——
 *   下单、平仓、借款都会改变它。把它和持仓放在同一个 store，
 *   才能保证「刷新持仓」时顺带刷新上限，不会出现两者互相矛盾。
 *
 * ★★ 一个必须处理的真实体验陷阱（实测复现）★★
 *   下单会扣保证金与手续费 → 余额下降 → **纯资金可能跌破杠杆档位门槛**。
 *   实测数据：新账号纯资金 100,000（属「≥10 万」档 → 上限 500 倍），
 *   下一笔 100 手 @500x 的单（保证金 1.62 + 手续费 0.081）后，
 *   纯资金变成 99,998.299 → 跌破 10 万门槛 → **上限直接降到 100 倍**。
 *
 *   这是设计文档明确规定的（「纯资金降到门槛以下，杠杆上限立刻降，
 *   但已有高杠杆持仓不动」），**不是 bug**。
 *   但如果不加处理，玩家的感受是「我刚下完单，滑块就莫名其妙只能拖到 100 了」。
 *
 *   因此本 store 做了两件事：
 *     1) `clampLeverage()` —— 面板每次渲染前把杠杆夹取到 [0, leverage_max]
 *     2) `leverageDroppedFrom` —— 记录「上限从多少降到了多少」，
 *        面板据此显示一条明确提示，把原因讲清楚
 *
 * 为什么强平通知由 game store 转交（而不是本 store 自己连 WS）
 * ------------------------------------------------------------------
 *   后端规定「同一用户只能有一条 WS 连接」（新连接以 4009 顶掉旧的）。
 *   连接由 stores/game.ts 独占持有；本 store 提供一个 `handleLiquidation()`
 *   供它调用（单向依赖：game → position）。
 *   若本 store 自己再连一条，两条会持续互踢 —— 表现为「行情/持仓一会有一会没有」。
 */

import { defineStore } from 'pinia'
import { computed, ref, shallowRef } from 'vue'

import {
  closeAllPositions as apiCloseAll,
  closePosition as apiClosePosition,
  describeTradeError,
  getOrders as apiGetOrders,
  getRules as apiGetRules,
  placeOrder as apiPlaceOrder,
} from '@/api/trade'
import { getPositions as apiGetPositions } from '@/api/position'
import { resetAccount as apiResetAccount } from '@/api/account'
import { useUserStore } from '@/stores/user'
import { MAINTENANCE_MARGIN_TIERS, maintenanceMarginFor as maintenanceMarginForTier } from '@/utils/constants'
import type { AccountResetResponse, OrderCreateRequest, TradeRules } from '@/types/api'
import type { MaintenanceMarginTier } from '@/types/api'
import type {
  CloseAllResult,
  CloseResult,
  Order,
  OrderResult,
  Position,
  PositionList,
} from '@/types/model'
import type { WsLiquidationData } from '@/types/ws'

/** 最近一次强平通知（供弹窗消费） */
export interface LiquidationEvent extends WsLiquidationData {
  /** 本地收到的时刻（epoch ms） */
  at: number
}
export const usePositionStore = defineStore('position', () => {
  const userStore = useUserStore()

  // =========================================================================
  // state
  // =========================================================================
  /**
   * 持仓列表。
   *
   * 用 shallowRef：持仓是**整批替换**的数据（每次从接口取最新），
   * 不存在「改其中一个字段」的场景。深层响应式会把每个 Position 的
   * 十几个字段都变成 proxy，纯属浪费（持仓可能有几十条，且随行情频繁刷新）。
   */
  const positions = shallowRef<Position[]>([])

  /** 订单列表（默认只保留最近一批，用于「我的订单」抽屉） */
  const orders = shallowRef<Order[]>([])

  /** 账户汇总（保证金合计、浮盈、权益、保证金率） */
  const summary = ref<PositionList | null>(null)

  /** 交易规则 + 杠杆上限（纯资金相关） */
  const rules = ref<TradeRules | null>(null)

  /** 加载状态 */
  const loadingPositions = ref(false)
  const loadingOrders = ref(false)
  const submitting = ref(false)

  /** 上一次操作的错误信息（面板内联显示，不走全局 toast） */
  const lastError = ref<string | null>(null)

  /**
   * 杠杆上限「下降了」的记录。
   *
   * 为什么需要它：见文件头说明。
   * 面板据此提示「因纯资金跌到 10 万以下，杠杆上限已从 500 降到 100」。
   * 消费后置为 null（避免一直挂在界面上）。
   */
  const leverageDroppedFrom = ref<number | null>(null)

  /** 最近一次强平通知（未消费） */
  const pendingLiquidation = ref<LiquidationEvent | null>(null)

  /**
   * 待展示的「上天台」通知（**由强平弹窗在关闭时移交**）。
   *
   * ★ 为什么要这个中间状态，而不是让两个组件各自监听 pendingLiquidation：
   *   LiquidationModal 与 RooftopScreen 都在 App.vue 里全局挂载，
   *   两者注册 watcher 的**顺序**决定谁先看到通知 —— 谁先看到谁先消费，
   *   另一个就再也看不到（因为消费后 pendingLiquidation 就变 null 了）。
   *   这种“谁先注册谁赢”的实现极其脆弱：以后调整 App.vue 里两行的顺序
   *   就会静默坏掉，而且报错完全指不出原因。
   *
   *   改成显式移交：
   *     收到强平通知 → 弹窗展示（3 秒锁定）→ 玩家点确认关闭
   *        → 若去向是 rooftop，弹窗把通知**移交给** rooftopNotice
   *        → 上天台画面接着展示
   *   时序完全确定，与组件挂载顺序无关，也符合实际体验
   *   （先看到「亏了多少」，点确认后才到天台）。
   */
  const rooftopNotice = ref<LiquidationEvent | null>(null)

  /** 是否已至少成功加载过一次（用于区分「首次加载」与「刷新」） */
  const loaded = ref(false)

  // =========================================================================
  // getters
  // =========================================================================
  /** 持仓笔数 */
  const positionCount = computed(() => positions.value.length)

  /** 是否有持仓 */
  const hasPositions = computed(() => positions.value.length > 0)

  /** 当前杠杆上限（规则未加载时回退 100，即最低档，宁保守不冒险） */
  const leverageMax = computed(() => rules.value?.leverage_max ?? 100)

  /** 杠杆下限（恒为 0） */
  const leverageMin = computed(() => rules.value?.leverage_min ?? 0)

  /** 纯资金（规则未加载时为 null，面板显示「—」） */
  const pureCapital = computed(() => rules.value?.pure_capital ?? null)

  /** 手续费率（用于预估；未加载时回退 0.0001 = 0.01%） */
  const feeRate = computed(() => rules.value?.fee_rate ?? 0.0001)

  /**
   * 维持保证金率（爆仓线）—— **高杠杆档 / 旧口径**（0.5%）。
   *
   * ⚠️ 自 A145 起门槛按杠杆分档，**不要再拿它当作“全系统唯一的爆仓线”**：
   *   · 想看“某个杠杆的门槛” → `maintenanceMarginFor(leverage)`
   *   · 想看“某笔持仓的门槛” → `marginForPosition(position)`
   *   · 想看“账户级判定门槛” → `accountMaintenanceMargin`
   *   直接用这个值会在低杠杆下**静默偏高**（把 0.10% 当成 0.50%，差 5 倍）。
   *   保留它是因为：旧持仓（maintenance_margin_rate = null）确实按 0.5% 算。
   */
  const maintenanceMargin = computed(() => rules.value?.maintenance_margin ?? 0.005)

  /** 后端下发的分档表（旧后端没有这个字段 → 由 constants 的回退表兜底） */
  const maintenanceMargins = computed<readonly MaintenanceMarginTier[]>(
    () => rules.value?.maintenance_margins ?? MAINTENANCE_MARGIN_TIERS,
  )

  /**
   * 按**杠杆**取维持保证金率（爆仓线）。
   *
   * ★ 与后端 `services.position.maintenance_margin_for_leverage` 同口径：
   *   0 → 1 倍；边界含端点（10 倍 0.10% / 11 倍 0.25%）。
   *   下单面板的风险提示与预估都要用它 ——
   *   否则玩家在 1 倍杠杆下看到的爆仓线会是 0.5%（实际 0.10%，差 5 倍）。
   */
  function maintenanceMarginFor(leverage: number): number {
    return maintenanceMarginForTier(leverage, maintenanceMargins.value)
  }

  /**
   * 取**某笔持仓**的爆仓线。
   *
   * ★★ 为什么不能用全局值：门槛在**开仓时锁定**（分档），不同持仓可以不同；
   *   旧持仓的 `maintenance_margin_rate` 为 null → 回退到全局 0.5%（旧规则）。
   *   持仓列表的逐行着色/强平价估算必须走这个函数。
   */
  function marginForPosition(position: {
    leverage: number
    maintenance_margin_rate?: number | null
  }): number {
    const locked = position.maintenance_margin_rate
    if (typeof locked === 'number' && Number.isFinite(locked)) return locked
    // null = 改制前的旧持仓，与后端 position_maintenance_margin 一致地回退到旧规则
    return maintenanceMargin.value
  }

  /**
   * **账户级**爆仓线 = 全部持仓门槛里的**最大值**。
   *
   * ★★ 为什么是 max：后端的账户级判定就是「**任意一笔**自身门槛被击穿」，
   *   而 `ratio ≤ 门槛_i` 对某个 i 成立  ⇔  `ratio ≤ max(门槛_i)`。
   *   所以取 max 与后端的强平条件**逐字等价** —— 账户徽标变红的那一刻，
   *   就是后端真的会开始强平的那一刻（不会出现“界面红但不清仓”或反向）。
   *   无持仓时退回全局值（此时用不到，只是避免无意义的值）。
   */
  const accountMaintenanceMargin = computed(() => {
    const list = positions.value
    if (list.length === 0) return maintenanceMargin.value
    return list.reduce((acc, p) => Math.max(acc, marginForPosition(p)), 0)
  })

  /** 最小手数 */
  const minQuantity = computed(() => rules.value?.min_quantity ?? 1)

  /** 限价单有效期（秒） */
  const limitOrderTtlS = computed(() => rules.value?.limit_order_ttl_s ?? 180)

  /** 账户余额（优先取用户档案里的实时值，回退到汇总） */
  const balance = computed<number | null>(
    () => userStore.profile?.balance ?? summary.value?.balance ?? null,
  )

  /**
   * 账户权益（= 可用余额 + 占用保证金 + 全部持仓浮盈，即**净值**）。
   *
   * ★ 与「余额」的区别：余额是**可用资金**（开仓时已扣掉占用保证金），
   *   只在成交时变动；权益含已冻结的保证金且随行情实时变动。
   *   爆仓看的是权益，不是余额 —— 因此界面必须把两者分开显示。
   *
   * ⚠️ 不能写成「余额 + 浮盈」：那少一个保证金，保证金率会变成负数（历史 P0）。
   *   这里直接用后端给的 account_equity，**不在前端重算**：
   *   它已经是权威值，重算只会引入与后端不一致的风险。
   */
  const accountEquity = computed<number | null>(() => summary.value?.account_equity ?? null)

  /** 合计占用保证金（后端 total_margin） */
  const totalMargin = computed<number | null>(() => summary.value?.total_margin ?? null)

  /** 合计浮动盈亏（后端 total_unrealized_pnl） */
  const totalUnrealizedPnl = computed<number | null>(
    () => summary.value?.total_unrealized_pnl ?? null,
  )

  /**
   * 保证金率（后端算好的；无持仓时为 null）。
   *
   * ⚠️ 后端把 `Infinity`（无持仓 = 无穷安全）转成了 null，
   *    因此 null 的含义是「无持仓」而不是「数据缺失」，前端要分开描述。
   */
  const marginRatio = computed<number | null>(() => summary.value?.margin_ratio ?? null)

  /**
   * 是否资不抵债（余额 < 0）—— 即「上天台」的前提，也是重置的允许条件。
   *
   * 与后端 services/account.can_reset 完全同一判据（严格小于 0；等于 0 不行）。
   */
  const isInsolvent = computed(() => {
    const value = balance.value
    return value !== null && value < 0
  })

  /**
   * 距离**下一档**杠杆还差多少纯资金。
   *
   * 这是本游戏的一个正反馈点：让玩家知道「再赚 4 万就能开到 1000 倍」，
   * 比只显示「当前最多 500 倍」更有驱动力。
   * 返回 null 表示已在最高档（无下一档）。
   */
  const nextTier = computed<{ need: number; max_leverage: number } | null>(() => {
    const current = rules.value
    if (!current) return null

    const pure = current.pure_capital
    // 档位表是从高到低排列的，找第一个「门槛高于当前纯资金」的档位
    for (const tier of current.leverage_tiers) {
      if (tier.threshold > pure) {
        return { need: tier.threshold - pure, max_leverage: tier.max_leverage }
      }
    }
    return null // 已在最高档
  })

  // =========================================================================
  // actions：查询
  // =========================================================================
  /**
   * 拉取交易规则（纯资金 + 杠杆上限）。
   *
   * 失败**不抛**：规则拉不到时面板回退到最保守的 100 倍上限并允许下单，
   * 由后端做最终校验（后端才是真源，前端只是提前给出友好提示）。
   */
  async function fetchRules(): Promise<void> {
    try {
      const data = await apiGetRules()

      // 记录「上限下降」以便提示（见文件头说明）
      const previousMax = rules.value?.leverage_max
      if (previousMax !== undefined && data.leverage_max < previousMax) {
        leverageDroppedFrom.value = previousMax
      }

      rules.value = data
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[position] 交易规则加载失败：', error)
    }
  }

  /**
   * 拉取持仓列表与账户汇总。
   *
   * 同时刷新规则：因为纯资金依赖浮盈，而浮盈随行情变化 ——
   * 只刷持仓不刷规则，会出现「持仓浮盈涨了，但杠杆上限还是旧的」。
   */
  async function fetchPositions(): Promise<void> {
    loadingPositions.value = true
    try {
      // 静态引入 api/position（不在函数体里动态 import ——
      // 那会触发 Vite 的「动态/静态混用」构建警告，见 api/position.ts 文件头说明）
      const data = await apiGetPositions()
      positions.value = data.items ?? []
      summary.value = data
      loaded.value = true

      // 余额可能与本地缓存不一致（结算/分红/手续费都会改它），顺手校准顶栏
      if (typeof data.balance === 'number') {
        userStore.patchProfile({ balance: data.balance })
      }
    } catch (error) {
      lastError.value = describeTradeError(error)
      // eslint-disable-next-line no-console
      console.warn('[position] 持仓加载失败：', error)
    } finally {
      loadingPositions.value = false
    }

    // 与持仓并行刷新规则（两者都依赖账户状态，必须同批更新）
    await fetchRules()
  }

  /** 拉取订单列表 */
  async function fetchOrders(symbol?: string): Promise<void> {
    loadingOrders.value = true
    try {
      const page = await apiGetOrders(symbol ? { symbol } : undefined)
      orders.value = page.items ?? []
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[position] 订单加载失败：', error)
    } finally {
      loadingOrders.value = false
    }
  }

  /** 刷新一切（页面初始化、以及任何写操作之后） */
  async function refresh(): Promise<void> {
    await Promise.all([fetchPositions(), fetchOrders()])
  }

  // =========================================================================
  // actions：写操作
  // =========================================================================
  /**
   * 下单。
   *
   * 成功 → 刷新持仓与规则（因为余额/纯资金/杠杆上限都变了）。
   * 失败 → **不抛异常**，而是把友好文案写进 lastError 并返回 null，
   *        这样调用方（表单）不必写 try/catch，也不会漏掉错误展示。
   *
   * @returns 成功返回 OrderResult；失败返回 null（原因见 lastError）
   */
  async function placeOrder(payload: OrderCreateRequest): Promise<OrderResult | null> {
    if (submitting.value) return null // 防重复提交
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiPlaceOrder(payload)

      // ★ 关键：下单后必须刷新规则。实测中「下一笔 100 手 @500x 的单」
      //   会让纯资金跌破 10 万门槛，杠杆上限从 500 掉到 100。
      //   若不刷新，面板会继续显示 500，玩家再次下单就会被后端拒绝。
      await fetchPositions()

      return result
    } catch (error) {
      // 把后端 detail 里的数字拼进文案（差多少钱、上限多少倍）
      lastError.value = describeTradeError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  /**
   * 平仓（支持部分平仓）。
   *
   * @param positionId 持仓 ID
   * @param quantity   不传 = 全平
   */
  async function closePosition(positionId: number, quantity?: number): Promise<CloseResult | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiClosePosition(positionId, quantity)
      await fetchPositions()
      return result
    } catch (error) {
      lastError.value = describeTradeError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  /** 一键全平 */
  async function closeAll(): Promise<CloseAllResult | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiCloseAll()
      await fetchPositions()
      return result
    } catch (error) {
      lastError.value = describeTradeError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // actions：强平通知（由 game store 转交）
  // =========================================================================
  /**
   * 收到强平通知。
   *
   * 由 stores/game.ts 在收到 `liquidation` 消息时调用（见文件头说明）。
   *
   * 为什么要在这里处理而不只是弹窗：
   *   强平会改变持仓与余额，因此必须**立即刷新数据**。
   *   若只弹窗不刷新，玩家关掉弹窗后看到的还是被强平前的持仓列表 ——
   *   他会以为「我的仓位还在」，这是最危险的一种界面状态。
   */
  function handleLiquidation(data: WsLiquidationData): void {
    pendingLiquidation.value = { ...data, at: Date.now() }

    // 余额若随通知带来，先同步（让顶栏立刻正确，不必等接口回来）
    if (typeof data.balance_after === 'number') {
      userStore.patchProfile({ balance: data.balance_after })
    }

    // 强制刷新持仓与规则（掉线也不怕：fetchPositions 内部会处理失败）
    void fetchPositions()
  }

  // =========================================================================
  // actions：实时行情 → 持仓（本地重算，不发请求）
  // =========================================================================
  /**
   * 金额量化到 4 位小数（与后端 MONEY_QUANT = Numeric(18,4) 对齐）。
   *
   * 为什么要量化：浮盈是每 500ms 重算一次的数，若不收敛，
   * 界面会出现 39.99999999999999 这种尾巴（且与后端对不上）。
   */
  function round4(value: number): number {
    return Math.round(value * 10000) / 10000
  }

  /**
   * 取一笔持仓所属的「行情域」：null = Mode A 全局；数字 = 频道 id。
   *
   * ⚠️ 用 `?? null` 把 `undefined`（较早的接口/缓存数据）与 null 归一，
   *    否则同一个 Mode A 会因为 undefined ≠ null 而永远匹配不上。
   */
  function scopeOf(position: Position): number | null {
    return position.channel_id ?? null
  }

  /**
   * 【P0 修复】把一帧行情应用到持仓：本地重算当前价、浮动盈亏、收益率、名义价值，
   * 并重算账户汇总（合计保证金、合计浮盈、权益、保证金率）。
   *
   * 由 `stores/game.ts` 在每帧 tick/snapshot 之后调用
   * （Mode A 与频道 tick 都会经过同一条管道，见 game.handlePrices）。
   *
   * ★★ 修的是什么 ★★
   *   修复前：`current_price` / `unrealized_pnl` 只在 `fetchPositions()` 时赋值，
   *   而前端**没有任何轮询** —— 挂载、下单、平仓、强平、侧边栏导航才拉一次。
   *   于是 K 线在跳、持仓的「当前价」却永远停在开仓价，浮动盈亏恒为 0.00。
   *
   * ★ 公式与后端 services/position **逐项一致**（否则界面与后端会对不上）：
   *      做多 pnl = (当前价 − 开仓价) × 数量
   *      做空 pnl = (开仓价 − 当前价) × 数量
   *      roe      = pnl ÷ 保证金（保证金为 0 时为 null）
   *      名义价值 = 当前价 × 数量
   *      权益     = 可用余额 + Σ保证金 + Σ浮盈     （**净值**，不是“余额 + 浮盈”）
   *      保证金率 = (权益 − Σ保证金) ÷ Σ保证金     （无持仓时 null，与后端的 Infinity → null 一致）
   *
   * ★ 为什么权益要把「占用保证金」加回来：
   *   开仓时保证金已从余额里扣掉（冻结），所以 balance 是**可用资金**。
   *   漏加这一项会把保证金减两次 → 保证金率变负 → 一开仓就爆仓（历史 P0）。
   *   详见 services/position.account_equity 的长说明（后端同一条推导）。
   *
   * ★ 为什么按「行情域」过滤（channelId 参数）：
   *   同一账户可能同时持有 Mode A（channel_id = null）与频道仓。
   *   而 prices 里只有**当前这一路**的价 —— 把它套到另一域的仓上，
   *   会算出一个看似正常、实则完全错的浮盈亏。因此只重算同域的仓，
   *   不同域的仓保持上一次的已知值（诚实：它是旧值，不是错的模拟值）。
   *
   * ★ 性能：只在**某个格子的价真的变了**时才替换数组（shallowRef →
   *   整组替换会触发重渲染，而重渲染是有代价的），
   *   价格没动时直接 return，一次分配都不做。
   *
   * ⚠️ 本函数**不碰** userStore.balance（余额的变动只发生在成交/结算/分红/贷款，
   *    由后端推送与接口返回）。它只是用当前余额把权益重算一次。
   *
   * @param prices    品种代码 → 最新价（缺的品种跳过）
   * @param channelId 这一路行情所属的域：null = Mode A；数字 = 频道 id
   */
  function applyMarketPrices(prices: Record<string, number>, channelId: number | null): void {
    const list = positions.value
    if (list.length === 0) return

    let changed = false
    const next: Position[] = list.map((position) => {
      // 已平仓的仓不参与（后端也不把它算进权益/保证金），也不该跟行情
      if (position.status !== 'open') return position
      // 只重算与这一路行情**同域**的仓（见上方说明）
      if (scopeOf(position) !== channelId) return position

      const price = prices[position.symbol]
      if (typeof price !== 'number' || !Number.isFinite(price) || price <= 0) return position
      // 价格没变 → 保留**同一个对象引用**（既不重渲染，也不重建对象）
      if (price === position.current_price) return position

      changed = true
      const qty = position.quantity
      const pnl = round4(
        position.side === 'long'
          ? (price - position.entry_price) * qty
          : (position.entry_price - price) * qty,
      )
      const margin = position.margin

      return {
        ...position,
        current_price: price,
        unrealized_pnl: pnl,
        // 收益率：保证金为 0 只可能出现在脏数据里，直接相除会得到 Infinity → 显式判零
        roe: margin === 0 ? null : pnl / margin,
        notional: round4(price * qty),
      }
    })

    if (!changed) return

    // shallowRef 数组：必须**整组替换**才会触发视图更新（改字段不会）
    positions.value = next
    recomputeSummary()
  }

  /**
   * 用本地最新的持仓重算账户汇总（保持「汇总 = 明细之和」这一不变式）。
   *
   * ★ 为什么必须重算汇总而不能只改明细：
   *   若浮盈随 tick 跳、而权益/保证金率仍是上一次接口的快照，
   *   界面上会出现「浮亏在涨、保证金率却不动」的矛盾 ——
   *   而保证金率是玩家判断“离爆仓还有多远”的唯一依据，
   *   一个停滞的保证金率比没有还危险（它会让人以为还安全）。
   *
   * ★ 余额取 `balance` getter（优先用户档案里的实时值）：
   *   分红/结算/贷款会改余额，且由 player_update 直接推进 profile，
   *   比 summary.balance（上一次列表请求时的值）更新。
   *
   * ⚠️ 无持仓时保证金率给 null（与后端把 Infinity 转成 null 一致），
   *    界面据此显示「无持仓」而不是 0%（0% 会被误读为已爆仓）。
   */
  function recomputeSummary(): void {
    const current = summary.value
    if (!current) return

    const open = positions.value.filter((item) => item.status === 'open')

    let marginSum = 0
    let pnlSum = 0
    for (const item of open) {
      marginSum += item.margin
      pnlSum += item.unrealized_pnl
    }
    const totalMarginValue = round4(marginSum)
    const totalPnlValue = round4(pnlSum)

    // 可用余额：优先用档案里的实时值（见上方说明）
    const available = balance.value ?? current.balance
    const equity = round4(available + totalMarginValue + totalPnlValue)

    summary.value = {
      ...current,
      items: positions.value,
      count: positions.value.length,
      total_margin: totalMarginValue,
      total_unrealized_pnl: totalPnlValue,
      account_equity: equity,
      margin_ratio: totalMarginValue > 0 ? (equity - totalMarginValue) / totalMarginValue : null,
    }
  }

  /** 消费强平通知（弹窗展示完调用，避免重复弹） */
  function consumeLiquidation(): LiquidationEvent | null {
    const event = pendingLiquidation.value
    pendingLiquidation.value = null
    return event
  }

  /**
   * 把「上天台」通知移交出去（**由强平弹窗在关闭时调用**）。
   *
   * 调用时机很关键：必须在弹窗玩家已完成确认、即将关闭时调用，
   * 这样上天台画面紧接着出现，两个画面不会叠在一起（见 rooftopNotice 说明）。
   */
  function handoffRooftop(data: WsLiquidationData): void {
    const code = data.action_code ?? data.action?.code ?? null
    if (code !== 'rooftop') return // 只移交上天台，其它去向不需要额外画面
    rooftopNotice.value = { ...data, at: Date.now() }
  }

  /** 消费上天台通知（上天台画面展示完调用） */
  function consumeRooftop(): LiquidationEvent | null {
    const event = rooftopNotice.value
    rooftopNotice.value = null
    return event
  }

  /** 消费「杠杆上限下降」提示 */
  function consumeLeverageDrop(): number | null {
    const value = leverageDroppedFrom.value
    leverageDroppedFrom.value = null
    return value
  }

  // =========================================================================
  // actions：账号重置（「重新开始」）
  // =========================================================================
  /**
   * 重置账号（「重新开始」）。
   *
   * ❗ **不可逆**：余额回初始资金、持仓全清、欠款全免。
   *    调用方（RooftopScreen）必须先二次确认。
   *
   * 重置成功后必须做三件事，缺一不可：
   *   1) 立即拉一次持仓/规则（本地缓存里还是旧世界的持仓与负数余额）
   *   2) 同步顶栏余额（从负数跳到 10 万，不刷新会让人以为没生效）
   *   3) 返回结果给调用方，用于展示「你被清掉了什么」
   *
   * :return 成功返回结果；失败返回 null（原因见 lastError）
   */
  async function resetAccount(): Promise<AccountResetResponse | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiResetAccount()

      // 同步用户档案里的余额（顶栏与下单面板都用它）
      userStore.patchProfile({ balance: result.balance_after })

      // 清掉本地可能残留的负数余额与旧持仓，再拉一遍真实状态。
      // ⚠️ 顺序很重要：先 reset 清缓存，再 fetch —— 反过来会把旧数据拉回来。
      reset()
      await fetchPositions()

      return result
    } catch (error) {
      lastError.value = describeTradeError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // actions：工具
  // =========================================================================
  /**
   * 把杠杆夹取到当前允许区间 [leverage_min, leverage_max]。
   *
   * ★ 面板在提交前必须调用它。理由见文件头说明：
   *   纯资金可能因刚下的单而跌破档位门槛，此时滑块上的旧值已不被后端接受。
   *   夹取比「让后端报错」体验好得多（后端仍会校验，这是双保险）。
   */
  function clampLeverage(value: number): number {
    const min = leverageMin.value
    const max = leverageMax.value
    if (!Number.isFinite(value)) return Math.min(1, max)
    return Math.max(min, Math.min(Math.floor(value), max))
  }

  /**
   * 预估下单所需资金（保证金 + 手续费）。
   *
   * 公式与后端 services.trade 完全一致，仅用于**面板实时预览**：
   *   有效杠杆 = 杠杆 === 0 ? 1 : 杠杆
   *   保证金   = 价格 × 数量 ÷ 有效杠杆
   *   手续费   = 价格 × 数量 × 费率
   *   所需资金 = 保证金 + 手续费
   *
   * ⚠️ 这只是预览。最终以**后端返回值**为准（OrderResult 里有 margin/fee/required）。
   *    前端预览与后端计算必须一致，但前端无权决定实际扣多少。
   */
  function estimateCost(
    price: number,
    quantity: number,
    leverage: number,
  ): { margin: number; fee: number; required: number; effectiveLeverage: number } | null {
    if (!Number.isFinite(price) || !Number.isFinite(quantity) || price <= 0 || quantity <= 0) {
      return null
    }

    const effective = leverage === 0 ? (rules.value?.zero_leverage_effective ?? 1) : leverage
    const notional = price * quantity
    const margin = notional / effective
    const fee = notional * feeRate.value

    // 金额保留 4 位小数（与后端 MONEY_QUANT 一致），避免预览出现长浮点尾巴
    const round = (value: number): number => Math.round(value * 10000) / 10000

    return {
      margin: round(margin),
      fee: round(fee),
      required: round(margin + fee),
      effectiveLeverage: effective,
    }
  }

  /** 清空（登出 / 切换账号时调用） */
  function reset(): void {
    positions.value = []
    orders.value = []
    summary.value = null
    rules.value = null
    lastError.value = null
    leverageDroppedFrom.value = null
    pendingLiquidation.value = null
    rooftopNotice.value = null
    loaded.value = false
  }

  return {
    // state
    positions,
    orders,
    summary,
    rules,
    loadingPositions,
    loadingOrders,
    submitting,
    lastError,
    loaded,
    // ★ 面板要靠它显示「上限下降了」的提示（见文件头说明）。
    //   第一版漏了导出，模板引用时报 TS2339 —— 这类「忘了放进 return」的错误
    //   在 setup store 里很常见，因为 TS 只能从返回类型推断 store 的成员。
    leverageDroppedFrom,
    pendingLiquidation,
    rooftopNotice,
    // getters
    positionCount,
    hasPositions,
    leverageMin,
    leverageMax,
    pureCapital,
    feeRate,
    maintenanceMargin,
    // ★ A145：分档表的两个入口（面板与持仓列表都用它们，不再直接用 maintenanceMargin）
    //   漏导出会在模板里报 TS2339 —— 本项目踩过（见下方 leverageDroppedFrom 的注释）
    maintenanceMargins,
    maintenanceMarginFor,
    marginForPosition,
    accountMaintenanceMargin,
    minQuantity,
    limitOrderTtlS,
    balance,
    accountEquity,
    totalMargin,
    totalUnrealizedPnl,
    marginRatio,
    isInsolvent,
    nextTier,
    // actions
    fetchRules,
    fetchPositions,
    fetchOrders,
    refresh,
    placeOrder,
    closePosition,
    closeAll,
    handleLiquidation,
    applyMarketPrices,
    consumeLiquidation,
    handoffRooftop,
    consumeRooftop,
    consumeLeverageDrop,
    clampLeverage,
    estimateCost,
    resetAccount,
    reset,
  }
})

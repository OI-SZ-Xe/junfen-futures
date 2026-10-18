/**
 * 文件路径: frontend/src/stores/strategy.ts
 * 用途: AI 量化策略的全局状态（市场列表 / 当前策略详情 / 日志）。
 *
 * ★★ 两条设计原则
 *
 *   1) **写操作的响应直接写回 state**
 *      后端的 unlock / create / start / deposit 等都返回**操作后的最新对象**。
 *      若写完再发一次 GET，会出现"池子余额先跳一下再变"的闪烁
 *      （尤其是在手机上，两次请求的时间差肉眼可见）。
 *      所以每个 action 都把自己的返回值直接灌进 state。
 *
 *   2) **不轮询**
 *      运行面板需要"看起来在动"。但每 10 秒轮询详情会让手机发热、
 *      而且在多人低配环境下会放大后端压力。
 *      本 store 只在**进入页面 / 手动操作**时刷新。
 *      ⚠️ 面板上的"AI 自述"是本地定时器，不是数据轮询 —— 两者不要混淆。
 *      ⚠️ 后端已会推送 `strategy_insufficient` / `strategy_liquidated` 两个帧
 *         （只发给策略本人），但**前端尚未接线消费**（未实现，如实标注）：
 *         目前玩家靠进页面或看日志发现策略停了。若要做实时提示，
 *         应在 stores/game 的 WS 分发里加两个分支 → 本 store 的 refresh。
 *
 * ★ 密码只在本模块的参数里出现一次，**绝不写进 state**：
 *   Pinia 的 state 会被 devtools 完整打印，也会被序列化进快照。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  createStrategy as apiCreate,
  depositToStrategy as apiDeposit,
  describeStrategyError,
  fetchStrategyDetail as apiFetchDetail,
  fetchStrategyMarket as apiFetchMarket,
  fetchStrategyLogs as apiFetchLogs,
  pauseStrategy as apiPause,
  forceCloseStrategy as apiForceClose,
  resumeStrategy as apiResume,
  startStrategy as apiStart,
  stopStrategy as apiStop,
  unlockStrategy as apiUnlock,
  withdrawFromStrategy as apiWithdraw,
} from '@/api/strategy'
import type {
  StrategyDetailResponse,
  StrategyLogOut,
  StrategyMarketItem,
  StrategyOut,
} from '@/types/strategy'

export const useStrategyStore = defineStore('strategy', () => {
  // =========================================================================
  // state
  // =========================================================================
  /** 市场列表（3 张卡片） */
  const market = ref<StrategyMarketItem[]>([])
  /** 当前打开的策列详情（null = 未加载） */
  const current = ref<StrategyDetailResponse | null>(null)
  /** 单独的日志列表（详情接口只带最近 20 条，完整列表走 /logs） */
  const logs = ref<StrategyLogOut[]>([])

  /** 加载中（市场 / 详情各自一个，避免互相把对方的界面变成 loading） */
  const marketLoading = ref(false)
  const detailLoading = ref(false)
  /** 正在执行的写操作名（用于禁用按钮，防止双击重复扣钱） */
  const pendingAction = ref<string | null>(null)
  /** 最近一次错误文案（界面顶部横幅用；null = 无错误） */
  const error = ref<string | null>(null)

  // =========================================================================
  // getters
  // =========================================================================
  /** 已解锁的策略代码集合 */
  const unlockedCodes = computed(
    () => new Set(market.value.filter((item) => item.unlocked).map((item) => item.code)),
  )

  /**
   * 当前是否有活跃策略（有则"创建"按钮应禁用）。
   *
   * ★ 判据用**后端下发的 active_strategy_id**，而不是前端自己按 status 过滤：
   *   "活跃"的定义（含 insufficient_funds）只在后端一处维护，
   *   前端若自己判断，一旦后端改了定义就会出现"按钮能点、点了报 409"。
   */
  const activeStrategyId = computed<number | null>(() => {
    const found = market.value.find((item) => item.active_strategy_id !== null)
    return found?.active_strategy_id ?? null
  })

  /**
   * 当前活跃策略的**策略代码**（如 'dual_ma'；没有则为 null）。
   *
   * ★ 为什么需要它（A298）：`active_strategy_id` 是三张卡片共用的**同一个值**，
   *   只能回答“我有没有活跃策略”，回答不了“它属于哪一张卡”。
   *   市场页要的是后者 —— 把“那唯一一张”卡片的按钮改成可点击的「管理此策略」，
   *   否则三张全置灰，玩家连入金/暂停/停止的入口都没有。
   *
   * ⚠️ 旧后端不返回该字段时它恒为 null → 市场页回退到“三张全禁用”的旧行为
   *    （安全但不可用），所以后端必须与前端同版本部署。
   */
  const activeStrategyCode = computed<string | null>(() => {
    const found = market.value.find(
      (item) => typeof item.active_strategy_code === 'string' && item.active_strategy_code,
    )
    return found?.active_strategy_code ?? null
  })

  /** 当前策略对象（详情里那个） */
  const strategy = computed<StrategyOut | null>(() => current.value?.strategy ?? null)

  /** 池子余额构成 */
  const income = computed(() => current.value?.income ?? null)

  /**
   * 合计校验的**差额**（expected − pool_balance）；无数据时为 null。
   *
   * 入金 − AI 消耗 + 交易盈亏 − 占用保证金 == 池子余额
   *
   * ★★ 为什么把差额单独暴露（2026-10-18，A301）
   *   旧实现只有一个布尔，不一致时界面只能写“有差异，请刷新页面”——
   *   但玩家看到的实际问题是“钱就在那里，你说错了那错在哪？”
   *   而差额本身就能回答他（例如正好等于一笔没退还的保证金）。
   *   布尔 + 差额必须来自**同一个计算**：前端不得在页面里另算一份（那是 S8）。
   *
   * ★ 这个校验**有意义**：五项里有三项来自不同来源（字段 / 实时查询），
   *   不一致就说明某处口径错了 —— 它不是个自我满足的恒等式
   *   （见 backend/app/schemas/strategy.py 的 StrategyIncomeSummary 说明）。
   */
  const incomeDelta = computed<number | null>(() => {
    const data = income.value
    if (!data) return null
    const expected =
      data.deposited_total - data.ai_cost + data.trading_pnl - data.occupied_margin
    return expected - data.pool_balance
  })

  /**
   * 合计校验是否通过。
   *
   * ★ 容差为什么是**相对感知**的（2026-10-18，A301）：
   *   金额量级可达 1e8，而 JS 的 Number 是 float64（约 15~16 位有效数字）。
   *   在 1e8 量级下“分”级的浮点噪声约 1e-8，绝对容差 0.01 仍然够用；
   *   但量级再抬（或后端改更高精度序列化）就可能**误报**。
   *   因此取 max(0.01, |池子| × 1e-9)——正常情况仍是 0.01（比分更严）。
   */
  const incomeBalanced = computed<boolean>(() => {
    const data = income.value
    const delta = incomeDelta.value
    if (!data || delta === null) return true
    const tolerance = Math.max(0.01, Math.abs(data.pool_balance) * 1e-9)
    return Math.abs(delta) <= tolerance
  })

  // =========================================================================
  // 内部工具
  // =========================================================================
  /** 统一的错误处理：记下文案并返回 false（不抛，避免按钮点了没反应） */
  function fail(exc: unknown, fallback: string): false {
    // ★ 优先用策略专用的翻译（带“下一步动作”）；它内部已对未知情况回退到后端 message
    error.value = describeStrategyError(exc) || fallback
    return false
  }

  /** 清空错误横幅 */
  function clearError(): void {
    error.value = null
  }

  /**
   * 写操作的外壳：置 pending、清错误、跑 fn、最后复位 pending。
   *
   * ★ 为什么必须置 pending：解锁/入金是**扣钱**操作。
   *   手机上双击一次按钮就会发出两个请求，第二个会分别命中
   *   "已解锁(409)" 或 "扣两次钱"。禁用一个按钮的成本远低于解释这笔钱的去向。
   */
  async function run<T>(name: string, fn: () => Promise<T>): Promise<T | false> {
    if (pendingAction.value !== null) return false
    pendingAction.value = name
    error.value = null
    try {
      return await fn()
    } catch (exc) {
      return fail(exc, '操作失败，请稍后重试')
    } finally {
      pendingAction.value = null
    }
  }

  // =========================================================================
  // actions · 读
  // =========================================================================
  /** 拉策略市场 */
  async function fetchMarket(): Promise<boolean> {
    marketLoading.value = true
    error.value = null
    try {
      const data = await apiFetchMarket()
      market.value = data.strategies
      return true
    } catch (exc) {
      return fail(exc, '加载策略市场失败')
    } finally {
      marketLoading.value = false
    }
  }

  /** 拉策略详情（策略 + 盈亏构成 + 最近日志） */
  async function fetchDetail(id: number): Promise<boolean> {
    detailLoading.value = true
    error.value = null
    try {
      current.value = await apiFetchDetail(id)
      return true
    } catch (exc) {
      return fail(exc, '加载策略详情失败')
    } finally {
      detailLoading.value = false
    }
  }

  /** 拉完整日志 */
  async function fetchLogs(id: number, limit = 100): Promise<boolean> {
    error.value = null
    try {
      logs.value = await apiFetchLogs(id, limit)
      return true
    } catch (exc) {
      return fail(exc, '加载日志失败')
    }
  }

  // =========================================================================
  // actions · 写
  // =========================================================================
  /** 解锁（需密码） */
  async function unlock(code: string, password: string): Promise<boolean> {
    const result = await run('unlock', async () => {
      const data = await apiUnlock(code, password)
      // 后端复用市场响应：直接替换，不必再 GET 一次
      market.value = data.strategies
      return true as const
    })
    return result !== false
  }

  /** 创建（需密码），返回新策略 ID（失败返回 null） */
  async function create(
    code: string,
    params: Record<string, number>,
    password: string,
  ): Promise<number | null> {
    const result = await run('create', async () => {
      const data = await apiCreate(code, params, password)
      // 创建后刷新市场（active_strategy_id 会变，各卡片的按钮要跟着禁用）
      void fetchMarket()
      return data.strategy
    })
    return result === false ? null : result.id
  }

  /** 入金（需密码） */
  async function deposit(id: number, amount: number, password: string): Promise<boolean> {
    const result = await run('deposit', async () => {
      const data = await apiDeposit(id, amount, password)
      applyStrategy(data.strategy)
      return true as const
    })
    return result !== false
  }

  /** 出金（需密码） */
  async function withdraw(id: number, amount: number, password: string): Promise<boolean> {
    const result = await run('withdraw', async () => {
      const data = await apiWithdraw(id, amount, password)
      applyStrategy(data.strategy)
      return true as const
    })
    return result !== false
  }

  /**
   * 状态流转的统一实现。
   *
   * ★ 四个动作共用一段代码，只是 HTTP 客户端不同 —— 这样"操作后要刷新什么"
   *   只有一份答案。若各写一遍，最容易漏的是"刷新市场"（卡片按钮依赖它）。
   */
  async function transition(
    name: string,
    id: number,
    call: (id: number) => Promise<{ strategy: StrategyOut; message: string }>,
  ): Promise<boolean> {
    const result = await run(name, async () => {
      const data = await call(id)
      applyStrategy(data.strategy)
      // 市场里的 active_strategy_id 会随状态变化，刷新一下让卡片按钮跟上
      void fetchMarket()
      return data.strategy
    })
    return result !== false
  }

  const start = (id: number) => transition('start', id, apiStart)
  const pause = (id: number) => transition('pause', id, apiPause)
  const resume = (id: number) => transition('resume', id, apiResume)
  const stop = (id: number) => transition('stop', id, apiStop)

  /**
   * 强制平仓（需密码，2026-10-18 A302）。
   *
   * ★★ 为什么不复用 `transition()`
   *   `transition` 只做 `applyStrategy`（同步持仓/池子/占用保证金）
   *   + 刷新市场。但强制平仓还多做了一件事：**后端写了一条策略日志**
   *   （“玩家强制平仓”）。若不重新拉详情，玩家点完平仓后
   *   「AI 分析日志」里不会出现这条 —— 他会以为没生效（或者以为是 AI 平的）。
   *   而日志是他说服自己“钱确实回来了”的主要依据。
   *
   * ★ 为什么不等下一次 10 秒轮询：面板本来就会定时刷新，但那最多 10 秒的
   *   空窗里玩家会反复点按钮（而后端第二次会返回 400“当前没有可平仓的策略仓”），
   *   看起来就像“点了没反应、再点就报错”。立即重拉一次最便宜。
   */
  async function forceClose(id: number, password: string): Promise<boolean> {
    const result = await run('forceClose', async () => {
      const data = await apiForceClose(id, password)
      applyStrategy(data.strategy)
      // 先重拉详情（拿新的 occupied_margin + 新的 income）
      await fetchDetail(id)
      // ★★ 再重拉日志：面板的日志列表绑的是 `store.logs`（由 fetchLogs 填），
      //   **不是** `current.logs` —— 只刷详情的话，后端刚写的那条
      //   “玩家强制平仓”不会出现在界面上。
      //   而本页**没有定时轮询日志**（只在 onMounted 与状态流转后拉），
      //   所以漏这一步的后果是：玩家点完平仓，日志里永远看不到任何回馈，
      //   只能看到数字变了 —— 而“钱确实回来了”这件事他主要是靠日志确认的。
      //   （这条是 test:strategy-panel 的 C15 抓出来的，不是我先想到的。）
      await fetchLogs(id, 100)
      void fetchMarket()
      return true as const
    })
    return result !== false
  }

  // =========================================================================
  // 内部：把新策略对象写回详情
  // =========================================================================
  /**
   * 用后端返回的最新策略对象更新 current。
   *
   * ★ 为什么只换 `strategy` 而不整体替换 current：
   *   `income` 与 `logs` 来自另外两个数据源（占用保证金是实时查询、
   *   日志是另一张表）。整体替换会把它们清空，于是界面出现
   *   "金额对了、日志空了"的状态 —— 而玩家会以为日志被吞了。
   *   income 里的 pool_balance 需要跟着变，因此这里只同步这一项，
   *   其余留给下一次 fetchDetail 补齐。
   */
  function applyStrategy(next: StrategyOut): void {
    if (!current.value) return
    const prevIncome = current.value.income
    current.value = {
      ...current.value,
      strategy: next,
      // income 是非空类型（后端总会给）；没有时保留为 undefined 也不合法，
      // 因此只在有时才展开替换
      income: prevIncome
        ? {
            ...prevIncome,
            pool_balance: next.margin_pool,
            ai_cost: next.cumulative_ai_cost,
            trading_pnl: next.cumulative_pnl,
            occupied_margin: next.occupied_margin,
          }
        : current.value.income,
    }
  }

  /** 退出面板时清空（避免下一次进别的策略时先闪一眼旧数据） */
  function resetCurrent(): void {
    current.value = null
    logs.value = []
    error.value = null
  }

  return {
    // state
    market,
    current,
    logs,
    marketLoading,
    detailLoading,
    pendingAction,
    error,
    // getters
    unlockedCodes,
    activeStrategyId,
    activeStrategyCode,
    strategy,
    income,
    incomeDelta,
    incomeBalanced,
    // actions
    fetchMarket,
    fetchDetail,
    fetchLogs,
    unlock,
    create,
    deposit,
    withdraw,
    start,
    pause,
    resume,
    stop,
    forceClose,
    clearError,
    resetCurrent,
  }
})

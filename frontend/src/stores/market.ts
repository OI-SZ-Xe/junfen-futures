/**
 * 文件路径: frontend/src/stores/market.ts
 * 用途: 行情 store —— K 线历史缓存、实时 tick 分桶、以及「按周期聚合」的兜底实现。
 *
 * 数据从哪来（两条来源，各司其职）
 * ------------------------------------------------------------------
 *   1) **历史**：GET /api/market/klines（后端从 Redis 读、长周期现场聚合）
 *      —— 权威来源。前端**不再自己聚合长周期**，否则两边算法一旦有差异，
 *         会出现「5 分钟图的收盘价与 1 分钟图对不上」这类极难排查的现象。
 *   2) **实时**：/ws/game 的 tick（每 500ms）由 stores/game.ts 转交进来
 *      —— 用于把**当前未收线的那一根**实时打好补丁，避免每 500ms 去请求一次接口。
 *
 * ★★ 实时补丁的三个坑（都在本文件里处理，值得逐条看懂）★★
 *
 *   坑 1：本地的 `open` 不能直接当 K 线的 open。
 *     页面可能在某一分钟的中途才打开。此时后端历史里**已经**有这一分钟的桶，
 *     其 open 是「这一分钟的第一个 tick」，而我们收到的第一个 tick 只是
 *     「我们连接后的第一个 tick」。若直接用本地桶覆盖，最后一根 K 线的
 *     开盘价会跳变（玩家会看到蜡烛「变形」）。
 *     → 解法：若历史里存在同一时间桶，则以历史为基准，只把 close 换成最新价、
 *       high/low 取并集（见 getLiveBar）。
 *
 *   坑 2：时间桶必须与后端用**同一个对齐算法**。
 *     后端 market.bucket_start 用整数除法按 UTC 对齐（`(ts // size) * size`）。
 *     前端 constants.bucketStartMs 是同一公式。两边不一致时，
 *     实时那根会落到相邻的桶里（表现：最后一根不停地在两个位置之间跳）。
 *
 *   坑 3：Lightweight Charts 的 `series.update()` 对「时间比最后一根还早」
 *     的 bar **不报错也不生效**（静默失败）。所以 update 之前必须判桶，
 *     否则会以为「实时更新坏了」，其实是数据被静默丢弃。
 *
 * 为什么这里**不**持有 WebSocket
 * ------------------------------------------------------------------
 *   后端规定「同一用户在同一频道只保留一条连接」（新连接以 4009 顶掉旧的）。
 *   连接由 stores/game.ts 独占持有，本 store 只接收它转交的 tick。
 *   多建一条连接会让两条连接互相踢，表现为「行情一会有一会没有」。
 *
 * 与 stores/game.ts 的分工
 * ------------------------------------------------------------------
 *   game  ：连接状态、新闻、事件、强平/成就通知、以及行情列表用的 `prices`
 *   market：K 线相关的一切（历史缓存、实时桶、周期聚合）
 *   两者都从同一条 WS 的 tick 取数，但只服务不同 UI，互不依赖（单向：game → market）。
 */

import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'

import { fetchKline, fetchSchedule } from '@/api/market'
import {
  DEFAULT_KLINE_PERIOD,
  KLINE_FETCH_LIMIT,
  PERIODS,
  bucketStartMs,
  periodMs,
  periodSpec,
  type KLinePeriodKey,
} from '@/utils/constants'
import type { BackendKLinePeriod } from '@/utils/constants'
import type { KlineBar } from '@/types/api'

/** 缓存键：`${symbol}|${apiPeriod}` */
function cacheKey(symbol: string, apiPeriod: BackendKLinePeriod): string {
  return `${symbol}|${apiPeriod}`
}

/** 加载状态 */
export type KLineStatus = 'idle' | 'loading' | 'ready' | 'error'

/** 本地兜底历史最多保留多少根 1m K 线（约 5 小时的行情） */
const LOCAL_HISTORY_LIMIT = 300

/**
 * 事件时刻的最小刷新间隔（毫秒）。
 *
 * 为什么要防抖：`refreshSchedule()` 会被**两处**触发 ——
 * 页面 mount（Home.vue）与 WS `connected`（game.ts）。两者相隔通常只有几十毫秒，
 * 不去重就会瞬间打两个一模一样的请求；再加上 WS 重连风暴，会把接口打成刷子。
 */
const SCHEDULE_MIN_REFRESH_MS = 3_000

/**
 * 把基础周期 K 线聚合成更长周期（**纯函数**）。
 *
 * ⚠️ 这是**兜底**路径用的：正常情况下长周期由后端聚合（权威）。
 *    只有「接口不可用 + 本地已积累了一些 tick」时才用它，
 *    让玩家至少还能看到一张在动的图，而不是空白。
 *
 * 规则与后端 aggregate_bars 保持一致（否则兜底图与真实图会不一样）：
 *   每个时间桶内 open 取首根、high 取最大、low 取最小、close 取末根。
 *
 * :param baseBars 基础周期 K 线，按时间升序（time 单位：秒）
 * :param periodKey 目标周期档位（用它的 ms 算桶）
 */
export function aggregateBars(baseBars: KlineBar[], periodKey: KLinePeriodKey): KlineBar[] {
  if (baseBars.length === 0) {
    return []
  }

  const sizeMs = periodMs(periodKey)
  const buckets = new Map<number, KlineBar>()
  const order: number[] = []

  for (const bar of baseBars) {
    // bar.time 是秒 → 先转毫秒再分桶，最后转回秒（与后端一致的对齐口径）
    const bucketSec = Math.floor((bar.time * 1000) / sizeMs) * (sizeMs / 1000)

    const existing = buckets.get(bucketSec)
    if (!existing) {
      // 新桶：四个价格从这一根起算
      buckets.set(bucketSec, {
        time: bucketSec,
        open: bar.open,
        high: bar.high,
        low: bar.low,
        close: bar.close,
      })
      order.push(bucketSec)
      continue
    }

    // 已有桶：high 取大、low 取小、close 取末根，open 保持不变
    existing.high = Math.max(existing.high, bar.high)
    existing.low = Math.min(existing.low, bar.low)
    existing.close = bar.close
  }

  return order.map((bucket) => buckets.get(bucket) as KlineBar)
}

export const useMarketStore = defineStore('market', () => {
  // =========================================================================
  // state
  // =========================================================================
  /** 最新价（symbol → 价格）。由 tick 更新，供图表头部与涨跌幅计算使用。 */
  const livePrices = reactive<Record<string, number>>({})

  /**
   * ★ 最新分数（symbol → 当前均分/班级总分）。由 tick 更新。
   *
   * 【为什么要单独一张表而不是写回 symbolStore】
   *   symbolStore.items 是**接口缓存**（一次拉取、长期复用）。若把每帧分数写进去，
   *   就等于把一个“静态定义表”变成“每 500ms 变一次的实时表”——
   *   而下标处还要拿它算 initial / sigma，很容易把两者搞混。
   *   分开存后，各处读取统一写 `marketStore.averageOf(code) ?? symbol.impliedAverage`，
   *   语义清楚：**实时帧优先，接口缓存兜底**。
   */
  const liveAverages = reactive<Record<string, number>>({})

  /** 最新 tick 的时间戳（毫秒）。用来判断实时桶是否已翻页。 */
  const liveTs = reactive<Record<string, number>>({})

  /**
   * ★ 行情熔断：symbol → **解锁时刻**（epoch 毫秒）。
   *
   * 【为什么存“解锁时刻”而不是“剩余秒数”】
   *   后端每帧下发的是剩余秒数（服务器算的，权威），但如果前端只存这个数，
   *   在两次 tick 之间（最长 500ms）就需要自己递减 —— 而一旦页面被切到后台
   *   （浏览器会节流定时器），本地递减会**落后于真实时间**，
   *   表现为“倒计时还剩 3 分钟，但按钮已经能点了”这种自相矛盾。
   *   存绝对时刻后，显示值每次都由 `解锁时刻 − 本地当前时间` 现算，
   *   不需要任何定时器，也就不会漂。
   *
   * ⚠️ 依赖服务器与客户端时钟大体一致。系统已有 `connected.server_time_ms`
   *    用于对齐（见 game store）；即便没对齐，每帧下发的剩余秒数也会
   *    把显示值重新拉回正轨（见 ingestTick 里的交叉校正）。
   */
  const lockUntil = reactive<Record<string, number>>({})

  /**
   * ★ 熔断倒计时的“心跳”计数器（每帧 +1）。
   *
   * 【为什么需要它】倒计时是**现算**的（见 lockUntil 的说明），
   *   而 computed 只会在依赖变化时重算 —— 依赖是 `lockUntil` 与 `Date.now()`，
   *   后者不是响应式的。因此每收到一帧 tick 就动一下这个计数器，
   *   把它纳入依赖，界面就会随之刷新（tick 500ms 一次，刷新足够及时）。
   */
  const lockTick = ref(0)

  /**
   * ★ 事件倒计时：事件类型 → **下一次触发时刻**（epoch 毫秒）。
   *
   * `null` 表示“没有数据”（还没拉到 / 不在 Mode A）——组件据此**不渲染**，
   * 而不是渲染一排 00:00（那会把“没数据”显示成“马上就要触发了”）。
   *
   * 【为什么存绝对时刻而不是“剩余秒数”】
   *   与 lockUntil 同一个理由：存剩余量就要本地递减，而页面切到后台时
   *   浏览器会节流定时器 → 本地值会落后于真实时间（“还剩 3 分钟但已经触发了”）。
   *   存绝对时刻后，显示值每次都是 `时刻 − 本地当前时间` 现算，不会漂。
   *
   * 【数据来源（三条，均写同一个 state）】
   *   1) WS `snapshot.schedule`：连上那一刻就有一份，不必等接口
   *   2) WS `schedule_update`：事件刚触发时推一条（让倒计时归零后立刻重置）
   *   3) REST `GET /api/market/schedule`：进页面 / 重连时兼底（refreshSchedule）
   */
  const schedule = ref<Record<string, number> | null>(null)

  /** 上次成功拉到 schedule 的时间（防抖用，见 refreshSchedule） */
  const scheduleFetchedAt = ref(0)

  /** 进行中的 schedule 请求（去重：mount 与 connected 几乎同时触发） */
  let scheduleInFlight: Promise<void> | null = null

  /**
   * 各周期的「当前未收线桶」。
   * 键 `${symbol}|${periodKey}`；只在被 activate 过（有图表请求过）的周期上维护。
   */
  const activeBuckets = reactive<Record<string, KlineBar>>({})

  /** 已被激活的桶键（非响应式：它只影响 tick 时要不要维护桶） */
  const activeKeys = new Set<string>()

  /**
   * 本地兜底用的**基础周期（1m）已收线 K 线**。
   * 仅用于接口不可用时临时成图；一旦接口恢复，真数据会覆盖它。
   */
  const localBaseHistory = reactive<Record<string, KlineBar[]>>({})

  /**
   * 当前正在累积的 1m 基础桶（与 activeBuckets 分开维护）。
   * 因为基础周期是兜底聚合的输入，无论图表当前显示哪个周期都需要它。
   */
  const localBaseBucket = reactive<Record<string, KlineBar>>({})

  /** 历史缓存：`${symbol}|${apiPeriod}` → 升序 K 线数组（不含实时补丁） */
  const klines = reactive<Record<string, KlineBar[]>>({})

  /** 各缓存键的加载状态 */
  const status = reactive<Record<string, KLineStatus>>({})

  /** 各缓存键的错误信息（用于图上提示） */
  const errors = reactive<Record<string, string | null>>({})

  /** 进行中的请求（去重，避免切周期连点时打出多个相同请求） */
  const inflight = new Map<string, Promise<void>>()

  /** 最近一次成功拉取的时间（排查用） */
  const lastFetchedAt = ref(0)

  /**
   * Mode A K 线历史是否可用（频道模式必须关闭）。
   *
   * ★★ 为什么需要这个开关（真实缺口）★★
   *   `/api/market/klines` **没有 channel_id 参数**，
   *   而后端的 `append_tick_to_kline` 只在 Mode A 的 tick 热路径上被调用
   *   （services/market.publish_tick）—— **频道价格从不写入 K 线存储**。
   *
   *   后果：在频道页里调 ensureKLine 会拉到 Mode A 的历史
   *   （例如数学 8.10），而频道的实时价是导演控制的（可能是 3.00）。
   *   两者拼到同一张图上就是一张**假图** —— 比没有图更糟。
   *
   *   因此频道模式下：
   *     · 跳过历史请求（本开关置 false）
   *     · 走 getHistoryBars 的**本地兜底**分支 —— 用频道实时 tick 自己累积
   *     · 切回 Mode A 时由 setHistoryEnabled 整体 reset，
   *       避免频道价与 Mode A 历史混在同一个桶里
   *
   *   ⚠️ 副作用（已在频道页 UI 上如实告知玩家）：
   *      频道内的 K 线是「进场之后从零开始累积」的，没有进场前的历史。
   *      要真历史需要后端为每个频道单独存 K 线，属另一轮的事。
   */
  const historyEnabled = ref(true)

  // =========================================================================
  // getters
  // =========================================================================
  /** 某品种的最新价（没有 tick 时返回 null，让调用方决定显示什么） */
  function priceOf(symbol: string): number | null {
    return livePrices[symbol] ?? null
  }

  /**
   * ★ 某品种的**当前分数**（均分/总分）；还没收到实时帧时返回 null。
   *
   * 调用约定（三处显示都这么写）：
   *     marketStore.averageOf(code) ?? symbolStore.impliedAverage
   * 即“实时帧优先，接口缓存兜底”。
   * ⚠️ 不要写回 symbolStore —— 那是静态定义表（见 liveAverages 的说明）。
   */
  function averageOf(symbol: string): number | null {
    return liveAverages[symbol] ?? null
  }

  // -------------------------------------------------------------------------
  // ★ 行情熔断（2026-10-13）
  // -----------------------------------------------------------------
  /**
   * 某品种**是否处于熔断**（同步、纯本地判断，不请求后端）。
   *
   * ★ 这只是一个**界面提示**用的值：真正的门在**后端**（place_order 会返回
   *   400 SYMBOL_LOCKED）。前端不能把“没收到 locked”当成“一定能下单”——
   *   网络中断时那一帧可能还没到。两者是“提示”与“强制”的关系，不是替代。
   */
  function isLocked(symbol: string): boolean {
    const until = lockUntil[symbol]
    return typeof until === 'number' && until > Date.now()
  }

  /** 某品种**剩余锁定秒数**（向上取整）；未锁定返回 0。 */
  function lockSecondsLeft(symbol: string): number {
    // ★ 读 lockTick 建立响应式依赖（它每帧变），否则倒计时不会自己刷新。
    void lockTick.value
    const until = lockUntil[symbol]
    if (typeof until !== 'number') return 0
    const remainMs = until - Date.now()
    if (remainMs <= 0) return 0
    // 与后端 `remaining_seconds` 同一口径：向上取整，避免显示 0 却还禁用
    return Math.ceil(remainMs / 1000)
  }

  /** 倒计时文案（如 `4:32`）。未锁定时返回空串（调用方据此隐藏）。 */
  function lockCountdownText(symbol: string): string {
    const total = lockSecondsLeft(symbol)
    if (total <= 0) return ''
    const m = Math.floor(total / 60)
    const s = total % 60
    return `${m}:${String(s).padStart(2, '0')}`
  }

  /**
   * 应用后端下发的剩余秒数（把“服务器时间”换算成“本机时钟的解锁时刻”）。
   *
   * ★★ 为什么要这层换算（而不是直接 `Date.now() + seconds*1000` 拉倒）：
   *   本函数的输入是**服务器算的剩余秒数**。若客户端时钟比服务器慢 3 分钟，
   *   直接相加会让解锁时刻整体偏 3 分钟（玩家多等/早放）。
   *   因此：只在**新的一帧明确给出更小的剩余秒数**时才整体重置，
   *   否则保留已有值（滑动的“取更早的那个”）。
   *   这既让时钟偏差的影响**每帧被纠正**，又不会被单帧抖动来回拉。
   */
  function applyLockSeconds(symbol: string, seconds: number): void {
    if (!Number.isFinite(seconds) || seconds <= 0) {
      delete lockUntil[symbol]
      return
    }
    const candidate = Date.now() + seconds * 1000
    const existing = lockUntil[symbol]
    if (typeof existing !== 'number' || existing > candidate) {
      lockUntil[symbol] = candidate
    }
  }

  /** 解除某品种的熔断（收到解除事件时调）。 */
  function clearLock(symbol: string): void {
    delete lockUntil[symbol]
  }

  /** 当前锁定的全部品种（供行情列表批量渲染） */
  const lockedSymbols = computed(() =>
    Object.keys(lockUntil).filter((symbol) => lockSecondsLeft(symbol) > 0),
  )

  /** 某缓存键是否已有可用历史 */
  function hasHistory(symbol: string, apiPeriod: BackendKLinePeriod): boolean {
    return (klines[cacheKey(symbol, apiPeriod)]?.length ?? 0) > 0
  }

  /** 某品种 + 周期档位的加载状态（供 UI 显示 loading / 错误） */
  function statusOf(symbol: string, periodKey: KLinePeriodKey): KLineStatus {
    return status[cacheKey(symbol, periodSpec(periodKey).apiPeriod)] ?? 'idle'
  }

  /**
   * 取**历史** K 线（不含实时补丁）—— 供图表 `setData()` 使用。
   *
   * 优先返回接口数据；接口不可用时退回「本地累积数据」，保证图上有东西可看。
   *
   * ★★ 不变量（图表的绘制方式依赖它，千万别破坏）：
   *   本函数返回的数组在「同一根 K 线未收线期间」必须是**同一个引用**。
   *   因为 KLineChart 用 `watch(bars, () => applyData())` 驱动 `setData()`，
   *   一旦引用每 tick 都变，图表就会**每 500ms 重绘整图 + fitContent**：
   *     · 玩家正在看的视野被反复拉回（没法查看历史）
   *     · 鼠标悬浮历史 K 线时单击不断被重建（本轮 bug 的直接原因之一）
   *     · 白花 CPU
   *   因此：**未收线的那根绝不进历史** —— 它由 `getLiveBar()` 经 `series.update()` 负责。
   *   这正是 useKLine 文件头写的「bars = 历史 / liveBar = 未收线」契约。
   *
   * ⚠️ 曾经的写法（bug）：把 `localBaseBucket`（当前未收线桶）一起合并进来。
   *    而那个桶每 tick 都在变（high/low/close），合并出来的数组自然是新引用，
   *    于是本地兜底路径 / 频道模式下**每 500ms 就 setData + fitContent 一次**。
   *    这条路径正是频道页（historyEnabled=false）唯一会走的路径。
   */
  function getHistoryBars(symbol: string, periodKey: KLinePeriodKey = DEFAULT_KLINE_PERIOD): KlineBar[] {
    const apiPeriod = periodSpec(periodKey).apiPeriod
    const cached = klines[cacheKey(symbol, apiPeriod)]
    if (cached && cached.length > 0) {
      return cached
    }

    // ---- 兜底：用本地已收线的 1m 数据聚合（接口挂掉 / 频道模式）----
    return buildLocalFallback(symbol, periodKey)
  }

  /** 空历史统一用**同一个**数组实例：保证「仍然没有历史」时引用不变 */
  const EMPTY_BARS: KlineBar[] = []

  /**
   * 聚合结果缓存（只用于兜底路径的聚合周期）。
   *
   * ★ 为什么要缓存：`aggregateBars()` 每次都返回新数组，
   *   而上面说了「未收线期间引用必须不变」。
   *   聚合数据只在**已收线的 1m 根数/窗口变化**时才会变，
   *   所以用「首尾时间 + 长度」当缓存键就够了（已收线的根不会再被修改）。
   */
  const aggregateCache = new Map<string, { key: string; bars: KlineBar[] }>()

  /** 窗口指纹：长度 + 首尾时间（任意一项变 → 需要重新聚合） */
  function windowFingerprint(list: KlineBar[]): string {
    if (list.length === 0) return '0'
    return `${list.length}|${list[0].time}|${list[list.length - 1].time}`
  }

  /** 用本地累积的**已收线** 1m 数据聚合出目标周期（兜底路径） */
  function buildLocalFallback(symbol: string, periodKey: KLinePeriodKey): KlineBar[] {
    const base = localBaseHistory[symbol]
    // 连一根已收线的都没有：返回**同一个**空数组（不是每次新建）
    if (!base || base.length === 0) {
      return EMPTY_BARS
    }

    // 1m 直接用本地历史（它是同一个数组对象；push/splice 都是原地修改）
    if (periodSpec(periodKey).apiPeriod === '1m') {
      return base
    }

    // 聚合周期：按窗口指纹缓存，避免每次调用都产生新引用
    const key = `${symbol}|${periodKey}`
    const fingerprint = windowFingerprint(base)
    const hit = aggregateCache.get(key)
    if (hit && hit.key === fingerprint) {
      return hit.bars
    }

    const bars = aggregateBars(base, periodKey)
    aggregateCache.set(key, { key: fingerprint, bars })
    return bars
  }

  /**
   * 取**实时补丁**（当前未收线的那根）—— 供图表 `series.update()` 使用。
   *
   * 返回 null 表示「还没有 tick」或「这一根已经在历史里且没有新变化」，
   * 此时图表保持原样即可（不要 update，避免把正确的数据换成不完整的）。
   *
   * ★ 合并规则（坑 1 的解法）：
   *   历史里存在同一时间桶时，以历史为基准（保住权威的 open/high/low），
   *   只把 close 换成最新价、high/low 取并集。
   *   历史上没有同一桶时（新桶刚开），用本地累积的桶。
   */
  function getLiveBar(symbol: string, periodKey: KLinePeriodKey = DEFAULT_KLINE_PERIOD): KlineBar | null {
    const price = livePrices[symbol]
    const ts = liveTs[symbol]
    if (price === undefined || ts === undefined) {
      return null
    }

    const bucketSec = Math.floor(bucketStartMs(ts, periodKey) / 1000)
    const local = activeBuckets[`${symbol}|${periodKey}`]

    // ---- 情形 A：历史里已有同一桶 → 以历史为基准做合并 ----
    const apiPeriod = periodSpec(periodKey).apiPeriod
    const history = klines[cacheKey(symbol, apiPeriod)]
    const lastHist = history && history.length > 0 ? history[history.length - 1] : undefined

    if (lastHist && lastHist.time === bucketSec) {
      return {
        time: bucketSec,
        // ★ 用历史的 open，而不是本地桶的 open（见文件头「坑 1」）
        open: lastHist.open,
        // high/low 取并集：历史可能包含我们连接之前的极值
        high: Math.max(lastHist.high, local?.high ?? price, price),
        low: Math.min(lastHist.low, local?.low ?? price, price),
        close: price,
      }
    }

    // ---- 情形 B：历史里没有这一桶（新桶刚开）→ 用本地累积的桶 ----
    if (local && local.time === bucketSec) {
      return { ...local, close: price }
    }

    // ---- 情形 C：本地桶也还没有 → 用最新价开一根新桶 ----
    return {
      time: bucketSec,
      open: price,
      high: price,
      low: price,
      close: price,
    }
  }

  // =========================================================================
  // actions
  // =========================================================================
  /**
   * 标记某周期「正在被展示」，使 tick 时维护它的实时桶。
   *
   * 为什么需要：11 个品种 × 多个周期全量维护桶是浪费（而且大部分没人看）。
   * 只维护被请求过的组合，既省内存又省 CPU。
   */
  function activate(symbol: string, periodKey: KLinePeriodKey): void {
    if (!symbol) return
    activeKeys.add(`${symbol}|${periodKey}`)
  }

  /**
   * 接收 tick（由 stores/game.ts 转交）。
   *
   * ⚠️ 这是**每 500ms 都会执行**的热路径，必须保持廉价：
   *    只做「写价格 + 更新少量桶」，绝不做网络请求或遍历全部品种。
   *
   * :param prices   品种代码 → 最新价（一帧可能含多个品种）
   * :param tsMs     这一帧的时间戳（毫秒）
   * :param averages ★ 品种代码 → 当前分数（均分/总分）。考试后会变，
   *                 界面靠它更新「均分」那一列；不传/为空则保留旧值。
   * :param locked   ★ 品种代码 → **剩余锁定秒数**（行情熔断）。
   *                 ⚠️ 三态语义（很容易写错，注意）：
   *                     · undefined / null → 旧后端不下发该字段，**保留**本地值；
   *                     · {}             → 服务端明确说“当前无锁定”→ **清空**本地值；
   *                     · {MAT: 245}     → 应用这些锁定（其余键清掉）。
   */
  function ingestTick(
    prices: Record<string, number>,
    tsMs: number,
    averages?: Record<string, number> | null,
    locked?: Record<string, number> | null,
  ): void {
    // ★ 先处理分数：它数量少、且与价格无关，早退不会影响下面的热路径。
    //   ⚠️ 空对象时**保留旧值**（不清空）：频道快照在引擎未就绪时会不带分数，
    //      清空会让界面上的均分闪一下变成「—」。
    if (averages) {
      for (const symbol of Object.keys(averages)) {
        const value = averages[symbol]
        if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
          liveAverages[symbol] = value
        }
      }
    }

    // ---- 熔断状态（每帧对齐）----
    // ★★ 为什么这里要用“整体替换 + 删除缺失键”，而不是像 averages 那样只增不减：
    //   averages 的语义是“已知的分数”（漏一帧不能丢），而 locked 描述的是
    //   “**当前**哪些被锁着”—— 它是**完整状态**，而不是增量。
    //   若只增不减，解锁后那个品种会永远显示倒计时（而它早就过期了）。
    //   ⚠️ 但只在字段**存在**时才替换（undefined 表示旧后端不下发，见类型注释）。
    if (locked) {
      for (const symbol of Object.keys(lockUntil)) {
        if (!(symbol in locked)) {
          delete lockUntil[symbol]
        }
      }
      for (const symbol of Object.keys(locked)) {
        applyLockSeconds(symbol, locked[symbol])
      }
    }
    // 推进倒计时心跳（响应式依赖，见 lockTick 的说明）
    lockTick.value += 1

    for (const symbol of Object.keys(prices)) {
      const price = prices[symbol]
      if (typeof price !== 'number' || !Number.isFinite(price)) {
        continue
      }

      livePrices[symbol] = price
      liveTs[symbol] = tsMs

      // ---- 维护基础 1m 桶（兜底聚合的输入，与显示周期无关）----
      updateBaseBucket(symbol, price, tsMs)

      // ---- 维护被展示周期的实时桶 ----
      for (const key of activeKeys) {
        const sep = key.indexOf('|')
        if (key.slice(0, sep) !== symbol) {
          continue
        }
        updateActiveBucket(key, key.slice(sep + 1) as KLinePeriodKey, price, tsMs)
      }
    }
  }

  /** 更新基础周期（1m）的当前桶；跨分钟时把上一根收进本地历史 */
  function updateBaseBucket(symbol: string, price: number, tsMs: number): void {
    const bucketSec = Math.floor(bucketStartMs(tsMs, '1m') / 1000)
    const current = localBaseBucket[symbol]

    if (!current || current.time !== bucketSec) {
      // 上一根已收线 → 收进本地历史（这就是「1m K 线」的本地积累）
      if (current) {
        const history = localBaseHistory[symbol] ?? []
        history.push(current)
        // 有界：只保留最近 LOCAL_HISTORY_LIMIT 根，避免长时间挂机后内存无限增长
        if (history.length > LOCAL_HISTORY_LIMIT) {
          history.splice(0, history.length - LOCAL_HISTORY_LIMIT)
        }
        localBaseHistory[symbol] = history
      }
      // 开新桶
      localBaseBucket[symbol] = {
        time: bucketSec,
        open: price,
        high: price,
        low: price,
        close: price,
      }
      return
    }

    // 同一桶：更新 high / low / close，open 保持不变
    current.high = Math.max(current.high, price)
    current.low = Math.min(current.low, price)
    current.close = price
  }

  /** 更新某个「被展示周期」的当前桶 */
  function updateActiveBucket(key: string, periodKey: KLinePeriodKey, price: number, tsMs: number): void {
    const bucketSec = Math.floor(bucketStartMs(tsMs, periodKey) / 1000)
    const current = activeBuckets[key]

    if (!current || current.time !== bucketSec) {
      activeBuckets[key] = {
        time: bucketSec,
        open: price,
        high: price,
        low: price,
        close: price,
      }
      return
    }

    current.high = Math.max(current.high, price)
    current.low = Math.min(current.low, price)
    current.close = price
  }

  /**
   * 确保历史已加载（幂等 + 并发去重）。
   *
   * 并发去重很重要：切周期时按钮可能被连点，图表也可能在 mounted 与 watch 里
   * 各调一次；没有去重就会对同一个键打出多个相同请求。
   */
  async function ensureKLine(
    symbol: string,
    periodKey: KLinePeriodKey = DEFAULT_KLINE_PERIOD,
    limit: number = KLINE_FETCH_LIMIT,
  ): Promise<void> {
    if (!symbol) return

    activate(symbol, periodKey)

    const apiPeriod = periodSpec(periodKey).apiPeriod
    const key = cacheKey(symbol, apiPeriod)

    // ---- 频道模式：跳过 Mode A 历史（见 historyEnabled 说明）----
    // 把缓存置空 + 状态置 ready：
    //   · 置空让 getHistoryBars 落到本地兜底分支（用频道 tick 累积）
    //   · 置 ready 避免图表一直显示「加载中」
    if (!historyEnabled.value) {
      klines[key] = []
      status[key] = 'ready'
      errors[key] = null
      return
    }

    // 已经有数据 → 直接用（切回来时不再请求）
    if ((klines[key]?.length ?? 0) > 0) {
      return
    }
    // 正在请求 → 复用同一个 Promise
    const pending = inflight.get(key)
    if (pending) {
      return pending
    }

    status[key] = 'loading'
    errors[key] = null

    const task = (async () => {
      try {
        const data = await fetchKline(symbol, apiPeriod, limit)
        // 后端保证升序；这里再排一次是廉价保险（乱序会让图表静默画错）
        const bars = (data.bars ?? []).slice().sort((a, b) => a.time - b.time)
        klines[key] = bars
        status[key] = 'ready'
        lastFetchedAt.value = Date.now()
      } catch (error) {
        // 失败不抛：图表自己会退回本地兜底数据并显示提示
        status[key] = 'error'
        errors[key] = error instanceof Error ? error.message : String(error)
        // eslint-disable-next-line no-console
        console.warn(`[market] K 线加载失败 ${symbol}/${apiPeriod}：`, errors[key])
      } finally {
        inflight.delete(key)
      }
    })()

    inflight.set(key, task)
    return task
  }

  /** 强制重新拉取（如手动刷新、或刚收到事件后想拿到最新聚合） */
  async function reloadKLine(
    symbol: string,
    periodKey: KLinePeriodKey = DEFAULT_KLINE_PERIOD,
  ): Promise<void> {
    const apiPeriod = periodSpec(periodKey).apiPeriod
    delete klines[cacheKey(symbol, apiPeriod)]
    await ensureKLine(symbol, periodKey)
  }

  /** 清掉某品种的全部缓存与本地桶（切换品种时调用） */
  function clearSymbol(symbol: string): void {
    for (const apiPeriod of ['1m', '5m', '15m', '30m', '1h', '4h', '1d'] as const) {
      const key = cacheKey(symbol, apiPeriod)
      delete klines[key]
      delete status[key]
      delete errors[key]
      inflight.delete(key)
    }
    delete localBaseHistory[symbol]
    delete localBaseBucket[symbol]
    // 聚合缓存也要清：否则回到该品种时会拿到旧窗口的旧数组
    for (const periodKey of PERIODS.map((p) => p.key)) {
      aggregateCache.delete(`${symbol}|${periodKey}`)
    }
    for (const periodKey of PERIODS.map((p) => p.key)) {
      delete activeBuckets[`${symbol}|${periodKey}`]
      activeKeys.delete(`${symbol}|${periodKey}`)
    }
    // livePrices / liveTs 保留：它们是「当前价」，清掉会让图表头部闪空
  }

  /** 全部清空（登出、切换账号时调用） */
  function reset(): void {
    for (const key of Object.keys(klines)) delete klines[key]
    for (const key of Object.keys(status)) delete status[key]
    for (const key of Object.keys(errors)) delete errors[key]
    for (const key of Object.keys(localBaseHistory)) delete localBaseHistory[key]
    for (const key of Object.keys(localBaseBucket)) delete localBaseBucket[key]
    for (const key of Object.keys(activeBuckets)) delete activeBuckets[key]
    for (const key of Object.keys(livePrices)) delete livePrices[key]
    for (const key of Object.keys(liveTs)) delete liveTs[key]
    // ★ 分数同样要清：切频道/登出后不清的话，下一个市场源会沿用上一个的均分。
    for (const key of Object.keys(liveAverages)) delete liveAverages[key]
    // ★ 熔断锁也要清：它属于**上一个市场源**（大厅或某个频道）。
    //   不清的后果：从熔断着的频道切换回大厅，大厅会继续显示那个倒计时。
    for (const key of Object.keys(lockUntil)) delete lockUntil[key]
    // ★ 事件时刻同理：它描述的是**大厅（Mode A）**的节奏。
    //   不清的后果：从 Mode A 进入 Mode C 频道，计数会继续按大厅的时刻走（而 C 没有自动事件）。
    clearSchedule()
    activeKeys.clear()
    inflight.clear()
    aggregateCache.clear()
  }

  /**
   * 设置 K 线历史是否可用（频道模式必须关掉，见 historyEnabled 说明）。
   *
   * ★ 切换市场源时必须**整体 reset**：
   *   频道的 tick 已经写进了本地基础历史（localBaseHistory）与实时桶（activeBuckets），
   *   若不清就切回 Mode A，这些频道价会与 Mode A 的历史拼在一起 ——
   *   图表上会出现「历史上是 8.10、这一根突然从 3.00 开始」这种断层。
   *   代价是切回时要重新拉一次历史（几百 KB、一次请求），完全可接受。
   */
  function setHistoryEnabled(enabled: boolean): void {
    if (historyEnabled.value === enabled) return
    historyEnabled.value = enabled
    // 两种方向都要清：
    //   关 → 清掉已缓存的 Mode A 历史（否则它会被当成频道历史画出来）
    //   开 → 清掉频道 tick 累积的本地数据（否则混进 Mode A 历史）
    reset()
  }

  // =========================================================================
  // 事件倒计时（2026-10-16）
  // =========================================================================
  /**
   * 写入一份事件时刻（来自 WS snapshot / WS schedule_update / REST）。
   *
   * ★ 参数类型为何是宽泛的 `object` 而不是 `Record<string, number>`：
   *   三个数据源在**结构上完全相同**、但在 TypeScript 里是三个不同的**名义类型**
   *   （`EventSchedule` / `WsScheduleData` / snapshot 里的部分字段）。而它们都**没有**
   *   字符串索引签名 → 若把参数写成 `Record<string, number>`，三个调用点全部报
   *   “Index signature is missing”（这不是值不对，纯粹是类型收得过窄）。
   *   宽进严出：入口放宽到 `object`，但下面**逐个校验值**（必须是有限正数），
   *   拼错/脏数据同样进不去。宽到 `unknown` 则没必要 —— 调用点都是对象字面量。
   *
   * ★ 容错策略：**只接受正向数字时间戳**，其余一律忽略（保留旧值）。
   *   为什么不“缺哪个键就清哪个”：旧后端/将来后端可能只发部分事件，
   *   而“缺一个键”与“那个事件取消了”在载荷上长得一样；
   *   宁可保留旧值（最多晚几十分钟被下一次全量覆盖），也不要让倒计时闪没。
   */
  function setSchedule(next: object | null | undefined): void {
    if (!next || typeof next !== 'object') return
    const cleaned: Record<string, number> = {}
    for (const [key, value] of Object.entries(next as Record<string, unknown>)) {
      if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
        cleaned[key] = value
      }
    }
    // 一个有效键都没有 → 视为无效载荷，不动旧值
    if (Object.keys(cleaned).length === 0) return
    const merged = { ...(schedule.value ?? {}), ...cleaned }
    // ★ 浅比较：值没变就不换引用。倒计时组件依赖 `schedule` 的引用稳定性
    //   来避免不必要的重算（这里不严格，但能省掉大量无意义更新）。
    const current = schedule.value
    const same =
      current !== null &&
      Object.keys(merged).length === Object.keys(current).length &&
      Object.entries(merged).every(([key, value]) => current[key] === value)
    if (!same) {
      schedule.value = merged
    }
    scheduleFetchedAt.value = Date.now()
  }

  /**
   * 主动拉一次 `GET /api/market/schedule`（进页面 / WS 重连时调）。
   *
   * :param force  true = 忽略防抖缓存（例如手动刷新时）
   *
   * ★ 两层去重，缺一不可：
   *   ① `scheduleInFlight`：Home 页 mount 与 WS `connected` 几乎同时触发 →
   *      不去重就会瞬间发两个一模一样的请求；
   *   ② `scheduleFetchedAt` 防抖（默认 3 秒）：WS 重连风暴时不会把接口打成刷子。
   *
   * ★ 失败**不抛不入 toast**：倒计时拿不到只是不显示而已（_silent），
   *   弹一个全局错误会打断正在下单的玩家。
   */
  async function refreshSchedule(force = false): Promise<void> {
    const now = Date.now()
    if (!force && scheduleFetchedAt.value > 0 && now - scheduleFetchedAt.value < SCHEDULE_MIN_REFRESH_MS) {
      return
    }
    if (scheduleInFlight) return scheduleInFlight

    const task = (async () => {
      try {
        const data = await fetchSchedule()
        // data 是 EventSchedule（4 个具名键）—— setSchedule 逐值校验，无需再转形状
        setSchedule(data)
      } catch (error) {
        // 保持安静（与 K 线加载失败只在控制台留一行同一策略）
        // eslint-disable-next-line no-console
        console.warn('[market] 事件时刻加载失败：', error)
      } finally {
        scheduleInFlight = null
      }
    })()

    scheduleInFlight = task
    return task
  }

  /** 取某事件的下一次触发时刻（毫秒）；没有数据返回 null */
  function scheduleAt(eventType: string): number | null {
    const table = schedule.value
    if (!table) return null
    const value = table[eventType]
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }

  /**
   * 距离某事件触发还有多少毫秒（可能为负 = 已到点/已过期）。
   *
   * ★ 现算而不是存“剩余量”：见 schedule 的说明（后台节流会让本地递减跑偏）。
   * ★ 返回 null 表示“无数据”（组件据此不渲染），与“剩余负数”是两件事。
   */
  function countdownOf(eventType: string, now: number = Date.now()): number | null {
    const at = scheduleAt(eventType)
    return at === null ? null : at - now
  }

  /** 清空所有事件时刻（切换市场源 / 登出时调） */
  function clearSchedule(): void {
    schedule.value = null
    scheduleFetchedAt.value = 0
    scheduleInFlight = null
  }

  /** 供 UI 显示的概览（调试面板/测试用） */
  const cachedKeys = computed(() => Object.keys(klines))
  return {
    // state
    livePrices,
    liveAverages,
    klines,
    status,
    errors,
    lastFetchedAt,
    historyEnabled,
    // 行情熔断（2026-10-13）
    lockUntil,
    lockedSymbols,
    // 事件倒计时（2026-10-16）
    schedule,
    // getters
    priceOf,
    averageOf,
    hasHistory,
    statusOf,
    cachedKeys,
    isLocked,
    lockSecondsLeft,
    lockCountdownText,
    // 事件倒计时 getters/actions
    scheduleAt,
    countdownOf,
    setSchedule,
    refreshSchedule,
    clearSchedule,
    // actions
    ingestTick,
    applyLockSeconds,
    clearLock,
    activate,
    ensureKLine,
    reloadKLine,
    getHistoryBars,
    getLiveBar,
    setHistoryEnabled,
    clearSymbol,
    reset,
  }
})

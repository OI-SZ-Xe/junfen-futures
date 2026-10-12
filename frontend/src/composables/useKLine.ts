/**
 * 文件路径: frontend/src/composables/useKLine.ts
 * 用途: K 线数据的编排层 —— 取历史、合并实时、切换品种/周期时的重置与缓存。
 *
 * 它在整个链路里的位置
 * ------------------------------------------------------------------
 *   /ws/game（tick）──▶ stores/game.ts ──转交──▶ stores/market.ts（分桶/缓存）
 *                                                        │
 *                                        this composable ─┘（编排 + 派生展示数据）
 *                                                        │
 *                                                  KLineChart.vue（只负责画）
 *
 *   组件因此完全不关心「数据从哪来、怎么合并」，只消费两个 ref：
 *     · bars    —— 历史 K 线（变化时图表调用 setData，整图刷新）
 *     · liveBar —— 当前未收线的那根（变化时图表调用 update，**只更新最后一根**）
 *   把两者分开，是「接收 tick 实时更新最后一根、不重绘整张图」这条要求的实现基础。
 *
 * ★ 为什么不是「一个 bars 数组包含一切」
 *   如果实时 tick 也让 bars 变化，图表每 500ms 就得 setData 一次
 *   （清空重画整张图），既浪费又会让用户的缩放/拖动位置被重置，
 *   视觉上还会闪。分成两个引用后，图表能精确地用 update() 只动最后一根。
 *
 * 切换品种 / 周期时的重置
 * ------------------------------------------------------------------
 *   · 品种变化：立即清掉上一个品种的图表数据（避免图表上残留着旧品种的 K 线，
 *     那是交易类界面里非常危险的一种错觉），然后拉新数据。
 *   · 周期变化：只换数据源，不清本地桶（同一品种的不同周期共享基础 1m 数据）。
 */

import { computed, ref, watch, type Ref } from 'vue'

import { useMarketStore } from '@/stores/market'
import { useSymbolStore } from '@/stores/symbol'
import {
  DEFAULT_KLINE_PERIOD,
  KLINE_FETCH_LIMIT,
  periodSpec,
  type KLinePeriodKey,
} from '@/utils/constants'
import type { KlineBar } from '@/types/api'

export interface UseKLineOptions {
  /** 品种代码（响应式） */
  symbol: Ref<string>
  /** 初始周期；默认「分时」 */
  initialPeriod?: KLinePeriodKey
  /** 请求根数 */
  limit?: number
  /** 是否在创建时立即加载（默认 true） */
  immediate?: boolean
}

export function useKLine(options: UseKLineOptions) {
  const { symbol, initialPeriod = DEFAULT_KLINE_PERIOD, limit = KLINE_FETCH_LIMIT } = options

  const marketStore = useMarketStore()
  const symbolStore = useSymbolStore()

  /** 当前周期档位 */
  const period = ref<KLinePeriodKey>(initialPeriod)

  /** 上一次成功加载的「品种|周期」标记，用于判断是否需要重新拉取 */
  const loadedKey = ref('')

  // ---------------------------------------------------------------------------
  // 派生数据
  // ---------------------------------------------------------------------------
  /**
   * 历史 K 线（不含实时补丁）。
   *
   * 依赖 market store 的响应式缓存：切换品种/周期后缓存被替换，
   * 这个 computed 会重新求值 → 图表 setData。
   */
  const bars = computed<KlineBar[]>(() => {
    if (!symbol.value) return []
    return marketStore.getHistoryBars(symbol.value, period.value)
  })

  /**
   * 当前未收线的一根（实时补丁）。
   *
   * 每个 tick 都会变（依赖 livePrices/liveTs），图表据此调用 series.update()。
   */
  const liveBar = computed<KlineBar | null>(() => {
    if (!symbol.value) return null
    return marketStore.getLiveBar(symbol.value, period.value)
  })

  /** 加载状态 */
  const loading = computed(
    () => marketStore.statusOf(symbol.value, period.value) === 'loading',
  )

  /** 错误信息（接口失败时非 null；此时图上显示的是本地兜底数据） */
  const error = computed(() => {
    const apiPeriod = periodSpec(period.value).apiPeriod
    return marketStore.errors[`${symbol.value}|${apiPeriod}`] ?? null
  })

  /** 当前是否完全没有数据可画（历史空 **且** 连未收线那根也没有） */
  const isEmpty = computed(() => bars.value.length === 0 && liveBar.value === null)

  /**
   * 正在使用本地兜底数据（接口失败）。
   *
   * ★ 判据从 `bars.length > 0` 改为 `!isEmpty`：
   *   修掉「未收线那根混进历史」后，本地兜底路径下刚开局的几秒内
   *   `bars` 可能确实为空（还没任何一根 1m 收线），但 `liveBar` 已经有值、
   *   图上确实在画本地数据 —— 那种情况下**仍然应该提示历史加载失败**，
   *   否则玩家会以为“这就是全部历史”（比不提示更糟）。
   */
  const usingFallback = computed(() => !!error.value && !isEmpty.value)

  /** 当前周期档位的描述（给按钮组/标签用） */
  const periodInfo = computed(() => periodSpec(period.value))

  // ---------------------------------------------------------------------------
  // 展示用派生：价格与涨跌幅
  // ---------------------------------------------------------------------------
  /**
   * 当前价。
   * 优先用实时 tick；没有 tick 时退到「最后一根 K 线的收盘」，
   * 这样刚打开还没收到推送时，表头也不会是空的。
   */
  const currentPrice = computed<number | null>(() => {
    const live = marketStore.priceOf(symbol.value)
    if (live !== null) return live
    const list = bars.value
    const last = list.length > 0 ? list[list.length - 1] : null
    return last ? last.close : null
  })

  /**
   * 基准价：最后一根**已收线** K 线的收盘。
   *
   * ⚠️ 这不是「昨收」。后端只保留最近 1500 根 1m（约 25 小时），
   *    没有日线级别的历史，因此拿不到真正的「上一交易日收盘价」。
   *    这里用「上一根已收线 K 线」作为图表意义上的基准（K 线图的标准做法），
   *    并在 UI 上明确标注为「相对上一根收盘」，避免误导。
   */
  const previousClose = computed<number | null>(() => {
    const list = bars.value
    if (list.length === 0) return null
    // 若最后一根的桶就是当前未收线桶，则基准要再往前一根
    const live = liveBar.value
    const last = list[list.length - 1]
    if (live && last.time === live.time) {
      return list.length >= 2 ? list[list.length - 2].close : null
    }
    return last.close
  })

  /** 相对上一根收盘的涨跌幅（小数比率；无基准时为 null） */
  const changePct = computed<number | null>(() => {
    const price = currentPrice.value
    const base = previousClose.value
    if (price === null || base === null || base === 0) return null
    return (price - base) / base
  })

  /** 相对**品种初始价**的涨跌幅 —— 对本游戏更有意义（初始价 = 均分基准） */
  const changeFromInitialPct = computed<number | null>(() => {
    const price = currentPrice.value
    const info = symbolStore.infoOf(symbol.value)
    if (price === null || !info || !info.initial) return null
    return (price - info.initial) / info.initial
  })

  /** 品种中文名（取不到就原样显示代码，不显示 undefined） */
  const symbolName = computed(() => symbolStore.nameOf(symbol.value))

  /** 品种静态信息（含 sigma；均分/总分另见 currentAverage，它们会变） */
  const symbolInfo = computed(() => symbolStore.infoOf(symbol.value) ?? null)

  /**
   * ★ 当前分数（科目=均分 / 班级=平均总分）—— **实时帧优先、接口缓存兜底**。
   *
   * 为什么不能直接用 symbolInfo.impliedAverage：
   *   symbolInfo 来自一次拉取的品种表（静态），而考试会改分数。
   *   只读它的话，考试后图表头部的「均分」会一直停在开局值。
   *   （与 MarketList / OrderPanel 三处口径完全一致：实时帧 > 接口缓存）
   */
  const currentAverage = computed<number | null>(() => {
    return marketStore.averageOf(symbol.value) ?? symbolInfo.value?.impliedAverage ?? null
  })

  // ---------------------------------------------------------------------------
  // 加载编排
  // ---------------------------------------------------------------------------
  /**
   * 确保当前 品种+周期 的数据已就绪。
   *
   * 幂等：market store 内部对「已有缓存」与「请求进行中」都做了短路，
   * 因此这里随便调（watch 触发、组件 mounted、用户点刷新）都不会重复请求。
   */
  async function load(force = false): Promise<void> {
    const code = symbol.value
    if (!code) return

    const key = `${code}|${period.value}`
    if (!force && loadedKey.value === key && !error.value) {
      return
    }

    if (force) {
      await marketStore.reloadKLine(code, period.value)
    } else {
      await marketStore.ensureKLine(code, period.value, limit)
    }
    loadedKey.value = key
  }

  /** 切换周期（同时触发加载） */
  function setPeriod(next: KLinePeriodKey): void {
    if (period.value === next) return
    period.value = next
  }

  /** 手动刷新（图上「重试」按钮） */
  function refresh(): Promise<void> {
    return load(true)
  }

  // ---------------------------------------------------------------------------
  // 监听：品种 / 周期变化
  // ---------------------------------------------------------------------------
  /**
   * 品种变化 → 重置图表数据 + 重新加载。
   *
   * ★ 这里刻意**不**等新数据到齐再清空：先清空能让图表立刻变成空白，
   *   避免「已经切到数学了，图上还是语文的 K 线」这种危险错觉
   *   （交易界面里，看错品种的代价是真实的）。
   */
  watch(
    () => symbol.value,
    (next, previous) => {
      if (previous && previous !== next) {
        marketStore.clearSymbol(previous)
        loadedKey.value = ''
      }
      void load()
    },
    { immediate: options.immediate !== false },
  )

  /** 周期变化 → 只需要加载对应周期的数据（本地 1m 桶是共享的，不能清） */
  watch(period, () => {
    void load()
  })

  return {
    // 状态
    period,
    // 数据（图表消费这三个）
    bars,
    liveBar,
    // 展示派生
    currentPrice,
    changePct,
    changeFromInitialPct,
    previousClose,
    symbolName,
    symbolInfo,
    currentAverage,
    periodInfo,
    // 加载状态
    loading,
    error,
    usingFallback,
    isEmpty,
    // 动作
    setPeriod,
    refresh,
    load,
  }
}

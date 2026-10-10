<!--
  文件路径: frontend/src/components/KLine/KLineChart.vue
  用途: K 线图组件 —— 基于 TradingView Lightweight Charts。

  设计要点（对应需求逐条）
  ------------------------------------------------------------------
   · 红涨绿跌（A 股习惯）→ 深色 #F85149/#3FB950，浅色 #CF222E/#1A7F37（UI 文档 2.1）
   · 深/浅主题自适应 → 监听 theme store，对 chart 与 series 都 applyOptions。
     注意：图表把颜色画进 canvas，**解析不了 CSS 变量**，
     所以颜色只能取 utils/constants.CHART_COLORS 的真实 hex。
   · 实时更新最后一根、不重绘整张图 → 分两个 watch：
       watch(bars)    → series.setData()   （只在换品种/周期/重载时发生）
       watch(liveBar) → series.update()    （每个 tick 发生，只动最后一根）
   · 十字光标显示价格与时间 → 除库自带的价格轴/时间轴标签外，
     顶部还有一个自定义图例，显示光标所在那根的**完整 OHLC + 涨跌幅**与时间。
     手机端触摸也能触发（Lightweight Charts 原生支持触摸）。
   · 顶部显示品种名 / 当前价 / 涨跌幅 → 头部条，数字用等宽字体（num-mono）。
   · **所有周期一律蜡烛图**（含分时）—— 见 utils/constants.ts 的 PERIODS 说明。

  ★ 悬浮图例的取值口径（很容易写错，所以写清楚）
    · 时间：取**该周期的时间桶起点**（分时/1 分到秒，日线只到日期）；
    · OHLC：直接取该根的四个价（蜡烛图数据天然就有，不自己算）；
    · 涨跌幅：**相对前一根的收盘价**（`(本根收盘 − 前一根收盘) ÷ 前一根收盘`），
      而不是“相对开盘”—— 后者是“实体涨跌”，与玩家看图的习惯不一致。
      光标落在第一根（没有前一根）时显示「—」而**不编造**数字。
    · 着色：OHLC 与涨跌幅按**该根自己的方向**着色（红涨绿跌），
      而不是按“最右侧那根”的方向 —— 否则光标移到早一点的阴线上时，
      数字会是红色但实际在跌（信息自相矛盾）。

  ★ 三个重要的实现细节
     1) 图表实例**不能**放进 ref/reactive。Vue 的响应式代理会包装它的内部对象
        （含 canvas 与大量方法），既浪费又可能在 resize/update 时行为异常。
        所以这里用普通 `let` 变量保存（不参与模板渲染，无需响应式）。
     2) 容器尺寸变化必须手动同步给图表：Lightweight Charts 自带 autoSize 在
        v4 里对 flex 布局的容器并不可靠（首屏常算出 0 宽），
        因此用 ResizeObserver 显式调用 chart.resize(w, h)。
     3) 组件卸载必须 chart.remove() + 断开 observer + 取消订阅，
        否则切页面会残留 canvas 与事件监听（内存泄漏 + 回调打到已销毁的组件上）。
-->

<script setup lang="ts">
import {
  ColorType,
  CrosshairMode,
  LineStyle,
  createChart,
  type CandlestickData,
  type IChartApi,
  type ISeriesApi,
  type LineData,
  type MouseEventParams,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts'
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'

import { useKLine } from '@/composables/useKLine'
import { useMobileLayout } from '@/composables/useMobileLayout'
import { useThemeStore } from '@/stores'
import { CHART_COLORS, PERIODS } from '@/utils/constants'
import {
  DATE_FORMATS,
  directionTextClass,
  formatPrice,
  formatSignedPercent,
  formatTime,
} from '@/utils/format'
import type { KlineBar } from '@/types/api'

// ===========================================================================
// Props
// ===========================================================================
const props = withDefaults(
  defineProps<{
    /** 品种代码，如 MAT */
    symbol: string
    /**
     * 频道 ID（Mode B / C 用）。
     *
     * 当前行情是 Mode A 全局的（/api/market/klines 不带频道参数），
     * 因此这个 prop 暂时只用于**显示**与将来接入频道行情时区分数据源。
     * 保留它是因为频道版 K 线的调用方式与会话内图表不同（每频道独立价格），
     * 现在就把接口形状定下来，避免以后改所有调用点。
     */
    channelId?: number
    /** 初始周期 */
    initialPeriod?: (typeof PERIODS)[number]['key']
    /** 容器高度（默认铺满父容器） */
    height?: number | string
  }>(),
  {
    channelId: undefined,
    initialPeriod: undefined,
    height: '100%',
  },
)

// ===========================================================================
// 状态
// ===========================================================================
const themeStore = useThemeStore()

/**
 * 是否手机端（< 1024px）。
 *
 * ★ 这里只用来改一句提示文案（「触摸查看」/「悬停查看」）——
 *   十字光标本身在手机与桌面是**同一套实现**：
 *   Lightweight Charts 原生支持触摸，触摸拖动时同样会触发
 *   `subscribeCrosshairMove`，所以不需要为手机另写一套。
 */
const { isMobile } = useMobileLayout()

/** 图表容器 */
const containerRef = ref<HTMLDivElement | null>(null)

/** 十字光标所在的 K 线（null = 光标不在图上） */
const hoveredBar = ref<KlineBar | null>(null)
/** 光标的时间文本（库给的是 Time，需要自己格式化） */
const hoveredTime = ref<string>('')
/** 光标那根相对**前一根**的涨跌幅（小数；第一根或拿不到前一根时为 null） */
const hoveredChange = ref<number | null>(null)
/** 光标那根自己的方向：1 涨 / -1 跌 / 0 平（只用于图例着色） */
const hoveredDirection = ref<1 | -1 | 0>(0)

/**
 * 时间 → 下标 的查表（用于找「前一根」）。
 *
 * ★ 为什么用 Map 而不是 `bars.findIndex()`：
 *   `subscribeCrosshairMove` 在鼠标移动时**每帧都可能触发**，
 *   而 findIndex 是 O(n)。300 根时差别不大，但这是完全不必要的开销，
 *   且随 K 线上限提高会线性变差。Map 一次构建、查询 O(1)。
 *   构建时机：applyData（全量设置数据）时重建。
 */
let barIndexByTime = new Map<number, number>()

/** 图表实例（刻意不用 ref，见文件头说明 1） */
let chart: IChartApi | null = null
/** 当前系列（蜡烛或折线，两种类型共用一个变量） */
let series: ISeriesApi<'Candlestick'> | ISeriesApi<'Line'> | null = null
/** 当前系列的渲染类型，用于判断切周期时是否需要重建系列 */
let currentSeriesType: 'line' | 'candlestick' | null = null
/** 已应用数据的最后一根时间（秒），用于挡住「时间倒退」的 update（见文件头及 market store 说明） */
let lastAppliedTime = 0
/** ResizeObserver */
let resizeObserver: ResizeObserver | null = null
/** 主题取消订阅 */
let stopThemeWatch: (() => void) | null = null

/** 组件是否已挂载（防止 watch 在 chart 还没建好时触发绘制） */
const mounted = shallowRef(false)

// ===========================================================================
// 数据
// ===========================================================================
/** symbol 需要是 ref 才能被 composable 监听 */
const symbolRef = computed(() => props.symbol)

const kline = useKLine({
  symbol: symbolRef,
  initialPeriod: props.initialPeriod,
})

const {
  period,
  bars,
  liveBar,
  currentPrice,
  changePct,
  changeFromInitialPct,
  symbolName,
  symbolInfo,
  periodInfo,
  loading,
  error,
  usingFallback,
  isEmpty,
  setPeriod,
  refresh,
} = kline

// ===========================================================================
// 主题色（canvas 只能用真实 hex，不能用 CSS 变量）
// ===========================================================================
const colors = computed(() => CHART_COLORS[themeStore.isDark ? 'dark' : 'light'])

/** 涨跌方向：1 涨 / -1 跌 / 0 平（用于头部数字染色） */
const direction = computed<1 | -1 | 0>(() => {
  const pct = changePct.value
  if (pct === null || pct === 0) return 0
  return pct > 0 ? 1 : -1
})

/** 头部显示的涨跌摘要 */
const changeText = computed(() => formatSignedPercent(changePct.value))
const changeFromInitialText = computed(() => formatSignedPercent(changeFromInitialPct.value))

/**
 * 悬浮图例用的时间格式。
 *
 * ★ 为什么要分周期：15 分及以下的桶只差几分钟，不显示秒就分不出是哪一根；
 *   而日线显示到秒毫无意义、还会把图例宽度撑破。
 *   → 日线只到「日」，15 分及以下到「分」，分时/1 分精确到「秒」。
 */
const hoverTimeFormat = computed(() => {
  const apiPeriod = periodInfo.value.apiPeriod
  if (apiPeriod === '1d') return 'YYYY-MM-DD'
  if (apiPeriod === '1m') return DATE_FORMATS.full
  return DATE_FORMATS.datetime
})

/** 悬浮的涨跌幅文本（带正负号；无前一根时显示「—」，不编数字） */
const hoveredChangeText = computed(() =>
  hoveredChange.value === null ? '—' : formatSignedPercent(hoveredChange.value),
)

// ===========================================================================
// 图表生命周期
// ===========================================================================
/** 把 K 线转成蜡烛图数据（time 原样传：它已经是秒，见 types/api.KlineBar） */
function toCandleData(list: KlineBar[]): CandlestickData<UTCTimestamp>[] {
  return list.map((bar) => ({
    time: bar.time as UTCTimestamp,
    open: bar.open,
    high: bar.high,
    low: bar.low,
    close: bar.close,
  }))
}

/** 把 K 线转成折线数据（分时模式：只画收盘价） */
function toLineData(list: KlineBar[]): LineData<UTCTimestamp>[] {
  return list.map((bar) => ({
    time: bar.time as UTCTimestamp,
    value: bar.close,
  }))
}

/** 创建图表（挂载时调用一次） */
function createChartInstance(): void {
  const container = containerRef.value
  if (!container) return

  const palette = colors.value

  chart = createChart(container, {
    width: container.clientWidth,
    height: container.clientHeight,
    layout: {
      // 深色/浅色背景由 JS 显式设置（canvas 不认 CSS 变量）
      background: { type: ColorType.Solid, color: palette.background },
      textColor: palette.textDim,
      // 等宽字体：价格轴的数字在跳动时不会左右晃（UI 文档 2.2 的「关键」）
      fontFamily: "'JetBrains Mono', 'Roboto Mono', ui-monospace, Menlo, Consolas, monospace",
      fontSize: 11,
    },
    grid: {
      vertLines: { color: palette.grid, style: LineStyle.Dotted },
      horzLines: { color: palette.grid, style: LineStyle.Dotted },
    },
    crosshair: {
      // Normal：十字线跟随指针（不吸附）。
      // 不用 Magnet：它会把水平线吸到收盘价上，看起来“在格子上”但不是玩家指的位置，
      // 看盘时反而是干扰（且拖动手感会变）。
      mode: CrosshairMode.Normal,
      vertLine: {
        color: palette.textDim,
        width: 1,
        style: LineStyle.Dashed,
        labelBackgroundColor: palette.accent,
      },
      horzLine: {
        color: palette.textDim,
        width: 1,
        style: LineStyle.Dashed,
        labelBackgroundColor: palette.accent,
      },
    },
    rightPriceScale: {
      borderColor: palette.grid,
      // 价格保留 2 位小数（本系统价格量级为 4~50）
      scaleMargins: { top: 0.12, bottom: 0.12 },
    },
    timeScale: {
      borderColor: palette.grid,
      timeVisible: true,
      secondsVisible: false,
      // 右侧留一点空位，避免最新一根贴着边
      rightOffset: 4,
    },
    localization: {
      locale: 'zh-CN',
      priceFormatter: (price: number) => price.toFixed(2),
    },
    handleScale: {
      // 允许滚轮缩放与拖动，但禁用「按价格轴拖动缩放」——
      // 交易界面上误拖价格轴会让图表瞬间变形，体验很差。
      axisPressedMouseMove: { time: true, price: false },
    },
  })

  // 十字光标 → 更新顶部图例
  chart.subscribeCrosshairMove(handleCrosshairMove)

  // 主题切换时同步图表颜色
  stopThemeWatch = watch(
    () => themeStore.isDark,
    () => applyTheme(),
  )
}

/** 十字光标移动：读取光标处那根 K 线，喂给图例 */
function handleCrosshairMove(param: MouseEventParams<Time>): void {
  if (!chart || !series) return

  // 光标移出图表：清掉图例（回到「显示最新一根」的状态）
  if (!param.time || !param.point) {
    clearHover()
    return
  }

  const data = param.seriesData.get(series)
  if (!data) {
    hoveredBar.value = null
    return
  }

  // 折线系列只有 value，没有 OHLC —— 用 value 补齐成一个「扁平」bar。
  // ⚠️ 当前所有周期都是蜡烛图（见 constants.PERIODS），这段兜底是为了
  //     “把 constants 里 chartType 改回 line 不该连带改这里”。
  const raw = data as Partial<CandlestickData<UTCTimestamp>> & { value?: number }
  const close = typeof raw.close === 'number' ? raw.close : (raw.value ?? null)
  if (close === null) return

  const open = typeof raw.open === 'number' ? raw.open : close
  const high = typeof raw.high === 'number' ? raw.high : close
  const low = typeof raw.low === 'number' ? raw.low : close

  hoveredBar.value = { time: param.time as number, open, high, low, close }

  // ---- param.time 对日线可能是 BusinessDay 对象，这里只处理数值型（秒）----
  if (typeof param.time !== 'number') {
    hoveredTime.value = ''
    hoveredChange.value = null
    hoveredDirection.value = 0
    return
  }

  hoveredTime.value = formatTime(param.time * 1000, hoverTimeFormat.value)

  // ---- 涨跌幅：相对**前一根收盘**（不是相对开盘，见文件头说明）----
  const index = barIndexByTime.get(param.time)
  const prev = index !== undefined && index > 0 ? bars.value[index - 1] : undefined
  const prevClose = prev?.close ?? null
  hoveredChange.value =
    prevClose !== null && prevClose > 0 ? (close - prevClose) / prevClose : null

  // ---- 着色：优先用「相对前一根」的涨跌（与涨跌幅数字一致）；
  //      拿不到前一根时退化为「收 vs 开」（实体方向），绝不默认成“涨” ----
  if (hoveredChange.value !== null && hoveredChange.value !== 0) {
    hoveredDirection.value = hoveredChange.value > 0 ? 1 : -1
  } else if (close > open) {
    hoveredDirection.value = 1
  } else if (close < open) {
    hoveredDirection.value = -1
  } else {
    hoveredDirection.value = 0
  }
}

/** 清空悬浮态（光标移出 / 切周期 / 切品种时调用） */
function clearHover(): void {
  hoveredBar.value = null
  hoveredTime.value = ''
  hoveredChange.value = null
  hoveredDirection.value = 0
}

/** 创建/重建系列（类型变化时） */
function ensureSeries(type: 'line' | 'candlestick'): void {
  if (!chart) return
  if (series && currentSeriesType === type) return

  // 类型变了：先拆掉旧系列再建新的（同一张图上不能有两个系列叠着）
  if (series) {
    chart.removeSeries(series)
    series = null
  }

  const palette = colors.value

  if (type === 'candlestick') {
    series = chart.addCandlestickSeries({
      // 红涨绿跌（A 股习惯，UI 文档 2.1）
      upColor: palette.up,
      downColor: palette.down,
      borderUpColor: palette.up,
      borderDownColor: palette.down,
      wickUpColor: palette.up,
      wickDownColor: palette.down,
      priceLineVisible: false,
      lastValueVisible: true,
    })
  } else {
    // 分时：折线 + 淡淡的面积渐变，贴近国内软件的观感
    series = chart.addLineSeries({
      color: palette.accent,
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      crosshairMarkerVisible: true,
    })
  }

  currentSeriesType = type
  // 换系列后旧的时间记录失效，重置以免 update 被误挡
  lastAppliedTime = 0
}

/** 全量设置数据（换品种/周期/重载时） */
function applyData(): void {
  if (!chart || !mounted.value) return

  const type = periodInfo.value.chartType
  ensureSeries(type)

  if (!series) return

  const list = bars.value
  if (type === 'candlestick') {
    ;(series as ISeriesApi<'Candlestick'>).setData(toCandleData(list))
  } else {
    ;(series as ISeriesApi<'Line'>).setData(toLineData(list))
  }

  lastAppliedTime = list.length > 0 ? list[list.length - 1].time : 0

  // 重建「时间 → 下标」查表（悬浮图例算“前一根收盘”要用，见 handleCrosshairMove）
  barIndexByTime = new Map(list.map((bar, index) => [bar.time, index]))

  // 换品种/周期后把视野拉回最新的一段。
  // 注意：只在「全量设置」时做，不在每个 tick 做 ——
  // 否则每 500ms 一次 fitContent，用户拖动/缩放的视野会被不断重置。
  if (list.length > 0) {
    chart.timeScale().fitContent()
  }
}

/**
 * 只更新最后一根（每个 tick 调用）。
 *
 * ★ 这是「不重绘整张图」的关键：series.update() 只会重画最后一根柱子，
 *   也是 Lightweight Charts 专为实时行情提供的接口。
 */
function applyLiveBar(): void {
  if (!chart || !series || !mounted.value) return

  const bar = liveBar.value
  if (!bar) return

  // 挡掉「时间倒退」：库对 time < 最后一根的 update **不报错也不生效**（静默失败），
  // 先自己判掉，便于用日志定位问题（否则会误以为是数据没来）。
  if (lastAppliedTime !== 0 && bar.time < lastAppliedTime) {
    return
  }

  try {
    if (currentSeriesType === 'candlestick') {
      ;(series as ISeriesApi<'Candlestick'>).update({
        time: bar.time as UTCTimestamp,
        open: bar.open,
        high: bar.high,
        low: bar.low,
        close: bar.close,
      })
    } else {
      ;(series as ISeriesApi<'Line'>).update({
        time: bar.time as UTCTimestamp,
        value: bar.close,
      })
    }
    lastAppliedTime = bar.time
  } catch (err) {
    // 极端情况下（如乱序数据）库会抛错，绝不能让一个 tick 打断后续所有更新
    // eslint-disable-next-line no-console
    console.warn('[KLine] 实时更新最后一根失败：', err)
  }
}

/** 应用主题（切换时调用；不重建图表，只改颜色） */
function applyTheme(): void {
  if (!chart) return
  const palette = colors.value

  chart.applyOptions({
    layout: {
      background: { type: ColorType.Solid, color: palette.background },
      textColor: palette.textDim,
    },
    grid: {
      vertLines: { color: palette.grid },
      horzLines: { color: palette.grid },
    },
    crosshair: {
      vertLine: { color: palette.textDim, labelBackgroundColor: palette.accent },
      horzLine: { color: palette.textDim, labelBackgroundColor: palette.accent },
    },
    rightPriceScale: { borderColor: palette.grid },
    timeScale: { borderColor: palette.grid },
  })

  // 系列的颜色也要跟着换：深色下的涨红 #F85149 与浅色下的 #CF222E 不同，
  // 只改背景不改系列，浅色主题下会出现「糊在一起看不清」的红。
  if (series && currentSeriesType === 'candlestick') {
    ;(series as ISeriesApi<'Candlestick'>).applyOptions({
      upColor: palette.up,
      downColor: palette.down,
      borderUpColor: palette.up,
      borderDownColor: palette.down,
      wickUpColor: palette.up,
      wickDownColor: palette.down,
    })
  } else if (series) {
    ;(series as ISeriesApi<'Line'>).applyOptions({ color: palette.accent })
  }
}

/** 容器尺寸变化 → 同步给图表 */
function handleResize(): void {
  const container = containerRef.value
  if (!chart || !container) return
  const width = container.clientWidth
  const height = container.clientHeight
  if (width <= 0 || height <= 0) return
  chart.resize(width, height)
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  createChartInstance()
  mounted.value = true

  // 首屏尺寸：等一帧，让父容器的 flex 布局先算完（否则常拿到 0 高）
  requestAnimationFrame(() => {
    handleResize()
    applyData()
    applyLiveBar()
  })

  resizeObserver = new ResizeObserver(() => handleResize())
  if (containerRef.value) {
    resizeObserver.observe(containerRef.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  stopThemeWatch?.()
  stopThemeWatch = null
  // 必须显式销毁：会一并清掉 canvas、监听器与 requestAnimationFrame
  chart?.remove()
  chart = null
  series = null
  currentSeriesType = null
})

// ---- 数据变化 → 全量重绘（只在换品种/周期/重载时）----
watch(bars, () => applyData())

// ---- 实时 tick → 只更新最后一根 ----
watch(liveBar, () => applyLiveBar())

// ---- 周期/品种变化时清掉悬停图例（否则会残留上一个周期的数据）----
watch([period, () => props.symbol], () => {
  clearHover()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col bg-bg-primary">
    <!-- ================= 头部：品种 / 价格 / 涨跌 ================= -->
    <header class="flex shrink-0 flex-wrap items-center gap-x-4 gap-y-1 border-b border-border px-3 py-1.5">
      <!-- 品种名与元信息 -->
      <div class="flex min-w-0 items-baseline gap-2">
        <h3 class="truncate-1 text-title-sm text-text-primary">{{ symbolName }}</h3>
        <span class="num-mono text-[11px] text-text-disabled">{{ symbol }}</span>
        <!-- 频道徽标：Mode B/C 时显示，避免与 Mode A 的全局行情混淆 -->
        <span
          v-if="channelId"
          class="rounded-tag border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent"
        >
          频道 {{ channelId }}
        </span>
      </div>

      <!-- 当前价（等宽 + 涨跌染色） -->
      <div class="flex items-baseline gap-2">
        <span class="num-mono text-num-md" :class="directionTextClass(direction)">
          {{ currentPrice === null ? '—' : formatPrice(currentPrice) }}
        </span>
        <span class="num-mono text-num-xs" :class="directionTextClass(direction)">
          {{ changeText }}
        </span>
      </div>

      <!-- 相对初始价的涨跌（本游戏里初始价 = 均分基准，比「上一根收盘」更有意义） -->
      <div class="flex items-baseline gap-1 text-[11px] text-text-secondary">
        <span>相对初始</span>
        <span class="num-mono" :class="directionTextClass(direction)">
          {{ changeFromInitialText }}
        </span>
        <span v-if="symbolInfo" class="num-mono text-text-disabled">
          （{{ formatPrice(symbolInfo.initial) }}）
        </span>
      </div>

      <!-- 隐含均分：科目 = 价格 × 10，这对玩家理解「标的物」很重要 -->
      <div
        v-if="symbolInfo?.impliedAverage"
        class="hidden items-baseline gap-1 text-[11px] text-text-secondary sm:flex"
      >
        <span>{{ symbolInfo.type === 'subject' ? '隐含均分' : '平均总分' }}</span>
        <span class="num-mono text-text-primary">{{ symbolInfo.impliedAverage }}</span>
      </div>

      <!-- 周期切换 -->
      <div class="ml-auto flex shrink-0 items-center gap-1">
        <button
          v-for="item in PERIODS"
          :key="item.key"
          type="button"
          class="rounded-btn px-2 py-0.5 text-caption transition-colors"
          :class="
            period === item.key
              ? 'bg-accent/15 text-accent'
              : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
          "
          :title="`切换到${item.label}`"
          @click="setPeriod(item.key)"
        >
          {{ item.label }}
        </button>

        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
          title="重新拉取 K 线"
          @click="refresh()"
        >
          刷新
        </button>
      </div>
    </header>

    <!-- ================= 状态提示条 ================= -->
    <div
      v-if="usingFallback"
      class="shrink-0 border-b border-warning/30 bg-warning/10 px-3 py-1 text-[11px] text-warning"
    >
      历史 K 线加载失败，当前显示的是本地累积数据（可能不完整）。{{ error }}
    </div>

    <!-- ================= 图表区 ================= -->
    <div class="relative min-h-0 flex-1">
      <!-- 图表容器：必须是有尺寸的块级元素；lightweight-charts 会往里插 canvas -->
      <div ref="containerRef" class="absolute inset-0" :style="{ height: height as string }" />

      <!--
        悬停图例（十字光标信息）：指针事件必须关闭，否则会挡住图表的鼠标/触摸事件。
        ★ 底色用不透明令牌（bg-bg-secondary）而不是半透明：
          半透明时浅色主题下会与白底 K 线糊在一起，数字看不清；
          深色主题下又会把柱体透出来。不透明 + 细边框，两套主题下都清晰。
      -->
      <div
        v-if="hoveredBar"
        class="pointer-events-none absolute left-2 top-2 rounded-card border border-border bg-bg-secondary/95 px-2.5 py-1.5 text-[11px] shadow-low backdrop-blur-sm"
      >
        <!-- 时间 + 涨跌幅（需求要求“时间”与“涨跌幅”都要有） -->
        <div class="mb-1 flex items-center gap-2">
          <span class="num-mono text-text-secondary">{{ hoveredTime }}</span>
          <span class="num-mono" :class="directionTextClass(hoveredDirection)">
            {{ hoveredChangeText }}
          </span>
        </div>

        <!-- 开 / 高 / 低 / 收：均按该根自己的方向着色（红涨绿跌） -->
        <div class="flex flex-wrap gap-x-2.5 gap-y-0.5">
          <span class="text-text-disabled">
            开
            <span class="num-mono" :class="directionTextClass(hoveredDirection)">
              {{ formatPrice(hoveredBar.open) }}
            </span>
          </span>
          <span class="text-text-disabled">
            高
            <span class="num-mono" :class="directionTextClass(hoveredDirection)">
              {{ formatPrice(hoveredBar.high) }}
            </span>
          </span>
          <span class="text-text-disabled">
            低
            <span class="num-mono" :class="directionTextClass(hoveredDirection)">
              {{ formatPrice(hoveredBar.low) }}
            </span>
          </span>
          <span class="text-text-disabled">
            收
            <span class="num-mono" :class="directionTextClass(hoveredDirection)">
              {{ formatPrice(hoveredBar.close) }}
            </span>
          </span>
        </div>
      </div>

      <!-- 十字光标提示（首次显示时给一句说明，避免玩家不知道可以悬停） -->
      <!--
        ★ 只在“有图且没悬停”时显示，且用极低对比度的文字：
          它是一条**引导提示**，不应该在交易界面上抢注意力。
      -->
      <div
        v-if="!hoveredBar && !isEmpty && !usingFallback"
        class="pointer-events-none absolute right-2 top-2 rounded-tag border border-border/60 bg-bg-secondary/80 px-1.5 py-0.5 text-[10px] text-text-disabled"
      >
        {{ isMobile ? '触摸' : '悬停' }}查看该根 OHLC
      </div>

      <!-- 加载中（首次加载才显示，避免切周期时闪屏） -->
      <div
        v-if="loading && isEmpty"
        class="pointer-events-none absolute inset-0 flex items-center justify-center"
      >
        <span class="text-caption text-text-secondary">加载 {{ periodInfo.label }} 数据…</span>
      </div>

      <!-- 空态：区分「没有 tick」与「真的没有行情」 -->
      <div
        v-else-if="isEmpty"
        class="pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-1"
      >
        <span class="text-2xl">📉</span>
        <span class="text-caption text-text-secondary">暂无 {{ symbolName }} 行情数据</span>
        <span class="text-[11px] text-text-disabled">
          行情每 500ms 推送一次；若长时间为空，请检查后端与 Redis 是否在运行
        </span>
      </div>
    </div>
  </div>
</template>

/**
 * 文件路径: frontend/src/utils/klineHover.ts
 * 用途: K 线「十字光标 → 悬浮图例」的**纯函数**实现 —— 不依赖 Vue、不依赖图表实例。
 *
 * ★★ 为什么把它从 KLineChart.vue 里抽出来
 *   这个 bug 的现场是「悬浮历史 K 线没有数据」。要判断问题出在
 *   「库没给数据」还是「我们的处理链」，必须能**单独喂入库的 param 并断言输出**。
 *   抽成纯函数后，`scripts/test-kline-hover.ts` 可以：
 *     · 用**真实** lightweight-charts（最小 DOM 桩）拿到**真实** param；
 *     · 把它喂给**这一份**产品代码；
 *     · 断言 tooltip 的 OHLC 与数据逐项一致。
 *   测试的是产品代码本身，不是复制品。
 *
 * ★★ 三条设计约定（都有测试钉住）
 *
 *   1) **清除只认「指针离开图表」**（`param.point` 缺失）
 *      图表为「最新一根不贴边」设了 `rightOffset: 4`。实测：鼠标落在最右那几根
 *      留白上时，库给的是 `point` 有值、`time === undefined`
 *      （库文档：*“undefined if the location of the event in the chart is outside
 *      the range of available data”*）。
 *      而库**只在鼠标移动时**发事件 —— 一旦误清除，鼠标不动就**不会自愈**。
 *
 *   2) **取值有两条来源，库拿不到就退到本地数据**（fail-safe）
 *      首选 `param.seriesData.get(series)`（库的原始数据，含未收线那根的实时值）；
 *      若取不到（键不匹配、数据正在整体替换、库静默失败…），则按 `param.time`
 *      在**本地历史**里查，再退到 `liveBar`。
 *      这样 tooltip 的可用性不再单点依赖库的 Map —— 后者一旦出问题，
 *      表现就是「光标在动但永远没有数据框」，且**不报任何错**。
 *
 *   3) **拿不到数据时「保持不动」而不是清空**
 *      悬浮在一根上时若发生数据刷新，清空会闪；保持不动是稳定的。
 */

import { DATE_FORMATS, formatSignedPercent, formatTime } from '@/utils/format'
import type { KlineBar } from '@/types/api'

/**
 * 本模块的行为版本号。
 *
 * ★ 用途有两个：
 *   · 诊断脚本据此判断「用户浏览器里跑的是不是这一版」（见 klineDebug.ts）；
 *   · 排查时能在 Console 里一眼确认修复是否已生效。
 * ⚠️ 改动本模块的**取值/清除行为**时，把它 +1。
 */
export const KLINE_HOVER_BUILD = 'A145'

/** 图例里展示的一根 K 线 */
export interface HoveredBar {
  time: number
  open: number
  high: number
  low: number
  close: number
}

/** 解析结果 */
export interface HoverResolution {
  /** 该根 K 线的 OHLC */
  bar: HoveredBar
  /** 时间文本（已按周期精度格式化） */
  timeText: string
  /** 相对**前一根收盘**的涨跌幅（小数比率；拿不到前一根时为 null） */
  changePct: number | null
  /** 该根自己的方向：1 涨 / -1 跌 / 0 平（只用于图例着色） */
  direction: 1 | -1 | 0
  /** ★ 数据来源：library = 库的 seriesData；local = 本地历史/未收线桶（兜底） */
  source: 'library' | 'local'
}

/**
 * 解析函数需要的库侧输入。
 *
 * 刻意只声明用得到的字段（而不是整个 `MouseEventParams`）：
 * 这样测试可以构造最小 param，不必伪造整个库的类型。
 *
 * ★ `S` 是「系列对象的类型」：`seriesData` 是 `Map<ISeriesApi, 数据>`，
 *   把键类型交给泛型推导，产品代码传真实 param 时就能精确对上。
 */
export interface CrosshairInput<S = unknown> {
  /** `param.time`：库给的是秒（数值）；留白/离开时为 undefined */
  time: unknown
  /** `param.point`：离开图表时为 undefined */
  point: unknown
  /** `param.seriesData`：Map<ISeriesApi, 数据>（我们按 series 取）；缺失也允许 */
  seriesData?: { get: (series: S) => unknown } | null
  /** 当前系列（作为 seriesData 的键） */
  series: S
  /** 历史数组（用于找「前一根」算涨跌幅，也是兜底取值的来源） */
  bars: readonly KlineBar[]
  /**
   * 可选的「时间 → 下标」查表（组件在 applyData 时重建）。
   * 有查表就是 O(1)；没传时退化为 `findIndex`。两者结果一致。
   */
  indexByTime?: Map<number, number>
  /** 当前未收线那根（兜底取值的第二来源；库已含它，这里只作后备） */
  liveBar?: KlineBar | null
  /** 时间格式模板（按周期精度，见 KLineChart 的 hoverTimeFormat） */
  timeFormat?: string
}

/** 从任意来源读出一根 OHLC；读不出来返回 null */
function readOhlc(raw: unknown): { open: number; high: number; low: number; close: number } | null {
  if (!raw || typeof raw !== 'object') return null
  const data = raw as Partial<HoveredBar> & { value?: number }
  // 折线系列只有 value：用 value 补齐成一个「扁平」bar。
  // ⚠️ 当前所有周期都是蜡烛图（见 constants.PERIODS）；这段兜底是为了
  //    「把 constants 里 chartType 改回 line」不该连带改这里。
  const close = typeof data.close === 'number' ? data.close : (data.value ?? null)
  if (typeof close !== 'number' || !Number.isFinite(close)) return null
  const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : close)
  return { open: num(data.open), high: num(data.high), low: num(data.low), close }
}

/** 时间 → 在本地历史里的下标（-1 = 找不到） */
function indexOfTime(
  time: unknown,
  bars: readonly KlineBar[],
  indexByTime?: Map<number, number>,
): number {
  if (typeof time !== 'number') return -1
  const hit = indexByTime?.get(time)
  if (typeof hit === 'number') return hit
  return bars.findIndex((b) => b.time === time)
}

/**
 * 把库的十字光标参数解析成「图例要显示的内容」。
 *
 * :return: 解析结果；返回 **null = 本次「不动」**（保留上一次内容，不清空）
 */
export function resolveCrosshairBar<S>(input: CrosshairInput<S>): HoverResolution | null {
  const { time, bars } = input

  const index = indexOfTime(time, bars, input.indexByTime)

  // ---- 一、首选：库的 seriesData（含未收线那根的实时值）----
  let ohlc = readOhlc(input.seriesData?.get(input.series))
  let source: 'library' | 'local' = 'library'

  // ---- 二、兜底一：本地历史里同一时间的根 ----
  if (!ohlc && index >= 0) {
    ohlc = readOhlc(bars[index])
    source = 'local'
  }

  // ---- 三、兜底二：未收线那一根（它不在「已收线历史」里）----
  if (!ohlc) {
    const live = input.liveBar
    if (live && typeof time === 'number' && live.time === time) {
      ohlc = readOhlc(live)
      source = 'local'
    }
  }

  // 三条来源都没有 → 不动（例如左右留白、数据正在被整体替换）
  if (!ohlc) return null

  // ---- 时间文本：只处理数值型（日线的 BusinessDay 对象另有格式，这里不猜）----
  const timeText =
    typeof time === 'number'
      ? formatTime(time * 1000, input.timeFormat ?? DATE_FORMATS.datetime)
      : '—'

  // ---- 涨跌幅：相对**前一根收盘**（不是相对开盘，见文件头说明）----
  const prevClose = index > 0 ? bars[index - 1].close : null
  const changePct =
    prevClose !== null && prevClose > 0 ? (ohlc.close - prevClose) / prevClose : null

  // ---- 着色：优先用「相对前一根」的涨跌（与涨跌幅数字一致）；
  //      拿不到前一根时退化为「收 vs 开」（实体方向），绝不默认成“涨” ----
  let direction: 1 | -1 | 0 = 0
  if (changePct !== null && changePct !== 0) {
    direction = changePct > 0 ? 1 : -1
  } else if (ohlc.close > ohlc.open) {
    direction = 1
  } else if (ohlc.close < ohlc.open) {
    direction = -1
  }

  return {
    bar: { time: typeof time === 'number' ? time : 0, ...ohlc },
    timeText,
    changePct,
    direction,
    source,
  }
}

/**
 * 是否应当**清除**悬浮图例。
 *
 * ★ 判据只有一条：**指针真的离开了图表**（`param.point` 缺失）。
 *
 * 为什么不能把「`time` 缺失」也当成离开：
 *   右侧留白（`timeScale.rightOffset`，本项目为 4）会让库给出
 *   `point` 有值、`time === undefined`。旧实现把这种情况也清除，
 *   于是「往右挪一点点图例就消失，且不会自己回来」。
 */
export function shouldClearHover(input: Pick<CrosshairInput<unknown>, 'point'>): boolean {
  return !input.point
}

/** 图例的涨跌幅文案（无前一根时显示「—」，不编数字） */
export function hoveredChangeText(changePct: number | null): string {
  return changePct === null ? '—' : formatSignedPercent(changePct)
}

// ===========================================================================
// 决策层：把「该清 / 该不动 / 该更新」这一判断也变成可测的纯函数
// ===========================================================================
/**
 * 一次十字光标事件的决策。
 *
 * ★★ 为什么要有这一层（而不是让组件直接 if/else）
 *   组件的难点从来不是“怎么算 OHLC”，而是**三态判断**：
 *     清（离开）／不动（拿不到数据）／更新（拿到数据）。
 *   旧代码的 bug 恰好就发生在“三态判断”上（把留白当成离开）。
 *   把判断抽成纯函数后，三种情形都能被**逐条断言**，
 *   组件只剩「把结果写进 ref」这一件事。
 */
export type HoverDecision =
  /** 指针离开图表 → 清空 */
  | { action: 'clear' }
  /** 拿不到数据（留白 / 数据替换中）→ **保持上一次内容** */
  | { action: 'keep' }
  /** 拿到数据 → 更新 */
  | { action: 'update'; resolution: HoverResolution }

/**
 * 十字光标事件 → 决策。
 *
 * ⚠️ 这是**组件唯一该依赖的入口**（组件不再自己判 if）：
 *   KLineChart.handleCrosshairMove 拿到 decision 后只做三件事：
 *   clear → clearHover()；keep → 什么都不做；update → 写 4 个 ref。
 */
export function decideHover<S>(input: CrosshairInput<S>): HoverDecision {
  if (shouldClearHover(input)) return { action: 'clear' }
  const resolution = resolveCrosshairBar(input)
  return resolution ? { action: 'update', resolution } : { action: 'keep' }
}

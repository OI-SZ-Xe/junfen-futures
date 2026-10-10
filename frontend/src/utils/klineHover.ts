/**
 * 文件路径: frontend/src/utils/klineHover.ts
 * 用途: K 线「十字光标 → 悬浮图例」的**纯函数**实现 —— 不依赖 Vue、不依赖图表实例。
 *
 * ★★ 为什么要把它从 KLineChart.vue 里抽出来
 *   这个 bug 的现场是「悬浮历史 K 线没有数据」。要判断问题出在
 *   「库没给数据」还是「我们的处理链」，必须能**单独喂入库的 param 并断言输出**。
 *   而组件里那份实现绑着 chart/series/ref，没法在 Node 里直接跑
 *   （沙箱/CI 里没有浏览器，lightweight-charts 需要 DOM）。
 *   抽成纯函数后，`scripts/test-kline-hover.ts` 可以：
 *     · 用**真实** lightweight-charts（最小 DOM 桩）拿到**真实** param；
 *     · 把它喂给**这一份**产品代码；
 *     · 断言 tooltip 的 OHLC 与数据逐项一致。
 *   测试的是产品代码本身，不是复制品。
 *
 * ★★ 两个被修掉的真实缺陷（都由上面的测试钉住）
 *
 *   1) **右侧留白会把 tooltip 清掉**（本轮新增的修复）
 *      图表为了「最新一根不贴边」设了 `rightOffset: 4`（KLineChart.vue）。
 *      实测（scripts/test-kline-hover.ts B 段）：鼠标落在最右约 4 根宽度的留白上时，
 *      `param.point` 有值但 **`param.time === undefined`**（库的行为：
 *      "The value will be undefined if the location of the event in the chart
 *      is outside the range of available data"）。
 *      旧实现是「time 或 point 任一缺失 → 清除图例」，
 *      于是**鼠标往右多挪一点点，图例就消失**，而且因为鼠标没再移动，
 *      库不会再发 crosshairMove → 图例**不会自己回来**（要等下一次移动）。
 *      这就是「历史区域看不到数据」的一种典型现场（玩家在中右部活动）。
 *      → 现在只在**真正离开图表**（`point` 缺失）时清除；
 *        `point` 有值但 `time` 缺失（左右留白）时**保留上一根的内容**（不动）。
 *
 *   2) **清除后不会自动恢复**（同上，已由 1 的修复一并解决）
 *      额外给组件加了「清空悬浮态」的显式入口（切周期/品种/重载时调用），
 *      避免残留上一个周期的数据。
 */

import { DATE_FORMATS, formatSignedPercent, formatTime } from '@/utils/format'
import type { KlineBar } from '@/types/api'

/** 图例里展示的一根 K 线 */
export interface HoveredBar {
  time: number
  open: number
  high: number
  low: number
  close: number
}

/** 解析结果（null = 本次事件不该更新图例） */
export interface HoverResolution {
  /** 该根 K 线的 OHLC */
  bar: HoveredBar
  /** 时间文本（已按周期精度格式化） */
  timeText: string
  /** 相对**前一根收盘**的涨跌幅（小数比率；拿不到前一根时为 null） */
  changePct: number | null
  /** 该根自己的方向：1 涨 / -1 跌 / 0 平（只用于图例着色） */
  direction: 1 | -1 | 0
}

/**
 * 解析函数需要的库侧输入。
 *
 * 刻意只声明用得到的三个字段（而不是整个 `MouseEventParams`）：
 * 这样测试可以构造最小 param，不必伪造整个库的类型；
 * 产品代码调用时传真实 param 即可（结构兼容）。
 *
 * ★ `S` 是「系列对象的类型」：`seriesData` 是 `Map<ISeriesApi, 数据>`，
 *   直接写成 `{ get: (series: unknown) => unknown }` 会因为 Map 的键类型太具体
 *   而报 TS2322（不可赋值）。把键类型交给泛型推导，两边就都对得上。
 */
export interface CrosshairInput<S = unknown> {
  /** `param.time`：库给的是秒（数值）；留白/离开时为 undefined */
  time: unknown
  /** `param.point`：离开图表时为 undefined */
  point: unknown
  /** `param.seriesData`：Map<ISeriesApi, 数据>（我们按 series 取） */
  seriesData: { get: (series: S) => unknown }
  /** 当前系列（作为 seriesData 的键） */
  series: S
  /** 历史数组（用于找「前一根」算涨跌幅） */
  bars: readonly KlineBar[]
  /**
   * 可选的「时间 → 下标」查表（组件在 applyData 时重建）。
   *
   * ★ 为什么留这个口子：`subscribeCrosshairMove` 在鼠标移动时每帧都可能触发，
   *   有查表就是 O(1)；没传时退化为 `findIndex`（O(n)，但 1500 根也只有微秒级）。
   *   两者结果一致，因此测试可以只传 bars。
   */
  indexByTime?: Map<number, number>
  /** 时间格式模板（按周期精度，见 KLineChart 的 hoverTimeFormat） */
  timeFormat?: string
}

/**
 * 把库的十字光标参数解析成「图例要显示的内容」。
 *
 * 返回值语义（**调用方据此决定是「更新」「不动」还是「清除」**）：
 *   · 返回 HoverResolution → 更新图例
 *   · 返回 null           → **不动**（保留上一次的内容）
 *
 * ⚠️ 「不动」与「清除」是两回事，由调用方用 `shouldClearHover()` 区分：
 *    · 鼠标真正离开图表 → 清除
 *    · 落在右侧留白     → 不动（本次修复的要点，见文件头缺陷 1）
 */
export function resolveCrosshairBar<S>(input: CrosshairInput<S>): HoverResolution | null {
  const { time, seriesData, series, bars } = input

  // 拿不到该系列在这一位置的数据 → 本次不动（例如右侧留白、或数据正在被整体替换）
  const data = seriesData.get(series)
  if (!data) return null

  // 折线系列只有 value，没有 OHLC —— 用 value 补齐成一个「扁平」bar。
  // ⚠️ 当前所有周期都是蜡烛图（见 constants.PERIODS）；这段兜底是为了
  //    「把 constants 里 chartType 改回 line」不该连带改这里。
  const raw = data as Partial<HoveredBar> & { value?: number }
  const close = typeof raw.close === 'number' ? raw.close : (raw.value ?? null)
  if (close === null) return null

  const open = typeof raw.open === 'number' ? raw.open : close
  const high = typeof raw.high === 'number' ? raw.high : close
  const low = typeof raw.low === 'number' ? raw.low : close

  // ---- 时间文本：只处理数值型（日线的 BusinessDay 对象另有格式，这里不猜）----
  const timeText =
    typeof time === 'number'
      ? formatTime(time * 1000, input.timeFormat ?? DATE_FORMATS.datetime)
      : '—'

  // ---- 涨跌幅：相对**前一根收盘**（不是相对开盘，见 KLineChart 文件头说明）----
  const index =
    typeof time === 'number'
      ? (input.indexByTime?.get(time) ?? bars.findIndex((b) => b.time === time))
      : -1
  const prevClose = index > 0 ? bars[index - 1].close : null
  const changePct =
    prevClose !== null && prevClose > 0 ? (close - prevClose) / prevClose : null

  // ---- 着色：优先用「相对前一根」的涨跌（与涨跌幅数字一致）；
  //      拿不到前一根时退化为「收 vs 开」（实体方向），绝不默认成“涨” ----
  let direction: 1 | -1 | 0 = 0
  if (changePct !== null && changePct !== 0) {
    direction = changePct > 0 ? 1 : -1
  } else if (close > open) {
    direction = 1
  } else if (close < open) {
    direction = -1
  }

  return {
    bar: { time: typeof time === 'number' ? time : 0, open, high, low, close },
    timeText,
    changePct,
    direction,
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
 *   于是「往右挪一点点图例就消失，且不会自己回来」——
 *   因为库只在鼠标移动时发事件，静止的鼠标不会再触发回调。
 */
export function shouldClearHover(input: Pick<CrosshairInput<unknown>, 'point'>): boolean {
  return !input.point
}

/** 图例的涨跌幅文案（无前一根时显示「—」，不编数字） */
export function hoveredChangeText(changePct: number | null): string {
  return changePct === null ? '—' : formatSignedPercent(changePct)
}

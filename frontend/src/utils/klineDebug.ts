/**
 * 文件路径: frontend/src/utils/klineDebug.ts
 * 用途: K 线悬浮问题的**现场诊断通道**（默认近乎零开销；开启后可在 Console 里读）。
 *
 * ★★ 为什么需要它（写在最前面，避免以后被当成“临时调试代码”删掉）
 *   「tooltip 不显示」这类问题的难点在于：**它不报错**。
 *   可能的原因分散在三层，而每一层在表面上都一样（光标在动、界面没反应）：
 *
 *     1) 库的回调根本没进来            → 十字线仍在动（那是库内部行为），但我们的代码没跑
 *     2) 回调进来了但我们提前 return   → 例如把「留白」当成「离开图表」而清空了状态
 *     3) 状态更新了但 DOM 没渲染       → 条件写错 / 被 CSS 隐藏 / 元素不在树里
 *
 *   没有现场数据时，只能靠猜。这个模块把这三层的**事实**记录下来：
 *     · `events`  —— 每次十字光标事件的原始 param 摘要 + 决策结果（含来源与原因）
 *     · `state`   —— 组件当时的 chart/series 是否存在、history 长度、图例是否在 DOM 里
 *     · `errors`  —— 回调里捕获到的异常（★ 回调抛错会让“光标动、界面不动”，
 *                    而且如果异常被库吞掉，Console 里什么都看不到）
 *
 *   怎么开：任一即可（默认关，避免影响正常使用）
 *     · URL 加 `?klineDebug=1`
 *     · Console 执行 `localStorage.setItem('kline:debug','1')` 后刷新
 *     · Console 执行 `__KLINE_DEBUG__.on()`（当前会话立即生效）
 *
 *   怎么读：Console 执行 `__KLINE_DEBUG__.report()`（会直接打印结论与建议）。
 */

/** 环形缓冲上限：够看清“最近发生了什么”，又不会把内存吃掉 */
const MAX_EVENTS = 60
/** 上一次“为什么没更新”——report() 会重点展示它 */
const MAX_REASONS = 5

/**
 * 单个十字光标事件的记录。
 *
 * ⚠️ 刻意**不记录整个 param**（它含 DOM 事件对象与库内部引用，
 *   序列化会爆、还会把库的对象树挂在 window 上造成内存泄漏）。
 *   只留判断所需的事实。
 */
export interface KlineDebugEvent {
  /** 事件序号（递增，用来确认回调到底有没有在跑） */
  seq: number
  /** 记录时刻（毫秒） */
  at: number
  /** param.time 是否存在（以及值） */
  time: number | string | null
  /** param.point 是否存在 */
  hasPoint: boolean
  /** param.seriesData 里是否有我们这个 series 的条目 */
  hasSeriesData: boolean
  /** seriesData 里的键（证明库给了什么字段） */
  dataKeys: string | null
  /** param.logical（逻辑下标；用于判断是否落在数据范围内） */
  logical: number | null
  /** 决策结果：update / keep / clear / error */
  action: 'update' | 'keep' | 'clear' | 'error'
  /** 取值来源（update 时）：library = 库数据；local = 本地兜底 */
  source?: 'library' | 'local'
  /** 解析出的 OHLC（update 时） */
  bar?: { open: number; high: number; low: number; close: number }
  /** 为什么是这个结果（keep/error 时最有用） */
  reason?: string
  /** 异常信息（action = error 时） */
  error?: string
}

/** 组件在记录时提供的现场状态 */
export interface KlineDebugState {
  /** 行为版本号（见 klineHover.KLINE_HOVER_BUILD）—— 用来确认“跑的是哪一版” */
  build: string
  /** 组件实例序号（同页可能有多个 K 线组件） */
  instance: number
  /** 图表实例是否已创建 */
  hasChart: boolean
  /** 系列是否存在 */
  hasSeries: boolean
  /**
   * ★ 十字光标是否已订阅（`subscribeCrosshairMove` 真的调过了）。
   *
   * ★★ 为什么要单列它：把“图例没反应”拆成两个**完全不同**的原因 ——
   *     · `subscribed=false` → 接线断了（代码问题，我们要修的）
   *     · `subscribed=true` 但事件总数仍为 0 → 库没把事件送到回调
   *       （多半是坐标/尺寸对不上，或指针没真的落在图上）
   *   没有这个字段时，两种情形在报告里长得一模一样。
   */
  subscribed?: boolean
  /** 容器尺寸（px）。chart 建不起来时这两项通常是 0 */
  containerW?: number
  containerH?: number
  /**
   * ★ 容器中心点上“最上面”的那个元素是否在容器内部。
   *
   * `undefined` = 浏览器不支持 `elementFromPoint`（或取不到容器）；
   * `false` = **有东西挡在图表上面**（如引导遮罩 / 弹窗）——
   * 这种情况下图表看得见，但十字光标**永远不会触发**（指针被遮挡层接走了）。
   */
  hitTopInside?: boolean
  /** 已应用到图上的历史根数 */
  barsLength: number
  /** 是否已挂载（onMounted 之后） */
  mounted: boolean
  /** 当前 symbol|period */
  dataKey: string
  /** 页面 URL（便于确认是不是在看对的页面） */
  href: string
  // ---- 以下为“当前图例上实际显示的内容”（诊断时可直接与肉眼对照）----
  /** 图例上的时间文本 */
  legendTimeText?: string
  /** 图例上的涨跌幅文本（带正负号） */
  legendChangeText?: string
  /** 图例上的 OHLC（已解析出来的原始值） */
  legendBar?: { open: number; high: number; low: number; close: number } | null
  /** 图例元素是否在 DOM 里（由组件在每次状态变化后探测） */
  legendInDom?: boolean
}

interface DebugStore {
  enabled: boolean
  on: () => void
  off: () => void
  clear: () => void
  events: KlineDebugEvent[]
  state: KlineDebugState | null
  reasons: string[]
  /** 上一帧的组件状态（由组件每帧写入；只在开启时） */
  mark: (partial: Partial<KlineDebugState>) => void
  /** 记录一次十字光标事件 */
  record: (event: Omit<KlineDebugEvent, 'seq' | 'at'>) => void
  /** 记录一次回调异常 */
  fail: (error: unknown, where: string) => void
  /** 打印一份人话报告 */
  report: () => void
}

/** 存储键。用 localStorage 而不是 URL 参数为主：刷新后仍然有效，便于连续观察 */
const STORAGE_KEY = 'kline:debug'

/**
 * 用户是否在本次会话里**显式**开关过（`__KLINE_DEBUG__.on()/off()`）。
 *
 * ★★ 为什么需要它（本轮修正的第二个诊断缺陷）：
 *   旧实现只在**第一次** `attachKlineDebug()` 时读一次开关标志：
 *     if (!w.__KLINE_DEBUG__) { state.enabled = readFlag(); ... }
 *   后果有两个，方向相反但都是错：
 *     · 用户已把 localStorage 置 1，但组件是**第二个实例**（或刷新外的重挂），
 *       标志不会重读 → 调试已开却什么都不记；
 *     · 反过来，用户已经 `.off()` 了，但下一次挂载又不会重置 → 以为关了实际还在记。
 *   现在：只要用户没在本次会话里显式开/关过，每次组件登记都重读一次标志。
 */
let explicitOverride = false

const state: DebugStore = {
  enabled: false,
  events: [],
  state: null,
  reasons: [],
  on() {
    state.enabled = true
    explicitOverride = true
    // eslint-disable-next-line no-console
    console.info('[KLineDebug] 已开启。现在把鼠标放到 K 线图上，然后执行 __KLINE_DEBUG__.report()')
  },
  off() {
    state.enabled = false
    explicitOverride = true
  },
  clear() {
    state.events = []
    state.reasons = []
    // ★ 连“组件现场状态”一起清（本轮修正）：
    //   `state` 是**模块级单例**，组件卸载/重挂后旧数据会一直留着。
    //   只清 events 不清 state，会出现“报告说 chart=有，而当前页面根本没有图表”
    //   —— 与原来“永远说没有记录”是同一种错误的两个方向。
    state.state = null
  },
  /**
   * 登记组件现场状态。
   *
   * ★★ 为什么**不**再判 `enabled`（本轮修正的关键缺陷，彩排被它带偏了）：
   *   修复前的写法是 `if (!state.enabled) return` —— 而开关是**用户手动**开的：
   *     · 组件在 `onMounted` 里就登记过了（那时开关通常还是关的）→ 什么都没存；
   *     · 用户随后在 Console 执行 `__KLINE_DEBUG__.on()`；
   *     · 若此后**一条十字光标事件都没发生**（恰恰就是出问题的情形），
   *       就再也不会有人去登记 → `state.state` 永远为 null →
   *       `report()` 打印「组件状态: 没有记录（说明 KLineChart 没挂载…）」
   *   —— **报告本身把结论带到了错误方向**（彩排报告里就是这么写的，
   *      而实际上 `__KLINE_DEBUG__.instanceId` 分明是 1，说明组件挂载过）。
   *   现在无条件登记：调用方本来就已经把对象构造好了，存一个引用几乎零成本，
   *   换来的是“无论开关何时打开，report() 都能说出实情”。
   */
  mark(partial) {
    state.state = { ...(state.state ?? ({} as KlineDebugState)), ...partial }
  },
  record(event) {
    if (!state.enabled) return
    const seq = (state.events[state.events.length - 1]?.seq ?? 0) + 1
    state.events.push({ ...event, seq, at: Date.now() })
    if (state.events.length > MAX_EVENTS) state.events.splice(0, state.events.length - MAX_EVENTS)
    // keep / clear / error 是最容易“看起来什么都没发生”的三种，单独留一份原因
    if (event.action !== 'update') {
      state.reasons.push(`#${seq} ${event.action}: ${event.reason ?? event.error ?? '-'}`)
      if (state.reasons.length > MAX_REASONS) state.reasons.splice(0, state.reasons.length - MAX_REASONS)
    }
  },
  fail(error, where) {
    const message = error instanceof Error ? `${error.name}: ${error.message}` : String(error)
    // ★ 先打到 Console：回调抛错最怕被库吞掉，那样现场没有任何痕迹
    // eslint-disable-next-line no-console
    console.error(`[KLineDebug] 十字光标回调异常（${where}）`, error)
    state.record({
      time: null,
      hasPoint: false,
      hasSeriesData: false,
      dataKeys: null,
      logical: null,
      action: 'error',
      error: message,
      reason: `回调抛错：${where}`,
    })
  },
  report() {
    const s = state.state
    const lines: string[] = []
    lines.push('======== KLine 悬浮图例 · 现场报告 ========')
    lines.push(`调试开关: ${state.enabled ? '已开启' : '未开启（先执行 __KLINE_DEBUG__.on()）'}`)
    if (s) {
      lines.push(`行为版本: ${s.build}   （对照交付说明里的版本号；不同 = 跑的是旧包）`)
      lines.push(`页面     : ${s.href}`)
      lines.push(`组件实例 : #${s.instance}  dataKey=${s.dataKey}`)
      lines.push(`图表/系列: chart=${s.hasChart ? '有' : '无'}  series=${s.hasSeries ? '有' : '无'}  mounted=${s.mounted}`)
      lines.push(
        `十字光标 : ${s.subscribed === undefined ? '（未记录）' : s.subscribed ? '已订阅 ✓' : '⚠️ 未订阅'}` +
          `  容器尺寸=${s.containerW ?? '?'}×${s.containerH ?? '?'}`,
      )
      lines.push(
        `中心点命中: ${
          s.hitTopInside === undefined
            ? '（未记录）'
            : s.hitTopInside
              ? '图表自己在接事件 ✓'
              : '⚠️ 被其它元素遮挡'
        }`,
      )
      lines.push(`历史根数 : ${s.barsLength}`)
      lines.push(
        `图例状态 : 时间=${s.legendTimeText ?? '（空）'}  涨跌=${s.legendChangeText ?? '（空）'}  ` +
          `OHLC=${s.legendBar ? `O=${s.legendBar.open} H=${s.legendBar.high} L=${s.legendBar.low} C=${s.legendBar.close}` : '（无）'}`,
      )
    } else {
      lines.push(
        '组件状态 : 未登记（页面确实没有 K 线图，或 KLineChart 尚未挂载）',
      )
    }

    const domLegend =
      typeof document !== 'undefined' ? document.querySelector('[data-kline-legend]') : null
    lines.push(
      `图例 DOM : ${domLegend ? '存在 ✓' : '不存在'}` +
        `${s?.legendInDom === true ? '（组件探测：有）' : ''}` +
        `${s?.legendInDom === false ? '（组件探测：无）' : ''}`,
    )
    lines.push(`事件总数 : ${state.events.length}`)
    const last = state.events.slice(-6)
    if (last.length) {
      lines.push('最近事件 :')
      for (const e of last) {
        lines.push(
          `  #${e.seq} ${e.action.padEnd(6)} time=${String(e.time)} point=${e.hasPoint ? 'Y' : 'N'} ` +
            `seriesData=${e.hasSeriesData ? 'Y' : 'N'}${e.source ? ` source=${e.source}` : ''}` +
            `${e.bar ? ` O=${e.bar.open} H=${e.bar.high} L=${e.bar.low} C=${e.bar.close}` : ''}` +
            `${e.reason ? `  ← ${e.reason}` : ''}${e.error ? `  ← ${e.error}` : ''}`,
        )
      }
    }
    if (state.reasons.length) {
      lines.push('未更新原因:')
      for (const r of state.reasons) lines.push(`  ${r}`)
    }
    lines.push('--------- 结论 ---------')
    lines.push(verdict())
    const text = lines.join('\n')
    // eslint-disable-next-line no-console
    console.info(text)
    return text
  },
}

/** 根据记录给出**可执行的**结论（而不是让用户自己对照一堆字段） */
function verdict(): string {
  if (!state.enabled) return '未开启调试，先执行 __KLINE_DEBUG__.on() 再悬停。'
  if (!state.state) {
    return (
      '页面上没有 K 线组件（或它还没挂载）。\n' +
      '  注意：本通道已挂在 window.__KLINE_DEBUG__ 上 → **说明跑的就是带本模块的构建**，\n' +
      '  不需要再怀疑“是不是旧包”（旧包根本不会挂这个对象）。'
    )
  }
  if (state.state.hasChart === false) {
    return (
      '组件已挂载，但**图表实例没建起来**（chart=无）→ 容器取不到尺寸或 createChart 失败。\n' +
      '  请把本报告里的 containerW/containerH 发回（0×0 是典型症状）。'
    )
  }
  if (state.state.subscribed === false) {
    return (
      '图表建了，但**十字光标没订阅上**（subscribed=false）→\n' +
      '  这是真正的接线缺陷（图例永远不会有反应）。请把本报告发回。'
    )
  }
  if (state.state.hitTopInside === false) {
    return (
      '⚠️ 图表中心点上有**遮挡物**（hitTopInside=false）——\n' +
      '  指针事件被它接走了，所以十字光标从未触发、图例也不会出现。\n' +
      '  常见元凶：新手引导遮罩（fixed inset-0 z-[4000]）、未关闭的弹窗/抽屉。\n' +
      '  处理：关掉遮挡物后再悬停。（这不是 K 线图本身的问题）'
    )
  }
  if (!state.state.hasSeries) return '图表系列尚未创建 → 先确认图上有 K 线（无数据时不会有 tooltip）。'
  if (state.events.length === 0) {
    return (
      '⚠️ 一条事件都没收到。说明库的 subscribeCrosshairMove 没把事件送到我们的回调 ——\n' +
      '  这不是“数据不对”，而是“回调没跑”。请把这份报告发回，我据此定位接线问题。'
    )
  }
  const updates = state.events.filter((e) => e.action === 'update')
  if (updates.length === 0) {
    const lastErr = state.events.filter((e) => e.action === 'error').slice(-1)[0]
    if (lastErr) return `回调抛错（${lastErr.error}）→ 已修复：见源码里的 try/catch + fail() 记录。`
    const lastKeep = state.events.filter((e) => e.action === 'keep').slice(-1)[0]
    if (lastKeep) {
      return (
        '回调在跑，但**始终拿不到数据**（keep）→ 取值三条来源都失败：\n' +
        '  ① 库的 seriesData 没有该 series 的条目 ② 本地历史无该 time ③ 又等于未收线那根。\n' +
        '  请把“最近事件”里 seriesData=Y/N 与 time 的值发回。'
      )
    }
    return '回调在跑但一直是 clear（被当成“离开图表”）→ 检查 param.point 是否为空。'
  }
  const domLegend = typeof document !== 'undefined' ? document.querySelector('[data-kline-legend]') : null
  if (!domLegend) {
    return (
      '事件与数据都正常，但 DOM 里没有图例元素 → **渲染/样式问题**（不是数据问题）：\n' +
      '  检查祖先元素的 overflow/尺寸，以及是否有 CSS 把它隐藏。'
    )
  }
  return '一切正常（事件有、数据有、DOM 有）。若肉眼看不清，可能是位置/配色问题，请截图。'
}

/**
 * 把调试通道挂到 `window.__KLINE_DEBUG__`。
 *
 * ★ 组件在 onMounted 里调用它（**无论开关是否打开**）：
 *   这样“window 上有没有这个对象”本身就能回答
 *   「用户浏览器里跑的是不是带本模块的构建」—— 一个非常常见的困惑。
 */
export function attachKlineDebug(instanceId: number): void {
  if (typeof window === 'undefined') return
  const w = window as unknown as { __KLINE_DEBUG__?: DebugStore & { instanceId: number } }
  if (!w.__KLINE_DEBUG__) {
    try {
      state.enabled = readFlag()
    } catch {
      state.enabled = false
    }
    w.__KLINE_DEBUG__ = Object.assign(state, { instanceId })
  } else if (!explicitOverride) {
    // ★ 不是第一次挂载、且用户没显式开关过 → 重新读一次标志（见 explicitOverride 说明）
    try {
      state.enabled = readFlag()
    } catch {
      /* 忽略 */
    }
  }
  state.mark({
    instance: instanceId,
    build: '',
    href: typeof location !== 'undefined' ? location.href : '',
  } as Partial<KlineDebugState>)
}

/** 读取开关（URL 参数优先，其次 localStorage） */
function readFlag(): boolean {
  if (typeof window === 'undefined') return false
  try {
    const search = typeof location !== 'undefined' ? location.search : ''
    if (/[?&]klineDebug=1\b/.test(search)) return true
    return window.localStorage?.getItem(STORAGE_KEY) === '1'
  } catch {
    // 隐私模式 / 禁用存储：当作关闭
    return false
  }
}

/** 供组件读取当前开关（未开启时组件走“零开销”分支） */
export function klineDebugEnabled(): boolean {
  return state.enabled
}

/** 供组件写事件（内部会判开关，未开启时几乎无成本） */
export const klineDebug = state

/** 默认导出：便于在 Console 里 `__KLINE_DEBUG__` 直接用 */
export default state

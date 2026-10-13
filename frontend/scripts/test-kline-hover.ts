/**
 * 文件路径: frontend/scripts/test-kline-hover.ts
 * 用途: 【可执行测试，非产品代码】K 线悬浮 tooltip 的两段验证：
 *
 *   A 段 · 数据链路：用**真实** market store（真 Pinia）喂 tick，
 *        断言「历史数组在 tick 之间保持同一引用」——
 *        这正是「每 500ms 重绘整图」的判据（也是 tooltip 失效的根因）。
 *
 *   B 段 · 悬浮取值：用**真实** lightweight-charts（最小 DOM 桩）+ **真实**解析函数，
 *        模拟鼠标落在历史某根 / 最新那根 / 右侧留白 上，
 *        断言 tooltip 取到的 OHLC 与「那个时间点的数据」逐项一致。
 *
 * 由 scripts/run-test-kline-hover.mjs 用 esbuild 打包后执行。
 */

// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/** 由构建时 define 注入：项目根目录（见 run-test-kline-hover.mjs） */
declare const __KLINE_TEST_ROOT__: string

// ===========================================================================
// 一、最小 DOM 桩
// ===========================================================================
const noop = () => {}

function makeCtx() {
  const gradient = { addColorStop: noop }
  return new Proxy(
    {},
    {
      get(target, prop) {
        if (prop in target) return target[prop]
        const name = String(prop)
        if (name === 'measureText') return () => ({ width: 0 })
        if (name === 'createLinearGradient' || name === 'createPattern') return () => gradient
        if (name === 'getImageData' || name === 'createImageData')
          return () => ({ data: new Uint8ClampedArray(4) })
        return noop
      },
      set(target, prop, value) {
        target[prop] = value
        return true
      },
    },
  )
}

const listenerStore = new WeakMap()

function makeElement(tag) {
  const el = {
    tagName: String(tag).toUpperCase(),
    nodeType: 1,
    style: {},
    dataset: {},
    children: [],
    parentElement: null,
    clientWidth: 800,
    clientHeight: 400,
    offsetWidth: 800,
    offsetHeight: 400,
    classList: { add: noop, remove: noop, contains: () => false },
    setAttribute: noop,
    getAttribute: () => null,
    removeAttribute: noop,
    toggleAttribute: noop,
    hasAttribute: () => false,
    // ★ 注意：这几个必须真实实现 —— lightweight-charts 靠它们把 canvas 挂进来。
    //   （第一版漏了 appendChild / insertBefore，表现是「图表没初始化」+
    //    “不是函数”报错，很容易误以为是库或产品代码的问题）
    appendChild(child: any) {
      this.children.push(child)
      child.parentElement = this
      return child
    },
    insertBefore(child: any) {
      this.children.push(child)
      child.parentElement = this
      return child
    },
    removeChild(child: any) {
      const i = this.children.indexOf(child)
      if (i >= 0) this.children.splice(i, 1)
      return child
    },
    append: noop,
    insertAdjacentElement: noop,
    contains: () => false,
    closest: () => null,
    matches: () => false,
    querySelector: () => null,
    querySelectorAll: () => [],
    remove: noop,
    focus: noop,
    getBoundingClientRect: () => ({
      x: 0, y: 0, top: 0, left: 0, right: 800, bottom: 400, width: 800, height: 400,
    }),
    getClientRects: () => [
      { x: 0, y: 0, top: 0, left: 0, right: 800, bottom: 400, width: 800, height: 400 },
    ],
    addEventListener(type, fn) {
      const list = listenerStore.get(this) ?? {}
      ;(list[type] = list[type] ?? []).push(fn)
      listenerStore.set(this, list)
    },
    removeEventListener(type, fn) {
      const list = listenerStore.get(this) ?? {}
      if (list[type]) list[type] = list[type].filter((f) => f !== fn)
      listenerStore.set(this, list)
    },
    dispatch(type, event) {
      const list = (listenerStore.get(this) ?? {})[type] ?? []
      for (const fn of list) {
        try {
          fn(event)
        } catch (err) {
          console.log(`   ⚠️ 监听器抛错（${type}）: ${(err as Error)?.message}`)
        }
      }
      return list.length
    },
    getContext: () => makeCtx(),
    get ownerDocument() {
      return (globalThis as any).document
    },
  }
  if (String(tag).toLowerCase() === 'canvas') {
    ;(el as any).width = 800
    ;(el as any).height = 400
  }
  return el
}

const documentStub: any = {
  defaultView: globalThis,
  createElement: (tag: string) => makeElement(tag),
  createElementNS: (_ns: string, tag: string) => makeElement(tag),
  body: makeElement('body'),
  documentElement: makeElement('html'),
  addEventListener: noop,
  removeEventListener: noop,
}

;(globalThis as any).document = documentStub
;(globalThis as any).window = globalThis
;(globalThis as any).devicePixelRatio = 1
;(globalThis as any).ResizeObserver = class {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as any).requestAnimationFrame = (fn: (t: number) => void) =>
  setTimeout(() => fn(Date.now()), 0)
;(globalThis as any).cancelAnimationFrame = (id: number) => clearTimeout(id)
;(globalThis as any).matchMedia = () => ({
  matches: false, media: '', addEventListener: noop, removeEventListener: noop,
  addListener: noop, removeListener: noop,
})
;(globalThis as any).addEventListener = noop
;(globalThis as any).removeEventListener = noop
try {
  ;(globalThis as any).location = {
    href: 'http://localhost/', origin: 'http://localhost', protocol: 'http:',
    host: 'localhost', hostname: 'localhost', port: '', pathname: '/', search: '', hash: '',
  }
} catch {
  /* ignore */
}

// ===========================================================================
// 二、断言工具
// ===========================================================================
let CHECKS = 0
const FAILS: string[] = []

function check(label: string, cond: boolean, extra = ''): void {
  CHECKS += 1
  if (!cond) FAILS.push(`${label}${extra ? ' — ' + extra : ''}`)
  console.log(`  ${cond ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(78))
  console.log(title)
  console.log('='.repeat(78))
}

// ===========================================================================
// 三、A 段：数据链路（真实 store + 真 Pinia）
// ===========================================================================
async function partA(): Promise<void> {
  section('A 段 · 数据链路：历史数组在 tick 之间必须是**同一引用**')

  const { createPinia, setActivePinia } = await import('pinia')
  const { useMarketStore } = await import('../src/stores/market')

  setActivePinia(createPinia())
  const store = useMarketStore()

  const SYMBOL = 'MAT'
  const T0 = 1_791_547_200_000 // 毫秒

  // 模拟「频道模式 / 接口不可用」：historyEnabled=false → 走本地兜底路径
  store.setHistoryEnabled(false)
  store.activate(SYMBOL, 'timeline')

  // 20 个 tick（都在同一分钟内）
  for (let i = 0; i < 20; i += 1) {
    store.ingestTick({ [SYMBOL]: 8 + i * 0.01 }, T0 + i * 500)
  }

  const h1 = store.getHistoryBars(SYMBOL, 'timeline')
  for (let i = 0; i < 5; i += 1) {
    store.ingestTick({ [SYMBOL]: 8.3 + i * 0.01 }, T0 + 10_000 + i * 500)
  }
  const h2 = store.getHistoryBars(SYMBOL, 'timeline')

  console.log(`   第一次取历史：${h1.length} 根  引用 identity=${h1 === h2 ? '相同' : '**不同**'}`)
  console.log(`   第二次取历史：${h2.length} 根`)
  check(
    '★ 同一分钟内连续 tick，历史数组引用保持不变（否则每 500ms 重绘整图）',
    h1 === h2,
    h1 === h2 ? '' : '引用变了 → 图表会每 tick setData + fitContent',
  )

  // 历史里**不应**包含「正在走的那根未收线 K 线」——它由 liveBar 负责
  const lastClosed = store.getHistoryBars(SYMBOL, '1m')
  const live = store.getLiveBar(SYMBOL, '1m')
  console.log(`   历史最后一根 time=${lastClosed[lastClosed.length - 1]?.time}  未收线桶 time=${live?.time}`)
  check(
    '★ 未收线的那根**不混进历史**（否则与 liveBar 重复，且历史每 tick 都变）',
    !lastClosed.some((b: { time: number }) => b.time === live?.time),
    lastClosed.some((b: { time: number }) => b.time === live?.time)
      ? '历史里含未收线桶 → 与设计契约（bars=历史 / liveBar=未收线）不符'
      : '',
  )

  // 跨分钟后：历史应该自然地多出一根（这是「只在该收线时变」的正确表现）
  const h3 = store.getHistoryBars(SYMBOL, '1m')
  store.ingestTick({ [SYMBOL]: 9.0 }, T0 + 120_000)
  const h4 = store.getHistoryBars(SYMBOL, '1m')
  console.log(`   跨分钟前历史 ${h3.length} 根 → 跨分钟后 ${h4.length} 根`)
  check('跨分钟后历史新增一根（收线是唯一会变历史的时机）', h4.length === h3.length + 1)

  // ---- 聚合周期（ 5m）也要保持引用稳定（它曾经每次调用都新建数组）----
  store.activate(SYMBOL, '5m')
  store.ingestTick({ [SYMBOL]: 9.1 }, T0 + 120_500)
  const a1 = store.getHistoryBars(SYMBOL, '5m')
  store.ingestTick({ [SYMBOL]: 9.2 }, T0 + 121_000)
  const a2 = store.getHistoryBars(SYMBOL, '5m')
  console.log(`   5m 聚合：${a1.length} 根，引用 identity=${a1 === a2 ? '相同' : '**不同**'}`)
  check('聚合周期（5m）历史引用也保持稳定（聚合结果已缓存）', a1 === a2)
  check('聚合结果非空（跨分钟后能聚合出 1 根）', a1.length > 0, `${a1.length} 根`)

  // ---- 修复后图表依然有东西画：未收线那根由 liveBar 提供，不能因此变空白 ----
  const live2 = store.getLiveBar(SYMBOL, '1m')
  check(
    '未收线的那根仍然由 liveBar 提供（历史里不含它，但图表不会变空）',
    live2 !== null && typeof live2.close === 'number',
    JSON.stringify(live2),
  )
}

// ===========================================================================
// 四、B 段：悬浮取值（真实库 + 真实解析函数）
// ===========================================================================
async function partB(): Promise<void> {
  section('B 段 · 悬浮取值：历史某根的 OHLC 必须与数据一致')

  const { createChart, CrosshairMode } = await import('lightweight-charts')
  const { resolveCrosshairBar, shouldClearHover } = await import('../src/utils/klineHover')

  // 诊断 + 防御：A 段跑过 pinia/vue 之后，globalThis.document 可能被替换或污染，
  // 这里显式确认并在必要时修复（测试桩的问题，不是产品问题）
  console.log(`   document.body.appendChild 类型=${typeof documentStub.body?.appendChild}`)
  const body = documentStub.body ?? makeElement('body')
  if (typeof body.appendChild !== 'function') {
    body.appendChild = makeElement('body').appendChild
  }
  const container = makeElement('div')
  body.appendChild(container)

  const chart = createChart(container as unknown as HTMLElement, {
    width: 800,
    height: 400,
    autoSize: false,
    crosshair: { mode: CrosshairMode.Normal },
    timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 4 },
  })
  const series = chart.addCandlestickSeries({})

  // 300 根 1 分钟 K 线（time 是**秒**，与后端 to_lightweight_bars 一致）
  const BASE = Math.floor(Date.UTC(2026, 9, 9, 12, 0, 0) / 1000)
  const BARS = []
  for (let i = 0; i < 300; i += 1) {
    const t = BASE + i * 60
    const open = 8 + Math.sin(i / 7) * 0.4
    BARS.push({
      time: t,
      open: Number(open.toFixed(6)),
      high: Number((open + 0.05).toFixed(6)),
      low: Number((open - 0.05).toFixed(6)),
      close: Number((open + 0.02).toFixed(6)),
    })
  }
  series.setData(BARS)
  const byTime = new Map(BARS.map((b, i) => [b.time, { bar: b, index: i }]))

  // 收集真实 param，并用**真实解析函数 + 真实清除判据**模拟组件的处理：
  //
  // ★ 这里必须照搬 KLineChart.handleCrosshairMove 的决策，否则测的不是产品行为：
  //     · shouldClearHover(param) → 清除（指针真正离开图表）
  //     · resolveCrosshairBar 返回 null → **不动**（保留上一次内容）
  //   第一版测试把 null 当成「清除」，于是把“留着不动”误报成 bug（已修）。
  let tooltip: ReturnType<typeof resolveCrosshairBar> = null
  let lastParam: any = null
  let clearCount = 0
  chart.subscribeCrosshairMove((param) => {
    lastParam = param
    if (shouldClearHover({ point: param.point } as any)) {
      tooltip = null
      clearCount += 1
      return
    }
    const resolved = resolveCrosshairBar({
      time: param.time,
      point: param.point,
      seriesData: param.seriesData,
      series,
      bars: BARS,
    } as any)
    if (resolved) tooltip = resolved
  })

  await new Promise((r) => setTimeout(r, 60))

  const canvases: any[] = []
  const walk = (el: any) => {
    for (const child of el.children ?? []) {
      if (child.tagName === 'CANVAS') canvases.push(child)
      walk(child)
    }
  }
  walk(container)
  check('图表初始化（容器内生成 canvas）', canvases.length > 0, `${canvases.length} 个`)

  function hover(x: number, y: number): any {
    for (const c of canvases) {
      const rect = c.getBoundingClientRect()
      const mk = (type: string) => ({
        type,
        clientX: x + rect.left,
        clientY: y + rect.top,
        pageX: x + rect.left,
        pageY: y + rect.top,
        screenX: x + rect.left,
        screenY: y + rect.top,
        offsetX: x,
        offsetY: y,
        timeStamp: Date.now(),
        target: c,
        view: globalThis,
        buttons: 0,
        button: -1,
        ctrlKey: false, altKey: false, shiftKey: false, metaKey: false,
        preventDefault: noop,
        stopPropagation: noop,
      })
      c.dispatch('mouseenter', mk('mouseenter'))
      c.dispatch('mousemove', mk('mousemove'))
    }
    return { resolved: tooltip, param: lastParam, clearCount }
  }

  // ---- 1. 历史区域（中间）----
  const mid = hover(400, 200)
  const midTime = lastParam?.time as number | undefined
  console.log(`   [x=400] param.time=${midTime}  tooltip=${mid.resolved ? '有数据' : '无数据'}`)
  check('历史区域：能从 param 解析出 tooltip 数据', Boolean(mid.resolved))
  if (mid.resolved) {
    const expect = byTime.get(midTime as number)?.bar
    check(
      '★ 历史区域：tooltip 的 OHLC 与「该时间的 K 线数据」逐项一致',
      Boolean(expect) &&
        mid.resolved.bar.open === expect.open &&
        mid.resolved.bar.high === expect.high &&
        mid.resolved.bar.low === expect.low &&
        mid.resolved.bar.close === expect.close,
      expect
        ? `数据 ${expect.open}/${expect.high}/${expect.low}/${expect.close} vs tooltip ${mid.resolved.bar.open}/${mid.resolved.bar.high}/${mid.resolved.bar.low}/${mid.resolved.bar.close}`
        : '拿不到期望数据',
    )
    check(
      '★ 历史区域：时间文本非空（精确到秒/分）',
      mid.resolved.timeText !== '' && mid.resolved.timeText !== '—',
      mid.resolved.timeText,
    )
    // 涨跌幅：相对前一根收盘
    const idx = byTime.get(midTime as number)?.index ?? 0
    if (idx > 0) {
      const prevClose = BARS[idx - 1].close
      const expected = (mid.resolved.bar.close - prevClose) / prevClose
      check(
        '历史区域：涨跌幅 = (本根收盘 − 前一根收盘) ÷ 前一根收盘',
        mid.resolved.changePct !== null && Math.abs(mid.resolved.changePct - expected) < 1e-12,
        `tooltip ${mid.resolved.changePct} vs 期望 ${expected}`,
      )
    }
  }

  // ---- 2. 更早的历史（最左）----
  const left = hover(60, 200)
  const leftTime = lastParam?.time as number | undefined
  const leftExpect = byTime.get(leftTime as number)?.bar
  console.log(`   [x=60] param.time=${leftTime}  tooltip=${left.resolved ? '有数据' : '无数据'}`)
  check(
    '★ 较早的历史 K 线同样能取到正确数据（不是只有最新那根才行）',
    Boolean(left.resolved && leftExpect && left.resolved.bar.close === leftExpect.close),
    leftExpect ? `数据 close=${leftExpect.close} vs tooltip close=${left.resolved?.bar.close}` : '无',
  )

  // ---- 3. 最新那根（最后一个真实数据点）----
  const lastBarX = chart.timeScale().timeToCoordinate(BARS[BARS.length - 1].time as any) as number | null
  if (lastBarX !== null) {
    const lastHover = hover(Math.round(lastBarX), 200)
    const lt = lastParam?.time as number | undefined
    const le = byTime.get(lt as number)?.bar
    console.log(`   [x=${Math.round(lastBarX)} 最新那根] param.time=${lt}  close=${lastHover.resolved?.bar.close}`)
    check(
      '最新那根：tooltip 数据正确',
      Boolean(lastHover.resolved && le && lastHover.resolved.bar.close === le.close),
      le ? `数据 ${le.close} vs tooltip ${lastHover.resolved?.bar.close}` : '无',
    )
  }

  // ---- 4. 右侧留白（rightOffset）——库会给出 time=undefined ----
  const before = hover(799, 200)
  const belowLast = before.resolved
  console.log(
    `   [x=799 右侧留白] param.time=${before.param?.time}  point=${Boolean(before.param?.point)}  ` +
      `tooltip=${belowLast ? '仍显示（未清除）' : '已清除'}`,
  )
  check(
    '右侧留白：**不清除** tooltip（避免「往右一挪就没了」的闪烁）',
    Boolean(belowLast),
    belowLast ? '' : '被清除了 —— 这是真实缺陷',
  )
  check('已确认：右侧留白处 param.time 为 undefined（库行为，非我方 bug）', before.param?.time === undefined)

  // ---- 5. 真正离开图表（point 缺失）→ 必须清除 ----
  ;(globalThis as any).lastClearCountBefore = before.clearCount
  const leaveEvent = { point: undefined }
  check(
    '指针真正离开图表（point 缺失）时才清除',
    shouldClearHover(leaveEvent as any),
  )
  check(
    '仅 time 缺失、point 存在时**不清除**（这是本轮修复的核心判据）',
    shouldClearHover({ point: { x: 1, y: 1 } } as any) === false,
  )

  chart.remove()
}

// ===========================================================================
// 五、C 段：**渲染测试** —— 图例真的会输出 DOM 吗
// ===========================================================================
async function partC(): Promise<void> {
  section('C 段 · 渲染：悬浮图例真的输出 DOM（真实 SFC + 真实 SSR 渲染）')

  const { createSSRApp, h } = await import('vue')
  const { renderToString } = await import('@vue/server-renderer')
  const Legend = (await import('../src/components/KLine/KLineHoverLegend.vue')).default as never

  /** 用真实组件渲染一次，返回 HTML */
  const render = (props: Record<string, unknown>): Promise<string> =>
    renderToString(createSSRApp({ render: () => h(Legend as never, props) }))

  // ---- 1. 有数据 → 必须输出完整的一根 K 线 ----
  const html = await render({
    bar: { open: 8.1, high: 8.25, low: 8.05, close: 8.2 },
    timeText: '2026-10-10 09:30:00',
    changePct: 0.012345,
    direction: 1,
  })
  console.log(`   渲染出的 HTML（${html.length} 字符）：`)
  console.log('   ' + html.replace(/></g, '>\n   <').slice(0, 900))

  check('渲染结果里有诊断锚点 data-kline-legend', html.includes('data-kline-legend'))
  check('保留 pointer-events-none（保留，否则会卡住十字光标）', html.includes('pointer-events-none'))
  for (const label of ['开', '高', '低', '收']) {
    check(`渲染结果包含字段「${label}」`, html.includes(label))
  }
  check(
    '★ 四个价格数字都在 HTML 里（开 8.10 / 高 8.25 / 低 8.05 / 收 8.20）',
    html.includes('8.10') && html.includes('8.25') && html.includes('8.05') && html.includes('8.20'),
    html,
  )
  check('时间文本在 HTML 里', html.includes('2026-10-10 09:30:00'))
  check(
    '涨跌幅已格式化为带正负号的百分比（+1.23%）',
    html.includes('+1.23%'),
    html,
  )

  // ---- 2. bar = null → 什么都不输出（不能留下一个空框）----
  const empty = await render({ bar: null, timeText: '', changePct: null, direction: 0 })
  check('bar 为 null 时**不输出**图例（不留空框）', !empty.includes('data-kline-legend'), empty)
  check('bar 为 null 时 HTML 里也没有「开/高/低/收」', !/开|高|低|收/.test(empty), empty)

  // ---- 3. 涨跌幅为 null（第一根）→ 显示「—」而不是编个 0 ----
  const first = await render({
    bar: { open: 8, high: 8, low: 8, close: 8 },
    timeText: '2026-10-10 09:00:00',
    changePct: null,
    direction: 0,
  })
  check('无前一根时涨跌幅显示「—」（不编数字）', first.includes('—'), first)
}

// ===========================================================================
// 六、D 段：三态决策（清 / 不动 / 更新）+ 取值兜底
// ===========================================================================
async function partD(): Promise<void> {
  section('D 段 · 决策：decideHover 的三态与取值兜底（组件唯一依赖的入口）')

  const { decideHover, resolveCrosshairBar } = await import('../src/utils/klineHover')

  const BARS = [
    { time: 100, open: 8, high: 8.1, low: 7.9, close: 8.05 },
    { time: 160, open: 8.05, high: 8.2, low: 8, close: 8.15 },
    { time: 220, open: 8.15, high: 8.3, low: 8.1, close: 8.25 },
  ]
  const series = { id: 'series-1' }
  const mapOf = (data: Record<string, unknown>) => ({
    get: (s: unknown) => (s === series ? data[s.id as string] : undefined),
  })
  const liveBar = { time: 280, open: 8.25, high: 8.4, low: 8.2, close: 8.35 }

  // ---- 1. 更新：库给了数据 ----
  const d1 = decideHover({
    time: 160,
    point: { x: 1, y: 1 },
    seriesData: mapOf({ 'series-1': { open: 8.05, high: 8.2, low: 8, close: 8.15 } }),
    series,
    bars: BARS,
  } as never)
  check('有 seriesData → action=update', d1.action === 'update', JSON.stringify(d1))
  if (d1.action === 'update') {
    check('取值来源为 library', d1.resolution.source === 'library')
    check(
      'OHLC 与库数据一致',
      d1.resolution.bar.open === 8.05 && d1.resolution.bar.close === 8.15,
      JSON.stringify(d1.resolution.bar),
    )
    check('涨跌幅 = (8.15 − 8.05) / 8.05', Math.abs((d1.resolution.changePct ?? 0) - (8.15 - 8.05) / 8.05) < 1e-12)
  }

  // ---- 2. ★ 兜底：库取不到（seriesData 为空 / 键不匹配）→ 从本地历史取 ----
  const d2 = decideHover({
    time: 160,
    point: { x: 1, y: 1 },
    seriesData: mapOf({}),
    series,
    bars: BARS,
  } as never)
  check('★ seriesData 取不到 → 仍能 update（退到本地历史）', d2.action === 'update', JSON.stringify(d2))
  if (d2.action === 'update') {
    check('兜底来源标记为 local', d2.resolution.source === 'local')
    check('兜底 OHLC 与本地历史一致', d2.resolution.bar.close === 8.15, JSON.stringify(d2.resolution.bar))
  }

  // ---- 3. ★ 兜底：未收线那根（不在已收线历史里）→ 从 liveBar 取 ----
  const d3 = decideHover({
    time: 280,
    point: { x: 1, y: 1 },
    seriesData: mapOf({}),
    series,
    bars: BARS,
    liveBar,
  } as never)
  check('★ 未收线那根也能 update（退到 liveBar）', d3.action === 'update', JSON.stringify(d3))
  if (d3.action === 'update') {
    check('未收线根的 OHLC 与 liveBar 一致', d3.resolution.bar.close === 8.35, JSON.stringify(d3.resolution.bar))
  }

  // ---- 4. 不动：三条来源都没数据（不能清空，否则会闪）----
  const d4 = decideHover({
    time: 9999,
    point: { x: 1, y: 1 },
    seriesData: mapOf({}),
    series,
    bars: BARS,
  } as never)
  check('三条来源都无数据 → action=keep（保持不动，不清空）', d4.action === 'keep', JSON.stringify(d4))

  // ---- 5. 清除：指针真的离开图表 ----
  const d5 = decideHover({ time: undefined, point: undefined, seriesData: mapOf({}), series, bars: BARS } as never)
  check('point 缺失（真离开）→ action=clear', d5.action === 'clear', JSON.stringify(d5))

  // ---- 6. ★ 右侧留白：point 有值、time 缺失 → **keep**，绝不能 clear ----
  const d6 = decideHover({ time: undefined, point: { x: 1, y: 1 }, seriesData: mapOf({}), series, bars: BARS } as never)
  check('★ 右侧留白（point 有值 / time 缺失）→ keep（不是 clear）', d6.action === 'keep', JSON.stringify(d6))

  // ---- 7. seriesData 整个缺失（旧库 / 极端情况）也不能崩 ----
  const d7 = decideHover({ time: 220, point: { x: 1, y: 1 }, seriesData: null, series, bars: BARS } as never)
  check('seriesData 为 null 时不抛异常且能兜底', d7.action === 'update', JSON.stringify(d7))

  // ---- 8. 脏数据不崩：bar 字段不是数字 ----
  const d8 = resolveCrosshairBar({
    time: 220,
    point: { x: 1, y: 1 },
    seriesData: mapOf({ 'series-1': { open: 'x', high: null, low: undefined, close: NaN } }),
    series,
    bars: BARS,
  } as never)
  check(
    '库返回脏数据时回退到本地历史（而不是把 NaN 显示出来）',
    d8 !== null && d8.source === 'local' && Number.isFinite(d8.bar.close),
    JSON.stringify(d8),
  )
}

// ===========================================================================
// 七、E 段：接线检查（“组件真的挂上了吗”）
// ===========================================================================
async function partE(): Promise<void> {
  section('E 段 · 接线：组件真的调了这套逻辑、真的渲染了图例吗')

  const { readFileSync } = await import('node:fs')
  const { join } = await import('node:path')
  // ★ 项目根由构建时定入（见 run-test-kline-hover.mjs 的 define）：
  //   测试入口会被打包到临时目录，用 import.meta.url 反推会指向 temp。
  const srcRoot = join(__KLINE_TEST_ROOT__, 'src')
  const chartSrc = readFileSync(join(srcRoot, 'components/KLine/KLineChart.vue'), 'utf8')
  const legendSrc = readFileSync(join(srcRoot, 'components/KLine/KLineHoverLegend.vue'), 'utf8')

  // ---- 1. 引用与渲染 ----
  check('KLineChart 引了 KLineHoverLegend', /import\s+KLineHoverLegend\s+from\s+'@\/components\/KLine\/KLineHoverLegend\.vue'/.test(chartSrc))
  check('模板里真的用了 <KLineHoverLegend', chartSrc.includes('<KLineHoverLegend'))
  for (const [prop, expr] of [
    ['bar', ':bar="hoveredBar"'],
    ['time-text', ':time-text="hoveredTime"'],
    ['change-pct', ':change-pct="hoveredChange"'],
    ['direction', ':direction="hoveredDirection"'],
  ] as const) {
    check(`图例接了 ${prop} 这个 prop（${expr}）`, chartSrc.includes(expr))
  }
  check(
    '图例在图表容器**之后**（同层 absolute，后出现的在上层）',
    chartSrc.indexOf('ref="containerRef"') < chartSrc.indexOf('<KLineHoverLegend'),
  )

  // ---- 2. 回调真的走这套逻辑 ----
  check('回调调了纯函数 decideHover', chartSrc.includes('decideHover('))
  check('回调不再自己判 if（已无旧的 shouldClearHover 直接调用）', !chartSrc.includes('shouldClearHover({'))
  check('回调包了 try/catch（异常不能静默）', /try\s*\{[\s\S]*klineDebug\.fail\(error/.test(chartSrc))
  check('三个 action 都处理了（clear/keep/update）', chartSrc.includes("decision.action === 'clear'") && chartSrc.includes("decision.action === 'keep'"))
  for (const ref of ['hoveredBar.value', 'hoveredTime.value', 'hoveredChange.value', 'hoveredDirection.value']) {
    check(`回调写入了 ${ref}`, chartSrc.includes(ref))
  }

  // ---- 3. 诊断通道真的挂上 ----
  check('onMounted 里挂了诊断通道', chartSrc.includes('attachKlineDebug('))
  check('每次更新后记录图例状态', chartSrc.includes('markDebugState()'))

  // ---- 4. 图例自身的两个“不能改坏”的细节 ----
  check('图例根节点带 data-kline-legend 锚点', legendSrc.includes('data-kline-legend'))
  check('图例带 pointer-events-none（否则会卡住十字光标）', legendSrc.includes('pointer-events-none'))

  // ★★ 2026-10-13 修正：这条断言原来把**旧设计**当成了正确性。
  //
  //   原文是：legendSrc.includes('bg-bg-secondary') && !legendSrc.includes('bg-bg-secondary/95')
  //   它只验证了「底色不透明」（防半透明糊成一团），却把**具体令牌**写死了 ——
  //   而那个令牌是错的：图例浮在**画布**上，不是浮在页面上，
  //   bg-secondary 与画布只差 1.09:1/1.06:1（“功能正常但看不清”的真因）。
  //   于是这条断言反而**锁住了 bug**：改成正确令牌时它会变红。
  //   （同类教训：docs/09 坑 11 —— 断言锁住了错的实现，看起来还像保护。）
  //
  //   现在只断言**从需求推出的不变量**：
  //     · 用绝对不透明色（不得出现 /95、/80 这类透明度后缀，也不得用 rgba 背景）
  //     · 必须走 legend 专用槽位（它才是与画布对照设计过的）
  //     · 具体的对比度阈值由 test-kline-legend 的 F 段用**实测比值**验证。
  check(
    '图例底色必须是**绝对不透明**（不得出现 /95 这类透明度后缀）',
    !/bg-(?:legend-bg|bg-secondary|bg-tertiary)\/(?:\d{1,3})\b/.test(legendSrc) &&
      !/(?:^|\s)bg-\w+\/\d{1,3}/.test(legendSrc),
  )
  check(
    '图例用 legend 专用底色槽位（bg-legend-bg：按“浮在画布上”设计，非页面面板色）',
    legendSrc.includes('bg-legend-bg'),
  )
  check(
    '图例边框用 legend 专用槽位（border-legend-border，≥3:1 才能看出盒子边界）',
    legendSrc.includes('border-legend-border'),
  )
}

// ===========================================================================
// 八、入口
// ===========================================================================
async function main(): Promise<void> {
  console.log('K 线悬浮 tooltip 测试（真实库 + 真实 store + 真实组件 SSR 渲染）')
  await partA()
  await partB()
  await partC()
  await partD()
  await partE()

  console.log()
  console.log('='.repeat(78))
  if (FAILS.length > 0) {
    console.log(`❌ 失败 ${FAILS.length} 项（共 ${CHECKS} 项检查）：`)
    for (const f of FAILS) console.log('   -', f)
    process.exit(1)
  }
  console.log(`✅ 全部通过（共 ${CHECKS} 项检查）`)
}

main().catch((err) => {
  console.error('测试异常：', err)
  process.exit(1)
})

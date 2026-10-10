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
// 五、入口
// ===========================================================================
async function main(): Promise<void> {
  console.log('K 线悬浮 tooltip 测试（真实库 + 真实 store + 真实解析函数）')
  await partA()
  await partB()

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

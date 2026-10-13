// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-kline-legend.ts
 * 用途: 【组件级回归测试】K 线悬浮图例 —— 挂载**真实 KLineChart.vue** 并派发**真实 mousemove**。
 *
 * ★★ 为什么必须做“挂载真实组件”这一层（P1-1 的教训）
 *   已有测试（test-kline-hover.ts）已经覆盖了三件事，而且全绿：
 *     B 段：用真实 lightweight-charts + 真实 mousemove → 断言**库会派发十字光标事件**；
 *     C 段：用真实 SFC + SSR → 断言**图例组件会输出 DOM**（含 开/高/低/收）；
 *     D 段：用真实 decideHover → 断言三态决策正确。
 *   但彩排实测仍然「图例完全不出现」。
 *   也就是说：**三段全绿，但组件没有把它们接起来。**
 *   缺的正是“组件自身”这一层 —— 本文件就是补这一层：
 *     真实组件 + 真实库 + 真实 DOM + 真实事件，只把**网络替身**换成假的。
 *
 * ★ 分段
 *   A 接线：组件挂载后 —— 图表真的建了、十字光标真的订阅了（接不上就永远没有图例）
 *   B ★ 端到端：派发真实 mousemove → `[data-kline-legend]` 真的出现在 DOM 里，且数字对
 *   C 边界：移到右侧留白 → 图例**不消失**（A142/A143 修过的那条）；移出图表 → 消失
 *   D 诊断通道：即使调试开关是**挂载后**才打开的，report 也必须能说出“挂载/建图/订阅”的实情
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import KLineChart from '../src/components/KLine/KLineChart.vue'
import { KLINE_HOVER_BUILD } from '../src/utils/klineHover'
import { klineDebug } from '../src/utils/klineDebug'
import { setRect, triggerResizeObservers, resetResizeObservers, enableAutoLayout } from './dom-shim.mjs'
import { setRoute, resetRoutes } from './test-stub-request-routed'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

declare const __PROJECT_ROOT__: string

const CHECKS: Array<{ ok: boolean; label: string; extra?: string }> = []

function check(ok: boolean, label: string, extra = ''): void {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(90))
  console.log(title)
  console.log('='.repeat(90))
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

/** 与真实浏览器一致的一帧等待（组件的 rAF 里会 applyData） */
async function nextFrames(times = 3): Promise<void> {
  for (let i = 0; i < times; i += 1) {
    await new Promise((r) => setTimeout(r, 0))
    await sleep(1)
  }
}

// ===========================================================================
// 假后端
// ===========================================================================
const BASE = 1_700_000_000 // 以秒为单位（库要的是秒）

/** 300 根 1m K 线；时间必须与库的 timeScale 对齐 */
const BARS = Array.from({ length: 300 }, (_, i) => {
  const t = BASE + i * 60
  const open = 8 + Math.sin(i / 7) * 0.4
  return {
    t,
    time: t,
    open: Number(open.toFixed(6)),
    high: Number((open + 0.05).toFixed(6)),
    low: Number((open - 0.05).toFixed(6)),
    close: Number((open + 0.02).toFixed(6)),
    volume: 0,
  }
})

function installRoutes(): void {
  resetRoutes()
  // 品种表（真实形状；含分数改造后的 current_average）
  setRoute('GET', '/symbols', () => ({
    symbols: [
      {
        code: 'MAT',
        name: '数学',
        type: 'subject',
        initial: 8.1,
        sigma: 0.0005,
        current_average: 81,
        current_total: null,
      },
    ],
    total: 1,
    type: null,
  }))
  // K 线历史：组件经 marketStore.ensureKLine → api/market.fetchKline 拿它
  // ⚠️ 路径是 /market/klines（复数）—— 写错时假 HTTP 层会直接报出来，
  //    不会静默变成“空历史”（那样图上没数据，图例当然也不会出现，会误判成 P1-1 复现）
  setRoute('GET', '/market/klines', () => ({
    symbol: 'MAT',
    period: '1m',
    // ★ 字段名必须是 KlineBar 的 {time, open, high, low, close}（**秒**级 UTC）。
    //   写成 {t,o,h,l,c} 的话库会拿到 time=undefined →
    //   在 setData 里抛 “Cannot read properties of undefined (reading 'year')”。
    bars: BARS.map((b) => ({
      time: b.time,
      open: b.open,
      high: b.high,
      low: b.low,
      close: b.close,
    })),
    total: BARS.length,
    base_period: '1m',
  }))
}

// ===========================================================================
// 挂载
// ===========================================================================
async function mountChart() {
  installRoutes()
  resetElementStub()
  resetResizeObservers()
  enableAutoLayout()

  const container = document.createElement('div')
  document.body.appendChild(container)
  // ★ 不要给外层容器单独 setRect：
  //   库把 clientX/clientY 映射成图表坐标时用的是 **canvas 自己的** getBoundingClientRect。
  //   若外层给它 900×420、而 canvas 回退到 autoLayout 的默认矩形（375×200），
  //   两者对不上 → 坐标落在图外 → **库不会发任何十字光标事件**。
  //   第一版就是踩了这个坑（表现为“事件总数 0”，很容易误判成产品 bug）。
  //   现在全部统一用 autoLayout.defaultRect（375×200 at left=0, top=100）。

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(KLineChart, { symbol: 'MAT', initialPeriod: '1m' })
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)

  // 让 rAF → applyData → setData 跑完
  await nextFrames(4)
  await sleep(30)
  await nextFrames(2)

  return {
    container,
    app,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 收集容器里的 canvas（库会把 canvas 插进容器） */
function canvasesOf(container: any): any[] {
  const out: any[] = []
  const visit = (node: any) => {
    for (const child of node.childNodes ?? []) {
      if (String(child.tagName) === 'CANVAS') out.push(child)
      visit(child)
    }
  }
  visit(container)
  return out
}

/** 派发一次鼠标移动（带 clientX/clientY，库靠坐标反推 param.time） */
function hover(canvases: any[], x: number, y: number, type = 'mousemove'): void {
  for (const c of canvases) {
    const rect = c.getBoundingClientRect?.() ?? { left: 0, top: 0 }
    const evt = {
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
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
      metaKey: false,
      preventDefault: () => {},
      stopPropagation: () => {},
    }
    c.dispatchEvent({ ...evt, type: 'mouseenter' })
    c.dispatchEvent(evt)
  }
}

function legendOf(container: any): any {
  return container.querySelector('[data-kline-legend]')
}

/**
 * 悬浮到「画布宽度的某个比例位置」。
 *
 * ⚠️ 坐标必须与 canvas 的真实矩一致 —— 库的命中判定就是
 *   `local = clientXY − canvas.getBoundingClientRect()`，
 *   接着看这个点是否落在有效区内。
 */
function hoverAtRatio(canvases: any[], fx: number, fy = 0.5): void {
  const rect = canvases[0]?.getBoundingClientRect?.() ?? { width: 375, height: 200 }
  hover(canvases, Math.round(rect.width * fx), Math.round(rect.height * fy))
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 接线：组件挂载后，图表真的建了、十字光标真的订阅了吗')
  {
    // ★ 组件现场状态现在**无条件登记**（不再受调试开关影响），
    //   所以这里不需要先开开关就能读到 chart/series/根数 ——
    //   这正是 D 段要钉住的那个修复。
    const a = await mountChart()
    const canvases = canvasesOf(a.container)

    check(canvases.length > 0, 'A1 容器内生成了 canvas（图表真的建了）', `${canvases.length} 个`)
    check(
      typeof (a.container as any).textContent === 'string' &&
        a.container.textContent.includes('数学'),
      'A2 组件头部渲染出了品种名（说明组件确实挂载成功）',
    )

    // ★ 关键：图例元素此时**不应**存在（还没悬停过）
    check(
      legendOf(a.container) === null,
      'A3 未悬停时图例不在 DOM（= hoveredBar 为 null，符合预期）',
    )

    // ★★ 读出组件现场状态（这是彩排里读不到的那一屏）
    const report = klineDebug.report()
    console.log('   ---- 组件现场状态 ----')
    console.log(
      report
        .split('\n')
        .filter((l) => /图表|系列|历史根数|组件实例|图例|事件总数|行为版本/.test(l))
        .map((l) => '   ' + l)
        .join('\n'),
    )
    console.log('   ----------------------')
    const hasChart = /chart=有/.test(report)
    const hasSeries = /series=有/.test(report)
    const barsLen = Number((report.match(/历史根数 : (\d+)/) ?? [])[1] ?? 0)
    check(hasChart, 'A4 chart 已创建（chart=有）', hasChart ? '' : report.split('\n')[4])
    check(hasSeries, 'A5 series 已创建（series=有）')
    check(barsLen > 0, 'A6 历史数据已交给 series（历史根数 > 0）', String(barsLen))
    klineDebug.off()

    a.unmount()
  }

  // =====================================================================
  section('B 段 · ★ 端到端：真实 mousemove → 图例真的出现在 DOM 里')
  {
    const b = await mountChart()
    const canvases = canvasesOf(b.container)

    // 在历史区域中间悬停（用画布宽度的 45% 处，保证落在数据区内）
    hoverAtRatio(canvases, 0.45)
    await nextFrames(3)

    const legend = legendOf(b.container)
    check(
      legend !== null,
      'B1 ★★ `[data-kline-legend]` 真的出现在 DOM 里（这就是彩排里始终为 null 的那个选择器）',
      legend ? String(legend.textContent).slice(0, 80) : '（不存在）',
    )

    if (legend) {
      const text = String(legend.textContent)
      check(text.includes('开'), 'B2 图例含「开」', text.slice(0, 60))
      check(text.includes('高'), 'B3 图例含「高」')
      check(text.includes('低'), 'B4 图例含「低」')
      check(text.includes('收'), 'B5 图例含「收」')
      // 数字必须是真的（不是「—」）
      check(
        /\d/.test(text),
        'B6 图例里的价格是真实数字（不是占位符）',
        text.replace(/\s+/g, ' ').slice(0, 70),
      )
      // 与派发时刻的数据一致（库按坐标反推时间，我们只断言“落在数据范围内且数值合理”）
      // ★ 用**锚定在标签上的**正则取值（而不是 text.match(/\d+\.\d+/g)）：
      //   后者会把涨跌幅里的数字（如 -0.35% 的 0.35）也当成价格，
      //   第一版就是这么误判的（B7 报 “0.35 不在 5~12” —— 0.35 是涨跌幅，不是价格）。
      const ohlc = text.match(/开\s*([\d.]+)\s*高\s*([\d.]+)\s*低\s*([\d.]+)\s*收\s*([\d.]+)/)
      check(ohlc !== null, 'B7 图例里能按「开 X 高 Y 低 Z 收 W」取出四个价格', text.slice(0, 60))
      if (ohlc) {
        const nums = ohlc.slice(1, 5).map(Number)
        check(
          nums.every((n) => n > 5 && n < 12),
          'B7b 四个价格都落在该品种的正常区间（5~12）',
          nums.join(' / '),
        )
        check(
          nums[1] >= Math.max(nums[0], nums[3]) && nums[2] <= Math.min(nums[0], nums[3]),
          'B7c 满足 OHLC 不变量：高 ≥ max(开,收) 且 低 ≤ min(开,收)',
          nums.join(' / '),
        )
      }
    }

    // 图例**必须是渲染出来的**（而不是只在状态里）
    check(
      String(document.body.textContent).includes('开') || legend !== null,
      'B8 页面文本里也能看到图例内容',
    )

    b.unmount()
  }

  // =====================================================================
  section('C 段 · 边界：右侧留白不清除、移出图表才清除（A142/A143 不回归）')
  {
    const c = await mountChart()
    const canvases = canvasesOf(c.container)

    hoverAtRatio(canvases, 0.45)
    await nextFrames(2)
    const first = legendOf(c.container)
    check(first !== null, 'C1 先在历史区悬停 → 图例出现')

    // 移到最右侧（库的 rightOffset 留白区：point 有值但 time 为 undefined）
    hoverAtRatio(canvases, 0.999)
    await nextFrames(2)
    const afterMargin = legendOf(c.container)
    check(
      afterMargin !== null,
      'C2 ★ 移到右侧留白后图例**仍在**（旧 bug：一挪就没，且不会自己回来）',
      afterMargin ? '仍在' : '消失了（回归）',
    )

    // 移出图表：派发一个 point 缺失的事件（库在指针离开时给 point undefined）
    for (const cv of canvases) {
      cv.dispatchEvent({ type: 'mouseleave', target: cv, preventDefault() {}, stopPropagation() {} })
    }
    // 库通常用 mousemove 在容器外触发清除；这里直接派发一次「无坐标」的事件
    for (const cv of canvases) {
      cv.dispatchEvent({
        type: 'mousemove',
        target: cv,
        buttons: 0,
        preventDefault() {},
        stopPropagation() {},
      })
    }
    await nextFrames(2)
    // ⚠️ 这一条不强制：库是否在 mouseleave 时发 point=undefined 依版本而定。
    //    我们只记录事实，不把它判成失败（避免把“库行为”误报成“产品 bug”）。
    const afterLeave = legendOf(c.container)
    console.log(
      `   [记录] 移出图表后图例：${afterLeave ? '仍在（库未发 point=undefined，属库行为）' : '已清除'}`,
    )
    check(true, 'C3 移出图表的行为已记录（不断言，依库版本）')

    c.unmount()
  }

  // =====================================================================
  section('D 段 · 诊断通道：挂载后才打开开关，也必须能说出实情')
  {
    // ★ 先清掉记录（包含“组件现场状态”）：
    //   `state` 是**模块级单例**，不清的话本段可能读到 A 段那次挂载的旧数据，
    //   断言就会“因为错误的原因变绿”（这是测试隔离问题，不是产品行为）。
    klineDebug.clear()

    const d = await mountChart()
    // ★★ 复刻彩排的操作顺序：**挂载之后**才 `__KLINE_DEBUG__.on()`
    klineDebug.on()
    const report = klineDebug.report()

    check(
      !report.includes('未挂载') && !report.includes('没有记录'),
      'D1 ★★ 报告不再误判「未挂载/没有记录」（彩排就是被这句话带偏的）',
      report.includes('未挂载') ? '仍在误报' : '已修正',
    )
    check(
      /图表\/系列: chart=有\s+series=有/.test(report),
      'D2 报告能说出“图表已建、系列已建”（＝调试开关开得晚也不影响登记）',
    )
    check(
      /十字光标 : 已订阅/.test(report),
      'D3 ★ 报告能回答“十字光标到底订上了没”（这是彩排最需要而当时拿不到的那一条）',
      (report.match(/十字光标 : .*/) ?? [''])[0],
    )
    check(
      /容器尺寸=\d+×\d+/.test(report),
      'D4 报告带容器尺寸（chart 建不起来时能直接看出是不是 0×0）',
      (report.match(/容器尺寸=\d+×\d+/) ?? [''])[0],
    )

    console.log('   ---- 报告原文 ----')
    console.log(
      report
        .split('\n')
        .map((l) => '   ' + l)
        .join('\n'),
    )
    console.log('   ------------------')

    klineDebug.clear()
    klineDebug.off()
    d.unmount()
  }

  // =====================================================================
  section('E 段 · ★ 遮挡探测：有遮罩盖在图上时，报告要能直接指出')
  {
    const e = await mountChart()
    klineDebug.on()
    const canvases = canvasesOf(e.container)

    // ---- 1. 无遮挡：中心点应该是图表自己在接事件 ----
    hoverAtRatio(canvases, 0.45)
    await nextFrames(2)
    const clean = klineDebug.report()
    check(
      /中心点命中: 图表自己在接事件/.test(clean),
      'E1 无遮挡时报告说「图表自己在接事件 ✓」',
      (clean.match(/中心点命中: .*/) ?? [''])[0],
    )

    // ---- 2. 加一层全屏遮罩（模拟新手引导遮罩 / 未关的弹窗）----
    //   ⚠️ 本测试的合成事件是**直接派发到 canvas** 的，不经浏览器命中测试，
    //      所以这里测的是「**诊断能不能看出遮挡物**」，
    //      而不是「遮罩真的能拦住事件」（后者需要真实浏览器）。
    const overlay = document.createElement('div')
    // 后追加 → 在文档顺序上更后 → 被 elementFromPoint 当成“最上面”那个
    const parent = e.container.parentNode ?? document.body
    parent.appendChild(overlay)

    // 触发一次重新登记（命中探测在 markDebugState 里做）
    hoverAtRatio(canvases, 0.45)
    await nextFrames(2)
    const covered = klineDebug.report()
    check(
      /中心点命中: ⚠️ 被其它元素遮挡/.test(covered),
      'E2 ★ 有遮罩时报告直接指出「被其它元素遮挡」',
      (covered.match(/中心点命中: .*/) ?? [''])[0],
    )
    check(
      /结论[\s\S]*遮挡物/.test(covered),
      'E3 ★ 结论里把“遮挡”当成第一嫌疑列出（而不是叫人去查接线）',
    )

    overlay.parentNode?.removeChild(overlay)
    klineDebug.off()
    klineDebug.clear()
    e.unmount()
  }

  // =====================================================================
  section('F 段 · ★ 可见性：颜色/字号/图层（彩排反馈“功能正常但看不清楚”）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    // ---- 1. 读三个**真实真源**（不在这里抄一份色值）----
    const cssRaw = readFileSync(join(root, 'src/assets/styles/global.css'), 'utf8')
    const css = cssRaw.replace(/\/\*[\s\S]*?\*\//g, '') // 剥掉注释（里面有大量示例色值）
    const twRaw = readFileSync(join(root, 'tailwind.config.js'), 'utf8')
    const consts = readFileSync(join(root, 'src/utils/constants.ts'), 'utf8')
    const legendSrcRaw = readFileSync(
      join(root, 'src/components/KLine/KLineHoverLegend.vue'),
      'utf8',
    )
    // 组件源码同样要剥注释：注释里必然写着旧实现（bg-bg-secondary / text-disabled）
    const legendSrc = legendSrcRaw
      .replace(/<!--[\s\S]*?-->/g, '')
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .split('\n')
      .map((l) => l.replace(/^\s*\/\/.*$/, ''))
      .join('\n')

    /** 从 global.css 的一个主题块里取变量表 */
    function themeVars(theme: 'dark' | 'light'): Record<string, string> {
      const m = css.match(new RegExp(`:root\\[data-theme='${theme}'\\]\\s*\\{([\\s\\S]*?)\\n\\}`))
      const body = m ? m[1] : ''
      const out: Record<string, string> = {}
      for (const hit of body.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) {
        out[hit[1]] = hit[2].trim()
      }
      return out
    }

    /** 从 CHART_COLORS 里取画布底色（**这才是图例真正的参照物**） */
    function canvasBg(theme: 'dark' | 'light'): string {
      const block = consts.slice(consts.indexOf('export const CHART_COLORS'))
      const m = block.match(new RegExp(`${theme}:\\s*\\{[\\s\\S]*?background:\\s*'(#[0-9A-Fa-f]{6})'`))
      return m ? m[1] : ''
    }

    // ---- 2. WCAG 对比度（真实公式；不靠眼估）----
    const srgb = (c: number) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4))
    const lum = (hexColor: string) => {
      const h = hexColor.replace('#', '')
      const [r, g, b] = [0, 2, 4].map((i) => srgb(parseInt(h.slice(i, i + 2), 16) / 255))
      return 0.2126 * r + 0.7152 * g + 0.0722 * b
    }
    const contrast = (a: string, b: string) => {
      const la = lum(a)
      const lb = lum(b)
      const [hi, lo] = la > lb ? [la, lb] : [lb, la]
      return (hi + 0.05) / (lo + 0.05)
    }
    const r2 = (n: number) => `${n.toFixed(2)}:1`

    const dark = themeVars('dark')
    const light = themeVars('light')

    check(
      Boolean(dark['--color-legend-bg'] && dark['--color-legend-border']),
      'F0a 深色主题定义了 --color-legend-bg / --color-legend-border',
      `${dark['--color-legend-bg']} / ${dark['--color-legend-border']}`,
    )
    check(
      Boolean(light['--color-legend-bg'] && light['--color-legend-border']),
      'F0b 浅色主题定义了这两个令牌（两套主题都要有，否则另一套会退回透明）',
      `${light['--color-legend-bg']} / ${light['--color-legend-border']}`,
    )

    // ---- 3. 对比度阈值（从真实令牌值算）----
    //   参照物：图例底要跟**画布**比（不是跟页面底色比）
    for (const theme of ['dark', 'light'] as const) {
      const vars = theme === 'dark' ? dark : light
      const canvas = canvasBg(theme)
      const bg = vars['--color-legend-bg']
      console.log(
        `   [${theme}] 画布=${canvas}  图例底=${bg}  边框=${vars['--color-legend-border']}`,
      )

      // 3a 底色必须**不透明**（用户要求“断言图例有非透明背景”）
      check(
        /^#[0-9a-fA-F]{6}$/.test(bg),
        `F0c [${theme}] 图例底必须是**不透明色值**（不是 rgba / transparent）`,
        bg,
      )

      // 3b 盒子相对画布要有填充差异。
      //
      // ★★ 阈值**分主题**（不是偷懒的妥协，是物理约束）：
      //   深色画布 #0d1117 → 一个比它亮一档的底色能轻松超 1.15；
      //   浅色画布是 **#ffffff** → 任何「淡色底」最多只能到 ~1.06（白底不可能更白）。
      //   强行把浅色底调暗到 ≥1.15（如 #eaeef2）会同时把**绿字压到 4.36:1**（不达 AA）——
      //   两个要求互相冲突，所以选“保文字对比度、可见性交给边框”（见 3c）。
      const fill = contrast(bg, canvas)
      const fillMin = theme === 'dark' ? 1.15 : 1.0
      check(
        fill > fillMin,
        `F1 [${theme}] 图例底 vs 画布 >${fillMin}（现在 ${r2(fill)}）` +
          (theme === 'light' ? ' —— 浅色下仅表“与画布不同”，可见性靠 F2 的边框' : ''),
      )

      // 3c ★ 边框 ≥3:1（WCAG 1.4.11 非文字对比）—— 这才是“盒子看得见”的真正保证
      const edge = contrast(vars['--color-legend-border'], canvas)
      check(
        edge >= 3,
        `F2 ★ [${theme}] 图例边框 vs 画布 ≥3:1（现在 ${r2(edge)}）`,
      )

      // 3d 底色下的**每一个**文字色都要 ≥4.5:1
      const texts: Array<[string, string]> = [
        ['时间/标签 text-secondary', vars['--text-secondary']],
        ['涨 color-up', vars['--color-up']],
        ['跌 color-down', vars['--color-down']],
      ]
      for (const [name, color] of texts) {
        const cr = contrast(color, bg)
        check(cr >= 4.5, `F3 [${theme}] ${name} vs 图例底 ≥4.5:1（现在 ${r2(cr)}）`)
      }
    }

    // ---- 4. ★ 反证：旧值必须**不达标**（证明上面的阈值不是恒真）----
    //   ⚠️ 没有这一段，F1~F3 可能只是“碰巧都成立”（docs/09 坑 12 同源风险）
    const oldDarkBg = dark['--bg-secondary'] // 旧实现用的就是它
    const oldLightBg = light['--bg-secondary']
    // ★★ 旧标签色用**字面量**写死，不要读 CSS 变量。
    //   原因：P2 #4 修完之后，`--text-disabled` 已经是**新**值（达标的那一个），
    //   再去读它就不是“旧值”了 —— 反证会变成“拿新值去证明阈值有效”，毫无意义
    //   （本轮就撞上了：F5/F6 报 “旧值 5.62:1 ≥4.5”，而那是**修好后**的值）。
    //   历史值：深色 #484f58（1.84:1）、浅色 #8c959f（2.60:1）—— 来自彩排实测。
    const oldDarkLabel = '#484f58'
    const oldLightLabel = '#8c959f'
    const oldDarkBorder = dark['--border']
    const oldLightBorder = light['--border']

    const nc1 = contrast(oldDarkBg, canvasBg('dark'))
    check(
      nc1 < 1.15,
      `F4 反证：旧深色底 ${oldDarkBg} vs 画布 只有 ${r2(nc1)} → 低于填充阈值（旧 bug 可被 F1 拦住）`,
    )
    check(
      contrast(oldDarkLabel, oldDarkBg) < 4.5,
      `F5 反证：旧深色标签 ${oldDarkLabel} 只有 ${r2(contrast(oldDarkLabel, oldDarkBg))} → 低于 4.5（旧 bug 可被 F3 拦住）`,
    )
    check(
      contrast(oldLightLabel, oldLightBg) < 4.5,
      `F6 反证：旧浅色标签 ${oldLightLabel} 只有 ${r2(contrast(oldLightLabel, oldLightBg))} → 低于 4.5`,
    )
    check(
      contrast(oldDarkBorder, canvasBg('dark')) < 3,
      `F7 反证：旧深色边框 ${oldDarkBorder} 只有 ${r2(contrast(oldDarkBorder, canvasBg('dark')))} → 低于 3（旧 bug 可被 F2 拦住）`,
    )
    check(
      contrast(oldLightBorder, canvasBg('light')) < 3,
      `F8 反证：旧浅色边框 ${oldLightBorder} 只有 ${r2(contrast(oldLightBorder, canvasBg('light')))} → 低于 3`,
    )

    // ---- 5. 组件走令牌、不写死颜色 ----
    const hexInSrc = legendSrc.match(/#[0-9a-fA-F]{3,8}\b/)
    check(
      hexInSrc === null,
      'F9 组件（剥注释后）**没有硬编码颜色**（全走 CSS 令牌，才能随主题切换）',
      hexInSrc ? `发现 ${hexInSrc[0]}` : '',
    )
    check(
      legendSrc.includes('bg-legend-bg') && legendSrc.includes('border-legend-border'),
      'F10 组件用的是 legend 专用令牌类（bg-legend-bg / border-legend-border）',
    )
    check(
      !legendSrc.includes('bg-bg-secondary') && !legendSrc.includes('text-text-disabled'),
      'F11 旧的误导性类已消失（bg-bg-secondary / text-text-disabled）',
    )
    check(
      /['"]?legend-bg['"]?:\s*'var\(--color-legend-bg\)'/.test(twRaw) &&
        /['"]?legend-border['"]?:\s*'var\(--color-legend-border\)'/.test(twRaw),
      'F12 tailwind 里把这两个槽位映射到了 CSS 变量（否则类名不会被生成）',
    )

    // ---- 6. 字号 ≥14px（从 tailwind 的字号表解析，不写死 14）----
    const bodySize = Number((twRaw.match(/body:\s*\['(\d+)px'/) ?? [])[1] ?? 0)
    const mounted = await mountChart()
    const canvases = canvasesOf(mounted.container)
    hoverAtRatio(canvases, 0.45)
    await nextFrames(3)
    const legend = legendOf(mounted.container)
    const cls = String(legend?.attributes?.class ?? legend?.className ?? '')
    console.log(`   [图例 class] ${cls}`)

    // 所有 `text-[Npx]` 都要 ≥14
    const arbitrary = [...cls.matchAll(/text-\[(\d+)px\]/g)].map((m) => Number(m[1]))
    const tooSmall = arbitrary.filter((n) => n < 14)
    check(tooSmall.length === 0, 'F13 类里没有 <14px 的字号（现在 ' + (arbitrary.join(', ') || '无任意值') + '）')
    check(
      cls.includes('text-body') && bodySize >= 14,
      `F14 字号用设计系统令牌 text-body = ${bodySize}px（≥14）`,
    )
    check(
      legend !== null && /\bbg-legend-bg\b/.test(cls) && /\bborder-legend-border\b/.test(cls),
      'F15 真实渲染出的图例节点上带着这两个类（不是只写在源码里）',
    )

    // ---- 7. 图层与位置（固定在左上角，不依赖 DOM 顺序）----
    check(/\bz-\d+\b/.test(cls), 'F16 显式声明了 z-index（不再依赖“写在 canvas 后面”这个隐式事实）', cls.match(/\bz-\d+\b/)?.[0] ?? '')
    check(
      /\babsolute\b/.test(cls) && /\bleft-2\b/.test(cls) && /\btop-2\b/.test(cls),
      'F17 定位为 absolute + 左上角内缩 8px（left-2/top-2）→ 不会贴边或出界',
      cls.match(/\b(?:left|top)-\d+\b/g)?.join(' ') ?? '',
    )

    // ---- 8. 不遮挡顶部信息栏（结构性断言）----
    //   ⚠️ 本测试桩没有布局引擎（getBoundingClientRect 回退到同一个默认矩形），
    //      所以**不用坐标**做断言（那会恒真、成了不可证伪的假断言）。
    //      改用结构：图例不是 <header> 的后代，且 <header> 在图表区**之前**。
    let ancestor = legend?.parentNode ?? null
    let insideHeader = false
    while (ancestor) {
      if (String(ancestor.tagName) === 'HEADER') insideHeader = true
      ancestor = ancestor.parentNode
    }
    check(!insideHeader, 'F18 图例不在 <header>（顶部信息栏）里 → 不会遮住品种/价格那一行')

    const rootEl: any = mounted.container.firstChild
    const childTags: string[] = (rootEl?.childNodes ?? [])
      .filter((n: any) => n.nodeType === 1)
      .map((n: any) => String(n.tagName))
    console.log(`   [结构] 顶层子元素顺序：${childTags.join(' → ')}`)
    check(
      childTags[0] === 'HEADER',
      'F19 顶部信息栏是第一个子元素（图例在它下面的图表区里）',
      childTags.join(' → '),
    )

    mounted.unmount()
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(90))
  const failed = CHECKS.filter((x) => !x.ok)
  const passed = CHECKS.length - failed.length
  if (failed.length > 0) {
    console.log(`❌ 结论：${passed}/${CHECKS.length} 项通过`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
    process.exitCode = 1
    return
  }
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过（K 线图例端到端）`)
}

await main()

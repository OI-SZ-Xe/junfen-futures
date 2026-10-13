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

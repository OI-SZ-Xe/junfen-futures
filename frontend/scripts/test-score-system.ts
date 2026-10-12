// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-score-system.ts
 * 用途: 【组件级】分数系统改造的回归测试 —— 「均分」显示为**后端的当前值**且随考试更新。
 *
 * ★★ 被验的需求
 *   「界面上『均分』永远不变（数学一直显示 81），而价格自由波动。
 *     期望：平时分数不动；考试时分数改变，并且前端要显示出来。」
 *
 *   本测试钉住三件事：
 *     ① **来源正确**：显示的值来自后端下发的 current_average / tick.averages，
 *        而**不是** `initial × 10`（那永远只是开局分 —— 真 bug 的根源）；
 *     ② **随考试更新**：tick 带新的 averages → 界面上的数字立刻跟着变；
 *     ③ **平时不动**：tick 不带分数（或分数没变）时，不要反复抖动/清空。
 *
 * ★ 测试层次：只把**网络与 WS**换成假的，其余全部真实
 *   · 真实 `components/Market/MarketList.vue`（真的挂载、真的渲染）
 *   · 真实 `stores/market.ts`（真 ingestTick、真 averageOf）
 *   · 真实 `utils/constants.normalizeSymbolPayload`（真正的归一化 + 兜底）
 *
 * ★ 分段
 *   A 来源：显示值 = 后端 current_average（不是 initial × 10）
 *   B ★ 考试：注入一帧带新 averages 的 tick → 界面数字跟着变
 *   C 平时：连推多帧同分数 → 数值稳定（不抖、不清空）
 *   D 班级：显示 current_total（606 而不是 600）
 *   E 兼容：旧后端（无 current_average）→ 回退到开局分，界面不空
 *   F 源码接线（剥注释）：三处都读实时分数、界面不再有「隐含均分」标签
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import MarketList from '../src/components/Market/MarketList.vue'
import { useGameStore, useMarketStore, useSymbolStore } from '../src/stores'
import { normalizeSymbolPayload } from '../src/utils/constants'
import { formatAverage } from '../src/utils/format'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

declare const __PROJECT_ROOT__: string

const CHECKS: Array<{ ok: boolean; label: string; extra?: string }> = []

function check(ok: boolean, label: string, extra = ''): void {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(88))
  console.log(title)
  console.log('='.repeat(88))
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

// ===========================================================================
// 假后端：11 个品种（真实形状 + 当前分数）
// ===========================================================================
/** 开局值（与后端 SUBJECT_AVERAGES / CLASS_TOTALS 一致） */
const INITIAL_SYMBOLS = [
  { code: 'CHN', name: '语文', type: 'subject', initial: 8.0, sigma: 0.0005, current_average: 80, current_total: null },
  { code: 'MAT', name: '数学', type: 'subject', initial: 8.1, sigma: 0.0005, current_average: 81, current_total: null },
  { code: 'ENG', name: '英语', type: 'subject', initial: 8.5, sigma: 0.0005, current_average: 85, current_total: null },
  { code: 'POL', name: '政治', type: 'subject', initial: 4.1, sigma: 0.0005, current_average: 41, current_total: null },
  { code: 'HIS', name: '历史', type: 'subject', initial: 5.35, sigma: 0.0005, current_average: 53.5, current_total: null },
  { code: 'PHY', name: '物理', type: 'subject', initial: 5.5, sigma: 0.0005, current_average: 55, current_total: null },
  { code: 'CHE', name: '化学', type: 'subject', initial: 5.5, sigma: 0.0005, current_average: 55, current_total: null },
  { code: 'PE', name: '体育', type: 'subject', initial: 4.9, sigma: 0.0001, current_average: 49, current_total: null },
  { code: 'CLS1', name: '素养班', type: 'class', initial: 50, sigma: 0.0002, current_average: null, current_total: 600 },
  { code: 'CLS5', name: '平行班', type: 'class', initial: 25, sigma: 0.0005, current_average: null, current_total: 545 },
  { code: 'CLS8', name: '差班', type: 'class', initial: 10, sigma: 0.001, current_average: null, current_total: 430 },
]

const PRICES: Record<string, number> = Object.fromEntries(
  INITIAL_SYMBOLS.map((s) => [s.code, s.initial]),
)

function installRoutes(items = INITIAL_SYMBOLS): void {
  setRoute('GET', '/symbols', () => ({ symbols: items, total: items.length, type: null }))
  // 组件链路上可能被间接触发的接口：给最小可用响应，避免 stderr 有噪音
  setRoute('GET', '/position/list', () => ({
    items: [],
    balance: 100000,
    total_unrealized_pnl: 0,
    total_margin: 0,
    equity: 100000,
    margin_ratio: 0,
  }))
  setRoute('GET', '/trade/rules', () => ({ fee_rate: 0.0001, maintenance_margins: {}, leverage_tiers: [] }))
}

/** 所有「均分」文本（组件给每个品种的打点是 data-score-code） */
function scoreTextOf(root: any, code: string): string | null {
  const el = root.querySelector(`[data-score-code="${code}"]`)
  return el ? String(el.textContent).trim() : null
}

async function mountList(items = INITIAL_SYMBOLS) {
  resetRoutes()
  resetElementStub()
  installRoutes(items)

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(MarketList, {
    // ★ 必须传必需 prop：不传会有 Vue 警告进 stderr ——
    //   本项目的纪律是「runner 的 stderr 必须 0 行」（任何 stderr 都当噪音对待）。
    selected: 'MAT',
  })
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)

  // 组件挂载后拉一次品种表（真 store → 真 api → 假 request）
  const symbolStore = useSymbolStore()
  await symbolStore.ensureLoaded(true)
  await sleep(20)

  return {
    container,
    app,
    symbolStore,
    marketStore: useMarketStore(),
    gameStore: useGameStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 「均分」的来源是后端下发的当前值（不是 initial × 10）')
  {
    const a = await mountList()
    check(
      calls.some((c) => c.path === '/symbols'),
      'A0 真的请求了 /symbols（走真实 store → api → request 链路）',
    )
    // ★ 关键：把 current_average 设成与 initial×10 **不同**的值。
    //   若前端还在自己算 initial×10，这里读到的就会是 81 而不是 78.57。
    const items = INITIAL_SYMBOLS.map((s) =>
      s.code === 'MAT' ? { ...s, current_average: 78.57 } : s,
    )
    a.unmount()

    const b = await mountList(items)
    const text = scoreTextOf(b.container, 'MAT')
    check(text !== null, 'A1 找得到数学那一行的分数（data-score-code 打点）', String(text))
    check(
      text !== null && text.includes('78.6'),
      'A1 ★ 显示的是后端下发的 78.57（格式化为 78.6），不是 initial × 10 = 81',
      String(text),
    )
    check(
      text !== null && !text.includes('81'),
      'A2 不再残留开局值 81（证明不是“猜出来”的）',
      String(text),
    )
    b.unmount()
  }

  // =====================================================================
  section('B 段 · ★ 考试：注入一帧新 averages → 界面数字立刻跟着变')
  {
    const b = await mountList()
    const before = scoreTextOf(b.container, 'MAT')
    check(before !== null && before.includes('81'), 'B1 考试前显示 81（开局值）', String(before))

    // 模拟一次月考：数学 81 → 78.57（后端 tick 会带新的 averages）
    b.gameStore.ingestPrices({ prices: { MAT: 7.85, ENG: 8.5 }, averages: { MAT: 78.57, ENG: 85 }, event_tag: null }, 1_700_000_000_000)
    await sleep(20)
    const after = scoreTextOf(b.container, 'MAT')
    check(
      after !== null && after.includes('78.6'),
      'B1 ★ 考试后立刻显示 78.6（分数真的“动”了）',
      String(after),
    )
    check(
      after !== null && !after.includes('81'),
      'B2 旧值 81 已被替换（不是两处并存）',
      String(after),
    )

    // 再考一次：这次英语跌
    b.gameStore.ingestPrices({ prices: { ENG: 8.3 }, averages: { ENG: 82.45 }, event_tag: null }, 1_700_000_000_500)
    await sleep(20)
    const eng = scoreTextOf(b.container, 'ENG')
    check(eng !== null && eng.includes('82.5'), 'B3 第二次考试：英语 85 → 82.5', String(eng))

    // 独立科目的分数不该被连带改（同一次 tick 只带 ENG）
    const matStill = scoreTextOf(b.container, 'MAT')
    check(matStill !== null && matStill.includes('78.6'), 'B4 未被本次事件影响的数学保持 78.6', String(matStill))
    b.unmount()
  }

  // =====================================================================
  section('C 段 · 平时：价格在抖，分数**不动**')
  {
    const c = await mountList()
    const first = scoreTextOf(c.container, 'MAT')

    // 连推 30 帧：价格一直变，但分数不变（这正是“平时分数不动”的界面表现）
    for (let i = 0; i < 30; i += 1) {
      c.gameStore.ingestPrices({ prices: { MAT: 8.1 + i * 0.0001 }, averages: { MAT: 81 }, event_tag: null }, 1_700_000_000_000 + i * 500)
    }
    await sleep(20)
    const later = scoreTextOf(c.container, 'MAT')
    check(first === later, 'C1 ★ 30 帧后分数一个字符都没变（平时分数不动）', `${first} → ${later}`)

    // 一帧不带 averages（例如旧后端 / 频道快照）→ **保留旧值**，不能清空
    c.gameStore.ingestPrices({ prices: { MAT: 8.2 }, averages: undefined, event_tag: null }, 1_700_000_100_000)
    await sleep(20)
    const kept = scoreTextOf(c.container, 'MAT')
    check(kept !== null && kept.includes('81'), 'C2 ★ 帧里没带分数时保留旧值（不清空、不闪「—」）', String(kept))

    // 空对象同样保留
    c.gameStore.ingestPrices({ prices: { MAT: 8.25 }, averages: {}, event_tag: null }, 1_700_000_100_500)
    await sleep(20)
    const kept2 = scoreTextOf(c.container, 'MAT')
    check(kept2 !== null && kept2.includes('81'), 'C3 空 averages 也保留旧值', String(kept2))
    c.unmount()
  }

  // =====================================================================
  section('D 段 · 班级显示的是「当前平均总分」')
  {
    const d = await mountList()
    const before = scoreTextOf(d.container, 'CLS1')
    check(before !== null && before.includes('600'), 'D1 素养班开局 600', String(before))

    // 期末：602 → 606（+1%）→ 价格 50 → 50.5（与后端同一口径）
    d.gameStore.ingestPrices({ prices: { CLS1: 50.5 }, averages: { CLS1: 606 }, event_tag: null }, 1_700_000_200_000)
    await sleep(20)
    const after = scoreTextOf(d.container, 'CLS1')
    check(after !== null && after.includes('606'), 'D2 ★ 考试后显示 606（总分跟着变）', String(after))
    d.unmount()
  }

  // =====================================================================
  section('E 段 · 兼容旧后端（没有 current_average 字段）')
  {
    // 去掉 current_* → normalizeSymbolPayload 应回退到 initial × 10 / 本地登记表
    const legacy = INITIAL_SYMBOLS.map(({ code, name, type, initial, sigma }) => ({
      code,
      name,
      type,
      initial,
      sigma,
    }))
    const normalized = normalizeSymbolPayload({ symbols: legacy })
    const mat = normalized.find((s) => s.code === 'MAT')
    const cls1 = normalized.find((s) => s.code === 'CLS1')
    check(mat?.impliedAverage === 81, 'E1 旧后端：科目回退到 initial × 10 = 81', String(mat?.impliedAverage))
    check(cls1?.impliedAverage === 600, 'E2 旧后端：班级回退到登记总分 600', String(cls1?.impliedAverage))

    const e = await mountList(legacy)
    const text = scoreTextOf(e.container, 'MAT')
    check(text !== null && text.includes('81'), 'E3 旧后端界面不空、显示 81', String(text))
    e.unmount()
  }

  // =====================================================================
  section('F 段 · 格式化与源码接线')
  {
    check(formatAverage(81) === '81', 'F1 formatAverage(81) = "81"（整数不带小数）')
    check(formatAverage(78.57) === '78.6', 'F2 formatAverage(78.57) = "78.6"（1 位小数）')
    check(formatAverage(606) === '606', 'F3 formatAverage(606) = "606"（班级总分）')
    check(formatAverage(null) === '—', 'F4 formatAverage(null) = "—"（与全项目约定一致）')

    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const read = (rel: string) => readFileSync(join(root, rel), 'utf8')
    /** 剥掉注释（注释里必然引用被否定的旧说法，不剥会假红） */
    const strip = (text: string) =>
      text
        .replace(/<!--[\s\S]*?-->/g, '')
        .split('\n')
        .map((line: string) => line.replace(/\/\/.*$/, ''))
        .join('\n')

    const market = strip(read('src/components/Market/MarketList.vue'))
    check(market.includes('marketStore.averageOf('), 'F5 MarketList 读实时分数（averageOf）')
    check(!market.includes('隐含均分'), 'F6 MarketList 不再把「隐含均分」当标签')

    const kline = strip(read('src/components/KLine/KLineChart.vue'))
    check(kline.includes('currentAverage'), 'F7 K 线头部用 currentAverage')
    check(!kline.includes('隐含均分'), 'F8 K 线头部不再有「隐含均分」标签')

    const order = strip(read('src/components/OrderPanel/OrderPanel.vue'))
    check(order.includes('currentAverage'), 'F9 下单面板用 currentAverage')
    check(!order.includes('隐含均分'), 'F10 下单面板不再有「隐含均分」标签')

    const marketStore = strip(read('src/stores/market.ts'))
    check(marketStore.includes('function averageOf'), 'F11 market store 暴露 averageOf')
    check(marketStore.includes('if (averages) {'), 'F12 空分数不清空旧值（保留分支）')

    const constants = strip(read('src/utils/constants.ts'))
    check(
      constants.includes('current_average'),
      'F13 constants 读后端的 current_average（不再自己推）',
    )

    const game = strip(read('src/stores/game.ts'))
    check(game.includes('data.averages'), 'F14 game store 把 averages 转交下去')
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  const passed = CHECKS.length - failed.length
  if (failed.length > 0) {
    console.log(`❌ 结论：${passed}/${CHECKS.length} 项通过`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
    process.exitCode = 1
    return
  }
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过`)
}

await main()

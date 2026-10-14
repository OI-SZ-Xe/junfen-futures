// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-market-circuit.ts
 * 用途: 【真实组件 + 真实 store】行情熔断（单品种波动过大 → 暂停新开仓）的前端回归测试。
 *
 * ★★ 被验的需求
 *   「熔断中的品种：行情列表加黄色『熔断中』标签 + 倒计时；
 *     K 线顶部加黄色横条；下单面板禁用买入/卖出并显示倒计时；
 *     价格继续正常跳动（行情不停，只是不让开仓）；平仓仍可用。」
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 `stores/market.ts`（真 ingestTick / 真 lockSecondsLeft / 真倒计时换算）
 *   · 真实 `stores/game.ts`（真 WS 分发：tick / snapshot / circuit_breaker）
 *   · 真实 `components/Market/MarketList.vue`、`components/OrderPanel/OrderPanel.vue`
 *   替身：`@/utils/request`、`element-plus`、`@/utils/websocket`（只用它的 on/onStateChange 注册）
 *
 * ★★ 为什么要测「倒计时会不会自己走」（而不是只看一次数值）
 *   倒计时的实现是「存**绝对解锁时刻** + 每帧刷新」，一旦有人改成
 *   「存剩余秒数并在本地递减」，页面切后台（浏览器节流定时器）后就会落后 ——
 *   表现为“显示还剩 3 分钟但按钮已经能点”。这是**用本地时钟推进**才能验出来的，
 *   所以 C 段直接操纵 Date.now。
 *
 * ★ 分段
 *   A 状态层：ingestTick 的 locked 三态（应用 / 清空 / 保留）+ 倒计时换算
 *   B 行情列表（真实组件）：熔断行有徽标与倒计时、未熔断行没有、解锁后消失、
 *     **价格照常跳动**
 *   C 倒计时：随本地时间递减、跨过解锁时刻后自动归零（不需要任何定时器）
 *   D 下单面板（真实组件）：熔断时买入/卖出**禁用** + 提示剩余时间；解锁后恢复
 *   E 事件通道：circuit_breaker 消息立刻生效（触发立即禁用、解除立即恢复）
 *   F 源码接线（剥注释）：K 线横幅存在、四处共用同一函数、前端认识 exchange 来源
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import MarketList from '../src/components/Market/MarketList.vue'
import OrderPanel from '../src/components/OrderPanel/OrderPanel.vue'
import { useGameStore, useMarketStore, useSymbolStore } from '../src/stores'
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
// 时间控制
// ===========================================================================
// ★ 为什么必须能“拨动本地时钟”：倒计时的口径是
//   「解锁时刻 − 本地当前时间」，所以要验「它会走」就必须让本地时间前进。
//   （真实浏览器里时间自然前进；测试里不动它，两次调用会得到同一个数。）
let fakeNow = 1_700_000_000_000
const realDateNow = Date.now

function setNow(ms: number): void {
  fakeNow = ms
  Date.now = () => fakeNow
}

function advance(ms: number): void {
  fakeNow += ms
}

function restoreNow(): void {
  Date.now = realDateNow
}

// ===========================================================================
// 假后端
// ===========================================================================
const SYMBOLS = [
  { code: 'MAT', name: '数学', type: 'subject', initial: 8.1, sigma: 0.0005, current_average: 81, current_total: null },
  { code: 'ENG', name: '英语', type: 'subject', initial: 8.5, sigma: 0.0005, current_average: 85, current_total: null },
  { code: 'CLS1', name: '素养班', type: 'class', initial: 50, sigma: 0.0002, current_average: null, current_total: 600 },
]

const PRICES: Record<string, number> = Object.fromEntries(SYMBOLS.map((s) => [s.code, s.initial]))

function installRoutes(): void {
  setRoute('GET', '/symbols', () => ({ symbols: SYMBOLS, total: SYMBOLS.length, type: null }))
  setRoute('GET', '/position/list', () => ({
    items: [],
    balance: 100000,
    total_unrealized_pnl: 0,
    total_margin: 0,
    equity: 100000,
    margin_ratio: 0,
  }))
  setRoute('GET', '/trade/rules', () => ({
    fee_rate: 0.0001,
    maintenance_margins: {},
    leverage_tiers: [],
  }))
}

/** 造一帧 tick 载荷（与后端 broadcast_market 的字段一致） */
function tickFrame(
  prices: Record<string, number> = PRICES,
  locked?: Record<string, number> | null,
  averages?: Record<string, number> | null,
) {
  return { prices, event_tag: null, averages: averages ?? null, locked }
}

// ===========================================================================
// 挂载工具
// ===========================================================================
async function mount(component: any, options: { props?: Record<string, unknown> } = {}) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(component, options.props ?? {})
  app.use(pinia)
  registerElementPlusStubs(app)

  const { createMemoryHistory, createRouter } = await import('vue-router')
  app.use(
    createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/login', component: { template: '<div />' } },
      ],
    }),
  )
  app.mount(container)
  await sleep(0)

  return {
    container,
    app,
    marketStore: useMarketStore(),
    gameStore: useGameStore(),
    symbolStore: useSymbolStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 行情列表里某品种的熔断徽标元素（组件打了 data-locked-code 锚点） */
function lockedBadge(root: any, code: string): any {
  return root.querySelector(`[data-locked-code="${code}"]`)
}

/** 行情列表里某品种的价格文本（右列第一个 .num-mono）
 *
 * ⚠️ 必须限定在 `.text-right` 里：左列也有 .num-mono（品种代码与均分），
 *    不限定就会拿到「MAT · 均 81」——我第一版就这么写的，
 *    于是 B3（“价格继续跳”）两边拿到同一个字符串，
 *    断言“不相等”直接假红（看着像产品 bug，实际是选择器写错）。
 */
function priceTextOf(root: any, code: string): string | null {
  const rows = root.querySelectorAll('li')
  for (const row of rows) {
    const badge = row.querySelector(`[data-locked-code="${code}"]`)
    const score = row.querySelector(`[data-score-code="${code}"]`)
    if (!badge && !score) continue
    const cell = row.querySelector('.text-right')
    if (!cell) continue
    const mono = cell.querySelectorAll('.num-mono')
    if (mono.length >= 1) return String(mono[0].textContent).trim()
  }
  return null
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 状态层：locked 的三态语义与倒计时换算')
  {
    const m = await mount({ template: '<div />' })
    const market = m.marketStore
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)

    check(!market.isLocked('MAT'), 'A1 初始未锁定')

    // --- 应用锁定 ---
    setNow(1_700_000_000_000)
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 245 }), fakeNow)
    check(market.isLocked('MAT'), 'A2 locked={MAT:245} → isLocked 为真')
    check(market.lockSecondsLeft('MAT') === 245, 'A2b 剩余秒数 = 245', `实际 ${market.lockSecondsLeft('MAT')}`)
    check(market.lockCountdownText('MAT') === '4:05', 'A2c 倒计时文案 4:05', `实际 ${market.lockCountdownText('MAT')}`)
    check(!market.isLocked('ENG'), 'A3 同帧里未列出的品种不受影响')

    // --- 「解锁」必须靠“键消失”（否则会永远显示倒计时）---
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    check(!market.isLocked('MAT'), 'A4 ★ locked={} → 清空本地锁定（解锁会立刻生效）')
    check(market.lockSecondsLeft('MAT') === 0, 'A4b 且剩余秒数归零')

    // --- ★★ 三态里最容易写错的一态：undefined（旧后端不下发）---
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 100 }), fakeNow)
    check(market.isLocked('MAT'), 'A5 前提：先锁上')
    m.gameStore.ingestPrices(tickFrame(PRICES, undefined), fakeNow)
    check(
      market.isLocked('MAT'),
      'A5b ★★ locked=undefined（旧后端）→ **保留**本地值，不得误清',
    )
    m.gameStore.ingestPrices(tickFrame(PRICES, null), fakeNow)
    check(market.isLocked('MAT'), 'A5c locked=null 同样保留')

    // --- 交叉校正：服务器给的剩余秒数更小 → 以它为准 ---
    setNow(1_700_000_000_000)
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 300 }), fakeNow)
    const before = market.lockSecondsLeft('MAT')
    advance(1000) // 本地走了 1 秒
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 120 }), fakeNow)
    check(
      market.lockSecondsLeft('MAT') <= 121,
      'A6 ★ 服务器说剩 120 秒 → 本地倒计时被拉正（本地时钟偏快也不会多等）',
      `${before} → ${market.lockSecondsLeft('MAT')}`,
    )

    // --- 切市场源（reset）必须清锁 ---
    market.reset()
    check(!market.isLocked('MAT'), 'A7 ★ reset() 清掉锁定（切频道/登出不残留上一个源的倒计时）')

    m.unmount()
  }

  // =====================================================================
  section('B 段 · 行情列表（真实组件）：徽标 + 倒计时，且价格照常跳动')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setNow(1_700_000_000_000)

    const m = await mount(MarketList, { props: { selected: 'MAT' } })
    await m.symbolStore.ensureLoaded(true)
    await sleep(20)

    // 先推一帧“无锁定”的行情，把价格灌进去
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    await sleep(20)

    check(
      lockedBadge(m.container, 'MAT') === null,
      'B1 未熔断时行情列表**没有**熔断徽标',
    )
    const priceBefore = priceTextOf(m.container, 'MAT')
    check(!!priceBefore && priceBefore !== '—', 'B1b 前提：已显示价格', `${priceBefore}`)

    // --- 熔断一帧 ---
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 272 }), fakeNow)
    await sleep(20)
    const badge = lockedBadge(m.container, 'MAT')
    check(!!badge, 'B2 ★ 熔断后该行出现徽标（data-locked-code 锚点）')
    const badgeText = badge ? String(badge.textContent) : ''
    check(badgeText.includes('熔断中'), 'B2b 徽标含「熔断中」', `${badgeText}`)
    check(badgeText.includes('4:32'), 'B2c ★ 徽标含倒计时 4:32', `${badgeText}`)
    check(
      lockedBadge(m.container, 'ENG') === null,
      'B2d 未熔断的行（ENG）仍然没有徽标',
    )

    // --- ★★ 价格必须继续跳（熔断只拦开仓，不停行情）---
    m.gameStore.ingestPrices(tickFrame({ ...PRICES, MAT: 8.33 }, { MAT: 270 }, null), fakeNow)
    await sleep(20)
    const priceAfter = priceTextOf(m.container, 'MAT')
    check(
      priceAfter !== priceBefore && priceAfter !== '—',
      'B3 ★★ 熔断期间价格**继续跳动**（行情不停，只是不让开仓）',
      `${priceBefore} → ${priceAfter}`,
    )

    // --- 解锁后徽标消失 ---
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    await sleep(20)
    check(lockedBadge(m.container, 'MAT') === null, 'B4 ★ 解锁后徽标消失（不是永远挂在那里）')

    m.unmount()
  }

  // =====================================================================
  section('C 段 · 倒计时：用本地时钟推进也能正确归零')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setNow(1_700_000_000_000)

    const m = await mount({ template: '<div />' })
    const market = m.marketStore

    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 300 }), fakeNow)
    check(market.lockSecondsLeft('MAT') === 300, 'C1 初始 300 秒')

    advance(60_000)
    check(market.lockSecondsLeft('MAT') === 240, 'C2 ★ 过了 60 秒 → 240（不需要任何定时器）', `实际 ${market.lockSecondsLeft('MAT')}`)

    advance(239_000)
    check(market.lockSecondsLeft('MAT') === 1, 'C3 剩 1 秒')
    check(market.lockCountdownText('MAT') === '0:01', 'C3b 文案 0:01', `${market.lockCountdownText('MAT')}`)

    advance(1000)
    check(market.lockSecondsLeft('MAT') === 0, 'C4 ★★ 跨过解锁时刻 → 自动归零')
    check(!market.isLocked('MAT'), 'C4b 且 isLocked 变回 false（界面按钮恢复可用）')

    m.unmount()
  }

  // =====================================================================
  section('D 段 · 下单面板（真实组件）：熔断时禁用开仓 + 提示剩余时间')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setNow(1_700_000_000_000)

    const m = await mount(OrderPanel, { props: { defaultSymbol: 'MAT' } })
    await m.symbolStore.ensureLoaded(true)
    await sleep(30)

    const buyBtn = () => Array.from(m.container.querySelectorAll('button')).find((b: any) => String(b.textContent).includes('买入'))
    const sellBtn = () => Array.from(m.container.querySelectorAll('button')).find((b: any) => String(b.textContent).includes('卖出'))
    const lockTip = () => m.container.querySelector('[data-testid="order-circuit-lock"]')

    check(!!buyBtn() && !!sellBtn(), 'D0 前提：买入/卖出按钮存在')

    // --- 未熔断：不应禁用（数量默认合法）---
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    await sleep(20)
    check(lockTip() === null, 'D1 未熔断时不显示熔断提示')
    check(!buyBtn()?.disabled, 'D1b 未熔断时买入可用')

    // --- 熔断 → 禁用 + 提示 ---
    m.gameStore.ingestPrices(tickFrame(PRICES, { MAT: 272 }), fakeNow)
    await sleep(20)
    check(!!lockTip(), 'D2 ★ 熔断时出现提示条（data-testid 锚点）')
    const tip = lockTip()
    const tipText = tip ? String(tip.textContent) : ''
    check(tipText.includes('熔断中'), 'D2b 提示含「熔断中」', tipText)
    check(tipText.includes('4:32'), 'D2c ★ 提示含倒计时 4:32', tipText)
    check(
      tipText.includes('可平仓') || tipText.includes('平仓'),
      'D2d ★★ 提示里说明「平仓不受影响」（避免玩家以为被锁死）',
      tipText,
    )
    check(buyBtn()?.disabled === true, 'D3 ★★ 熔断时**买入按钮被禁用**')
    check(sellBtn()?.disabled === true, 'D3b ★★ 熔断时**卖出按钮被禁用**')
    check(
      String(buyBtn()?.title ?? '').includes('4:32'),
      'D3c 按钮 title 也带上剩余时间（鼠标悬停能看到原因）',
      String(buyBtn()?.title ?? ''),
    )

    // --- 解锁 → 恢复 ---
    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    await sleep(20)
    check(lockTip() === null, 'D4 ★ 解锁后提示消失')
    check(!buyBtn()?.disabled, 'D4b ★ 解锁后买入按钮恢复可用')

    // --- ★ 另一个品种不受影响（熔断是**按品种**的）---
    m.gameStore.ingestPrices(tickFrame(PRICES, { ENG: 100 }), fakeNow)
    await sleep(20)
    check(lockTip() === null, 'D5 ★★ 熔断的是 ENG，当前面板看的是 MAT → 不受影响')

    m.unmount()
  }

  // =====================================================================
  section('E 段 · 事件通道：circuit_breaker 消息立刻生效')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setNow(1_700_000_000_000)

    const m = await mount(OrderPanel, { props: { defaultSymbol: 'MAT' } })
    await m.symbolStore.ensureLoaded(true)
    await sleep(30)

    const buyBtn = () => Array.from(m.container.querySelectorAll('button')).find((b: any) => String(b.textContent).includes('买入'))
    const lockTip = () => m.container.querySelector('[data-testid="order-circuit-lock"]')

    m.gameStore.ingestPrices(tickFrame(PRICES, {}), fakeNow)
    await sleep(20)
    check(!buyBtn()?.disabled, 'E1 前提：未熔断，买入可用')

    // ★ 这条消息走的是真实的 WS 分发路径（ws.on('circuit_breaker', ...)）。
    //   测试里直接调 store 暴露的分发入口等价于收到该消息。
    m.gameStore.handleCircuitBreaker({
      symbol: 'MAT',
      pct: -0.2,
      locked_until: fakeNow + 245_000,
      duration_s: 300,
      direction: 'down',
      scope: 'global',
    })
    await sleep(20)
    check(buyBtn()?.disabled === true, 'E2 ★★ 收到触发消息 → 按钮**立刻**禁用（不等下一帧 tick）')
    check(
      String(lockTip()?.textContent ?? '').includes('4:05'),
      'E2b 用 locked_until 精确换算剩余（245s → 4:05）',
      String(lockTip()?.textContent ?? ''),
    )

    // --- 解除：导演手动解锁（可能远早于到期时间）---
    m.gameStore.handleCircuitBreaker({ symbol: 'MAT', released: true, reason: 'manual_director', scope: 'global' })
    await sleep(20)
    check(!buyBtn()?.disabled, 'E3 ★★ 收到解除消息 → 按钮**立刻**恢复（不会继续禁用到期）')
    check(lockTip() === null, 'E3b 提示条同时消失')

    // --- 缺字段不炸 ---
    m.gameStore.handleCircuitBreaker({} as any)
    m.gameStore.handleCircuitBreaker(undefined as any)
    check(true, 'E4 畸形消息（缺 symbol / undefined）不抛异常')

    m.unmount()
  }

  // =====================================================================
  section('F 段 · 源码接线（剥注释后检查）')
  {
    const fsMod = await import('node:fs')
    const pathMod = await import('node:path')
    const root = __PROJECT_ROOT__
    const read = (rel: string) => fsMod.readFileSync(pathMod.join(root, rel), 'utf8')

    /** 剥掉 // 与 /* *\/ 注释（注释里必然会提到被搜索的关键字） */
    const strip = (src: string) =>
      src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '').replace(/([^:])\/\/.*$/gm, '$1')

    // ---- F1 K 线横幅 ----
    const kline = strip(read('src/components/KLine/KLineChart.vue'))
    check(/data-testid="kline-circuit-banner"/.test(kline), 'F1 ★ K 线图有熔断横幅（data-testid 锚点）')
    check(/lockedSeconds\s*>\s*0/.test(kline), 'F1b 横幅由 lockedSeconds > 0 控制')
    check(/平仓不受影响/.test(kline), 'F1c 横幅文案说明「平仓不受影响」')

    // ---- F2 四处共用同一个函数（不许各算一遍）----
    const sites: Array<[string, string]> = [
      ['src/components/Market/MarketList.vue', '行情列表'],
      ['src/components/KLine/KLineChart.vue', 'K 线'],
      ['src/components/OrderPanel/OrderPanel.vue', '下单面板'],
      ['src/components/Mobile/MobileOrderPanel.vue', '手机下单面板'],
    ]
    for (const [rel, label] of sites) {
      const src = strip(read(rel))
      check(
        /lockSecondsLeft|lockCountdownText/.test(src),
        `F2 ★ ${label}用的是 marketStore 的公开函数（不自己算倒计时）`,
      )
    }

    // ---- F3 后端来源 'exchange' 在界面上有中文 ----
    const news = read('src/views/Channel/ChannelNews.vue')
    check(/case 'exchange':/.test(news), "F3 ★★ 前端认识熔断新闻来源 'exchange'（否则界面显示英文）")

    // ---- F4 WS 类型清单（运行时那份也要有，漏了会走「未知类型」分支）----
    const wsTypes = read('src/types/ws.ts')
    check(/CIRCUIT_BREAKER|'circuit_breaker'/.test(wsTypes), 'F4 类型定义里有 circuit_breaker')
    const listMatch = wsTypes.match(/WS_MESSAGE_TYPES = \[([\s\S]*?)\]/)
    check(
      !!listMatch && listMatch[1].includes('circuit_breaker'),
      'F4b ★★ **运行时**清单 WS_MESSAGE_TYPES 里也有（漏了会静默不处理）',
    )

    // ---- F5 游戏 store 真的把 locked 传给 market store ----
    const game = strip(read('src/stores/game.ts'))
    check(/ingestTick\([^)]*locked/.test(game) || /ingestTick\([\s\S]{0,80}data\.locked/.test(game),
      'F5 ★ game store 把 tick 的 locked 转交给 market store')
    check(/handleCircuitBreaker/.test(game), 'F5b 有 circuit_breaker 的处理函数')
  }

  // =====================================================================
  restoreNow()

  const failed = CHECKS.filter((c) => !c.ok)
  console.log()
  console.log('='.repeat(88))
  // ★ 未行文案必须包含 `结论：N/N 项通过` ——
  //   scripts/run-all-tests.mjs 的 extractCount() 就是靠这个正则抽计数的；
  //   写成别的形式会在汇总表里退化成 `✅`（计数列丢失，看不出跑了多少断言）。
  if (failed.length === 0) {
    console.log(`✅ 结论：${CHECKS.length}/${CHECKS.length} 项通过`)
    process.exit(0)
  }
  console.log(`❌ 结论：${CHECKS.length - failed.length}/${CHECKS.length} 项通过，${failed.length} 项失败：`)
  for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
  process.exit(1)
}

await main()

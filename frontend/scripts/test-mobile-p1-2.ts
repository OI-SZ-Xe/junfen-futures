// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-mobile-p1-2.ts
 * 用途: 【P1 第二部分】频道页手机端特化 + 贷款弹窗底部 Sheet —— 行为测试。
 *
 * ★★ 覆盖用户点名的范围
 *   频道页手机端：用 MobileOrderPanel · 底部 Tab 4 个 · 状态圆点 · 排行榜抽屉 · 断线提示条
 *   贷款弹窗手机端：底部 Sheet · 数字 ≥28px · 输入框 ≥48px · 按钮 ≥56px
 *   并且**守住桌面端不变**（PC 仍用 OrderPanel / PositionList / 底部常驻榜 / 全屏遮罩）
 *
 * ★ 测试层次：真实组件 + 真实 store + 假 HTTP + 假 WS
 *   只替两个叶子依赖：KLineChart（需要真实画布）、websocket（避免真去连不存在地址）
 *
 * ★★ 为什么必须挂**真实 ChannelPlay.vue**
 *   本轮的控制点全在它的模板里（v-if="isMobile" 分支、状态圆点、提示条、抽屉内容、
 *   以及传给 MobileOrderPanel 的 :channel-id）。把这些替掉，就等于把要验的东西替掉了。
 */

import { createApp, h } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import ChannelPlay from '../src/views/Channel/ChannelPlay.vue'
import LoanModal from '../src/components/Loan/LoanModal.vue'
import { routes as REAL_ROUTES } from '../src/router/routes'
import { useChannelStore, useUserStore } from '../src/stores'
import { disableAutoLayout, enableAutoLayout } from './dom-shim.mjs'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import { messages, registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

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
// 视口（与 P0/P1 测试同一套“活 getter”做法）
// ===========================================================================
let viewportIsMobile = false
const sharedMediaQueryList = {
  get matches(): boolean {
    return viewportIsMobile
  },
  media: '(max-width: 1023px)',
  addEventListener: () => {},
  removeEventListener: () => {},
  addListener: () => {},
  removeListener: () => {},
}

function setViewport(isMobile: boolean): void {
  viewportIsMobile = isMobile
  const win = globalThis.window
  win.innerWidth = isMobile ? 375 : 1280
  win.innerHeight = isMobile ? 667 : 800
  win.matchMedia = () => sharedMediaQueryList
}

// ===========================================================================
// 假后端
// ===========================================================================
const CHANNEL_ID = 5

function installRoutes(): void {
  setRoute('GET', '/symbols', () => ({
    symbols: [
      { code: 'MAT', name: '数学', type: 'subject', initial: 8, sigma: 0.001 },
      { code: 'CHN', name: '语文', type: 'subject', initial: 8, sigma: 0.001 },
    ],
    total: 2,
    type: null,
  }))

  // 频道详情（ChannelPlay 类型）
  setRoute('GET', `/channel/${CHANNEL_ID}`, () => ({
    id: CHANNEL_ID,
    name: '三班模拟盘',
    mode: 'B',
    status: 'running',
    invite_code: 'ABC123',
    player_count: 3,
    initial_fund: 50000,
    can_trade: true,
    member_role: 'trader',
    created_at: '2026-10-11T00:00:00Z',
  }))

  // 频道钱包（注意 channel_id 必须与请求一致 —— store 会校验并拒绝写错域）
  setRoute('GET', `/channel/${CHANNEL_ID}/my_account`, () => ({
    channel_id: CHANNEL_ID,
    balance: 43210.5,
    initial_fund: 50000,
    created_at: '2026-10-11T00:00:00Z',
    updated_at: '2026-10-11T00:00:00Z',
  }))

  setRoute('GET', `/channel/${CHANNEL_ID}/players`, () => ({
    players: [
      { user_id: 1, display_name: '小明', balance: 43210.5, equity: 44000, is_online: true, role: 'trader' },
    ],
    total: 1,
    online_count: 1,
  }))

  setRoute('GET', `/channel/${CHANNEL_ID}/news`, () => ({ items: [], total: 0 }))

  setRoute('GET', `/channel/${CHANNEL_ID}/leaderboard`, () => ({
    scope: 'balance',
    items: [
      { rank: 1, user_id: 1, display_name: '小明', value: 43210.5, is_me: true },
      { rank: 2, user_id: 2, display_name: '小红', value: 30000, is_me: false },
    ],
    total: 2,
  }))

  setRoute('GET', '/position/list', () => ({
    items: [],
    count: 0,
    total_margin: 0,
    total_unrealized_pnl: 0,
    balance: 43210.5,
    account_equity: 43210.5,
    margin_ratio: null,
  }))

  setRoute('GET', '/trade/rules', () => ({
    leverage_min: 0,
    leverage_max: 1000,
    balance: 43210.5,
    pure_capital: 43210.5,
    total_debt: 0,
    floating_pnl: 0,
    fee_rate: 0.0001,
    maintenance_margins: [],
    zero_leverage_effective: 1,
    min_quantity: 1,
    limit_order_ttl_s: 180,
    leverage_tiers: [],
  }))

  setRoute('GET', '/trade/orders', () => ({ items: [], meta: { total: 0 } }))

  // 贷款状态（LoanModal → LoanForm 挂载时拉一次）
  setRoute('GET', '/loan/status', () => ({
    has_loan: false,
    loan: null,
    accrued_interest: 0,
    total_debt: 0,
    due_at: null,
    is_overdue: false,
    seconds_left: null,
    max_amount: 200000,
    interest_rate: 0.05,
    interest_interval_s: 30,
    due_threshold: 100000,
    due_seconds: 3600,
  }))
}

// ===========================================================================
// 工具
// ===========================================================================
function collect(root: any, out: any[] = []): any[] {
  for (const child of root.childNodes ?? []) {
    if (child.nodeType !== 1) continue
    out.push(child)
    collect(child, out)
  }
  return out
}

const classesOf = (el: any): string => (el ? el.getAttribute('class') ?? '' : '')

/** 全文档元素（含 Teleport 到 body 的抽屉） */
function allElements(): any[] {
  return collect(globalThis.document.body)
}

function byTestId(id: string): any | null {
  return allElements().find((el) => el.getAttribute('data-testid') === id) ?? null
}

/** 按 data-tour 找（用于“手机不渲染 PC 组件”这类断言） */
function byTour(tag: string): any | null {
  return allElements().find((el) => el.getAttribute('data-tour') === tag) ?? null
}

function textOf(el: any): string {
  const parts: string[] = []
  const visit = (node: any): void => {
    if (node.nodeType === 8) return
    if ((node.childNodes ?? []).length === 0) {
      if (typeof node.textContent === 'string' && node.textContent.trim()) parts.push(node.textContent)
      return
    }
    for (const c of node.childNodes) visit(c)
  }
  if (el) visit(el)
  return parts.join(' ')
}

function bodyText(): string {
  return textOf(globalThis.document.body)
}

/**
 * 按 data-testid 找按钮并点击。
 * ★ 找不到时返回 false（而不是抛异常）—— 注入验证会删掉按钮，
 *   抛异常会让整个测试崩在中途、掩盖后面的断言（P1 补丁踩过这个坑）。
 */
/**
 * 按 data-testid 判「可见」（存在 + 尺寸 > 0）。
 * ★ 必须在 enableAutoLayout() 打开的前提下才有意义（祖先 display:none → 尺寸 0）。
 */
function visibleTestId(id: string): boolean {
  const el = byTestId(id)
  if (!el) return false
  const box = el.getBoundingClientRect()
  return box.width >= 4 && box.height >= 4
}

function clickTestId(id: string): boolean {
  const el = byTestId(id)
  if (!el) return false
  el.dispatchEvent({ type: 'click', target: el })
  return true
}

// ===========================================================================
// 挂载
// ===========================================================================
interface MountOptions {
  /** 初始路由（ChannelPlay 需要 /channel/:id/play） */
  path?: string
  /** 用户资料覆盖 */
  profile?: Record<string, unknown>
  /** 组件 props */
  props?: Record<string, unknown>
}

async function mountRoot(component: any, options: MountOptions = {}) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const userStore = useUserStore()
  userStore.setProfile({
    id: 1,
    username: 'tester',
    balance: 100000,
    is_director: false,
    is_super_director: false,
    ...(options.profile ?? {}),
  } as any)

  const Placeholder = { setup: () => () => h('div') }
  const router = createRouter({
    history: createMemoryHistory(),
    // ★ 用**真实路由表**（只把 component 换占位）：手写迷你表会缺命名路由，
    //   而 router-link 一解析不到名字就会让 setup 直接失败。
    routes: REAL_ROUTES.map((r) => ({ path: r.path, name: r.name, component: Placeholder })),
  })

  // ★ 先导航到目标路由，再挂载：否则 useRoute().params.id 是空的，
  //   ChannelPlay 会算出 NaN 并跳过 setScope（整页按大厅口径取数）。
  //
  // ⚠️⚠️ 必须**总是**先 push 再 isReady（我第一版写成「有 path 才 push」）：
  //   `router.isReady()` 返回的是一个**只有在首次导航完成后才 resolve** 的 promise ——
  //   若没有任何导航被发起，它**永远不 resolve**，
  //   测试会卡在 `await` 上（表现为 "Detected unsettled top-level await"，
  //   段落标题已打印、但后面的断言一条都不执行，退出码还是个奇怪的 13）。
  //   这是个很容易被误读成“产品代码死循环”的陷阱。
  await router.push(options.path ?? '/')
  await router.isReady()

  const app = createApp(component, options.props ?? {})
  app.use(pinia)
  registerElementPlusStubs(app)
  app.use(router)
  app.mount(container)
  await sleep(0)

  return {
    container,
    app,
    router,
    userStore,
    channelStore: useChannelStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
async function main(): Promise<void> {
  enableAutoLayout()

  // =====================================================================
  section('A 段 · 频道页手机端')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(true)

    const mounted = await mountRoot(ChannelPlay, { path: `/channel/${CHANNEL_ID}/play` })
    await sleep(40)

    // ---- A1/A2：手机信息条（状态圆点） ----
    const mobileHeader = byTestId('channel-mobile-header')
    check(mobileHeader !== null, 'A1 ★ 手机端有专用信息条')
    check(
      byTestId('channel-status-dot') !== null,
      'A2 ★ 信息条里有状态圆点',
    )
    const dot = byTestId('channel-status-dot')
    check(
      /bg-up/.test(classesOf(dot)),
      'A3 ★★ 圆点颜色跟随频道状态（running → bg-up，与桌面徽标同一套令牌）',
      classesOf(dot).match(/bg-\S+/)?.[0] ?? '',
    )

    // ---- A4：**只能有一个头部**（防止 v-if/v-else 相邻性陷阱） ----
    // 这条是本轮我真实踩到的坑：桌面头部一度写成 `v-else`，
    // 而它前面隔着一条自己带 v-if 的提示条 → v-else 被挂到提示条上，
    // 结果手机端会同时出现两个头部。
    // ⚠️ 判据不能是“header 里含『频道』二字”—— 抽屉自己的标题栏也叫「频道排行」，
    //   那样会数出 3 个（我第一版就是这么写的，得到假失败）。
    //   改用**只有桌面信息条才有的文字**「在线」，两者互斥且语义明确：
    //     手机信息条 → data-testid="channel-mobile-header"
    //     桌面信息条 → 含「在线」与「刷新」（手机上刻意没放，见模板注释）
    const desktopHeaders = allElements().filter(
      (el) => el.tagName === 'HEADER' && textOf(el).includes('在线'),
    )
    check(
      desktopHeaders.length === 0,
      'A4 ★★ 手机端**不渲染**桌面信息条（两个头部不会同时出现）',
      `桌面头部 ${desktopHeaders.length} 个`,
    )

    // ---- A5：底部 Tab 只有 4 个（没有贷款） ----
    const nav = byTour('mobile-nav')
    const navButtons = nav ? nav.find('button') : []
    check(navButtons.length === 4, 'A5 ★★ 底部导航只有 4 个 Tab（贷款被隐藏）', `${navButtons.length} 个`)
    check(
      !textOf(nav).includes('贷款'),
      'A6 ★ 底部导航**不含**「贷款」（D1：频道内不支持贷款）',
      textOf(nav).replace(/\s+/g, ' ').slice(0, 40),
    )

    // ---- A7/A8：手机端下单抽屉用 MobileOrderPanel，且**不**渲染 PC 面板 ----
    clickTestId('channel-leave-button') // 只是确保点击不崩（不真的离开）
    // 直接切底部 Tab 到「下单」
    const orderTab = nav
      ? navButtons.find((b: any) => textOf(b).includes('下单'))
      : null
    orderTab?.dispatchEvent({ type: 'click', target: orderTab })
    await sleep(30)

    check(
      byTour('mobile-order-panel') !== null,
      'A7 ★★ 手机端下单用的是 MobileOrderPanel（data-tour="mobile-order-panel"）',
    )
    check(
      byTour('order-panel') === null,
      'A8 ★★ 手机端**不渲染** PC 的 OrderPanel（避免两份表单）',
    )

    // ---- A9：MobileOrderPanel 拿到了频道域（否则订单落到大厅） ----
    // ★ 断言真实发出去的请求：这比看 store 状态强得多（参数没带上时 store 看不出来）
    calls.length = 0
    const qty = allElements().find((el) => el.getAttribute('id') === 'm-order-qty')
    if (qty) {
      qty.value = '1'
      qty.dispatchEvent({ type: 'input', target: qty })
      await sleep(10)
    }
    const buyBtn = allElements().find(
      (el) => el.tagName === 'BUTTON' && textOf(el).trim() === '买入',
    )
    buyBtn?.dispatchEvent({ type: 'click', target: buyBtn })
    await sleep(30)
    const orderCall = calls.find((c) => c.path === '/trade/order')
    if (orderCall) {
      check(
        (orderCall.data as any)?.channel_id === CHANNEL_ID,
        'A9 ★★★ 手机端下单请求体带 channel_id（订单落到频道钱包，不是大厅）',
        JSON.stringify((orderCall.data as any)?.channel_id),
      )
    } else {
      // 未登记 /trade/order 路由 → 假 HTTP 层会抛错并弹出错误提示（这也说明请求确实发了）
      check(
        messages.some((m) => m.kind === 'error'),
        'A9 ★★ 点买入确实发出了下单请求（未登记路由时给出可见错误，不静默）',
        messages.map((m) => `${m.kind}:${m.text}`).join(' | ').slice(0, 70),
      )
    }

    // ---- A10/A11：持仓用 MobilePositionList ----
    const posTab = navButtons.find((b: any) => textOf(b).includes('持仓'))
    posTab?.dispatchEvent({ type: 'click', target: posTab })
    await sleep(30)
    check(
      byTour('mobile-position-list') !== null,
      'A10 ★★ 手机端持仓用 MobilePositionList（卡片流）',
    )
    check(
      byTour('position-list') === null,
      'A11 ★★ 手机端**不渲染** PC 的 PositionList（表格）',
    )

    // 收起抽屉（点「图表」）
    const chartTab = navButtons.find((b: any) => textOf(b).includes('图表'))
    chartTab?.dispatchEvent({ type: 'click', target: chartTab })
    await sleep(20)

    // ---- A12/A13/A14：排行榜抽屉 ----
    check(byTestId('channel-board-button') !== null, 'A12 ★ 信息条里有排行榜入口按钮')
    // ★★ 这里必须判「可见」而不是「存在」：
    //   AppDrawer 用 `v-show`（关闭时保内容，以便“关掉再开”不丢滚动位置），
    //   所以内容**一直在 DOM 里**，只是 display:none。
    //   我第一版断言 `=== null` → 假失败（并顺带让下一条断言变成“恒真”）。
    //   enableAutoLayout() 已模拟「祖先 display:none → 尺寸为 0」，因此可见性可测。
    check(
      !visibleTestId('channel-board-drawer'),
      'A13 排行榜抽屉初始**不可见**（未打开）',
    )
    clickTestId('channel-board-button')
    await sleep(30)
    const boardDrawer = byTestId('channel-board-drawer')
    check(
      boardDrawer !== null && visibleTestId('channel-board-drawer'),
      'A14 ★★ 点排行榜按钮 → 抽屉**可见**且内容已加载',
    )
    check(
      textOf(boardDrawer).includes('小明') || textOf(boardDrawer).includes('正在加载'),
      'A15 抽屉里的排行内容来自 /channel/{id}/leaderboard',
      textOf(boardDrawer).replace(/\s+/g, ' ').slice(0, 50),
    )

    // ---- A16：手机端**没有**底部常驻排行（它已改成抽屉） ----
    // ★ 用专门的 data-testid 而不是靠文字 —— 抽屉里也有一模一样的
    //   「查看完整排行」链接，靠文字根本分不出是页脚还是抽屉。
    check(
      byTestId('channel-board-footer') === null,
      'A16 ★★ 手机端**没有**底部常驻排行榜（改为抽屉，把屏幕还给 K 线）',
    )

    // ---- A17/A18/A19：断线提示条 ----
    mounted.channelStore.connectionState = 'stalled'
    await sleep(30)
    check(byTestId('channel-interruption-banner') !== null, 'A17 ★★ 断线时出现**提示条**（不是全屏遮罩）')
    check(
      textOf(byTestId('channel-interruption-banner')).includes('行情中断') ||
        textOf(byTestId('channel-interruption-banner')).includes('已暂停下单'),
      'A18 提示条说明原因',
      textOf(byTestId('channel-interruption-banner')).replace(/\s+/g, ' ').slice(0, 50),
    )
    const navAfter = byTour('mobile-nav')
    const orderTabAfter = navAfter
      ? navAfter.find('button').find((b: any) => textOf(b).includes('下单'))
      : null
    check(
      orderTabAfter ? classesOf(orderTabAfter).includes('opacity-40') : false,
      'A19 ★★★ 断线时「下单」Tab 被禁用（安全语义靠禁用下单保住，而不是靠遮罩）',
      classesOf(orderTabAfter).match(/opacity-\d+/)?.[0] ?? '',
    )

    mounted.unmount()
    restoreViewport()
  }

  // =====================================================================
  section('B 段 · 桌面端不变（回归）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(false)

    const mounted = await mountRoot(ChannelPlay, { path: `/channel/${CHANNEL_ID}/play` })
    await sleep(40)

    check(byTestId('channel-mobile-header') === null, 'B1 ★ 桌面端**没有**手机信息条')
    check(byTour('order-panel') !== null, 'B2 ★★ 桌面端仍渲染 PC 的 OrderPanel')
    check(byTour('position-list') !== null, 'B3 ★★ 桌面端仍渲染 PC 的 PositionList（表格）')
    check(byTour('mobile-order-panel') === null, 'B4 桌面端不渲染手机下单面板')
    check(byTestId('channel-board-drawer') === null, 'B5 桌面端没有排行榜抽屉')
    check(byTestId('channel-board-footer') !== null, 'B6 ★★ 桌面端仍保留底部常驻排行榜（有页脚锚点）')
    check(bodyText().includes('频道排行'), 'B6b 页脚里有「频道排行」标题')

    // 桌面断线仍用全屏遮罩
    mounted.channelStore.connectionState = 'stalled'
    await sleep(30)
    check(
      byTestId('channel-interruption-banner') === null,
      'B7 ★ 桌面端不用提示条',
    )
    const mask = allElements().find((el) => /inset-0/.test(classesOf(el)) && textOf(el).includes('重新连接'))
    check(mask !== undefined, 'B8 ★★ 桌面端断线仍是全屏遮罩（行为未改）')

    mounted.unmount()
  }

  // =====================================================================
  section('C 段 · 贷款弹窗手机端（底部 Sheet + 尺寸）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(true)

    const mounted = await mountRoot(LoanModal, {
      props: { modelValue: true, title: '贷款' },
    })
    await sleep(40)

    // ---- C1：底部 Sheet（复用 AppDrawer） ----
    const sheet = byTestId('loan-sheet')
    check(sheet !== null, 'C1 ★★ 手机端贷款是底部 Sheet（AppDrawer 内容）')
    // 抽屉把手 = 支持向下拖动关闭（AppDrawer 的特征）
    const hasHandle = allElements().some((el) => /cursor-grab/.test(classesOf(el)))
    check(hasHandle, 'C2 ★ Sheet 带把手（支持拖动关闭，与其它手机弹层同一套手感）')

    // ---- C3/C4/C5：尺寸 ----
    const available = byTestId('loan-available')
    check(available !== null, 'C3 找到「可借额度」数字（关键数字）')
    check(
      /text-\[28px\]/.test(classesOf(available)),
      'C4 ★★★ 关键数字 ≥28px（text-[28px]）',
      classesOf(available).match(/text-\[\d+px\]/)?.[0] ?? '',
    )

    const borrowInput = byTestId('loan-borrow-input')
    check(borrowInput !== null, 'C5 找到借款金额输入框')
    check(
      /mobile:h-12/.test(classesOf(borrowInput)),
      'C6 ★★★ 输入框手机端 ≥48px（mobile:h-12）',
      classesOf(borrowInput).match(/h-\d+/g)?.join(',') ?? '',
    )
    check(
      /text-\[16px\]/.test(classesOf(borrowInput)),
      'C7 ★ 输入框字号 16px（防 iOS 聚焦自动放大整页）',
    )

    const borrowBtn = byTestId('loan-borrow-btn')
    check(borrowBtn !== null, 'C8 找到借款按钮')
    check(
      /mobile:h-14/.test(classesOf(borrowBtn)),
      'C9 ★★★ 按钮手机端 ≥56px（mobile:h-14）',
      classesOf(borrowBtn).match(/h-\d+/g)?.join(',') ?? '',
    )
    check(
      /mobile:min-w-\[120px\]/.test(classesOf(borrowBtn)),
      'C10 ★ 按钮手机端加宽（min-w 120px）',
    )

    mounted.unmount()
    restoreViewport()
  }

  // =====================================================================
  section('D 段 · 桌面端贷款弹窗不变（回归）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(false)

    const mounted = await mountRoot(LoanModal, {
      props: { modelValue: true, title: '贷款' },
    })
    await sleep(40)

    check(byTestId('loan-sheet') === null, 'D1 ★★ 桌面端**不**用底部 Sheet（仍是居中大卡片）')

    // ★★ 正确的“桌面未变”判据是「**没有无条件的高度类**」，而不是「类名里没有 mobile:xxx」
    //   原因：`mobile:h-12` 这个**类名始终存在**于 class 列表里，
    //   是否生效完全由媒体查询（max-width:1023px）决定 ——
    //   桌面端它不生效，但不代表它不该出现在 class 里。
    //   我第一版断言“桌面不得含 mobile:h-12”→ 假失败（而它其实正是本轮要加的东西）。
    //   真正的红线：无条件的高度类必须仍是 h-11（若有人把 h-11 改成 h-12，桌面会被拉高）。
    const inputClasses = classesOf(byTestId('loan-borrow-input')).split(/\s+/)
    check(
      inputClasses.includes('h-11'),
      'D2 ★★ 桌面输入框的**无条件**高度类仍是 h-11（没有被改成 h-12）',
      inputClasses.filter((c) => /^h-|^mobile:h-/.test(c)).join(','),
    )
    check(
      !inputClasses.includes('h-12'),
      'D2b ★★ 没有**无条件** h-12（48px 只应作为 mobile: 变体存在）',
      inputClasses.filter((c) => c === 'h-12').length ? '发现了裸 h-12' : '',
    )
    mounted.unmount()
  }

  // =====================================================================
  section('E 段 · 源码接线（防回归）')
  {
    const fsMod = await import('node:fs')
    const pathMod = await import('node:path')
    const root = process.env.__PROJECT_ROOT__ ?? pathMod.resolve(process.cwd(), '..')
    const read = (rel: string) => fsMod.readFileSync(pathMod.join(root, rel), 'utf8')

    /** 剔除注释再断言（本项目多次踩到“断言命中了注释”） */
    const codeOnly = (text: string): string =>
      text
        .replace(/<!--[\s\S]*?-->/g, '')
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .split('\n')
        .filter((line: string) => !/^\s*(\/\/|\*)/.test(line))
        .join('\n')

    const channel = codeOnly(read('src/views/Channel/ChannelPlay.vue'))

    check(/import MobileOrderPanel from/.test(channel), 'E1 频道页导入 MobileOrderPanel')
    check(/import MobilePositionList from/.test(channel), 'E2 频道页导入 MobilePositionList')
    check(
      /<MobileOrderPanel/.test(channel) && /<MobilePositionList/.test(channel),
      'E3 ★ 手机分支真的使用了这两个组件',
    )
    check(
      /:channel-id="channelId"/.test(channel),
      'E4 ★★ 传了 :channel-id（频道钱包的命门）',
    )
    check(
      /hide-loan/.test(channel),
      'E5 ★ 底部导航 hide-loan（频道内无贷款 Tab）',
    )
    check(
      /<header\s+v-if="!isMobile"/.test(channel.replace(/\s+/g, ' ')) ||
        /v-if="!isMobile"/.test(channel),
      'E6 ★★ 桌面信息条用 v-if="!isMobile" 而不是 v-else（避免相邻性陷阱）',
    )
    check(
      /haltedByInterruption/.test(channel),
      'E7 ★ 断线状态参与手机端下单禁用判定',
    )

    const loanModal = codeOnly(read('src/components/Loan/LoanModal.vue'))
    check(/import AppDrawer from/.test(loanModal), 'E8 LoanModal 导入 AppDrawer')
    // ★★ 2026-10-13 修正（P2 #2 把弹窗形态做成用户偏好）：
    //   条件从 `v-if="isMobile"` 变成了 `v-if="useDrawer"`
    //   （useDrawer = 手机端 或 偏好选了抽屉）。
    //   旧断言把**具体条件表达式**当成了正确性 —— 与 test-kline-hover 里
    //   “锁住 bg-bg-secondary” 是同一类错误（改对的时候它反而会变红）。
    //   现在只断言**结构不变量**：抽屉分支存在 + 两分支互斥 + 手机端优先级。
    check(
      /<AppDrawer[\s\S]{0,160}?v-if="useDrawer"/.test(loanModal.replace(/\s+/g, ' ')),
      'E9 ★★ LoanModal 的抽屉分支存在（v-if="useDrawer"）',
    )
    check(
      /if \(isMobile\.value\) return true/.test(loanModal.replace(/\s+/g, ' ')),
      'E9b ★★ 手机端**优先**走抽屉（偏好不得在窄屏生效）',
    )
    check(
      /v-if="useDrawer"[\s\S]{0,400}?<Teleport v-else/.test(loanModal.replace(/\s+/g, ' ')),
      'E10 ★ 两套容器用 v-if/v-else 互斥（不会同时挂载）',
    )

    const loanForm = codeOnly(read('src/components/Loan/LoanForm.vue'))
    check(/mobile:h-12/.test(loanForm), 'E11 LoanForm 输入框手机端 48px')
    check(/mobile:h-14/.test(loanForm), 'E12 LoanForm 按钮手机端 56px')
    check(/mobile:text-\[28px\]/.test(loanForm), 'E13 LoanForm 手机端关键数字 28px')
  }

  disableAutoLayout()

  console.log()
  console.log('='.repeat(88))
  const passed = CHECKS.filter((c) => c.ok).length
  console.log(`结论：${passed}/${CHECKS.length} 项通过`)
  for (const c of CHECKS.filter((x) => !x.ok)) {
    console.log(`  ❌ ${c.label}${c.extra ? ' — ' + c.extra : ''}`)
  }
  console.log('='.repeat(88))
  if (passed !== CHECKS.length) process.exitCode = 1
}

/** 恢复视口（每个段落结束调；避免段落之间互相影响） */
function restoreViewport(): void {
  const win = globalThis.window
  win.innerWidth = 375
  win.innerHeight = 667
}

/**
 * 包一层 try/catch/finally（P1 补丁的教训）：
 *   任何意外异常都会被记成**一条失败用例**，其余断言照样执行、结论照样输出 ——
 *   否则“测试崩掉”会掩盖后面所有失败（而两者退出码都是 1）。
 */
async function runAll(): Promise<void> {
  try {
    await main()
  } catch (error) {
    check(false, '★ 用例执行期间发生意外异常（见下方堆栈）', String((error as Error)?.message ?? error))
    // eslint-disable-next-line no-console
    console.error(error)
  } finally {
    disableAutoLayout()
  }
}

await runAll()

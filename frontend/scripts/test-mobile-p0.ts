// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-mobile-p0.ts
 * 用途: 【P0】手机端特化的行为测试 —— 引导 / 下单面板 / 持仓卡片 / 振动。
 *
 * ★★ 覆盖用户点名的三条关键断言
 *   1) 手机端不渲染 PC 组件（`v-if` 分支正确）
 *   2) 按钮尺寸 ≥ 44px
 *   3) 引导步骤手机版 ≠ PC 版
 *   另加：左滑平仓手势真的能触发平仓请求、振动只在两处触发且开关可关。
 *
 * ★ 测试层次：真实组件 + 真实 store + 假 HTTP 层（与既有测试同一套基建）
 *   · 真实 MobileOrderPanel / MobilePositionCard / MobilePositionList / MobileBottomNav
 *   · 真实 stores/tour.ts（含手机/PC 两套步骤的分支）
 *   · 真实 utils/haptics / utils/prefs / utils/orderMath
 *   替身：`@/utils/request`、`element-plus`。
 *
 * ★★ 关于 `isMobile`：测试里如何把环境切成手机
 *   `useMobileLayout` 读 `window.matchMedia(...)`。dom-shim 默认返回 `matches:false`（桌面）。
 *   因此本测试在需要手机环境时**覆写 `window.matchMedia`** 让它返回 `matches:true` ——
 *   这正是真实浏览器在 375px 宽下的行为，不是“为了让测试通过而打的补丁”。
 *   ⚠️ `isMobile` 是**模块级单例**，所以每个用例开头都要**显式**设置环境，
 *      不能依赖上一个用例留下的值（否则用例顺序一变结论就变）。
 *
 * ★ 分段
 *   A 引导：两套步骤集、手机端步骤的抽屉声明、完成标记分开记
 *   B 下单面板：尺寸达标、底部主按钮常驻、下单请求真的带上 channel_id
 *   C 持仓卡片：卡片式渲染、大字号浮盈、**左滑平仓**
 *   D 振动：只在两处、开关可关、无能力时不崩
 *   E 接线（源码级）：Home 的 v-if 分支、PC 组件不被手机端引用
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import MobileOrderPanel from '../src/components/Mobile/MobileOrderPanel.vue'
import MobilePositionCard from '../src/components/Mobile/MobilePositionCard.vue'
import MobilePositionList from '../src/components/Mobile/MobilePositionList.vue'
import MobileBottomNav from '../src/components/common/MobileBottomNav.vue'
import { MOBILE_TOUR_STEPS, TOUR_STEPS } from '../src/components/Tour/steps'
import { usePositionStore, useTourStore, useUserStore } from '../src/stores'
import { setHapticsEnabled, uiPrefs } from '../src/utils/prefs'
import {
  LIQUIDATION_VIBRATION_MS,
  ROOFTOP_VIBRATION_PATTERN,
  vibrate,
  vibrateLiquidation,
  vibrateRooftop,
} from '../src/utils/haptics'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import {
  messages,
  registerElementPlusStubs,
  resetElementStub,
} from './test-stub-element-plus'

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
// 环境：把 matchMedia 切成「手机」或「桌面」
// ===========================================================================
const REAL_MATCH_MEDIA = globalThis.window?.matchMedia

/**
 * 当前是否窄屏（真实 MediaQueryList 的 `matches` 是**活 getter**，这里必须一样）。
 *
 * ★★ 为什么不能每次调用 matchMedia 都返回一个新对象（我第一版就这么写的，结果假失败）
 *   真实浏览器里 `MediaQueryList.matches` 是**实时属性**：屏幕一变，同一个对象的
 *   matches 也跟着变（且 change 事件翻在它身上）。
 *   而 `useMobileLayout.register()` 会把**第一次拿到的那个对象**存起来，
 *   之后（已注册时）直接读它的 `.matches`。
 *   若桩每次返回新对象（matches 写死），那个旧对象的 matches 永远是 false ——
 *   于是测试里怎么改尺寸，isMobile 都是 false（而我一开始怀疑是产品代码的 bug）。
 *   改成「同一个对象 + 活 getter」后，桩的语义就与浏览器一致了。
 */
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

/** 设定当前是手机（375×667）还是桌面（1280×800） */
function setViewport(isMobile: boolean): void {
  viewportIsMobile = isMobile
  const win = globalThis.window
  win.innerWidth = isMobile ? 375 : 1280
  win.innerHeight = isMobile ? 667 : 800
  // useMobileLayout 查的是 (max-width: 1023px)；本测试环境只关心“是不是窄屏”
  win.matchMedia = () => sharedMediaQueryList
}

function restoreViewport(): void {
  if (REAL_MATCH_MEDIA) globalThis.window.matchMedia = REAL_MATCH_MEDIA
}

/**
 * 确保有活跃的 Pinia（在无组件上下文里用 store 前必须调）。
 *
 * ★★ 为什么必须在每个“裸用 store”的段落开头调：
 *   `useXxxStore()` 靠 `getActivePinia()` 找实例。在组件里由 `app.use(pinia)`
 *   自动设置；但在测试的前后文里没有组件，第一个用例之前就是“无活跃 Pinia”，
 *   直接报 `getActivePinia() was called but there was no active Pinia`。
 *   ⚠️ 不能在文件顶层调一次就算了：mount() 里每次都会 `createPinia()` 并
 *      重新 `setActivePinia()`，所以后续段落要用的是**它们自己**的实例。
 */
function ensurePinia(): void {
  setActivePinia(createPinia())
}

// ===========================================================================
// 假后端
// ===========================================================================
const server = {
  balance: 100000,
  positions: [] as any[],
}

function makePosition(overrides: Record<string, unknown> = {}): any {
  return {
    id: 1,
    user_id: 1,
    channel_id: null,
    symbol: 'MAT',
    side: 'long',
    quantity: 100,
    entry_price: 8,
    leverage: 10,
    margin: 80,
    maintenance_margin_rate: 0.0025,
    status: 'open',
    opened_at: '2026-10-11T00:00:00Z',
    closed_at: null,
    current_price: 8.4,
    unrealized_pnl: 40,
    roe: 0.5,
    notional: 840,
    ...overrides,
  }
}

function installRoutes(): void {
  setRoute('GET', '/position/list', () => ({
    items: server.positions,
    count: server.positions.length,
    total_margin: 80,
    total_unrealized_pnl: 40,
    balance: server.balance,
    account_equity: server.balance + 80 + 40,
    margin_ratio: 0.05,
  }))
  setRoute('GET', '/trade/rules', () => ({
    leverage_min: 0,
    leverage_max: 1000,
    balance: server.balance,
    pure_capital: server.balance,
    total_debt: 0,
    floating_pnl: 40,
    fee_rate: 0.0001,
    maintenance_margins: [],
    zero_leverage_effective: 1,
    min_quantity: 1,
    limit_order_ttl_s: 180,
    leverage_tiers: [],
  }))
  setRoute('GET', '/trade/orders', () => ({ items: [], meta: { total: 0 } }))
  setRoute('POST', '/trade/order', (call) => {
    const body = call.data as any
    server.positions = [makePosition({ id: 2 })]
    return {
      order_id: 1,
      symbol: body.symbol,
      side: body.side,
      type: body.type,
      status: 'filled',
      price: 8,
      quantity: body.quantity,
      leverage: body.leverage,
      effective_leverage: 1,
      margin: 80,
      fee: 0.008,
      required: 80.008,
      is_filled: true,
      position_id: 2,
      trade_id: 1,
    }
  })
  setRoute('POST', '/trade/close', (call) => {
    const body = call.data as any
    server.positions = []
    return {
      position_id: body.position_id,
      symbol: 'MAT',
      side: 'long',
      quantity: 100,
      open_price: 8,
      close_price: 8.4,
      pnl: 40,
      fee: 0.84,
      released_margin: 80,
      remaining_quantity: 0,
      is_full_close: true,
      reason: 'manual',
    }
  })
}

// ===========================================================================
// 挂载工具
// ===========================================================================
async function mount(component: any, options: { props?: Record<string, unknown>; prepare?: () => void } = {}) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const userStore = useUserStore()
  userStore.setProfile({
    id: 1,
    username: 'tester',
    balance: server.balance,
    is_director: false,
    is_super_director: false,
  } as any)

  options.prepare?.()

  const app = createApp(component, options.props ?? {})
  app.use(pinia)
  // ★ 注册 Element Plus 组件桩（真实构建里由 unplugin-vue-components 全局注册）。
  //   不注册的话 LeverageSlider 里的 <el-slider> 无法解析，
  //   下单面板会以一个未知标签渲染（表单失真）。
  registerElementPlusStubs(app)
  // ⚠️ router-link 需要 router（下单面板的“游客提示”里有 login 链接）
  const { createMemoryHistory, createRouter } = await import('vue-router')
  app.use(
    createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: { template: '<div />' } }, { path: '/login', component: { template: '<div />' } }],
    }),
  )
  app.mount(container)
  await sleep(0)

  return {
    container,
    app,
    userStore,
    positionStore: usePositionStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 收集元素（含 Teleport 到 body 的内容）。只看**元素**，跳过注释/文本节点 */
function collect(root: any, out: any[] = []): any[] {
  for (const child of root.childNodes ?? []) {
    if (child.nodeType !== 1) continue
    out.push(child)
    collect(child, out)
  }
  return out
}

/** 按标签名找（dom-shim 的 find 支持单标签名） */
function findByTag(root: any, tag: string): any[] {
  return root.find(tag)
}

/** 元素的 class 串 */
function classesOf(el: any): string {
  return el.getAttribute('class') ?? ''
}

/** 文本（含所有后代） */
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
  visit(el)
  return parts.join(' ')
}

/** 找按钮（按文本包含） */
function findButton(root: any, text: string): any | null {
  return findByTag(root, 'button').find((b: any) => textOf(b).includes(text)) ?? null
}

/** 模拟触摸事件（dom-shim 的 dispatchEvent 会把 type 与参数交给监听器） */
function touch(type: string, x: number, y: number): unknown {
  return {
    type,
    touches: type === 'touchend' ? [] : [{ clientX: x, clientY: y }],
    preventDefault: () => {},
    stopPropagation: () => {},
  }
}
async function dispatchTouch(el: any, type: string, x: number, y: number): Promise<void> {
  el.dispatchEvent(touch(type, x, y))
  await sleep(0)
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 引导：手机版 ≠ PC 版（用户点名的第 3 条）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()

    // ---- A1~A3：两套步骤集的**静态**差异 ----
    const pcKeys = TOUR_STEPS.map((s) => s.key)
    const mobileKeys = MOBILE_TOUR_STEPS.map((s) => s.key)
    const pcTargets = TOUR_STEPS.map((s) => s.target).filter(Boolean) as string[]
    const mobileTargets = MOBILE_TOUR_STEPS.map((s) => s.target).filter(Boolean) as string[]

    // ★ 判据用「**目标集合不同**」而不是「步骤数不同」：
    //   两套当前都是 9 步（刚好巧合；历史上也曾都是 8 步），拿数量当判据会得出“它们一样”的错结论；
    //   真正该断言的是“手机上高亮的元素与 PC **不是同一批**”。
    const onlyPc = pcTargets.filter((t) => !mobileTargets.includes(t))
    const onlyMobile = mobileTargets.filter((t) => !pcTargets.includes(t))
    check(
      onlyPc.length > 0 && onlyMobile.length > 0,
      'A1 ★★ 手机步骤集 ≠ PC 步骤集（目标集合双向不同）',
      `仅 PC: ${onlyPc.length} 个 / 仅手机: ${onlyMobile.length} 个`,
    )
    check(
      mobileKeys.every((k) => !pcKeys.includes(k)),
      'A2 ★ 手机步骤的 key 与 PC **完全不重名**（否则“哪一步被跳过”无法判断）',
    )
    check(
      !mobileTargets.includes('[data-tour="class-symbols"]'),
      'A3 ★ 手机步骤**不含** PC 独有的 target（班级分组）',
    )
    check(
      !mobileTargets.includes('[data-tour="account-summary"]'),
      'A4 ★ 手机步骤**不含** PC 独有的 target（四格账户摘要）',
    )
    check(
      mobileTargets.includes('[data-tour="mobile-nav"]'),
      'A5 手机步骤高亮底部导航（PC 没有这一步）',
    )

    // ---- A6：声明抽屉的步骤数（否则那几步会被跳过） ----
    const paneSteps = MOBILE_TOUR_STEPS.filter((s) => s.mobilePane)
    check(
      paneSteps.length === 3,
      'A6 ★ 3 个手机步骤声明了要打开的抽屉（行情/下单/持仓）',
      paneSteps.map((s) => s.mobilePane).join(','),
    )
    check(
      paneSteps.map((s) => s.mobilePane).join(',') === 'market,order,positions',
      'A7 抽屉顺序：行情 → 下单 → 持仓',
    )

    // ---- A8~A10：store 层按宽窄切换 ----
    ensurePinia()
    setViewport(false)
    const tourStore = useTourStore()
    // ★ 触发 register()，让 isMobileState 取到 matchMedia 的真实值
    tourStore.start(true)
    await sleep(0)
    check(tourStore.variant === 'desktop', 'A8 桌面环境 → 步骤集变体为 desktop', tourStore.variant)
    check(
      tourStore.total === TOUR_STEPS.length,
      'A9 桌面环境用 PC 的步骤数',
      String(tourStore.total),
    )
    tourStore.skip()

    setViewport(true)
    tourStore.start(true)
    await sleep(0)
    check(tourStore.variant === 'mobile', 'A10 ★ 手机环境 → 步骤集变体为 mobile', tourStore.variant)
    check(
      tourStore.total === MOBILE_TOUR_STEPS.length,
      'A11 ★ 手机环境用手机的步骤数',
      String(tourStore.total),
    )
    check(
      tourStore.paneRequest === null,
      'A12 start() 会清掉上一次的抽屉请求（避免残留导致抽屉莫名打开）',
    )

    // ---- A13~A15：完成标记分开记（换设备/横竖屏不该互相影响） ----
    //
    // ⚠️ 先把**两个**标记都清干净再验：
    //   上面的 A8 段落里在桌面环境调过 skip()，那已经写入了 PC 标记 ——
    //   不清的话，A15 会因为“PC 标记本来就被写过”而假失败
    //   （我第一版就是这样，看起来像产品 bug，其实是测试没把前提摆干净）。
    //   `clearDone()` 会按**当前变体**清，因此要分别在两个环境下各调一次。
    setViewport(false)
    tourStore.clearDone()
    setViewport(true)
    tourStore.clearDone()
    check(uiPrefs.value.mobileTourDone === false, 'A13 手机端标记已清（前置条件）')

    tourStore.start(true)
    await sleep(0)
    tourStore.finish()
    check(uiPrefs.value.mobileTourDone === true, 'A14 ★ 手机端走完 → 写**手机**标记')
    check(tourStore.isDone() === true, 'A15 手机端已完成后 isDone() 为真')

    setViewport(false)
    check(
      tourStore.isDone() === false,
      'A16 ★★ 切到桌面后 isDone() 为假（PC 引导**不会**被手机的完成标记压掉）',
    )

    // ---- A17：手机端重播时会重新开始 ----
    setViewport(true)
    tourStore.start(true)
    await sleep(0)
    check(tourStore.active === true && tourStore.index === 0, 'A17 手机端重播从第 1 步开始')
    tourStore.skip()

    restoreViewport()
  }

  // =====================================================================
  section('B 段 · 手机端下单面板：尺寸达标 + 底部主按钮常驻')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    server.balance = 100000
    server.positions = []
    setViewport(true)

    const { container, positionStore, unmount } = await mount(MobileOrderPanel, {
      props: { defaultSymbol: 'MAT' },
    })
    await sleep(0)

    // ---- B1：容器带引导目标属性（tour 依赖它） ----
    const root = container.find('div')[0]
    check(
      collect(container).some((el) => el.getAttribute('data-tour') === 'mobile-order-panel'),
      'B1 面板带 data-tour="mobile-order-panel"（手机引导要用它）',
    )

    // ---- B2：输入框（**只看产品自己的**，排除组件库桩） ----
    //
    // ⚠️ 不能把 diff 里所有 input 都拿来断言：
    //    LeverageSlider 内部的 <el-slider>/<el-input-number> 在测试里是**桩组件**
    //    （渲染成原生 input），它们的尺寸不是本轮的交付物。
    //    按 id 只取产品表单的控件，断言才指向真正要负责的东西。
    const productInputIds = ['m-order-symbol', 'm-order-qty']
    const productInputs = productInputIds
      .map((id) => findByIdSuffix(container, id))
      .filter(Boolean)
    check(productInputs.length === 2, 'B2 找到品种选择与数量输入', String(productInputs.length))
    check(
      productInputs.every((el) => /h-12/.test(classesOf(el))),
      'B3 ★ 两个输入控件都是 h-12（48px ≥ 用户要求的 48px）',
      productInputs.map((el) => (classesOf(el).match(/h-\d+/) ?? ['?'])[0]).join(','),
    )

    // ---- B4：快捷按钮 ≥44px（min-h-touch） ----
    const quickBtns = ['最小', '一半', '最大']
      .map((t) => findButton(container, t))
      .filter(Boolean)
    check(quickBtns.length === 3, 'B4 三个快捷按钮（最小/一半/最大）都在', String(quickBtns.length))
    check(
      quickBtns.every((b) => /min-h-touch/.test(classesOf(b))),
      'B5 ★ 快捷按钮 ≥44px（min-h-touch），防误触',
    )

    // ---- B6/B7：主操作按钮：大尺寸 + 底部常驻 ----
    const buyBtn = findButton(container, '买入')
    const sellBtn = findButton(container, '卖出')
    check(buyBtn !== null && sellBtn !== null, 'B6 买入/卖出主按钮都在')
    check(
      /h-14/.test(classesOf(buyBtn)) && /h-14/.test(classesOf(sellBtn)),
      'B7 ★ 主按钮 56px（h-14 ≥ 44px）',
    )
    // 主按钮必须与滚动区**平级**（不在 overflow-y-auto 内部）
    const scrollArea = collect(container).find((el) => /overflow-y-auto/.test(classesOf(el)))
    const insideScroll = scrollArea ? collect(scrollArea).includes(buyBtn) : false
    check(!insideScroll, 'B8 ★★ 主按钮**不在**滚动区内（底部常驻，不随内容滚动）')

    // ---- B9：关键数字 ≥20px ----
    const bigNumbers = collect(container).filter((el) => /text-num-md|text-num-lg/.test(classesOf(el)))
    check(bigNumbers.length >= 2, 'B9 ★ 关键数字用 ≥20px 令牌（当前价 / 合计需要）', String(bigNumbers.length))

    // ---- B10~B12：下单 → 请求体正确 ----
    calls.length = 0
    const qtyInput = findByIdSuffix(container, 'm-order-qty')
    check(qtyInput !== null, 'B10 找到数量输入框')
    if (qtyInput) {
      qtyInput.value = '5'
      qtyInput.dispatchEvent({ type: 'input', target: qtyInput })
      await sleep(0)
    }
    if (buyBtn) {
      buyBtn.dispatchEvent({ type: 'click', target: buyBtn })
      await sleep(10)
    }
    const orderCall = calls.find((c) => c.path === '/trade/order')
    check(orderCall !== undefined, 'B11 点「买入」→ 发出了下单请求')
    check((orderCall?.data as any)?.side === 'buy', 'B12 方向为 buy', String((orderCall?.data as any)?.side))
    check(
      (orderCall?.data as any)?.quantity === 5,
      'B13 数量正确解析为数字 5（走 parseNumberInput，不是字符串拼接）',
      JSON.stringify((orderCall?.data as any)?.quantity),
    )
    check(
      (orderCall?.data as any)?.channel_id === undefined,
      'B14 ★ 未传 channelId → 请求体**不含** channel_id（Mode A 行为不变）',
    )

    // ---- B15：成功提示 ----
    check(
      messages.some((m) => m.kind === 'success' && m.text.includes('已成交')),
      'B15 下单成功给出提示（不静默）',
      messages.map((m) => `${m.kind}:${m.text}`).join(' | ').slice(0, 90),
    )

    // ---- B16：positionStore 状态被刷新 ----
    check(positionStore.positions.length === 1, 'B16 下单后持仓被刷新', String(positionStore.positions.length))

    unmount()
    restoreViewport()
  }

  // =====================================================================
  section('C 段 · 手机端持仓列表：卡片 + 大字号 + 左滑平仓')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    server.balance = 100000
    server.positions = [makePosition({ id: 7 })]
    setViewport(true)

    const { container, positionStore, unmount } = await mount(MobilePositionList)
    // 让 store 拿到持仓
    await positionStore.fetchPositions()
    await sleep(10)

    // ---- C1：容器带引导属性 ----
    check(
      collect(container).some((el) => el.getAttribute('data-tour') === 'mobile-position-list'),
      'C1 列表带 data-tour="mobile-position-list"',
    )

    // ---- C2/C3：每笔一个卡片 ----
    const cards = collect(container).filter((el) => /rounded-card/.test(classesOf(el)) && /overflow-hidden/.test(classesOf(el)))
    check(cards.length === 1, 'C2 一笔持仓 → 一个卡片（不是表格行）', String(cards.length))

    // ---- C4：浮盈用 ≥20px ----
    const pnlEls = collect(container).filter((el) => /text-num-md/.test(classesOf(el)))
    check(pnlEls.length >= 1, 'C3 ★ 卡片上的浮盈亏用 ≥20px 字号', String(pnlEls.length))

    // ---- C5：有手势提示（可发现性） ----
    check(textOf(container).includes('左滑'), 'C4 卡片上有「左滑平仓」提示（手势可发现性）')

    // ---- C6：默认不露出操作（平移为 0） ----
    const slider = collect(container).find((el) => /transition-transform/.test(classesOf(el)))
    check(slider !== undefined, 'C5 找到可平移的卡片主体')
    /**
     * 读卡片当前的 translateX。
     *
     * ★ 必须读 `el.style.transform`（Vue 就是这样写样式的），**不能**只读
     *   `getAttribute('style')` —— dom-shim 里 `style.transform = ...` 直接写在
     *   style 对象上，不会同步回 attributes（我第一版只读 attribute，
     *   于是永远得到 '0'，看起来像“手势没生效”）。
     *   两种读法都容错一下，以后桩改了也不会假失败。
     */
    const translateOf = (el: any): string => {
      const fromStyle = String(el.style?.transform ?? '')
      const fromAttr = String(el.getAttribute('style') ?? '')
      const fromCssText = String(el.style?.cssText ?? '')
      const found = `${fromStyle} ${fromAttr} ${fromCssText}`.match(/translateX\(([-\d.]+)px\)/)
      return found ? found[1] : '0'
    }
    check(slider && translateOf(slider) === '0', 'C6 初始位移为 0（操作未露出）', slider ? translateOf(slider) : '-')

    // ---- C7~C9：左滑手势 ----
    if (slider) {
      await dispatchTouch(slider, 'touchstart', 300, 100)
      await dispatchTouch(slider, 'touchmove', 200, 102) // 横向 -100px
      await dispatchTouch(slider, 'touchend', 200, 102)
      await sleep(20)
      check(
        translateOf(slider) === '-88',
        'C7 ★★ 左滑 100px → 卡片吸附到「露出操作」（-88px）',
        translateOf(slider),
      )
    }

    // ---- C8：纵向滑动不应触发（否则列表滚不动） ----
    if (slider) {
      // 先收起
      await dispatchTouch(slider, 'touchstart', 300, 100)
      await dispatchTouch(slider, 'touchmove', 295, 200) // 纵向 100px、横向 5px
      await dispatchTouch(slider, 'touchend', 295, 200)
      await sleep(20)
      check(
        translateOf(slider) === '-88',
        'C8 ★ 纵向滑动**不改变**卡片位移（纵向留给列表滚动）',
        translateOf(slider),
      )
    }

    // ---- C9~C11：点平仓 → 弹确认 → 发请求 ----
    calls.length = 0
    const closeBtn = findButton(container, '平仓')
    check(closeBtn !== null, 'C9 找到平仓按钮（露出在卡片下面）')
    // element-plus 桩的 confirm 需要被“确认”：桩里会记录 calls 并自动 resolve
    if (closeBtn) {
      closeBtn.dispatchEvent({ type: 'click', target: closeBtn })
      await sleep(30)
    }
    check(
      calls.some((c) => c.path === '/trade/close'),
      'C10 ★★ 点平仓（确认后）→ 真的发出了平仓请求',
      calls.map((c) => c.path).join(', ') || '（无请求）',
    )
    check(messages.some((m) => m.text.includes('平仓')), 'C11 有平仓结果提示（不静默）')

    // ---- C12：一键全平按钮 ≥44px ----
    const closeAllBtn = findButton(container, '一键全平')
    check(closeAllBtn !== null && /min-h-touch/.test(classesOf(closeAllBtn)), 'C12 一键全平 ≥44px')

    unmount()
    restoreViewport()
  }

  // =====================================================================
  section('D 段 · 振动反馈：只做两处，且开关能关')
  {
    // ---- D1/D2：常量就是用户指定的值 ----
    check(LIQUIDATION_VIBRATION_MS === 200, 'D1 强平振动 = 200ms（用户指定）', String(LIQUIDATION_VIBRATION_MS))
    check(
      ROOFTOP_VIBRATION_PATTERN.join(',') === '100,100,100,100,200',
      'D2 上天台振动 = [100,100,100,100,200]（用户指定）',
      ROOFTOP_VIBRATION_PATTERN.join(','),
    )

    // ---- D3：注入假的 navigator.vibrate ----
    const recorded: Array<number | number[]> = []
    const originalVibrate = (globalThis.navigator as any).vibrate
    ;(globalThis.navigator as any).vibrate = (pattern: number | number[]) => {
      recorded.push(pattern)
      return true
    }
    ;(globalThis.window as any).navigator.vibrate = (globalThis.navigator as any).vibrate

    setHapticsEnabled(true)
    recorded.length = 0
    check(vibrateLiquidation() === true, 'D3 开关开 + 有 API → 强平振动返回 true')
    check(recorded.length === 1 && recorded[0] === 200, 'D4 ★ 实际调用 navigator.vibrate(200)', JSON.stringify(recorded))

    recorded.length = 0
    vibrateRooftop()
    check(
      JSON.stringify(recorded[0]) === JSON.stringify([100, 100, 100, 100, 200]),
      'D5 ★ 上天台调用心跳式节奏',
      JSON.stringify(recorded[0]),
    )
    check(recorded.length === 1, 'D6 上天台只调一次（不是循环震）', String(recorded.length))

    // ---- D7：开关关掉 → 不调用 ----
    setHapticsEnabled(false)
    recorded.length = 0
    check(vibrateLiquidation() === false, 'D7 开关关 → 返回 false')
    vibrateRooftop()
    check(recorded.length === 0, 'D8 ★★ 开关关掉后**一次都没调用** vibrate', String(recorded.length))

    // ---- D9：没有 API 时不崩（iOS / 桌面浏览器） ----
    delete (globalThis.navigator as any).vibrate
    delete (globalThis.window as any).navigator.vibrate
    setHapticsEnabled(true)
    let threw = false
    try {
      vibrateLiquidation()
      vibrateRooftop()
    } catch {
      threw = true
    }
    check(!threw, 'D9 ★ 没有 Vibration API 时不抛异常（iOS Safari / 桌面）')

    // ---- D10：API 抛异常时也不崩 ----
    ;(globalThis.navigator as any).vibrate = () => {
      throw new Error('Feature-Policy 拦截')
    }
    ;(globalThis.window as any).navigator.vibrate = (globalThis.navigator as any).vibrate
    threw = false
    let result = true
    try {
      result = vibrateLiquidation()
    } catch {
      threw = true
    }
    check(!threw && result === false, 'D10 API 自身抛异常时被 try/catch 兜住（返回 false）')

    // ---- D11：开关是持久化的（写进 localStorage） ----
    setHapticsEnabled(true)
    check(uiPrefs.value.hapticsEnabled === true, 'D11 开关状态写在响应式 prefs 里（界面能立即反映）')

    // 还原
    if (originalVibrate) {
      ;(globalThis.navigator as any).vibrate = originalVibrate
      ;(globalThis.window as any).navigator.vibrate = originalVibrate
    } else {
      delete (globalThis.navigator as any).vibrate
    }
    setHapticsEnabled(true)
  }

  // =====================================================================
  section('E 段 · 接线（源码级）：v-if 分支 + 两处振动调用')
  {
    const fsMod = await import('node:fs')
    const pathMod = await import('node:path')
    const root = process.env.__PROJECT_ROOT__ ?? pathMod.resolve(process.cwd(), '..')
    const read = (rel: string) => fsMod.readFileSync(pathMod.join(root, rel), 'utf8')

    // ---- 剔除注释再断言（本项目多次踩到“断言命中了注释”） ----
    const codeOnly = (text: string): string =>
      text
        .replace(/<!--[\s\S]*?-->/g, '')
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .split('\n')
        .filter((line: string) => !/^\s*(\/\/|\*)/.test(line))
        .join('\n')

    const home = read('src/views/Home.vue')
    const homeCode = codeOnly(home)

    // ---- E1~E3：v-if 分支（用户点名的第 1 条） ----
    check(/v-if="isDesktop"/.test(homeCode), 'E1 桌面分支用 v-if="isDesktop"')
    check(/v-if="isMobile"/.test(homeCode), 'E2 手机分支用 v-if="isMobile"')
    check(
      !/mobile:hidden|max-lg:hidden/.test(homeCode),
      'E3 ★ 不用 CSS 隐藏来切换两套布局（否则会挂载两份图表/两条 WS）',
    )

    // ---- E4~E7：手机分支用 Mobile* 组件，PC 分支用旧组件 ----
    // 取出两个分支的文本，分别断言（避免“任意一处有就行”的松断言）
    const desktopPart = homeCode.split('v-if="isDesktop"')[1]?.split('v-if="isMobile"')[0] ?? ''
    const mobilePart = homeCode.split('v-if="isMobile"')[1] ?? ''
    check(/<OrderPanel[\s\S]{0,200}?\/>/.test(desktopPart), 'E4 桌面分支渲染 PC 的 OrderPanel')
    check(/<PositionList\b/.test(desktopPart), 'E5 桌面分支渲染 PC 的 PositionList')
    check(/<MobileOrderPanel/.test(mobilePart), 'E6 ★ 手机分支渲染 MobileOrderPanel')
    check(/<MobilePositionList/.test(mobilePart), 'E7 ★ 手机分支渲染 MobilePositionList')
    check(!/<MobileOrderPanel/.test(desktopPart), 'E8 ★ 桌面分支**不**渲染手机组件')
    check(!/<MobilePositionList/.test(desktopPart), 'E9 ★ 桌面分支**不**渲染手机列表')

    // ---- E10：PC 的两个组件文件**未被改动**（约束：不动 PC 端逻辑） ----
    const pcOrder = read('src/components/OrderPanel/OrderPanel.vue')
    const pcPos = read('src/components/Position/PositionList.vue')
    check(
      !/data-tour="mobile-/.test(pcOrder) && !/Mobile/.test(codeOnly(pcOrder)),
      'E10 PC 的 OrderPanel 未引入任何手机端逻辑',
    )
    check(
      !/data-tour="mobile-/.test(pcPos) && !/Mobile/.test(codeOnly(pcPos)),
      'E11 PC 的 PositionList 未引入任何手机端逻辑',
    )

    // ---- E12/E13：振动只接在两处 ----
    const liquidation = read('src/components/Liquidation/LiquidationModal.vue')
    const rooftop = read('src/components/Rooftop/RooftopScreen.vue')
    check(/vibrateLiquidation\(\)/.test(liquidation), 'E12 强平弹窗调 vibrateLiquidation')
    check(/vibrateRooftop\(\)/.test(rooftop), 'E13 上天台画调 vibrateRooftop')

    // 全仓扫描：除了这两个组件，没有别处调用振动（用户要求“只做这两处”）
    const walkAll = (dir: string, out: string[] = []): string[] => {
      for (const name of fsMod.readdirSync(dir)) {
        const p = pathMod.join(dir, name)
        if (fsMod.statSync(p).isDirectory()) walkAll(p, out)
        else if (/\.(vue|ts)$/.test(p)) out.push(p)
      }
      return out
    }
    const srcDir = pathMod.join(root, 'src')
    const callers = walkAll(srcDir).filter((p: string) => {
      const text = fsMod.readFileSync(p, 'utf8')
      // 只数“调用”，不数定义/注释
      return /vibrateLiquidation\(\)|vibrateRooftop\(\)/.test(codeOnly(text))
    })
    const callerNames = callers.map((p: string) => pathMod.relative(srcDir, p).replace(/\\/g, '/'))
    check(
      callerNames.filter((n: string) => n !== 'utils/haptics.ts').length === 2,
      'E14 ★★ 全仓只有 **2 个** 组件调用振动（用户要求“只做这两处”）',
      callerNames.join(', '),
    )
    check(
      !callerNames.some((n: string) => /OrderPanel|Trade|Dividend|News/.test(n)),
      'E15 下单/分红/新闻等高频场景**没有**振动（避免玩家立刻关掉这个功能）',
    )

    // ---- E16：设置开关存在且默认开 ----
    const profile = read('src/views/Auth/Profile.vue')
    check(/onToggleHaptics/.test(profile), 'E16 个人中心有振动开关')
    check(/UI_PREFS_DEFAULTS[\s\S]{0,120}hapticsEnabled: true/.test(read('src/utils/prefs.ts')), 'E17 振动默认**开启**')
  }

  // =====================================================================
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

/** 按 id 后缀找输入框（id 属性在 dom-shim 里是 attributes.id） */
function findByIdSuffix(root: any, id: string): any | null {
  return collect(root).find((el) => el.getAttribute('id') === id) ?? null
}

await main()

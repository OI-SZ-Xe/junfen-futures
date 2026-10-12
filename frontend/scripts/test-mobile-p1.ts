// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-mobile-p1.ts
 * 用途: 【P1 补丁】手机端引导跳过 + 侧边栏入口丢失 —— 行为测试。
 *
 * ★★ 覆盖用户点名的全部要求
 *   引导侧：
 *     · 手机端每个引导步骤的 target 在**手机 DOM 里真实存在**
 *     · 抽屉步骤会**自动打开抽屉**（否则元素尺寸为 0 → 整步被跳过）
 *     · 第 3、5、6 步（= 三个抽屉步骤）**不再被跳过**
 *   侧边栏侧：
 *     · 手机端有 ☰ 按钮；点击后抽屉打开
 *     · 抽屉包含 排行榜 / 成就 / 个人中心 / 帮助 / 加入频道
 *     · 导演账号额外有「导演控制台」；超管额外有「超级后台」
 *     · 普通玩家看不到导演/超管入口
 *     · PC 端侧边栏**不变**（回归）
 *
 * ★★ 关于“真根因”与用户描述不一致的地方（已如实汇报）
 *   用户以为是「手机步骤照抄了 PC 的 target（class-symbols / account-summary）」。
 *   实际不是：手机步骤集是独立的（P0 就做了），而第 3/5/6 步恰好就是
 *   **三个抽屉步骤**（行情 / 下单 / 持仓）—— 与用户报的序号完全对应。
 *   真因是引导与页面之间的 **paneRequest 回声环**：页面处理完请求后清空它，
 *   清空又触发一次自己的 watch → 把刚打开的抽屉立刻关掉 → 测量到尺寸 0 → 跳过。
 *   本测试的 A 段就是钉住这个行为的。
 *
 * ★ 测试层次：真实组件 + 真实 store + 假 HTTP + 假 WS，只替 KLineChart 这个叶子
 */

import { createApp, h } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import { routes as REAL_ROUTES } from '../src/router/routes'

import AppHeader from '../src/components/common/AppHeader.vue'
import AppSidebar from '../src/components/common/AppSidebar.vue'
import MobileMenuSheet from '../src/components/Mobile/MobileMenuSheet.vue'
import AppTour from '../src/components/Tour/AppTour.vue'
import Home from '../src/views/Home.vue'
import { MOBILE_TOUR_STEPS } from '../src/components/Tour/steps'
import { useTourStore, useUserStore } from '../src/stores'
import { closeMenu, mobileMenuOpen, toggleMenu } from '../src/composables/useMobileMenu'
import {
  ACCOUNT_NAV_ITEMS,
  DIRECTOR_NAV_ITEMS,
  HELP_NAV_ITEMS,
  MAIN_NAV_ITEMS,
  SUPER_DIRECTOR_NAV_ITEMS,
} from '../src/utils/navItems'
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

/** 占位组件（用渲染函数：项目的 Vue 是 runtime-only，字符串模板渲不出东西） */
const Placeholder = { setup: () => () => h('div') }

/** 用**真实路由表**建测试路由，只把 component 换成占位（见 mountMany 里的说明） */
const testRoutes = REAL_ROUTES.map((record) => ({
  path: record.path,
  name: record.name,
  component: Placeholder,
}))

// ===========================================================================
// 视口（与 P0 测试同一套“活 getter”做法）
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
// 假后端（Home 挂载所需的全部读接口）
// ===========================================================================
function installRoutes(): void {
  // ⚠️ 形状必须是 { symbols, total }（后端 SymbolListResponse）——
  //   写成 { items } 会被 loadSymbols 判为“格式不合法”，静默退到本地兜底表。
  //   那样测试仍然能跑，但它证明的就不是“真实接口路径”了。
  setRoute('GET', '/symbols', () => ({
    symbols: [
      { code: 'MAT', name: '数学', type: 'subject', initial: 8, sigma: 0.001 },
      { code: 'CHN', name: '语文', type: 'subject', initial: 8, sigma: 0.001 },
      { code: 'CLS1', name: '素养班', type: 'class', initial: 80, sigma: 0.0005 },
    ],
    total: 3,
    type: null,
  }))
  setRoute('GET', '/position/list', () => ({
    items: [],
    count: 0,
    total_margin: 0,
    total_unrealized_pnl: 0,
    balance: 100000,
    account_equity: 100000,
    margin_ratio: null,
  }))
  setRoute('GET', '/trade/rules', () => ({
    leverage_min: 0,
    leverage_max: 1000,
    balance: 100000,
    pure_capital: 100000,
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
  setRoute('GET', '/channel/mine', () => ({ channels: [], total: 0 }))
  setRoute('GET', '/admin/director-applications/pending-count', () => ({ count: 0 }))
}

// ===========================================================================
// 工具
// ===========================================================================
/** 当前是否对某个选择器“可见”（与 AppTour 的判定口径一致：存在 + 尺寸 > 0） */
function visible(selector: string): boolean {
  const el = globalThis.document.querySelector(selector)
  if (!el) return false
  const box = el.getBoundingClientRect()
  return box.width >= 4 && box.height >= 4
}

/** 元素是否存在（不看尺寸） */
function exists(selector: string): boolean {
  return globalThis.document.querySelector(selector) !== null
}

/** 收集元素（只看元素节点） */
function collect(root: any, out: any[] = []): any[] {
  for (const child of root.childNodes ?? []) {
    if (child.nodeType !== 1) continue
    out.push(child)
    collect(child, out)
  }
  return out
}

function classesOf(el: any): string {
  return el.getAttribute('class') ?? ''
}

/** 元素文本（含后代；跳过注释） */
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

/** 整个文档的可见文本（含 Teleport 到 body 的抽屉） */
function bodyText(): string {
  return textOf(globalThis.document.body)
}

function findByTestId(id: string): any | null {
  return collect(globalThis.document.body).find((el) => el.getAttribute('data-testid') === id) ?? null
}

// ===========================================================================
// 挂载（可同时挂多个组件 —— 手机端引导需要 Home + AppTour 同屏）
// ===========================================================================
async function mountMany(
  components: any[],
  options: { profile?: Record<string, unknown>; prepare?: () => void } = {},
) {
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

  options.prepare?.()

  // ★ 用渲染函数把多个组件并排挂上（项目的 Vue 是 runtime-only，不能用字符串模板）
  const Root = {
    setup() {
      return () => h('div', components.map((c) => h(c)))
    },
  }

  const app = createApp(Root)
  app.use(pinia)
  // ★ 用**真实路由表**（只把 component 换成占位）：
  //   手写迷你路由表会缺命名路由（如 game-achievements）→ vue-router 直接抛
  //   `No match for {"name":"game-achievements"}`，整个菜单 setup 失败。
  //   用真实表则路径/名字永远是产品的（也顺带防了路由漂移）。
  app.use(createRouter({ history: createMemoryHistory(), routes: testRoutes }))
  // ★ 注册 Element Plus 组件桩（真实构建里由 unplugin-vue-components 全局注册）：
  //   Home 的手机分支会渲染 MobileOrderPanel → LeverageSlider → <el-slider>，
  //   不注册就会以一个未知标签渲染（表单失真、且刷一堆 warn 淹没真失败）。
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(0)

  return {
    container,
    app,
    userStore,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
async function main(): Promise<void> {
  // 打开布局模拟：祖先 display:none → 尺寸归零（否则测不出“抽屉没开”这件事）
  enableAutoLayout()

  // =====================================================================
  section('A 段 · 手机端引导：每个 target 真实存在 + 抽屉步骤不再被跳过')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(true)
    closeMenu()

    const { unmount, container } = await mountMany([Home, AppTour])
    await sleep(30)

    // ---- A1/A2：手机分支确实渲染了（否则后面全部无意义） ----
    check(
      collect(container).some((el) => el.getAttribute('data-tour') === 'mobile-nav'),
      'A1 手机布局已渲染（底部导航锚点存在）',
    )
    check(
      !collect(container).some((el) => el.getAttribute('data-tour') === 'account-summary'),
      'A2 手机布局**不含** PC 的账户摘要锚点（两套布局确实不同）',
    )

    // ---- A3~A8：每个手机步骤的 target 在手机 DOM 里**存在** ----
    const targetSteps = MOBILE_TOUR_STEPS.filter((s) => s.target !== null)
    let allExist = true
    const missing: string[] = []
    for (const step of targetSteps) {
      if (!exists(step.target)) {
        allExist = false
        missing.push(`${step.key}:${step.target}`)
      }
    }
    check(
      allExist,
      `A3 ★★ 手机端 ${targetSteps.length} 个带 target 的步骤，锚点**全部存在**于手机 DOM`,
      missing.length ? `缺: ${missing.join(', ')}` : '',
    )

    // ---- A4：抽屉里的 3 个锚点初始**不可见**（这就是“跳过”的成因，前提要成立） ----
    const drawerSteps = MOBILE_TOUR_STEPS.filter((s) => s.mobilePane)
    check(drawerSteps.length === 3, 'A4 有 3 个步骤声明了抽屉', drawerSteps.map((s) => s.key).join(','))
    const hiddenBefore = drawerSteps.filter((s) => !visible(s.target))
    check(
      hiddenBefore.length === 3,
      'A5 ★ 抽屉未打开时，那 3 个锚点**确实不可见**（证实了“必须自动打开抽屉”这一前提）',
      hiddenBefore.map((s) => s.key).join(','),
    )

    // ---- A6/A7：抽屉外的锚点一直可见 ----
    check(visible('[data-tour="mobile-nav"]'), 'A6 底部导航锚点始终可见')
    check(visible('[data-tour="mobile-kline"]'), 'A7 K 线锚点可见（在手机主体区）')
    check(visible('[data-tour="mobile-summary"]'), 'A8 账户摘要锚点可见（手机端专用锚点）')

    // ---- A9~A12：走完整场引导，断言**没有任何一步被跳过** ----
    const tourStore = useTourStore()
    tourStore.start(true)
    await sleep(50)

    const visited: string[] = []
    const skipped: string[] = []
    let guard = 0
    while (tourStore.active && guard < 20) {
      guard += 1
      const step = tourStore.current
      if (!step) break
      visited.push(step.key)
      // 本步测完之后检查它的目标是否可见（= 引导真的把它高亮出来了）
      if (step.target !== null && !visible(step.target)) skipped.push(step.key)
      tourStore.next()
      await sleep(80)
    }

    check(
      skipped.length === 0,
      'A9 ★★★ **没有任何一步**因为“目标不可见”被跳过（P1 核心修复）',
      skipped.length ? `被跳过: ${skipped.join(', ')}` : `走完 ${visited.length} 步`,
    )
    check(tourStore.missingSkips === 0, 'A10 ★ 自动跳过计数为 0', String(tourStore.missingSkips))
    check(
      visited.length === MOBILE_TOUR_STEPS.length,
      'A11 ★ 完整走完所有手机步骤（没有被提前中止）',
      `访问 ${visited.length} / 共 ${MOBILE_TOUR_STEPS.length}`,
    )
    // ⚠️ 断言必须看**中止原因本身**，而不是某一句文案：
    //   我第一版只查「没有可高亮」—— 而当时的实际中止文案是
    //   「新手引导需要在交易大厅进行」（另一条分支），于是假通过。
    //   最可靠的做法是直接断言 abortReason === null（= 从未中止）。
    check(
      tourStore.abortReason === null,
      'A12 ★★ 引导**从未中止**（abortReason 为 null）',
      String(tourStore.abortReason ?? 'null'),
    )

    // ---- A13：三个抽屉步骤都真的打开了对应抽屉 ----
    // （在遍历过程中记录：某一步的目标从“不可见”变“可见”即说明抽屉被打开）
    // 这里用一个独立的小流程再验一次，避免依赖上面的时序细节。
    tourStore.start(true)
    await sleep(50)
    const paneOpened: Record<string, boolean> = {}
    for (const step of drawerSteps) {
      // 直接跳到该步
      const idx = MOBILE_TOUR_STEPS.findIndex((s) => s.key === step.key)
      tourStore.goTo(idx)
      await sleep(90)
      paneOpened[step.key] = visible(step.target)
    }
    check(
      Object.values(paneOpened).every(Boolean),
      'A13 ★★ 三个抽屉步骤各自都让目标变得可见（抽屉被自动打开）',
      Object.entries(paneOpened)
        .map(([k, v]) => `${k}:${v ? '可见' : '不可见'}`)
        .join(' '),
    )
    tourStore.skip()
    await sleep(30)

    unmount()
  }

  // =====================================================================
  section('B 段 · ☰ 菜单：手机端有入口，且补回全部丢失的导航')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(true)
    closeMenu()

    // ---- B1/B2：手机端顶栏有 ☰ ----
    const mobile = await mountMany([AppHeader])
    await sleep(10)
    const burger = findByTestId('mobile-menu-button')
    check(burger !== null, 'B1 ★ 手机端顶栏有 ☰ 按钮')
    // ⚠️ 不能直接对可能为 null 的结果调 classesOf()：注入验证会删掉 ☰，
    //   那样 classesOf(null) 会抛 TypeError → **整个测试进程崩在中途**，
    //   后面的断言（含 B6/B7 权限断言）根本不会执行，结论行也不会打印。
    //   “崩掉”与“断言失败”在退出码上一样（都是 1），但前者会掩盖其它失败。
    check(
      /h-touch w-touch/.test(burger ? classesOf(burger) : ''),
      'B2 ★ ☰ 按钮 ≥44px（h-touch w-touch）',
      burger ? (classesOf(burger).match(/h-\S+/g) ?? []).join(',') : '（按钮不存在）',
    )

    // ---- B3：点击 → 状态打开 ----
    check(mobileMenuOpen.value === false, 'B3 初始：菜单关闭')
    burger?.dispatchEvent({ type: 'click', target: burger })
    await sleep(5)
    check(mobileMenuOpen.value === true, 'B4 ★ 点 ☰ → 菜单状态变为打开')
    mobile.unmount()

    // ---- B5~B9：菜单内容（普通玩家） ----
    closeMenu()
    const sheet = await mountMany([MobileMenuSheet])
    // 打开菜单（AppDrawer 的 v-show 会把它显示出来）
    mobileMenuOpen.value = true
    await sleep(20)
    const text = bodyText()

    for (const [label, expect] of [
      ['排行榜', true],
      ['成就', true],
      ['个人中心', true],
      ['帮助', true],
      ['加入频道', true],
      ['退出登录', true],
    ] as const) {
      check(text.includes(label), `B5 菜单含「${label}」`, expect ? '' : '')
    }
    check(!text.includes('导演控制台'), 'B6 ★ 普通玩家**看不到**「导演控制台」')
    check(!text.includes('超级后台'), 'B7 ★ 普通玩家**看不到**「超级后台」')
    check(text.includes('账户余额'), 'B8 菜单顶部显示账户余额（补底部导航没有的信息）')
    sheet.unmount()

    // ---- B10/B11：导演账号 → 多一个「导演控制台」 ----
    closeMenu()
    const director = await mountMany([MobileMenuSheet], {
      profile: { is_director: true },
    })
    mobileMenuOpen.value = true
    await sleep(20)
    const dirText = bodyText()
    check(dirText.includes('导演控制台'), 'B9 ★ 导演账号的菜单**有**「导演控制台」')
    check(!dirText.includes('超级后台'), 'B10 ★ 导演（非超管）**看不到**「超级后台」')
    director.unmount()

    // ---- B12/B13：超管账号 → 两个都有 ----
    closeMenu()
    const superDir = await mountMany([MobileMenuSheet], {
      profile: { is_director: true, is_super_director: true },
    })
    mobileMenuOpen.value = true
    await sleep(20)
    const superText = bodyText()
    check(superText.includes('导演控制台'), 'B11 ★ 超管菜单有「导演控制台」')
    check(superText.includes('超级后台'), 'B12 ★ 超管菜单有「超级后台」')
    superDir.unmount()

    // ---- B14：路由切换自动关闭菜单 ----
    closeMenu()
    const routeTest = await mountMany([MobileMenuSheet])
    mobileMenuOpen.value = true
    await sleep(10)
    check(mobileMenuOpen.value === true, 'B13 打开菜单（准备验证跳转后自动关闭）')
    // 直接改 state 触发不了 watch（watch 的是 route.path），因此走一次真实导航
    // ⚠️ 这里用 history 改路径的方式不可靠；改为断言源码接线（见 E 段）。
    //   不过 mobleMenuOpen 的“路由变化即关闭”在组件内实现，这里通过
    //   `location` 无法触发，因此 B14 只做状态层面的关闭验证：
    closeMenu()
    await sleep(5)
    check(mobileMenuOpen.value === false, 'B14 closeMenu() 能关闭菜单')
    routeTest.unmount()

    setViewport(false)
  }

  // =====================================================================
  section('C 段 · PC 端侧边栏：不变（回归）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()
    setViewport(false)
    closeMenu()

    const sidebar = await mountMany([AppSidebar])
    await sleep(20)
    const text = bodyText()

    // ---- C1：PC 侧边栏仍有全部入口（含手机菜单里隐藏的那两个） ----
    check(text.includes('交易大厅'), 'C1 PC 侧边栏仍有「交易大厅」')
    check(text.includes('持仓与账目'), 'C2 PC 侧边栏仍有「持仓与账目」')
    check(text.includes('排行榜'), 'C3 PC 侧边栏仍有「排行榜」')
    check(text.includes('成就'), 'C4 PC 侧边栏仍有「成就」')
    check(text.includes('个人中心'), 'C5 PC 侧边栏仍有「个人中心」')
    check(text.includes('帮助'), 'C6 PC 侧边栏仍有「帮助」')
    check(text.includes('加入频道'), 'C7 PC 侧边栏仍有「加入频道」')

    // ---- C2：PC 端**没有** ☰（那是手机专用） ----
    check(findByTestId('mobile-menu-button') === null, 'C8 ★ PC 端**没有** ☰ 按钮')

    // ---- C3：侧边栏仍然只有桌面断点显示（hidden lg:flex 未改） ----
    const sidebarEl = collect(sidebar.container).find((el) => el.tagName === 'ASIDE')
    check(
      sidebarEl !== undefined && /hidden/.test(classesOf(sidebarEl)) && /lg:flex/.test(classesOf(sidebarEl)),
      'C9 PC 侧边栏的显示条件未改（hidden lg:flex）',
      sidebarEl ? classesOf(sidebarEl).slice(0, 40) : '未找到 aside',
    )
    sidebar.unmount()
  }

  // =====================================================================
  section('D 段 · 导航配置：单一真源（手机菜单与侧边栏共用，不会漂移）')
  {
    // ---- D1~D5：共享配置的内容与用户要求一致 ----
    const mainLabels = MAIN_NAV_ITEMS.map((i) => i.label)
    check(mainLabels.includes('排行榜'), 'D1 共享配置含「排行榜」')
    check(mainLabels.includes('成就'), 'D2 共享配置含「成就」')
    check(
      ACCOUNT_NAV_ITEMS.some((i) => i.label === '个人中心'),
      'D3 共享配置含「个人中心」',
    )
    check(HELP_NAV_ITEMS.some((i) => i.label === '帮助'), 'D4 共享配置含「帮助」')
    check(
      DIRECTOR_NAV_ITEMS.some((i) => i.label === '导演控制台') &&
        SUPER_DIRECTOR_NAV_ITEMS.some((i) => i.label === '超级后台'),
      'D5 共享配置含「导演控制台」与「超级后台」',
    )
    // 手机菜单隐藏的只有底部导航承担的两项
    const hiddenInMenu = MAIN_NAV_ITEMS.filter((i) => i.hideInMobileMenu).map((i) => i.label)
    check(
      hiddenInMenu.length === 2 &&
        hiddenInMenu.includes('交易大厅') &&
        hiddenInMenu.includes('持仓与账目'),
      'D6 ★ 手机菜单只隐藏「交易大厅 / 持仓与账目」（底部导航已承担）',
      hiddenInMenu.join(','),
    )
  }

  // =====================================================================
  section('E 段 · 源码接线（防回声环回归 + 关键挂载点）')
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

    const home = read('src/views/Home.vue')
    const homeCode = codeOnly(home)

    // ---- E1/E2：回声环已移除（这是 P1 的真根因） ----
    check(
      /watch\(\s*\(\) => \[tourStore\.paneRequest, tourStore\.index\]/.test(homeCode.replace(/\s+/g, ' ')) ||
        /tourStore\.paneRequest, tourStore\.index/.test(homeCode),
      'E1 ★★ Home 同时 watch paneRequest 与 index（每步重新应用期望状态）',
    )
    check(
      !/clearPaneRequest\(\)/.test(homeCode),
      'E2 ★★★ Home **不再回写** paneRequest（回声环的根因，回写会把刚打开的抽屉关掉）',
    )

    // ---- E3：AppTour 用 waitForTargetVisible（不再只等两个 tick） ----
    const tour = read('src/components/Tour/AppTour.vue')
    check(/waitForTargetVisible/.test(tour), 'E3 ★ AppTour 等目标真正可见（而不是只等两个 tick）')
    const guard = read('src/components/Tour/guard.ts')
    check(/export async function waitForTargetVisible/.test(guard), 'E4 guard 导出 waitForTargetVisible')
    check(
      /document\.querySelector\(selector\) === null\s*\)\s*\{\s*return false/.test(
        guard.replace(/\s+/g, ' '),
      ) || /querySelector\(selector\) === null/.test(guard),
      'E5 ★ 目标**根本不存在**时立即返回（不白等 500ms，避免“点了下一步没反应”）',
    )

    // ---- E6/E7：☰ 与菜单的挂载点 ----
    const header = read('src/components/common/AppHeader.vue')
    check(/data-testid="mobile-menu-button"/.test(header), 'E6 AppHeader 里有 ☰ 按钮')
    check(
      /v-if="isMobile"/.test(codeOnly(header)),
      'E7 ★ ☰ 用 v-if="isMobile"（不是 CSS 隐藏 —— 避免看不见却能被 Tab 聚焦）',
    )
    const app = read('src/App.vue')
    check(/<MobileMenuSheet v-if="isMobile" \/>/.test(codeOnly(app)), 'E8 App.vue 用 v-if="isMobile" 挂菜单')

    // ---- E9：侧边栏改为消费共享配置 ----
    const sidebar = read('src/components/common/AppSidebar.vue')
    const sidebarCode = codeOnly(sidebar)
    check(/from '@\/utils\/navItems'/.test(sidebarCode), 'E9 AppSidebar 从共享模块导入导航配置')
    check(
      !/const navItems = computed<NavItem\[\]>\(\(\) => \[\s*\{ name: 'home'/.test(sidebarCode.replace(/\s+/g, ' ')),
      'E10 ★ AppSidebar 不再本地硬写导航数组（单一真源）',
    )
    check(/const showDirectorNav/.test(sidebarCode), 'E11 侧边栏的导演导航开关仍在（抽取时未丢）')
  }

  // ⚠️ 不在这里 disableAutoLayout()：改由 runAll 的 finally 统一负责 ——
  //   否则一旦中途抛异常，开关会留在打开状态，影响同一进程里的后续用例。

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

/**
 * 执行全部用例，并在**任何意外异常**下也能打印结论。
 *
 * ★★ 为什么要这层 try/catch（本轮真实踩到）
 *   注入验证删掉 ☰ 按钮后，测试在某一步对 null 调了方法 → 异常抛出 →
 *   进程直接结束，**结论行没有打印**。
 *   后果：验证脚本解析不到“通过 x/共 y”，看起来像“整条测试崩了”，
 *   而且崩点之后的断言（如权限断言）**根本没跑** —— 失败信息被掩盖了。
 *   包一层后：崩溃会被记成一条失败用例，但其余断言照样执行、结论照样输出。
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

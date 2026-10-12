// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-channel-wallet.ts
 * 用途: 【真实组件 + 真实 store + 真实 api】频道资金独立（前端）的行为测试。
 *
 * ★★ 覆盖用户点名的 5 条验收：
 *   1) 频道内下单扣**频道**余额，全局（大厅）余额不变
 *   2) 频道内平仓释放到**频道**余额
 *   3) 切回 Mode A → 全局余额仍是原值
 *   4) 切回频道 → 频道余额仍是之前的
 *   5) 频道内点“贷款” → 入口**不显示**（不是“点了报错”）
 *   另加：排行榜走新接口、orders 请求真的带上了 channel_id、匿名换账号不串账。
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 stores/user.ts（余额表 + getBalance/setBalance）
 *   · 真实 stores/position.ts（setScope + 按域取数 + 按域写余额）
 *   · 真实 api/position.ts、api/trade.ts、api/channel.ts、api/leaderboard.ts
 *   · 真实 components/OrderPanel/OrderPanel.vue、Position/PositionList.vue
 *   · 真实 components/common/MobileBottomNav.vue、AppSidebar.vue
 *   唯一替身：`@/utils/request` 与 `element-plus`。
 *
 *   ⚠️ **不**替身 `@/api/*`：本轮所有逻辑的接缝都在“api 层 → store → 组件”，
 *      替掉 api 就等于把要验的东西一起替掉（与上一步频道重进测试同一原则）。
 *
 * ★★ 为什么必须“真的发一次请求”才能断言（不能只断言 store 状态）
 *   本轮的 bug 全部是**参数没带上**这一类的：
 *     · 下单没带 channel_id → 仓位落在大厅、钱从大厅扣
 *     · 持仓列表没带 channel_id → 显示大厅的仓与余额
 *   这类缺陷在 store 状态上**看不出来**（状态看起来完全正常），
 *   只有抓住“实际发出去的那条请求”才能确证。因此本测试大量断言 `calls`。
 *
 * ★ 分段
 *   A 余额表（user store）：按域读写、大厅与频道互不影响、换账号清频道余额
 *   B 按域取数：/position/list 与 /trade/rules 真的带上了 channel_id
 *   C 频道内下单：请求带 channel_id，且**大厅余额一分不动**
 *   D 频道内平仓：释放回频道钱包，大厅仍不动
 *   E 切回 Mode A：余额与持仓回到大厅口径（原值未变）
 *   F 切回频道：余额仍是之前的（存档制）
 *   G 频道内不显示贷款入口（侧边栏 + 手机底部导航）
 *   H 频道排行走新接口；下单价、持仓列表的接线静态核验
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import AppSidebar from '../src/components/common/AppSidebar.vue'
import MobileBottomNav from '../src/components/common/MobileBottomNav.vue'
import PositionList from '../src/components/Position/PositionList.vue'
import { routes as REAL_ROUTES } from '../src/router/routes'
import { useChannelStore, usePositionStore, useUserStore } from '../src/stores'
import { balanceScopeKey } from '../src/stores/user'
import {
  calls,
  resetRoutes,
  setRoute,
} from './test-stub-request-routed'
import { resetElementStub } from './test-stub-element-plus'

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

/** 极简占位组件（本测试不挂 ChannelPlay —— 它要 echarts/lightweight-charts） */
const Placeholder = { template: '<div />' }

/**
 * 用**真实路由表**建测试路由，但把每个 component 换成占位组件。
 *
 * ★★ 为什么不手写一份迷你路由表（我第一版就是这么干的，结果假失败）：
 *   AppSidebar 里有 `router-link :to="{ name: 'game-positions' }"` 这类
 *   **命名路由**引用。手写的迷你表里没有这些名字 → vue-router 直接抛
 *   `No match for {"name":"game-positions"}`，整个侧边栏 setup 失败。
 *   用真实表则路径/名字永远是产品的（也顺带防了路由漂移）。
 */
const testRoutes = REAL_ROUTES.map((record) => ({
  path: record.path,
  name: record.name,
  component: Placeholder,
}))

// ===========================================================================
// 假后端：用一个可变的“服务器状态”驱动，而不是每个用例写死返回值
// ===========================================================================
const CHANNEL_ID = 5
const CHANNEL_OTHER_ID = 7

const server = {
  /** 大厅钱包（users.balance） */
  modeABalance: 100000,
  /** 频道钱包（channel_accounts.balance） */
  channelBalance: 50000,
  channelBalanceOther: 30000,
  /** 各域的未平仓持仓 */
  modeAPositions: [] as any[],
  channelPositions: [] as any[],
}

function makePosition(id: number, channelId: number | null): any {
  return {
    id,
    user_id: 1,
    channel_id: channelId,
    symbol: 'MAT',
    side: 'long',
    quantity: 10,
    entry_price: 8,
    leverage: 0,
    margin: 80,
    maintenance_margin_rate: 0.001,
    status: 'open',
    opened_at: '2026-10-11T00:00:00Z',
    closed_at: null,
    current_price: 8,
    unrealized_pnl: 0,
    roe: 0,
    notional: 80,
  }
}

/** 登记全部路由（每个用例开头调；读 server 的当前状态） */
function installRoutes(): void {
  setRoute('GET', '/position/list', (call) => {
    // ★ 后端契约：不带 channel_id → Mode A（只返回 channel_id IS NULL 的仓）
    const isChannel = typeof (call.params as any)?.channel_id === 'number'
    return {
      items: isChannel ? server.channelPositions : server.modeAPositions,
      count: (isChannel ? server.channelPositions : server.modeAPositions).length,
      total_margin: 0,
      total_unrealized_pnl: 0,
      balance: isChannel ? server.channelBalance : server.modeABalance,
      account_equity: isChannel ? server.channelBalance : server.modeABalance,
      margin_ratio: null,
    }
  })

  setRoute('GET', '/trade/rules', (call) => {
    const isChannel = typeof (call.params as any)?.channel_id === 'number'
    return {
      leverage_min: 0,
      leverage_max: 100,
      balance: isChannel ? server.channelBalance : server.modeABalance,
      pure_capital: isChannel ? server.channelBalance : server.modeABalance,
      // ★ 频道内无贷款（D1）→ 欠款恒为 0（后端就是这样返回的）
      total_debt: isChannel ? 0 : 0,
      floating_pnl: 0,
      fee_rate: 0.0001,
      maintenance_margins: [],
      zero_leverage_effective: 1,
      min_quantity: 1,
      limit_order_ttl_s: 180,
    }
  })

  setRoute('GET', '/trade/orders', () => ({ items: [], meta: { total: 0 } }))

  setRoute('POST', '/trade/order', (call) => {
    const body = call.data as any
    const isChannel = typeof body?.channel_id === 'number'
    // 模拟后端：从对应钱包扣款并建仓
    if (isChannel) {
      server.channelBalance -= 80.008
      server.channelPositions = [makePosition(2, CHANNEL_ID)]
    } else {
      server.modeABalance -= 80.008
      server.modeAPositions = [makePosition(1, null)]
    }
    return {
      order_id: 1,
      symbol: 'MAT',
      side: 'buy',
      type: 'market',
      status: 'filled',
      price: 8,
      quantity: 10,
      leverage: 0,
      effective_leverage: 1,
      margin: 80,
      fee: 0.008,
      required: 80.008,
      is_filled: true,
      position_id: isChannel ? 2 : 1,
      trade_id: 1,
    }
  })

  setRoute('POST', '/trade/close', (call) => {
    const body = call.data as any
    // 找到这笔仓属于哪个域，把钱退回到**那个**钱包
    const inChannel = server.channelPositions.some((p) => p.id === body.position_id)
    if (inChannel) {
      server.channelBalance += 80 - 0.008
      server.channelPositions = []
    } else {
      server.modeABalance += 80 - 0.008
      server.modeAPositions = []
    }
    return {
      position_id: body.position_id,
      symbol: 'MAT',
      side: 'long',
      quantity: 10,
      open_price: 8,
      close_price: 8,
      pnl: 0,
      fee: 0.008,
      released_margin: 80,
      remaining_quantity: 0,
      is_full_close: true,
      reason: 'manual',
    }
  })

  setRoute('GET', `/channel/${CHANNEL_ID}/my_account`, () => ({
    channel_id: CHANNEL_ID,
    balance: server.channelBalance,
    frozen: false,
    equity: server.channelBalance,
    margin_used: 0,
    unrealized_pnl: 0,
    position_count: server.channelPositions.length,
    margin_ratio: null,
    initial_fund: 50000,
  }))

  setRoute('GET', `/channel/${CHANNEL_ID}/leaderboard`, () => ({
    scope: 'balance',
    items: [
      {
        rank: 1,
        user_id: 1,
        username: 'tester',
        display_name: 'tester',
        role: 'player',
        value: server.channelBalance,
        is_me: true,
      },
    ],
    count: 1,
    me: null,
  }))

  setRoute('GET', `/channel/${CHANNEL_ID}`, () => ({
    id: CHANNEL_ID,
    name: '素养班',
    mode: 'C',
    status: 'running',
    initial_fund: 50000,
    player_count: 1,
    online_count: 1,
    can_trade: true,
    member_role: 'trader',
    created_at: '2026-10-11T00:00:00Z',
  }))

  setRoute('GET', `/channel/${CHANNEL_ID}/players`, () => ({
    channel_id: CHANNEL_ID,
    players: [],
    total: 0,
    online_count: 0,
  }))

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
// 挂载工具
// ===========================================================================
async function mount(
  component: any,
  initialPath = '/',
  options: { prepare?: () => void } = {},
) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  // 登录态（与上一步的测试同一做法）
  const userStore = useUserStore()
  userStore.profile = {
    id: 1,
    username: 'tester',
    balance: server.modeABalance,
    is_director: false,
    is_super_director: false,
  } as any
  // ★ setProfile 会重建余额表里的大厅项 —— 这里显式调一次，模拟真实登录路径
  userStore.setProfile(userStore.profile)

  options.prepare?.()

  const router = createRouter({
    history: createMemoryHistory(),
    routes: testRoutes,
  })

  const app = createApp(component)
  app.use(pinia)
  app.use(router)

  await router.push(initialPath)
  await router.isReady()
  app.mount(container)
  await sleep(0)

  return {
    container,
    app,
    userStore,
    positionStore: usePositionStore(),
    channelStore: useChannelStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/**
 * 收集容器里的全部可见文本。
 *
 * ⚠️ 不能用 `root.find('*')`：dom-shim 的 `find(tagName)` 会把参数
 *    `toUpperCase()` 再与真实 tagName 比较（它是“按标签名收集”，不是选择器），
 *    传入 '*' 永远匹配不到任何元素 → 得到空字符串 → 断言全部假失败。
 *    这是测试基建的**保真度**问题（不报错、只是结论错），所以改成手动递归。
 */
function allText(root: any): string {
  const out: string[] = []
  const visit = (node: any): void => {
    // ★ 只收集**元素**（nodeType 1）与文本节点（nodeType 3）：
    //   注释（nodeType 8）也被 dom-shim 当成子节点存着，
    //   不过滤的话模板里那些“解释性注释”会被拼进结果 ——
    //   断言 `includes('贷款')` 就会命中一条注释里的“贷款”，造成假失败/假通过。
    //   （本项目已多次踩到“断言命中了注释”。）
    const type = node.nodeType
    if (type === 8) return
    if (node.childNodes.length === 0) {
      if (typeof node.textContent === 'string' && node.textContent.trim()) {
        out.push(node.textContent)
      }
      return
    }
    for (const child of node.childNodes ?? []) visit(child)
  }
  visit(root)
  return out.join(' ')
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 余额表：按域读写（user store）')
  {
    resetRoutes()
    resetElementStub()
    installRoutes()

    const { userStore, unmount } = await mount(Placeholder, '/')

    check(balanceScopeKey(undefined) === 'global', "A1 不传 → 键为 'global'", balanceScopeKey(undefined))
    check(balanceScopeKey(null) === 'global', "A2 null → 键为 'global'（与不传等价）")
    check(balanceScopeKey(5) === '5', "A3 5 → 键为 '5'（字符串，不与数字 0 混）", balanceScopeKey(5))

    check(userStore.getBalance() === 100000, 'A4 大厅余额初值 = profile.balance', String(userStore.getBalance()))
    check(userStore.hasBalance() === true, 'A5 大厅余额已知')
    check(userStore.hasBalance(CHANNEL_ID) === false, 'A6 频道余额**未知**（不是 0！）')

    userStore.setBalance(50000, CHANNEL_ID)
    check(userStore.getBalance(CHANNEL_ID) === 50000, 'A7 写入频道余额', String(userStore.getBalance(CHANNEL_ID)))
    check(userStore.hasBalance(CHANNEL_ID) === true, 'A8 写入后变为已知')
    check(userStore.getBalance() === 100000, 'A9 ★ 写频道余额后**大厅余额未变**', String(userStore.getBalance()))

    userStore.setBalance(123456, undefined)
    check(userStore.getBalance() === 123456, 'A10 写大厅余额', String(userStore.getBalance()))
    check(userStore.getBalance(CHANNEL_ID) === 50000, 'A11 ★ 写大厅余额后**频道余额未变**')

    // 大厅余额与 profile 必须同步（否则刷新后回退）
    check(userStore.profile?.balance === 123456, 'A12 大厅余额与 profile.balance 同步（避免刷新后回退）')

    // 登出/换账号：频道余额必须清掉（频道 ID 全局自增，两个人都可能在频道 5）
    userStore.clearChannelBalances()
    check(userStore.hasBalance(CHANNEL_ID) === false, 'A13 ★ 换账号前清频道余额（防串账）')
    check(userStore.getBalance() === 123456, 'A14 清频道余额不影响大厅')

    unmount()
  }

  // =====================================================================
  section('B 段 · 按域取数：请求真的带上了 channel_id')
  {
    resetRoutes()
    installRoutes()
    const { positionStore, unmount } = await mount(Placeholder, '/')

    calls.length = 0
    positionStore.setScope(null)
    await positionStore.fetchPositions()
    const modeACall = calls.find((c) => c.path === '/position/list')
    check(modeACall !== undefined, 'B1 Mode A 拉持仓')
    check(
      (modeACall?.params as any)?.channel_id === undefined,
      'B2 ★ Mode A（不传域）→ 请求**不带** channel_id',
      JSON.stringify(modeACall?.params),
    )

    calls.length = 0
    positionStore.setScope(CHANNEL_ID)
    await positionStore.fetchPositions()
    const chCall = calls.find((c) => c.path === '/position/list')
    check((chCall?.params as any)?.channel_id === CHANNEL_ID, 'B3 ★ 频道域 → 请求带 channel_id=5', JSON.stringify(chCall?.params))
    const rulesCall = calls.find((c) => c.path === '/trade/rules')
    check((rulesCall?.params as any)?.channel_id === CHANNEL_ID, 'B4 ★ 交易规则同样带 channel_id=5', JSON.stringify(rulesCall?.params))

    // 换域必须清掉上一域的数据
    positionStore.setScope(null)
    check(positionStore.positions.length === 0, 'B5 ★ 换域时清空上一位域的持仓（不闪别人的仓）')
    check(positionStore.summary === null, 'B6 换域时清空账户汇总')

    // 幂等：同值不清数据
    positionStore.setScope(null)
    check(positionStore.scopeChannelId === null, 'B7 setScope 幂等（同值不重复清）')

    unmount()
  }

  // =====================================================================
  section('C 段 · 频道内下单：带 channel_id，且大厅余额一分不动')
  {
    resetRoutes()
    installRoutes()
    // 重置服务器状态
    server.modeABalance = 100000
    server.channelBalance = 50000
    server.modeAPositions = []
    server.channelPositions = []

    const { positionStore, userStore, unmount } = await mount(Placeholder, '/')
    // 模拟进入频道页：先声明域 + 拉一次余额（ChannelPlay 的 setup + init 做的事）
    positionStore.setScope(CHANNEL_ID)
    await positionStore.fetchPositions()

    check(userStore.getBalance() === 100000, 'C1 进频道前：大厅余额 100000')
    check(userStore.getBalance(CHANNEL_ID) === 50000, 'C2 进频道后：频道余额 50000（来自 my_account / position list）')

    calls.length = 0
    const result = await positionStore.placeOrder({
      symbol: 'MAT',
      side: 'buy',
      type: 'market',
      quantity: 10,
      leverage: 0,
      channel_id: CHANNEL_ID,
    } as any)

    const orderCall = calls.find((c) => c.path === '/trade/order')
    check(result !== null, 'C3 下单成功')
    check(
      (orderCall?.data as any)?.channel_id === CHANNEL_ID,
      'C4 ★★ 下单请求体里**带上了 channel_id=5**（漏传会让仓位落在大厅）',
      JSON.stringify((orderCall?.data as any)?.channel_id),
    )

    check(
      Math.abs(userStore.getBalance(CHANNEL_ID) - 49919.992) < 0.001,
      'C5 ★★ 频道余额被扣（50000 − 80 − 0.008）',
      String(userStore.getBalance(CHANNEL_ID)),
    )
    check(
      userStore.getBalance() === 100000,
      'C6 ★★ 大厅余额**一分未动**（100000）',
      String(userStore.getBalance()),
    )
    check(positionStore.positions.length === 1, 'C7 频道持仓 1 笔')

    unmount()
  }

  // =====================================================================
  section('D 段 · 频道内平仓：释放回频道钱包，大厅仍不动')
  {
    resetRoutes()
    installRoutes()
    server.modeABalance = 100000
    server.channelBalance = 50000
    server.modeAPositions = [makePosition(1, null)]
    server.channelPositions = [makePosition(2, CHANNEL_ID)]

    const { positionStore, userStore, unmount } = await mount(Placeholder, '/')
    positionStore.setScope(CHANNEL_ID)
    await positionStore.fetchPositions()

    const beforeChannel = userStore.getBalance(CHANNEL_ID)
    const beforeModeA = userStore.getBalance()

    calls.length = 0
    await positionStore.closePosition(2)

    check(
      userStore.getBalance(CHANNEL_ID) > beforeChannel,
      'D1 ★★ 平仓后频道余额**增加**（释放回频道钱包）',
      `${beforeChannel} → ${userStore.getBalance(CHANNEL_ID)}`,
    )
    check(userStore.getBalance() === beforeModeA, 'D2 ★★ 大厅余额仍然未动', String(userStore.getBalance()))
    check(
      positionStore.positions.length === 0,
      'D3 平仓后本域持仓清空（大厅那笔不该出现在频道域）',
      String(positionStore.positions.length),
    )

    unmount()
  }

  // =====================================================================
  section('E 段 · 切回 Mode A：余额与持仓回到大厅口径')
  {
    resetRoutes()
    installRoutes()
    server.modeABalance = 100000
    server.channelBalance = 50000
    server.modeAPositions = [makePosition(1, null)]
    server.channelPositions = [makePosition(2, CHANNEL_ID)]

    const { positionStore, userStore, unmount } = await mount(Placeholder, '/')

    // 进频道
    positionStore.setScope(CHANNEL_ID)
    await positionStore.fetchPositions()
    const channelBalanceSnapshot = userStore.getBalance(CHANNEL_ID)
    check(positionStore.positions.length === 1 && positionStore.positions[0].channel_id === CHANNEL_ID,
      'E1 频道域：只看到频道那笔仓', `channel_id=${positionStore.positions[0]?.channel_id}`)

    // 切回 Mode A（ChannelPlay 卸载时做的事）
    positionStore.setScope(null)
    await positionStore.fetchPositions()

    check(
      userStore.getBalance() === 100000,
      'E2 ★★ 切回 Mode A 后**全局余额仍是原值** 100000',
      String(userStore.getBalance()),
    )
    check(
      positionStore.positions.length === 1 && positionStore.positions[0].channel_id === null,
      'E3 ★ 切回后只看到大厅那笔仓（频道仓不混入）',
      `channel_id=${positionStore.positions[0]?.channel_id}`,
    )
    check(
      userStore.getBalance(CHANNEL_ID) === channelBalanceSnapshot,
      'E4 频道余额在表里**保留**（切页不丢，下次进频道直接可用）',
      String(userStore.getBalance(CHANNEL_ID)),
    )

    unmount()
  }

  // =====================================================================
  section('F 段 · 切回频道：余额仍是之前的（存档制 D4）')
  {
    resetRoutes()
    installRoutes()
    server.modeABalance = 100000
    server.channelBalance = 42500
    server.modeAPositions = []
    server.channelPositions = [makePosition(2, CHANNEL_ID)]

    const { positionStore, userStore, unmount } = await mount(Placeholder, '/')

    // 第二次进频道：my_account 返回服务端的真实余额（42500）
    positionStore.setScope(CHANNEL_ID)
    await positionStore.fetchPositions()

    check(
      userStore.getBalance(CHANNEL_ID) === 42500,
      'F1 ★★ 切回频道后余额仍是之前的 42500（不是初始 50000）',
      String(userStore.getBalance(CHANNEL_ID)),
    )
    check(userStore.getBalance() === 100000, 'F2 大厅余额不受影响', String(userStore.getBalance()))

    unmount()
  }

  // =====================================================================
  section('G 段 · 频道内**不显示**贷款入口（D1）')
  {
    resetRoutes()
    installRoutes()

    /**
     * 挂一个带 props 的组件（createApp 的根组件 props 用 mount 的第二参传）。
     *
     * ⚠️ 不能用上面的 mount()：那个是“只挂组件、不传 props”的便捷版，
     *    而 MobileBottomNav 的 `openPane` 是**必填** prop（不传会 warn 且高亮逻辑失效）。
     */
    async function mountWithProps(component: any, props: Record<string, unknown>) {
      const container = document.createElement('div')
      document.body.appendChild(container)
      const pinia = createPinia()
      setActivePinia(pinia)
      const app = createApp(component, props)
      app.use(pinia)
      app.mount(container)
      await sleep(0)
      return {
        container,
        unmount: () => {
          app.unmount()
          container.parentNode?.removeChild(container)
        },
      }
    }

    // ---- G1：大厅页（hideLoan 默认 false）→ 贷款 Tab 在 ----
    const navModeA = await mountWithProps(MobileBottomNav, { openPane: null })
    const textModeA = allText(navModeA.container)
    check(textModeA.includes('贷款'), 'G1 大厅页：底部导航**有**「贷款」Tab', textModeA.slice(0, 60))
    check(textModeA.includes('行情') && textModeA.includes('持仓'), 'G2 其余 Tab 也在（共 5 个）')
    navModeA.unmount()

    // ---- G3：频道页（hide-loan）→ 贷款 Tab 消失 ----
    const navChannel = await mountWithProps(MobileBottomNav, { openPane: null, hideLoan: true })
    const textHidden = allText(navChannel.container)
    check(!textHidden.includes('贷款'), 'G3 ★★ 频道页：底部导航**没有**「贷款」Tab', textHidden.slice(0, 60))
    check(
      textHidden.includes('行情') && textHidden.includes('持仓') && textHidden.includes('下单'),
      'G4 其余 4 个 Tab 仍在（不是整条导航坏了）',
    )
    navChannel.unmount()
  }

  // =====================================================================
  section('H 段 · 侧边栏贷款面板 + 排行榜接口 + 接线静态核验')
  {
    resetRoutes()
    installRoutes()

    // ---- H1/H2：侧边栏在大厅显示贷款面板，在频道页隐藏 ----
    //
    // ⚠️⚠️ 标记串必须是**贷款面板独有**的：
    //   我第一版用 `'可借'` 做标记，结果**假失败** ——
    //   因为我自己在占位说明里写的“回交易大厅即可借款”里
    //   就包含子串 `可借`（“即可借款”）。
    //   子串断言必须选一个只可能来自目标组件的串：`可借额度` 是
    //   LoanPanel/LoanForm 的字段标签（占位说明里没有这三个字连写）。
    const LOAN_PANEL_MARK = '可借额度'

    const sidebarModeA = await mount(AppSidebar, '/', {
      prepare: () => usePositionStore().setScope(null),
    })
    check(allText(sidebarModeA.container).includes(LOAN_PANEL_MARK), 'H1 大厅页：侧边栏显示贷款面板')
    sidebarModeA.unmount()

    const sidebarChannel = await mount(AppSidebar, '/', {
      prepare: () => usePositionStore().setScope(CHANNEL_ID),
    })
    const sidebarText = allText(sidebarChannel.container)
    check(!sidebarText.includes(LOAN_PANEL_MARK), 'H2 ★★ 频道页：侧边栏**不显示**贷款面板')
    check(sidebarText.includes('频道内不支持贷款'), 'H3 给出明确说明（而不是留一块空白）')
    sidebarChannel.unmount()
    // ---- H4：频道排行走新接口 ----
    resetRoutes()
    installRoutes()
    const { positionStore, unmount } = await mount(Placeholder, '/')
    positionStore.setScope(CHANNEL_ID)
    // 直接调 api 层（ChannelPlay 里就是这么调的）
    const { getChannelLeaderboard } = await import('../src/api/leaderboard')
    calls.length = 0
    const board = await getChannelLeaderboard(CHANNEL_ID, { limit: 10 })
    check(
      calls.some((c) => c.path === `/channel/${CHANNEL_ID}/leaderboard`),
      'H4 ★★ 频道排行调用 /api/channel/{id}/leaderboard',
      calls.map((c) => c.path).join(', '),
    )
    check(board.items.length === 1 && board.items[0].is_me === true, 'H5 返回结构与全局榜一致（含 is_me）')
    unmount()

    // ---- H6~H9：源码接线断言（类型系统看不到的接缝）----
    const fsMod = await import('node:fs')
    const pathMod = await import('node:path')
    const root = process.env.__PROJECT_ROOT__ ?? pathMod.resolve(process.cwd(), '..')
    const read = (rel: string) => fsMod.readFileSync(pathMod.join(root, rel), 'utf8')

    const play = read('src/views/Channel/ChannelPlay.vue')
    // ★★ 用**计数**而不是“存在性”，并用 `[^>]*?` 限定在**同一个标签内**：
    //   第一版写的是 `/<OrderPanel[\s\S]*?:channel-id="channelId"/` ——
    //   而 `[\s\S]*?` 可以跨过多个标签，于是只要**任意一处**带了 channel-id 就通过。
    //   实测：把桌面端那处删掉后 H6 仍然绿（假通过）—— 而那正是最需要抓的场景。
    //   改成计数后，少传一处就会变红。
    //
    // ★★ P1-2 更新（如实说明）：手机分支的**组件换了** ——
    //   · 之前：桌面与手机**都是** `<OrderPanel>`（两处）
    //   · 现在：桌面 `<OrderPanel>` + 手机 `<MobileOrderPanel>`（各一处）
    //   断言意图（“两个分支都必须把 channel_id 传下去”）**完全不变**，
    //   只是手机那处换成了另一个组件名。因此这里改成分别计数：
    //   两种组件各一处，**合起来仍然是两处**（漏一个分支就会变红）。
    //   ⚠️ 这个“两处”的约束是频道钱包的命门：漏传 = 订单落到大厅钱包，且不报错。
    const pcOrderHits = (play.match(/<OrderPanel[^>]*?channel-id="channelId"/g) || []).length
    const mobileOrderHits = (play.match(/<MobileOrderPanel[^>]*?channel-id="channelId"/g) || []).length
    check(
      pcOrderHits === 1 && mobileOrderHits === 1,
      'H6 频道页把 channelId 传给下单面板（桌面 OrderPanel + 手机 MobileOrderPanel 各一处）',
      `PC ${pcOrderHits} / 手机 ${mobileOrderHits}`,
    )

    const pcPosHits = (play.match(/<PositionList[^>]*?channel-id="channelId"/g) || []).length
    const mobilePosHits = (play.match(/<MobilePositionList[^>]*?channel-id="channelId"/g) || []).length
    check(
      pcPosHits === 1 && mobilePosHits === 1,
      'H7 频道页把 channelId 传给持仓列表（桌面 PositionList + 手机 MobilePositionList 各一处）',
      `PC ${pcPosHits} / 手机 ${mobilePosHits}`,
    )
    check(/hide-loan/.test(play), 'H8 频道页底部导航带 hide-loan')
    check(!/mobilePane === 'loan'/.test(play), 'H9 ★ 频道页**不再渲染**贷款抽屉')

    const orderPanel = read('src/components/OrderPanel/OrderPanel.vue')
    check(
      /props\.channelId !== undefined \? \{ channel_id: props\.channelId \}/.test(orderPanel),
      'H10 OrderPanel 把 channelId 放进下单请求体',
    )

    const game = read('src/stores/game.ts')
    check(
      /userStore\.setBalance\(data\.balance, data\.channel_id \?\? null\)/.test(game),
      'H11 ★ player_update 按 channel_id 写入对应钱包（不是恒写大厅）',
    )

    const channelStore = read('src/stores/channel.ts')
    check(
      /userStore\.setBalance\(payload\.balance, channelId\)/.test(channelStore),
      'H12 ★ 频道 WS 的 player_update 写进**频道**那一格',
    )
    check(/await fetchMyAccount\(channel\.id\)/.test(channelStore), 'H13 加入频道后拉一次 my_account')
    check(/await fetchMyAccount\(channelId\)/.test(channelStore), 'H14 进入频道页（fetchDetail）也拉一次')

    const director = read('src/views/Director/DirectorHome.vue')
    check(/parseNumberInput/.test(director), 'H15 创建频道表单用 parseNumberInput 解析初始资金')
    check(/CHANNEL_INITIAL_FUND_MAX/.test(director), 'H16 初始资金有上限校验')
    // ★★ 先**剔除注释**再断言（本项目已多次踩到“断言命中了注释”）：
    //   我在文件里自己写了两段“不要用 v-model.number”的说明注释，
    //   直接断言 `/v-model\.number/` 就会被自己的文档误伤（第一版就这样假失败）。
    const directorCode = director
      .replace(/<!--[\s\S]*?-->/g, '') // HTML 注释
      .replace(/\/\*[\s\S]*?\*\//g, '') // 块注释
      .split('\n')
      .filter((line: string) => !/^\s*(\/\/|\*)/.test(line)) // 行注释 / JSDoc 续行
      .join('\n')
    check(!/v-model\.number/.test(directorCode), 'H17 ★ 代码里不再用 v-model.number（避免半途转换）')
    check(/v-model="form\.initialFund"/.test(directorCode), 'H18 初始资金用普通 v-model（不改写用户输入）')
    check(/inputmode="decimal"/.test(directorCode), 'H19 带 inputmode="decimal"（手机弹数字键盘）')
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

await main()

// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-channel-reentry.ts
 * 用途: 【组件级 + 真实 api/store】频道「重进去要再输一遍邀请码」的回归测试。
 *
 * ★★ 被修的 bug（用户现象）
 *   1) 加入频道 → 进入 /channel/:id/play 正常
 *   2) 切到其它页面（如交易大厅）
 *   3) 点侧边栏「加入频道」→ **又显示输入邀请码界面**
 *   4) 把邀请码再输一遍 → 提示「你已在该频道内」
 *
 * 真因（两条，缺一不可）：
 *   · 侧边栏的「加入频道」是**写死的**导航项，不看 store 状态；
 *   · 加入页挂载时**不看 store**，已在频道内也照样把输入框摆出来。
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 AppSidebar.vue / ChannelJoin.vue
 *   · 真实 stores/channel.ts（包括 join 里对错误码与 detail 的解析）
 *   · 真实 api/channel.ts（包括 describeChannelError 的文案映射）
 *   · 真实 router/routes.ts 的**路由表**（只把 component 换成占位，避免拉进 echarts 等重包）
 *   唯一替身：`@/utils/request` → 可编程的假 HTTP 层（见 test-stub-request-routed.ts）。
 *
 *   ⚠️ 为什么不替身 `@/api/channel`：本 bug 的关键逻辑**就在 api 层与 store 的接缝**，
 *      替掉它等于把要验的东西一起替掉了（详见该 stub 的文件头说明）。
 *
 * ★ 分段
 *   A 侧边栏：在/不在频道时显示什么、链接指向哪
 *   B 加入页：已在频道则跳回；带 ?switch=1 才允许换频道
 *   C 后端说「你已在该频道内」（刷新后 store 为空）→ 直接带进去，而不是停在错误上
 *   D 常量与源码接线（含路由表漂移守卫）
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import AppSidebar from '../src/components/common/AppSidebar.vue'
import ChannelJoin from '../src/views/Channel/ChannelJoin.vue'
import { routes as REAL_ROUTES } from '../src/router/routes'
import { useChannelStore, useUserStore } from '../src/stores'
import {
  CHANNEL_SWITCH_QUERY,
  CHANNEL_SWITCH_QUERY_ON,
} from '../src/utils/constants'
import {
  calls,
  joinConflictError,
  inviteCodeMissingError,
  joinFailedAsDirectorError,
  resetRoutes,
  setRoute,
} from './test-stub-request-routed'
import { messages, resetElementStub } from './test-stub-element-plus'

/**
 * 登记「频道钱包」路由（频道资金独立改造后新增的请求）。
 *
 * ★★ 为什么必须登记（而不是“反正测试还是绿的”）：
 *   本测试的假 HTTP 层对**未登记路由大声报错**，而
 *   `stores/channel.fetchMyAccount` 会**吞掉异常并记一条 warn**（设计如此：
 *   余额拉不到不该把频道页打挂）。两者相遇的结果是：
 *     · 断言仍然全绿（本测试不关心余额）；
 *     · 但 stderr 里刷出好几段完整堆栈。
 *   而**噪音会掩盖真正的失败** —— 下次真出问题时，那几行会淹在堆栈里。
 *   因此这里把 join / fetchDetail 会触发的请求登记掉，让噪音归零。
 *
 * ⚠️ 返回值必须带 `channel_id`：store 用它与请求的 id 比对来防串页
 *   （不一致时宁可不写，否则会把 A 频道的钱包写成 B 频道的余额）。
 */
function allowMyAccount(id: number): void {
  setRoute('GET', `/channel/${id}/my_account`, () => ({
    channel_id: id,
    balance: 100000,
    frozen: false,
    equity: 100000,
    margin_used: 0,
    unrealized_pnl: 0,
    position_count: 0,
    margin_ratio: null,
    initial_fund: 100000,
  }))
}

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

/** 占位组件：不渲染任何业务内容，避免把 12 个页面（含 echarts）全拉进测试包 */
const Placeholder = { template: '<div />' }

/**
 * 用**真实路由表**建测试路由，但把每个 component 换成占位组件。
 *
 * ★ 为什么不手写一份迷你路由表：
 *   手写会与 router/routes.ts 漂移 —— 比如产品的 channel-play 路径从
 *   `/channel/:id/play` 改成别的，测试却还按旧路径跑，永远绿。
 *   用真实表则路径/名字永远是产品的（D 段还额外断言两者一致）。
 */
const testRoutes = REAL_ROUTES.map((record) => ({
  path: record.path,
  name: record.name,
  // 只保留查询参数解析所需的路径信息；component 用占位
  component: Placeholder,
}))

/** 造一个频道对象（只填侧边栏与加入页真正读到的字段） */
function makeChannel(id: number, name: string): any {
  return {
    id,
    name,
    status: 'running',
    can_trade: true,
    member_role: 'trader',
    player_count: 1,
    online_count: 1,
  }
}

/**
 * 挂载一个组件（真实 router + 真实 pinia）。
 *
 * :param initialPath 初始路由（影响 route.path / route.query）
 * :param options.prepare 在**挂载之前**准备 store 状态的回调 ——
 *        很多 bug 与「挂载那一刻 store 里有什么」直接相关（本次就是），
 *        所以必须能在挂载前把状态摆好，而不能挂完了再改。
 */
async function mount(
  component: any,
  initialPath = '/',
  options: { loggedIn?: boolean; prepare?: (stores: { channel: any }) => void } = {},
) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  // ★ 必须在 mount **之前**设好登录态：
  //   AppSidebar 的 watch(isLoggedIn, { immediate: true }) 会在 setup 阶段就发请求。
  if (options.loggedIn !== false) {
    const userStore = useUserStore()
    userStore.profile = {
      id: 1,
      username: 'tester',
      balance: 100000,
      is_director: false,
      is_super_director: false,
    }
  }

  const channel = useChannelStore()
  options.prepare?.({ channel })

  const router = createRouter({ history: createMemoryHistory(), routes: testRoutes })
  const app = createApp(component)
  app.use(pinia)
  app.use(router)

  await router.push(initialPath)
  await router.isReady()
  app.mount(container)

  return {
    container,
    app,
    router,
    channelStore: channel,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 找按钮（按文本包含） */
function findButton(root: any, text: string) {
  return root.find('button').find((b: any) => b.textContent.includes(text)) ?? null
}

/** 找链接（按文本包含） */
function findLink(root: any, text: string) {
  return root.find('a').find((a: any) => a.textContent.includes(text)) ?? null
}

/** 模拟真实输入（v-model / @input 监听的都是 input 事件） */
async function typeInto(input: any, value: string): Promise<void> {
  input.value = value
  input.dispatchEvent({ type: 'input', target: input })
  await sleep(0)
}

/** 模拟点击 */
async function click(node: any): Promise<void> {
  node.dispatchEvent({ type: 'click', target: node })
  await sleep(5)
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 侧边栏：根据 store 显示「加入频道」/「返回当前频道」（B）')
  {
    resetRoutes()
    resetElementStub()
    // AppSidebar 挂载会拉持仓与交易规则（immediate watch）→ 登记为良性响应
    setRoute('GET', '/position/list', () => ({
      items: [],
      count: 0,
      total_margin: 0,
      total_unrealized_pnl: 0,
      balance: 100000,
      account_equity: 100000,
    }))
    setRoute('GET', '/trade/rules', () => ({ leverage_min: 0, leverage_max: 1000, balance: 100000 }))

    // ---- A1：不在频道 ----
    const a1 = await mount(AppSidebar, '/')
    const joinLink = findLink(a1.container, '加入频道')
    check(joinLink !== null, 'A1 不在频道：侧边栏显示「加入频道」')
    check(
      joinLink?.getAttribute('href') === '/channel/join',
      'A1 「加入频道」指向输入邀请码页',
      joinLink?.getAttribute('href'),
    )
    check(findLink(a1.container, '返回当前频道') === null, 'A1 不在频道：不显示「返回当前频道」')
    check(findLink(a1.container, '加入其它频道') === null, 'A1 不在频道：不显示「加入其它频道」')
    a1.unmount()

    // ---- A2：在频道内（store 有 current）----
    const a2 = await mount(AppSidebar, '/')
    a2.channelStore.current = makeChannel(5, '素养班')
    await sleep(0)

    const backLink = findLink(a2.container, '返回当前频道')
    check(backLink !== null, 'A2 在频道：侧边栏显示「返回当前频道」')
    check(
      backLink?.getAttribute('href') === '/channel/5/play',
      'A2 「返回当前频道」直接指向该频道',
      backLink?.getAttribute('href'),
    )
    check(
      findLink(a2.container, '加入频道') === null,
      '★ A2 在频道：**不再**显示「加入频道」（这是本次 bug 的表面）',
    )
    check(
      a2.container.textContent.includes('素养班'),
      'A2 显示频道名（原独立「当前频道」块已并入本项）',
    )

    // ---- A3：仍能进入第二个频道（不加会锁死这个能力）----
    const switchLink = findLink(a2.container, '加入其它频道')
    check(switchLink !== null, '★ A3 在频道：仍保留「加入其它频道」入口')
    check(
      switchLink?.getAttribute('href') === `/channel/join?${CHANNEL_SWITCH_QUERY}=${CHANNEL_SWITCH_QUERY_ON}`,
      'A3 「加入其它频道」带上 ?switch=1（加入页据此放行）',
      switchLink?.getAttribute('href'),
    )

    // ---- A4：高亮匹配不能跨频道串号（5 不能命中 50）----
    await a2.router.push('/channel/50/play')
    await sleep(0)
    check(
      !(backLink?.getAttribute('class') ?? '').includes('bg-accent/15'),
      'A4 在频道 50 页面时，频道 5 的导航项**不高亮**（match 用 /channel/5/ 防串号）',
      backLink?.getAttribute('class'),
    )
    await a2.router.push('/channel/5/play')
    await sleep(0)
    check(
      (backLink?.getAttribute('class') ?? '').includes('bg-accent/15'),
      'A4 回到频道 5 页面时该项高亮',
      backLink?.getAttribute('class'),
    )
    a2.unmount()
  }

  // =====================================================================
  section('B 段 · 加入页：已在频道内则跳回（C）')
  {
    resetRoutes()
    resetElementStub()
    setRoute('GET', '/channel/9', () => makeChannel(9, '平行班'))
    allowMyAccount(9)

    // ---- B1：不在频道 → 正常显示输入框 ----
    const b1 = await mount(ChannelJoin, '/channel/join')
    check(b1.router.currentRoute.value.path === '/channel/join', 'B1 不在频道：留在加入页')
    const b1Input = b1.container.find('input')[0]
    check(b1Input !== undefined, 'B1 显示邀请码输入框')
    check(b1.container.textContent.includes('加入频道'), 'B1 标题为「加入频道」')
    // ★ 顺带验证自动聚焦：旧实现把 focusInput() 写在 setup 顶层，
    //   那时模板还没挂载、ref 必为 null —— **那行代码从未生效过**。
    // ★ 顺带验证自动聚焦：旧实现把 focusInput() 写在 setup 顶层，
    //   那时模板还没挂载、ref 必为 null —— **那行代码从未生效过**。
    //   ⚠️ 这条断言同时是 dom-shim 的保真度探针：
    //      若桩节点被 Vue 包成 Proxy，这里会假失败（已用 __v_skip 修掉）。
    check(
      document.activeElement === b1Input,
      'B1 输入框已自动聚焦（旧实现写在 setup 顶层，永远不会生效）',
      document.activeElement === b1Input ? '' : '焦点不在输入框',
    )
    b1.unmount()

    // ---- B2：在频道内 → 直接跳回 ----
    {
      resetElementStub()
      // ★ prepare：在**挂载之前**就把「已在频道内」摆好
      //   —— onMounted 里的重定向读的就是那一刻的 store 状态
      const b2 = await mount(ChannelJoin, '/channel/join', {
        prepare: ({ channel }) => {
          channel.current = makeChannel(5, '素养班')
        },
      })
      await sleep(10)

      check(
        b2.router.currentRoute.value.name === 'channel-play',
        '★ B2 已在频道内访问加入页 → 自动重定向到频道页',
        b2.router.currentRoute.value.path,
      )
      check(
        b2.router.currentRoute.value.params.id === '5',
        'B2 重定向到**正确的频道**（素养班 id=5）',
        String(b2.router.currentRoute.value.params.id),
      )
      check(
        messages.some((m) => m.kind === 'info' && m.text.includes('素养班')),
        'B2 重定向给出可见提示（不静默跳转）',
        messages.map((m) => `${m.kind}:${m.text}`).join(' | ') || '★ 一条提示都没有',
      )
      b2.unmount()
    }

    // ---- B3：带 ?switch=1 → 放行，显示输入框 + 返回按钮 ----
    {
      resetElementStub()
      const b3 = await mount(
        ChannelJoin,
        `/channel/join?${CHANNEL_SWITCH_QUERY}=${CHANNEL_SWITCH_QUERY_ON}`,
        {
          prepare: ({ channel }) => {
            channel.current = makeChannel(5, '素养班')
          },
        },
      )
      await sleep(10)

      check(
        b3.router.currentRoute.value.path === '/channel/join',
        '★ B3 ?switch=1 → **不**重定向（否则再也进不了第二个频道）',
        b3.router.currentRoute.value.path,
      )
      check(b3.container.find('input').length > 0, 'B3 输入框可用')
      check(b3.container.textContent.includes('加入其它频道'), 'B3 标题改成「加入其它频道」')
      check(b3.container.textContent.includes('素养班'), 'B3 顶部提示当前所在频道')

      const backBtn = findButton(b3.container, '返回当前频道')
      check(backBtn !== null, 'B3 提供「返回当前频道」按钮')
      if (backBtn) {
        await click(backBtn)
        check(
          b3.router.currentRoute.value.name === 'channel-play',
          'B3 点「返回当前频道」回到频道页',
          b3.router.currentRoute.value.path,
        )
      }
      b3.unmount()
    }

    // ---- B4：不在频道 + 输入邀请码 → 正常加入 ----
    {
      resetRoutes()
      resetElementStub()
      setRoute('POST', '/channel/join', () => makeChannel(9, '平行班'))
      allowMyAccount(9)
      const b4 = await mount(ChannelJoin, '/channel/join')
      const input = b4.container.find('input')[0]
      await typeInto(input, 'ABC123')
      const submit = findButton(b4.container, '加入频道')
      check(submit !== null, 'B4 找到「加入频道」按钮')
      if (submit) await click(submit)
      await sleep(10)

      check(
        calls.some((c) => c.method === 'POST' && c.path === '/channel/join'),
        'B4 非频道状态下提交 → 请求已发出',
      )
      check(
        b4.router.currentRoute.value.path === '/channel/9/play',
        'B4 加入成功后进入该频道',
        b4.router.currentRoute.value.path,
      )
      b4.unmount()
    }
  }

  // =====================================================================
  section('C 段 · 后端说「你已在该频道内」（刷新后 store 为空）→ 直接带进去')
  {
    // ---- C1：后端告知 channel_id → 跳进去，而不是停在错误上 ----
    {
      resetRoutes()
      resetElementStub()
      setRoute('POST', '/channel/join', () => {
        throw joinConflictError(7, 'trader')
      })
      setRoute('GET', '/channel/7', () => makeChannel(7, '差班'))
      allowMyAccount(7)

      const c1 = await mount(ChannelJoin, '/channel/join')
      await typeInto(c1.container.find('input')[0], 'XYZ789')
      const submit = findButton(c1.container, '加入频道')
      if (submit) await click(submit)
      await sleep(10)

      check(
        c1.router.currentRoute.value.path === '/channel/7/play',
        '★ C1 后端回「你已在该频道内」→ 直接进入该频道（不再停在错误上）',
        c1.router.currentRoute.value.path,
      )
      check(
        messages.every((m) => m.kind !== 'error'),
        'C1 不再弹「错误」提示（这不是失败，是走错入口）',
        messages.map((m) => `${m.kind}:${m.text}`).join(' | '),
      )
      check(
        messages.some((m) => m.text.includes('差班')),
        'C1 提示里写出频道名（先拉详情再跳，不编造名字）',
        messages.map((m) => m.text).join(' | '),
      )
      c1.unmount()
    }

    // ---- C2：邀请码不存在 → 保持错误提示，不跳转 ----
    {
      resetRoutes()
      resetElementStub()
      setRoute('POST', '/channel/join', () => {
        throw inviteCodeMissingError('ABC123')
      })
      const c2 = await mount(ChannelJoin, '/channel/join')
      await typeInto(c2.container.find('input')[0], 'ABC123')
      const submit = findButton(c2.container, '加入频道')
      if (submit) await click(submit)
      await sleep(10)

      check(
        c2.router.currentRoute.value.path === '/channel/join',
        'C2 邀请码不存在 → **不**跳转',
        c2.router.currentRoute.value.path,
      )
      check(
        messages.some((m) => m.kind === 'error' && m.text.includes('ABC123')),
        'C2 显示具体错误（回显邀请码）',
        messages.map((m) => `${m.kind}:${m.text}`).join(' | '),
      )
      c2.unmount()
    }

    // ---- C3：详情里虽有 channel_id，但语义不是「已在频道内」→ 不能跳 ----
    {
      resetRoutes()
      resetElementStub()
      setRoute('POST', '/channel/join', () => {
        throw joinFailedAsDirectorError(11)
      })
      const c3 = await mount(ChannelJoin, '/channel/join')
      await typeInto(c3.container.find('input')[0], 'DIR111')
      const submit = findButton(c3.container, '加入频道')
      if (submit) await click(submit)
      await sleep(10)

      check(
        c3.router.currentRoute.value.path === '/channel/join',
        '★ C3 「你是该频道导演」→ **不**跳转（detail 里也有 channel_id，但那不是成员身份）',
        c3.router.currentRoute.value.path,
      )
      check(
        messages.some((m) => m.kind === 'error'),
        'C3 给出错误提示',
        messages.map((m) => `${m.kind}:${m.text}`).join(' | '),
      )
      c3.unmount()
    }

    // ---- C4：第二次尝试不能沿用上一次的频道 ID ----
    {
      resetRoutes()
      resetElementStub()
      let first = true
      setRoute('POST', '/channel/join', () => {
        if (first) {
          first = false
          throw joinConflictError(7, 'trader')
        }
        throw inviteCodeMissingError('SECOND')
      })
      setRoute('GET', '/channel/7', () => makeChannel(7, '差班'))
      allowMyAccount(7)

      const c4 = await mount(ChannelJoin, '/channel/join')
      await typeInto(c4.container.find('input')[0], 'XYZ789')
      if (findButton(c4.container, '加入频道')) await click(findButton(c4.container, '加入频道'))
      await sleep(10)
      check(c4.router.currentRoute.value.path === '/channel/7/play', 'C4 第一次：跳进频道 7')

      // 从频道页回到加入页再试一次（模拟玩家换了邀请码）
      await c4.router.push('/channel/join')
      await sleep(5)
      await typeInto(c4.container.find('input')[0], 'SECOND')
      if (findButton(c4.container, '加入频道')) await click(findButton(c4.container, '加入频道'))
      await sleep(10)

      check(
        c4.router.currentRoute.value.path === '/channel/join',
        '★ C4 第二次（邀请码不存在）→ **不**沿用上次的频道 7，留在本页报错',
        c4.router.currentRoute.value.path,
      )
      c4.unmount()
    }
  }

  // =====================================================================
  section('D 段 · 常量与源码接线（含路由表漂移守卫）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    check(CHANNEL_SWITCH_QUERY === 'switch', '常量：换频道参数键为 switch')
    check(CHANNEL_SWITCH_QUERY_ON === '1', '常量：取值为 1')

    const sidebar: string = readFileSync(
      join(root, 'src/components/common/AppSidebar.vue'),
      'utf8',
    )
    const joinView: string = readFileSync(join(root, 'src/views/Channel/ChannelJoin.vue'), 'utf8')
    const store: string = readFileSync(join(root, 'src/stores/channel.ts'), 'utf8')
    /**
     * 共享导航配置（本轮 P1 补丁新增）。
     *
     * ★★ 为什么断言的位置变了（必须如实说明）
     *   本用例原本断言「AppSidebar.vue 里出现 CHANNEL_SWITCH_QUERY」。
     *   但本轮把导航项（含「加入其它频道」及其 query 参数）**抽到了
     *   utils/navItems.ts**，理由：手机端 ☰ 菜单（MobileMenuSheet）
     *   必须与桌面侧边栏用**同一份**导航配置，否则两处会静默漂移。
     *
     *   → 断言意图（“换频道参数取自常量，不写死字面量”）**完全未变**，
     *     只是它现在成立的位置是共享模块。
     *   ⚠️ 同时保留了“侧边栏里不再有字面量”这一条（这是真正的红线）。
     */
    const navItems: string = readFileSync(join(root, 'src/utils/navItems.ts'), 'utf8')

    check(sidebar.includes('返回当前频道'), '侧边栏：含「返回当前频道」')
    check(sidebar.includes('加入其它频道'), '侧边栏：含「加入其它频道」入口')
    check(
      navItems.includes('CHANNEL_SWITCH_QUERY'),
      '共享导航配置：换频道参数取自常量（不写死字面量）',
    )
    check(
      !/switch:\s*'1'/.test(sidebar) && !/switch:\s*'1'/.test(navItems),
      '共享导航配置：没有把 switch=1 写成字面量（常量是唯一来源）',
    )
    check(
      !sidebar.includes('channelStore.current?.name }}</span>'),
      '侧边栏：旧的「当前频道」独立块已移除（避免两个入口指向同一处）',
    )

    check(joinView.includes('CHANNEL_SWITCH_QUERY'), '加入页：读同一份常量')
    check(joinView.includes('alreadyInChannelId'), '加入页：处理后端「已在频道内」的兜底')
    check(joinView.includes('onMounted'), '加入页：跳转逻辑放在 onMounted（不在 setup 顶层抢顺序）')

    check(store.includes('alreadyInChannelId'), 'store：暴露 alreadyInChannelId')
    check(
      store.includes('extractAlreadyInChannelId'),
      'store：从错误 detail 里提取频道 ID（且要求 role 存在以区分语义）',
    )

    // 路由表漂移守卫：测试用的名字/路径必须与产品一致
    const pathOf = (name: string) => REAL_ROUTES.find((r) => r.name === name)?.path
    check(pathOf('channel-play') === '/channel/:id/play', '路由表：channel-play 路径未漂移', pathOf('channel-play'))
    check(pathOf('channel-join') === '/channel/join', '路由表：channel-join 路径未漂移', pathOf('channel-join'))
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  console.log(`结论：${CHECKS.length - failed.length}/${CHECKS.length} 项通过`)
  for (const c of failed) {
    console.log(`  ❌ ${c.label}${c.extra ? ' — ' + c.extra : ''}`)
  }
  console.log('='.repeat(88))
  if (failed.length > 0) process.exitCode = 1
}

await main()

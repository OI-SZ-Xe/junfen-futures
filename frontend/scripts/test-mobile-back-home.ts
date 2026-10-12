// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-mobile-back-home.ts
 * 用途: 【组件级 + 真实路由】手机端 ☰ 菜单「🏠 返回交易大厅」置顶项的回归测试
 *        （docs/08 A212）。
 *
 * ★★ 用户报告的问题
 *   「手机端从 ☰ 菜单进入任意页面（排行榜 / 成就 / 个人中心 / 帮助）后，
 *     **无法回到交易大厅**。」
 *
 * ★★ 诊断结论（三段，这也是本测试 A 段要钉住的事实）
 *   1) 底部导航在 /game/leaderboard、/game/achievements 等页面**不显示** ——
 *      因为 `MobileBottomNav` 只在 `views/Home.vue` 与 `views/Channel/ChannelPlay.vue`
 *      的模板里渲染，**不在根布局（App.vue）里**。
 *   2) 所以也谈不上「点『行情』Tab 回不去」—— 那个 Tab 在那些页面上压根不存在。
 *   3) 不是路由问题，也不是 Tab 高亮/切换逻辑问题，而是**出口缺失**：
 *      `MAIN_NAV_ITEMS` 里的「交易大厅」被 `hideInMobileMenu` 隐藏了
 *      （理由：手机端由底部导航承担「回大厅」）—— 而底部导航并不在这些页面上。
 *      两个设计各自都成立，合起来就出现了一个盲区（docs/09 S2 的变体）。
 *
 *   → 因此修复方向选了**「菜单顶部加置顶项」**，而不是「让底部导航全局可用」：
 *     后者要把 MobileBottomNav 提升到根布局，而它的 `select` 事件语义是
 *     「开关**本页**的抽屉」（抽屉状态属于页面），提升会引入全局/页面两份状态。
 *     A 段最后一条断言专门钉住这个事实（该组件根本不碰路由）。
 *
 * ★ 分段
 *   A 诊断：底部导航不在全局布局 / 不在那些页面上可用（钉住“为什么不能靠它”）
 *   B 置顶项存在、文案正确、且在菜单最顶部（第一条）
 *   C 点击 → 菜单关闭 + 路由真的回到 '/'
 *   D ★ 四个“进得去出不来”的页面逐个验证（用户报告的原场景）
 *   E 源码接线：用**路由名** 'home'（不是路径字面量）+ 先关菜单再导航
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import MobileMenuSheet from '../src/components/Mobile/MobileMenuSheet.vue'
import { routes as REAL_ROUTES } from '../src/router/routes'
import { MOBILE_HOME_ITEM } from '../src/utils/navItems'
import { useUserStore } from '../src/stores'
import { closeMenu, mobileMenuOpen } from '../src/composables/useMobileMenu'
import { resetRoutes } from './test-stub-request-routed'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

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

/**
 * 用**真实路由表**建测试路由，但把每个 component 换成占位组件。
 *
 * ★ 为什么用手写的迷你路由表不行：MobileMenuSheet 里有大量 `<router-link>`，
 *   命名路由缺失时 vue-router 会报 `No match for {"name":"..."}` 并渲染成无效链接 ——
 *   那不测的是产品行为。用真实表则名字/路径永远与产品一致。
 */
const Placeholder = { template: '<div />' }
const testRoutes = REAL_ROUTES.map((record) => ({
  path: record.path,
  name: record.name,
  meta: record.meta,
  component: Placeholder,
}))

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

/** 整个文档的元素（按文档顺序；含 Teleport 到 body 的抽屉） */
function allElements(): any[] {
  return collect(globalThis.document.body)
}

/** 置顶项元素（用 data-* 定位，不靠文案 —— 文案一改不该让测试静默失效） */
function backHomeButton(): any | null {
  return allElements().find((el) => el.getAttribute('data-mobile-back-home') !== null) ?? null
}

/** 挂载 MobileMenuSheet（真实 router + 真实 pinia）并打开菜单 */
async function mountAndOpen(initialPath = '/game/achievements') {
  resetRoutes()
  resetElementStub()
  closeMenu()

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  // 登录态（菜单会显示余额与「退出登录」；未登录也能测，但不是真实场景）
  const userStore = useUserStore()
  userStore.setProfile({
    id: 1,
    username: 'tester',
    balance: 100000,
    is_director: false,
    is_super_director: false,
  } as any)

  const router = createRouter({ history: createMemoryHistory(), routes: testRoutes })
  const app = createApp(MobileMenuSheet)
  app.use(pinia)
  app.use(router)
  registerElementPlusStubs(app)

  await router.push(initialPath)
  await router.isReady()
  app.mount(container)

  mobileMenuOpen.value = true
  await sleep(20)

  return {
    container,
    router,
    userStore,
    unmount: () => {
      closeMenu()
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

async function click(node: any): Promise<void> {
  node.dispatchEvent({ type: 'click', target: node })
  await sleep(20)
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 诊断：底部导航不在全局布局，也不在那些页面上')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const app: string = readFileSync(join(root, 'src/App.vue'), 'utf8')
    const home: string = readFileSync(join(root, 'src/views/Home.vue'), 'utf8')
    const channel: string = readFileSync(join(root, 'src/views/Channel/ChannelPlay.vue'), 'utf8')
    const bottomNav: string = readFileSync(
      join(root, 'src/components/common/MobileBottomNav.vue'),
      'utf8',
    )

    // ★ 注意：这里剥掉注释再判定 —— 本文件里到处都在讨论 MobileBottomNav，
    //   不剥的话 App.vue 的说明注释会让「App.vue 里没有它」这条永远红。
    const stripVue = (s: string) =>
      s.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '')

    check(
      !stripVue(app).includes('MobileBottomNav'),
      'A1 ★ 诊断：App.vue（根布局）里**没有** MobileBottomNav —— 所以它不是全局的',
    )
    check(
      stripVue(home).includes('MobileBottomNav'),
      'A2 诊断：Home.vue 里渲染了它（所以在交易大厅能看到底部导航）',
    )
    check(
      stripVue(channel).includes('MobileBottomNav'),
      'A3 诊断：ChannelPlay.vue 里渲染了它（频道页也有）',
    )

    // 结论：排行榜 / 成就 / 个人中心 / 帮助 这些页面既没有底部导航，也没有别的大厅入口
    const pages = [
      'src/views/Game/GameLeaderboard.vue',
      'src/views/Game/GameAchievements.vue',
      'src/views/Auth/Profile.vue',
      'src/views/Help/HelpView.vue',
    ]
    const withNav = pages.filter((rel) => {
      try {
        return stripVue(readFileSync(join(root, rel), 'utf8')).includes('MobileBottomNav')
      } catch {
        return false
      }
    })
    check(
      withNav.length === 0,
      'A4 ★★ 诊断：排行榜 / 成就 / 个人中心 / 帮助 四页**都没有**底部导航（用户抱怨的根因）',
      withNav.length ? `竟然有：${withNav.join(', ')}` : '',
    )

    // ★★ 这条钉住“为什么不能靠让行情 Tab 全局可用”：
    //    该组件是**纯展示**的页内导航，`select` 事件交给页面去开抽屉，它自己不碰路由。
    //    （提升到根布局会让「抽屉状态」变成全局/页面两份 —— 所以选了置顶项方案。）
    const navStripped = stripVue(bottomNav)
    check(
      !/useRouter|useRoute|router-link|router\.push/.test(navStripped),
      'A5 ★ MobileBottomNav 不碰路由（它是页内抽屉开关，无法独立承担“回大厅”）',
    )
  }

  // =====================================================================
  section('B 段 · 菜单置顶项存在且在「最顶部」')
  {
    const b = await mountAndOpen('/game/achievements')
    const pinned = backHomeButton()

    check(pinned !== null, 'B1 ★ 菜单里有置顶项（data-mobile-back-home）')
    check(
      pinned ? pinned.textContent.includes('返回交易大厅') : false,
      'B2 文案是「返回交易大厅」',
      pinned ? pinned.textContent.trim() : '（不存在）',
    )
    check(
      pinned ? pinned.tagName === 'BUTTON' : false,
      'B3 ★ 它是一个 <button>（不是 router-link；理由见 E 段：同路径点击也要能关菜单）',
      pinned ? pinned.tagName : '（不存在）',
    )

    // ---- 置顶：是菜单内容区的**第一个**子元素 ----
    check(
      pinned ? pinned.parentNode?.children?.[0] === pinned : false,
      'B4 ★★ 它是菜单内容区的**第一个**元素（置顶，打开菜单不用滚就能点到）',
    )

    // ---- 顺序在账户概览之前（用文档顺序验证，不靠 class 猜） ----
    const order = allElements()
    const pinnedIndex = pinned ? order.indexOf(pinned) : -1
    const balanceSpan = order.find((el) => el.textContent === '账户余额')
    check(
      pinnedIndex >= 0 && balanceSpan !== undefined && pinnedIndex < order.indexOf(balanceSpan),
      'B5 它在「账户余额」卡片之前（退路优先于信息展示）',
      `置顶项 #${pinnedIndex} / 余额 #${balanceSpan ? order.indexOf(balanceSpan) : -1}`,
    )

    // ---- 配置本身不该被手机菜单过滤掉 ----
    check(
      MOBILE_HOME_ITEM.hideInMobileMenu === undefined,
      'B6 ★ MOBILE_HOME_ITEM 未被 hideInMobileMenu 过滤（否则又回到“没有出口”）',
    )
    check(
      MOBILE_HOME_ITEM.name === 'home' && MOBILE_HOME_ITEM.match === '/',
      'B7 配置指向路由名 home / match 为 /',
      `${MOBILE_HOME_ITEM.name} / ${MOBILE_HOME_ITEM.match}`,
    )

    b.unmount()
  }

  // =====================================================================
  section('C 段 · 点击 → 菜单关闭 + 路由真的回到大厅')
  {
    const c = await mountAndOpen('/game/achievements')
    check(
      c.router.currentRoute.value.path === '/game/achievements',
      'C0 初始在成就页',
      c.router.currentRoute.value.path,
    )
    check(mobileMenuOpen.value === true, 'C0 菜单是打开的')

    await click(backHomeButton())

    check(
      c.router.currentRoute.value.path === '/',
      'C1 ★★ 点击后路由真的变成 /（回到交易大厅）',
      c.router.currentRoute.value.path,
    )
    check(
      c.router.currentRoute.value.name === 'home',
      'C2 路由名是 home',
      String(c.router.currentRoute.value.name),
    )
    check(mobileMenuOpen.value === false, 'C3 ★ 菜单同时关闭（否则会盖在大厅上，玩家以为没反应）')

    c.unmount()

    // ---- 边界：**已经在大厅时**点它，也必须关掉菜单（否则“点了没反应”） ----
    const c2 = await mountAndOpen('/')
    check(mobileMenuOpen.value === true, 'C4 已在大厅时先打开菜单')
    await click(backHomeButton())
    check(
      mobileMenuOpen.value === false,
      'C5 ★★ 已在大厅时点击也要关闭菜单（route.path 不变 → watch 不会触发，必须显式关）',
    )
    check(c2.router.currentRoute.value.path === '/', 'C6 路径仍是 /（没有多余跳转）')
    c2.unmount()
  }

  // =====================================================================
  section('D 段 · ★ 四个“进得去出不来”的页面，逐个验证能不能回大厅')
  {
    const pages: Array<[string, string]> = [
      ['/game/leaderboard', '排行榜'],
      ['/game/achievements', '成就'],
      ['/profile', '个人中心'],
      ['/help', '帮助'],
    ]

    for (const [path, label] of pages) {
      const d = await mountAndOpen(path)
      const pinned = backHomeButton()
      if (!pinned) {
        check(false, `D ${label}（${path}）：找不到置顶项`)
        d.unmount()
        continue
      }
      await click(pinned)
      check(
        d.router.currentRoute.value.path === '/',
        `D ${label}（${path}）→ 点击置顶项后回到 /`,
        d.router.currentRoute.value.path,
      )
      check(
        mobileMenuOpen.value === false,
        `D ${label}：菜单已关闭`,
      )
      d.unmount()
    }
  }

  // =====================================================================
  section('E 段 · 源码接线（用路由名 + 先关菜单再导航）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const nav: string = readFileSync(join(root, 'src/utils/navItems.ts'), 'utf8')
    const sheetRaw: string = readFileSync(
      join(root, 'src/components/Mobile/MobileMenuSheet.vue'),
      'utf8',
    )
    const sheet = sheetRaw.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '')

    // ★ 跳转目标必须是**路由名**（路径只有 router/routes.ts 一个真源）
    const navStripped = nav.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
    check(
      /MOBILE_HOME_ITEM[\s\S]{0,200}?name:\s*'home'/.test(navStripped),
      "E1 ★ MOBILE_HOME_ITEM 用**路由名** 'home'（不是路径字符串 → 路径改了也不会静默失效）",
    )
    check(
      sheet.includes('MOBILE_HOME_ITEM.name'),
      'E2 ★ 组件里 goHome 用 MOBILE_HOME_ITEM.name（**配置驱动**，不重复写路由名）',
    )
    // ★ 反向红线：组件里**不许**再写一份 'home' —— 否则 navItems 的 name 字段
    //   会退化成装饰品（同一个量两处口径，docs/09 S8，且不会报错）。
    //   这条是**注入验证当场拆穿**的：第一版这里写的是 router.push({ name: 'home' })，
    //   把 navItems 的 name 改错后，点击行为竟然一切正常（测试只红了 B7/E1）。
    check(
      !/name:\s*'home'/.test(sheet),
      "E2b ★ 组件里**没有**硬编码 name: 'home'（路由名只有 navItems.ts 一个真源）",
    )
    check(
      /closeMenu\(\)[\s\S]{0,400}?router\.push/.test(sheet),
      'E3 ★★ goHome 里**先 closeMenu() 再 push**（防“点了没反应”，与 C5 对应）',
    )
    // ★ 置顶项必须是 button，不能是 router-link
    check(
      /<button[\s\S]{0,600}?data-mobile-back-home/.test(sheet),
      'E4 置顶项是 <button data-mobile-back-home>（不是 router-link）',
    )
    // 反向红线：置顶项所在的那段不许出现 router-link
    const pinnedBlock = sheet.slice(
      sheet.indexOf('data-mobile-back-home') - 800,
      sheet.indexOf('data-mobile-back-home') + 200,
    )
    check(
      !pinnedBlock.includes('router-link'),
      'E5 ★ 置顶项不是 router-link（同路径点击不会改 route.path，router-link 无法关菜单）',
    )
    // 手机端菜单不再依赖「底部导航承担回大厅」这个前提（把假设写下来，防止有人“优化”回去）
    check(
      /返回交易大厅/.test(navStripped),
      'E6 navItems.ts 里保留了「返回交易大厅」文案',
    )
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

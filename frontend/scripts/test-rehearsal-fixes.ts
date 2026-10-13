// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-rehearsal-fixes.ts
 * 用途: 【回归测试】彩排发现的三个前端/配置问题的修复验证。
 *
 *   A 段 · **P0-1 游客拿不到行情（静默）**
 *     未登录时请求受保护接口会返回 401。修复前：拦截器把 401 一律当“令牌过期”
 *     → 走刷新 → 没有 refresh token → REFRESH_FAILED → `handleSessionExpired()`
 *     → App.vue 的处理器调 `gameStore.disconnect()` → **游客的公共行情被永久断开**
 *     （匿名 WS 本来是允许的；而且全程不报错，只是价格不动）。
 *     本段用**真实的 request.ts 拦截器** + 假 axios adapter，断言：
 *       · 游客 401 → **不发** /auth/refresh、**不触发**会话失效
 *       · 已登录（有 refresh token）令牌过期 → **照旧**走刷新并重放
 *
 *   B 段 · **P1-2 侧边栏贷款面板永远显示 0**
 *     `LoanPanel`（侧边栏）只读 store、自己从不拉取；唯一会拉取的 `LoanForm`
 *     住在弹窗/手机抽屉里（桌面端根本不挂载）→ 桌面端没人调 `/api/loan/status`
 *     → `status` 为 null → 显示「当前欠款 0.00 / 应付利息 — / 可借 200,000」。
 *     本段挂载**真实 LoanPanel**，断言：会拉取、显示真实欠款、加载中显示「—」而不是 0.00。
 *
 *   C 段 · **P0-2 Vercel 无 SPA 回退（所有二级路径刷新即 404）**
 *     静态校验 `frontend/vercel.json` 存在且含 rewrite 到 /index.html。
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import LoanPanel from '../src/components/Loan/LoanPanel.vue'
import { useLoanStore } from '../src/stores'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

declare const __PROJECT_ROOT__: string

const CHECKS: Array<{ ok: boolean; label: string; extra?: string }> = []

function check(ok: boolean, label: string, extra = ''): void {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(92))
  console.log(title)
  console.log('='.repeat(92))
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

// ===========================================================================
// 路由表 + 记录（本测试**自己**的假后端）
//
// ★ 为什么不用 scripts/test-stub-request-routed.ts：
//   那个替身是**整个替换** `@/utils/request` 的，而本文件的 A 段要测的恰恰是
//   **真实的 request.ts 拦截器**。两者不能共存于同一个 bundle。
//   因此这里只在**最底层**（axios adapter）做假，上面全是真代码。
// ===========================================================================
interface CallRecord {
  path: string
  auth: string
}

const CALLS: CallRecord[] = []
let ROUTES = new Map<string, (config: any) => any>()

function setRoute(method: string, path: string, handler: (config: any) => any): void {
  ROUTES.set(`${method.toUpperCase()} ${path}`, handler)
}

function resetRoutes(): void {
  ROUTES = new Map()
  CALLS.length = 0
}

function callsFor(path: string): CallRecord[] {
  return CALLS.filter((c) => c.path.includes(path))
}


function resp(config: any, status: number, data: any) {
  // ★★ 自定义 adapter 必须**自己**判状态码并 reject。
  //    axios 内置 adapter 会调 settle()；我第一版直接 resolve(401) →
  //    被当成**成功响应**（A1 的 401 体被当数据返回了）。
  const response = {
    data,
    status,
    statusText: status < 300 ? 'OK' : 'X',
    headers: {},
    config,
    request: {},
  }
  if (status >= 200 && status < 300) return response
  const error: any = new Error(`Request failed with status code ${status}`)
  error.isAxiosError = true
  error.config = config
  error.response = response
  throw error
}

function authHeaderOf(config: any): string {
  const raw = config?.headers?.Authorization ?? config?.headers?.get?.('Authorization')
  return raw ? String(raw) : ''
}

/** 刷新接口是否成功（A 段两个场景各自设置） */
let REFRESH_SUCCEEDS = true

// 兼容三种全局存储（storage.ts 有可用性探测，Node 桩里 localStorage 可能存在）
function clearTokens(): void {
  for (const key of ['jf:access_token', 'jf:refresh_token', 'jf:user']) {
    try {
      window.localStorage?.removeItem(key)
    } catch {
      /* 忽略 */
    }
  }
}

function setTokens(): void {
  try {
    window.localStorage.setItem('jf:access_token', 'access')
    window.localStorage.setItem('jf:refresh_token', 'refresh')
  } catch {
    /* 忽略 */
  }
}

// ===========================================================================
// A 段：真实 request.ts 拦截器 + 假 axios adapter
// ===========================================================================
async function sectionA(): Promise<void> {
  section('A 段 · P0-1 游客 401 不该断行情（真实 request.ts 拦截器）')

  resetRoutes()
  REFRESH_SUCCEEDS = true
  clearTokens()

  // ★★ 关键：adapter 要装到 **request.ts 自己导出的那个实例**上。
  //   之前试过给 `axios.defaults.adapter` 赋值 —— **没生效**（A1~A3 是“空过”的：
  //   请求失败是因为真实 adapter 连不上，而不是因为我们要验证的分支）。
  //   教训：测“某个模块内部创建的实例”时，要从**那个模块**拿到句柄，
  //   而不是拿自己 import 的那份 axios（可能不是同一个模块实例/实例 defaults）。
  const mod: any = await import('../src/utils/request')
  const http = mod.default
  const request = mod.request
  const { setSessionExpiredHandler } = mod
  const ADAPTER = async (config: any) => {
    const url = String(config.url ?? '')
    const method = String(config.method ?? 'get').toUpperCase()
    const auth = authHeaderOf(config)
    CALLS.push({ path: url, auth })

    // 1) 注册过的路由优先
    for (const [key, handler] of ROUTES) {
      const [routeMethod, routePath] = key.split(' ')
      if (routeMethod === method && url.includes(routePath)) {
        return resp(config, 200, await handler(config))
      }
    }

    // 2) 刷新接口
    if (url.includes('/auth/refresh')) {
      return REFRESH_SUCCEEDS
        ? resp(config, 200, { access_token: 'new-access', refresh_token: 'new-refresh' })
        : resp(config, 401, { code: 'REFRESH_FAILED', message: '刷新失败' })
    }

    // 3) 其余：没有令牌就是 401（与后端一致：未带令牌也返回 TOKEN_INVALID）
    if (!auth) {
      return resp(config, 401, {
        code: 'TOKEN_INVALID',
        message: '未提供登录凭证，请先登录',
        detail: null,
      })
    }
    return resp(config, 200, { ok: true })
  }
  // 主实例装 adapter（refreshClient 在 request.ts 内部，测不到，见 A4 段说明）
  http.defaults.adapter = ADAPTER

  let expiredCalls: string[] = []
  setSessionExpiredHandler((reason: string) => expiredCalls.push(reason))

  // ---- A1~A3 游客请求受保护接口（/trade/rules 未登录、也没有 refresh token）----
  CALLS.length = 0
  expiredCalls = []
  let threw = false
  let errorCode = ''
  try {
    await request.get('/trade/rules', undefined, { _silent: true })
  } catch (error) {
    threw = true
    errorCode = String((error as any)?.code ?? '')
  }
  await sleep(10)

  check(threw, 'A1 游客请求受保护接口被拒（401 透传，不是静默成功）')
  // ★★ A2 为什么这样写（第一版写的是“没调 /auth/refresh”，**不可证伪**）：
  //   `refreshClient` 是 request.ts 内部实例，测试够不到它的 adapter，
  //   所以“有没有发刷新请求”这个事实在本地观测不到 —— 那个断言永远绿。
  //   换成**可观测且等价**的判据：
  //     没走刷新 → 错误码是 API 原始的 TOKEN_INVALID；
  //     走了刷新 → 会被刷新失败改写为 REFRESH_FAILED（注入验证①已验证它会变红）。
  check(
    errorCode === 'TOKEN_INVALID',
    'A2 ★★ 游客拿到的是**原始 401**（TOKEN_INVALID），不是被刷新流程改写过的 REFRESH_FAILED',
    `实际错误码 ${errorCode}`,
  )
  check(
    expiredCalls.length === 0,
    'A3 ★★ 没有触发「会话失效」（= 不会 disconnect，游客的行情不会被断）',
    expiredCalls.join(' | ') || '（未触发）',
  )

  // ---- A4~A7 已登录（有 refresh token）+ 访问令牌过期 ----
  //
  // ★★ 这里为什么用「会话失效是否被触发」作判据（而不是直接看刷新请求）：
  //   `refreshClient` 是 request.ts **模块内部**另建的实例，测试拿不到它，
  //   也就无法把假 adapter 装上去（实测：给它所在的模块级 defaults 赋值也无效）。
  //   但可以反过来看：
  //     · 拦截器第 2 步（刷新）一进 catch 就 handleSessionExpired；
  //     · 第 3 步只在 code 是 TOKEN_EXPIRED / TOKEN_INVALID 时才调它，
  //       而且第 2 步已经 return 了，根本走不到第 3 步。
  //   这里路由返回的 code **刻意不是 TOKEN_***，于是：
  //     「触发了会话失效」 ⇔ 「确实走了刷新分支」。
  //   （刷新**成功**后的重放那段本地跑不了——依赖真服务器；而本次修复只在
  //     “没有会话”那一侧加了条件，没有动刷新分支本身。）
  setTokens()
  CALLS.length = 0
  expiredCalls = []
  setRoute('GET', '/trade/rules', (config) => {
    const error: any = new Error('unauthorized')
    error.isAxiosError = true
    // ★ 必须带 config：拦截器靠 `error.config` 判断“这个请求能不能重放”，
    //   没有 config 时连刷新分支都不会进（第一版就漏了它，导致 A5 一直不触发）。
    error.config = config
    error.response = { status: 401, data: { code: 'AUTH_FAILED', message: '未授权' }, headers: {} }
    throw error
  })

  let secondError: unknown = null
  try {
    await request.get('/trade/rules', undefined, { _silent: true })
  } catch (error) {
    secondError = error
  }
  await sleep(10)

  check(secondError !== null, 'A4 已登录时 401 仍然失败（没被当成成功）')
  check(
    expiredCalls.length >= 1,
    'A5 ★★ 已登录（有 refresh token）仍走刷新分支 → 刷新不可达时会话失效被触发（守卫没把正常路径堵死）',
    expiredCalls.join(' | ') || '（未触发）',
  )
  check(
    callsFor('/trade/rules').length === 1,
    'A6 刷新失败 → 不重放、不循环（原接口只被调 1 次）',
    `实际 ${callsFor('/trade/rules').length} 次`,
  )

  // ---- A7 对照组：同一接口、同一 401，游客不该触发会话失效 ----
  clearTokens()
  CALLS.length = 0
  expiredCalls = []
  await request.get('/trade/rules', undefined, { _silent: true }).catch(() => undefined)
  await sleep(10)
  check(
    expiredCalls.length === 0,
    'A7 ★★ 对照组：同一接口同一 401，**游客**不触发会话失效（守卫确实在区分两者）',
    expiredCalls.join(' | ') || '（未触发）',
  )

  clearTokens()
  resetRoutes()
}

// ===========================================================================
// B 段：真实 LoanPanel 会拉取、会显示真实欠款
// ===========================================================================
function loanStatusBody(totalDebt: number) {
  return {
    has_loan: totalDebt > 0,
    loan:
      totalDebt > 0
        ? {
            principal: 150000,
            remaining: 150000,
            interest: totalDebt - 150000,
            borrowed_at: '2026-10-12T12:00:00',
            due_at: '2026-10-12T13:00:00',
          }
        : null,
    total_debt: totalDebt,
    accrued_interest: totalDebt - 150000 > 0 ? totalDebt - 150000 : 0,
    max_amount: 200000,
    interest_rate: 0.05,
    interest_interval_s: 30,
    due_threshold: 100000,
    due_seconds: 3600,
    seconds_left: 3300,
    is_overdue: false,
  }
}

async function mountLoanPanel(options: { loggedIn?: boolean; delayMs?: number } = {}) {
  resetRoutes()
  resetElementStub()
  clearTokens()

  const loggedIn = options.loggedIn !== false
  if (loggedIn) setTokens()

  setRoute('GET', '/auth/me', () => ({
    id: 7,
    username: 'e2e_player',
    balance: 249751.4,
    is_anonymous: false,
  }))
  setRoute('GET', '/loan/status', async () => {
    if (options.delayMs) await sleep(options.delayMs)
    return loanStatusBody(210000)
  })
  setRoute('GET', '/symbols', () => ({ symbols: [], total: 0, type: null }))

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  // 先让 userStore 知道“已登录”（ensureLoaded 的守卫依赖它）
  const { useUserStore } = await import('../src/stores')
  const userStore = useUserStore()
  if (loggedIn) {
    userStore.setProfile({ id: 7, username: 'e2e_player', balance: 249751.4 } as any)
  }

  const app = createApp(LoanPanel)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(20)

  const loanStore = useLoanStore()
  return {
    container,
    loanStore,
    unmount: () => {
      // ★ 必须 reset：它会 stopTimer()（每秒倒计时），否则 Node 不会退出
      loanStore.reset()
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

async function sectionB(): Promise<void> {
  section('B 段 · P1-2 侧边栏贷款面板要拉取并显示真实欠款')

  // ---- B1 会发请求 ----
  let b = await mountLoanPanel()
  check(
    callsFor('/loan/status').length >= 1,
    'B1 ★★ 侧边栏面板**真的请求了** /loan/status（修复前从不请求）',
    CALLS.map((c) => c.path).join(', ') || '（无请求）',
  )

  // ---- B2 显示真实欠款（接口 total_debt = 210000） ----
  const text = String(b.container.textContent)
  check(
    text.includes('210,000.00'),
    'B2 ★★ 显示接口真实欠款 210,000.00（不是 0.00）',
    text.replace(/\s+/g, ' ').slice(0, 120),
  )
  check(!text.includes('当前欠款 0.00') && !/当前欠款\s*0\.00/.test(text), 'B3 不再显示「当前欠款 0.00」')
  check(text.includes('60,000.00'), 'B4 应付利息显示 60,000.00（= 总欠款 − 本金）')
  check(!text.includes('可借额度 200,000.00') || text.includes('可借额度 0.00'), 'B5 有欠款时「可借额度」不是满额 200,000')
  b.unmount()

  // ---- B6 幂等：重复挂载/重复调用只发一次 ----
  resetRoutes()
  resetElementStub()
  clearTokens()
  try {
    window.localStorage.setItem('jf:access_token', 'access')
    window.localStorage.setItem('jf:refresh_token', 'refresh')
  } catch {
    /* 忽略 */
  }
  setRoute('GET', '/loan/status', () => loanStatusBody(210000))
  setRoute('GET', '/symbols', () => ({ symbols: [], total: 0, type: null }))
  setRoute('GET', '/auth/me', () => ({ id: 7, username: 'u', balance: 249751.4 }))

  const container = document.createElement('div')
  document.body.appendChild(container)
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useUserStore } = await import('../src/stores')
  useUserStore().setProfile({ id: 7, username: 'u', balance: 249751.4 } as any)
  const app = createApp(LoanPanel)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(20)
  const store = useLoanStore()
  await store.ensureLoaded()
  await store.ensureLoaded()
  await sleep(10)
  check(
    callsFor('/loan/status').length === 1,
    'B6 ensureLoaded 幂等：同账号重复调用只请求一次',
    `实际 ${callsFor('/loan/status').length} 次`,
  )
  store.reset()
  app.unmount()
  container.parentNode?.removeChild(container)

  // ---- B7 游客不发请求（避免又一个 401 噪音源） ----
  resetRoutes()
  resetElementStub()
  clearTokens()
  setRoute('GET', '/loan/status', () => loanStatusBody(210000))
  const guestPinia = createPinia()
  setActivePinia(guestPinia)
  const guestContainer = document.createElement('div')
  document.body.appendChild(guestContainer)
  const guestApp = createApp(LoanPanel)
  guestApp.use(guestPinia)
  registerElementPlusStubs(guestApp)
  guestApp.mount(guestContainer)
  await sleep(20)
  check(
    callsFor('/loan/status').length === 0,
    'B7 游客挂载侧边栏面板时**不发** /loan/status（没有权限，发了只是 401 噪音）',
    CALLS.map((c) => c.path).join(', ') || '（无请求）',
  )
  guestApp.unmount()
  guestContainer.parentNode?.removeChild(guestContainer)
  // 游客分支没有定时器，但统一清一下更稳
  try { useLoanStore().reset() } catch { /* 忽略 */ }

  // ---- B8 加载中显示「—」而不是先闪一个 0.00 ----
  const slow = await mountLoanPanel({ delayMs: 60 })
  const during = String(slow.container.textContent)
  check(
    /当前欠款\s*—/.test(during.replace(/\s+/g, ' ')) || !during.includes('0.00'),
    'B8 ★ 首帧未加载完时显示「—」（不闪一个错的 0.00）',
    during.replace(/\s+/g, ' ').slice(0, 90),
  )
  await sleep(120)
  check(
    String(slow.container.textContent).includes('210,000.00'),
    'B9 加载完成后显示真实欠款（确认 B8 只是“加载中”而非永远不显示）',
  )
  slow.unmount()
}

// ===========================================================================
// C 段：P0-2 vercel.json（静态）
// ===========================================================================
async function sectionC(): Promise<void> {
  section('C 段 · P0-2 Vercel SPA 回退（静态校验）')

  const { readFileSync, existsSync } = await import('node:fs')
  const { join } = await import('node:path')
  const root = __PROJECT_ROOT__
  const file = join(root, 'vercel.json')

  check(existsSync(file), 'C1 frontend/vercel.json 存在（修复前仓库里根本没有它）')
  if (!existsSync(file)) return

  const raw = readFileSync(file, 'utf8')
  let config: any = null
  try {
    config = JSON.parse(raw)
  } catch (error) {
    check(false, 'C2 vercel.json 是合法 JSON', String(error))
    return
  }
  check(true, 'C2 vercel.json 是合法 JSON')

  const rewrites = config.rewrites ?? []
  check(
    Array.isArray(rewrites) && rewrites.length > 0,
    'C3 声明了 rewrites（Vercel 据此做 SPA 回退）',
  )
  check(
    rewrites.some((r: any) => r.destination === '/index.html'),
    'C4 ★ 有规则把请求回退到 /index.html',
    JSON.stringify(rewrites),
  )
  check(
    rewrites.some((r: any) => String(r.source).includes('(.*)') || String(r.source) === '/:path*'),
    'C5 source 覆盖所有路径（否则部分二级路径仍会 404）',
    rewrites.map((r: any) => r.source).join(', '),
  )
  // 确认没有把静态资源目录单独 redirect 掉（那会让 JS/CSS 拿不到）
  check(
    !JSON.stringify(config.redirects ?? []).includes('/assets'),
    'C6 没有对 /assets 做 redirect（静态文件由 Vercel 先命中，rewrite 不会遮住它）',
  )
}

// ===========================================================================
async function main(): Promise<void> {
  await sectionA()
  await sectionB()
  await sectionC()

  console.log()
  console.log('='.repeat(92))
  const failed = CHECKS.filter((x) => !x.ok)
  const passed = CHECKS.length - failed.length
  if (failed.length > 0) {
    console.log(`❌ 结论：${passed}/${CHECKS.length} 项通过`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
    process.exitCode = 1
    return
  }
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过（彩排修复：P0-1 / P1-2 / P0-2）`)
}

await main()

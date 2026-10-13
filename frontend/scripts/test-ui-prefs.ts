// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-ui-prefs.ts
 * 用途: 【回归测试】彩排 P2 的五条（2 个选项 + 3 个 bug）。
 *
 *   A 段 · 余额格式偏好（P2 #1 / 选项）
 *     · 默认 `number` → `100,000.00`
 *     · 切到 `wan` → `10.00万`
 *     · 落盘到 `jf:ui_prefs`，重读仍在（刷新后保持）
 *     · 脏数据（`"WAN"` / 非法值）回落默认 —— 枚举白名单校验
 *     · **只影响余额**：formatMoney 的精确金额（如亏损 98,873.06）不受偏好影响
 *
 *   B 段 · 弹窗风格偏好（P2 #2 / 选项）
 *     · 偏好 `center` → 居中卡片；`drawer` → 底部抽屉（AppDrawer）
 *     · **手机端恒为抽屉**（偏好不得在窄屏生效）
 *     · 桌面抽屉要带最大宽度（否则横跨整屏 —— 就是彩排那条“铺满视口”）
 *
 *   C 段 · 倒计时每秒递减（P2 #5 / bug）
 *     · 贷款 store 的 secondsLeft 在 2 秒内至少变 1 次
 *     · Profile 读的是 **store 的 ticking 值**（不是静态快照）
 *
 *   D 段 · 强平弹窗震动（P2 #3 / bug）
 *     · 它是 **CSS 动画**（不是只做 navigator.vibrate）
 *     · 锁定期内根元素带 `liq-shaking`，并把「是否因减少动态效果被关掉」写进 DOM
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import LoanModal from '../src/components/Loan/LoanModal.vue'
import LiquidationModal from '../src/components/Liquidation/LiquidationModal.vue'
import { formatBalance, formatCompact, formatMoney } from '../src/utils/format'
import {
  UI_PREFS_DEFAULTS,
  readUiPrefs,
  setBalanceFormat,
  setModalVariant,
  uiPrefs,
} from '../src/utils/prefs'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'
import { setMatchMedia, resetMediaLists } from './dom-shim.mjs'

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

/** 清掉偏好键（每个用例独立） */
function clearPrefs(): void {
  try {
    window.localStorage.removeItem('jf:ui_prefs')
  } catch {
    /* 忽略 */
  }
  uiPrefs.value = { ...UI_PREFS_DEFAULTS }
}

// ===========================================================================
// A 段 · 余额格式
// ===========================================================================
function sectionA(): void {
  section('A 段 · 余额格式偏好（P2 #1：100,000 ↔ 10.00万）')

  clearPrefs()

  // ---- 默认值 ----
  check(
    uiPrefs.value.balanceFormat === 'number',
    'A1 默认是「数字」格式（彩排结论：余额应为 100,000 而不是 10.00万）',
    uiPrefs.value.balanceFormat,
  )
  check(
    formatBalance(100000) === '100,000.00',
    'A2 默认格式下 formatBalance(100000) = 100,000.00',
    formatBalance(100000),
  )
  check(
    formatBalance(99962.04) === '99,962.04',
    'A2b 与账户摘要（原本就是 formatMoney）一致 —— 两种格式并存的问题消失',
    formatBalance(99962.04),
  )

  // ---- 切到「万」----
  setBalanceFormat('wan')
  check(uiPrefs.value.balanceFormat === 'wan', 'A3 setBalanceFormat("wan") 生效')
  check(
    formatBalance(100000) === '10.00万',
    'A4 切到「万」后 formatBalance(100000) = 10.00万',
    formatBalance(100000),
  )
  check(
    formatBalance(99962.04) === '10.00万',
    'A4b 账户摘要也变简写（顶栏与摘要同一个口径）',
    formatBalance(99962.04),
  )

  // ---- 落盘 + 重读（模拟刷新）----
  const raw = window.localStorage.getItem('jf:ui_prefs')
  check(raw !== null && JSON.parse(raw).balanceFormat === 'wan', 'A5 已写入 localStorage 的 jf:ui_prefs', String(raw).slice(0, 80))
  const reread = readUiPrefs()
  check(reread.balanceFormat === 'wan', 'A6 readUiPrefs() 重读后仍是 wan（= 刷新后保持）', reread.balanceFormat)

  // ---- 切回 ----
  setBalanceFormat('number')
  check(formatBalance(100000) === '100,000.00', 'A7 切回数字后恢复 100,000.00')

  // ---- ★ 只影响余额：精确金额不受影响 ----
  setBalanceFormat('wan')
  check(
    formatMoney(98873.06) === '98,873.06',
    'A8 ★ formatMoney 的**精确金额不受偏好影响**（强平亏损仍可逐位对账）',
    formatMoney(98873.06),
  )
  check(
    formatBalance(98873.06) === '9.89万',
    'A8b 而 formatBalance 会跟着偏好走（余额类）',
    formatBalance(98873.06),
  )
  check(
    formatCompact(100000) === '10.00万',
    'A9 formatCompact 仍可直接用作「列表里的短数字」（不受偏好影响）',
    formatCompact(100000),
  )

  // ---- 脏数据回落（枚举白名单）----
  window.localStorage.setItem(
    'jf:ui_prefs',
    JSON.stringify({ balanceFormat: 'WAN', modalVariant: 'nonsense', hapticsEnabled: 'yes' }),
  )
  const dirty = readUiPrefs()
  check(dirty.balanceFormat === 'number', 'A10 ★ 非法枚举值 "WAN" 回落到默认 number（白名单校验）', dirty.balanceFormat)
  check(dirty.modalVariant === 'center', 'A10b 非法 modalVariant 回落到 center', dirty.modalVariant)
  check(dirty.hapticsEnabled === true, 'A10c 非布尔 hapticsEnabled("yes") 回落到默认 true', String(dirty.hapticsEnabled))

  clearPrefs()
}

// ===========================================================================
// B 段 · 弹窗风格
// ===========================================================================
async function mountLoanModal(options: { prefs?: string; mobile?: boolean } = {}) {
  resetElementStub()
  clearPrefs()
  if (options.prefs) setModalVariant(options.prefs as 'center' | 'drawer')
  // ★ 视口由 **matchMedia** 决定（useMobileLayout 读的就是它），
  //   而不是 window.innerWidth —— 第一版用 innerWidth 完全无效。
  setMatchMedia('max-width', options.mobile === true)

  // ★★ 必须装一个“安静的假后端”：LoanForm 挂载后会拉 /loan/status，
  //   不装就会走真网络 → 404 → 控制台出 `[loan] 贷款状态加载失败`。
  //   本项目纪律是 **runner 的 stderr 必须 0 行**（异常可以被 assert，
  //   但不该漄到 stderr 里去淹掉真错误）。
  const http = ((await import('../src/utils/request')) as any).default
  http.defaults.adapter = async (config: any) => ({
    data: {
      has_loan: false,
      loan: null,
      total_debt: 0,
      accrued_interest: 0,
      max_amount: 200000,
      interest_rate: 0.05,
      interest_interval_s: 30,
      due_threshold: 100000,
      due_seconds: 3600,
      seconds_left: null,
      is_overdue: false,
    },
    status: 200,
    statusText: 'OK',
    headers: {},
    config,
    request: {},
  })

  const container = document.createElement('div')
  document.body.appendChild(container)
  const pinia = createPinia()
  setActivePinia(pinia)
  const app = createApp(LoanModal, { modelValue: true })
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(20)
  return {
    container,
    app,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 读元素的样式值（style 对象 / 行内属性 / 驼峰与短横线两种写法都试） */
function styleOf(el: any, prop: string): string {
  if (!el) return ''
  const camel = prop.replace(/-([a-z])/g, (_m, c) => c.toUpperCase())
  const fromStyle =
    el.style?.[camel] ?? el.style?.[prop] ?? el.style?.getPropertyValue?.(prop) ?? ''
  if (String(fromStyle)) return String(fromStyle)
  const inline = String(el.getAttribute?.('style') ?? '')
  const m = inline.match(new RegExp(`${prop}\\s*:\\s*([^;]+)`))
  return m ? m[1].trim() : ''
}

/** 在整份文档里找节点（弹窗被 Teleport 到 body） */
function findInBody(selector: string): any {
  return (globalThis as any).document.body.querySelector(selector)
}

async function sectionB(): Promise<void> {
  section('B 段 · 弹窗风格偏好（P2 #2：居中卡片 ↔ 底部抽屉）')

  // ---- 偏好 center（桌面）→ 居中卡片 ----
  let m = await mountLoanModal({ prefs: 'center', mobile: false })
  check(findInBody('[data-testid="loan-sheet"]') === null, 'B1 偏好 center：不渲染抽屉', '（无 loan-sheet）')
  check(findInBody('[data-testid="loan-card"]') !== null, 'B1b 渲染的是居中卡片', '有 loan-card')
  m.unmount()

  // ---- 偏好 drawer（桌面）→ 抽屉 ----
  m = await mountLoanModal({ prefs: 'drawer', mobile: false })
  const sheet = findInBody('[data-testid="loan-sheet"]')
  check(sheet !== null, 'B2 ★ 偏好 drawer（桌面）：渲染成底部抽屉', sheet ? '有 loan-sheet' : '（无）')
  const panel = findInBody('[data-testid="drawer-panel"]')
  check(
    styleOf(panel, 'max-width') !== '',
    'B3 ★ 桌面抽屉带最大宽度（否则会横跨整屏 —— 彩排那条“铺满视口”）',
    `max-width=${styleOf(panel, 'max-width') || '(空)'}`,
  )
  check(
    /\bmx-auto\b/.test(String(panel?.getAttribute?.('class') ?? '')),
    'B3b 桌面抽屉还带 mx-auto（居中，不然会贴左）',
  )
  m.unmount()

  // ---- ★ 手机端恒为抽屉（偏好不得在窄屏生效）----
  m = await mountLoanModal({ prefs: 'center', mobile: true })
  check(
    findInBody('[data-testid="loan-sheet"]') !== null,
    'B4 ★★ 手机端即使偏好是 center，也**仍然**用底部抽屉（窄屏居中将挤压表单）',
  )
  const mobilePanel = findInBody('[data-testid="drawer-panel"]')
  check(
    mobilePanel !== null && styleOf(mobilePanel, 'max-width') === '',
    'B5 手机端抽屉不限制宽度（本来就该满宽）',
    mobilePanel ? `max-width=${styleOf(mobilePanel, 'max-width') || '(空)'}` : '❌ 找不到抽屉面板',
  )
  m.unmount()

  // 复位（避免影响后续段）
  setMatchMedia('max-width', false)
  resetMediaLists()
  clearPrefs()
}

// ===========================================================================
// C 段 · 倒计时每秒递减
// ===========================================================================
async function sectionC(): Promise<void> {
  section('C 段 · 倒计时每秒递减（P2 #5）')

  // ---- 先用假 adapter 让 store 拿到一份带 seconds_left 的状态 ----
  //   ⚠️ 必须走**生产同一条路径**（fetchStatus → 内部 syncTimer），
  //      不能自己
  //        直接调内部函数 —— 那样测的是我的假设，不是产品行为。
  const axiosMod: any = await import('axios')
  const axios = axiosMod.default ?? axiosMod
  // ★ 必须装到 **request.ts 导出的那个实例**上（彩排修复那轮踩过：
  //   给 `axios.defaults.adapter` 赋值对内部 `axios.create()` 实例无效）。
  const http = ((await import('../src/utils/request')) as any).default
  void axios
  const adapter = async (config: any) => {
    const url = String(config.url ?? '')
    const body = url.includes('/loan/status')
      ? {
          has_loan: true,
          loan: {
            principal: 150000,
            remaining: 150000,
            interest: 60000,
            borrowed_at: '2026-10-13T10:00:00',
            due_at: '2026-10-13T11:00:00',
          },
          total_debt: 210000,
          accrued_interest: 60000,
          max_amount: 200000,
          interest_rate: 0.05,
          interest_interval_s: 30,
          due_threshold: 100000,
          due_seconds: 3600,
          seconds_left: 3353,
          is_overdue: false,
        }
      : { id: 7, username: 'e2e', balance: 100000, is_anonymous: false }
    return { data: body, status: 200, statusText: 'OK', headers: {}, config, request: {} }
  }
  http.defaults.adapter = adapter

  const { useLoanStore, useUserStore } = await import('../src/stores')
  const pinia = createPinia()
  setActivePinia(pinia)
  const userStore = useUserStore()
  userStore.setProfile({ id: 7, username: 'e2e', balance: 100000 } as any)
  const store = useLoanStore()

  await store.fetchStatus()
  check(store.secondsLeft === 3353, 'C0 fetchStatus 拿到了后端快照 seconds_left=3353', String(store.secondsLeft))

  const before = store.secondsLeft
  await sleep(2200)
  const after = store.secondsLeft
  check(
    before !== null && after !== null && after < before,
    'C1 ★★ 倒计时在 2 秒内至少减少 1（本地每秒递减真的在跑）',
    `before=${before} after=${after}`,
  )

  store.reset()

  // ---- C3：Profile 用的是 store 的值（不是静态快照）----
  const { readFileSync } = await import('node:fs')
  const { join } = await import('node:path')
  const profileSrc = readFileSync(join(__PROJECT_ROOT__, 'src/views/Auth/Profile.vue'), 'utf8')
  // 剥注释：说明文字里必然提到旧实现
  const code = profileSrc
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n')
    .map((l) => l.replace(/\/\/.*$/, ''))
    .join('\n')

  check(
    code.includes('loanStore.secondsLeft'),
    'C3 Profile 的倒计时取自 **store**（loanStore.secondsLeft）',
  )
  check(
    !/loan\.seconds_left/.test(code),
    'C3b ★ Profile 里**不再**出现静态快照 loan.seconds_left（那正是“永远不动”的成因）',
  )
  check(
    !/getLoanStatus\(/.test(code),
    'C3c ★ 不再单独调 getLoanStatus（消除“同一个量两套口径”，docs/09 S8）',
  )
  check(
    code.includes('useLoanStore()'),
    'C3d Profile 通过 useLoanStore() 取数',
  )
}

// ===========================================================================
// D 段 · 强平弹窗震动
// ===========================================================================
async function sectionD(): Promise<void> {
  section('D 段 · 强平弹窗「震动」到底在哪（P2 #3）')

  const { readFileSync } = await import('node:fs')
  const { join } = await import('node:path')
  const src = readFileSync(join(__PROJECT_ROOT__, 'src/components/Liquidation/LiquidationModal.vue'), 'utf8')

  // ---- D1：它是 CSS 动画（不是只做 navigator.vibrate）----
  check(/'liq-shaking': !unlocked/.test(src), 'D1 根元素按锁定态绑定 liq-shaking 类')
  check(/@keyframes liq-shake/.test(src), 'D1b 定义了 @keyframes liq-shake（PC 上也播的视觉震动）')
  check(
    /animation:\s*liq-shake/.test(src),
    'D1c 该类真的挂了 animation（不是只有关键帧定义）',
    (src.match(/animation:\s*liq-shake[^;]*/) ?? [''])[0],
  )
  check(
    src.includes('vibrateLiquidation'),
    'D1d 同时保留 navigator.vibrate（手机上的真实震动）',
  )
  check(
    /@media \(prefers-reduced-motion: reduce\)[\s\S]*?liq-shaking[\s\S]*?animation:\s*none/.test(src),
    'D1e ★ 保留 prefers-reduced-motion 适配（无障碍要求，不为了拍摄去掉）',
  )

  // ---- D2：DOM 上能读出「为什么没动」----
  check(/:data-motion=/.test(src), 'D2 根元素带 data-motion（reduced/full 一眼可判）')
  check(/:data-shake=/.test(src), 'D2b 根元素带 data-shake（on/off：当前该不该抖）')
  const { prefersReducedMotion, REDUCED_MOTION_QUERY } = await import('../src/utils/motion')
  check(
    REDUCED_MOTION_QUERY === '(prefers-reduced-motion: reduce)',
    'D2c 媒体查询串与 CSS 里那条**完全一致**（同一事实不能有两套口径）',
    REDUCED_MOTION_QUERY,
  )
  check(typeof prefersReducedMotion() === 'boolean', 'D2d prefersReducedMotion() 返回布尔值（无 matchMedia 时安全回落）', String(prefersReducedMotion()))

  // ---- D3：真的挂载一次，验证类与属性都落到 DOM ----
  resetElementStub()
  const container = document.createElement('div')
  document.body.appendChild(container)
  const pinia = createPinia()
  setActivePinia(pinia)
  const { usePositionStore } = await import('../src/stores')
  const positionStore = usePositionStore()
  // 造一条强平通知（弹窗据此显示）
  // @ts-expect-error —— 测试内直接写 store state（字段名与 store 一致，见 stores/position.ts:109）
  positionStore.pendingLiquidation = {
    position_id: 1,
    symbol: 'MAT',
    side: 'long',
    quantity: 10,
    entry_price: 8.1,
    close_price: 7.46,
    loss_amount: 98873.06,
    margin: 50000,
    action_code: 'rooftop',
  }
  const app = createApp(LiquidationModal)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(30)
  const root = (globalThis as any).document.body.querySelector('.liq-root')
  if (root) {
    const cls = String(root.getAttribute('class') ?? '')
    check(cls.includes('liq-shaking'), 'D3 ★ 真实挂载：根元素带 liq-shaking（锁定期内）', cls.slice(0, 70))
    check(
      ['reduced', 'full'].includes(String(root.getAttribute('data-motion'))),
      'D3b data-motion 是 reduced/full 之一（现场可判“是不是被无障碍关掉了”）',
      String(root.getAttribute('data-motion')),
    )
    check(
      String(root.getAttribute('data-shake')) === 'on',
      'D3c data-shake=on（当前确实处于抖动期）',
      String(root.getAttribute('data-shake')),
    )
  } else {
    // 弹窗未显示（通知形状不符）→ 记为“未覆盖”，而不是假绿
    check(false, 'D3 真实挂载：找不到 .liq-root（通知形状需与 store 一致）', '未覆盖')
  }
  app.unmount()
  container.parentNode?.removeChild(container)
}

// ===========================================================================
async function main(): Promise<void> {
  // ⚠️ **不要**在这里再调 installDom()（本轮踩到的真坑）：
  //   runner 已经装过 DOM 了，而本测试包里有**一份 dom-shim 的副本** ——
  //   再装一次会造出**第二个 document** 并覆写全局，
  //   于是 Teleport 的内容挂到了旧 document、而断言查的是新 document（永远是空）。
  //   这是 dom-shim 文件头自己记录过的“两份副本”陷阱。
  sectionA()
  await sectionB()
  await sectionC()
  await sectionD()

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
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过（UI 偏好 + 3 条 bug 修复）`)
}

await main()

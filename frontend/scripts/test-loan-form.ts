// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-loan-form.ts
 * 用途: 【组件级测试】把**真实的 LoanForm.vue** 挂起来，真的填数字、真的点「借款」，
 *       然后断言：请求有没有发出去 / 用户有没有看到提示。
 *
 * ★★ 为什么必须做到「挂起真实组件」这一层
 *   用户报告「输入非满额金额点借款**没有任何反应**（没有提示、没有请求）」。
 *   这类问题在纯逻辑测试里**测不出来** —— 因为"没反应"可能来自：
 *     · 按钮 disabled 条件写错（这一层只有真渲染才看得到）
 *     · 校验分支提前 return 且没给提示
 *     · store 里某个 guard 直接 return null
 *     · 请求发了但错误被吞掉
 *   所以本测试：
 *     ① 用真实的 Vue 运行时把组件挂到极简 DOM 上（scripts/dom-shim.mjs）
 *     ② 用真实的 Pinia + 真实 store
 *     ③ 只替换两处外部依赖：`@/api/loan`（记录请求）与 `element-plus`（记录提示）
 *     ④ 模拟「填值 → 点按钮」，再断言上面四个可能里的每一个
 *
 * ★ 覆盖场景
 *   A 非满额（100000 / 50000 / 1）→ **必须发出请求**
 *   B 满额（200000）→ 弹二次确认，确认后发请求
 *   C 二次确认取消 → **不发**请求（这是唯一"没反应"是正确行为的情形）
 *   D 非法输入（空 / 0 / 负数 / 文字）→ 不发请求，但**必须给提示**
 *   E 后端拒绝（LOAN_LIMIT_EXCEEDED / LOAN_ALREADY_ACTIVE / 网络异常）→ 必须给错误提示
 *   F 超过上限 → 不发请求 + 提示
 *   G 已有贷款 → 借款区隐藏（不是"点了没反应"）
 *   H 按钮 disabled 的真实条件（不能因为金额非满额就 disabled）
 */

import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import LoanForm from '../src/components/Loan/LoanForm.vue'
import { useLoanStore } from '../src/stores/loan'
import { useUserStore } from '../src/stores/user'
import {
  borrowCalls,
  repayCalls,
  resetLoanApiStub,
  setBorrowErrorCode,
  setBorrowNetworkError,
  setStatusOverride,
  defaultStatus,
} from './test-stub-loan-api'
import {
  messages,
  confirmCalls,
  resetElementStub,
  setNextConfirmResult,
} from './test-stub-element-plus'
import { ERROR_CODES } from './test-stub-request'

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

/** 挂载真实的 LoanForm，返回 { container, input, borrowButton, unmount } */
async function mountForm(options: { balance?: number } = {}) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(LoanForm, { size: 'lg' })
  app.use(pinia)
  app.mount(container)

  // 预置账户余额（LoanForm 的还款校验要用）
  const userStore = useUserStore()
  userStore.profile = { balance: options.balance ?? 100000 }

  // 等首次 fetchStatus + 渲染完成
  const loanStore = useLoanStore()
  await loanStore.fetchStatus()
  await nextTick()

  const inputs = container.find('input')
  const buttons = container.find('button')
  const borrowButton = buttons.find((b) => b.textContent.includes('借款'))

  return {
    container,
    loanStore,
    inputs,
    buttons,
    input: inputs[0] ?? null,
    borrowButton: borrowButton ?? null,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 模拟真实输入：设 value → 派发 input 事件（v-model 正是监听它） */
async function typeAmount(input: any, value: string): Promise<void> {
  input.value = value
  input.dispatchEvent({ type: 'input', target: input })
  await nextTick()
}

/** 模拟点击按钮 */
async function click(node: any): Promise<void> {
  node.dispatchEvent({ type: 'click', target: node })
  await nextTick()
  await nextTick()
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 非满额金额点「借款」—— 请求必须发出（用户报告的核心场景）')
  for (const amount of ['100000', '50000', '20000', '1']) {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('confirm')
    setStatusOverride(null)
    const form = await mountForm()

    check(form.borrowButton !== null, `金额 ${amount}：找到「借款」按钮`)
    if (form.borrowButton) {
      check(
        form.borrowButton.disabled === false,
        `金额 ${amount}：按钮**未**被禁用（禁用=点了没反应）`,
        `disabled=${form.borrowButton.disabled}`,
      )
    }

    if (form.input) await typeAmount(form.input, amount)
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    check(
      borrowCalls.length === 1,
      `金额 ${amount}：借款请求**已发出**（调用 ${borrowCalls.length} 次）`,
      borrowCalls.length ? `amount=${borrowCalls[0].amount}` : '★ 一次都没发出 = 静默失败！',
    )
    check(
      messages.length > 0,
      `金额 ${amount}：用户看到了提示`,
      messages.map((m) => `${m.kind}:${m.text}`).join(' | ') || '★ 一条提示都没有！',
    )
    form.unmount()
  }

  // =====================================================================
  section('B 段 · 满额（200000）—— 先弹二次确认，确认后发请求')
  {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('confirm')
    setStatusOverride(null)
    const form = await mountForm()
    if (form.input) await typeAmount(form.input, '200000')
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    check(confirmCalls.length === 1, '满额借款弹出了二次确认框', JSON.stringify(confirmCalls[0] ?? {}))
    check(borrowCalls.length === 1, '确认后发出了借款请求', `amount=${borrowCalls[0]?.amount}`)
    form.unmount()
  }

  // =====================================================================
  section('C 段 · 二次确认被取消 —— 不发请求（这是唯一「没反应」正确的情形）')
  {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('cancel')
    setStatusOverride(null)
    const form = await mountForm()
    if (form.input) await typeAmount(form.input, '150000')
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    check(confirmCalls.length === 1, '弹出了二次确认框')
    check(borrowCalls.length === 0, '取消后**没有**发请求（正确）')
    form.unmount()
  }

  // =====================================================================
  section('D 段 · 非法输入 —— 不发请求，但必须给提示（不允许静默）')
  for (const [label, value] of [
    ['空', ''],
    ['零', '0'],
    ['负数', '-100'],
    ['文字', 'abc'],
  ]) {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('confirm')
    setStatusOverride(null)
    const form = await mountForm()
    if (form.input) await typeAmount(form.input, value)
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    check(borrowCalls.length === 0, `${label}：不发请求`, `length=${borrowCalls.length}`)
    check(
      messages.length > 0,
      `${label}：**给了提示**（不能静默）`,
      messages.map((m) => `${m.kind}:${m.text}`).join(' | ') || '★ 静默失败！',
    )
    form.unmount()
  }

  // =====================================================================
  section('E 段 · 后端拒绝 —— 必须显示错误提示（不能静默吞掉）')
  const errorCases: Array<[string, () => void]> = [
    ['额度超限 LOAN_LIMIT_EXCEEDED', () => setBorrowErrorCode(ERROR_CODES.LOAN_LIMIT_EXCEEDED)],
    ['已有贷款 LOAN_ALREADY_ACTIVE', () => setBorrowErrorCode(ERROR_CODES.LOAN_ALREADY_ACTIVE)],
    ['参数非法 VALIDATION_ERROR', () => setBorrowErrorCode(ERROR_CODES.VALIDATION_ERROR)],
    ['服务不可用 DATABASE_UNAVAILABLE', () => setBorrowErrorCode(ERROR_CODES.DATABASE_UNAVAILABLE, '服务暂不可用', 503)],
    ['网络异常（非 ApiError）', () => setBorrowNetworkError()],
  ]
  for (const [label, setup] of errorCases) {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('confirm')
    setStatusOverride(null)
    setup()

    const form = await mountForm()
    if (form.input) await typeAmount(form.input, '50000')
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    const errors = messages.filter((m) => m.kind === 'error' || m.kind === 'warning')
    check(borrowCalls.length === 1, `${label}：请求已发出`)
    check(
      errors.length > 0,
      `${label}：**显示了错误提示**`,
      errors.map((m) => m.text).join(' | ') || '★ 后端拒绝了却什么都不说！',
    )
    form.unmount()
  }

  // =====================================================================
  section('F 段 · 超过可借上限 —— 不发请求 + 提示')
  {
    resetLoanApiStub()
    resetElementStub()
    setNextConfirmResult('confirm')
    setStatusOverride(null)
    const form = await mountForm()
    if (form.input) await typeAmount(form.input, '300000')
    if (form.borrowButton) await click(form.borrowButton)
    await sleep(10)

    check(borrowCalls.length === 0, '超上限：不发请求')
    check(messages.length > 0, '超上限：给了提示', messages.map((m) => m.text).join(' | '))
    form.unmount()
  }

  // =====================================================================
  section('G 段 · 已有未结清贷款 —— 借款区隐藏（而不是“点了没反应”）')
  {
    resetLoanApiStub()
    resetElementStub()
    setStatusOverride({
      has_loan: true,
      total_debt: 50000,
      accrued_interest: 2500,
      loan: {
        id: 1,
        user_id: 1,
        principal: 50000,
        remaining: 50000,
        interest: 2500,
        total_debt: 52500,
        borrowed_at: new Date().toISOString(),
        due_at: null,
        repaid_at: null,
        status: 'active',
      },
    })
    const form = await mountForm()
    check(form.borrowButton === null, '借款按钮**不再渲染**（而不是渲染出来点了没反应）')
    // 「还款」按钮应当存在
    const repayButton = form.buttons.find((b) => b.textContent.includes('还款'))
    check(repayButton !== undefined, '出现了「还款」按钮')
    form.unmount()
  }

  // =====================================================================
  section('H 段 · 按钮 disabled 条件的真实取值（非满额绝不能被禁用）')
  {
    resetLoanApiStub()
    resetElementStub()
    setStatusOverride(null)
    const form = await mountForm()
    if (form.input) await typeAmount(form.input, '100000')
    check(
      form.borrowButton?.disabled === false,
      '填 100000 时按钮可用',
      `disabled=${form.borrowButton?.disabled}`,
    )
    // 「借满」按钮也应可用（它把输入填成可借额度）
    const fillMax = form.buttons.find((b) => b.textContent.includes('借满'))
    check(fillMax !== undefined, '存在「借满」快捷按钮')
    form.unmount()
  }

  // =====================================================================
  section('I 段 · 还款路径也必须有提示（同样不允许静默）')
  {
    resetLoanApiStub()
    resetElementStub()
    setStatusOverride({
      has_loan: true,
      total_debt: 52500,
      accrued_interest: 2500,
      loan: {
        id: 1,
        user_id: 1,
        principal: 50000,
        remaining: 50000,
        interest: 2500,
        total_debt: 52500,
        borrowed_at: new Date().toISOString(),
        due_at: null,
        repaid_at: null,
        status: 'active',
      },
    })
    const form = await mountForm()
    const repayButton = form.buttons.find((b) => b.textContent.includes('还款'))
    // 不填金额直接点还款 → 应当提示“请输入有效的还款金额”
    if (repayButton) await click(repayButton)
    await sleep(10)
    check(repayCalls.length === 0, '未填金额：不发请求')
    check(messages.length > 0, '未填金额：给了提示', messages.map((m) => m.text).join(' | '))
    form.unmount()
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  console.log(`结论：${CHECKS.length - failed.length}/${CHECKS.length} 项通过`)
  for (const f of failed) console.log(`  ❌ ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
  console.log('='.repeat(88))
  if (failed.length > 0) process.exitCode = 1
}

await main()

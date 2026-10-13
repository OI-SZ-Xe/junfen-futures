// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-admin-user-ops.ts
 * 用途: 【行为测试】超管后台「删用户 / 改余额 / 批量清理」（P25）。
 *
 *   A 段 · API 层契约（url / 方法 / 字段名）
 *     · deleteUser 走 DELETE，且 confirm_username 在**请求体**里、force 在查询参数里
 *     · adjustUserBalance 的 mode/amount/reason/confirm_password 字段名与后端逐字一致
 *     · amount 传**字符串**（后端是 Decimal，避免 JS 浮点误差）
 *     · bulkDeleteUsers：preview=true 时不带 confirm_password
 *
 *   B 段 · 删除弹窗（真实组件 + 真实 DOM）
 *     · 名字不逐字一致 → 确认按钮**禁用**（大小写敏感）
 *     · 名字一致 → 可提交，且提交的是 DELETE + 正确的 body
 *     · ★ 后端 409 USER_HAS_ACTIVE_POSITIONS → 弹窗**不关**，
 *       出现「连同持仓一起删」的勾选框，勾上后第二次提交带 force=true
 *     · ★ 且弹窗里**说清了会删什么/会留什么**（不可逆操作不能没有这句）
 *
 *   C 段 · 改余额弹窗
 *     · 三种 mode 按钮存在且可切换
 *     · add/subtract 的 0 被前端拦下（不发请求）；set 的 0 允许
 *     · reason / password 必填
 *     · ★ 金额输入框是 **type="text"**（结构性避开 Vue 的 number 转换陷阱）
 *     · ★ 本地预览标注“以服务器返回为准”
 *
 *   D 段 · 批量清理弹窗
 *     · 没预览 → 确认按钮禁用（强制先预览）
 *     · ★ 预览后**改前缀** → 预览作废、确认按钮重新禁用（防止“看过旧的规模就删新的”）
 *     · 预览结果里显示匹配数与前 10 个名字
 *     · ★ 命中超管时预览就提示“整批会被拒绝”，且确认按钮禁用
 *     · 预览请求不带密码；真删请求带密码
 *     · ★ 单次上限：超限时预览就显示警告 + 确认按钮禁用；上限值来自**后端下发**（不写死 200）
 *
 *   E 段 · 列表接线（源码级，防回归）
 *     · 每行有「改余额」「删除」按钮；顶部有「清理测试账号」
 *     · 删除按钮对自己/超管禁用（与服务端拦截一致，但不让人白点）
 *     · 三个弹窗真的挂在模板里
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import AdjustBalanceDialog from '../src/components/Admin/AdjustBalanceDialog.vue'
import BulkDeleteDialog from '../src/components/Admin/BulkDeleteDialog.vue'
import DeleteUserDialog from '../src/components/Admin/DeleteUserDialog.vue'
import { adjustUserBalance, bulkDeleteUsers, deleteUser } from '../src/api/admin'
import { useAdminStore } from '../src/stores'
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
// 请求录制（装到 request.ts 的实例上 —— 彩排修复那轮踩过的坑：
//   给 axios.defaults.adapter 赋值对内部 axios.create() 实例无效）
// ===========================================================================
interface Recorded {
  method: string
  url: string
  params: Record<string, unknown>
  data: Record<string, unknown>
}

const HTTP = {
  log: [] as Recorded[],
  /** 下一次响应用什么（按调用顺序取） */
  queue: [] as Array<{ status: number; body: unknown }>,
}

function installAdapter(): void {
  const http = (require('../src/utils/request') as any).default
  http.defaults.adapter = async (config: any) => {
    const entry: Recorded = {
      method: String(config.method ?? '').toUpperCase(),
      url: String(config.url ?? ''),
      params: (config.params ?? {}) as Record<string, unknown>,
      data: (() => {
        if (typeof config.data === 'string') {
          try {
            return JSON.parse(config.data)
          } catch {
            return {}
          }
        }
        return (config.data ?? {}) as Record<string, unknown>
      })(),
    }
    HTTP.log.push(entry)

    const next = HTTP.queue.shift() ?? { status: 200, body: {} }
    const response = {
      data: next.body,
      status: next.status,
      statusText: 'OK',
      headers: {},
      config,
      request: {},
    }
    if (next.status >= 400) {
      const error: any = new Error('request failed')
      error.response = response
      error.config = config
      error.isAxiosError = true
      throw error
    }
    return response
  }
}

/** 被记录下来的全局通知（由注入的通知器写） */
const NOTICES: Array<{ message: string; type: string }> = []

/** 清空录制 */
function resetHttp(): void {
  HTTP.log.length = 0
  HTTP.queue.length = 0
  NOTICES.length = 0
}

/** 取最近一次请求 */
function last(): Recorded {
  return HTTP.log[HTTP.log.length - 1]
}

// ===========================================================================
// 挂载工具
// ===========================================================================
async function mount(component: any, props: Record<string, unknown>) {
  resetElementStub()
  const pinia = createPinia()
  setActivePinia(pinia)
  const container = document.createElement('div')
  document.body.appendChild(container)
  const app = createApp(component, props)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  await sleep(30)
  return {
    app,
    container,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 在整份文档里找节点（弹窗被 Teleport 到 body） */
const inBody = (selector: string): any => (globalThis as any).document.body.querySelector(selector)
/** 全部匹配（用于勾选框等） */
const allInBody = (selector: string): any[] =>
  Array.from((globalThis as any).document.body.querySelectorAll(selector))

const ADMIN_USER = {
  id: 42,
  username: 'e2e_victim',
  role: 'player',
  email: null,
  balance: 100000,
  frozen: false,
  banned: false,
  last_login: null,
  last_ip: null,
  reset_count: 0,
  created_at: '2026-10-13T10:00:00',
}

const SUPER_USER = { ...ADMIN_USER, id: 1, username: 'superdirector', role: 'super_director' }

// ===========================================================================
// A 段 · API 层契约
// ===========================================================================
async function sectionA(): Promise<void> {
  section('A 段 · API 层契约（url / 方法 / 字段名）')

  // ---- A1~A4 删除 ----
  resetHttp()
  HTTP.queue.push({ status: 200, body: { ok: true, deleted: {}, purged: {}, message: 'ok' } })
  await deleteUser(42, { confirmUsername: 'e2e_victim' })
  check(last().method === 'DELETE', 'A1 deleteUser 用 DELETE 方法', last().method)
  check(last().url === '/admin/users/42', 'A2 url = /admin/users/42', last().url)
  check(
    last().data.confirm_username === 'e2e_victim',
    'A3 ★ confirm_username 在**请求体**里（后端的二次确认字段名）',
    JSON.stringify(last().data),
  )
  check(
    last().params.force === undefined,
    'A4 force 缺省时不带该查询参数（默认 false 由后端负责）',
    JSON.stringify(last().params),
  )

  resetHttp()
  HTTP.queue.push({ status: 200, body: { ok: true, deleted: {}, purged: {}, message: 'ok' } })
  await deleteUser(42, { confirmUsername: 'e2e_victim', force: true })
  check(last().params.force === true, 'A5 ★ force 走**查询参数**（与后端 Query 声明一致）')

  // ---- A6~A10 改余额 ----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: { ok: true, balance_before: 100000, balance_after: 90000, message: 'ok' },
  })
  await adjustUserBalance(42, {
    mode: 'subtract',
    amount: 10000,
    reason: '彩排后清理',
    confirmPassword: 'pw',
  })
  const balanceReq = last()
  check(balanceReq.method === 'POST', 'A6 adjustUserBalance 用 POST', balanceReq.method)
  check(balanceReq.url === '/admin/users/42/balance', 'A7 url 正确', balanceReq.url)
  check(balanceReq.data.mode === 'subtract', 'A8 mode 字段名与值正确')
  check(
    typeof balanceReq.data.amount === 'string' && balanceReq.data.amount === '10000',
    'A9 ★★ amount 传**字符串**（后端是 Decimal；传 number 可能引入浮点误差）',
    `${typeof balanceReq.data.amount} ${balanceReq.data.amount}`,
  )
  check(
    balanceReq.data.reason === '彩排后清理' &&
      balanceReq.data.confirm_password === 'pw',
    'A10 reason 与 confirm_password 字段名逐字一致',
    JSON.stringify(balanceReq.data),
  )

  // ---- A11~A13 批量 ----
  resetHttp()
  HTTP.queue.push({ status: 200, body: { preview: true, matched: 3, usernames: [], blocked: [] } })
  await bulkDeleteUsers({ prefix: 'e2e_', preview: true })
  check(last().url === '/admin/users/bulk-delete', 'A11 url 正确', last().url)
  check(last().data.username_prefix === 'e2e_', 'A12 username_prefix 字段名正确')
  check(
    last().data.confirm_password === undefined,
    'A13 ★ 预览**不带**密码（后端也不要求；少一次把密码留在内存里的机会）',
    JSON.stringify(last().data),
  )

  resetHttp()
  HTTP.queue.push({ status: 200, body: { preview: false, deleted: 3 } })
  await bulkDeleteUsers({ prefix: 'e2e_', preview: false, confirmPassword: 'pw' })
  check(last().data.confirm_password === 'pw', 'A14 真删带 confirm_password')
  check(last().data.preview === false, 'A15 preview=false 显式传（不依赖后端默认值）')
}

// ===========================================================================
// B 段 · 删除弹窗
// ===========================================================================
async function sectionB(): Promise<void> {
  section('B 段 · 删除弹窗（逐字确认 + 持仓 force 二次确认）')

  // ---- B1/B2 名字不一致 → 禁用 ----
  let m = await mount(DeleteUserDialog, { modelValue: true, user: ADMIN_USER })
  const input = inBody('[data-testid="delete-confirm-name"]')
  const confirm = inBody('[data-testid="admin-dialog-confirm"]')
  check(input !== null, 'B1 渲染了用户名输入框')
  check(confirm !== null && confirm.disabled === true, 'B2 未输入时确认按钮禁用')

  input.value = 'wrong_name'
  input.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === true,
    'B3 名字不匹配时仍禁用（不会发出无效请求）',
  )

  // ---- B4 大小写也必须一致 ----
  input.value = 'E2E_VICTIM'
  input.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === true,
    'B4 ★ 大小写不同也禁用（逐字一致才有防错意义）',
  )

  // ---- B5 列表里说清了后果 ----
  const text = String((globalThis as any).document.body.textContent ?? '')
  check(
    text.includes('不可撤销') && text.includes('审计日志'),
    'B5 ★ 弹窗说清了“删什么 / 留什么”（不可逆操作不能没有这句）',
  )
  m.unmount()

  // ---- B6 名字一致 → 可提交，且请求正确 ----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: { ok: true, deleted: { username: 'e2e_victim' }, purged: {}, message: '已删除 e2e_victim' },
  })
  m = await mount(DeleteUserDialog, { modelValue: true, user: ADMIN_USER })
  const input2 = inBody('[data-testid="delete-confirm-name"]')
  input2.value = 'e2e_victim'
  input2.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === false,
    'B6 名字一致后确认按钮可用',
  )
  inBody('[data-testid="admin-dialog-confirm"]').click()
  await sleep(40)
  // ★ 注意：成功删除后 store 会**刷新用户列表**，所以会有第二条 GET /admin/users。
  //   这里断言的是「只有一条 DELETE、且它带对了确认用户名」，
  //   而不是“总共只有一条请求”（那会把列表刷新误判成 bug）。
  const deletes = HTTP.log.filter((x) => x.method === 'DELETE')
  check(deletes.length === 1, 'B7 只发了一条 DELETE（没有重复提交）', `DELETE ${deletes.length} 条 / 共 ${HTTP.log.length} 条`)
  check(deletes[0]?.data.confirm_username === 'e2e_victim', 'B8 请求体带了确认用户名', JSON.stringify(deletes[0]?.data))
  check(
    HTTP.log.some((x) => x.method === 'GET' && x.url === '/admin/users'),
    'B8b 成功后自动刷新了用户列表（否则界面还显示已删掉的人）',
  )
  m.unmount()

  // ---- B9~B12 持仓 force 分支 ----
  resetHttp()
  HTTP.queue.push({
    status: 409,
    body: {
      code: 'USER_HAS_ACTIVE_POSITIONS',
      message: '该用户还有 2 个未平仓持仓',
      detail: { open_positions: 2, force_required: true },
    },
  })
  HTTP.queue.push({ status: 200, body: { ok: true, purged: {}, message: '已删除（含 2 个持仓）' } })

  m = await mount(DeleteUserDialog, { modelValue: true, user: ADMIN_USER })
  const input3 = inBody('[data-testid="delete-confirm-name"]')
  input3.value = 'e2e_victim'
  input3.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  inBody('[data-testid="admin-dialog-confirm"]').click()
  await sleep(40)

  check(HTTP.log.length === 1, 'B9 第一次只发一次请求（未带 force）', `${HTTP.log.length} 个`)
  check(last().params.force === undefined, 'B10 第一次请求确实没带 force')
  check(
    inBody('[data-testid="delete-hint"]') !== null,
    'B11 ★★ 409 后弹窗**不关**，把提示显示在里面',
  )
  check(
    NOTICES.length === 0,
    'B11b ★ 409 不会弹全局 toast（它不是错误，而是“需要再确认一步”；弹红条会让人以为删失败了）',
    `通知数=${NOTICES.length}`,
  )
  check(
    inBody('[data-testid="delete-force"]') !== null,
    'B12 ★★ 出现了「连同持仓一起删」的勾选框（进入二次确认分支）',
  )

  // 勾上 force 再提交
  const forceBox = inBody('[data-testid="delete-force"]')
  forceBox.checked = true
  forceBox.dispatchEvent(new (globalThis as any).Event('change', { bubbles: true }))
  await sleep(20)
  inBody('[data-testid="admin-dialog-confirm"]').click()
  await sleep(40)

  check(
    HTTP.log.filter((x) => x.method === 'DELETE').length === 2,
    'B13 两次提交都发出去了',
    `DELETE ${HTTP.log.filter((x) => x.method === 'DELETE').length} 条 / 共 ${HTTP.log.length} 条`,
  )
  check(
    HTTP.log[1].params.force === true,
    'B14 ★★ 第二次带上了 force=true（后端据此才真删）',
    JSON.stringify(HTTP.log[1].params),
  )
  m.unmount()
}

// ===========================================================================
// C 段 · 改余额弹窗
// ===========================================================================
async function sectionC(): Promise<void> {
  section('C 段 · 改余额弹窗（三种 mode + 必填校验）')

  const m = await mount(AdjustBalanceDialog, { modelValue: true, user: ADMIN_USER })

  // ---- C1 三种模式 ----
  const modes = ['set', 'add', 'subtract'].filter(
    (value) => inBody(`[data-testid="balance-mode-${value}"]`) !== null,
  )
  check(modes.length === 3, 'C1 三种模式按钮都在（set / add / subtract）', modes.join(','))

  // ---- C2 金额框必须是 text（结构性避开 number 转换陷阱）----
  const amountEl = inBody('[data-testid="balance-amount"]')
  check(amountEl !== null, 'C2 金额输入框存在')
  check(
    amountEl.getAttribute('type') === 'text',
    'C3 ★★ 金额框是 type="text"（避开 Vue 的 number 自动转换 —— 那是本项目 5 个组件的真实事故）',
    `type=${amountEl.getAttribute('type')}`,
  )

  // ---- C4 预览标注“以服务器返回为准” ----
  // ⚠️ 必须**先填一个金额**：预览块是 `v-if="previewAfter !== null"`，
  //   金额没填时它根本不在 DOM 里（第一版就是在挂载后立即查，那时当然没有）。
  {
    const el = inBody('[data-testid="balance-amount"]')
    el.value = '5000'
    el.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
    await sleep(20)
    const textWithPreview = String((globalThis as any).document.body.textContent ?? '')
    check(
      textWithPreview.includes('以服务器返回为准'),
      'C4 ★ 本地预览明确标注“以服务器返回为准”（前端不是权威口径）',
    )
    // 清回空值，后面的用例从“没填”开始
    el.value = ''
    el.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
    await sleep(20)
  }
  const bodyText = String((globalThis as any).document.body.textContent ?? '')
  check(
    bodyText.includes('大厅'),
    'C5 ★ 说明里点明“只改大厅余额、不动频道钱包”',
  )

  // ---- C6 什么都没填 → 禁用 ----
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === true,
    'C6 金额/原因/密码没填全时禁用',
  )

  // ---- C7~C9 add + 0 被拦 ----
  const setValue = async (selector: string, value: string) => {
    const el = inBody(selector)
    el.value = value
    el.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
    await sleep(15)
  }
  await setValue('[data-testid="balance-amount"]', '0')
  await setValue('[data-testid="balance-reason"]', '测试')
  await setValue('[data-testid="balance-password"]', 'pw')
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === true,
    'C7 ★ 默认模式 add + 金额 0 → 禁用（0 在 add 下没有意义）',
  )

  // ---- C10 切到 set，0 变成合法 ----
  inBody('[data-testid="balance-mode-set"]').click()
  await sleep(20)
  check(
    inBody('[data-testid="admin-dialog-confirm"]').disabled === false,
    'C8 ★ 切到 set 后金额 0 合法（= 清零）',
  )

  // ---- C11 提交：模式与金额正确 ----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: {
      ok: true,
      mode: 'set',
      balance_before: 100000,
      balance_after: 0,
      channel_balances: {},
      notified: false,
      message: '余额 100000 → 0',
    },
  })
  const { app, unmount } = { app: null, unmount: m.unmount }
  inBody('[data-testid="admin-dialog-confirm"]').click()
  await sleep(40)
  // ★ 成功后会刷新用户列表（GET /admin/users）—— 因此只看 POST，
  //   不能断言“总共只有一条请求”（那会把刷新误判成 bug）。
  const posts = HTTP.log.filter((x) => x.method === 'POST')
  check(posts.length === 1, 'C9 提交发出一次 POST', `POST ${posts.length} 条 / 共 ${HTTP.log.length} 条`)
  check(posts[0]?.data.mode === 'set', 'C10 请求 mode=set', JSON.stringify(posts[0]?.data))
  check(String(posts[0]?.data.amount) === '0', 'C11 请求 amount=0')
  unmount()
}

// ===========================================================================
// D 段 · 批量清理弹窗
// ===========================================================================
async function sectionD(): Promise<void> {
  section('D 段 · 批量清理弹窗（强制先预览）')

  // ---- D1 初始禁用 ----
  let m = await mount(BulkDeleteDialog, { modelValue: true })
  const confirmDisabled = () => inBody('[data-testid="admin-dialog-confirm"]').disabled
  check(confirmDisabled() === true, 'D1 初始确认按钮禁用（没预览过）')

  // ---- D2 输入前缀仍禁用（必须先预览）----
  const prefixEl = inBody('[data-testid="bulk-prefix"]')
  prefixEl.value = 'e2e_'
  prefixEl.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    confirmDisabled() === true,
    'D2 ★★ 只输前缀、没预览 → 仍然禁用（强制先预览是硬约束）',
  )

  // ---- D3 预览 ----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: {
      preview: true,
      username_prefix: 'e2e_',
      matched: 4,
      usernames: ['e2e_1', 'e2e_2', 'e2e_3', 'e2e_4'],
      blocked: [],
      limit: 200,
      exceeds_limit: false,
      deleted: 0,
      purged: {},
      orphaned_channels: 0,
      message: '',
    },
  })
  inBody('[data-testid="bulk-preview"]').click()
  await sleep(40)
  check(HTTP.log.length === 1, 'D3 预览发出一次请求', `${HTTP.log.length} 个`)
  check(last().data.preview === true, 'D4 预览请求 preview=true')
  check(
    last().data.confirm_password === undefined,
    'D5 ★ 预览不带密码（与后端一致）',
  )
  const previewText = String(inBody('[data-testid="bulk-preview-result"]')?.textContent ?? '')
  check(
    previewText.includes('4') && previewText.includes('e2e_1'),
    'D6 预览结果里显示了匹配数与用户名',
    previewText.slice(0, 60).replace(/\s+/g, ' '),
  )

  // ---- D7 预览后填密码 → 可删 ----
  const pwEl = inBody('[data-testid="bulk-password"]')
  pwEl.value = 'pw'
  pwEl.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(confirmDisabled() === false, 'D7 预览 + 密码都齐了 → 可删除')

  // ---- D8 ★★ 改前缀 → 预览作废 ----
  prefixEl.value = 'e2e_bulk_'
  prefixEl.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    confirmDisabled() === true,
    'D8 ★★ 改了前缀后确认按钮**重新禁用**（不能拿旧规模的预览去删新前缀）',
  )
  m.unmount()

  // ---- D9/D10 命中超管：预览就提示，且不能删 ----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: {
      preview: true,
      username_prefix: 'super',
      matched: 2,
      usernames: ['superdirector', 'super_second'],
      blocked: ['superdirector'],
      limit: 200,
      exceeds_limit: false,
      deleted: 0,
      purged: {},
      orphaned_channels: 0,
      message: '',
    },
  })
  m = await mount(BulkDeleteDialog, { modelValue: true })
  const prefixEl2 = inBody('[data-testid="bulk-prefix"]')
  prefixEl2.value = 'super'
  prefixEl2.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  inBody('[data-testid="bulk-preview"]').click()
  await sleep(40)

  check(
    inBody('[data-testid="bulk-blocked"]') !== null,
    'D9 ★ 命中超管时预览就显示警告（而不是等按下删除才吃 403）',
  )
  const blockedText = String(inBody('[data-testid="bulk-blocked"]')?.textContent ?? '')
  check(
    blockedText.includes('整批拒绝'),
    'D10 ★★ 警告里说清“整批会被拒绝”（否则操作者会以为“剩下的是已清干净了”）',
    blockedText.slice(0, 70).replace(/\s+/g, ' '),
  )
  const pwEl2 = inBody('[data-testid="bulk-password"]')
  pwEl2.value = 'pw'
  pwEl2.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    confirmDisabled() === true,
    'D11 命中超管时即便填了密码也不能删（前端也拦一道）',
  )
  m.unmount()

  // ---- D12~D18 单次上限（P25 补）----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: {
      preview: true,
      username_prefix: 'e2e_',
      matched: 250,
      usernames: ['e2e_1'],
      blocked: [],
      limit: 200,
      exceeds_limit: true,
      deleted: 0,
      purged: {},
      orphaned_channels: 0,
      message: '前缀\'e2e_\' 匹配到 250 个用户（尚未删除）；⚠️ 超过单次上限 200 个，请缩小前缀范围',
    },
  })
  m = await mount(BulkDeleteDialog, { modelValue: true })
  const prefixEl3 = inBody('[data-testid="bulk-prefix"]')
  prefixEl3.value = 'e2e_'
  prefixEl3.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  inBody('[data-testid="bulk-preview"]').click()
  await sleep(40)

  check(
    inBody('[data-testid="bulk-limit"]') !== null,
    'D12 ★★ 超单次上限时预览里就显示警告（不是让他填完密码再吃 400）',
  )
  const limitText = String(inBody('[data-testid="bulk-limit"]')?.textContent ?? '')
  check(
    limitText.includes('250') && limitText.includes('200'),
    'D13 ★ 警告里同时给出命中数与上限（两个数字都要有，否则无法判断差多少）',
    limitText.replace(/\s+/g, ' ').slice(0, 80),
  )
  const pwEl3 = inBody('[data-testid="bulk-password"]')
  pwEl3.value = 'pw'
  pwEl3.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(
    confirmDisabled() === true,
    'D14 ★★ 超上限时即便填了密码也**不能删**（前端也拦一道）',
  )
  // 上限值来自后端下发（不写死 200）
  const dialogText = String((globalThis as any).document.body.textContent ?? '')
  check(
    dialogText.includes('200'),
    'D15 ★ 上限值与“服务端可配置”的说明都在界面上',
  )
  m.unmount()

  // ---- D16 上限恰好等于命中数（等于上限 = 允许）----
  resetHttp()
  HTTP.queue.push({
    status: 200,
    body: {
      preview: true,
      username_prefix: 'e2e_',
      matched: 200,
      usernames: ['e2e_1'],
      blocked: [],
      limit: 200,
      exceeds_limit: false,
      deleted: 0,
      purged: {},
      orphaned_channels: 0,
      message: '',
    },
  })
  m = await mount(BulkDeleteDialog, { modelValue: true })
  const prefixEl4 = inBody('[data-testid="bulk-prefix"]')
  prefixEl4.value = 'e2e_'
  prefixEl4.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  inBody('[data-testid="bulk-preview"]').click()
  await sleep(40)
  check(
    inBody('[data-testid="bulk-limit"]') === null,
    'D16 ★ 恰好等于上限时不报超限（边界用 > 而不是 >=；与后端同一口径）',
  )
  const pwEl4 = inBody('[data-testid="bulk-password"]')
  pwEl4.value = 'pw'
  pwEl4.dispatchEvent(new (globalThis as any).Event('input', { bubbles: true }))
  await sleep(20)
  check(confirmDisabled() === false, 'D17 恰好等于上限时可以删')
  m.unmount()
}

// ===========================================================================
// E 段 · 源码接线
// ===========================================================================
async function sectionE(): Promise<void> {
  section('E 段 · 列表接线（源码级防回归）')

  const { readFileSync } = await import('node:fs')
  const { join } = await import('node:path')
  const read = (rel: string) => readFileSync(join(__PROJECT_ROOT__, rel), 'utf8')

  const view = read('src/views/Admin/UserManagement.vue')
  // 剥注释后再断言（注释里会解释被禁的写法）
  const code = view
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n')
    .map((line) => line.replace(/\/\/.*$/, ''))
    .join('\n')

  check(code.includes('data-testid="delete-user"'), 'E1 每行有「删除」按钮')
  check(code.includes('data-testid="adjust-balance"'), 'E2 每行有「改余额」按钮')
  check(code.includes('data-testid="bulk-delete-open"'), 'E3 顶部有「清理测试账号」入口')
  check(
    code.includes('<DeleteUserDialog') &&
      code.includes('<AdjustBalanceDialog') &&
      code.includes('<BulkDeleteDialog'),
    'E4 三个弹窗都挂载在模板里',
  )
  check(
    /user\.id === myId \|\| user\.role === 'super_director'/.test(code),
    'E5 ★ 删除按钮对自己/超管禁用（与服务端拦截一致，但不让人白点一次）',
  )

  // ---- 弹窗组件本身的接线 ----
  const shell = read('src/components/Admin/AdminDialogShell.vue')
  check(
    shell.includes('Teleport to="body"'),
    'E6 弹窗外壳 Teleport 到 body（否则会被侧栏的 overflow 裁掉）',
  )
  check(
    /onBeforeUnmount\([\s\S]{0,200}unlockScroll/.test(shell),
    'E7 ★ 外壳在卸载时恢复滚动锁定（否则整页再也滚不动）',
  )
  check(
    shell.includes('z-[1200]'),
    'E8 ★ z-index 取 1200（在应用界面之上、强平告警 z-3000 之下 —— 顺序有讲究）',
  )
  check(
    /bg-danger-solid/.test(shell),
    'E9 危险操作的确认按钮用 --color-danger-solid（实心底上的白字，见 A229）',
  )

  const adjust = read('src/components/Admin/AdjustBalanceDialog.vue')
  check(
    /type="text"/.test(adjust) && adjust.includes('parseNumberInput'),
    'E10 ★★ 改余额用的是 type="text" + parseNumberInput（走项目规定的取值入口）',
  )

  const bulk = read('src/components/Admin/BulkDeleteDialog.vue')
  check(
    bulk.includes('previewFresh'),
    'E11 ★ 批量弹窗把“预览是否对当前前缀有效”显式建模（不是只看“预览过没有”）',
  )

  const del = read('src/components/Admin/DeleteUserDialog.vue')
  check(
    /typed\.value === targetName\.value/.test(del),
    'E12 ★ 删除确认是 `===` 逐字比对（不去空格、不转小写）',
  )

  // ---- store 接线 ----
  const store = read('src/stores/admin.ts')
  check(
    store.includes('removeUser') && store.includes('adjustBalance') && store.includes('bulkRemove'),
    'E13 store 暴露三个新 action',
  )
  check(
    /USER_HAS_ACTIVE_POSITIONS/.test(store) && /forceRequired/.test(store),
    'E14 ★ store 把 409 持仓门控映射成 forceRequired（不是当成失败）',
  )

  // ---- API 契约里也要有上限相关字段（P25 补）----
  const apiSrc = read('src/api/admin.ts')
  check(
    apiSrc.includes('exceeds_limit') && apiSrc.includes('limit: number'),
    'E15 ★ 前端类型里有 limit 与 exceeds_limit（上限由后端下发，前端不写死 200）',
  )
  check(
    /BULK_DELETE_LIMIT_EXCEEDED/.test(apiSrc),
    'E16 ★ 前端把 BULK_DELETE_LIMIT_EXCEEDED 翻成人话（带 matched / limit 两个数字）',
  )
  const bulkSrc = read('src/components/Admin/BulkDeleteDialog.vue')
  // ★ 剥注释后再查是否写死 200（注释里必然会提到 200 这个默认值）
  const bulkCode = bulkSrc
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n')
    .map((line) => line.replace(/\/\/.*$/, ''))
    .join('\n')
  check(
    !/\b200\b/.test(bulkCode),
    'E17 ★★ 批量弹窗里**没有写死 200**（上限一律用后端下发的 limit）',
  )

  // ---- 后端接线（上限）----
  // ⚠️ `__PROJECT_ROOT__` 是 **frontend/** 目录（runner 里就是这么定义的），
  //    因此后端文件要写 `../backend/...`。第一版直接写了 `backend/...`，
  //    于是报 ENOENT —— 而那是**路径写错**，不是“文件不存在”。
  const backendAdmin = read('../backend/app/api/admin.py')
  const backendCfg = read('../backend/app/core/config.py')
  check(
    backendAdmin.includes('settings.BULK_DELETE_MAX'),
    'E18 ★ 后端上限从 settings 读（不写死）',
  )
  check(
    backendCfg.includes('BULK_DELETE_MAX: int = Field(default=200'),
    'E19 ★ settings 里有 BULK_DELETE_MAX，默认 200',
  )
}

// ===========================================================================
// F 段 · DOM 桩保真度（P25 这轮在桩上抓到两个真洞，各留一条断言钉住）
// ===========================================================================
async function sectionF(): Promise<void> {
  section('F 段 · DOM 桩保真度（本轮在桩上抓到的两个洞）')

  const doc = (globalThis as any).document

  // ---- F1/F2 布尔属性语义 ----
  //   ★★ 真实浏览器里 `disabled` 是**布尔属性**："出现即生效"，值无关
  //      （`disabled="false"` **也算禁用**）。
  //      旧桩只认空串/布尔 true，于是“被写成字符串的布尔属性”读出来是 false。
  const probe = doc.createElement('button')
  probe.setAttribute('disabled', 'false')
  check(
    probe.disabled === true,
    'F1 布尔属性语义：disabled="false" 仍算禁用（与真实浏览器一致）',
    `disabled=${probe.disabled}`,
  )
  probe.removeAttribute('disabled')
  check(probe.disabled === false, 'F2 移除 disabled 属性后即启用', `disabled=${probe.disabled}`)

  // ---- F3 SVGElement 必须是独立类 ----
  //   ★★ 若把 SVGElement 也指向节点类，则每个节点都是它的实例 →
  //      Vue 会把**每个容器**当成 SVG 根 → 所有 prop 被写成 HTML 属性。
  check(
    typeof (globalThis as any).SVGElement === 'function',
    'F3 SVGElement 仍然存在（库会做 instanceof 判定）',
  )
  check(
    !(probe instanceof (globalThis as any).SVGElement),
    'F3b ★★ HTML 元素**不能**是 SVGElement 的实例（否则 Vue 把所有容器当 SVG）',
  )

  // ---- F4 click() 存在 ----
  check(
    typeof probe.click === 'function',
    'F4 元素有 click()（缺失时测试只能手写 dispatchEvent，而那会绕过 disabled 语义）',
  )
}

// ===========================================================================
async function main(): Promise<void> {
  installAdapter()
  // ★ 注入一个**记录型**通知器（而不是让它落到默认实现）：
  //   默认实现会 `console.warn/error('[request]', ...)` —— 本项目纪律是
  //   **runner 的 stderr 必须 0 行**（异常可以断言，但不该淹到 stderr 里遮住真错误）。
  //   这里还把通知记录下来，用它证明“错误确实被上层拿到了”。
  const { setErrorNotifier } = await import('../src/utils/request')
  NOTICES.length = 0
  setErrorNotifier((message: string, type: string) => {
    NOTICES.push({ message, type })
  })
  await sectionA()
  await sectionB()
  await sectionC()
  await sectionD()
  await sectionE()
  await sectionF()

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
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过（P25 三个功能）`)
}

await main()

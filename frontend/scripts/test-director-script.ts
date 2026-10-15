// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-director-script.ts
 * 用途: 【行为测试】导演剧本库 —— 一键加载剧情（task 3）。
 *
 *   A 段 · API 层契约（这一段的由来：我第一版写错了 `request.get/delete` 的参数位置）
 *     · 列表 / 进度：`channel_id` 走**查询参数**（第二参就是 params）
 *     · 删除：`channel_id` 走**请求体**（必须放第三参 options.data，放第二参会变成 query）
 *     · 删除的剧本名要 URL 编码（名字允许中文，含 `/` 会被后端拒绝）
 *     · 保存 / 运行 / 中止：字段名与后端逐字一致（snake_case）
 *
 *   B 段 · store（进度计算与轮询停机）
 *     · ★ 进度用 done_steps/total_steps，**不是** current_step
 *     · 跑完 → 轮询自动停（否则控制台一开着就永远在请求）
 *     · reset() 清掉剧本（换频道不该看到上一场的剧本）
 *
 *   C 段 · 面板 DOM（真实组件）
 *     · 空列表 → 提示 + 引导（含 seed_scripts 命令）
 *     · 有剧本 → 每行都有 运行/编辑/删除
 *     · 运行中 → 进度条 + 中止按钮；跑完 → 中止按钮消失
 *     · ★ 失败步骤必须显红（这是“剧情没演成”的唯一线索）
 *     · 新建弹窗：模板按钮能插入步骤；名字空 → 保存禁用
 *
 *   D 段 · 接线（源码级，防回归）
 *     · DirectorChannel.vue 真的挂上了 ScriptPanel
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import ScriptPanel from '../src/components/Director/ScriptPanel.vue'
import {
  abortDirectorScript,
  deleteDirectorScript,
  getDirectorScripts,
  getDirectorScriptStatus,
  runDirectorScript,
  saveDirectorScript,
} from '../src/api/director'
import { useDirectorStore } from '../src/stores'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import { confirmCalls, resetElementStub, setNextConfirmResult } from './test-stub-element-plus'

declare const __PROJECT_ROOT__: string

const CH = 7

const CHECKS = []
function check(ok, label, extra = '') {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}
function section(title) {
  console.log()
  console.log('='.repeat(92))
  console.log(title)
  console.log('='.repeat(92))
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function lastCall(method, pathPart) {
  return [...calls].reverse().find((c) => c.method === method && c.path.includes(pathPart))
}

// ===========================================================================
// A · API 层契约
// ===========================================================================
async function sectionA() {
  section('A · API 层契约（参数位置是这个模块最容易写错的地方）')

  resetRoutes()
  setRoute('GET', '/director/script/list', () => ({
    ok: true,
    channel_id: CH,
    scripts: [],
    count: 0,
  }))
  await getDirectorScripts(CH)
  let call = lastCall('GET', '/director/script/list')
  check(!!call, 'A1 列表走 GET')
  check(
    call && call.params && call.params.channel_id === CH,
    'A2 ★ channel_id 在**查询参数**里（request.get 的第二参就是 params）',
    call ? JSON.stringify(call.params) : '',
  )
  check(
    call && call.path === '/director/script/list',
    'A3 路径正确（`/api` 前缀由 request 的 baseURL 拼，替身只看路径）',
    call ? call.path : '',
  )

  resetRoutes()
  setRoute('GET', '/director/script/status', () => ({
    ok: true,
    channel_id: CH,
    running: false,
    state: null,
  }))
  await getDirectorScriptStatus(CH)
  call = lastCall('GET', '/director/script/status')
  check(
    call && call.params && call.params.channel_id === CH,
    'A4 进度接口同样把 channel_id 放查询参数',
  )

  resetRoutes()
  setRoute('DELETE', `/director/script/${encodeURIComponent('朋友爆仓转学')}`, () => ({
    ok: true,
    channel_id: CH,
    name: '朋友爆仓转学',
    deleted: true,
    remaining: 0,
  }))
  await deleteDirectorScript(CH, '朋友爆仓转学')
  call = lastCall('DELETE', '/director/script/')
  check(!!call, 'A5 删除走 DELETE')
  check(
    call && call.data && call.data.channel_id === CH,
    'A6 ★★ channel_id 在**请求体**里（request.delete 的第二参是 params，必须用第三参 options.data）',
    call ? `data=${JSON.stringify(call.data)} params=${JSON.stringify(call.params)}` : '',
  )
  check(
    call && !(call.params && call.params.channel_id),
    'A7 ★ 且**不能**同时出现在 query 里（那样后端拿不到 body，静默按 400 处理）',
  )
  check(
    call && call.path.includes(encodeURIComponent('朋友爆仓转学')),
    'A8 中文名字做了 URL 编码',
    call ? call.path : '',
  )

  resetRoutes()
  setRoute('POST', '/director/script/save', () => ({
    ok: true,
    channel_id: CH,
    script: { name: 'x', description: '', steps: [], step_count: 0, total_delay_s: 0 },
    message: '已保存',
  }))
  await saveDirectorScript(CH, 'x', '说明', [{ delay_s: 0, action: 'broadcast_news', content: 'a' }])
  call = lastCall('POST', '/director/script/save')
  check(
    call &&
      call.data &&
      call.data.channel_id === CH &&
      call.data.name === 'x' &&
      call.data.description === '说明' &&
      Array.isArray(call.data.steps),
    'A9 保存字段名与后端一致（channel_id / name / description / steps）',
    call ? JSON.stringify(call.data) : '',
  )

  resetRoutes()
  setRoute('POST', '/director/script/run', () => ({
    ok: true,
    channel_id: CH,
    script_name: 'x',
    status: 'running',
    total_steps: 1,
    message: '已启动',
  }))
  await runDirectorScript(CH, 'x')
  call = lastCall('POST', '/director/script/run')
  check(
    call && call.data && call.data.script_name === 'x',
    'A10 运行用 script_name（不是 name）',
    call ? JSON.stringify(call.data) : '',
  )

  resetRoutes()
  setRoute('POST', '/director/script/abort', () => ({
    ok: true,
    channel_id: CH,
    running: false,
    state: null,
  }))
  await abortDirectorScript(CH)
  check(!!lastCall('POST', '/director/script/abort'), 'A11 中止走 POST /script/abort')
}

// ===========================================================================
// B · store
// ===========================================================================
async function sectionB() {
  section('B · store（进度计算与轮询停机）')

  const pinia = createPinia()
  setActivePinia(pinia)
  const store = useDirectorStore()

  resetRoutes()
  setRoute('GET', '/director/script/status', () => ({
    ok: true,
    channel_id: CH,
    running: true,
    state: {
      channel_id: CH,
      script_name: '进度测试',
      status: 'running',
      total_steps: 4,
      done_steps: 1,
      // ★ 故意让 current_step 落后：若进度用 current_step，这里会算出 25% 而不是 25%…
      //   用 done_steps=1/4 → 25%；current_step=2 → 50%。两者必须能区分。
      current_step: 2,
      current_action: 'trigger_event',
      started_at: 0,
      finished_at: 0,
      error: null,
      results: [],
    },
  }))

  store.channel = { id: CH, name: '测试频道' }
  // ★ 必须先开启轮询意图：现在 `pollScriptStatus()` **不再**偷偷回退到 channel.id
  //   （那个回退是个真缺陷：停了之后会被重新叫起来，见 store 里的说明）。
  //   组件在 onMounted 里就是这么做的。
  store.setScriptPolling(true)
  await store.pollScriptStatus()

  check(store.scriptRun !== null, 'B1 收到进度快照')
  check(store.scriptProgress === 25, 'B2 ★★ 进度用 done_steps/total_steps（1/4 = 25%）', `实际 ${store.scriptProgress}`)
  check(store.scriptProgress !== 50, 'B3 ★ 不是用 current_step（否则会是 50%）')
  check(store.scriptRunning === true, 'B4 running 为真（组件据此开轮询）')

  // ---- 停机：running=false 时必须停轮询 ----
  resetRoutes()
  setRoute('GET', '/director/script/status', () => ({
    ok: true,
    channel_id: CH,
    running: false,
    state: {
      channel_id: CH,
      script_name: '进度测试',
      status: 'finished',
      total_steps: 4,
      done_steps: 4,
      current_step: 4,
      current_action: null,
      started_at: 0,
      finished_at: 1,
      error: null,
      results: [{ step: 1, action: 'broadcast_news', ok: false, detail: 'x' }],
    },
  }))
  await store.pollScriptStatus()
  check(store.scriptRunning === false, 'B5 跑完后 running=false')
  check(store.scriptProgress === 100, 'B6 全部完成 → 100%')

  // 停机后再 poll 一次不应该再发请求（scriptRunChannelId 已置空）
  resetRoutes()
  await store.pollScriptStatus()
  check(calls.length === 0, 'B7 ★★ 停机后不再发请求（否则永不停止地轮询）', `发了 ${calls.length} 次`)

  // ---- reset 清剧本 ----
  store.scripts = [{ name: 'x' }]
  store.scriptRun = { status: 'running' }
  store.reset()
  check(store.scripts.length === 0 && store.scriptRun === null, 'B8 reset() 清掉剧本与进度（换频道不串场）')

  // ---- 运行按钮的禁用条件（scriptRunning） ----
  store.scriptRun = null
  check(store.scriptRunning === false, 'B9 没跑过时 scriptRunning=false（运行按钮可点）')
}

// ===========================================================================
// C · 面板 DOM
// ===========================================================================
function mountPanel() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ScriptPanel)
  app.use(pinia)
  app.mount(host)
  return { app, host, store: useDirectorStore() }
}

function textOf(el) {
  return (el?.textContent ?? '').replace(/\s+/g, ' ').trim()
}

async function sectionC() {
  section('C · 面板 DOM（真实组件）')

  // ---- C1 空列表：必须给引导（含 seed 命令） ----
  resetRoutes()
  setRoute('GET', '/director/script/list', () => ({
    ok: true,
    channel_id: CH,
    scripts: [],
    count: 0,
  }))
  setRoute('GET', '/director/script/status', () => ({
    ok: true,
    channel_id: CH,
    running: false,
    state: null,
  }))

  let mounted = mountPanel()
  mounted.store.channel = { id: CH, name: '测试频道' }
  await mounted.store.fetchScripts()
  await sleep(20)

  check(mounted.host.querySelector('[data-script-new]') !== null, 'C1 有「新建剧本」按钮')
  check(
    textOf(mounted.host).includes('seed_scripts'),
    'C2 空列表时给出引导（含后端 seed_scripts 命令）',
    textOf(mounted.host).slice(0, 80),
  )
  check(mounted.host.querySelector('[data-script-list]') === null, 'C3 空列表不渲染列表容器')
  mounted.app.unmount()
  mounted.host.remove()

  // ---- C4 有剧本：每行三个按钮 ----
  resetRoutes()
  setRoute('GET', '/director/script/list', () => ({
    ok: true,
    channel_id: CH,
    scripts: [
      {
        name: '朋友爆仓转学',
        description: '超难月考砸盘',
        steps: [{ delay_s: 0, action: 'trigger_event', event_type: 'monthly' }],
        step_count: 4,
        total_delay_s: 6,
        created_at: 1,
        updated_at: 1,
      },
      {
        name: '温和大盘波动',
        description: '',
        steps: [],
        step_count: 3,
        total_delay_s: 8,
        created_at: 2,
        updated_at: 2,
      },
    ],
    count: 2,
  }))
  setRoute('GET', '/director/script/status', () => ({
    ok: true,
    channel_id: CH,
    running: false,
    state: null,
  }))

  mounted = mountPanel()
  mounted.store.channel = { id: CH, name: '测试频道' }
  await mounted.store.fetchScripts()
  await sleep(20)

  const rows = mounted.host.querySelectorAll('[data-script-row]')
  check(rows.length === 2, 'C4 列表渲染 2 行', `实际 ${rows.length}`)
  check(
    mounted.host.querySelectorAll('[data-script-run]').length === 2 &&
      mounted.host.querySelectorAll('[data-script-edit]').length === 2 &&
      mounted.host.querySelectorAll('[data-script-delete]').length === 2,
    'C5 每行都有 运行 / 编辑 / 删除',
  )
  check(textOf(rows[0]).includes('4 步'), 'C6 行内显示步数', textOf(rows[0]).slice(0, 60))
  check(textOf(rows[0]).includes('6 秒'), 'C7 行内显示总时长', textOf(rows[0]).slice(0, 60))

  // ---- C8 运行中：进度条 + 中止按钮 ----
  mounted.store.scriptRun = {
    channel_id: CH,
    script_name: '朋友爆仓转学',
    status: 'running',
    total_steps: 4,
    done_steps: 1,
    current_step: 2,
    current_action: 'trigger_event',
    started_at: 0,
    finished_at: 0,
    error: null,
    results: [{ step: 1, action: 'broadcast_news', ok: true, detail: {} }],
  }
  await sleep(20)

  const bar = mounted.host.querySelector('[data-script-progress-bar]')
  check(bar !== null, 'C8 运行中显示进度条')
  // ★ 必须读 `el.style.width`，不能只读 `getAttribute('style')` ——
  //   dom-shim 里 `style.width = ...` 直接写在 style 对象上（项目已有同类教训，
  //   见 test-mobile-p0 里对 `style.transform` 的说明）。
  const widthFromStyle = String(bar?.style?.width ?? '')
  const widthFromAttr = String(bar?.getAttribute('style') ?? '')
  check(
    widthFromStyle.includes('25%') || widthFromAttr.includes('25%'),
    'C9 ★ 进度条宽度 = done/total = 25%（不是 current_step 的 50%）',
    `style.width=${widthFromStyle} attr=${widthFromAttr}`,
  )
  check(mounted.host.querySelector('[data-script-abort]') !== null, 'C10 运行中有「中止」按钮')
  check(
    textOf(mounted.host).includes('正在：触发事件'),
    'C11 显示当前动作的中文名（不是 trigger_event）',
    textOf(mounted.host.querySelector('[data-script-run-state]')).slice(0, 80),
  )

  // ---- C12 失败步骤必须显红 ----
  mounted.store.scriptRun = {
    ...mounted.store.scriptRun,
    status: 'finished',
    done_steps: 4,
    current_step: 4,
    current_action: null,
    results: [
      { step: 1, action: 'broadcast_news', ok: true, detail: {} },
      { step: 2, action: 'set_price', ok: false, detail: 'boom' },
    ],
  }
  await sleep(20)

  check(mounted.host.querySelector('[data-script-abort]') === null, 'C12 跑完后「中止」按钮消失')
  const stateBox = mounted.host.querySelector('[data-script-run-state]')
  const failedLine = [...stateBox.querySelectorAll('li')].find((li) => li.className.includes('text-danger'))
  check(!!failedLine, 'C13 ★ 失败步骤用危险色（text-danger）标出', failedLine ? textOf(failedLine) : '（没有失败行）')
  check(
    textOf(stateBox).includes('1 步未生效'),
    'C14 ★ 状态文案点明「有几步未生效」（不能只说“完成”）',
    textOf(stateBox).slice(0, 100),
  )

  mounted.app.unmount()
  mounted.host.remove()

  // ---- C15 新建弹窗 ----
  mounted = mountPanel()
  mounted.store.channel = { id: CH, name: '测试频道' }
  await mounted.store.fetchScripts()
  await sleep(10)
  mounted.host.querySelector('[data-script-new]').click()
  await sleep(20)

  const editor = mounted.host.querySelector('[data-script-editor]')
  check(editor !== null, 'C15 点「新建剧本」弹出编辑器')
  const saveBtn = mounted.host.querySelector('[data-script-save]')
  check(saveBtn?.hasAttribute('disabled') ?? false, 'C16 名字为空 → 保存按钮禁用')

  // 模板按钮：应插入一个 set_price 步骤
  const before = mounted.host.querySelector('[data-script-steps]').value
  const tmplButtons = mounted.host.querySelectorAll('[data-script-template]')
  check(tmplButtons.length === 4, 'C17 四种动作都有模板按钮', `实际 ${tmplButtons.length}`)
  tmplButtons[0].click()
  await sleep(20)
  const after = mounted.host.querySelector('[data-script-steps]').value
  check(
    after.length > before.length && after.includes('set_price'),
    'C18 ★ 点模板按钮能追加一个步骤（导演不必记字段名）',
    after.slice(-60),
  )

  // 非法 JSON → 内联报错，且不发请求
  const nameInput = mounted.host.querySelector('[data-script-name]')
  nameInput.value = '新剧本'
  nameInput.dispatchEvent(new Event('input'))
  const stepsArea = mounted.host.querySelector('[data-script-steps]')
  stepsArea.value = '{ 这不是 JSON'
  stepsArea.dispatchEvent(new Event('input'))
  await sleep(20)
  resetRoutes()
  mounted.host.querySelector('[data-script-save]').click()
  await sleep(30)
  check(
    mounted.host.querySelector('[data-script-error]') !== null,
    'C19 ★ 非法 JSON → 面板内联报错',
  )
  check(calls.length === 0, 'C20 ★ 且不发请求（本地能判断的事不要麻烦后端）')

  mounted.app.unmount()
  mounted.host.remove()
}

// ===========================================================================
// D · 接线
// ===========================================================================
async function sectionD() {
  section('D · 接线（源码级）')

  const { readFileSync } = await import('node:fs')
  const { join } = await import('node:path')
  const root = __PROJECT_ROOT__
  const view = readFileSync(join(root, 'src/views/Director/DirectorChannel.vue'), 'utf8')

  check(
    /<ScriptPanel\s*\/>/.test(view),
    'D1 ★ DirectorChannel.vue 真的挂上了 <ScriptPanel />',
  )
  check(
    /import ScriptPanel from '@\/components\/Director\/ScriptPanel\.vue'/.test(view),
    'D2 并且导入了它（漏了 import 会构建失败，但值得钉住）',
  )

  // 轮询常量必须存在且合理（太小会让后端压力大，太大进度条会“跳”）
  const panel = readFileSync(join(root, 'src/components/Director/ScriptPanel.vue'), 'utf8')
  const m = panel.match(/SCRIPT_POLL_MS\s*=\s*([\d_]+)/)
  check(!!m, 'D3 轮询间隔是常量（便于调整）')
  if (m) {
    const ms = Number(m[1].replace(/_/g, ''))
    check(ms >= 500 && ms <= 5000, `D4 轮询间隔合理（${ms}ms ∈ [500, 5000]）`)
  }
  check(
    /onBeforeUnmount/.test(panel) && /stopPolling\(\)/.test(panel),
    'D5 组件卸载时停掉轮询（否则离开页面还在请求）',
  )
}

// ===========================================================================
// 主流程
// ===========================================================================
async function main() {
  console.log('导演剧本库（一键加载剧情）· 前端行为测试')
  console.log('真实 api + 真实 store + 真实组件；只把网络与 Element Plus 换掉')

  resetElementStub()
  setNextConfirmResult('confirm')

  await sectionA()
  await sectionB()
  await sectionC()
  await sectionD()

  const failed = CHECKS.filter((c) => !c.ok)
  console.log()
  console.log('='.repeat(92))
  if (failed.length > 0) {
    console.log(`❌ ${CHECKS.length - failed.length}/${CHECKS.length} 项通过，${failed.length} 项失败`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? '  ← ' + f.extra : ''}`)
    process.exit(1)
  }
  console.log(`✅ ${CHECKS.length}/${CHECKS.length} 项全部通过`)
  process.exit(0)
}

void main()

// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-offline-penalty.ts
 * 用途: 【组件级】挂机惩罚（离线收益 ×0.1）的规则展示回归测试。
 *
 * ★★ 被验的需求
 *   「玩家买入班级股下线后仍持续分红 → 无限套利」
 *   后端规则：断线超过 60 秒 → 该笔分红 ×0.1。
 *   前端必须**把规则告诉玩家** —— 否则玩家看到一个比预期少 90% 的数字时，
 *   只会认为系统算错了（这属于「看不见就会吃亏」的机制，必须显式说明）。
 *
 * ★★ 本测试真正要钉住的是一条**契约**，而不是“画面上有一行字”：
 *   阈值（60）与倍数（0.1）这两个数字**只能来自后端**
 *   （`status.offline_penalty.description`），前端**不许自己拼**。
 *   证据就是 B 段：把后端文案换成一组完全不同的数字，
 *   界面必须**跟着换** —— 若前端写死了数字，B 段立刻变红。
 *   （这正是 docs/09 S8「同一个量两套口径」的判据：改一处，行为要跟着变。）
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 `components/Dividend/DividendPanel.vue`（真的挂载、真的渲染）
 *   · 真实 `utils/format`（比例显示走 formatPercent）
 *   · 真实 pinia store（持仓 store 的失败是**非致命**的，见下）
 *
 * ★ 为什么只注册 `/dividend/status` 一条路由
 *   面板 onMounted 还会触发 `positionStore.fetchPositions()`（→ /position/list、
 *   /trade/rules）。那几条**故意不注册**：假 HTTP 层对未知路由抛错，
 *   而 store 内部 try/catch 会把它降级成「持仓为空」——
 *   本测试关心的是**规则区**，不需要持仓数据。
 *   这样做的代价是控制台会有几条 warning，收益是测试更小、更不容易假绿。
 *
 * ★ 分段
 *   A 提示存在：enabled=true → 规则文案渲染在 [data-testid="offline-penalty-hint"] 内
 *   B ★ 文案来自后端：换一组数字 → DOM 跟着变（证明前端没写死）
 *   C enabled=false（倍数=1.0）→ 提示**不出现**（关闭就该真的看不见）
 *   D 回归：分红规则表（4 个品种 + 比例）照旧渲染，没被这次改动打坏
 *   E 源码接线（剥注释）：面板读的是 offline_penalty.description，且**没有**写死 60 / 0.1
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import DividendPanel from '../src/components/Dividend/DividendPanel.vue'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

// ★ esbuild 的 `define` 会在打包时把**裸标识符** __PROJECT_ROOT__ 换成一个字符串常量。
//   ⚠️ 因此**不能**写成 `globalThis.__PROJECT_ROOT__` —— 那是属性访问，
//   define 不会替换它（第一版就这么写的，E 段直接 TypeError）。
declare const __PROJECT_ROOT__: string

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
// 假后端
// ===========================================================================
/** 默认的挂机惩罚规则（与后端 services/offline_income.offline_penalty_rule 同形） */
const DEFAULT_PENALTY = {
  threshold_s: 60,
  multiplier: 0.1,
  enabled: true,
  description: '离线（断线超过 60 秒）期间的分红按 1/10 发放；重新连上后恢复正常',
}

function statusPayload(penalty = DEFAULT_PENALTY) {
  return {
    rules: [
      { symbol: 'CLS1', name: '素养班', rate: 0.05, interval_s: 300, scope: 'class' },
      { symbol: 'CLS5', name: '平行班', rate: 0.025, interval_s: 300, scope: 'class' },
      { symbol: 'CLS8', name: '差班', rate: 0.01, interval_s: 300, scope: 'class' },
      { symbol: 'PE', name: '体育', rate: 0.01, interval_s: 600, scope: 'pe' },
    ],
    mine: {
      received_total: 0,
      deducted_total: 0,
      net_total: 0,
      record_count: 0,
      last_at: null,
      recent: [],
    },
    schedule: {
      initialized: true,
      class_interval_s: 300,
      pe_interval_s: 600,
      class_next_in_seconds: 120,
      pe_next_in_seconds: 300,
      estimated: true,
    },
    dividend_symbols: ['CLS1', 'CLS5', 'CLS8', 'PE'],
    offline_penalty: penalty,
  }
}

function installRoutes(penalty = DEFAULT_PENALTY): void {
  setRoute('GET', '/dividend/status', () => statusPayload(penalty))

  // ---- 下面两条**不是**本测试的验证对象，只是「灭火」 ----
  //   面板 onMounted 会顺带触发 positionStore.fetchPositions()（→ /position/list、/trade/rules）。
  //   若不登记，假 HTTP 层会抛错 → store 内部 catch 后 console.warn → **stderr 有输出**。
  //   本项目的纪律是「runner 的 stderr 必须 0 行」（任何 stderr 都当噪音对待），
  //   因此这里给它们登记最小可用响应，让输出保持干净。
  setRoute('GET', '/position/list', () => ({
    items: [],
    balance: 100000,
    total_unrealized_pnl: 0,
    total_margin: 0,
    equity: 100000,
    margin_ratio: 0,
  }))
  setRoute('GET', '/trade/rules', () => ({
    fee_rate: 0.0001,
    maintenance_margins: {},
    leverage_tiers: [],
  }))
}

/** 挂载 DividendPanel（真实 pinia + 真实组件） */
async function mountPanel(penalty = DEFAULT_PENALTY) {
  resetRoutes()
  resetElementStub()
  installRoutes(penalty)

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(DividendPanel)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  // onMounted 里有 await（fetchDividendStatus），等它落定
  await sleep(30)

  return {
    container,
    app,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 提示元素（组件给规则提示打了 data-testid="offline-penalty-hint"） */
function hintEl(root: any): any {
  return root.querySelector('[data-testid="offline-penalty-hint"]')
}

/** 提示文本（找不到返回 null，便于与「空字符串」区分） */
function hintText(root: any): string | null {
  const el = hintEl(root)
  return el ? String(el.textContent) : null
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · enabled=true：把规则告诉玩家')
  {
    const a = await mountPanel()
    check(hintEl(a.container) !== null, 'A0 提示元素已渲染（组件真的挂起来了）')
    check(
      calls.some((c) => c.path === '/dividend/status'),
      'A0 真的请求了 /dividend/status（走真实 api → request 链路）',
    )
    const text = hintText(a.container)
    check(
      text !== null && text.includes(DEFAULT_PENALTY.description),
      'A1 ★ 提示逐字显示后端下发的 description',
      String(text),
    )
    check(
      text !== null && text.includes('1/10') && text.includes('60'),
      'A2 文案里带上了阈值与倍数（玩家要能一眼看懂）',
      String(text),
    )
    a.unmount()
  }

  // =====================================================================
  section('B 段 · ★ 文案来自后端（换一组数字，DOM 必须跟着变）')
  {
    // 若前端把 60 / 0.1 写死，这一段就会红 —— 这就是本测试的核心价值
    const custom = {
      threshold_s: 42,
      multiplier: 0.25,
      enabled: true,
      description: '离线（断线超过 42 秒）期间的分红按 1/4 发放；重新连上后恢复正常',
    }
    const b = await mountPanel(custom)
    const text = hintText(b.container)
    check(text !== null && text.includes('42'), 'B1 阈值跟着后端变（42，不是写死的 60）', String(text))
    check(text !== null && text.includes('1/4'), 'B2 倍数跟着后端变（1/4，不是写死的 1/10）', String(text))
    check(text !== null && !text.includes('60'), 'B3 不再出现旧阈值 60（证明不是缓存/硬编码）', String(text))
    b.unmount()
  }

  // =====================================================================
  section('C 段 · enabled=false（倍数=1.0）：提示必须消失')
  {
    const disabled = {
      threshold_s: 60,
      multiplier: 1.0,
      enabled: false,
      description: '挂机惩罚已关闭（离线期间收益与在线一致）',
    }
    const c = await mountPanel(disabled)
    check(hintEl(c.container) === null, 'C1 关闭时提示元素**不渲染**（不给玩家看一条不生效的规则）')
    // 但规则表还在（说明整块没被这次改动打坏）
    check(
      String(c.container.textContent).includes('素养班'),
      'C2 分红规则表仍在渲染（不是整块消失）',
    )
    c.unmount()
  }

  // =====================================================================
  section('D 段 · 回归：分红规则表没被改动影响')
  {
    const d = await mountPanel()
    const body = String(d.container.textContent)
    for (const name of ['素养班', '平行班', '差班', '体育']) {
      check(body.includes(name), `D 规则表仍包含「${name}」`)
    }
    // ★★ 这条断言曾经是**假绿**，本轮才发现（修 dom-shim 的 textContent 时暴露）：
    //   它原来写的是 `body.includes('5%')`，而面板经 `formatPercent(0.05)` 渲染出的
    //   其实是 **"5.00%"**（两位小数）—— '5%' 根本不在界面上。
    //   之所以一直能过，是因为旧桩的 `textContent` 把**注释节点**也拼了进去，
    //   而 DividendPanel 里的注释恰好写着「分红比例是小数比率（0.05 = 5%）」。
    //   → 也就是说：断言被一句**解释性注释**满足了（测试与实现都在，但测的东西不对）。
    //   现在改成断言真实渲染值。⚠️ 仍保留“带 % 号”的含义，但不写死整数形式。
    for (const expected of ['5.00%', '2.50%', '1.00%']) {
      check(body.includes(expected), `D 比例按 formatPercent 渲染为「${expected}」`)
    }
    check(
      !body.includes('5%') || body.includes('5.00%'),
      'D 不再依赖注释里的“5%”（真实渲染带两位小数）',
    )
    check(body.includes('10 分钟') || body.includes('5 分钟'), 'D 间隔仍渲染为分钟')
    d.unmount()
  }

  // =====================================================================
  section('E 段 · 源码接线（剥注释后判定）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const raw = readFileSync(join(root, 'src/components/Dividend/DividendPanel.vue'), 'utf8')
    // 剥 HTML 注释与 JS 行注释（注释里必然写着“60 秒”“0.1”这样的解释，不剥会假红）
    const stripped = raw
      .replace(/<!--[\s\S]*?-->/g, '')
      .split('\n')
      .map((line: string) => line.replace(/\/\/.*$/, ''))
      .join('\n')

    check(
      stripped.includes('offline_penalty') && stripped.includes('description'),
      'E1 面板读的是 status.offline_penalty.description（单一真源）',
    )

    // ★★ E2/E3 的写法说明（第一版写错过，值得记下）：
    //   第一版是「整个文件里不许出现 60 / 0.1」——结果是**假红**：
    //   面板里本来就有 `Math.floor(total / 60)`（倒计时分钟）、`total % 60`、
    //   以及 CSS 里的 `bg-bg-secondary/60`。那些 60 与挂机惩罚毫无关系。
    //   → 修正为两条**精准**断言：
    //     ① 只检查「提示块**内部**」：里面必须**只有**一个插值，不能有任何数字
    //        （一旦有人把 60 / 0.1 写进提示块，就算错）；
    //     ② 面板代码里不允许把阈值/倍数拿出来做运算或拼文案
    //        （只允许用 description 与 enabled）。
    const hintBlock = stripped.match(
      /data-testid="offline-penalty-hint"[\s\S]*?(?=<\/div>\s*<\/div>|<!--)/,
    )
    const hintSource = hintBlock ? hintBlock[0] : ''
    check(hintSource.length > 0, 'E2a 能定位到提示块的源码（否则下面的断言是假绿）')
    check(
      hintSource !== '' && /\{\{\s*status\.offline_penalty\.description\s*\}\}/.test(hintSource),
      'E2b 提示块里只插值 description（文案完全来自后端）',
      hintSource.slice(0, 120),
    )
    check(
      hintSource !== '' &&
        !/[0-9]/.test(
          hintSource
            .replace(/data-testid="offline-penalty-hint"/, '')
            // ★ 必须先剥掉 class 属性：Tailwind 的任意值语法里**天然带数字**
            //   （`text-[11px]` / `bg-bg-secondary/40`）——
            //   不剥就会把「样式」当成「写死的数字」（第二处假红，与上一处同一性质）。
            .replace(/class="[^"]*"/g, ''),
        ),
      'E2c ★ 提示块的**文本内容**里没有任何数字（阈值/倍数不可能写死在这里）',
      hintSource.slice(0, 120),
    )
    check(
      !/offline_penalty\s*\.\s*(threshold_s|multiplier)/.test(stripped),
      'E3 ★ 面板没有拿 threshold_s / multiplier 去做运算或拼文案（只用 description）',
    )
    check(
      stripped.includes('status?.offline_penalty?.enabled'),
      'E4 关闭态由 enabled 控制（关闭就不渲染提示）',
    )
    check(
      stripped.includes('data-testid="offline-penalty-hint"'),
      'E5 提示元素保留了 data-testid 锚点（本测试靠它定位）',
    )
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  const passed = CHECKS.length - failed.length
  // ★ 结论行的格式要与其它 runner 一致（`结论：N/M 项通过`）：
  //   run-all-tests.mjs 就是从这里抽数字填汇总表的（格式不对会在表里显示成一个 ✅，
  //   看起来“通过但没数”—— 本项目已多处使用这个约定）。
  if (failed.length > 0) {
    console.log(`❌ 结论：${passed}/${CHECKS.length} 项通过`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
    process.exitCode = 1
    return
  }
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过`)
}

await main()

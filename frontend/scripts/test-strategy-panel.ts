// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-strategy-panel.ts
 * 用途: 【组件级回归测试】策略面板的两个缺陷：①页面不能滚（日志被截断）；
 *       ②账单把「占用保证金」显示成看起来像负数。
 *
 * ★★★ 关于第②条：这不是一个计算 bug，是一个**展示** bug
 *
 *   用户截图的数据：
 *       入金        100,000,000.00
 *       累计AI消耗           27.00
 *       累计交易盈亏   -769,938.42
 *       占用保证金  -49,617,498.12   ← 用户读成「负数，数学崩了」
 *       池子余额     49,612,536.46
 *
 *   实测恒等式（本测试 A1 会真的算一遍）：
 *       100,000,000 − 27 + (−769,938.42) − 49,617,498.12 = 49,612,536.46
 *       差额 = 0.0000000000    ← **账是对的，一分不差**
 *   而 49,617,498.12 / 100,000,000 = 49.62% ≈ 那个「50% 仓位」的实际占用。
 *
 *   真正的原因是模板里那个**装饰性的「−」前缀**，它把正数 49,617,498.12
 *   渲染成了 `−49,617,498.12` —— 任何人都会读成负数。
 *   （更糟：若该值真的变成负数，会渲染成 `−-49,617,498.12`，双重负号。）
 *
 *   ⇒ 所以本测试的核心断言是「**数字列必须是纯数字**」，
 *     运算符必须在**独立的一列**。这样"看起来是负数"这件事在结构上不可能发生。
 *
 * ★★ 为什么必须挂真实组件
 *   这个缺陷是 CSS/DOM 结构层面的事：同一个数字，放在同一个文本节点里
 *   就是"负数"，放在两个节点里就不是。"逻辑测试"断言不到这一点。
 *
 * ★ 覆盖分组
 *   A 账单：恒等式自检（证明后端数据是对的）/ 数字列纯数字 / 运算符独立 /
 *           总权益 / 显式等式 / 对账不一致时带差额
 *   B 滚动：根容器 h-full + overflow-y-auto（静态契约，见下）
 *
 * ⚠️ 为什么滚动只能静态断言
 *   本项目 DOM 桩（scripts/dom-shim.mjs）**没有布局引擎**，scrollHeight /
 *   clientHeight 恒为 0，"超出后被裁掉"这件事在桩里观测不到。
 *   （与 S35 / test-settlement-list 的限制完全相同。）
 */

import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import StrategyPanel from '../src/views/Strategy/StrategyPanel.vue'
import { useStrategyStore } from '../src/stores/strategy'
import {
  calls,
  resetStrategyApiStub,
  setDetail,
  setLogs,
} from './test-stub-strategy-api'
import { resetRouterStub, setRouteState } from './test-stub-vue-router'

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

async function flush(): Promise<void> {
  await nextTick()
  await sleep(0)
  await nextTick()
  await sleep(0)
  await nextTick()
}

function textOf(node: any): string {
  return (node?.textContent ?? '').replace(/\s+/g, ' ').trim()
}

/** 严格取文本（**不**压缩空白）：用于断言"数字列里没有任何符号" */
function rawText(node: any): string {
  return (node?.textContent ?? '').trim()
}

/**
 * 点一个节点（派发 click）。
 *
 * ★ 容 null：若某个回归把按钮改没了，前面的 check 已经报 ❌，
 *   这里绝不能再抛 TypeError —— 崩溃会**中断后续断言**，
 *   于是只能看到“第一条红”，真正的失败清单看不全（docs/09 坑 15）。
 */
async function click(node: any): Promise<void> {
  if (!node) {
    await flush()
    return
  }
  node.dispatchEvent({ type: 'click', target: node })
  await flush()
}

const ROOT = __PROJECT_ROOT__

// ===========================================================================
// 用户截图的原始数据（一字不改，确保测的是真实场景）
// ===========================================================================
const SCREENSHOT_INCOME = {
  deposited_total: 100000000,
  ai_cost: 27,
  trading_pnl: -769938.42,
  occupied_margin: 49617498.12,
  pool_balance: 49612536.46,
}

function detailPayload(income, status = 'running') {
  return {
    strategy: {
      id: 42,
      strategy_code: 'bollinger',
      name: 'AI 均值回归引擎',
      tier: 'T2',
      status,
      params: { window: 20 },
      margin_pool: income.pool_balance,
      cumulative_ai_cost: income.ai_cost,
      cumulative_pnl: income.trading_pnl,
      occupied_margin: income.occupied_margin,
      position_snapshot: null,
      last_signal_at: null,
      last_run_at: null,
      created_at: null,
      updated_at: null,
      cost_per_call: 1,
      can_start: false,
    },
    income,
    logs: [],
  }
}

async function mountPanel() {
  resetRouterStub()
  setRouteState({ params: { id: '42' } })

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(StrategyPanel)
  app.use(pinia)
  app.mount(container)
  await flush()

  return {
    container,
    // ★ 把 store 也交回去：有些断言（如“平仓后状态不变”）看 DOM 不可靠（面板没有 status 的 testid），
    //   而 DOM 文本又会被其它文案干扰。
    store: useStrategyStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
async function main(): Promise<void> {
  // ==========================================================================
  section('A 组 · 账单：恒等式 + 数字列必须是纯数字')
  // ==========================================================================
  {
    // ---- A1：先用纯算术证明"账是对的"（不依赖任何 UI） ----
    const d = SCREENSHOT_INCOME
    const expected = d.deposited_total - d.ai_cost + d.trading_pnl - d.occupied_margin
    const diff = expected - d.pool_balance
    check(
      Math.abs(diff) < 0.005,
      'A1 ★ 恒等式成立：入金 − 消耗 + 盈亏 − 占用 == 池子可用',
      `差额 ${diff.toFixed(10)}（占用 ${(d.occupied_margin / d.deposited_total * 100).toFixed(2)}% 入金 ≈ 50% 仓位）`,
    )
    check(
      d.occupied_margin > 0,
      'A2 占用保证金是**正数**（不是负数）—— 用户看到的负号来自模板装饰前缀',
      `occupied_margin = ${d.occupied_margin}`,
    )

    // ---- 挂真实组件 ----
    resetStrategyApiStub()
    setDetail(detailPayload(SCREENSHOT_INCOME))
    setLogs([])

    const { container, unmount } = await mountPanel()

    // ---- A3/A4：数字列必须是纯数字（核心断言） ----
    const marginDd = container.querySelector('[data-testid="strategy-income-margin"]')
    check(marginDd !== null, 'A3 占用保证金那一格存在')
    const marginText = rawText(marginDd)
    check(
      marginText === '49,617,498.12',
      'A4 ★★ 占用保证金的数字列是**纯数字**（无负号、无前缀）',
      `实际 "${marginText}"`,
    )
    check(
      !/[-−]/.test(marginText),
      'A5 ★★ 该数字里**不含任何负号**（旧实现会渲染成 "−49,617,498.12"）',
      `实际 "${marginText}"`,
    )

    // ---- A6/A7：运算符在独立的一列 ----
    const marginRow = marginDd?.parentElement
    const rowText = textOf(marginRow)
    check(
      marginRow !== undefined && /[−-]/.test(rowText),
      'A6 运算符「−」出现在**同一行的独立节点**里（会计表格做法）',
      rowText.slice(0, 70),
    )
    check(
      !rowText.includes('−49') && !rowText.includes('-49'),
      'A7 ★ 整行文本里**没有**「负号紧跟数字」（否则屏读/拷贝出来仍会被读成负数）',
      rowText.slice(0, 70),
    )

    // ---- A8：入金 / 消耗的数字列也是纯数字 ----
    const depText = rawText(container.querySelector('[data-testid="strategy-income-deposited"]'))
    const costText = rawText(container.querySelector('[data-testid="strategy-income-ai-cost"]'))
    check(depText === '100,000,000.00', 'A8 入金数字列是纯数字', `"${depText}"`)
    check(costText === '27.00', 'A9 AI 消耗数字列是纯数字', `"${costText}"`)

    // ---- A10：总权益（回答"钱去哪了"） ----
    const equityText = rawText(container.querySelector('[data-testid="strategy-total-equity"]'))
    check(
      equityText.includes('99,230,034.58'),
      'A10 ★ 显示「总权益 = 可用 + 占用」= 99,230,034.58（回答"钱去哪了"）',
      `"${equityText}"`,
    )

    // ---- A11：显式等式 ----
    const eq = container.querySelector('[data-testid="strategy-income-equation"]')
    const eqText = textOf(eq)
    check(eq !== null, 'A11 显示显式等式（不让玩家自己做减法）')
    check(
      eqText.includes('49,612,536.46'),
      'A12 等式结果等于池子可用',
      eqText.slice(-60),
    )
    check(
      eqText.includes('100,000,000.00') && eqText.includes('49,617,498.12'),
      'A13 等式的四项都写出来了',
      eqText.slice(0, 90),
    )

    // ---- A14：数据一致 → 不得出现对账警告 ----
    check(
      container.querySelector('[data-testid="strategy-income-mismatch"]') === null,
      'A14 ★ 数据一致时**不**显示对账警告（不制造假警报）',
    )

    unmount()
  }

  // --------------------------------------------------------------------------
  // 对账失败时必须**带差额**（否则等于让玩家自己去对账）
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    // 人为让池子余额比"应该的"少 1234.56（模拟某笔资金变动没同步）
    const broken = { ...SCREENSHOT_INCOME, pool_balance: SCREENSHOT_INCOME.pool_balance - 1234.56 }
    setDetail(detailPayload(broken))
    setLogs([])

    const { container, unmount } = await mountPanel()

    const warn = container.querySelector('[data-testid="strategy-income-mismatch"]')
    check(warn !== null, 'A15 对账不一致 → 显示警告')
    const deltaText = textOf(container.querySelector('[data-testid="strategy-income-delta"]'))
    check(
      deltaText.includes('1,234.56'),
      'A16 ★ 警告里带**具体差额**（而不是只说"有差异"）',
      `差额 "${deltaText}"`,
    )

    unmount()
  }

  // --------------------------------------------------------------------------
  // ★ 反证：全部为 0 的空账单不应显示警告，也不应算出 NaN
  //   （新手刚创建策略时 income 全是 0，这是真实形态）
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    setDetail(
      detailPayload({
        deposited_total: 0,
        ai_cost: 0,
        trading_pnl: 0,
        occupied_margin: 0,
        pool_balance: 0,
      }),
    )
    setLogs([])

    const { container, unmount } = await mountPanel()
    const all = textOf(container)
    check(!all.includes('NaN'), 'A17 全 0 账单不出现 NaN')
    check(
      container.querySelector('[data-testid="strategy-income-mismatch"]') === null,
      'A18 全 0 账单不误报对账不一致',
    )
    unmount()
  }

  // ==========================================================================
  section('B 组 · 滚动：根容器必须自带 h-full + overflow-y-auto')
  // ==========================================================================
  {
    const src = readFileSync(join(ROOT, 'src/views/Strategy/StrategyPanel.vue'), 'utf8')
    // 取 <template> 之后第一个 <div class="...">
    const i = src.indexOf('<template>')
    const m = src.slice(i, i + 3000).match(/<div\s+class="([^"]*)"/)
    const cls = m?.[1] ?? ''
    const tokens = cls.split(/\s+/)

    check(cls !== '', 'B1 找到根容器', cls)
    check(
      tokens.includes('h-full'),
      'B2 ★ 根容器有 h-full（没有它 → 高度=内容高，overflow 不生效，同 S9）',
      cls,
    )
    check(
      tokens.includes('overflow-y-auto'),
      'B3 ★ 根容器有 overflow-y-auto（没有它 → 内容被 App.vue 的 main.overflow-hidden 直接裁掉）',
      cls,
    )

    // ---- 全局一致性：所有路由页面都必须能滚 ----
    //   ★ 这条是本次缺陷的根本成因：三个 Strategy 页与其余 23 个页面不一致。
    //     逐个读源码断言"要么自己有 overflow，要么内部有独立滚动区"。
    const pages = [
      'src/views/Strategy/StrategyPanel.vue',
      'src/views/Strategy/StrategyMarket.vue',
      'src/views/Strategy/StrategyConfig.vue',
    ]
    const scrollable = pages.filter((rel) => {
      const s = readFileSync(join(ROOT, rel), 'utf8')
      const t = s.indexOf('<template>')
      const mm = s.slice(t, t + 3000).match(/<div\s+class="([^"]*)"/)
      const c = mm?.[1] ?? ''
      return c.split(/\s+/).includes('overflow-y-auto')
    })
    check(
      scrollable.length === pages.length,
      'B4 ★ 三个 Strategy 页面都能滚（本缺陷的成因就是它们与其余 23 页不一致）',
      `${scrollable.length}/${pages.length}：${scrollable.map((p) => p.split('/').pop()).join(', ')}`,
    )
  }

  // ==========================================================================
  section('C 组 · 强制平仓（A302）：按钮可见 / 密码确认 / 钱回池子')
  // ==========================================================================
  //
  // ★★ 这组测试盯的是一个**推翻旧设定**的功能：
  //   以前“策略仓不支持手动平仓”导致 AI 扛单时玩家三个动作全被卡死
  //   （不能平、不能停、不能出金）。现在放开平仓，最需要防的回归是：
  //     · 按钮又变回置灰/消失，或者旧文案又回来（玩家又不知道怎么救资金）；
  //     · 平仓误改策略状态（running 被改成 paused —— 那就不是“打断”而是“接管”）；
  //     · 平仓不写日志（玩家点完看不到任何回馈，会以为没生效）。
  {
    // ---- C1~C3：有持仓时的静态契约（读真实组件源码） ----
    const panelSrc = readFileSync(join(ROOT, 'src/views/Strategy/StrategyPanel.vue'), 'utf8')
    // ★ 判断“旧文案已删”必须**先剔掉 HTML 注释**：
    //   本次改动的说明性注释里就写着旧文案（“旧设计写的是「策略仓不支持手动平仓」”），
    //   不剔注释就会假红 —— 而这正是 docs/09 坑 9 那一类
    //   （注释里提到某个词，被当成了代码里在用那个词）。
    const panelTemplate = panelSrc
      .slice(panelSrc.indexOf('<template>'))
      .replace(/<!--[\s\S]*?-->/g, '')
    check(
      panelSrc.includes('data-testid="strategy-force-close"'),
      'C1 ★ 面板里有「强制平仓」按钮',
    )
    check(
      !panelTemplate.includes('不支持手动平仓'),
      'C2 ★★ 旧文案「策略仓不支持手动平仓」已从模板删干净（它正是这次要去掉的死锁来源）',
    )
    check(
      panelTemplate.includes('强制平仓会打断 AI 交易节奏，平仓后释放的资金将退回池子。'),
      'C3 警告文案存在且一字不差',
    )

    // ---- 挂真实组件（有持仓） ----
    resetStrategyApiStub()
    setDetail(detailPayload(SCREENSHOT_INCOME))
    setLogs([])
    const { container, store: panelStore, unmount } = await mountPanel()

    const btn = container.querySelector('[data-testid="strategy-force-close"]')
    check(btn !== null, 'C4 有持仓时按钮**真的渲染出来**了（不是只有源码里写着）')
    check(
      btn !== null && !btn.hasAttribute('disabled'),
      'C5 按钮初始可用（不是 disabled 状态）',
    )
    check(
      textOf(btn).includes('强制平仓'),
      'C6 按钮文案是「强制平仓」',
      `"${textOf(btn)}"`,
    )
    // ★ 警告文案要在页面上（不是只在源码注释里）
    check(
      textOf(container).includes('强制平仓会打断 AI 交易节奏'),
      'C7 页面正文里能看到警告文案',
    )
    // ★ 旧文案必须从渲染结果里消失（不只源码）
    check(
      !textOf(container).includes('不支持手动平仓'),
      'C8 ★ 渲染结果里也不再有「不支持手动平仓」',
    )

    // ---- C9~C10：点按钮 → 弹密码窗，且不显示金额输入 ----
    await click(btn)
    const modalText = textOf(document.body)
    check(
      modalText.includes('确认强制平仓'),
      'C9 点击后弹出密码确认窗（标题为「确认强制平仓」）',
    )
    check(
      container.querySelector('[data-testid="strategy-amount-input"]') === null &&
        document.body.querySelector('[data-testid="strategy-amount-input"]') === null,
      'C10 ★ 弹窗里**没有**金额输入框（强制平仓 = 全部，给了金额框会让人以为能部分平）',
    )

    // ---- C11~C13：确认 → 调接口 → 状态不变、占用保证金归零、日志出现 ----
    // ★ 用 data-testid 而不是 `input[type="password"]`：
    //   本项目 DOM 桩（scripts/dom-shim.mjs）只实现了简易选择器，
    //   “标签名 + 属性”的复合选择器会返回 null（会得到一条**假失败**）。
    const input = document.body.querySelector('[data-testid="strategy-password-input"]')
    check(input !== null, 'C11 密码输入框存在')
    if (input) {
      input.value = 'correct-password'
      input.dispatchEvent({ type: 'input', target: input })
      await flush()
    }
    // 点弹窗里的确认按钮
    const confirmBtn = document.body.querySelector('[data-testid="strategy-password-confirm"]')
    await click(confirmBtn)

    check(
      calls.filter((c: any) => c.fn === 'forceClose').length === 1,
      'C12 ★ 真正调了 forceClose 接口一次',
      JSON.stringify(calls.map((c: any) => c.fn)),
    )

    // ★★ 关键：平仓后策略**仍然是 running**（这是“打断而不是接管”的核心语义）
    //
    //   ★ 为何用两条判据而不是只看 DOM 文案：
    //     面板没有 status 的 data-testid，DOM 文字又会被其它文案干扰。
    //   ★ 为何还要看 `calls`（只断言最终 status 不够）：
    //     有一种很常见的“好心回归” —— 实现里先调 forceClose、再“顺便”调 pause
    //     （“平了仓当然应该停一下”）。真后端会把 status 改成 paused，
    //     那时最终状态断言也会红；但**在替身里**只能靠“有没有发过 pause”看出来。
    //     （替身的 forceClose 刻意不改 status，就是为了让这条判据有效。）
    check(
      panelStore.strategy?.status === 'running',
      'C13a ★★ 平仓后策略状态仍是 running',
      `status=${panelStore.strategy?.status}`,
    )
    const statusCalls = calls
      .map((c: any) => c.fn)
      .filter((f: string) => ['start', 'pause', 'resume', 'stop'].includes(f))
    check(
      statusCalls.length === 0,
      'C13b ★★ 强制平仓**没有偷发**状态流转请求（不把“打断”做成“接管”）',
      statusCalls.length ? JSON.stringify(statusCalls) : '无 start/pause/resume/stop',
    )

    // 占用保证金归零 + 池子变大（钱回池子）
    const afterMargin = container.querySelector('[data-testid="strategy-income-margin"]')
    check(
      afterMargin !== null && !rawText(afterMargin).includes('49,617,498.12'),
      'C14 ★ 平仓后占用保证金不再是原来的 4961 万',
      afterMargin ? `"${rawText(afterMargin)}"` : 'node=null',
    )

    const logList = container.querySelector('[data-testid="strategy-logs"]')
    check(
      logList !== null && textOf(logList).includes('玩家强制平仓'),
      'C15 ★ 日志里出现「玩家强制平仓」（否则玩家看不到回馈，会以为没生效）',
      logList ? `"${textOf(logList).slice(0, 80)}"` : 'node=null',
    )

    unmount()

    // ---- C16：无持仓时按钮不显示 ----
    // ★ 为什么这条重要：若按钮在无仓时也显示，玩家点下去会拿到 400“当前没有可平仓的策略仓”，
    //   看起来就像“功能坏了”（而且他刚刚什么都没做错）。
    resetStrategyApiStub()
    setDetail(
      detailPayload({ ...SCREENSHOT_INCOME, occupied_margin: 0, pool_balance: 49612536.46 }),
    )
    setLogs([])
    const second = await mountPanel()
    check(
      second.container.querySelector('[data-testid="strategy-force-close"]') === null,
      'C16 ★ 无持仓时按钮**不渲染**（避免点了必然失败的按钮）',
    )
    second.unmount()
  }

  finish()
}

function finish(): void {
  const failed = CHECKS.filter((c) => !c.ok)
  console.log()
  console.log('='.repeat(88))
  if (failed.length === 0) {
    console.log(`✅ 全部通过 · ${CHECKS.length}/${CHECKS.length}`)
  } else {
    console.log(`❌ 失败 ${failed.length} / ${CHECKS.length}`)
    for (const f of failed) console.log(`   ✗ ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
  }
  console.log('='.repeat(88))
  process.exit(failed.length === 0 ? 0 : 1)
}

void main()

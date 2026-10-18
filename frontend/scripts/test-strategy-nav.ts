// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-strategy-nav.ts
 * 用途: 【组件级回归测试】AI 量化策略的**导航死锁**与**操作按钮可达性**。
 *
 * ★★ 被测的真实缺陷（2026-10-18，A298）
 *   玩家报告：列表页三张卡片**全部置灰**显示「已有运行中的策略」，
 *   没有任何入口能进入详情、续算力、入金、暂停/停止。
 *
 *   根因不是"面板缺按钮"（按钮一直都在），而是：
 *     · 市场页用**一个全局布尔** hasActive 判断；
 *     · 而 active_strategy_id 是**全局值**（三张卡上一样），
 *       它只能回答"我有没有活跃策略"，回答不了"它属于哪张卡"；
 *     · 于是那一张本该变成「管理此策略」的卡也被置灰 → **导航死锁**。
 *
 * ★★ 为什么必须「挂起真实组件」才测得出来
 *   这个 bug **不产生任何报错**：没有异常、没有警告，只是那个按钮多了一个
 *   `disabled`。纯逻辑测试只能断言"函数返回了 false"，断言不到
 *   "模板里 v-if 的**顺序**把本该可点的分支走到了 disabled 的那一支"。
 *   所以本测试：真实的 Vue 运行时 + 真实 Pinia + **真实 store** + 真实 SFC 编译产物，
 *   只替换两处外部世界：`@/api/strategy`（数据来源）与 `vue-router`（导航目的地）。
 *
 * ★ 覆盖分组
 *   A 市场页：活跃卡必须可点 + 其余仍置灰 + 点击真的跳 /strategy/:id
 *     A5 是**反证**：把 active_strategy_code 去掉（模拟旧后端）→ 复现原 bug。
 *        反证很重要 —— 它证明本条测试**真的能抓住**这个缺陷，而不是恒绿。
 *   B 面板页：入金/出金/暂停/停止 是否可达；终态能否把剩余算力取回
 */

import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import StrategyMarket from '../src/views/Strategy/StrategyMarket.vue'
import StrategyPanel from '../src/views/Strategy/StrategyPanel.vue'
import {
  calls as apiCalls,
  resetStrategyApiStub,
  setDetail,
  setLogs,
  setMarket,
} from './test-stub-strategy-api'
import {
  navigations,
  resetRouterStub,
  setRouteState,
} from './test-stub-vue-router'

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

/** 等挂载后的异步动作（onMounted 里的 fetch*) 落地 */
async function flush(): Promise<void> {
  await nextTick()
  await sleep(0)
  await nextTick()
  await sleep(0)
  await nextTick()
}

/** 极简 DOM 元素 → 是否不可点（Vue 对 :disabled 走 property，静态 disabled 走属性） */
function isDisabled(node: any): boolean {
  if (!node) return true
  return node.disabled === true || node.hasAttribute('disabled')
}

/** 按钮文案（去掉多余空白，便于断言） */
function textOf(node: any): string {
  return (node?.textContent ?? '').replace(/\s+/g, ' ').trim()
}

// ===========================================================================
// 造数据
// ===========================================================================
/** 一张市场卡片 */
function marketItem(code: string, opts: { unlocked?: boolean; activeCode?: string | null } = {}) {
  const names: Record<string, string> = {
    dual_ma: 'AI 趋势感知引擎',
    bollinger: 'AI 均值回归引擎',
    multi_factor: 'AI 多因子引擎',
  }
  const activeCode = opts.activeCode ?? null
  return {
    code,
    name: names[code] ?? code,
    tier: code === 'dual_ma' ? 'T1' : code === 'bollinger' ? 'T2' : 'T3',
    unlock_cost: 0,
    cost_per_call: 1,
    tagline: '测试用',
    self_statement: '我会亏钱。',
    params_meta: [],
    unlocked: opts.unlocked ?? true,
    // ★ 后端契约：这个字段是**全局值**，三张卡上相同（正是 bug 的来源）
    active_strategy_id: activeCode ? 42 : null,
    // ★ 后端契约：只有活跃策略**所属的那张卡**与它相等
    active_strategy_code: activeCode,
  }
}

/** 一份详情 */
function detailPayload(status: string, pool: number, opts: { canStart?: boolean } = {}) {
  return {
    strategy: {
      id: 42,
      strategy_code: 'bollinger',
      name: 'AI 均值回归引擎',
      tier: 'T2',
      status,
      params: { window: 20 },
      margin_pool: pool,
      cumulative_ai_cost: 3,
      cumulative_pnl: 0,
      occupied_margin: 0,
      position_snapshot: null,
      last_signal_at: null,
      last_run_at: null,
      created_at: null,
      updated_at: null,
      cost_per_call: 1,
      can_start: opts.canStart ?? false,
    },
    income: {
      deposited_total: pool + 3,
      ai_cost: 3,
      trading_pnl: 0,
      occupied_margin: 0,
      pool_balance: pool,
    },
    logs: [],
  }
}

/** 挂载一个页面并返回容器 */
async function mountPage(
  component: any,
  options: { routeParams?: Record<string, string> } = {},
) {
  resetRouterStub()
  if (options.routeParams) setRouteState({ params: options.routeParams })

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(component)
  app.use(pinia)
  app.mount(container)
  await flush()

  return {
    container,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 点一个节点（派发 click） */
async function click(node: any): Promise<void> {
  // ★ 容 null：若某个注入/回归把按钮改没了，前面的 check 已经报 ❌，
  //   这里绝不能再抛 TypeError —— 崩溃会**中断后续断言**，
  //   于是只能看到“第一条红”，而真正的失败清单看不全（docs/09 坑 15）。
  if (!node) {
    await flush()
    return
  }
  node.dispatchEvent({ type: 'click', target: node })
  await flush()
}

// ===========================================================================
async function main(): Promise<void> {
  // ==========================================================================
  section('A 组 · 市场页：活跃策略的卡片必须可点（本次修复的核心）')
  // ==========================================================================
  {
    resetStrategyApiStub()
    // 三张都已解锁；活跃策略是 bollinger（id=42）
    setMarket([
      marketItem('dual_ma', { activeCode: 'bollinger' }),
      marketItem('bollinger', { activeCode: 'bollinger' }),
      marketItem('multi_factor', { activeCode: 'bollinger' }),
    ])

    const { container, unmount } = await mountPage(StrategyMarket)

    // ---- 命中的那一张：必须是可点的「管理此策略」 ----
    const manage = container.querySelector('[data-testid="strategy-manage-bollinger"]')
    check(manage !== null, 'A1 活跃策略的卡片渲染出「管理此策略」按钮')
    check(textOf(manage).includes('管理此策略'), 'A2 按钮文案是「管理此策略」', textOf(manage))
    check(!isDisabled(manage), 'A3 该按钮**可点**（旧实现这里被 disabled）')

    // ---- 其余两张：仍应置灰（每人只能有 1 个活跃策略） ----
    const busy1 = container.querySelector('[data-testid="strategy-busy-dual_ma"]')
    const busy2 = container.querySelector('[data-testid="strategy-busy-multi_factor"]')
    check(busy1 !== null && isDisabled(busy1), 'A4 dual_ma 仍显示「已有运行中的策略」且禁用')
    check(busy2 !== null && isDisabled(busy2), 'A5 multi_factor 同样置灰')
    check(
      container.querySelector('[data-testid="strategy-create-dual_ma"]') === null,
      'A6 有活跃策略时不会同时出现「创建策略」按钮',
    )

    // ---- 点击真的会导航到 /strategy/:id ----
    await click(manage)
    const nav = navigations[navigations.length - 1]
    check(
      nav?.name === 'strategy-panel' && String(nav?.params?.id) === '42',
      'A7 点击跳转到运行面板（路由名 strategy-panel，id=42）',
      JSON.stringify(nav),
    )

    unmount()
  }

  // --------------------------------------------------------------------------
  // ★★ 反证：模拟「旧后端」——没有 active_strategy_code 字段。
  //    此时前端无法知道活跃策略属于哪张卡，只能保持旧行为（三张全灰）。
  //    本反证的作用：证明 A 组那几条断言**真的能抓住**这个缺陷。
  //    （若把 A 组的实现改回旧的全局布尔，A1 会立刻变红。）
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    const legacy = (code: string) => {
      const item = marketItem(code, { activeCode: 'bollinger' })
      // 旧后端的 payload：只有 id，没有 code
      delete item.active_strategy_code
      return item
    }
    setMarket([legacy('dual_ma'), legacy('bollinger'), legacy('multi_factor')])

    const { container, unmount } = await mountPage(StrategyMarket)
    const manage = container.querySelector('[data-testid="strategy-manage-bollinger"]')
    const busy = container.querySelector('[data-testid="strategy-busy-bollinger"]')

    check(
      manage === null && busy !== null,
      'A8 反证（旧后端缺字段）：三张全灰、无管理入口 —— 即本次反馈的症状',
    )
    unmount()
  }

  // --------------------------------------------------------------------------
  // 没有活跃策略时：三张都应可点「创建策略」
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    setMarket([marketItem('dual_ma'), marketItem('bollinger'), marketItem('multi_factor')])

    const { container, unmount } = await mountPage(StrategyMarket)
    const creates = ['dual_ma', 'bollinger', 'multi_factor'].map((code) =>
      container.querySelector(`[data-testid="strategy-create-${code}"]`),
    )
    check(
      creates.every((node) => node !== null && !isDisabled(node)),
      'A9 无活跃策略时，三张卡都可点「创建策略」',
    )
    unmount()
  }

  // ==========================================================================
  section('B 组 · 面板页：入金 / 出金 / 暂停 / 停止 是否可达')
  // ==========================================================================
  {
    resetStrategyApiStub()
    setDetail(detailPayload('running', 500, { canStart: false }))
    setLogs([])

    const { container, unmount } = await mountPage(StrategyPanel, {
      routeParams: { id: '42' },
    })

    const ids = [
      'strategy-action-pause',
      'strategy-action-stop',
      'strategy-action-deposit',
      'strategy-action-withdraw',
    ]
    for (const id of ids) {
      const node = container.querySelector(`[data-testid="${id}"]`)
      check(node !== null && !isDisabled(node), `B1 running 状态下「${id}」存在且可点`)
    }

    // 点「暂停」→ 真的发出 pause 请求，且状态变 paused
    const pause = container.querySelector('[data-testid="strategy-action-pause"]')
    await click(pause)
    check(
      apiCalls.some((c: any) => c.fn === 'pause' && c.id === 42),
      'B2 点「暂停」确实调用了 pause 接口',
      JSON.stringify(apiCalls.filter((c: any) => c.fn === 'pause')),
    )
    const badge = container.querySelector('[data-testid="strategy-status-badge"]')
    check(badge?.getAttribute('data-status') === 'paused', 'B3 暂停后状态徽标变为 paused')

    // 暂停态必须明确写出「当前版本不支持修改参数」（而不是"以后支持"这种模糊承诺）
    const pausedHint = container.querySelector('[data-testid="strategy-paused-hint"]')
    check(pausedHint !== null, 'B4 暂停状态出现明确提示')
    check(
      textOf(pausedHint).includes('不支持修改参数'),
      'B5 该提示明确说明"不支持修改参数"（不写"以后支持"）',
      textOf(pausedHint).slice(0, 60),
    )

    unmount()
  }

  // --------------------------------------------------------------------------
  // ★ 终态（已停止）且池子里还有钱：必须给「出金」
  //   旧实现是 v-if="!isTerminal" → 出金消失 → 剩余算力永久卡在策略里
  //   （后端 withdraw 并不拒绝已停止的策略，钱取得出，只是界面把入口藏了）
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    setDetail(detailPayload('stopped', 800, { canStart: false }))

    const { container, unmount } = await mountPage(StrategyPanel, {
      routeParams: { id: '42' },
    })

    const withdraw = container.querySelector('[data-testid="strategy-action-withdraw"]')
    check(withdraw !== null, 'B6 已停止但池子有余额 → 出金按钮**存在**（钱能取回）')
    check(!isDisabled(withdraw), 'B7 该出金按钮可点')
    check(
      container.querySelector('[data-testid="strategy-action-deposit"]') === null,
      'B8 已停止 → 不再显示「入金」（终态不能再启动）',
    )
    check(
      container.querySelector('[data-testid="strategy-action-pause"]') === null,
      'B9 已停止 → 不显示「暂停」',
    )
    const stoppedHint = container.querySelector('[data-testid="strategy-stopped-hint"]')
    check(
      stoppedHint !== null && textOf(stoppedHint).includes('出金'),
      'B10 提示玩家把剩余算力转回主账户',
      textOf(stoppedHint).slice(0, 50),
    )

    // 点出金 → 真的发请求（密码弹窗出现后由 confirmAmount 完成，这里只验入口可达）
    // ★ 注意：PasswordConfirm 用 `<Teleport to="body">`，
    //   节点落在 document.body 下、**不在 container 里**。
    //   只在 container 里找会永远是 null（而那是测试写错了，不是产品坏了）。
    await click(withdraw)
    const modal = document.body.querySelector('[data-testid="strategy-password-modal"]')
    check(modal !== null, 'B11 点「出金」能打开密码确认弹窗（入口没有被挡住）')

    unmount()
  }

  // --------------------------------------------------------------------------
  // 已爆仓（池子被清零）：不显示出金 —— 不制造一个点了必然失败的按钮
  // --------------------------------------------------------------------------
  {
    resetStrategyApiStub()
    setDetail(detailPayload('liquidated', 0, { canStart: false }))

    const { container, unmount } = await mountPage(StrategyPanel, {
      routeParams: { id: '42' },
    })
    check(
      container.querySelector('[data-testid="strategy-action-withdraw"]') === null,
      'B12 已爆仓且池子为 0 → 不显示出金（没有钱可取）',
    )
    unmount()
  }

  // ==========================================================================
  // 汇总
  // ==========================================================================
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

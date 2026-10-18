// @ts-nocheck —— 测试替身，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-stub-strategy-api.ts
 * 用途: `@/api/strategy` 的测试替身（**只替数据来源，不替任何逻辑**）。
 *
 * ★★ 为什么替的是 API 层而不是 store 层（这条决定了本测试有没有价值）
 *   `activeStrategyCode` 的推导发生在 **真实 store** 里：
 *       market.find(item => item.active_strategy_code ...)
 *   如果连 store 一起替掉，那"活跃策略属于哪张卡"这段逻辑就变成**我另写一份**，
 *   测的是替身、不是产品代码（docs/09 S23/S26 那一族：用错替身，证明的是替身）。
 *   所以这里只换**网络数据**，store / 组件 / 模板编译结果全是真的。
 *
 * ★★ 文件头必须列全真实模块的导出面（docs/09 S24：替身比真模块少一块 → 构建期报错）
 *   真实 `@/api/strategy` 导出 13 个函数：
 *     fetchStrategyMarket, unlockStrategy, createStrategy,
 *     fetchStrategyDetail, fetchStrategyLogs,
 *     depositToStrategy, withdrawFromStrategy,
 *     startStrategy, pauseStrategy, resumeStrategy, stopStrategy,
 *     forceCloseStrategy,               ← 2026-10-18 A302 新增
 *     describeStrategyError
 *   下面逐个实现。少一个，esbuild 会在 import 处报
 *   "No matching export ..."，而**只有真跑到这条测试时才看得见** ——
 *   这正是 S24 的教训。
 *   ⚠️ 本轮又踩了一次这个坑（force_close 只改了真实模块与 store，忘了 stub），
 *      由 verify:all 的 test:strategy-panel 当场拖住。
 *
 * ★ 行为约定：所有写操作都直接**改变 stub 里的市场数据**，让 store 的
 *   "写操作把响应写回 state" 那条路径也能被真实覆盖。
 */

/** stub 的"服务端"状态 —— 测试通过 reset() 摆场景 */
const server = {
  /** GET /market 的返回：三张卡片 */
  market: [],
  /** GET /{id} 的返回：详情（策略 + 盈亏构成 + 日志） */
  detail: null,
  /** GET /{id}/logs 的返回 */
  logs: [],
}

/** 记录所有写操作的调用，供测试断言"请求有没有发出去" */
export const calls = []

/** 重置 stub（每个用例前调用） */
export function resetStrategyApiStub(): void {
  server.market = []
  server.detail = null
  server.logs = []
  calls.length = 0
}

/** 直接设置市场数据 */
export function setMarket(items) {
  server.market = items
}

/** 直接设置详情数据 */
export function setDetail(detail) {
  server.detail = detail
}

/** 设置日志 */
export function setLogs(logs) {
  server.logs = logs
}

/** 当前市场数据（断言时用） */
export function getMarket() {
  return server.market
}

// ===========================================================================
// 市场
// ===========================================================================
export function fetchStrategyMarket() {
  return Promise.resolve({ strategies: server.market })
}

// ===========================================================================
// 解锁 / 创建
// ===========================================================================
export function unlockStrategy(strategyCode, _password) {
  calls.push({ fn: 'unlock', strategyCode })
  // 后端复用市场响应：把对应卡片标记为已解锁
  server.market = server.market.map((item) =>
    item.code === strategyCode ? { ...item, unlocked: true } : item,
  )
  return Promise.resolve({ strategies: server.market })
}

export function createStrategy(strategyCode, params, _password) {
  calls.push({ fn: 'create', strategyCode, params })
  return Promise.resolve({
    strategy: { ...server.detail?.strategy, strategy_code: strategyCode },
    message: '创建成功',
  })
}

// ===========================================================================
// 详情 / 日志
// ===========================================================================
export function fetchStrategyDetail(id) {
  calls.push({ fn: 'fetchDetail', id })
  return Promise.resolve(server.detail)
}

export function fetchStrategyLogs(id, limit = 100) {
  calls.push({ fn: 'fetchLogs', id, limit })
  return Promise.resolve(server.logs)
}

// ===========================================================================
// 资金
// ===========================================================================
export function depositToStrategy(id, amount, _password) {
  calls.push({ fn: 'deposit', id, amount })
  return Promise.resolve({ strategy: server.detail.strategy, message: `已入金 ${amount} 点` })
}

export function withdrawFromStrategy(id, amount, _password) {
  calls.push({ fn: 'withdraw', id, amount })
  return Promise.resolve({ strategy: server.detail.strategy, message: `已出金 ${amount} 点` })
}

// ===========================================================================
// 状态流转
// ===========================================================================
function transition(fn, id, nextStatus) {
  calls.push({ fn, id })
  if (server.detail?.strategy) {
    server.detail = {
      ...server.detail,
      strategy: { ...server.detail.strategy, status: nextStatus },
    }
  }
  return Promise.resolve({ strategy: server.detail.strategy, message: fn })
}

export function startStrategy(id) {
  return transition('start', id, 'running')
}

export function pauseStrategy(id) {
  return transition('pause', id, 'paused')
}

export function resumeStrategy(id) {
  return transition('resume', id, 'running')
}

export function stopStrategy(id) {
  return transition('stop', id, 'stopped')
}

/**
 * 强制平仓（2026-10-18 A302）。
 *
 * ★★ 替身里这三件事必须镜像真实后端，否则测试会“假绿”：
 *   1) **不改 status** —— 强制平仓的语义是“只平当前这一笔”，
 *      running 仍然 running（AI 下一轮会重新判断）。
 *      若替身在这里把状态改成 paused，就会掩盖“产品代码误改状态”的回归。
 *   2) occupied_margin → 0，pool_balance 加上释放的金额（钱回池子）。
 *   3) **新增一条日志** —— 面板靠它让玩家看到“这次是人平的”。
 *      若替身不写日志，“平仓后日志里出现玩家强制平仓”那条断言就永远测不到。
 */
export function forceCloseStrategy(id, _password) {
  calls.push({ fn: 'forceClose', id })
  const current = server.detail
  if (current?.strategy) {
    const released = Number(current.income?.occupied_margin ?? 0)
    server.detail = {
      ...current,
      // ★ 刻意不改 status（只在注释里强调：这是断言的前提）
      strategy: { ...current.strategy, occupied_margin: 0, position_snapshot: null },
      income: current.income
        ? {
            ...current.income,
            occupied_margin: 0,
            pool_balance: Number(current.income.pool_balance ?? 0) + released,
          }
        : current.income,
    }
    // 后端会写一条 system 日志（strategy_runner.log_event）
    const added = {
      id: Math.max(0, ...server.logs.map((l) => Number(l.id) || 0)) + 1,
      kind: 'system',
      message: '玩家强制平仓',
      detail: { trigger: 'force_close' },
      created_at: null,
    }
    server.logs = [added, ...server.logs]
    server.detail.logs = server.logs
  }
  return Promise.resolve({
    strategy: server.detail.strategy,
    message: '已强制平仓 1 笔，资金已退回策略池',
  })
}

// ===========================================================================
// 错误文案
// ===========================================================================
export function describeStrategyError(_error) {
  return '操作失败（stub）'
}

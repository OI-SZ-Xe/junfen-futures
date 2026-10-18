// @ts-nocheck —— 测试替身，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-stub-position-api.ts
 * 用途: `@/api/position` 的测试替身（只替数据来源，不替任何逻辑）。
 *
 * ★★ 为什么必须列全真实模块的导出面（docs/09 S24）
 *   真实 `@/api/position` 导出：
 *     getPositions, getPosition, getSettlements, positionApi, default
 *   少一个，esbuild 会在 import 处报 "No matching export ..."，
 *   而**只有真跑到这条测试时才看得见** —— 这正是 S24 的教训。
 *   （本测试只用到 getSettlements，但类型 `positionApi` 与 default 也要给，
 *     否则将来别人 import 它们就炸。）
 */

/** stub 的"服务端"数据 */
const server = {
  items: [],
  extra: {},
}

/** 记录调用（断言"请求了第几页"） */
export const settlementCalls = []

export function resetPositionApiStub(): void {
  server.items = []
  server.extra = {}
  settlementCalls.length = 0
}

/**
 * 设置结算单数据。
 *
 * @param rows     这一批要返回的明细
 * @param extra    汇总字段覆盖（total_pnl / win_count / ...）
 */
export function setSettlements(rows, extra = {}) {
  server.items = rows
  server.extra = extra
}

/**
 * 结算单列表。
 *
 * ★ 刻意实现**真实的分页语义**：按 limit/offset 切分 ——
 *   否则「加载更多」这类测试会因为替身永远返回全量而假绿。
 */
export function getSettlements(query = {}) {
  const limit = query?.limit ?? 50
  const offset = query?.offset ?? 0
  settlementCalls.push({ limit, offset })

  const page = server.items.slice(offset, offset + limit)
  const total = server.items.length

  return Promise.resolve({
    items: page,
    count: page.length,
    // 汇总针对**全量**（与后端契约一致：不随翻页变化）
    total_pnl: server.extra.total_pnl ?? 0,
    total_fee: server.extra.total_fee ?? 0,
    win_count: server.extra.win_count ?? 0,
    loss_count: server.extra.loss_count ?? 0,
    win_rate: server.extra.win_rate ?? null,
    liquidated_count: server.extra.liquidated_count ?? 0,
    // 让测试能拿到"服务端总条数"
    _total: total,
  })
}

/** 持仓（本测试不用，但必须导出，见文件头 S24） */
export function getPositions() {
  return Promise.resolve({ items: [], meta: { total: 0, limit: 50, offset: 0 } })
}

export function getPosition(_positionId) {
  return Promise.resolve(null)
}

export const positionApi = { getPositions, getPosition, getSettlements }

export default positionApi

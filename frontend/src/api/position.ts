/**
 * 文件路径: frontend/src/api/position.ts
 * 用途: 持仓与结算接口封装。
 *
 * 对应后端：backend/app/api/position.py
 *   GET /api/position/list         → PositionList（持仓 + 账户汇总）
 *   GET /api/position/settlements  → SettlementList（结算记录）
 *   GET /api/position/{id}         → PositionOut（单个持仓）
 *
 * ★ 为什么单独一个文件而不是塞进 api/trade.ts
 *   后端把这两块分在不同路由（/trade 写交易、/position 读持仓），
 *   前端跟着分能让「哪个接口属于哪个域」一目了然。
 *   另外这样可以避免在 store 里写 `await import('@/utils/request')` ——
 *   那种「动态/静态混用」会触发 Vite 构建警告（见上一步的 F3），
 *   而本文件是**静态**引入 request，完全符合分层约定。
 *
 * ⚠️ 注意路径是 `/position/list`（不是 `/position`）。
 *    后端 router 的 prefix 是 /position，但列表接口显式定义为 `/list`。
 *    少写 `/list` 会 404 —— 这类「看起来该能通却 404」的路径问题最容易耗时。
 */

import { request } from '@/utils/request'
import type { PageQuery, SymbolFilterQuery } from '@/types/api'
import type { Position, PositionList, SettlementList } from '@/types/model'

/**
 * 持仓列表 + 账户汇总。
 *
 * :param options.channelId 钱包域（频道资金独立）：
 *   · 不传 / undefined → **Mode A（交易大厅）**，行为与改造前逐字一致；
 *   · 传数字 → 该频道（后端只返回 `channel_id = 该频道` 的仓，
 *     并把 `balance` 换成**频道钱包余额**）。
 *
 * ★★ 为什么必须传对（而不是让它默认查全部）：
 *   后端不传时按 Mode A 处理。若在频道页忘了传，界面会显示
 *   “大厅的余额 + 大厅的仓”当作频道账户 —— 每一列都有值，全是错的。
 *   因此频道页统一由 `positionStore.setScope(id)` 设好域，本函数从那里取。
 *
 * `_silent: true`：持仓面板自己会在容器里显示错误与重试按钮，
 * 弹全局 toast 会在「行情频繁刷新 + 每条持仓都失败」时叠成一片。
 */
export function getPositions(options?: {
  symbol?: string
  includeClosed?: boolean
  /** 钱包域；不传 = Mode A。传 undefined 与不传等价 */
  channelId?: number | null
}): Promise<PositionList> {
  const params: Record<string, unknown> = {}
  if (options?.symbol) params.symbol = options.symbol
  if (options?.includeClosed !== undefined) params.include_closed = options.includeClosed
  // ★ 只在**明确是频道**时才带 channel_id：
  //   传 null/undefined 都是 Mode A，但把它们拼成 `channel_id=null` 这种字符串
  //   会让 FastAPI 解析失败（可选 int 收到 'null' → 422）。
  if (typeof options?.channelId === 'number') params.channel_id = options.channelId

  return request.get<PositionList>('/position/list', params, { _silent: true })
}

/** 单个持仓详情 */
export function getPosition(positionId: number): Promise<Position> {
  return request.get<Position>(`/position/${positionId}`, undefined, { _silent: true })
}

/**
 * 结算记录（已平仓的历史，含盈亏与手续费）。
 *
 * ★ 返回类型是 SettlementList，**不是** Page<Settlement>（上一轮写错了，已修正）
 *   后端 `/api/position/settlements` 的 response_model 是 `SettlementListResponse`，
 *   它的形状是：
 *     { items, count, total_pnl, total_fee, win_count, loss_count, win_rate }
 *   而 `Page<T>` 是 `{ items, meta: PageMeta }` —— **没有 meta 字段**，
 *   也没有 win_count / win_rate。
 *
 *   ⚠️ 这个错误很阴：TypeScript 只在**访问 .meta 时**报错，
 *      而如果调用方只用了 `.items`（很常见），编译完全通过、
 *      运行时也正常 —— 直到某天有人想读 meta.total 才会发现是 undefined。
 *      因此这里显式修正类型，让所有调用方都能拿到 count / win_rate 等真实字段。
 *
 *   附带好处：胜负统计（win_count / loss_count / win_rate）是**全量**的，
 *   与本页返回的条数无关（后端刻意如此，否则翻页时胜率会跳）——
 *   资金曲线的调用方可以直接信任这些汇总值。
 */
export function getSettlements(query?: SymbolFilterQuery): Promise<SettlementList> {
  return request.get<SettlementList>('/position/settlements', query, { _silent: true })
}

/** 持仓接口集合 */
export const positionApi = {
  getPositions,
  getPosition,
  getSettlements,
}

export default positionApi

export type { PageQuery }

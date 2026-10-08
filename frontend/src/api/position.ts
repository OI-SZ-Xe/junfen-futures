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
import type { Page, PageQuery, SymbolFilterQuery } from '@/types/api'
import type { Position, PositionList, Settlement } from '@/types/model'

/**
 * 持仓列表 + 账户汇总。
 *
 * `_silent: true`：持仓面板自己会在容器里显示错误与重试按钮，
 * 弹全局 toast 会在「行情频繁刷新 + 每条持仓都失败」时叠成一片。
 */
export function getPositions(options?: {
  symbol?: string
  includeClosed?: boolean
}): Promise<PositionList> {
  const params: Record<string, unknown> = {}
  if (options?.symbol) params.symbol = options.symbol
  if (options?.includeClosed !== undefined) params.include_closed = options.includeClosed

  return request.get<PositionList>('/position/list', params, { _silent: true })
}

/** 单个持仓详情 */
export function getPosition(positionId: number): Promise<Position> {
  return request.get<Position>(`/position/${positionId}`, undefined, { _silent: true })
}

/** 结算记录（已平仓的历史，含盈亏与手续费） */
export function getSettlements(query?: SymbolFilterQuery): Promise<Page<Settlement>> {
  return request.get<Page<Settlement>>('/position/settlements', query, { _silent: true })
}

/** 持仓接口集合 */
export const positionApi = {
  getPositions,
  getPosition,
  getSettlements,
}

export default positionApi

export type { PageQuery }

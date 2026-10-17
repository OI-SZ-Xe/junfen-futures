/**
 * 文件路径: frontend/src/api/market.ts
 * 用途: 行情（K 线）接口封装 —— GET /api/market/klines。
 *
 * 对应后端：backend/app/api/market.py
 *   · **公开接口**，不需要认证（不解析令牌，也就不查数据库）
 *   · 返回的格式**直接就是** TradingView Lightweight Charts 所需形状
 *   · `time` 是**秒**级 UTC（不是毫秒，见 types/api.KlineBar 的说明）
 *   · 未知品种 → 404 SYMBOL_NOT_FOUND；非法 period/limit → 422
 *   · Redis 不可用 → 200 + 空数组（降级，不是错误）
 *
 * ⚠️ 关于「前端要不要自己聚合长周期」：
 *   不要。后端已用同一套 aggregate_bars 把 5m/15m/1h/1d 聚好（并有单测）。
 *   前端若再聚一遍，两边算法一旦有细微差别（例如桶对齐方式），
 *   就会出现「同一时刻 5 分钟图的收盘价与 1 分钟图对不上」这类极难排查的现象。
 *   前端只负责把**当前未收线的那根**用实时 tick 打补丁（见 stores/market.ts）。
 */

import { request } from '@/utils/request'
import type { EventSchedule, KlineListResponse, KlineQuery } from '@/types/api'
import { KLINE_FETCH_LIMIT } from '@/utils/constants'

/**
 * 拉取 K 线。
 *
 * `_silent: true`：图表自己会在容器里显示「暂无行情 / 加载失败」，
 * 再弹一个全局 toast 属于重复打扰（切周期时会连点几次，弹窗会叠成一片）。
 *
 * @param symbol 品种代码
 * @param period 后端周期（'1m' | '5m' | ...）；不传则后端用基础周期 1m
 * @param limit  根数上限（1~1500）
 */
export function fetchKline(
  symbol: string,
  period?: KlineQuery['period'],
  limit: number = KLINE_FETCH_LIMIT,
): Promise<KlineListResponse> {
  const params: KlineQuery = { symbol, limit }
  if (period) {
    params.period = period
  }
  return request.get<KlineListResponse>('/market/klines', params, { _silent: true })
}

/**
 * 拉取「下一次事件触发时刻」（Mode A 倒计时用）。
 *
 * 对应后端 `GET /api/market/schedule`：公开接口、不查数据库。
 * 返回 4 个 **epoch 毫秒**时间戳（quiz / monthly / final / adaptive），
 * 前端用 `Date.now()` 直接相减。
 *
 * ★ 为什么需要这个接口（既然已经有 WS 推送）：
 *   WS 只在**事件刚触发时**推一条。若玩家在两次事件之间打开页面（最常见的情况），
 *   或者 WS 曾经断线过，前端手上就没有数据。两层兼底：
 *     · WS snapshot（首屏）
 *     · 本接口（mount / 重连时主动拉一次）
 *
 * `_silent: true`：倒计时拿不到只是“不显示”，弹一个全局 toast 反而打断交易。
 */
export function fetchSchedule(): Promise<EventSchedule> {
  return request.get<EventSchedule>('/market/schedule', undefined, { _silent: true })
}

/** 行情接口集合 */
export const marketApi = {
  fetchKline,
  fetchSchedule,
}

export default marketApi

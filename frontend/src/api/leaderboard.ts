/**
 * 文件路径: frontend/src/api/leaderboard.ts
 * 用途: 排行榜接口封装 —— 资金榜、盈利榜。
 *
 * 对应后端：backend/app/api/leaderboard.py
 *   GET /api/leaderboard/balance → Leaderboard
 *   GET /api/leaderboard/profit  → Leaderboard
 *
 * ★ 三条必须知道的后端契约
 *
 *   1) **这个接口不需要登录也能看**（后端用的是 OptionalUser）。
 *      校园大屏/旁观场景要能直接看到榜单。登录后额外返回 `me`（自己的名次），
 *      未登录时 `me` 为 null。
 *      → 前端**不要**给它加 requiresAuth 之类的限制，也不要因为未登录就不渲染。
 *
 *   2) **导演与匿名玩家不上榜**（两条硬规则，不是后端漏了）：
 *      · role 必须是 player（导演/超管排除）
 *      · username 必须非空（匿名玩家排除）
 *      所以「我登录了但榜上没有我」有两种正常解释：我是导演，或我是匿名玩家。
 *      此时后端 `me` 也是 null —— 界面要能解释这件事，不能显示成「排名 -」。
 *
 *   3) **两个榜的口径不同，数字不可直接相减**：
 *      · balance = 当前账户余额
 *      · profit  = Σ(结算单盈亏 − 手续费) —— 即「靠**交易**赚了多少」，
 *        **不含**分红等非交易收入，也**不含**未平仓浮盈。
 *      因此可能出现「余额涨了但盈利榜是负的」（分红到账 / 浮盈未平仓）。
 *      这是设计口径（见 docs/08 P12），不是 bug。
 *
 * ⚠️ limit 上限 200（后端 MAX_LIMIT）。传更大值会被夹取，不会报错。
 */

import { request } from '@/utils/request'
import type { Leaderboard } from '@/types/model'

/** 排行维度 */
export type LeaderboardScope = 'balance' | 'profit'

/**
 * 取排行榜。
 *
 * @param scope  balance 资金 / profit 盈利
 * @param limit  返回条数（1~200）
 * @param offset 跳过条数（翻页用）
 */
export function getLeaderboard(
  scope: LeaderboardScope = 'balance',
  options?: { limit?: number; offset?: number },
): Promise<Leaderboard> {
  const params: Record<string, unknown> = {}
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<Leaderboard>(`/leaderboard/${scope}`, params, { _silent: true })
}

/** 资金榜 */
export function getBalanceLeaderboard(options?: {
  limit?: number
  offset?: number
}): Promise<Leaderboard> {
  return getLeaderboard('balance', options)
}

/** 盈利榜 */
export function getProfitLeaderboard(options?: {
  limit?: number
  offset?: number
}): Promise<Leaderboard> {
  return getLeaderboard('profit', options)
}

/** 排行榜接口集合 */
export const leaderboardApi = {
  getLeaderboard,
  getBalanceLeaderboard,
  getProfitLeaderboard,
}

export default leaderboardApi

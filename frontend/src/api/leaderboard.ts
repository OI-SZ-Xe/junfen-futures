/**
 * 文件路径: frontend/src/api/leaderboard.ts
 * 用途: 排行榜接口封装 —— 资金榜、盈利榜。
 *
 * 对应后端：backend/app/api/leaderboard.py
 *   GET /api/leaderboard/balance        → Leaderboard
 *   GET /api/leaderboard/profit         → Leaderboard
 *   GET /api/channel/{id}/leaderboard   → Leaderboard（**频道榜**，本轮新增）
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

/**
 * 频道榜（按**频道钱包余额**倒序）。
 *
 * :param channelId 频道 ID
 *
 * ★★ 与全局榜的三处差异（都是后端有意的，前端不要“纠正”它）：
 *   1) 数据源：读 `channel_accounts.balance`（频道钱包），**不是** `users.balance`。
 *      → 同一个人在两个榜上的名次**本来就可以不一样**（两套钱包隔离）。
 *   2) 入围范围：只统计**本频道成员**。
 *   3) 上榜资格沿用全局规则（导演与匿名玩家不上榜）。
 *      ⚠️ 可见后果：**匿名玩家在频道里也看不到自己**（`me` 为 null）。
 *         这是把现有规则沿用到新场景，不是新发明（见 docs/08 A169）。
 *
 * ★ 返回结构与全局榜**完全相同**（都是 LeaderboardResponse），
 *   所以两个榜可以复用同一个展示组件（Leaderboard.vue）。
 *
 * ⚠️ 与 `/leaderboard/*` 一样：后端用 OptionalUser，**未登录也能看**；
 *    本函数因此不要求登录态（但实际入口在频道页，那里已需要登录）。
 */
export function getChannelLeaderboard(
  channelId: number,
  options?: { limit?: number; offset?: number },
): Promise<Leaderboard> {
  const params: Record<string, unknown> = {}
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<Leaderboard>(`/channel/${channelId}/leaderboard`, params, {
    _silent: true,
  })
}

/** 排行榜接口集合 */
export const leaderboardApi = {
  getLeaderboard,
  getBalanceLeaderboard,
  getProfitLeaderboard,
  getChannelLeaderboard,
}

export default leaderboardApi

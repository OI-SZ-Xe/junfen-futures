/**
 * 文件路径: frontend/src/api/account.ts
 * 用途: 账号接口封装 —— 账号重置（「重新开始」）。
 *
 * 对应后端：backend/app/api/account.py
 *   POST /api/account/reset → AccountResetResponse
 *
 * ★ 三条必须知道的规则
 *
 *   1) **只有资不抵债（余额 < 0）时才能重置**。余额非负会返回
 *      400 `RESET_NOT_ALLOWED`。理由：重置会把余额恢复成 10 万并免掉欠款，
 *      若任何时候都能重置，玩家一亏损就点「重新开始」把亏损抹掉，
 *      等于一个无成本的撤销键，模拟盘的风险教育意义会归零。
 *      → 前端只能在「上天台」画面里提供这个按钮（那里的前提就是资不抵债）。
 *
 *   2) **重置不会解除运营封禁（banned）**。被封禁的玩家点重置也没用 ——
 *      否则封禁形同虚设。封禁只有超级导演手动解除。
 *
 *   3) 重置**保留**成交记录与结算单（历史战绩与成就统计仍需要）。
 *
 * ⚠️ 接口不接受任何用户 ID 参数：重置的永远是「令牌对应的那个账号」。
 *    这是刻意的设计 —— 若能从请求体指定 user_id，改一下就能重置别人的帐号。
 */

import { request } from '@/utils/request'
import type { AccountResetResponse } from '@/types/api'

/**
 * 重置当前账号（「重新开始」）。
 *
 * 不传 `_silent`：这是极少发生的关键操作，失败必须让玩家看到原因
 * （如「未资不抵债，无法重置」），不能静默吞掉。
 */
export function resetAccount(): Promise<AccountResetResponse> {
  return request.post<AccountResetResponse>('/account/reset')
}

/** 账号接口集合 */
export const accountApi = {
  resetAccount,
}

export default accountApi

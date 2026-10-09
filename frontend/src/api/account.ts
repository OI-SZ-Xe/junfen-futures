/**
 * 文件路径: frontend/src/api/account.ts
 * 用途: 账号接口封装 —— 账号重置（「重新开始」）+ 个人资料统计（结算单汇总）。
 *
 * 对应后端：backend/app/api/account.py
 *   POST /api/account/reset → AccountResetResponse
 *
 * ★ 三条必须知道的规则
 *
 *   1) **只要求「没被封禁」，余额无论正负都可以重置**（P/A51 已变更）。
 *      ⚠️ 旧版本文档写的是「只有资不抵债（余额 < 0）时才能重置」—— 那是**过时**的。
 *         现在的门槛是 `can_reset(user) = not user.banned`（见 services/account.py）。
 *
 *         为什么改：旧规则虽然能防止「重置当成无成本撤销键」，
 *         但它会**诱导玩家为了重开而故意爆仓** —— 而本项目的教育目的正是
 *         「看清杠杆的后果」。一条规则反过来鼓励玩家去爆仓，属于方向性错误。
 *
 *         ⚠️ 因此**不要**在前端加「余额必须为负才能点」的禁用逻辑，
 *            那会把已经废掉的旧规则又捡回来。前端只依据后端返回的
 *            `RESET_NOT_ALLOWED` 报错（唯一触发条件是 banned）。
 *
 *   2) **重置不会解除运营封禁（banned）**。被封禁的玩家点重置会收到
 *      400 `RESET_NOT_ALLOWED`（detail.reason='banned'）—— 否则封禁形同虚设。
 *
 *   3) 重置**保留**成交记录与结算单（历史战绩与成就统计仍需要）。
 *      → 所以「爆仓次数」是**生涯累计**，重置后不会归零（见 fetchSettlementSummary）。
 *
 * ⚠️ 接口不接受任何用户 ID 参数：重置的永远是「令牌对应的那个账号」。
 *    这是刻意的设计 —— 若能从请求体指定 user_id，改一下就能重置别人的帐号。
 *
 * 【改密码去哪了】
 *   改密码的接口是 `POST /api/auth/change-password`，属于**认证域**，
 *   因此它的封装在 `api/auth.ts` 的 `changePassword()`，
 *   而不是本文件。这与项目既有分层一致：
 *   一个 api 文件对应后端的一个 api 模块（`api/account.py` ↔ `api/account.ts`）。
 */

import { request } from '@/utils/request'
import type { AccountOutcomeResponse, AccountResetResponse } from '@/types/api'
// ⚠️ SettlementList / SettlementQuery 定义在 types/model.ts（领域模型），
//    不是 types/api.ts（那个文件只放 REST 请求/响应与错误体）。
import type { SettlementList, SettlementQuery } from '@/types/model'

/**
 * 重置当前账号（「重新开始」）。
 *
 * 不传 `_silent`：这是极少发生的关键操作，失败必须让玩家看到原因
 * （如「账号已被封禁，无法重置」），不能静默吞掉。
 */
export function resetAccount(): Promise<AccountResetResponse> {
  return request.post<AccountResetResponse>('/account/reset')
}

/**
 * 查看**当前这一轮**的结局（只读，不重置）。
 *
 * ★ 为什么要有这个接口（而不是让前端自己算结局）
 *   结局判定树是「余额 vs 欠款（本金 + 利息）」外加「还完是否正好归零」，
 *   真源在后端 services/liquidation.py。前端重算就会成为**第二个真源**：
 *   后端一改门槛，就会出现「弹窗说去布吉、实际是上天台」这类**不报错**的不一致。
 *
 * ★ 用法（结局画面的标准流程）
 *   1) 玩家点「重新开始」→ 先调本接口拿到本轮结局
 *   2) 展示结局画面（「再来一局」/「先看看」）
 *   3) 玩家确认后才真正调 resetAccount()
 *   这样「结局」与「实际重置」依据的是同一份判定，不会前后矛盾。
 *
 * ⚠️ 接口**不修改任何状态**，可安全反复调用（实测无副作用）。
 *    `_silent`：结局画面前置拉取，失败时不应弹全局错误提示（不影响展示）。
 */
export function fetchAccountOutcome(): Promise<AccountOutcomeResponse> {
  return request.get<AccountOutcomeResponse>('/account/outcome', undefined, { _silent: true })
}

/**
 * 拉取结算单汇总（个人中心的「累计盈亏 / 爆仓次数」用）。
 *
 * ★ 为什么复用 `/position/settlements` 而不是另开一个统计接口：
 *   `liquidated_count` 与列表**来自同一个 WHERE、同一次扫描**
 *   （见 backend/app/api/position.py 的聚合查询）。
 *   另开一个接口就会出现两个真源 ——
 *   「结算单列表里有 3 条强平，但统计说 2 次」这种不一致极难排查。
 *
 * @param limit 取多少条明细（汇总字段与分页无关，明细仅用于按需展示）
 */
export function fetchSettlementSummary(limit = 1): Promise<SettlementList> {
  const params: SettlementQuery = { limit, offset: 0 }
  return request.get<SettlementList>('/position/settlements', params, { _silent: true })
}

/** 账号接口集合 */
export const accountApi = {
  resetAccount,
  fetchAccountOutcome,
  fetchSettlementSummary,
}

export default accountApi

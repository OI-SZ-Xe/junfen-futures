/**
 * 文件路径: frontend/src/api/channel.ts
 * 用途: 频道接口封装 —— 创建 / 加入 / 详情 / 玩家列表 / 离开 / 我的频道 / 新闻。
 *
 * 对应后端：backend/app/api/channel.py
 *   POST /api/channel/create          → ChannelOut（**201**，导演）
 *   GET  /api/channel/mine            → ChannelListResponse
 *   POST /api/channel/join            → ChannelPlayOut（200，不是 201）
 *   GET  /api/channel/{id}            → ChannelPlayOut（玩家视角，**无邀请码**）
 *   GET  /api/channel/{id}/players    → ChannelPlayersResponse
 *   GET  /api/channel/{id}/news       → NewsListResponse（本步新增）
 *   POST /api/channel/{id}/leave      → ChannelLeaveResponse
 *
 * ★★ 四个必须知道的契约点
 *
 *   1) **两种视角，字段不同**（很容易混用）：
 *        ChannelOut     —— 导演视角，含 `invite_code`
 *        ChannelPlayOut —— 玩家视角，**不含邀请码**，多一个 `can_trade`
 *      `/mine` 对导演返回 ChannelOut（带邀请码），对玩家返回同一结构但语义不同；
 *      而 `/channel/{id}` 永远返回玩家视角（即使调用者是导演）。
 *      前端不要把 ChannelOut 的 `invite_code` 当成“一定存在”。
 *
 *   2) **加入接口的返回是 200**（后端没写 status_code=201），
 *      而**创建接口是 201**。两者不一致，别按一个套路写死。
 *
 *   3) **加入失败的错误码有好几种，文案要分开**：
 *        CHANNEL_NOT_FOUND  邀请码不存在（detail 里有 invite_code 回显）
 *        CHANNEL_JOIN_FAILED 频道已结束 / 你已在频道内 / 你是该频道导演
 *      后端把这三种都归到 CHANNEL_JOIN_FAILED（message 已写明原因），
 *      因此前端**直接用后端的 message** 最准，不要自己猜。
 *
 *   4) **离开频道会把本频道的持仓全部平掉**（设计文档 11.5），
 *      所以确认框必须写清这一点 —— 玩家以为只是「退出房间」，
 *      结果仓位被强平会非常愤怒。返回体里带 closed_count / total_pnl 供展示。
 */

import { request, isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type {
  Channel,
  ChannelAccount,
  ChannelLeaveResult,
  ChannelNewsList,
  ChannelPlay,
  ChannelPlayer,
  ChannelPlayers,
} from '@/types/model'

// ===========================================================================
// 创建 / 我的
// ===========================================================================
/** 创建频道（仅导演） */
export function createChannel(payload: {
  name: string
  mode: 'B' | 'C'
  initial_fund?: number
}): Promise<Channel> {
  return request.post<Channel>('/channel/create', payload)
}

/**
 * 我的频道。
 *
 * 导演得到自己创建的频道（含邀请码）；玩家得到自己加入的频道。
 * 后端按角色自动分支，前端**不用传参数**。
 */
export function getMyChannels(): Promise<{ channels: Channel[]; total: number }> {
  return request.get<{ channels: Channel[]; total: number }>('/channel/mine', undefined, {
    _silent: true,
  })
}

// ===========================================================================
// 加入 / 离开
// ===========================================================================
/**
 * 凭邀请码加入频道。
 *
 * 邀请码大小写不敏感（后端统一转大写，还会去掉空格与连字符），
 * 因此前端**不需要**预处理，直接原样提交即可（后端 schema 里做了规范化）。
 */
export function joinChannel(
  inviteCode: string,
  role?: 'trader' | 'spectator',
): Promise<ChannelPlay> {
  const payload: { invite_code: string; role?: string } = { invite_code: inviteCode }
  if (role) payload.role = role
  return request.post<ChannelPlay>('/channel/join', payload)
}

/**
 * 离开频道（**会平掉本频道全部持仓**，见文件头说明 4）。
 */
export function leaveChannel(channelId: number): Promise<ChannelLeaveResult> {
  return request.post<ChannelLeaveResult>(`/channel/${channelId}/leave`)
}

// ===========================================================================
// 详情 / 玩家
// ===========================================================================
/** 频道详情（玩家视角，无邀请码；需要成员/导演/超管身份） */
export function getChannel(channelId: number): Promise<ChannelPlay> {
  return request.get<ChannelPlay>(`/channel/${channelId}`, undefined, { _silent: true })
}

/**
 * 频道玩家列表（导演控制台与频道排行榜共用）。
 *
 * 注意返回的是**频道内**的持仓统计（后端只统计 `channel_id = 该频道` 的仓），
 * 不会把 Mode A 的仓算进来。
 */
export function getChannelPlayers(channelId: number): Promise<ChannelPlayers> {
  return request.get<ChannelPlayers>(`/channel/${channelId}/players`, undefined, {
    _silent: true,
  })
}

// ===========================================================================
// 新闻
// ===========================================================================
/**
 * 频道新闻（本步新增的读取出口）。
 *
 * ★ 为什么需要它：新闻一直只有写入方（导演公告/插针/事件）与 WS 推送，
 *   **没有 HTTP 读取出口** —— 前端一进页面（或刷新）就是空白，
 *   而库里躺着完整历史。这个接口补齐了那一段。
 *
 * 只返回**本频道**的新闻，不含 Mode A 全局新闻（后端明确的设计）。
 */
export function getChannelNews(
  channelId: number,
  options?: { limit?: number; offset?: number },
): Promise<ChannelNewsList> {
  const params: Record<string, unknown> = {}
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<ChannelNewsList>(`/channel/${channelId}/news`, params, {
    _silent: true,
  })
}

/**
 * 我在某频道的账户（**频道钱包**）。
 *
 * ★★ 这是「频道资金独立」改造在前端的**入口接口**：
 *   进频道（加入成功、或直接打开 `/channel/:id/play`）时拉一次，
 *   把它写进 user store 的余额表（键 = channelId）。
 *   之后频道内的一切余额变动都由频道 WS 的 `player_update` 推送（带 channel_id）。
 *
 * ⚠️ 与 `/api/position/list?channel_id=` 的区别：本接口返回**纯账户层**的数据
 *    （余额/权益/保证金/持仓数），不含持仓明细。两者都存，不相互替代：
 *      · 本接口 → 频道页顶部余额（最轻，进频道时只调一次）
 *      · position/list → 持仓列表与账户汇总（持仓面板用）
 */
export function getMyChannelAccount(channelId: number): Promise<ChannelAccount> {
  return request.get<ChannelAccount>(`/channel/${channelId}/my_account`, undefined, {
    _silent: true,
  })
}

// ===========================================================================
// 类型再导出（调用方不必到处找）
// ===========================================================================
export type { Channel, ChannelPlay, ChannelPlayer, ChannelPlayers, ChannelNewsList, ChannelAccount }

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把频道类错误翻成人话。
 *
 * ★ 加入失败优先用**后端的 message**：
 *   后端把「频道已结束 / 你已在频道内 / 你是该频道导演」三种情况
 *   都归到 CHANNEL_JOIN_FAILED，但 message 里已写明具体是哪一种 ——
 *   前端再按 code 猜一遍只会猜错。
 */
export function describeChannelError(error: unknown): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>

  switch (apiError.code) {
    case ERROR_CODES.CHANNEL_NOT_FOUND: {
      // 回显玩家输入的码，便于排查「抄错一位」
      const code = typeof detail.invite_code === 'string' ? detail.invite_code : null
      return code ? `邀请码「${code}」不存在，请核对后重试` : '邀请码不存在'
    }

    case ERROR_CODES.CHANNEL_JOIN_FAILED:
      // 后端 message 已写明原因（结束 / 已在频道内 / 你是导演）
      return apiError.message || '加入频道失败'

    case ERROR_CODES.CHANNEL_KICKED:
      return '你已被移出该频道'

    case ERROR_CODES.CHANNEL_ACCOUNT_NOT_FOUND:
      // 频道账户丢失（数据不一致）：不自动补建，如实告知并给可操作的建议
      return '你在该频道的账户不存在，请退出后重新加入频道'

    case ERROR_CODES.LOAN_NOT_AVAILABLE_IN_CHANNEL:
      // D1：频道内不支持贷款（后端 400，前端也会提前把入口藏起来）
      return apiError.message || '频道内不支持贷款'

    case ERROR_CODES.FORBIDDEN:
      return apiError.message || '没有访问该频道的权限'

    case ERROR_CODES.USER_BANNED:
      return '账号已被封禁，无法加入频道'

    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'

    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

/** 频道接口集合 */
export const channelApi = {
  createChannel,
  getMyChannels,
  joinChannel,
  leaveChannel,
  getChannel,
  getChannelPlayers,
  getChannelNews,
  getMyChannelAccount,
  describeChannelError,
}

export default channelApi

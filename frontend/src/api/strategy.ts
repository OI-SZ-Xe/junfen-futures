/**
 * 文件路径: frontend/src/api/strategy.ts
 * 用途: AI 量化策略接口封装。
 *
 * 对应后端 backend/app/api/strategy.py：
 *   GET  /api/strategy/market            策略市场（含我的解锁状态）
 *   POST /api/strategy/unlock            解锁（需二次密码）
 *   POST /api/strategy/create            创建（需二次密码）
 *   GET  /api/strategy/{id}              详情（策略 + 盈亏构成 + 最近日志）
 *   GET  /api/strategy/{id}/logs         日志
 *   POST /api/strategy/{id}/deposit      入金（需二次密码）
 *   POST /api/strategy/{id}/withdraw     出金（需二次密码）
 *   POST /api/strategy/{id}/start|pause|resume|stop   状态流转
 *   POST /api/strategy/{id}/force_close  强制平仓（需二次密码，2026-10-18 A302）
 *
 * ★★ 三个必须知道的契约点
 *
 *   1) **密码只放在 body 里，绝不放进 query / URL**
 *      入金、出金、解锁、创建都要 `password`。它和登录密码是同一个，
 *      出现在 URL 里就会进浏览器历史、代理日志、Referer 头。
 *
 *   2) **"策略不存在"与"不是你的策略"都是 404**
 *      后端刻意不区分（不暴露存在性）。前端不要试图根据 detail 区分，
 *      统一提示"策略不存在"即可 —— 否则会泄露"这个 ID 真的存在"。
 *
 *   3) **池子余额不足 ≠ 主账户余额不足**
 *      前者是 `STRATEGY_POOL_INSUFFICIENT`（让玩家给策略入金），
 *      后者是 `INSUFFICIENT_BALANCE`（让玩家去充值/还款）。
 *      两种提示完全不同的动作，混用会让玩家做错事。
 */

import { request, ERROR_CODES, isApiError } from '@/utils/request'
import type { ApiError } from '@/utils/request'

import type {
  StrategyActionResponse,
  StrategyDetailResponse,
  StrategyLogOut,
  StrategyMarketResponse,
} from '@/types/strategy'

// ===========================================================================
// 市场
// ===========================================================================
/** 策略市场（全部策略 + 我的解锁状态） */
export function fetchStrategyMarket(): Promise<StrategyMarketResponse> {
  return request.get<StrategyMarketResponse>('/strategy/market')
}

// ===========================================================================
// 解锁 / 创建
// ===========================================================================
/**
 * 解锁一个策略（一次性买断，需二次密码）。
 *
 * 成功码 **201**。返回**整个市场**（后端复用同一响应）：
 * 前端拿到后直接替换 store，不必再发一次 GET —— 少一次往返，也不会出现
 * "解锁成功但列表还是旧的"这种闪一下的状态。
 */
export function unlockStrategy(
  strategyCode: string,
  password: string,
): Promise<StrategyMarketResponse> {
  return request.post<StrategyMarketResponse>('/strategy/unlock', {
    strategy_code: strategyCode,
    password,
  })
}

/**
 * 创建策略实例（需二次密码）。
 *
 * ★ 创建后状态是 `idle`（不是 running）：玩家还得入金、还能改参数。
 *   直接开跑意味着"点了创建就开始烧钱"，而那时他连面板都没看过。
 */
export function createStrategy(
  strategyCode: string,
  params: Record<string, number>,
  password: string,
): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>('/strategy/create', {
    strategy_code: strategyCode,
    params,
    password,
  })
}

// ===========================================================================
// 详情 / 日志
// ===========================================================================
export function fetchStrategyDetail(id: number): Promise<StrategyDetailResponse> {
  return request.get<StrategyDetailResponse>(`/strategy/${id}`)
}

export function fetchStrategyLogs(id: number, limit = 100): Promise<StrategyLogOut[]> {
  return request.get<StrategyLogOut[]>(`/strategy/${id}/logs`, { limit })
}

// ===========================================================================
// 资金
// ===========================================================================
/** 向策略池入金（主账户 → 池子，需二次密码） */
export function depositToStrategy(
  id: number,
  amount: number,
  password: string,
): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/deposit`, {
    amount,
    password,
  })
}

/**
 * 从策略池出金（池子 → 主账户，需二次密码）。
 *
 * ★ 有持仓时后端返回 `STRATEGY_HAS_POSITION`（400）。
 *   这不是"你操作错了"，而是"等 AI 平仓"—— 提示文案必须说清楚等什么。
 */
export function withdrawFromStrategy(
  id: number,
  amount: number,
  password: string,
): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/withdraw`, {
    amount,
    password,
  })
}

// ===========================================================================
// 状态流转
// ===========================================================================
/** 启动（idle / paused / insufficient_funds → running） */
export function startStrategy(id: number): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/start`, {})
}

/** 暂停（running → paused，持仓保留） */
export function pauseStrategy(id: number): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/pause`, {})
}

/** 恢复（paused / insufficient_funds → running） */
export function resumeStrategy(id: number): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/resume`, {})
}

/**
 * 停止（终态）。
 *
 * ★ 有持仓时后端拒绝（`STRATEGY_HAS_POSITION`），因为停止是终态：
 *   停止后 AI 不再跑，也没有任何后续动作会去平这笔仓。
 *   ⇒ 提示文案应引导玩家先点「强制平仓」（A302 起可用）。
 */
export function stopStrategy(id: number): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/stop`, {})
}

/**
 * 强制平仓：玩家亲手平掉策略仓（需二次密码）。
 *
 * ★★ 语义是「打断」，不是「接管」（2026-10-18 A302）
 *   · 只平**当前这一笔仓**，**不改策略状态**：
 *       running → 仍 running，AI 下一轮看到没仓会按新信号重新开仓；
 *       paused / insufficient_funds → 仍是那个状态，由玩家决定何时恢复。
 *   · 钱走 `to_pool=True`：保证金 + 盈亏 − 手续费退回**策略池**，
 *     不碰主账户（与 AI 自己平仓同一条路径）。
 *
 * ★ 为什么“强制”：旧的叙事是“AI 是代理，玩家不能插手它的仓”，
 *   但实际后果是 AI 扛单时玩家**什么都做不了**（不能平、不能停、不能出金），
 *   资金被永久锁在仓里。三个动作被同一个前置条件卡住 = 死锁。
 *
 * ★ 没持仓时后端返回 400（`STRATEGY_HAS_POSITION`）而不是“平了 0 笔”：
 *   按钮只在有仓时显示，走到那里说明状态已经变了（如 AI 刚好同一秒自己平了），
 *   提示“当前没有持仓”比一个假成功更不容易让人误解。
 */
export function forceCloseStrategy(
  id: number,
  password: string,
): Promise<StrategyActionResponse> {
  return request.post<StrategyActionResponse>(`/strategy/${id}/force_close`, {
    password,
  })
}

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把策略类错误翻成一句带动作的人话。
 *
 * ★★ 为什么值得单独写（而不是一律用 apiError.message）
 *   这些错误的高频失败里，有一半的关键信息是“**下一步该做什么**”，
 *   而后端 message 只能写一句通用的：
 *     · POOL_TOO_SMALL  → 「至少需要 X 点，请入金」
 *     · STRATEGY_HAS_POSITION → 「等 AI 平仓」（而不是“你操作错了”）
 *     · PARAMS_INVALID → 「哪一个参数越界了」
 *   全都写成“操作失败”的话，玩家只能反复试，而在手机上他会直接放弃。
 *
 * ⚠️ 未覆盖到的 code 一律回退到后端 message —— **不要再编一个**
 *    通用文案覆盖掉它（后端往往写得更准）。
 */
export function describeStrategyError(error: unknown): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>

  switch (apiError.code) {
    case ERROR_CODES.STRATEGY_NOT_FOUND:
      // ★ 不区分“不存在”与“不是你的”：后端刻意不暴露存在性，前端也不要猜
      return '策略不存在，请刷新页面'

    case ERROR_CODES.STRATEGY_ALREADY_UNLOCKED:
      return '该策略已解锁，无需重复购买'

    case ERROR_CODES.STRATEGY_NOT_UNLOCKED:
      return '尚未解锁该策略'

    case ERROR_CODES.PARAMS_INVALID: {
      const param = typeof detail.param === 'string' ? detail.param : null
      const base = apiError.message || '参数不合法'
      // 后端的 message 里已经带了越界值，这里不再重复拼
      return param ? `${base}（参数：${param}）` : base
    }

    case ERROR_CODES.ACTIVE_STRATEGY_EXISTS:
      return '你已有一条运行中的策略，请先停止后再创建'

    case ERROR_CODES.STRATEGY_POOL_INSUFFICIENT:
      return '策略池算力不足，请先给策略入金'

    case ERROR_CODES.POOL_TOO_SMALL:
      return apiError.message || '池子余额不足，请先入金'

    case ERROR_CODES.STRATEGY_CANNOT_START:
      return apiError.message || '当前状态不允许该操作'

    case ERROR_CODES.STRATEGY_HAS_POSITION:
      // ★ 必须说“等什么/先做什么”，否则玩家会以为是自己操作错了。
      //   注意两种情况共用同一个 code：
      //     · withdraw / stop → “先强制平仓或等 AI 平仓”
      //     · force_close 本身 → “当前没有持仓”（后端 message 已写准，直接用它）
      //   后端 message 区分了这两种，所以这里优先回传它。
      return apiError.message || '策略还有未平的持仓，请先强制平仓或等 AI 平仓'

    case ERROR_CODES.INSUFFICIENT_BALANCE:
      return '主账户余额不足'

    case ERROR_CODES.FORBIDDEN:
      // 二次密码错误与“未解锁”都是 403，靠 detail 区分（与导演控制台同一处理）
      return '密码验证失败，操作已取消'

    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

/**
 * 文件路径: frontend/src/api/director.ts
 * 用途: 导演控制台接口封装 —— 改价 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态 / 踢人 / 日志 / 当前价。
 *
 * 对应后端：backend/app/api/director.py（13 个接口）
 *   GET  /api/director/prices?channel_id=X   → DirectorPrices（**只读**，本步新增）
 *   POST /api/director/price                 → DirectorPriceResult     改价
 *   POST /api/director/event                 → DirectorEventResult     触发事件
 *   POST /api/director/pin                   → DirectorActionOut       手动插针
 *   POST /api/director/liquidate             → DirectorLiquidateResult **需密码**
 *   POST /api/director/balance               → DirectorBalanceResult   **需密码**
 *   POST /api/director/announce              → DirectorActionOut       广播公告
 *   POST /api/director/{start|pause|resume|end} → DirectorChannelState 状态切换
 *   POST /api/director/kick                  → DirectorKickResult      踢出玩家
 *   GET  /api/director/logs?channel_id=X     → DirectorLogs            操作日志
 *
 * ★★ 六个必须知道的契约点（每一条都踩过或差点踩到）
 *
 *   1) **只有 `/prices` 与 `/logs` 用 query 参数，其余全部 `channel_id` 放 body**。
 *      后端刻意的设计（schemas/director.py 文件头）：一个导演同时开多个频道时，
 *      前端只需换 body 里的 channel_id，不用切 base path。别写成路径参数。
 *
 *   2) **`/balance` 的 `amount` 是「变动金额」，不是「设定值」**：
 *      正数加钱、负数扣钱。想「把余额设成 50000」必须先读当前余额再算差 ——
 *      直接传 50000 会变成「加 50000」，而且不报错。
 *
 *   3) **敏感操作（liquidate / balance）要在 body 里带 `confirm_password`**。
 *      密码错误返回 **403**（不是 401）—— 用户已登录，只是这次操作授权不足；
 *      用 401 会让 request.ts 误以为令牌过期而触发刷新流程。
 *      ⚠️ 密码**绝不能被记进日志或本地存储**（见 stores/director.ts 的说明）。
 *
 *   4) **状态切换是 4 个独立端点**，且非法流转返回 **409 CONFLICT**
 *      （如「waiting 状态下点暂停」）。detail 里有 current / allowed_from，
 *      前端应把它翻成人话，而不是笼统说「操作失败」。
 *
 *   5) **插针的 `pct` 是相对幅度**（-0.08 = 砸低 8%），范围 ±100%；
 *      幅度不能为 0；`symbol` 传 null 表示**全部品种**。
 *      `shift_path` 默认 true —— 它同步平移 Mode B 的目标路径，
 *      否则插针会在下一帧被均值回归抹掉（看起来像「插针没生效」）。
 *
 *   6) **改价 / 插针后前端必须自己刷新价格**：这些接口只改后端，
 *      前端若还在用旧价做显示，导演会以为「没生效」然后继续改。
 *      调用方应在成功后调 `getDirectorPrices()`（store 里已封装为自动刷新）。
 */

import { request, isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type { ChannelStatus } from '@/types/model'

// ===========================================================================
// 响应类型（导演控制台专用；与后端 schemas/director.py 一一对应）
// ===========================================================================
/** 一个品种的当前价 */
export interface DirectorSymbolPrice {
  symbol: string
  price: number
}

/** GET /api/director/prices —— 频道当前价（只读） */
export interface DirectorPrices {
  ok: boolean
  channel_id: number
  /** 引擎模式 B / C */
  mode?: string | null
  status: ChannelStatus
  /** 引擎是否在推进 tick（仅 running 为真） */
  running: boolean
  /** 各品种当前价（顺序固定，与品种表一致） */
  prices: DirectorSymbolPrice[]
  tick_count: number
  broadcast_count: number
  online_count: number
}

/** POST /api/director/price —— 改价结果 */
export interface DirectorPriceResult {
  ok: boolean
  channel_id: number
  symbol: string
  old_price: number
  new_price: number
  /** 收到 tick 广播的连接数 */
  delivered: number
}

/** 通用导演操作结果（插针 / 公告） */
export interface DirectorActionOut {
  ok: boolean
  action: string
  channel_id: number
  detail: Record<string, unknown>
  message: string
}

/** POST /api/director/event —— 事件触发结果 */
export interface DirectorEventResult {
  ok: boolean
  channel_id: number
  event_type: string
  /** 实际受影响的品种 */
  symbols: string[]
  /** 实际幅度（含符号）；None 表示按概率分布随机抽取 */
  magnitude?: number | null
  description: string
  delivered_events: number
  delivered_news: number
}

/** POST /api/director/liquidate —— 强平结果 */
export interface DirectorLiquidateResult {
  ok: boolean
  channel_id: number
  user_id: number
  closed_count: number
  total_pnl: number
  balance_after: number
  /** 爆仓后去向：buji / stay / rooftop */
  action_code?: string | null
  action_label?: string | null
  /** 本次新解锁的成就 code */
  unlocked: string[]
}

/** POST /api/director/balance —— 改资金结果 */
export interface DirectorBalanceResult {
  ok: boolean
  channel_id: number
  user_id: number
  /** 本次变动金额（正加负减） */
  amount: number
  balance_before: number
  balance_after: number
  message: string
}

/** POST /api/director/kick —— 踢人结果 */
export interface DirectorKickResult {
  ok: boolean
  channel_id: number
  user_id: number
  /** 被断开的 WebSocket 连接数 */
  disconnected: number
  closed_count: number
  balance_after?: number | null
  message: string
}

/** POST /api/director/{start|pause|resume|end} —— 频道状态切换结果 */
export interface DirectorChannelState {
  ok: boolean
  channel_id: number
  status: ChannelStatus
  can_trade: boolean
  engine_mode?: string | null
  online_count: number
  delivered: number
  message: string
}

/** 一条导演操作日志 */
export interface DirectorLogEntry {
  id: number
  action?: string | null
  /** 细节（含 user_id / username / content 等，随 action 不同） */
  detail?: Record<string, unknown> | null
  ip?: string | null
  created_at: string
}

/** GET /api/director/logs */
export interface DirectorLogs {
  channel_id: number
  logs: DirectorLogEntry[]
  total: number
}

// ===========================================================================
// 类型：事件与状态（供 UI 使用）
// ===========================================================================
/** 事件类型（与后端 DIRECTOR_EVENT_TYPES 一致） */
export type DirectorEventType = 'quiz' | 'monthly' | 'final' | 'adaptive' | 'black_swan'

/** 状态切换动作 */
export type DirectorStatusAction = 'start' | 'pause' | 'resume' | 'end'

// ===========================================================================
// 查询
// ===========================================================================
/**
 * 频道当前价（只读）。
 *
 * ⚠️ 返回的是**内存当前值**，会随 tick 变化 → 调用方应轮询，不要当一次性快照。
 * 这是「改价 / 插针」的基准价：不知道当前价就得盲填一个数。
 */
export function getDirectorPrices(channelId: number): Promise<DirectorPrices> {
  return request.get<DirectorPrices>(
    '/director/prices',
    { channel_id: channelId },
    { _silent: true },
  )
}

/**
 * 导演操作日志。
 *
 * ⚠️ `channel_id` 是 **query 参数**（与 /prices 一致），不是 body（见文件头说明 1）。
 */
export function getDirectorLogs(channelId: number, limit = 50): Promise<DirectorLogs> {
  return request.get<DirectorLogs>(
    '/director/logs',
    { channel_id: channelId, limit },
    { _silent: true },
  )
}

// ===========================================================================
// 价格
// ===========================================================================
/**
 * 手动改价。
 *
 * @param value 新价格（必须为正；后端 schema 校验 gt=0）
 */
export function setDirectorPrice(
  channelId: number,
  symbol: string,
  value: number,
): Promise<DirectorPriceResult> {
  return request.post<DirectorPriceResult>('/director/price', {
    channel_id: channelId,
    symbol,
    value,
  })
}

/**
 * 手动插针（突然的价格变化，设计文档 5.5）。
 *
 * @param symbol 品种代码；传 **null** 表示对全部品种插针
 * @param pct    幅度（相对值，正负即方向）：-0.08 = 瞬间砸低 8%；范围 ±100%
 * @param shiftPath 是否同步平移 Mode B 的目标路径。
 *                  默认 **true** —— 否则插针会在下一帧被均值回归抹掉，
 *                  表现为「插针没生效」，非常容易误判成后端 bug。
 */
export function pinDirectorPrice(
  channelId: number,
  symbol: string | null,
  pct: number,
  shiftPath = true,
): Promise<DirectorActionOut> {
  return request.post<DirectorActionOut>('/director/pin', {
    channel_id: channelId,
    symbol,
    pct,
    shift_path: shiftPath,
  })
}

// ===========================================================================
// 事件
// ===========================================================================
/**
 * 触发事件（小测 / 月考 / 期末 / 适应性考试 / 黑天鹅）。
 *
 * @param symbols   受影响品种；**不传**表示全部品种（不要传空数组，后端会 422）
 * @param magnitude 幅度，方向即正负（-0.05 = 跌 5%）；
 *                  **不传**则按概率分布随机抽取 —— 这是「导演不干预幅度」的用法
 */
export function triggerDirectorEvent(
  channelId: number,
  eventType: DirectorEventType,
  options?: { symbols?: string[]; magnitude?: number },
): Promise<DirectorEventResult> {
  const payload: Record<string, unknown> = {
    channel_id: channelId,
    event_type: eventType,
  }
  // ⚠️ symbols 只在**非空**时传：传空数组会被后端拒绝（schema 明确要求）
  if (options?.symbols && options.symbols.length > 0) {
    payload.symbols = options.symbols
  }
  if (options?.magnitude !== undefined) {
    payload.magnitude = options.magnitude
  }
  return request.post<DirectorEventResult>('/director/event', payload)
}

// ===========================================================================
// 敏感操作（需二次密码验证）
// ===========================================================================
/**
 * 强制平仓指定玩家（**敏感操作，需密码**）。
 *
 * :raises 密码错误 → 403 PERMISSION_DENIED（不是 401，见文件头说明 3）
 */
export function liquidatePlayer(
  channelId: number,
  userId: number,
  confirmPassword: string,
  reason = 'director_forced',
): Promise<DirectorLiquidateResult> {
  return request.post<DirectorLiquidateResult>('/director/liquidate', {
    channel_id: channelId,
    user_id: userId,
    confirm_password: confirmPassword,
    reason,
  })
}

/**
 * 修改玩家资金（**敏感操作，需密码**）。
 *
 * ⚠️⚠️ `amount` 是**变动金额**（正加负减），**不是设定值**（见文件头说明 2）。
 *      想「设成 50000」必须先读当前余额再算差 ——
 *      直接传 50000 会变成「加 50000」，而且不报错。
 */
export function adjustPlayerBalance(
  channelId: number,
  userId: number,
  amount: number,
  confirmPassword: string,
  reason = 'director_adjust',
): Promise<DirectorBalanceResult> {
  return request.post<DirectorBalanceResult>('/director/balance', {
    channel_id: channelId,
    user_id: userId,
    amount,
    confirm_password: confirmPassword,
    reason,
  })
}

// ===========================================================================
// 公告 / 状态 / 踢人
// ===========================================================================
/** 广播公告（无副作用，不需要密码） */
export function announceToChannel(channelId: number, content: string): Promise<DirectorActionOut> {
  return request.post<DirectorActionOut>('/director/announce', {
    channel_id: channelId,
    content,
  })
}

/**
 * 频道状态切换（start / pause / resume / end）。
 *
 * :raises 409 CONFLICT —— 非法流转（如 waiting 状态点暂停）。
 *         detail 里有 current / allowed_from，前端应翻成人话。
 */
export function switchChannelStatus(
  action: DirectorStatusAction,
  channelId: number,
): Promise<DirectorChannelState> {
  return request.post<DirectorChannelState>(`/director/${action}`, {
    channel_id: channelId,
  })
}

/**
 * 踢出玩家。
 *
 * @param closePositions 是否同时平掉该玩家在本频道的持仓。
 *                       默认 true —— 否则会留下无人管理的「幽灵仓位」，
 *                       而它还会继续参与保证金率计算（玩家会莫名被爆仓）。
 */
export function kickPlayer(
  channelId: number,
  userId: number,
  reason = 'director_kick',
  closePositions = true,
): Promise<DirectorKickResult> {
  return request.post<DirectorKickResult>('/director/kick', {
    channel_id: channelId,
    user_id: userId,
    reason,
    close_positions: closePositions,
  })
}

// ===========================================================================
// 剧本库（一键加载剧情，2026-10-15）
// =========================================================================
/**
 * 一个剧本步骤。
 *
 * ⚠️ 用宽松类型而不是四种动作的可辨识联合：
 *   动作白名单由**后端**（`services/director_script.SCRIPT_ACTIONS`）唯一确定，
 *   前端在 TS 里再写一份就会变成「同一个规则两套口径」——
 *   后端加了动作，前端仍拒绝提交（或反过来）。
 *   因此这里只描述“公共字段”，具体参数由编辑器交代清楚。
 */
export interface DirectorScriptStep {
  delay_s: number
  action: 'set_price' | 'trigger_event' | 'broadcast_news' | 'force_liquidate'
  // set_price
  symbol?: string
  value?: number | string
  // trigger_event
  event_type?: string
  symbols?: string[] | null
  magnitude?: number | null
  // broadcast_news
  content?: string
  // force_liquidate
  username?: string
}

/** 一个剧本 */
export interface DirectorScript {
  name: string
  description: string
  steps: DirectorScriptStep[]
  step_count: number
  total_delay_s: number
  created_at: number | null
  updated_at: number | null
}

export interface DirectorScriptList {
  ok: boolean
  channel_id: number
  scripts: DirectorScript[]
  count: number
}

export interface DirectorScriptSaveResult {
  ok: boolean
  channel_id: number
  script: DirectorScript
  message: string
}

export interface DirectorScriptRunResult {
  ok: boolean
  channel_id: number
  script_name: string
  status: string
  total_steps: number
  message: string
}

/** 一步的执行结果 */
export interface DirectorScriptStepResult {
  step: number
  action: string
  ok: boolean
  detail: unknown
}

/** 运行进度快照 */
export interface DirectorScriptRunState {
  channel_id: number
  script_name: string
  status: 'running' | 'finished' | 'aborted' | 'failed'
  total_steps: number
  done_steps: number
  current_step: number
  current_action: string | null
  started_at: number
  finished_at: number
  error: string | null
  results: DirectorScriptStepResult[]
}

export interface DirectorScriptStatus {
  ok: boolean
  channel_id: number
  running: boolean
  state: DirectorScriptRunState | null
}

export interface DirectorScriptDeleteResult {
  ok: boolean
  channel_id: number
  name: string
  deleted: boolean
  remaining: number
}

/** 剧本列表（不带执行状态） */
export function getDirectorScripts(channelId: number): Promise<DirectorScriptList> {
  // ⚠️ `request.get(url, params)` 的第二参是**查询参数**（不是 options）——
  //    写成 `{ params: {...} }` 会变成 `?params[...]`，后端收不到 channel_id。
  return request.get<DirectorScriptList>('/director/script/list', {
    channel_id: channelId,
  })
}

/** 保存剧本（同名覆盖） */
export function saveDirectorScript(
  channelId: number,
  name: string,
  description: string,
  steps: DirectorScriptStep[],
): Promise<DirectorScriptSaveResult> {
  return request.post<DirectorScriptSaveResult>('/director/script/save', {
    channel_id: channelId,
    name,
    description,
    steps,
  })
}

/**
 * 运行剧本（**立即返回**，不是跑完才返回）。
 *
 * ★ 进度要用 `getDirectorScriptStatus()` 轮询 ——
 *   剧本里有 delay_s（几十秒量级），同步等会把请求挂死。
 */
export function runDirectorScript(
  channelId: number,
  scriptName: string,
): Promise<DirectorScriptRunResult> {
  return request.post<DirectorScriptRunResult>('/director/script/run', {
    channel_id: channelId,
    script_name: scriptName,
  })
}

/** 运行进度 */
export function getDirectorScriptStatus(channelId: number): Promise<DirectorScriptStatus> {
  return request.get<DirectorScriptStatus>('/director/script/status', {
    channel_id: channelId,
  })
}

/**
 * 中止剧本。
 *
 * ★ 协作式中止：执行器在每步之间检查标记，最迟 0.5 秒生效；
 *   **已经执行过的步骤不会回滚**。
 */
export function abortDirectorScript(channelId: number): Promise<DirectorScriptStatus> {
  return request.post<DirectorScriptStatus>('/director/script/abort', {
    channel_id: channelId,
  })
}

/**
 * 删除剧本。
 *
 * ⚠️ `channel_id` 在**请求体**里（与其它导演接口同一约定）；
 *   名字在路径里。名字不存在时返回 `deleted: false` 而**不是**报错。
 */
export function deleteDirectorScript(
  channelId: number,
  name: string,
): Promise<DirectorScriptDeleteResult> {
  // ⚠️ `request.delete(url, params, options)` 的**第二参是查询参数**，
  //    要带请求体必须走第三参 `options.data`（与 api/admin.ts 的 deleteUser 同一写法）。
  //    若把 body 写在第二参，尖号会把它当成 query → 后端拿不到 channel_id。
  // ★ `_silent`：错误在面板内联显示，不额外弹全局 toast。
  return request.delete<DirectorScriptDeleteResult>(
    `/director/script/${encodeURIComponent(name)}`,
    undefined,
    { data: { channel_id: channelId }, _silent: true },
  )
}

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把导演类错误翻成人话。
 *
 * ★ 为什么值得单独写：
 *   导演控制台的每个按钮都可能因为「状态不对 / 权限不对 / 参数不对」失败，
 *   而导演在课堂上操作时**最需要知道「为什么不行」**（比如「频道还没开始」）。
 *   笼统的「操作失败」会让他反复点，浪费课堂时间。
 */
export function describeDirectorError(error: unknown): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>

  switch (apiError.code) {
    case ERROR_CODES.FORBIDDEN:
      /*
        ★★ 这里有一个容易踩的坑（实测发现）：
        后端的 `PermissionDeniedError` 统一用 **FORBIDDEN**，于是两种完全不同的
        情况返回的是**同一个 code**：
          · 敏感操作密码错误  → 403 FORBIDDEN，detail={action: "liquidate"}，
                              message="密码验证失败，操作已取消"
          · 不是该频道的导演  → 403 FORBIDDEN，detail={channel_id:.., role:..}，
                              message="你不是该频道的导演"
        **只靠 code 区分不开。** 幸好两者的 message 都是准确的，
        而「密码错误」又能通过 `detail.action` 认出来 ——
        因此：能识别成密码错误就给密码专属文案，否则用后端 message。

        为什么不干脆一律用 message：密码错误是这个面板里**最高频**的失败，
        给它一个固定、明确的文案（而不是一句可能被改写的后端文案）
        能让实现与测试都有确定的支点。
      */
      if (typeof detail.action === 'string') {
        return '密码验证失败，操作已取消'
      }
      return apiError.message || '没有权限操作该频道'

    case ERROR_CODES.CONFLICT: {
      // 非法状态流转：把 current / allowed_from 翻成人话
      const current = typeof detail.current === 'string' ? detail.current : null
      const allowed = Array.isArray(detail.allowed_from) ? detail.allowed_from : null
      if (current) {
        const allowedText = allowed && allowed.length > 0 ? `（当前只能：${allowed.join(' / ')}）` : ''
        return `当前状态是 ${current}，不能执行该操作${allowedText}`
      }
      return apiError.message || '当前状态不允许该操作'
    }

    case ERROR_CODES.VALIDATION_ERROR:
      return apiError.message || '参数不合法'

    case ERROR_CODES.SYMBOL_NOT_FOUND: {
      const symbol = typeof detail.symbol === 'string' ? detail.symbol : null
      return symbol ? `未知品种 ${symbol}` : '未知品种'
    }

    case ERROR_CODES.CHANNEL_NOT_FOUND:
      return '频道不存在（可能已被删除）'

    case ERROR_CODES.USER_NOT_FOUND:
      return '该玩家账号不存在'

    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'

    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

/**
 * 判断一个错误是否为「敏感操作的密码错误」。
 *
 * 供 stores/director.ts 决定「要不要把已验证状态清掉」：
 * 密码错了就不该继续认为处在「已验证」窗口内（否则会反复失败）。
 */
export function isPasswordFailure(error: unknown): boolean {
  if (!isApiError(error)) return false
  const apiError = error as ApiError
  if (apiError.code !== ERROR_CODES.FORBIDDEN) return false
  const detail = (apiError.detail ?? {}) as Record<string, unknown>
  return typeof detail.action === 'string'
}

// ===========================================================================
// 导出集合
// ===========================================================================
export const directorApi = {
  getDirectorPrices,
  getDirectorLogs,
  setDirectorPrice,
  pinDirectorPrice,
  triggerDirectorEvent,
  liquidatePlayer,
  adjustPlayerBalance,
  announceToChannel,
  switchChannelStatus,
  kickPlayer,
  // 剧本库（一键加载剧情）
  getDirectorScripts,
  saveDirectorScript,
  runDirectorScript,
  getDirectorScriptStatus,
  abortDirectorScript,
  deleteDirectorScript,
  describeDirectorError,
  isPasswordFailure,
}

export default directorApi

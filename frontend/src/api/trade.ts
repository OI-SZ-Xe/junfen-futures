/**
 * 文件路径: frontend/src/api/trade.ts
 * 用途: 交易接口封装 —— 下单、平仓、一键全平、订单/成交查询、交易规则。
 *
 * 对应后端：backend/app/api/trade.py
 *   POST /api/trade/order       → OrderResultOut（**201**，不是 200）
 *   POST /api/trade/close       → CloseResultOut
 *   POST /api/trade/close-all   → CloseAllResponse
 *   GET  /api/trade/orders      → Page<Order>
 *   GET  /api/trade/trades      → Page<Trade>
 *   GET  /api/trade/rules       → TradeRules（**新增**，见文件尾说明）
 *
 * ★ 三个必须记住的后端约束
 *
 *   1) **下单成功码是 201**（后端 `status_code=status.HTTP_201_CREATED`）。
 *      前端如果用 `if (res.status === 200)` 判断成功，会永远走到「失败」分支。
 *      本项目的 request 封装不看状态码（2xx 都算成功），所以这里没坑；
 *      但如果你绕过封装直接用 axios，务必注意。
 *
 *   2) **市价单绝不能传 price**。后端 schema 明确写：
 *      「市价单不应提供 price（不做滑点，成交价取当前行情）」——传了会 422。
 *      因此下面的 placeOrder 会**在 type=market 时主动删掉 price**，
 *      而不是指望每个调用点都记得。
 *
 *   3) **错误提示策略：下单失败不弹全局 toast**（`_silent: true`）。
 *      因为下单失败的原因很多（余额不足 / 杠杆超限 / 保证金不足 / 数量非法），
 *      下单面板需要把「差多少钱、上限多少倍」这类**具体数字**显示在面板里
 *      （后端 detail 里带了 required/available/allowed_max）。若走全局 toast，
 *      这些数字就丢了，玩家只看到一句「下单失败」。
 *      → describeTradeError() 负责把 detail 拼成一句有信息量的话。
 *
 * ★ 类型名提醒
 *   请求体用的是 `OrderCreateRequest`（types/api.ts 里「交易」区早已定义），
 *   **不是** OrderCreate。第一版我新建了一个 OrderCreate，
 *   与仓库既有命名不一致（容易让人以为是两套接口）。已统一用既有名字。
 */

import { request, isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type { Page, PageQuery, SymbolFilterQuery } from '@/types/api'
import type { TradeRules, OrderCreateRequest } from '@/types/api'
import type { Order, Trade } from '@/types/model'
import type { CloseAllResult, CloseResult, OrderResult } from '@/types/model'
import type { CloseRequest } from '@/types/api'

// ===========================================================================
// 下单
// ===========================================================================
/**
 * 下单（市价 / 限价）。
 *
 * `_silent: true` —— 见文件头说明 3。
 */
export function placeOrder(payload: OrderCreateRequest): Promise<OrderResult> {
  const body: OrderCreateRequest = { ...payload }

  // ★ 市价单必须删掉 price（见文件头说明 2）。
  //   用 `delete` 而不是 `price: undefined`：JSON.stringify 会丢弃 undefined，
  //   但显式 delete 更能表达「这个字段不该存在」的意图，也便于调试时看请求体。
  if ((body.type ?? 'market') === 'market') {
    delete body.price
  }

  return request.post<OrderResult>('/trade/order', body, { _silent: true })
}

// ===========================================================================
// 平仓
// ===========================================================================
/**
 * 平仓（全平 / 部分平）。
 *
 * @param positionId 持仓 ID
 * @param quantity   平仓数量；**不传表示全平**
 *
 * ⚠️ 注意后端参数名是 `position_id`（下划线），不是 positionId。
 *    这个转换只在这里做一次，避免每个调用点手写。
 */
export function closePosition(positionId: number, quantity?: number): Promise<CloseResult> {
  const body: CloseRequest = { position_id: positionId }
  if (quantity !== undefined && quantity !== null) {
    body.quantity = quantity
  }
  return request.post<CloseResult>('/trade/close', body, { _silent: true })
}

/** 一键全平（无持仓时后端返回空列表，不是错误）。
 *
 * :param options.channelId 钱包域：不传 = Mode A（**只平大厅仓位**）；
 *   传频道 ID → 只平该频道的仓。
 *
 * ★★ 为什么必须带域：后端改造后，“全平”只作用于一个钱包域。
 *   不传而人在频道里 → 点了“全部平仓”却只平了大厅的仓（而频道页显示的是频道仓），
 *   玩家会以为按钮坏了。
 */
export function closeAllPositions(options?: {
  channelId?: number | null
}): Promise<CloseAllResult> {
  // 后端此接口**不需要请求体**，域通过查询参数传递
  const params: Record<string, unknown> = {}
  if (typeof options?.channelId === 'number') params.channel_id = options.channelId

  return request.post<CloseAllResult>('/trade/close-all', undefined, {
    _silent: true,
    params,
  })
}

// ===========================================================================
// 查询
// ===========================================================================
/** 订单列表（按时间倒序，最新在前）。 */
export function getOrders(query?: SymbolFilterQuery & { status?: string }): Promise<Page<Order>> {
  return request.get<Page<Order>>('/trade/orders', query, { _silent: true })
}

/** 成交记录列表（按时间倒序）。 */
export function getTrades(query?: SymbolFilterQuery): Promise<Page<Trade>> {
  return request.get<Page<Trade>>('/trade/trades', query, { _silent: true })
}

// ===========================================================================
// 交易规则（下单面板的杠杆上限与费率真源）
// ===========================================================================
/**
 * 交易规则 + 当前账户的杠杆上限。
 *
 * 返回纯资金、杠杆档位、费率、爆仓线、最小手数、限价有效期。
 * 下单面板在「挂载时」「成功下单后」「平仓后」都应重新拉一次 ——
 * 因为这些动作都会改变纯资金，而**纯资金决定杠杆上限**。
 */
export function getRules(options?: {
  channelId?: number | null
}): Promise<TradeRules> {
  const params: Record<string, unknown> = {}
  if (typeof options?.channelId === 'number') params.channel_id = options.channelId

  return request.get<TradeRules>('/trade/rules', params, { _silent: true })
}

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把交易类错误翻成一句**带数字的**人话。
 *
 * ★ 为什么不用后端 message 直接显示
 *   后端的 message 是概括性的（如「保证金不足，无法开仓」），
 *   而 detail 里带了 `required` / `available` / `allowed_max` 等具体数字。
 *   下单面板最重要的是让玩家知道「差多少」「上限多少」，
 *   否则他只能反复试数字 —— 这在杠杆交易里体验极差。
 *
 * ★ 数值格式化
 *   金额保留 2 位小数；杠杆是整数。避免出现 1.6200000000000001 这种。
 */
export function describeTradeError(error: unknown): string {
  if (!isApiError(error)) {
    return '下单失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>

  /** 安全取数字（后端可能返回 null） */
  const num = (key: string): number | null => {
    const value = detail[key]
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }
  /** 金额显示：2 位小数 + 千分位 */
  const money = (value: number): string =>
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

  switch (apiError.code) {
    case ERROR_CODES.INSUFFICIENT_BALANCE: {
      const required = num('required')
      const available = num('available')
      if (required !== null && available !== null) {
        return `可用资金不足：需要 ${money(required)}，当前可用 ${money(available)}`
      }
      return '可用资金不足'
    }

    case ERROR_CODES.INSUFFICIENT_MARGIN: {
      const required = num('required')
      const available = num('available')
      if (required !== null && available !== null) {
        return `保证金不足：需要 ${money(required)}，当前可用 ${money(available)}`
      }
      return '保证金不足，无法开仓'
    }

    case ERROR_CODES.LEVERAGE_EXCEEDED: {
      const allowed = num('allowed_max')
      const leverage = num('leverage')
      if (allowed !== null) {
        const head = `杠杆超出当前上限：最高 ${allowed} 倍`
        return leverage !== null ? `${head}（你选了 ${leverage} 倍）` : head
      }
      return '杠杆倍数超出允许范围'
    }

    case ERROR_CODES.LIQUIDATION_IMMINENT: {
      // 「开仓即爆」：钱够，但开完就跌破强平线 —— 属于**确定的亏损**，必须拦住。
      //
      // ★★ A145 文案改制（后端也在同步改）：
      //   旧文案是「开仓后保证金率只有 0.43%（强平线 0.5%），该单会被立即强平」——
      //   那是**风控口径**。玩家真正想知道的是“这笔单要花掉我多少钱”，
      //   而低杠杆下“保证金率 0.43%”听起来像天书。
      //   新文案以「占用资金比例」为主线，把风控数字降为 detail。
      //
      // ★ 为什么优先透传后端文案：
      //   数字精度与措辞只有一处真源（防两边说法不一致 —— A124 同原则）。
      //   后端没给 message（旧后端）时才本地拼，且**也能拼对**：
      //   旧后端会带 used_ratio 吗？不会 —— 那就退回旧口径文案，而不是显示一串错数字。
      const ratio = num('margin_ratio_after')
      const threshold = num('maintenance_margin')
      const maxQty = num('max_quantity')
      const usedRatio = num('used_ratio')

      if (usedRatio !== null) {
        // 新口径：占用比例 + 建议手数
        const head = `该单会占用 ${(usedRatio * 100).toFixed(1)}% 的可用资金，风险极高`
        if (maxQty !== null && maxQty >= 1) {
          return `${head}。建议手数减至 ${maxQty} 以内`
        }
        return `${head}。请减少数量或降低杠杆`
      }

      // 旧口径（后端未升级）：保持旧文案，不编数字
      const head =
        ratio !== null && threshold !== null
          ? `开仓后保证金率只有 ${(ratio * 100).toFixed(2)}%（强平线 ${(threshold * 100).toFixed(2)}%），该单会被立即强平`
          : '这一单开仓后会被立即强平'
      if (maxQty !== null && maxQty >= 1) {
        return `${head}；按当前价约 ${maxQty} 手以内才安全`
      }
      return `${head}；请减少数量或降低杠杆`
    }

    case ERROR_CODES.INVALID_QUANTITY:
      return '数量不合法：最小 1 手，超过 1 手可带小数'

    case ERROR_CODES.INVALID_PRICE:
      return '委托价不合法'

    case ERROR_CODES.LIMIT_ORDER_EXPIRED:
      return '限价单已过期（有效期 3 分钟）'

    case ERROR_CODES.SYMBOL_NOT_FOUND:
      return '该品种不存在'

    case ERROR_CODES.POSITION_NOT_FOUND:
      return '持仓不存在或已平仓'

    case ERROR_CODES.POSITION_LIQUIDATED:
      return '该持仓已被强制平仓'

    case ERROR_CODES.USER_BANNED:
      return '账号已被封禁，无法交易'

    case ERROR_CODES.FORBIDDEN:
      // ⚠️【A122】这里以前写死「账号已冻结，请重新登录后再试」—— **已经不成立**：
      //   断线冻结（frozen）现在**不再阻止下单**，因此下单接口不会再因它返回 403；
      //   继续显示这句话会让玩家以为“我的账号被冻了”，然后白跑一趟重新登录。
      //   生产代码里改为**透传后端文案**（后端总是给出能对上场景的说明），
      //   只有后端没给文案时才用中性兜底。
      return apiError.message || '没有下单权限'

    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'

    case ERROR_CODES.VALIDATION_ERROR:
      return '填写内容不合法，请检查后重试'

    default:
      return apiError.message || '下单失败，请稍后重试'
  }
}

/** 交易接口集合 */
export const tradeApi = {
  placeOrder,
  closePosition,
  closeAllPositions,
  getOrders,
  getTrades,
  getRules,
  describeTradeError,
}

export default tradeApi

/** 供需要分页参数的调用方使用（避免从 types 再导一次） */
export type { PageQuery }

/**
 * 文件路径: frontend/src/utils/risk.ts
 * 用途: 风险相关计算 —— 保证金率等级、以及**账户强平价估算**。
 *
 * ★★ 本文件存在的前提：后端没有「每笔持仓的强平价」这个概念 ★★
 *
 *   后端的爆仓判定是**账户级**的（services/position.py）：
 *
 *     equity     = 可用余额 + Σ 占用保证金 + Σ 浮盈   （**净值**）
 *     total_margin = Σ 全部持仓占用保证金
 *     margin_ratio = (equity − total_margin) ÷ total_margin
 *     爆仓条件     = margin_ratio ≤ maintenance_margin（0.5%）
 *
 *   ⚠️ equity 里的「+ Σ 占用保证金」非常关键：开仓时保证金已从余额扣掉（冻结），
 *      所以 `balance` 是**可用资金**。漏加这一项就会把保证金减两次，
 *      导致保证金率变负、**一开仓就爆仓**（历史 P0）。
 *
 *   ⚠️ 注意第 3 行：**分子里减的是全部保证金**，不是单笔的。
 *      也就是说「一笔持仓自己的强平价」在后端根本不存在 ——
 *      整个账户是一起被强平的（先平亏损最大的，见 liquidation.sort_by_loss_desc）。
 *
 *   那么「强平价」要不要显示？我的处理是：
 *     · 账户里**只有一笔**未平仓持仓时 → 强平价是唯一确定的，算出来显示；
 *     · 有**多笔**持仓时 → 单一强平价没有定义（各品种价格独立变动），
 *       此时**不编造数字**，只显示账户保证金率，并说明原因。
 *
 *   为什么宁可显示「—」也不给个近似值：交易界面里一个看起来精确、
 *   实则错误的强平价，比没有强平价危险得多 —— 玩家会照着它做决策。
 *
 *   公式推导（单笔持仓）：
 *     爆仓边界：equity = margin × (1 + mm)
 *     而 equity = balance + margin + pnl，margin 与价格无关（开仓时就定死了）
 *     ⇒ balance + pnl = margin × mm
 *       · 做多：pnl = (P − entry) × qty
 *         ⇒ P = entry + (margin × mm − balance) ÷ qty
 *       · 做空：pnl = (entry − P) × qty
 *         ⇒ P = entry − (margin × mm − balance) ÷ qty
 *
 *   公式与后端 `unrealized_pnl` / `margin_ratio` 逐项对应，
 *   若后端改了 margin_ratio 的定义，这里必须同步改（否则显示的是错的）。
 */

import type { Position } from '@/types/model'

/** 风险等级（用于保证金率进度条与着色） */
export type RiskLevel = 'safe' | 'caution' | 'danger' | 'critical'

export interface MarginRatioInfo {
  /** 保证金率（小数，如 0.5 = 50%）；无持仓时为 null */
  ratio: number | null
  /** 距离爆仓线还剩多少（小数）；无持仓时为 null。负值表示已跌破 */
  headroom: number | null
  /** 风险等级 */
  level: RiskLevel
  /** 展示文案 */
  label: string
}

/**
 * 保证金率 → 风险等级。
 *
 * 分档依据（均为**显示用**的经验阈值，不参与任何交易校验 ——
 * 真正的判定只由后端做）：
 *   ≤ 0.5%（爆仓线）      critical 即将/已经爆仓
 *   ≤ 10%                danger   危险
 *   ≤ 50%                caution  注意
 *   其余                  safe     安全
 *
 * @param ratio 保证金率（小数）
 * @param maintenanceMargin 爆仓线（默认 0.005 = 0.5%）
 *   ⚠️ A145 起应传**该笔持仓自己的门槛**（按杠杆分档并锁定），不要传全局值。
 */
export function assessMarginRatio(
  ratio: number | null | undefined,
  maintenanceMargin = 0.005,
): MarginRatioInfo {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) {
    return {
      ratio: null,
      headroom: null,
      level: 'safe',
      // 无持仓：后端返回的 margin_ratio 是 null（它把 Infinity 转成了 null）
      label: '无持仓',
    }
  }

  const headroom = ratio - maintenanceMargin

  let level: RiskLevel = 'safe'
  let label = '安全'

  if (ratio <= maintenanceMargin) {
    level = 'critical'
    label = '已达爆仓线'
  } else if (ratio <= 0.1) {
    level = 'danger'
    label = '危险'
  } else if (ratio <= 0.5) {
    level = 'caution'
    label = '注意'
  }

  return { ratio, headroom, level, label }
}

/** 风险等级 → Tailwind 文本色（涨红跌绿的语义色不复用：风险是独立语义） */
export function riskTextClass(level: RiskLevel): string {
  switch (level) {
    case 'critical':
      return 'text-danger'
    case 'danger':
      return 'text-up'
    case 'caution':
      return 'text-warning'
    default:
      return 'text-down'
  }
}

/** 风险等级 → 进度条/DOM 用的 CSS 变量色 */
export function riskColor(level: RiskLevel): string {
  // ⚠️ 变量名必须带 `color-` 前缀。项目定义的令牌是：
  //     --color-up / --color-down / --color-warning / --color-danger
  //    写成 var(--up) 之类**不会报错** —— 浏览器直接忽略该声明，
  //    元素就变成透明/继承色（历史 bug：买入卖出按钮背景就是因此消失的）。
  //    本文件曾有 4 处写错，已全部修正。
  switch (level) {
    case 'critical':
      return 'var(--color-danger)'
    case 'danger':
      return 'var(--color-up)'
    case 'caution':
      return 'var(--color-warning)'
    default:
      return 'var(--color-down)'
  }
}

/**
 * 估算**账户强平价**（仅当账户里恰好只有一笔未平仓持仓时有意义）。
 *
 * :param positions 全部未平仓持仓
 * :param balance   账户**可用余额**（注意：不是权益；已扣除保证金）
 * :param maintenanceMargin 爆仓线（来自 /api/trade/rules，默认 0.005）
 * :return 强平价；**多笔持仓 / 无持仓 / 参数不全时返回 null**
 *
 * ⚠️ 为什么多笔持仓返回 null 而不是「取最危险的那笔」：
 *    后端是账户整体强平，且各品种价格独立变动，
 *    多笔持仓下「哪笔先拖垮账户」取决于**所有**品种的价格组合，
 *    不存在一个单一的「强平价」。给个数字只会误导。
 */
export function estimateAccountLiquidationPrice(
  positions: Position[],
  balance: number | null | undefined,
  maintenanceMargin = 0.005,
): number | null {
  // 只处理「恰好一笔未平仓持仓」的情形（见上方说明）
  const open = positions.filter((item) => item.status === 'open')
  if (open.length !== 1) {
    return null
  }
  if (balance === null || balance === undefined || !Number.isFinite(balance)) {
    return null
  }

  const position = open[0]
  const qty = position.quantity
  const entry = position.entry_price
  const margin = position.margin

  // 防御：数量为 0 会除零；负数没有意义
  if (!Number.isFinite(qty) || qty <= 0) {
    return null
  }
  if (!Number.isFinite(entry) || !Number.isFinite(margin)) {
    return null
  }

  // 爆仓边界：balance + pnl = margin × mm（推导见文件头）
  const thresholdPnl = margin * maintenanceMargin - balance

  if (position.side === 'long') {
    // P = entry + (margin×mm − balance) ÷ qty
    const price = entry + thresholdPnl / qty
    return price > 0 ? price : null
  }

  // 做空：P = entry − (margin×mm − balance) ÷ qty
  const price = entry - thresholdPnl / qty
  return price > 0 ? price : null
}

/**
 * 强平价相对当前价还有多少空间（百分比）。
 *
 * 用途：在持仓行里显示「跌 3.2% 就爆仓」，比单看一个价格更有直觉。
 *
 * @return 小数（如 -0.032 表示价格需反向变动 3.2%）；无法计算时为 null
 */
export function liquidationDistance(
  liquidationPrice: number | null,
  currentPrice: number | null | undefined,
): number | null {
  if (liquidationPrice === null || currentPrice === null || currentPrice === undefined) {
    return null
  }
  if (!Number.isFinite(liquidationPrice) || !Number.isFinite(currentPrice) || currentPrice === 0) {
    return null
  }
  return (liquidationPrice - currentPrice) / currentPrice
}

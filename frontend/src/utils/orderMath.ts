/**
 * 文件路径: frontend/src/utils/orderMath.ts
 * 用途: 下单相关的**纯计算**（手机端下单面板用）—— 最大手数估算。
 *
 * ★★ 为什么单独一个文件，而不是塞进 MobileOrderPanel.vue
 *   这段公式是「前端预估算」而不是业务真源（真源永远在后端 services/trade）：
 *     notional = price × qty
 *     margin   = notional ÷ 有效杠杆          ← 杠杆**只**作用在保证金上
 *     fee      = notional × 费率
 *     required = margin + fee
 *   要求 `required ≤ 可用资金 × (1 − 缓冲)`，反解：
 *     qty ≤ 可用资金 × (1 − 缓冲) ÷ (price × (1/有效杠杆 + 费率))
 *   它是纯函数、没有 DOM 与 store 依赖，放进 utils 才能被直接验算。
 *
 * ⚠️ **已知的重复**：PC 端 `components/OrderPanel/OrderPanel.vue` 内有一份
 *    同名实现（`computeMaxQuantity` + `FUNDS_BUFFER`）。
 *    本轮（手机端 P0）**刻意不去抽取**它 —— 抽取意味着改动 PC 面板，
 *    而本轮约束是「不动 PC 端任何逻辑」。
 *    两边公式必须一致：**改一处就要改另一处**（两边注释里都指向对方）。
 *    将来若做 PC 重构，应把这个文件提升为唯一实现。
 */

/**
 * 资金安全缓冲（5%）。
 *
 * ★ 为什么必须留缓冲：行情每 500 毫秒变一次。若按**精确边界**算最大手数，
 *   从点「最大」到真正提交之间价格朝不利方向动一点点，后端就会以
 *   `INSUFFICIENT_MARGIN` 拒绝 —— 表现为「点了最大反而下不了单」，
 *   而且玩家完全看不出是价格动了。
 *   留 5% 后，按钮语义从「精确最大」变成「**接近最大且下得出去**」。
 *   ⚠️ 覆盖不了导演「插针」（±100%），那种情况只能靠提交时的估算复核。
 */
export const FUNDS_BUFFER = 0.05

/** 估算所需参数 */
export interface MaxQuantityInput {
  /** 当前价（或限价单的委托价） */
  price: number
  /** 可用资金（余额） */
  availableFunds: number
  /** 用户选择的杠杆（0 = 不加杠杆） */
  leverage: number
  /** 费率（来自交易规则） */
  feeRate: number
  /** 0 倍杠杆实际按多少倍计算（来自交易规则，本系统为 1） */
  zeroLeverageEffective: number
  /** 最小手数（取不到规则时，调用方给 1） */
  minQuantity: number
}

/**
 * 估算「按当前可用资金、在当前杠杆下最多能开多少手」（已扣 5% 缓冲）。
 *
 * :return 手数（向下取到 0.1 手，保守）；连最小手数都开不出时返回 null
 *
 * ★ 向下取到 0.1 手而不是保留 4 位小数：
 *   结果是给**按钮**用的，玩家看到「1234.5678 手」会怀疑系统；
 *   而 0.1 手对总仓位几乎无影响（少 0.008%）。宁少不多，避免贴着边界。
 */
export function computeMaxQuantity(input: MaxQuantityInput): number | null {
  const { price, availableFunds, leverage, feeRate, zeroLeverageEffective, minQuantity } = input

  if (!Number.isFinite(price) || price <= 0) return null
  if (!Number.isFinite(availableFunds) || availableFunds <= 0) return null

  const effective = leverage === 0 ? Math.max(1, zeroLeverageEffective) : leverage
  if (!Number.isFinite(effective) || effective <= 0) return null

  // 每手成本 = price × (1/有效杠杆 + 费率)
  const perUnitCost = price * (1 / effective + feeRate)
  if (!Number.isFinite(perUnitCost) || perUnitCost <= 0) return null

  const budget = availableFunds * (1 - FUNDS_BUFFER)
  const raw = budget / perUnitCost
  if (!Number.isFinite(raw) || raw <= 0) return null

  // 向下取到 0.1 手（见函数说明）
  const candidate = Math.floor(raw * 10) / 10
  if (candidate < minQuantity) return null
  return candidate
}

/**
 * 预估一手所需的资金（保证金 + 手续费）。
 *
 * ★ 与 `positionStore.estimateCost` 的区别：那个是 store 的方法（读实时费率等），
 *   本函数是纯函数（费率由调用方传入），因此可被直接验算。
 *   手机面板用它做「最小手数都开不出」的提示文案。
 */
export function estimateRequired(input: {
  price: number
  quantity: number
  leverage: number
  feeRate: number
  zeroLeverageEffective: number
}): { margin: number; fee: number; required: number } | null {
  const { price, quantity, leverage, feeRate, zeroLeverageEffective } = input
  if (!Number.isFinite(price) || price <= 0) return null
  if (!Number.isFinite(quantity) || quantity <= 0) return null

  const effective = leverage === 0 ? Math.max(1, zeroLeverageEffective) : leverage
  if (!Number.isFinite(effective) || effective <= 0) return null

  const notional = price * quantity
  const margin = notional / effective
  const fee = notional * feeRate
  return { margin, fee, required: margin + fee }
}

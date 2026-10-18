/**
 * 文件路径: frontend/src/types/strategy.ts
 * 用途: AI 量化策略的前端类型定义（与 backend/app/schemas/strategy.py 一一对应）。
 *
 * ★★ 为什么参数元信息必须**从后端下发**，不能在前端写死
 *   参数的 min / max / default 是**校验规则**。若前端也写一份，
 *   后端改了范围而前端没改，会出现两种坏情况：
 *     · 前端允许、后端拒绝 → 玩家填了一个"看起来合法"的值却被 400，
 *       而且不知道错在哪（提示里只有"参数不合法"）；
 *     · 前端禁止、后端允许 → 玩家根本填不到新范围，功能等于没上。
 *   两者都不报错，只会让人反复怀疑自己。
 *   所以 `StrategyParamMeta` 的所有数字都来自 `/api/strategy/market`。
 *
 * ★ 金额一律 number（后端已把 Decimal 序列化为 JSON 数字，见 schemas/common.Money）。
 */

/** 策略状态（与 models/base.StrategyStatus 逐字一致） */
export type StrategyStatus =
  | 'idle'
  | 'running'
  | 'paused'
  | 'stopped'
  | 'liquidated'
  | 'insufficient_funds'

/** 日志分类（与 models/base.StrategyLogKind 逐字一致） */
export type StrategyLogKind = 'signal' | 'order' | 'error' | 'system'

/** 一个参数的元信息（后端下发，前端据它渲染滑条） */
export interface StrategyParamMeta {
  key: string
  label: string
  unit: string
  min: number
  max: number
  default: number
  step: number
  /** 'int' → 整数滑条；'float' → 允许小数 */
  kind: 'int' | 'float'
}

/** 策略市场的一张卡片 */
export interface StrategyMarketItem {
  code: string
  name: string
  tier: 'T1' | 'T2' | 'T3'
  unlock_cost: number
  /** 单次算力（点/分钟） */
  cost_per_call: number
  tagline: string
  /** AI 自述（文案由后端下发，前端只负责排版） */
  self_statement: string
  params_meta: StrategyParamMeta[]
  unlocked: boolean
  /**
   * 当前用户已有的活跃策略 ID（没有则为 null）。
   * ⚠️ 这是**全局值**：三张卡片上的取值相同（每人最多 1 个活跃策略）。
   *    不要用它判断“这张卡是不是我的活跃策略” —— 会三张都命中。
   */
  active_strategy_id: number | null
  /**
   * 当前用户活跃策略的**策略代码**（如 dual_ma；没有则为 null）。
   *
   * ★ 这才是“活跃策略属于哪张卡”的唯一判据（A298）。
   *   旧后端没有这个字段时它是 undefined，前端会回退到“三张都置灰”的旧行为
   *   （安全但不可用）—— 因此后端必须与本前端一起部署。
   */
  active_strategy_code: string | null
}

/** GET /api/strategy/market */
export interface StrategyMarketResponse {
  strategies: StrategyMarketItem[]
}

/** 策略实例详情 */
export interface StrategyOut {
  id: number
  strategy_code: string
  name: string
  tier: string
  status: StrategyStatus
  params: Record<string, number>
  margin_pool: number
  cumulative_ai_cost: number
  /** 累计交易盈亏（**净额**：已扣手续费） */
  cumulative_pnl: number
  occupied_margin: number
  position_snapshot: Record<string, unknown> | null
  last_signal_at: string | null
  last_run_at: string | null
  created_at: string | null
  updated_at: string | null
  cost_per_call: number
  can_start: boolean
}

/**
 * 池子余额的构成。
 *
 * ★ 面板要用它做**合计校验**：入金 − AI 消耗 + 交易盈亏 − 占用保证金 = 池子余额。
 *   这五项全部来自后端，前端只做一次加減法 —— 不要自己从别处拼数字，
 *   否则「校验」永远是恒等式（自己算自己，必然相等 = 没有校验）。
 */
export interface StrategyIncomeSummary {
  deposited_total: number
  ai_cost: number
  trading_pnl: number
  occupied_margin: number
  pool_balance: number
}

/** 一条运行日志 */
export interface StrategyLogOut {
  id: number
  kind: StrategyLogKind
  message: string
  detail: Record<string, unknown> | null
  created_at: string | null
}

/** GET /api/strategy/{id} */
export interface StrategyDetailResponse {
  strategy: StrategyOut
  income: StrategyIncomeSummary
  logs: StrategyLogOut[]
}

/** 状态变更类操作的统一响应 */
export interface StrategyActionResponse {
  strategy: StrategyOut
  message: string
}

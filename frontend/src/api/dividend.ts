/**
 * 文件路径: frontend/src/api/dividend.ts
 * 用途: 分红接口封装 —— 分红规则 / 我的分红明细 / 下次分红倒计时。
 *
 * 对应后端：backend/app/api/dividend.py
 *   GET /api/dividend/status → DividendStatus
 *
 * ★★ 四个必须知道的契约点
 *
 *   1) ⚠️⚠️ **分红不在结算单里**（这是最容易做错的一点）
 *      需求原文写的是「累计分红（从结算单推导）」—— 但**分红根本不进结算单**：
 *      `services/dividend.py` 直接改 `user.balance`，只写一条
 *      `AuditLog(action="dividend")`。
 *      按「从结算单推导」实现的界面会**永远显示 0**，而且不报任何错
 *      （属于 docs/09 的 S5 那一类静默失效）。
 *      正确的数据源就是本文件调的 `/api/dividend/status`。
 *
 *   2) **「被扣」不是罚款，是规则的一部分**
 *      设计文档的规则是「盈利者收分红、亏损者出资金」：
 *      全体未平仓持仓出现净亏损时，亏损者的钱被拿去发分红。
 *      因此 `deducted_total > 0` 是**正常现象**，界面必须解释清楚，
 *      否则玩家会以为系统乱扣钱（余额变了但账单上没有对应项目）。
 *
 *   3) **倒计时是估算值，永远是 `estimated: true`**
 *      调度器启用了 coalesce 与 misfire_grace_time（服务器卡顿后的多次执行会合并），
 *      且「本期无人持有则不发钱」—— 因此真实发放时刻可能晚于推算值。
 *      界面文案要用「约」，不要写成精确承诺。
 *
 *   4) **`initialized: false` 时倒计时是 `null`**
 *      表示调度器还没跑过第一轮（刚启动 / 未启用调度器）。
 *      界面应显示「未知」而不是把 null 当成 0（显示「即将分红」但永远不发，
 *      玩家会以为系统坏了）。
 */

import { request } from '@/utils/request'

// ===========================================================================
// 响应类型（与后端 schemas/dividend.py 一一对应）
// ===========================================================================
/** 一条分红规则 */
export interface DividendRule {
  symbol: string
  /** 品种中文名（来自后端 engine.symbols，不在前端硬编码） */
  name: string
  /** 每期分红比例（0.05 = 5%） */
  rate: number
  /** 分红间隔（秒） */
  interval_s: number
  /** 调度分组：class / pe */
  scope: string
}

/** 我的一条分红记录 */
export interface DividendRecord {
  /** 本期收到（0 表示没收到） */
  received: number
  /** 本期被扣除（0 表示未参与出资） */
  deducted: number
  /** 本期派息品种 */
  symbols: string[]
  scope: string
  created_at: string
}

/** 我的分红汇总 */
export interface DividendMine {
  received_total: number
  deducted_total: number
  /** 净额 = 收到 − 被扣 */
  net_total: number
  record_count: number
  /** 最近一次分红时间；从未参与为 null */
  last_at?: string | null
  /** 最近若干条记录（倒序，最多 20 条） */
  recent: DividendRecord[]
}

/** 调度状态与倒计时 */
export interface DividendSchedule {
  /** 调度器是否已经跑过第一轮 */
  initialized: boolean
  class_interval_s: number
  pe_interval_s: number
  /** 距下次班级分红还有多少秒；未初始化为 null */
  class_next_in_seconds?: number | null
  /** 距下次体育分红还有多少秒；未初始化为 null */
  pe_next_in_seconds?: number | null
  /** 恒为 true，理由见文件头说明 3 */
  estimated: boolean
}

/** 挂机惩罚规则（离线期间收益打折）
 *
 * ★ 界面**只展示** `description`，不自己拼「60 秒」「0.1」这两个数字：
 *   文案由后端按配置生成（单一真源）。若前端自己拼，改后端配置而前端不同步时，
 *   **界面会撒谎**（docs/09 S8：「同一个量两套口径」）。
 */
export interface OfflinePenalty {
  /** 离线判定阈值（秒）：断线超过这么多秒算离线 */
  threshold_s: number
  /** 离线时的收益倍数（0.1 = 十分之一；1.0 = 已关闭） */
  multiplier: number
  /** 是否生效（multiplier < 1） */
  enabled: boolean
  /** 人类可读的规则描述（后端生成，直接展示） */
  description: string
}

/** GET /api/dividend/status */
export interface DividendStatus {
  rules: DividendRule[]
  mine: DividendMine
  schedule: DividendSchedule
  /** 所有派发分红的品种代码（前端据此筛选持仓） */
  dividend_symbols: string[]
  /** 挂机惩罚规则（离线时收益打折）—— 与后端 schemas/dividend.py 一一对应 */
  offline_penalty: OfflinePenalty
}

// ===========================================================================
// 接口
// ===========================================================================
/**
 * 分红状态（需登录）。
 *
 * ⚠️ 需要登录 —— 与公开的 `/api/market/klines` 不同，它读的是你的账户数据。
 * 失败时用 `_silent` 静默：分红面板是辅助信息，
 * 网络抖动时不该弹一个全局错误把玩家从主流程里打断。
 */
export function fetchDividendStatus(): Promise<DividendStatus> {
  return request.get<DividendStatus>('/dividend/status', undefined, { _silent: true })
}

/** 分红接口集合 */
export const dividendApi = {
  fetchDividendStatus,
}

export default dividendApi

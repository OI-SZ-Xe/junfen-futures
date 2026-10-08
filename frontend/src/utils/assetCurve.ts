/**
 * 文件路径: frontend/src/utils/assetCurve.ts
 * 用途: 资金曲线的**纯推导逻辑**（不发请求、不碰 DOM，可单独推理与验证）。
 *
 * ★★ 本文件存在的最重要原因：后端**没有资金曲线接口** ★★
 *
 *   全仓核对（backend/app/models 全部表名）：
 *     achievements / user_achievements / audit_logs / channels / channel_members /
 *     director_applications / director_logs / channel_events / loans / news /
 *     orders / positions / rooftop_records / settlements / ticks / trades / users
 *   其中**没有任何一张「余额历史 / 资金流水 / 净值曲线」表**。
 *   也就是说：**当前余额是唯一真相，它过去怎么变的没有被记录下来。**
 *
 *   能重建「资金随时间变化」的素材只有结算单（settlements），
 *   它精确记录了**每一笔平仓的已实现盈亏与手续费**。
 *   因此本文件的曲线口径是：
 *
 *       曲线值(t) = 初始资金 + Σ{ 该时刻之前的 (pnl − fee) }
 *
 *   即「**初始资金 + 累计已实现净盈亏**」。
 *
 * ★★ 这条曲线的已知偏差（必须让使用者知道，不是 bug）★★
 *
 *   它**不包含**结算单之外的一切资金变动：
 *     · 贷款入账 / 还款（loans 表只有当前那笔，历史借还无法重建）
 *     · 分红到账（DividendTask 直接改 users.balance，**不落任何流水表**）
 *     · 导演手动调账（director 的 /balance 接口）
 *     · 初始资金的非标准值（账号重置后仍是 100000，不影响该项）
 *
 *   后果：**曲线末端几乎必然不等于账户真实余额**（除非玩家从未借款、没拿过分红）。
 *   因此：
 *     1) 组件在「曲线末端 vs 真实余额」差距明显时会**显示一条说明**，
 *        把差额如实写出来（见 AssetCurve.vue）；
 *     2) 底部「当前资金」一栏一律用**真实余额**（来自 user store），
 *        不用曲线的末端值 —— 真实数字永远比推导值更该被信任。
 *
 *   为什么不干脆不画这条曲线：累计净盈亏曲线本身是**完全准确**的
 *   （它只依赖结算单，而结算单是精确的流水），它回答的是
 *   「我交易赚了多少」——这恰好是这个游戏唯一可复盘的部分。
 *   只要把它的口径讲清楚，它比一条编造出来的「余额曲线」有价值得多。
 */

import type { Settlement } from '@/types/model'

/** 曲线上的一个点 */
export interface AssetCurvePoint {
  /** 时刻（epoch 毫秒）—— 注意结算单的 settled_at 是 ISO 字符串，需转毫秒 */
  t: number
  /** 该时刻的推导资金 = 初始资金 + 累计净盈亏 */
  v: number
}

/** 时间范围选项 */
export type AssetRange = '1d' | '1w' | 'all'

/** 时间范围 → 毫秒 */
export const ASSET_RANGE_MS: Record<AssetRange, number | null> = {
  // 1 天
  '1d': 24 * 60 * 60 * 1000,
  // 1 周
  '1w': 7 * 24 * 60 * 60 * 1000,
  // 全部（null = 不裁剪）
  all: null,
}

/** 一次推导的完整结果（含偏差信息，供组件如实展示） */
export interface AssetCurveResult {
  /** 曲线点（按时间升序） */
  points: AssetCurvePoint[]
  /** 初始资金（曲线起点） */
  initialBalance: number
  /** 曲线末端推导值（= 初始资金 + 全部累计净盈亏） */
  derivedBalance: number
  /** 窗口内的累计净盈亏 */
  windowNetPnl: number
  /** 窗口内合计手续费 */
  windowFee: number
  /** 窗口内的结算笔数 */
  windowCount: number
  /** 是否有结算记录 */
  hasData: boolean
  /**
   * 被截断的标记：结算单分页拉取达到上限，更早的记录没取到。
   * 为 true 时曲线**左端是残缺的**（起点不是真正的初始资金），组件必须提示。
   */
  truncated: boolean
}

/**
 * 把 ISO 时间字符串转成毫秒时间戳。
 *
 * 为什么要单独一个函数：后端的 `settled_at` 是**无时区的 ISO 字符串**
 * （`DateTime` 列 + `datetime.now(timezone.utc).replace(tzinfo=None)` 写入）。
 * `new Date('2026-10-08T07:00:00')` 会被 JS 按**本地时区**解释，
 * 而数据库里存的是 UTC —— 于是「今天」的判定在非 UTC 时区会偏几小时。
 *
 * 处理方式：若字符串不带时区后缀，**显式补上 Z** 按 UTC 解析，
 * 再交给浏览器转成本地时间显示。这样：
 *   · 排序与时间窗裁剪用同一基准，不会出现「刚平的仓不在 1 天窗口里」
 *   · 显示时仍按玩家本地时区（formatTime 会用本地时区渲染）
 */
export function parseServerTime(value: string | null | undefined): number {
  if (!value) return 0
  // 已带时区信息（Z 或 ±HH:MM）就直接解析
  const hasTimezone = /(Z|[+-]\d{2}:?\d{2})$/.test(value)
  const normalized = hasTimezone ? value : `${value}Z`
  const ms = Date.parse(normalized)
  return Number.isFinite(ms) ? ms : 0
}

/** 取一笔结算单的净盈亏（后端给了 net_pnl 就用它，否则用 pnl − fee 兜底） */
export function netPnlOf(settlement: Settlement): number {
  if (typeof settlement.net_pnl === 'number' && Number.isFinite(settlement.net_pnl)) {
    return settlement.net_pnl
  }
  const pnl = settlement.pnl ?? 0
  const fee = settlement.fee ?? 0
  return pnl - fee
}

/**
 * 由结算单推导资金曲线。
 *
 * :param settlements 结算单（**顺序无所谓**，内部会按时间升序排）
 * :param initialBalance 初始资金（后端 settings.INITIAL_BALANCE = 100000）
 * :param range 时间范围（只影响**画出来的区间**，不影响累计值的计算基准）
 * :param truncated 分页是否被截断（原样回传，供组件提示）
 *
 * ★ 为什么时间范围不改变累计基准：
 *   曲线值 = 初始资金 + 截至该时刻的全部已实现净盈亏。
 *   「1 天」只是**放大看最后一天**，不是「把账户当成刚开业」——
 *   若窗口起点重置为初始资金，玩家会看到「1 天前我刚好有 10 万」这种假象。
 *   因此累计从**最早一条记录**开始算，窗口只裁剪显示区间。
 */
export function buildAssetCurve(
  settlements: Settlement[],
  initialBalance: number,
  range: AssetRange = 'all',
  truncated = false,
): AssetCurveResult {
  // ---- 1) 规范化 + 按时间升序 ----
  const normalized = settlements
    .map((item) => ({ settlement: item, t: parseServerTime(item.settled_at) }))
    // 时间为 0 说明解析失败，宁可丢掉也不要让它排到 1970 年去污染曲线
    .filter((entry) => entry.t > 0)
    .sort((a, b) => a.t - b.t)

  const empty: AssetCurveResult = {
    points: [],
    initialBalance,
    derivedBalance: initialBalance,
    windowNetPnl: 0,
    windowFee: 0,
    windowCount: 0,
    hasData: false,
    truncated,
  }
  if (normalized.length === 0) return empty

  // ---- 2) 全量累计（不受时间窗影响，见 docstring 的「为什么」）----
  let cumulative = initialBalance
  const allPoints: AssetCurvePoint[] = [
    // 起点：第一条结算**之前**，资金就是初始资金。
    // 没有这个点的话，曲线会从第一笔结算后的值开始，看不出「从哪出发」。
    { t: normalized[0].t, v: initialBalance },
  ]

  for (const entry of normalized) {
    cumulative += netPnlOf(entry.settlement)
    allPoints.push({ t: entry.t, v: round2(cumulative) })
  }

  const derivedBalance = round2(cumulative)

  // ---- 3) 按时间窗裁剪（只裁显示区间）----
  const span = ASSET_RANGE_MS[range]
  let visible = allPoints
  let windowNetPnl = 0
  let windowFee = 0
  let windowCount = 0

  if (span !== null && allPoints.length > 0) {
    const now = Date.now()
    const from = now - span

    // ★ 关键：窗口内第一个点的值不能直接用，否则线会从窗口左边缘的
    //   「当前累计值」开始，看起来像那一瞬间暴富/暴跌。
    //   正确做法是插入一个「窗口起点」的锚点，其值 = 窗口前最后一个累计值。
    let anchor: AssetCurvePoint | null = null
    let lastBefore: AssetCurvePoint | null = null
    const inside: AssetCurvePoint[] = []

    for (const point of allPoints) {
      if (point.t < from) {
        lastBefore = point
      } else {
        inside.push(point)
      }
    }

    if (lastBefore) {
      // 锚点放在窗口左边缘，值取窗口前的最后一个累计值 —— 曲线因此是**水平接续**的
      anchor = { t: from, v: lastBefore.v }
    }

    visible = anchor ? [anchor, ...inside] : inside

    // 窗口内的统计（只统计真正落在窗口里的结算）
    for (const entry of normalized) {
      if (entry.t < from) continue
      windowNetPnl += netPnlOf(entry.settlement)
      windowFee += entry.settlement.fee ?? 0
      windowCount += 1
    }
    windowNetPnl = round2(windowNetPnl)
    windowFee = round2(windowFee)
  } else {
    for (const entry of normalized) {
      windowNetPnl += netPnlOf(entry.settlement)
      windowFee += entry.settlement.fee ?? 0
      windowCount += 1
    }
    windowNetPnl = round2(windowNetPnl)
    windowFee = round2(windowFee)
  }

  // ---- 4) 末端补一个「现在」的点 ----
  // 让曲线延伸到当前时刻，否则最后一段线会停在最后一笔结算处，
  // 看起来像「之后就没数据了」（其实是真的一段平静期）。
  const now = Date.now()
  if (visible.length > 0) {
    const last = visible[visible.length - 1]
    if (now > last.t) {
      visible = [...visible, { t: now, v: last.v }]
    }
  }

  return {
    points: visible,
    initialBalance,
    derivedBalance,
    windowNetPnl,
    windowFee,
    windowCount,
    hasData: true,
    truncated,
  }
}

/** 保留 2 位小数（金额显示精度；避免浮点尾巴在坐标轴上出现 99999.99999999） */
function round2(value: number): number {
  return Math.round(value * 100) / 100
}

/** 收益率 = (当前 − 初始) ÷ 初始 */
export function profitRate(current: number | null, initial: number): number | null {
  if (current === null || !Number.isFinite(current) || initial === 0) return null
  return (current - initial) / initial
}

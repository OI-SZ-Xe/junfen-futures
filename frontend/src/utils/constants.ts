/**
 * 文件路径: frontend/src/utils/constants.ts
 * 用途: 前端常量 —— 品种兜底表与运行时加载、图表色板、业务阈值与文案映射。
 *
 * 【品种数据的两级来源（P27 之后的最终方案）】
 * ------------------------------------------------------------------
 *   本步后端补上了 `GET /api/symbols`（8 科目 + 3 班级，含 code/name/type/
 *   initial/sigma）。因此品种数据现在是：
 *     1) **运行时真源**：后端接口 —— 由 stores/symbol.ts 持有并做成响应式
 *     2) **本地兜底**：FALLBACK_SYMBOLS（本文件）—— 仅在「接口挂了 + 本地没缓存」时用
 *   这样既消除了以前那种「前后端两份真源、改一边忘一边」的隐患，
 *   又保留了离线/后端未启动时页面仍能渲染品种名的能力。
 *
 *   加载顺序（loadSymbols）：接口 → localStorage 缓存 → 本地兜底。
 *   ★ 失败**不抛异常**：品种表是展示性数据，拿不到就退化用兜底，
 *     绝不能因为它失败而把整个应用卡在启动阶段。
 *
 *   对齐来源：backend/app/services/engine/symbols.py（价格的唯一真源）
 *             backend/app/api/symbols.py（接口）
 */

import type { EventType, SymbolInfo } from '@/types/model'
import { STORAGE_KEYS, getRaw, setRaw } from '@/utils/storage'
import type { ApiSymbol, MaintenanceMarginTier } from '@/types/api'
import { fetchSymbols } from '@/api/symbol'

// ===========================================================================
// 品种：本地兜底表
// ===========================================================================
/**
 * 班级平均总分（**旧后端兜底表**，不参与任何运算）。
 *
 * ★ 分数系统改造后：正常的当前总分来自 `/api/symbols` 的 `current_total`
 *   （会随考试变化）。本表只在**后端没下发**时用（旧后端 / 接口降级），
 *   保证界面不会因为版本不匹配而空掉。
 *   ⚠️ 因此它**不是**真源，不要拿它做计算或判断。
 */
export const CLASS_TOTALS_FALLBACK: Record<string, number> = {
  CLS1: 600,
  CLS5: 545,
  CLS8: 430,
}

/**
 * 本地兜底品种表（8 科 + 3 班级），顺序与后端 SYMBOLS 一致。
 *
 * ⚠️ 仅在「/api/symbols 不可用 且 本地无缓存」时使用。
 *    新增/修改品种时**优先改后端**（那是真源）；本表只需保证数值不误导玩家即可，
 *    但建议顺手同步，否则后端长期不可用时展示会与真实价格不一致。
 */
export const FALLBACK_SYMBOLS: SymbolInfo[] = [
  // ---------------- 8 个科目 ----------------
  { code: 'CHN', name: '语文', initial: 8.0, type: 'subject', sigma: 0.0005, impliedAverage: 80 },
  { code: 'MAT', name: '数学', initial: 8.1, type: 'subject', sigma: 0.0005, impliedAverage: 81 },
  { code: 'ENG', name: '英语', initial: 8.5, type: 'subject', sigma: 0.0005, impliedAverage: 85 },
  { code: 'POL', name: '政治', initial: 4.1, type: 'subject', sigma: 0.0005, impliedAverage: 41 },
  { code: 'HIS', name: '历史', initial: 5.35, type: 'subject', sigma: 0.0005, impliedAverage: 53.5 },
  { code: 'PHY', name: '物理', initial: 5.5, type: 'subject', sigma: 0.0005, impliedAverage: 55 },
  { code: 'CHE', name: '化学', initial: 5.5, type: 'subject', sigma: 0.0005, impliedAverage: 55 },
  // 体育的 sigma 明显小于其它科目（4.90 的价格 + 0.0001 波动），后端如此
  { code: 'PE', name: '体育', initial: 4.9, type: 'subject', sigma: 0.0001, impliedAverage: 49 },

  // ---------------- 3 个班级 ----------------
  { code: 'CLS1', name: '素养班', initial: 50.0, type: 'class', sigma: 0.0002, impliedAverage: 600 },
  { code: 'CLS5', name: '平行班', initial: 25.0, type: 'class', sigma: 0.0005, impliedAverage: 545 },
  { code: 'CLS8', name: '差班', initial: 10.0, type: 'class', sigma: 0.001, impliedAverage: 430 },
]

/** 兜底表按 code 建索引（仅供 loadSymbols 内部合并展示字段使用） */
const FALLBACK_BY_CODE: Record<string, SymbolInfo> = FALLBACK_SYMBOLS.reduce<
  Record<string, SymbolInfo>
>((acc, item) => {
  acc[item.code] = item
  return acc
}, {})

// ===========================================================================
// 品种：运行时加载（接口 → 缓存 → 兜底）
// ===========================================================================
/** 品种数据的来源（供 UI 显示「当前用的是哪一份」与排查） */
export type SymbolSource = 'api' | 'cache' | 'fallback'

/** 加载结果 */
export interface SymbolLoadResult {
  items: SymbolInfo[]
  source: SymbolSource
  /** 接口失败时的原因（用于控制台告警；成功时为 undefined） */
  error?: string
}


/**
 * 把接口响应规范化成前端内部使用的 SymbolInfo[]。
 *
 * 两件事：
 *   1) **防御性校验**：接口返回畸形数据（字段缺失/类型不对）时返回空数组，
 *      由调用方回退到缓存/兜底 —— 绝不能让一个坏响应把页面搞崩。
 *   2) 把**当前分数**规范化成展示用的 impliedAverage：
 *        · 科目：current_average（后端下发的**当前**均分）
 *        · 班级：current_total（后端下发的**当前**平均总分）
 *        · 旧后端（无这两个字段）→ 回退到 initial × 10 / 本地登记值，
 *          保证与改造前的显示一致（不会因为后端没升级就变成空白）
 *
 *   ★★ 【分数系统改造】这里改掉了一个**真 bug**：
 *      改造前是 `impliedAverage = initial × 10`，注释还写着「后端改均分时自动跟随」
 *      —— 但 initial 是**常量**，永远不会变，所以考试后分数变了它也纹丝不动
 *      （界面上数学永远显示 81，正是用户本轮报的现象）。
 *      现在改为“**后端下发当前值**”，前端不再自己推。
 *      注释里那句“= 价格 × 10”也是错的（用的是 initial），已一并改掉。
 */
export function normalizeSymbolPayload(raw: unknown): SymbolInfo[] {
  // 兼容两种形状：{symbols: [...]} 与裸数组（便于将来后端简化响应）
  const list: unknown = Array.isArray(raw)
    ? raw
    : raw && typeof raw === 'object'
      ? (raw as { symbols?: unknown }).symbols
      : undefined

  if (!Array.isArray(list) || list.length === 0) {
    return []
  }

  const result: SymbolInfo[] = []
  for (const item of list) {
    if (!item || typeof item !== 'object') continue
    const { code, name, type, initial, sigma, current_average, current_total } =
      item as Partial<ApiSymbol>

    // 必需字段缺一不可；价格与 sigma 必须为正数（与后端不变量一致）
    if (typeof code !== 'string' || !code) continue
    if (typeof name !== 'string' || !name) continue
    if (type !== 'subject' && type !== 'class') continue
    if (typeof initial !== 'number' || !Number.isFinite(initial) || initial <= 0) continue
    if (typeof sigma !== 'number' || !Number.isFinite(sigma) || sigma <= 0) continue

    /** 只有正数才算有效分数（0/负数/非数字一律当作“后端没给”而回退） */
    const validNumber = (value: unknown): value is number =>
      typeof value === 'number' && Number.isFinite(value) && value > 0

    result.push({
      code,
      name,
      type,
      initial,
      sigma,
      // 当前分数：优先用后端下发的当前值，缺失时回退（见函数头注释）
      impliedAverage: validNumber(current_average)
        ? current_average
        : validNumber(current_total)
          ? current_total
          : type === 'subject'
            ? Math.round(initial * 10 * 10) / 10 // 旧后端兜底：开局均分（保留 1 位小数）
            : (CLASS_TOTALS_FALLBACK[code] ?? FALLBACK_BY_CODE[code]?.impliedAverage ?? null),
    })
  }

  return result
}

/** 读取本地缓存的品种表；缓存损坏或为空时返回 null */
export function readSymbolCache(): SymbolInfo[] | null {
  const raw = getRaw(STORAGE_KEYS.SYMBOLS)
  if (!raw) return null
  try {
    // 缓存里存的是已规范化的数据，但仍再跑一遍 normalize：
    // 旧版本可能存过不同形状；校验一次的成本极低，能避免一整类启动崩溃。
    const items = normalizeSymbolPayload(JSON.parse(raw))
    return items.length > 0 ? items : null
  } catch {
    // 缓存被手改坏了：当它不存在（下一次成功请求会覆盖）
    return null
  }
}

/** 写入本地缓存（失败静默：隐私模式下写不了，不影响功能） */
export function writeSymbolCache(items: SymbolInfo[]): void {
  try {
    setRaw(STORAGE_KEYS.SYMBOLS, JSON.stringify(items))
  } catch {
    // 忽略：缓存只是优化，不是功能依赖
  }
}

/**
 * 从后端拉取并规范化品种表。
 *
 * ★ 请求本身在 `api/symbol.ts`（静态引入 request）：
 *   一是分层约定（本项目 HTTP 调用都在 api/ 下），
 *   二是避开 Vite 的「动静混用」构建警告 —— 详见那个文件的头部说明。
 *   本函数只负责「拉取 + 规范化」这一步，回退策略在 loadSymbols()。
 */
export async function fetchSymbolsFromApi(): Promise<SymbolInfo[]> {
  const data = await fetchSymbols()
  return normalizeSymbolPayload(data)
}

/**
 * 加载品种表：**接口 → 缓存 → 本地兜底**，永不抛异常。
 *
 * 为什么要写成「永不抛」：
 *   品种表是展示性数据（把 MAT 显示成「数学」）。若它抛异常而调用方没接住，
 *   会连锁导致应用启动失败 —— 为了一个中文名把整个交易界面卡住，完全不值。
 *   因此这里兜到最后一层（本地常量）后依然返回成功结果。
 */
export async function loadSymbols(): Promise<SymbolLoadResult> {
  try {
    const items = await fetchSymbolsFromApi()
    if (items.length > 0) {
      // 顺序也要对：接口承诺「科目在前、班级在后」，
      // 与本地兜底表顺序一致，所以列表不会因为数据源切换而重排。
      writeSymbolCache(items)
      return { items, source: 'api' }
    }
    // 接口通了但内容不可用（规范化后为空）→ 视为失败
    throw new Error('接口返回的品种表为空或格式不合法')
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error)

    const cached = readSymbolCache()
    if (cached) {
      return { items: cached, source: 'cache', error: reason }
    }

    return { items: FALLBACK_SYMBOLS, source: 'fallback', error: reason }
  }
}

// ===========================================================================
// 分红（文字版 5.7 / 9.2）—— 前端展示用，数值真源在后端
// ===========================================================================
/**
 * 吃分红的品种（后端 services/dividend.DIVIDEND_RULES 的键集）。
 *
 * 注意后端规则：**八个科目不吃分红**，只有三个班级 + 体育（PE）吃。
 * 「体育属于科目却吃分红」是设计文档 9.2 单独规定的，不是笔误。
 */
export const DIVIDEND_SYMBOLS: readonly string[] = ['CLS1', 'CLS5', 'CLS8', 'PE']

/** 判断某品种是否派分红（用于在行情列表/持仓上打「吃息」标记） */
export function isDividendSymbol(code: string): boolean {
  return DIVIDEND_SYMBOLS.includes(code)
}

// ===========================================================================
// 事件（文字版 5.3）
// ===========================================================================
/** 事件类型 → 中文名（与后端 EVENT_LABELS 对应，前端展示用） */
export const EVENT_LABELS: Record<string, string> = {
  quiz: '小测',
  monthly: '月考',
  final: '期末',
  adaptive: '适应性考试',
  black_swan: '黑天鹅',
}

/** 事件类型 → 图标 emoji（UI 文档 2.6 的关键图标约定） */
export const EVENT_ICONS: Record<string, string> = {
  quiz: '📝',
  monthly: '📊',
  final: '🎓',
  adaptive: '🎯',
  black_swan: '🦢',
}

/** 事件类型清单（供导演控制台的下拉框） */
export const EVENT_TYPES: EventType[] = ['quiz', 'monthly', 'final', 'adaptive', 'black_swan']

/** 事件与新闻在屏幕上停留的时长（毫秒），用于高亮衰减 */
export const EVENT_HIGHLIGHT_MS = 4000

// ===========================================================================
// 交易业务阈值（前端只用于「提前提示」，真正的校验一律在后端）
// ===========================================================================
/** 手续费率（0.01%），仅用于下单前的预览估算 */
export const FEE_RATE = 0.0001

/** 杠杆档位（文字版 6.1：按纯资金分级，0~1000） */
export interface LeverageTier {
  /** 纯资金上限（含） */
  maxCapital: number
  /** 该档位允许的最大杠杆 */
  maxLeverage: number
  /** 文案 */
  label: string
}

export const LEVERAGE_TIERS: LeverageTier[] = [
  { maxCapital: 99_999, maxLeverage: 100, label: '0 ~ 99999' },
  { maxCapital: 499_999, maxLeverage: 500, label: '100000 ~ 499999' },
  { maxCapital: Number.POSITIVE_INFINITY, maxLeverage: 1000, label: '500000 及以上' },
]

/** 单笔允许的最大杠杆（滑动条上限兜底） */
export const MAX_LEVERAGE = 1000

/** 最小下单手数（1 手 = 1 币；大于 1 手允许小数） */
export const MIN_QUANTITY = 1

/**
 * 维持保证金率（爆仓线）分档的**前端回退表**。
 *
 * 【为什么前端还要写一份】
 *   真源是后端 `/api/trade/rules` 的 `maintenance_margins`，正常路径一律用它。
 *   但该字段是新增的：若前端先上线、后端还没部署，为它写 `?? 0.005` 会让门槛静默取错
 *   （玩家看到“还没到爆仓线”而实际已被击穿，或反之）。
 *   因此回退到本表（与后端默认配置逐项一致）比回退到单个数字安全得多。
 *
 * ★★ 方向：方案 A（低杠杆更宽松）—— 门槛越低 = 触发越晚 = 越宽松。
 *   ⚠️ 不要“因为低杠杆就该更严格”而把低档调大：那会把低杠杆变得**更严**。
 *
 * ⚠️ 改后端默认值时，这里要同步改（backend/app/core/config.py 的
 *    MAINTENANCE_MARGIN_LOW / _MID / MAINTENANCE_MARGIN）。
 */
export const MAINTENANCE_MARGIN_TIERS: readonly MaintenanceMarginTier[] = [
  { min_leverage: 1, max_leverage: 10, rate: 0.001 },
  { min_leverage: 11, max_leverage: 100, rate: 0.0025 },
  { min_leverage: 101, max_leverage: null, rate: 0.005 },
] as const

/**
 * 按杠杆取维持保证金率（爆仓线）；杠杆 0 视为 1 倍。
 *
 * ★ 必须与后端 services.position.maintenance_margin_for_leverage 同口径：
 *   · 0 → 1 倍（“不加杠杆”的风险特征等同 1 倍）
 *   · 边界含端点：10 倍 → 0.10%，11 倍 → 0.25%
 *
 * :param tiers 后端下发的分档表；不传（或为空）则用常量回退表
 */
export function maintenanceMarginFor(
  leverage: number,
  tiers?: readonly MaintenanceMarginTier[] | null,
): number {
  const table = tiers && tiers.length > 0 ? tiers : MAINTENANCE_MARGIN_TIERS
  // 0 → 1（与后端 effective_leverage 一致）；负数/NaN 一概按 1 倍（保守）
  const eff = Number.isFinite(leverage) && leverage > 0 ? leverage : 1
  for (const tier of table) {
    if (eff >= tier.min_leverage && (tier.max_leverage === null || eff <= tier.max_leverage)) {
      return tier.rate
    }
  }
  // 表里没匹配到（配置异常）：用最后一档，绝不返回 0（那会让一切都被判为爆仓）
  const last = table[table.length - 1]
  return last ? last.rate : MAINTENANCE_MARGIN
}

/** 爆仓线：保证金率 ≤ 0.5%（**高杠杆档 / 改制前旧口径**） */
export const MAINTENANCE_MARGIN = 0.005

/** 限价单有效期（3 分钟），用于倒计时展示 */
export const LIMIT_ORDER_TTL_MS = 3 * 60 * 1000

/** 贷款规则（前端展示与校验提示用；真源在后端 settings） */
export const LOAN_RULES = {
  maxAmount: 200_000,
  interestRate: 0.05,
  interestIntervalS: 30,
  dueThreshold: 100_000,
  dueSeconds: 3600,
} as const

// ===========================================================================
// 图表色板 ★
// ===========================================================================
/**
 * 图表配色（ECharts / Lightweight Charts 专用）。
 *
 * ★ 为什么必须硬编码 hex，而不是用 CSS 变量：
 *   ECharts 与 Lightweight Charts 把颜色写进 canvas，**无法解析** `var(--color-up)`。
 *   传进去会得到画不出颜色的图（或被静默忽略变成黑色）。
 *   因此这里保留一份真实色值。
 *
 * ⚠️ 与 tailwind.config.js 的 `term` 命名空间一一对应（那边是 DOM 侧的真源，
 *    这里是图表侧的真源）。改色时**两处一起改**。
 */
export const CHART_COLORS = {
  dark: {
    background: '#0D1117',
    panel: '#161B22',
    grid: '#30363D',
    text: '#E6EDF3',
    textDim: '#8B949E',
    up: '#F85149',
    down: '#3FB950',
    accent: '#58A6FF',
    warning: '#D29922',
    danger: '#DA3633',
    upBg: 'rgba(248,81,73,0.15)',
    downBg: 'rgba(63,185,80,0.15)',
  },
  light: {
    background: '#FFFFFF',
    panel: '#F6F8FA',
    grid: '#D0D7DE',
    text: '#1F2328',
    textDim: '#656D76',
    up: '#CF222E',
    down: '#1A7F37',
    accent: '#0969DA',
    warning: '#9A6700',
    danger: '#CF222E',
    upBg: 'rgba(207,34,46,0.12)',
    downBg: 'rgba(26,127,55,0.12)',
  },
} as const

/** 当前主题的图表色板（由图表组件传入实际主题，避免它们各自判断） */
export function chartColors(theme: 'dark' | 'light') {
  return CHART_COLORS[theme]
}

// ===========================================================================
// K 线周期（UI 文档 6.2 / 后端 services/market.py）
// ===========================================================================
/**
 * 后端 KLINE_PERIODS 的键（= 合法的基础/聚合周期）。
 *
 * ⚠️ 必须与 `backend/app/services/market.py` 的 `KLINE_PERIODS` 逐一对应。
 *   后端有测试（test_api_market.test_period_literal_matches_service）
 *   钉住「接口的 Literal 与服务的常量一致」，但那份断言管不到前端，
 *   所以改后端周期时这里也要同步。
 */
export const BACKEND_KLINE_PERIODS = ['1m', '5m', '15m', '30m', '1h', '4h', '1d'] as const

export type BackendKLinePeriod = (typeof BACKEND_KLINE_PERIODS)[number]

/** 后端基础（唯一落库）周期 */
export const KLINE_BASE_PERIOD: BackendKLinePeriod = '1m'

/**
 * 前端展示用的周期档位。
 *
 * 与后端周期的差异：前端多一个「分时」档。
 *
 * ★ 「分时」的渲染方式已改为**蜡烛图**（2026-10-09）：
 *   以前分时是「1 分钟数据画收盘价折线 + 面积渐变」，对标 A 股软件的分时图；
 *   但本项目所有其它周期都是蜡烛图，两者视觉上完全不一致 ——
 *   玩家切周期时会以为“图变了/看错了”，而且折线图上**看不到开高低收**。
 *   现在统一：`chartType` 全部为 `candlestick`。
 *   `apiPeriod` 仍然是 '1m'（分时本来就是「用 1 分钟桶画的最近走势」），
 *   与 1 分档的差异只在于**后续要做的“以最新价为起点”的取值区间**，
 *   渲染方式不再有区别。
 *
 *   ⚠️ KLineChart 里仍保留 `line` 分支的代码（当前无人使用）：
 *      切回折线只需把下面这一行的 chartType 改回 'line'，不需改图表组件。
 */
export type KLinePeriodKey = 'timeline' | '1m' | '5m' | '15m' | '1d'

export interface KLinePeriodSpec {
  /** 前端档位键（UI 选中态用它） */
  key: KLinePeriodKey
  /** 按钮文案 */
  label: string
  /** 请求后端 /api/market/klines 时传的 period */
  apiPeriod: BackendKLinePeriod
  /** 该周期的毫秒数（用于算时间桶；分时也是 1 分钟桶） */
  ms: number
  /** 渲染方式：line = 收盘价折线；candlestick = 蜡烛图（当前全部用这个） */
  chartType: 'line' | 'candlestick'
}

/**
 * 周期档位表。顺序即按钮显示顺序（分时在最左，符合国内软件习惯）。
 *
 * ★ `ms` 必须等于 `apiPeriod` 的秒数 × 1000。
 *   它同时用于两件事：① 算实时 tick 落在哪个桶；② 切换周期时给出加载提示。
 *   写错会导致「实时最后一根 K 线落到错误的桶里」（表现：最后一根不停地左右跳）。
 *   tests 里没有前端单测，因此这里有注释提醒 + 后端那份周期断言作为参照。
 */
export const PERIODS: readonly KLinePeriodSpec[] = [
  { key: 'timeline', label: '分时', apiPeriod: '1m', ms: 60 * 1000, chartType: 'candlestick' },
  { key: '1m', label: '1分', apiPeriod: '1m', ms: 60 * 1000, chartType: 'candlestick' },
  { key: '5m', label: '5分', apiPeriod: '5m', ms: 5 * 60 * 1000, chartType: 'candlestick' },
  { key: '15m', label: '15分', apiPeriod: '15m', ms: 15 * 60 * 1000, chartType: 'candlestick' },
  { key: '1d', label: '1日', apiPeriod: '1d', ms: 24 * 60 * 60 * 1000, chartType: 'candlestick' },
] as const

/** key → 周期描述 的查表 */
export const PERIOD_MAP: Record<KLinePeriodKey, KLinePeriodSpec> = PERIODS.reduce(
  (acc, spec) => {
    acc[spec.key] = spec
    return acc
  },
  {} as Record<KLinePeriodKey, KLinePeriodSpec>,
)

/** 默认周期：分时（打开图表先看到最熟悉的形态） */
export const DEFAULT_KLINE_PERIOD: KLinePeriodKey = 'timeline'

/** 取周期描述；未知 key 回退到默认周期（不返回 undefined，避免各处判空） */
export function periodSpec(key: KLinePeriodKey | string): KLinePeriodSpec {
  return PERIOD_MAP[key as KLinePeriodKey] ?? PERIOD_MAP[DEFAULT_KLINE_PERIOD]
}

/**
 * 取周期的毫秒数。
 *
 * ★ 它为什么重要：时间桶对齐是「实时更新最后一根 K 线」正确性的基础。
 *   Lightweight Charts 的 `series.update(bar)` 规则是：
 *     · bar.time == 最后一根 → 替换它
 *     · bar.time >  最后一根 → 追加
 *     · bar.time <  最后一根 → **不会报错，但也不生效**（静默失效）
 *   所以桶算错时表现是「最后一根不更新或乱跳」，很容易被当成后端问题。
 */
export function periodMs(key: KLinePeriodKey | string): number {
  return periodSpec(key).ms
}

/**
 * 把毫秒时间戳对齐到指定周期的时间桶起点（毫秒）。
 *
 * 与后端 `market.bucket_start` **同一算法**（整数除法，UTC 对齐）：
 *   前端需要对实时 tick 分桶，后端需要对落库 tick 分桶；
 *   两边公式必须一致，否则实时那根会与历史那根错位。
 */
export function bucketStartMs(tsMs: number, key: KLinePeriodKey | string): number {
  const size = periodMs(key)
  return Math.floor(tsMs / size) * size
}

/**
 * K 线最多请求多少根。
 *
 * 后端上限是 1500（KLINE_MAX_BARS，约 25 小时的 1m 数据），
 * 前端默认取 300：足够铺满屏幕，又不会让首屏 JSON 太大。
 */
export const KLINE_FETCH_LIMIT = 300

// ===========================================================================
// 免责声明（项目硬性要求：片头片尾都要有）
// ===========================================================================
export const DISCLAIMER_TEXT =
  '本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。'

// ===========================================================================
// 界面尺寸（与 tailwind.config.js 的 width/height 令牌对应）
// ===========================================================================
export const LAYOUT = {
  headerHeight: 56,
  footerHeight: 32,
  marketListWidth: 240,
  orderPanelWidth: 320,
} as const

// ===========================================================================
// 频道导航（跨组件共用的查询参数，必须一处定义）
// =========================================================================
/**
 * 「加入其它频道」入口的查询参数键。
 *
 * ★★ 为什么需要它（不加会锁死一个真实能力）
 *   `channel_members` 的主键是 **(channel_id, user_id)**，也就是
 *   **一个玩家可以同时属于多个频道**（后端 `/api/channel/mine` 返回的也是列表）。
 *   而目前**唯一**能进到第二个频道的入口就是「输入邀请码」页。
 *
 *   所以不能把加入页改成「只要在频道里就无条件跳回当前频道」——
 *   那样玩家**永远无法再输入另一个频道的邀请码**（功能被锁死）。
 *   于是用一个**显式标志**区分两种意图：
 *     · 没带标志（侧边栏可能残留的旧链接、手输 URL）→ 已在频道内则跳回当前频道
 *     · 带 `?switch=1`（侧边栏的「加入其它频道」）→ 正常显示输入框，允许加入新频道
 *
 * 键名与取值集中在此处：侧边栏负责拼、加入页负责读，
 * 两边字面量写错一个字符就会静默失效（且不会报错）。
 */
export const CHANNEL_SWITCH_QUERY = 'switch'
export const CHANNEL_SWITCH_QUERY_ON = '1'

// ===========================================================================
// 频道初始资金（创建频道表单与校验共用）
// ===========================================================================
/**
 * 频道默认初始资金。
 *
 * ★ 与后端 `settings.INITIAL_BALANCE` / `models/base.INITIAL_BALANCE` 同一个数。
 *   前端**不传** initial_fund 时后端也会用 100000，因此这里只是表单的预填值与提示文案，
 *   不是一个“必须在两处保持一致否则会错”的配置。
 */
export const CHANNEL_INITIAL_FUND_DEFAULT = 100000

/**
 * 频道初始资金上限。
 *
 * ★★ 为什么要有上限（用户确认的规则：`> 0` 且 `<= 1,000,000`）：
 *   导演能定“大家带多少钱进场”，若没有上限，一个手滑多打两个 0
 *   就会让整局频道的风险尺度完全消失（每个人都成了百万富翁）。
 *   这是**前端即时拦截**；后端 schema 的 `gt=0` 是另一道。
 *   ⚠️ 上限只在前端拦（后端本轮未加上限校验）—— 因此它不是安全边界，
 *      而是“防止导演自己打错字”的护栏。这一点写在表单提示文案里。
 */
export const CHANNEL_INITIAL_FUND_MAX = 1000000

// ===========================================================================
// 钱包域（频道资金独立）
// ===========================================================================
/**
 * 「全局钱包」（Mode A / 交易大厅）在余额表里的键。
 *
 * ★★ 为什么余额要按「域」分开存（本项目自「频道资金独立」改造起）：
 *   Mode A 与频道是**两套完全并行的钱包**（后端 `users.balance` /
 *   `channel_accounts.balance`）。前端若只有一个 `balance`，
 *   就会出现：进频道下完单回大厅，发现大厅余额被改了；
 *   或者在频道页看到大厅的钱。
 *
 * ⚠️ 用字符串 'global' 而不是数字 0 作键：
 *   数字 0 与“频道 ID”同名同型，将来真出现 id=0 的频道（或某处误传 0）
 *   会静默算错到同一个格子里；而 `'global'` 与 `'5'` 永不可能相等。
 *   这也让 `Record<string, number>` 的键在调试时一眼可读。
 */
export const BALANCE_SCOPE_GLOBAL = 'global'

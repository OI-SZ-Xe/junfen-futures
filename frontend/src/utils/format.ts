/**
 * 文件路径: frontend/src/utils/format.ts
 * 用途: 数字 / 金额 / 时间 的格式化工具。
 *
 * 为什么单独一个模块
 * ------------------------------------------------------------------
 *   UI 文档 1.1 说「数字是主角」，2.2 又要求「所有数字用等宽字体」。
 *   这两条意味着数字的显示格式必须**全局一致**：
 *     · 金额统一 2 位小数（价格 2 位）；数量可以带 4 位小数（1 手 = 1 币，可买 2.5 手）
 *     · 涨跌必须有正负号，且颜色由调用方用 text-up / text-down 上色
 *   一旦各组件自己写 toFixed(2)，就会出现「这里是 8.10、那里是 8.1」的不一致。
 *
 * ★ 精度纪律（与后端约定）★
 *   后端把 Decimal 序列化成 JSON **float**（schemas/common.Money）。
 *   因此前端拿到的就是 number，可以放心用于「显示」。
 *   但**不要**用前端做「必须分毫不差」的累加判断（如自己算保证金再和余额比大小），
 *   那类判断一律以后端返回为准 —— 否则浮点误差会让前端误报「资金不足」。
 */

import dayjs from 'dayjs'

// ★ 余额格式偏好的读取入口（见 formatBalance）。
//   依赖方向：format → prefs → storage（单向，无环）。
//   prefs 用模块级 ref，不依赖 pinia 生命周期，因此这里在**任何时机**调都安全。
import { currentBalanceFormat } from '@/utils/prefs'
import duration from 'dayjs/plugin/duration'
import relativeTime from 'dayjs/plugin/relativeTime'

// 按需装插件：dayjs 默认只有最小核心，duration/relativeTime 必须显式启用
dayjs.extend(duration)
dayjs.extend(relativeTime)

export { dayjs }

// ===========================================================================
// 数值
// ===========================================================================
/**
 * 金额格式化（默认 2 位小数，带千分位）。
 *
 * @example formatMoney(100000)      → "100,000.00"
 * @example formatMoney(-1234.5678)  → "-1,234.57"
 * @example formatMoney(null)        → "—"
 */
export function formatMoney(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    // 统一用「—」而不是 0：0 与「没有数据」在交易界面里含义完全不同
    return '—'
  }
  return value.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

/**
 * 价格格式化。
 *
 * 后端的价格都是「均分 ÷ 10」量级（4~50），因此 2 位小数足够；
 * 这里与 formatMoney 分开命名是为了将来价格若要 4 位小数时能独立调整。
 */
export function formatPrice(value: number | null | undefined): string {
  return formatMoney(value, 2)
}

/**
 * 带正负号的数值（涨跌显示用）。
 *
 * 正数一定带 "+"，负数带 "-"，零不带符号。
 * 与 formatSignedPct 一样，颜色**不由本函数决定**，由调用方用 text-up / text-down。
 */
export function formatSigned(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—'
  }
  const text = formatMoney(Math.abs(value), digits)
  if (value > 0) return `+${text}`
  if (value < 0) return `-${text}`
  return text
}

/**
 * 百分比格式化（**输入是小数比率**，本函数内部 ×100）。
 *
 * @example formatPercent(0.0123)        → "1.23%"
 * @example formatPercent(0.005)         → "0.50%"    ← 保证金率/爆仓线就是这个量级
 * @example formatSignedPercent(0.0123)  → "+1.23%"
 * @example formatSignedPercent(-0.005)  → "-0.50%"
 *
 * ★★ 调用方**绝对不要**再乘一次 100 ★★（这不是风格问题，是数值错误）
 *
 *   历史 P0（本轮修复）：`formatPercent(marginRatio * 100)` 把保证金率
 *   显示成了 **×10000** —— 现场数据「权益 82,226.23 / 保证金 781.78」时：
 *     正确   (82226.23 − 781.78) ÷ 781.78 = 104.178 → formatPercent 后 "10,417.76%"
 *     实际   104.178 × 100（调用方） × 100（本函数） = 1,041,776.32%
 *   同一根因当时共 11 处（保证金率、收益率、胜率、利率、分红率、爆仓线、成就进度）。
 *
 *   ⚠️ 这类错误**不会报错、不会崩**，只是数字大 100 倍（docs/09 那类静默失效）。
 *      因此新增构建期守卫 `scripts/check-format-percent.mjs`（`npm run check:pct`）
 *      —— 它扫描源码，一旦再出现 `formatPercent(... * 100)` 就让构建失败。
 *
 *   判定口径（为什么是「比率」而不是「百分数」）：
 *     · 后端所有比率字段（margin_ratio / roe / win_rate / fee_rate /
 *       maintenance_margin / interest_rate / dividend.rate）都是**小数比率**
 *       （0.005 = 0.5%），见 schemas/common.Ratio；
 *     · 同族的 `formatSignedPercent` 的调用方（K 线涨跌幅、行情列表）
 *       传的就是比率，两者必须同一口径；
 *     · `formatMarginRatio()` 传的也是比率。
 *   三者一致 → 「输入比率」是本模块唯一正确的约定。
 */
export function formatPercent(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—'
  }
  return `${formatMoney(value * 100, digits)}%`
}

/**
 * 带正负号的百分比（**输入同样是小数比率**，内部 ×100）。
 *
 * @example formatSignedPercent(0.0123)  → "+1.23%"
 *
 * ⚠️ 与 formatPercent 同一约定：调用方不要再 ×100
 *    （K 线涨跌幅 / 行情列表 / 信号弹窗传的都是比率，已核对）。
 */
export function formatSignedPercent(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—'
  }
  return formatSigned(value * 100, digits) + '%'
}

/**
 * 大数简写（余额/成交额在窄栏里显示）。
 *
 * @example formatCompact(12345)    → "1.23万"
 * @example formatCompact(1234567)  → "123.46万"
 * @example formatCompact(1.2e8)    → "1.20亿"
 *
 * 采用中文习惯的「万 / 亿」而不是 K/M：本项目是校园场景，全中文界面、
 * 金额量级（十万）恰好是「万」的舒适区。
 */
export function formatCompact(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—'
  }
  const abs = Math.abs(value)
  const sign = value < 0 ? '-' : ''

  if (abs >= 1e8) {
    return `${sign}${(abs / 1e8).toFixed(digits)}亿`
  }
  if (abs >= 1e4) {
    return `${sign}${(abs / 1e4).toFixed(digits)}万`
  }
  return `${sign}${abs.toFixed(digits)}`
}

/**
 * ★ 【新】按**用户偏好**格式化「余额类」金额（彩排 P2 #1）。
 *
 * 背景：同一个量在界面上有两个写法，玩家会以为哪个是错的 ——
 *   顶栏 `10.00万`（formatCompact） vs 账户摘要 `99,962.04`（formatMoney）。
 * 现在两处都走本函数，**全站余额只有一个写法**（跟偏好）。
 *
 * | 偏好 | 输出 | 用在哪里 |
 * |:--|:--|:--|
 * | `'number'`（默认）| `100,000.00` | 窄栏 / 对账 / 截图 |
 * | `'wan'` | `10.00万` | 窄栏（不想折行） |
 *
 * ★★ 为什么**不**直接把偏好读进 `formatMoney()`（而是单开一个函数）
 *   用户的原话是「全局格式化函数 `formatMoney()` 加参数，读偏好」。
 *   但 `formatMoney` 目前被 **40+ 处**调用，其中一大半是**要逐位对账**的金额：
 *     强平亏损 `98,873.06`、贷款本金、手续费、当前可用资金…
 *   如果让它们也跟着偏好变成 `9.89万`，那“这个数与账户实际减少额是同一个数”
 *   这条对账约定（A140）会直接失效 —— 玩家没法拿着两位有效数字去对账。
 *   所以：**只有余额类**走 formatBalance；精确金额继续用 formatMoney。
 *   （若你确实想让“万”也生效到所有金额，改这一处即可，但请先看上面这条代价。）
 */
export function formatBalance(value: number | null | undefined, digits = 2): string {
  if (currentBalanceFormat() === 'wan') {
    return formatCompact(value, digits)
  }
  return formatMoney(value, digits)
}

/**
 * ★ 分数格式化（科目均分 / 班级平均总分）—— 分数系统改造新增。
 *
 * 为什么要单独一个函数（而不是直接用模板插值）：
 *   分数现在会随考试变化（81 → 78.57 → 78.0…），后端保留 4 位小数。
 *   直接插值会显示成 78.5700，而玩家预期的是「78.6」这个量级。
 *
 * 规则：
 *   · 1 位小数（与旧的 initial × 10 展示口径一致，53.5 这类分数能正确显示）
 *   · 整数则**不显示小数**（81 而不是 81.0）—— 界面更干净，
 *     也与“开局时各科都是整数分”的观感一致
 *   · 无效值显示「—」（与全项目其它格式化函数的约定一致）
 *
 * @example formatAverage(81)      → "81"
 * @example formatAverage(78.57)   → "78.6"
 * @example formatAverage(606)     → "606"
 * @example formatAverage(null)    → "—"
 */
export function formatAverage(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—'
  }
  const rounded = Math.round(value * 10) / 10
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)
}

/**
 * 数量格式化（手数）。
 *
 * 规则来自文字版 6.4：「1 手 = 1 币，最小 1 手，大于 1 手允许小数」。
 * 因此整数手不显示小数位（显示 "2" 而不是 "2.0000"），
 * 小数手最多显示 4 位（与后端 Numeric(18,4) 的精度一致）。
 */
export function formatQuantity(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—'
  }
  if (Number.isInteger(value)) {
    return String(value)
  }
  // 去掉尾部多余的 0：2.5000 → 2.5
  return value.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')
}

/**
 * 杠杆格式化：0 倍按「1 倍」显示。
 *
 * 依据后端规则（services/trade.ZERO_LEVERAGE_EFFECTIVE）：
 * leverage=0 在计算时按 1 处理（不加杠杆、全额保证金）。
 * 若前端照实显示「0x」，玩家会以为自己没借钱却付了全额保证金，容易困惑。
 */
export function formatLeverage(leverage: number | null | undefined): string {
  if (leverage === null || leverage === undefined || Number.isNaN(leverage)) {
    return '—'
  }
  return `${leverage === 0 ? 1 : leverage}x`
}

/**
 * 保证金率格式化。
 *
 * 后端把无持仓时的 Infinity 转成了 null（schemas/common._json_ratio），
 * 因此 null 要显示成「—」而不是 0%（0% 会被误读为「已爆仓」）。
 *
 * ★ 保证金率**只应该**通过本函数显示：它把「null = 无持仓」这个语义
 *   一次性处理掉，调用方直接 `formatPercent(ratio * 100)` 会同时踩两个坑
 *   （数值 ×100 与 null 变成 "0.00%"）。
 */
export function formatMarginRatio(ratio: number | null | undefined): string {
  if (ratio === null || ratio === undefined || Number.isNaN(ratio)) {
    return '—'
  }
  return formatPercent(ratio, 2)
}

// ===========================================================================
// 时间
// ===========================================================================
/** 常用格式模板（集中管理，避免各处写不同格式） */
export const DATE_FORMATS = {
  /** 2026-10-07 20:05 */
  datetime: 'YYYY-MM-DD HH:mm',
  /** 20:05:30 */
  time: 'HH:mm:ss',
  /** 20:05 */
  hm: 'HH:mm',
  /** 10-07 */
  md: 'MM-DD',
  /** 2026-10-07 20:05:30 */
  full: 'YYYY-MM-DD HH:mm:ss',
} as const

/** 格式化时间；空值返回「—」 */
export function formatTime(
  value: string | number | Date | null | undefined,
  template: string = DATE_FORMATS.datetime,
): string {
  if (value === null || value === undefined || value === '') {
    return '—'
  }
  const parsed = dayjs(value)
  return parsed.isValid() ? parsed.format(template) : '—'
}

/** 相对时间（如「3 分钟前」） */
export function formatFromNow(value: string | number | Date | null | undefined): string {
  if (value === null || value === undefined || value === '') {
    return '—'
  }
  const parsed = dayjs(value)
  return parsed.isValid() ? parsed.fromNow() : '—'
}

/**
 * 秒数 → 倒计时文案（mm:ss 或 hh:mm:ss）。
 *
 * 用于：贷款逾期倒计时（后端 is_overdue / seconds_left）、
 *      限价单剩余有效期（3 分钟）。
 * 负数（已逾期）返回 "00:00"，由调用方配合 is_overdue 显示「已逾期」。
 */
export function formatCountdown(totalSeconds: number | null | undefined): string {
  if (totalSeconds === null || totalSeconds === undefined || Number.isNaN(totalSeconds)) {
    return '--:--'
  }
  const safe = Math.max(0, Math.floor(totalSeconds))
  const hours = Math.floor(safe / 3600)
  const minutes = Math.floor((safe % 3600) / 60)
  const seconds = safe % 60

  const pad = (n: number) => String(n).padStart(2, '0')
  if (hours > 0) {
    return `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`
  }
  return `${pad(minutes)}:${pad(seconds)}`
}

/** epoch 毫秒 → 本地时间字符串（WS 消息里的 timestamp 用它） */
export function formatMs(ms: number | null | undefined, template = DATE_FORMATS.time): string {
  if (ms === null || ms === undefined) {
    return '—'
  }
  return formatTime(ms, template)
}

/** 当前 epoch 毫秒（与后端 now_ms() 同一口径） */
export function nowMs(): number {
  return Date.now()
}

// ===========================================================================
// 涨跌方向（颜色与图标）
// ===========================================================================
/** 涨跌方向：1 涨 / -1 跌 / 0 平 */
export type Direction = 1 | -1 | 0

/** 由「现值 - 基准」判断方向 */
export function directionOf(change: number | null | undefined): Direction {
  if (change === null || change === undefined || Number.isNaN(change) || change === 0) {
    return 0
  }
  return change > 0 ? 1 : -1
}

/**
 * 方向 → Tailwind 文字色类。
 *
 * 注意「红涨绿跌」是中国市场习惯（UI 文档 2.1 也是这么定的），
 * 与欧美相反 —— 不要按直觉改成绿涨红跌。
 * 用 up/down 语义名而不是 red/green，正是为了避免以后有人「纠正」成欧式配色时改错地方。
 */
export function directionTextClass(direction: Direction): string {
  if (direction > 0) return 'text-up'
  if (direction < 0) return 'text-down'
  return 'text-text-secondary'
}

/** 方向 → 箭头字符（UI 文档 8.2 涨跌箭头） */
export function directionArrow(direction: Direction): string {
  if (direction > 0) return '▲'
  if (direction < 0) return '▼'
  return '—'
}

/** 方向 → 背景高亮类（用于行情列表闪一下） */
export function directionBgClass(direction: Direction): string {
  if (direction > 0) return 'bg-up-bg'
  if (direction < 0) return 'bg-down-bg'
  return ''
}

// ===========================================================================
// 状态与枚举文案
// ===========================================================================
/** 订单状态 → 中文 */
export const ORDER_STATUS_LABELS: Record<string, string> = {
  pending: '挂单中',
  filled: '已成交',
  cancelled: '已撤销',
  expired: '已过期',
}

/** 持仓方向 → 中文 */
export const POSITION_SIDE_LABELS: Record<string, string> = {
  long: '多',
  short: '空',
}

/** 平仓原因 → 中文 */
export const SETTLEMENT_REASON_LABELS: Record<string, string> = {
  manual: '手动平仓',
  liquidated: '强制平仓',
}

/** 频道状态 → 中文 */
export const CHANNEL_STATUS_LABELS: Record<string, string> = {
  waiting: '等待开始',
  running: '进行中',
  paused: '已暂停',
  ended: '已结束',
}

/** 频道模式 → 中文说明 */
export const CHANNEL_MODE_LABELS: Record<string, string> = {
  A: '纯随机沙盒',
  B: '导演趋势 + 随机扰动',
  C: '导演全手动控价',
}

/** 角色 → 中文 */
export const ROLE_LABELS: Record<string, string> = {
  player: '玩家',
  director: '导演',
  super_director: '超级导演',
}

/** 爆仓后去向 → 中文（与后端 action_label 对应，前端兜底用） */
export const LIQUIDATION_ACTION_LABELS: Record<string, string> = {
  buji: '离开鹏城实验，前往布吉中学',
  stay: '留在深圳实验',
  rooftop: '上天台',
}

/**
 * 文件路径: frontend/src/utils/strategyLabels.ts
 * 用途: 策略相关的中文标签映射 + 「AI 状态自述」文案。
 *
 * ★★ 为什么参数标签要单独一个文件，而不是散在三个页面里
 *   参数 key 会在**三个页面**出现（市场卡片、配置页表单、运行面板的只读展示）。
 *   若各写一份映射，改一个措辞就要改三处，而漏改**不会报错** ——
 *   只会出现"配置页叫短期敏感度、面板叫短期周期"这种不一致，
 *   玩家会以为它们是两个不同的东西。
 *
 * ★ 注意：**这些标签是前端兜底用的**。真实标签来自后端的
 *   `params_meta[].label`（单一真源，见 types/strategy.ts 的说明）。
 *   本文件只在「后端没下发 params_meta」时兜底（旧后端 / 降级）。
 */

import type { StrategyLogKind, StrategyStatus } from '@/types/strategy'

// ===========================================================================
// 参数标签
// ===========================================================================
/** 参数 key → 中文标签（兜底；优先用后端下发的 params_meta[].label） */
export const PARAM_LABELS: Record<string, string> = {
  short_sensitivity: '短期敏感度',
  long_horizon: '长期视野',
  lookback_window: '回看窗口',
  vol_tolerance: '波动容忍度',
  trend_weight: '趋势权重',
  momentum_weight: '动量权重',
  vol_threshold: '波动过滤阈值',
  position_pct: '仓位比例',
}

/** 参数 key → 单位（与后端 PARAMS_META 一致） */
export const PARAM_UNITS: Record<string, string> = {
  short_sensitivity: '分钟',
  long_horizon: '分钟',
  lookback_window: '分钟',
  vol_tolerance: '倍',
  trend_weight: '',
  momentum_weight: '',
  vol_threshold: '',
  position_pct: '%',
}

/** 取参数标签（后端下发优先，其次本地兜底，最后原样返回 key） */
export function paramLabel(key: string, fallback?: string): string {
  return fallback || PARAM_LABELS[key] || key
}

// ===========================================================================
// 状态
// ===========================================================================
/**
 * 策略状态 → 展示信息。
 *
 * ★★ `insufficient_funds` 与 `paused` 必须显示成**不同颜色 + 不同文案**：
 *   暂停是玩家自己按的（黄色，点「恢复」即可）；
 *   算力不足是钱烧完了（红色，必须先入金）。
 *   若两者都显示成"已暂停"，玩家会点恢复 → 后端拒绝 → 以为系统坏了。
 */
export const STATUS_META: Record<
  StrategyStatus,
  { label: string; className: string; hint: string }
> = {
  idle: {
    label: '待启动',
    className: 'border-border text-text-secondary',
    hint: '入金后点「启动」即可让 AI 开始工作',
  },
  running: {
    label: '运行中',
    className: 'border-success/40 bg-success/10 text-success',
    hint: 'AI 每分钟分析一次行情，并扣除算力点',
  },
  paused: {
    label: '已暂停',
    className: 'border-warning/40 bg-warning/10 text-warning',
    hint: '已暂停，不再扣除算力；点「恢复」继续',
  },
  stopped: {
    label: '已停止',
    className: 'border-border text-text-secondary',
    hint: '终态：如需再做，请新建一条策略',
  },
  liquidated: {
    label: '已爆仓',
    className: 'border-danger/40 bg-danger/10 text-danger',
    hint: '策略仓爆仓，池子已被清零，策略停止',
  },
  insufficient_funds: {
    label: '算力不足',
    className: 'border-danger/40 bg-danger/10 text-danger',
    hint: '池子算力耗尽，请入金后点「恢复」',
  },
}

/** 取状态展示信息（未知状态兜底，避免界面空白） */
export function statusMeta(status: string) {
  return (
    STATUS_META[status as StrategyStatus] ?? {
      label: status,
      className: 'border-border text-text-secondary',
      hint: '',
    }
  )
}

// ===========================================================================
// 日志分类
// ===========================================================================
/** 日志分类 → 图标 + 中文名（运行面板的「AI 分析日志」用） */
export const LOG_KIND_META: Record<StrategyLogKind, { icon: string; label: string }> = {
  signal: { icon: '🧠', label: '分析' },
  order: { icon: '💸', label: '成交' },
  error: { icon: '⚠️', label: '异常' },
  system: { icon: '⚙️', label: '系统' },
}

/** 取日志分类展示信息 */
export function logKindMeta(kind: string) {
  return (
    LOG_KIND_META[kind as StrategyLogKind] ?? { icon: '•', label: String(kind) }
  )
}

// ===========================================================================
// AI 状态自述（运行面板）
// ===========================================================================
/**
 * 运行面板的「AI 状态自述」候选句（**前端本地循环**，每 10 秒换一句）。
 *
 * ★★ 为什么这些句子是"装饰"而不是"状态"
 *   它们**不是** AI 的真实状态（真实状态在日志里）。如果界面把它们说成
 *   "AI 正在做什么"，那就是在骗人 —— 尤其是「我选择观望」这句，
 *   它可能正好出现在"实际是 K 线不足、AI 根本没算"的时候。
 *   因此面板上的定位必须写清楚：这是 **AI 的风格化自述**（斜体 + 次要色），
 *   真正的判断依据看下面的日志。
 *   ★ 需求原文明确要求这些句子由前端本地循环、不需要后端 —— 照做。
 */
export const AI_SELF_TALK: readonly string[] = [
  '正在分析 240 根 K 线…',
  '波动率异常，我选择观望。',
  '多因子共振，我准备出手。',
  '信号冲突，我等待确认。',
  '算力不足，我需要补充。',
  '行情平稳，我在等待机会。',
]

/** 自述切换间隔（毫秒）—— 需求：每 10 秒一句 */
export const AI_SELF_TALK_INTERVAL_MS = 10_000

// ===========================================================================
// 六维能力表（市场卡片）
// ===========================================================================
/**
 * 六维能力评分（1~5 星）。
 *
 * ⚠️ 这是**产品文案**（需求已给定），不是从策略参数算出来的。
 *    不要把 star 数做成 `f(params)` —— 那会让"能力表"看起来像是
 *    动态评估，而它其实是一句固定的自我介绍。
 */
export interface CapabilityRow {
  label: string
  /** 三种策略的分值（顺序：T1 / T2 / T3）；`null` 表示这一格是文字而非星级 */
  scores: [number | null, number | null, number | null]
  /** 文字展示（仅「单次算力」一行使用） */
  texts?: [string, string, string]
}

export const CAPABILITY_ROWS: readonly CapabilityRow[] = [
  { label: '反应速度', scores: [4, 3, 2] },
  { label: '假信号过滤', scores: [2, 3, 5] },
  { label: '参数易调', scores: [5, 3, 1] },
  { label: '单边行情', scores: [4, 2, 5] },
  { label: '震荡行情', scores: [2, 4, 4] },
  {
    label: '单次算力',
    scores: [null, null, null],
    texts: ['1 点', '3 点', '10 点'],
  },
]

/** 策略代码 → 能力表所在列（0=T1, 1=T2, 2=T3） */
export function capabilityColumn(code: string): number {
  if (code === 'dual_ma') return 0
  if (code === 'bollinger') return 1
  if (code === 'multi_factor') return 2
  return 0
}

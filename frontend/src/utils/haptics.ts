/**
 * 文件路径: frontend/src/utils/haptics.ts
 * 用途: **振动反馈**（只在两处用，见下）—— 带开关与全面兜底。
 *
 * ★★ 本项目只在两处震动（用户明确要求「Q3 只做这两处」）
 *
 *   | 时机 | 模式 | 为什么值得震 |
 *   |:--|:--|:--|
 *   | 强平弹窗出现 | `200`（一次长震） | 爆仓是**不可逆**的损失，且玩家可能正在看别处；震一下能把注意力拉回来 |
 *   | 上天台画面出现 | `[100,100,100,100,200]`（心跳式） | 整局结束的叙事高潮，与“天台”这个梗的戏剧性匹配 |
 *
 *   ⚠️ 其它场景**刻意不加**：手续费、分红、新闻、成交回报都是高频事件，
 *      每次震一下玩家会在 5 分钟内关掉这个功能 —— 那反而不如不做。
 *
 * ★★ 三层兜底（缺一层就会在某个浏览器上抛异常/无反应）
 *   1) **开关**：设置里可关（默认开）。玩家（尤其课堂上）需要能关掉。
 *   2) **能力检测**：`'vibrate' in navigator`
 *      —— iOS Safari **没有** Vibration API（iPhone 上永远为 false），
 *         桌面浏览器大多也没有。不检测就会 `undefined is not a function`。
 *   3) **try/catch**：部分浏览器/权限策略下会抛（如被 Feature-Policy 拦截）。
 *      震动失败绝不能影响弹窗显示 —— 那才是主角。
 *
 * ★ 返回值是 `boolean`（是否真的调用了振动 API），而不是 void：
 *   · 测试可以据此断言「开关关掉时**没有**调用」；
 *   · 调用方若需要（例如埋点）也能区分「不支持」与「已震动」。
 *
 * ⚠️ 本模块**不判断**是不是手机端：桌面上 `vibrate` 通常不存在，
 *    能力检测已经天然处理了；再加一层 isMobile 判断只会让
 *    「平板 / 带震动的桌面浏览器」误失功能。
 */

import { isHapticsEnabled } from '@/utils/prefs'

/** 强平：一次 200ms 长震（把注意力拉回来） */
export const LIQUIDATION_VIBRATION_MS = 200

/**
 * 上天台：心跳式节奏。
 *
 * 数值语义：奇数下标是震动时长、偶数下标是间隔（Vibration API 的约定）。
 * `[100,100,100,100,200]` = 震 100 / 停 100 / 震 100 / 停 100 / 震 200。
 */
export const ROOFTOP_VIBRATION_PATTERN: readonly number[] = [100, 100, 100, 100, 200]

/** Vibration API 的形状（navigator.vibrate 在 TS 的 DOM 类型里是可选方法） */
interface VibratableNavigator {
  vibrate?: (pattern: number | number[]) => boolean
}

/** 当前环境是否**具备**振动能力（不考虑用户开关） */
export function isHapticsSupported(): boolean {
  if (typeof navigator === 'undefined') return false
  return typeof (navigator as VibratableNavigator).vibrate === 'function'
}

/**
 * 触发振动（受用户开关与能力双重限制）。
 *
 * :param pattern 单个毫秒数，或「震/停」交替的数组
 * :return 是否真的调用了振动 API
 *
 * ⚠️ 数组要转成**可变数组**再传：`ROOFTOP_VIBRATION_PATTERN` 是 readonly，
 *    而部分实现会就地修改参数；传只读数组在严格模式下会抛
 *    （实测 Safari 之外的部分 WebView 会抛 TypeError）。
 */
export function vibrate(pattern: number | readonly number[]): boolean {
  if (!isHapticsEnabled()) return false
  if (!isHapticsSupported()) return false

  const vibrateFn = (navigator as VibratableNavigator).vibrate
  if (!vibrateFn) return false

  try {
    const arg = Array.isArray(pattern) ? [...pattern] : (pattern as number)
    return vibrateFn.call(navigator, arg) === true
  } catch {
    // 权限策略拦截 / 实现异常：震动失败不影响任何主流程
    return false
  }
}

/** 强平弹窗出现时调用 */
export function vibrateLiquidation(): boolean {
  return vibrate(LIQUIDATION_VIBRATION_MS)
}

/** 上天台画面出现时调用 */
export function vibrateRooftop(): boolean {
  return vibrate(ROOFTOP_VIBRATION_PATTERN)
}

/**
 * 文件路径: frontend/src/components/Tour/guard.ts
 * 用途: 新手引导的「目标缺失」判定 —— 决定**跳过这一步**还是**中止整场引导**。
 *
 * ★★ 为什么需要这个模块（线上真实 bug）
 *   引导每一步都要高亮一个 DOM 元素。原实现里「找不到目标就 next()」，
 *   本意是兼容手机端（行情 / 下单 / 持仓在抽屉里，不打开就没有这些元素）。
 *
 *   但「重播新手引导」按钮在**帮助页 /help** —— 那里一个引导目标都没有。
 *   于是：欢迎页 → 点「下一步」→ 目标缺失 → 跳过 → 再跳过 → ……
 *   一路跳到最后的「开始吧」结束页。
 *   玩家看到的现象就是：**点重播 → 直接跳到最好一步（跳过前面所有步骤）**。
 *
 *   ⚠️ App.vue 的**自动启动**路径本来就有守卫（`path !== '/'` 就不启动），
 *      注释里甚至写明了这个风险；但**重播**路径漏了 —— 两处入口只护住了一处。
 *
 * ★ 为什么把判定抽成纯函数 + 注入探针
 *   判定规则一旦写错（例如把「走错页面」当成「布局差异」），
 *   表现是**静默跳到最后一步**：不报错、不告警、界面看起来正常。
 *   这类问题最难排查，所以规则必须能被**穷举输入组合**地测。
 *   「目标是否可见」用注入的探针（`TargetProbe`）提供，
 *   纯逻辑部分因此不碰 DOM，也不依赖浏览器环境。
 */

import { TOUR_STEPS, type TourStep } from './steps'

// ---------------------------------------------------------------------------
// 探针
// ---------------------------------------------------------------------------
/** 探针：给定选择器，判断目标是否**可见**（存在 + 有尺寸 + 与视口相交） */
export type TargetProbe = (selector: string) => boolean

// ---------------------------------------------------------------------------
// 判定结果
// ---------------------------------------------------------------------------
/** show = 正常展示本步；skip = 跳过本步；abort = 中止整场引导 */
export type MissingTargetAction = 'show' | 'skip' | 'abort'

/** 判定输入 */
export interface MissingTargetInput {
  /** 当前步骤的目标是否可见 */
  targetVisible: boolean
  /** 页面上是否可见**任意一个**引导目标（用来区分「走错页面」与「布局差异」） */
  anyTargetVisible: boolean
  /** 连本步算上，已被自动跳过了多少步 */
  skippedCount: number
  /** 带目标（`target !== null`）的步骤总数 */
  targetStepCount: number
}

/** 判定结果 + 给玩家看的原因（abort 时非空，**绝不静默**） */
export interface MissingTargetVerdict {
  action: MissingTargetAction
  /** 中止原因（给玩家看的文案）；action 不是 abort 时为空串 */
  reason: string
}

/** 中止原因文案（集中在此，保证 UI 与测试说的是同一句话） */
export const TOUR_ABORT_REASON = {
  /** 页面上一个引导目标都没有 → 多半不在交易大厅 */
  wrongPage: '新手引导需要在交易大厅进行，已为你打开交易大厅',
  /** 所有带目标的步骤都跳过了 → 布局下无事可做 */
  allSkipped: '当前布局下没有可高亮的内容，引导已结束',
} as const

/**
 * 核心判定。
 *
 * 规则（按优先级）：
 *   1) 目标可见                        → `show`
 *   2) **页面上一个引导目标都没有**    → `abort`（不是布局差异，是走错页面了）
 *   3) 带目标的步骤**全被跳过**        → `abort`（继续走只会落在结束页，像是坏了）
 *   4) 其余                            → `skip`（正常的手机端布局差异）
 *
 * ★ 为什么第 2 条必须排在 `skip` 前面
 *   只看「本步找不到」是无法区分下面两种情况的：
 *     · 手机端：行情列表在抽屉里 → 该跳过；
 *     · 帮助页：整页没有任何引导目标 → 该中止。
 *   二者的**唯一可靠区别**是「这一页到底有没有引导目标」。
 *   少了第 2 条，帮助页重播就会一路跳到结束页（正是本次线上问题）。
 */
export function decideMissingTarget(input: MissingTargetInput): MissingTargetVerdict {
  if (input.targetVisible) return { action: 'show', reason: '' }

  // 2) 整页都没有目标 → 走错页面（或布局彻底变了），必须中止并说明
  if (!input.anyTargetVisible) {
    return { action: 'abort', reason: TOUR_ABORT_REASON.wrongPage }
  }

  // 3) 有目标存在，但本步的没有 → 布局差异，可以跳过；
  //    但如果**所有**带目标的步骤都被跳过了，说明这一版布局下引导无事可做：
  //    继续走下去只会落在「开始吧」结束页，玩家会以为功能坏了 → 同样中止
  if (input.skippedCount >= input.targetStepCount) {
    return { action: 'abort', reason: TOUR_ABORT_REASON.allSkipped }
  }

  // 4) 正常跳过
  return { action: 'skip', reason: '' }
}

// ---------------------------------------------------------------------------
// DOM 探针（真实浏览器用的实现）
// ---------------------------------------------------------------------------

/**
 * 取目标的可见矩形；不可见返回 null。
 *
 * ★ 可见性三条件（缺一不可）
 *   1) 元素存在；
 *   2) 尺寸不为 0 —— 手机端的抽屉用 `v-show` 控制：未打开时元素**已挂载**
 *      但 `display:none`，量出来宽高都是 0。若不判这条，高亮框会被放到
 *      屏幕外（`box-shadow: 0 0 0 9999px` 依旧遮住整屏，但中央没有镂空），
 *      页面看起来就像「卡住了」；
 *   3) 与视口**相交** —— 即使尺寸非 0，完全落在视口外也无法有效高亮。
 *
 * ★ 为什么把这段规则从组件搬到本模块
 *   组件与判定函数必须用**同一套**「可见」定义，否则会出现
 *   「组件认为可见、守卫认为不可见」这种自相矛盾的状态。
 *   单一真源放在这里，两边共用。
 */
export function queryVisibleBox(selector: string): DOMRect | null {
  const el = document.querySelector(selector)
  if (!el) return null

  const box = el.getBoundingClientRect()
  if (box.width < 4 || box.height < 4) return null

  const outsideViewport =
    box.bottom <= 0 ||
    box.top >= window.innerHeight ||
    box.right <= 0 ||
    box.left >= window.innerWidth
  if (outsideViewport) return null

  return box
}

/** 真实 DOM 探针 */
export const domTargetProbe: TargetProbe = (selector) => queryVisibleBox(selector) !== null

/**
 * 页面上是否可见**任意一个**引导目标。
 *
 * 无目标步骤（欢迎 / 结束页，`target === null`）不参与判断 ——
 * 它们本来就不需要高亮，不算「有目标」。
 */
export function hasAnyVisibleTourTarget(
  probe: TargetProbe = domTargetProbe,
  steps: TourStep[] = TOUR_STEPS,
): boolean {
  return steps.some((step) => step.target !== null && probe(step.target))
}

/** `waitForAnyTourTarget` 的参数 */
export interface WaitForTargetOptions {
  /** 超时（毫秒）。超时返回 false，**不抛异常** */
  timeoutMs?: number
  /** 轮询间隔（毫秒） */
  intervalMs?: number
  /** 探针（测试注入用） */
  probe?: TargetProbe
}

/**
 * 等待「页面上出现任意一个可见的引导目标」。
 *
 * ★ 为什么需要等待而不是 `await nextTick()`
 *   「重播」是从**帮助页**触发的，需要先 `router.push('/')` 回到交易大厅。
 *   而大厅的行情列表依赖接口数据，挂载完成 ≠ 渲染完成：
 *   只等一个 tick 很可能**目标还没出现**就启动了引导，
 *   于是又被判为「目标缺失」→ 回到本次要修的同一个 bug。
 *
 * ★ 为什么超时返回 false 而不是抛异常 / 阻塞
 *   超时说明这一版布局下确实没有目标（极端情况）。此时**照常启动**，
 *   由 `decideMissingTarget` 走 `abort` 分支并给玩家可见的原因 ——
 *   这比在这里抛异常（玩家看到一片空白）更可控。
 */
export async function waitForAnyTourTarget(options: WaitForTargetOptions = {}): Promise<boolean> {
  const { timeoutMs = 2000, intervalMs = 50, probe = domTargetProbe } = options
  const deadline = Date.now() + timeoutMs

  // 先立即查一次：绝大多数情况下第一次就命中，不必等一个 interval
  for (;;) {
    if (hasAnyVisibleTourTarget(probe)) return true
    if (Date.now() >= deadline) return false
    await new Promise<void>((resolve) => {
      setTimeout(resolve, intervalMs)
    })
  }
}

// ---------------------------------------------------------------------------
// 等待**某一步的目标**变得可见（P1 补丁新增）
// ---------------------------------------------------------------------------
/** `waitForTargetVisible` 的参数 */
export interface WaitForTargetVisibleOptions {
  /** 超时（毫秒）。超时返回 false，**不抛异常** */
  timeoutMs?: number
  /** 轮询间隔（毫秒） */
  intervalMs?: number
  /** 可见性判定（测试可注入；默认用真实的 queryVisibleBox） */
  isVisible?: (selector: string) => boolean
}

/**
 * 等待某个选择器的目标变得**可见**。
 *
 * ★★ 为什么需要它（P1 实际 bug）
 *   手机端的「行情 / 下单 / 持仓」三步在**抽屉里**。引导会先请求页面打开抽屉，
 *   然后测量目标位置。但抽屉是 `v-show` 切换的：
 *     · 打开动作是**异步**的（页面的 watch → 一次渲染 flush）；
 *     · 且 `display:none` → 可见之间可能还隔着一帧布局。
 *   只等固定两个 tick 就测量，**在真机上很容易测到尺寸为 0 的时刻** →
 *   被判为「不可见」→ 整步被跳过（而那几步恰是手机端最该讲的）。
 *   改成**轮询到可见为止**（有上限），既快又稳。
 *
 * ★★ 两种“不可见”必须区分开（否则会把“走错页面”拖慢 500ms）
 *   ① 目标**根本不存在** → 立即返回 false，不等待。
 *      这是“布局差异”（手机端没有 PC 的目标）或“整页无目标”（走错页面），
 *      应由 `decideMissingTarget` 立即判定；等待只会拖慢提示的出现。
 *   ② 目标**存在但不可见**（尺寸为 0 / 在视口外）→ 这很可能是“马上就好”
 *      （抽屉正在打开），因此轮询等待，最多 `timeoutMs`。
 *
 * ⚠️ 超时返回 false 而**不抛异常**：调用方照常走 measure 的失败分支
 *    （跳过 / 中止 + 可见提示），行为可控且可测。
 */
export async function waitForTargetVisible(
  selector: string,
  options: WaitForTargetVisibleOptions = {},
): Promise<boolean> {
  const { timeoutMs = 500, intervalMs = 40, isVisible = (s) => queryVisibleBox(s) !== null } = options
  const deadline = Date.now() + timeoutMs

  for (;;) {
    if (isVisible(selector)) return true
    // ① 根本不存在 → 不等（见上方说明）
    if (typeof document !== 'undefined' && document.querySelector(selector) === null) {
      return false
    }
    if (Date.now() >= deadline) return false
    await new Promise<void>((resolve) => {
      setTimeout(resolve, intervalMs)
    })
  }
}

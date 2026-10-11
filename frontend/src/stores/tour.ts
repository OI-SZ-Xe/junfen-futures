/**
 * 文件路径: frontend/src/stores/tour.ts
 * 用途: 新手引导（AppTour）的状态机。
 *
 * 为什么不把状态写在组件里
 * ------------------------------------------------------------------
 *   1) 侧边栏的「重播新手引导」按钮、帮助页的按钮、以及首登自动触发
 *      三处都要能启动引导 —— 放在组件内部就得用 expose 或事件层层传递。
 *   2) 首登判定要用 localStorage，属于跨会话状态，放 store 更自然。
 *
 * ★ 关于「跳过找不到目标的步骤」
 *   高亮目标分散在不同页面/不同断点下（手机端三栏不存在）。
 *   判定「目标是否存在」需要访问 DOM，而 store 不应碰 DOM ——
 *   所以这里只维护**步骤序列**，由 AppTour 在展示每一步时检查目标，
 *   找不到就调 `next()` 跳过。store 保持纯粹（可单测、无副作用）。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { TOUR_STEPS, type TourStep } from '@/components/Tour/steps'
import { STORAGE_KEYS, getItem, setItem } from '@/utils/storage'

export const useTourStore = defineStore('tour', () => {
  /** 引导是否正在展示 */
  const active = ref(false)
  /** 当前步骤下标 */
  const index = ref(0)
  /**
   * 因「目标当前不可见」被**自动跳过**的步数（每次 start 归零）。
   *
   * ★ 它是判定「布局差异」还是「整场无事可做」的关键计数 ——
   *   详情见 components/Tour/guard.ts 的 decideMissingTarget。
   */
  const missingSkips = ref(0)
  /**
   * 上一次的**中止**原因（非 null 表示不是正常走完）。
   *
   * ★ 为什么要把原因留在 store 里而不是直接 console：
   *   引导中止后 UI 会整个消失。如果原因只打日志，玩家看到的就是
   *   「点了重播，闪一下没了」—— 又是一次静默失败。
   *   组件会把这个字符串用 ElMessage 展示出来。
   */
  const abortReason = ref<string | null>(null)

  /** 全部步骤 */
  const steps = computed<TourStep[]>(() => TOUR_STEPS)
  /** 当前步骤 */
  const current = computed<TourStep | null>(() => steps.value[index.value] ?? null)
  /** 总步数 */
  const total = computed(() => steps.value.length)
  /** 是否第一步 */
  const isFirst = computed(() => index.value <= 0)
  /** 是否最后一步 */
  const isLast = computed(() => index.value >= steps.value.length - 1)
  /** 进度（1 起，给人看的） */
  const progress = computed(() => `${Math.min(index.value + 1, total.value)} / ${total.value}`)

  /** 是否已完成过（首登不再自动弹） */
  function isDone(): boolean {
    return getItem<string>(STORAGE_KEYS.TOUR_DONE, '') === '1'
  }

  /**
   * 开始引导。
   *
   * :param force 为 true 时忽略「已完成」标记（「重播」用）
   * :return 是否真的开始了
   *
   * ★★ force = true 时必须**无条件重置** index / missingSkips / abortReason
   *   上一次走完时，`index` 停在**最后一步**、`missingSkips` 也留在旧值。
   *   少重置任何一个，重播就会从上次的位置继续 ——
   *   表现就是「点重播 → 直接跳到最好一步」。
   *
   * ★ 为什么原先是 `if (active.value) return false` 先拦：
   *   那样「引导还开着时再点一次重播」会什么都不发生（看似点了没反应）。
   *   现在 force 一律重新开始（回到第 1 步），更符合「重播」的语义。
   */
  function start(force = false): boolean {
    if (active.value && !force) return false
    if (!force && isDone()) return false
    index.value = 0
    missingSkips.value = 0
    abortReason.value = null
    active.value = true
    return true
  }

  /** 下一步（已是最后一步则结束） */
  function next(): void {
    if (isLast.value) {
      finish()
      return
    }
    index.value += 1
  }

  /** 上一步（第一步时不动） */
  function prev(): void {
    if (index.value > 0) index.value -= 1
  }

  /** 跳转到指定步骤（点进度点用） */
  function goTo(target: number): void {
    if (target < 0 || target >= steps.value.length) return
    index.value = target
  }

  /** 走完全部步骤：标记完成 */
  function finish(): void {
    active.value = false
    setItem(STORAGE_KEYS.TOUR_DONE, '1')
  }

  /** 中途跳过：同样标记完成（否则每次进首页都会再弹一次） */
  function skip(): void {
    active.value = false
    setItem(STORAGE_KEYS.TOUR_DONE, '1')
  }

  /**
   * 自动跳过「目标当前不可见」的一步（由 AppTour 在判定为 skip 时调用）。
   *
   * ★ 与用户点「跳过」（skip）**完全不同**：
   *   · 这里**不写**完成标记 —— 手机端跳过 2 步不代表玩家看完了引导；
   *   · 也刻意不走 `next()`：`next()` 在最后一步会调 `finish()`（写完成标记），
   *     而「因为找不到目标而走到末尾」并不等于玩家看完了。
   *
   * ★ 下标用 Math.min 夹取：即使调用方多跳了一步，也**不会**意外触发 finish。
   */
  function skipMissingStep(): void {
    missingSkips.value += 1
    index.value = Math.min(index.value + 1, steps.value.length - 1)
  }

  /**
   * 中止引导（整页没有引导目标 / 所有目标步骤都被跳过）。
   *
   * :param reason 给玩家看的文案（组件会弹 ElMessage，绝不静默）
   *
   * ★★ 为什么**不**写完成标记：中止 ≠ 看完。
   *    若写了，玩家回到交易大厅时**首登引导再也不会自动弹** —— 功能等于被销毁。
   *    这也是本次 bug 的一个连带风险：把「走错页面」当成「已看完」会永久关掉引导。
   */
  function abort(reason: string): void {
    active.value = false
    abortReason.value = reason
  }

  /** 清除中止原因（重播开始时已自动清） */
  function clearAbortReason(): void {
    abortReason.value = null
  }

  /** 重置完成标记（给「重新体验」用；不自动开始） */
  function clearDone(): void {
    setItem(STORAGE_KEYS.TOUR_DONE, '')
  }

  return {
    // state
    active,
    index,
    missingSkips,
    abortReason,
    // getters
    steps,
    current,
    total,
    isFirst,
    isLast,
    progress,
    // actions
    isDone,
    start,
    next,
    prev,
    goTo,
    finish,
    skip,
    skipMissingStep,
    abort,
    clearAbortReason,
    clearDone,
  }
})

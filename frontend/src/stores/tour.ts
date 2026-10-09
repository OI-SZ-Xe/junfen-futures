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
   * :param force 为 true 时忽略「已完成」标记（侧边栏「重播」用）
   * :return 是否真的开始了
   */
  function start(force = false): boolean {
    if (active.value) return false
    if (!force && isDone()) return false
    index.value = 0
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

  /** 重置完成标记（给「重新体验」用；不自动开始） */
  function clearDone(): void {
    setItem(STORAGE_KEYS.TOUR_DONE, '')
  }

  return {
    // state
    active,
    index,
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
    clearDone,
  }
})

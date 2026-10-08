/**
 * 文件路径: frontend/src/stores/achievement.ts
 * 用途: 成就 store —— 成就列表、解锁状态、以及**统一的成就 toast 队列**。
 *
 * ★ 为什么 toast 队列要放在这里（而不是各组件各自监听）
 * ------------------------------------------------------------------
 *   成就解锁有**两个来源**：
 *     1) WebSocket 推送（type=achievement）—— 后端在判定解锁后主动推
 *     2) HTTP 响应体里的 `unlocked` —— 借款/还款接口会带上本次解锁的成就
 *        （后端刻意这么做：WS 推送可能因断线丢失，而「解锁了却没看到」很伤体验）
 *
 *   如果让 toast 组件去听 WS、又让 LoanPanel 自己去弹响应里的成就，
 *   就会出现两条并行的展示路径 → 同一个成就可能弹两次，
 *   而且两边都会尝试「消费」WS 队列，互相抢（这正是上一轮强平弹窗踩过的坑，
 *   见 docs/08 的 F11）。
 *
 *   因此：**本 store 的 toastQueue 是唯一的队列**，
 *   · `stores/game.ts` 收到 WS achievement 时**移交**到这里（单向：game → achievement）
 *   · `stores/loan.ts` 拿到响应里的 unlocked 时也推进这里
 *   · `AchievementToast.vue` 只从这一处消费
 *   只有一个生产者入口、一个消费者 → 时序完全确定。
 *
 * ★ 去重为什么必须做
 *   同一条成就完全可能**同时**从两路到达（WS 推送 + 借款响应）：
 *   借款解锁「花呗少年」时，后端既写了响应也推了 WS。
 *   重复弹两次会让人以为「解锁了两个成就」。
 *   去重按 `code`，并保留一个短时间窗（见 DEDUPE_WINDOW_MS）——
 *   为什么不用「永久去重」：成就本就是一次性的，但列表刷新（fetchList）
 *   会重新拿到全部已解锁项；若永久去重，玩家换个账号再登回来就永远看不到 toast 了。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { getAchievements, getUnlockedAchievements } from '@/api/achievement'
import type { Achievement, AchievementList, UnlockedAchievement } from '@/types/model'

/** 一条待展示的成就 toast */
export interface AchievementToastItem {
  code: string
  name: string
  description?: string | null
  /** 入队时刻（epoch ms），用于超时清理 */
  queuedAt: number
}

/**
 * 去重时间窗。
 *
 * 同一个 code 在这段时间内只弹一次 —— 双路到达（WS + 响应）几乎同时，
 * 5 秒足够覆盖；超过 5 秒再出现同一条，那更可能是列表刷新后的重新入队，
 * 这种不该被当成重复（例如切换账号后回到页面）。
 */
const DEDUPE_WINDOW_MS = 5_000

/** 队列上限：防止极端情况下（断线重连后补推大量成就）堆积成几十条 toast */
const MAX_QUEUE = 10

export const useAchievementStore = defineStore('achievement', () => {
  // =========================================================================
  // state
  // =========================================================================
  /** 成就列表（含解锁状态）。⚠️ 未解锁的隐藏成就**不在这里**，见 api/achievement.ts */
  const items = ref<Achievement[]>([])

  /** 可见成就总数（不含未解锁的隐藏成就） */
  const total = ref(0)

  /** 已解锁数量 */
  const unlockedCount = ref(0)

  /**
   * 尚未解锁的隐藏成就**数量**。
   *
   * ⚠️ 只有数量，没有内容 —— 后端刻意不下发未解锁隐藏成就的定义，
   *    所以界面上只能显示「还有 N 个隐藏成就」，不能列出格子（列不出来）。
   */
  const lockedHiddenCount = ref(0)

  /** 已解锁成就（含解锁时间，倒序） */
  const unlocked = ref<UnlockedAchievement[]>([])

  /** toast 队列（唯一队列，见文件头说明） */
  const toastQueue = ref<AchievementToastItem[]>([])

  const loading = ref(false)
  const loaded = ref(false)

  /** 最近一次成功入队的 code + 时刻，用于去重 */
  const recentCodes = new Map<string, number>()

  // =========================================================================
  // getters
  // =========================================================================
  /** 进度：已解锁 / 可见总数 */
  const progressText = computed(() => {
    if (total.value === 0) return '—'
    return `${unlockedCount.value} / ${total.value}`
  })

  /** 进度百分比（0~1） */
  const progressRatio = computed(() => {
    if (total.value === 0) return 0
    return Math.min(1, unlockedCount.value / total.value)
  })

  /** 已解锁的成就列表（从 items 里筛，用于「只看已解锁」） */
  const unlockedItems = computed(() => items.value.filter((item) => item.unlocked))

  /** 未解锁的成就列表 */
  const lockedItems = computed(() => items.value.filter((item) => !item.unlocked))

  /** 队首（toast 组件消费用） */
  const toastHead = computed(() => toastQueue.value[0] ?? null)

  /** 队列长度（调试用） */
  const toastCount = computed(() => toastQueue.value.length)

  // =========================================================================
  // actions：列表
  // =========================================================================
  /** 拉取成就列表（含解锁状态） */
  async function fetchList(): Promise<void> {
    loading.value = true
    try {
      const data: AchievementList = await getAchievements()
      items.value = data.items ?? []
      total.value = data.total ?? 0
      unlockedCount.value = data.unlocked_count ?? 0
      lockedHiddenCount.value = data.locked_hidden_count ?? 0
      loaded.value = true
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[achievement] 成就列表加载失败：', error)
    } finally {
      loading.value = false
    }
  }

  /** 拉取已解锁成就（含解锁时间） */
  async function fetchUnlocked(): Promise<void> {
    try {
      // ⚠️ 后端返回**裸数组**，不是 {items: []}（见 api/achievement.ts 说明）
      unlocked.value = (await getUnlockedAchievements()) ?? []
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[achievement] 已解锁成就加载失败：', error)
    }
  }

  /** 刷新全部（列表 + 已解锁） */
  async function refresh(): Promise<void> {
    await Promise.all([fetchList(), fetchUnlocked()])
  }

  // =========================================================================
  // actions：toast 队列
  // =========================================================================
  /** 在去重窗口内是否已见过该 code */
  function isDuplicate(code: string): boolean {
    const lastAt = recentCodes.get(code)
    if (lastAt === undefined) return false
    return Date.now() - lastAt < DEDUPE_WINDOW_MS
  }

  /**
   * 把一条成就推入 toast 队列（**唯一入队口**，来自 WS 移交或贷款响应）。
   *
   * @returns 实际入队返回 true；被判为重复或队列已满返回 false
   */
  function pushToast(item: {
    code: string
    name: string
    description?: string | null
  }): boolean {
    if (!item?.code) return false
    if (isDuplicate(item.code)) return false
    if (toastQueue.value.length >= MAX_QUEUE) return false

    recentCodes.set(item.code, Date.now())
    toastQueue.value = [
      ...toastQueue.value,
      {
        code: item.code,
        name: item.name,
        description: item.description ?? null,
        queuedAt: Date.now(),
      },
    ]

    // 顺手把列表里的该项标为已解锁 —— 否则玩家看到 toast 说解锁了，
    // 切到成就页却发现还是灰的（要手动刷新才变），观感很割裂。
    markUnlockedLocally(item.code)

    return true
  }

  /** 批量入队（贷款响应里的 unlocked 是数组） */
  function pushUnlocked(
    list: { code: string; name: string; description?: string | null }[],
  ): number {
    let count = 0
    for (const item of list) {
      if (pushToast(item)) count += 1
    }
    return count
  }

  /** 消费队首（toast 展示完毕后调用） */
  function shiftToast(): AchievementToastItem | null {
    const [first, ...rest] = toastQueue.value
    if (!first) return null
    toastQueue.value = rest
    return first
  }

  /**
   * 本地把某成就标记为已解锁（不请求后端）。
   *
   * 只影响已加载的列表；如果列表还没加载过就什么都不做
   * （等 fetchList 时会从后端拿到正确状态）。
   */
  function markUnlockedLocally(code: string): void {
    const index = items.value.findIndex((item) => item.code === code)
    if (index < 0) return
    if (items.value[index].unlocked) return

    const next = [...items.value]
    next[index] = { ...next[index], unlocked: true }
    items.value = next
    unlockedCount.value += 1
  }

  /** 清空（登出/切换账号） */
  function reset(): void {
    items.value = []
    unlocked.value = []
    toastQueue.value = []
    total.value = 0
    unlockedCount.value = 0
    lockedHiddenCount.value = 0
    loaded.value = false
    recentCodes.clear()
  }

  return {
    // state
    items,
    total,
    unlockedCount,
    lockedHiddenCount,
    unlocked,
    toastQueue,
    loading,
    loaded,
    // getters
    progressText,
    progressRatio,
    unlockedItems,
    lockedItems,
    toastHead,
    toastCount,
    // actions
    fetchList,
    fetchUnlocked,
    refresh,
    pushToast,
    pushUnlocked,
    shiftToast,
    markUnlockedLocally,
    reset,
  }
})

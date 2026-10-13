/**
 * 文件路径: frontend/src/stores/loan.ts
 * 用途: 贷款 store —— 贷款状态、借款、还款、大额到期倒计时。
 *
 * ★ 为什么贷款数字全部来自后端 `/api/loan/status`，前端不自己算利息
 * ------------------------------------------------------------------
 *   后端的计息是「**按剩余本金重算**，而不是逐期累加」
 *   （见 backend/app/schemas/loan.py 文件头：「利息口径」一段）。
 *   如果前端用 利率 × 期数 累加，会出现两个后果：
 *     · 数字与后端不一致（玩家还款时发现「怎么和我看到的不一样」）
 *     · 一旦后端调整计息方式，前端静默算错，且没有任何报错
 *   因此本 store 的 `accruedInterest` / `totalDebt` 一律取自接口响应。
 *
 * ★ 倒计时为什么要在本地递减（而不是每次问后端）
 * ------------------------------------------------------------------
 *   `seconds_left` 是**服务端算好的**一个快照值。每秒调一次接口去刷新它
 *   会让每个在线玩家产生 1 QPS 的额外请求（校园场景下几十人同时开着页面
 *   就是几十 QPS，纯属浪费）。
 *   因此：**取值以后端为准，递减在本地做**，并在这些时机重新同步：
 *     · store 初始化 / 页面挂载
 *     · 借款、还款成功之后
 *     · 倒计时归零时（拉一次权威值，确认是否真的逾期）
 *   本地倒计时永远只是「显示」，逾期判定以后端 is_overdue 为准。
 *
 * ★ 大额借款（> due_threshold）的 1 小时期限是本项目最贵的规则
 * ------------------------------------------------------------------
 *   逾期会被强制平仓（后端 tasks/loan_task.py 负责巡检）。
 *   因此后端的状态响应里专门带了 due_threshold / due_seconds，
 *   前端据此判断「这笔借款是不是大额、需不需要显示倒计时」——
 *   不写死 100000 与 3600，后端调参后界面自动跟着变。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  borrow as apiBorrow,
  describeLoanError,
  getLoanStatus as apiGetStatus,
  repay as apiRepay,
} from '@/api/loan'
import type { LoanBorrowResult, LoanRepayOut, LoanUnlockedAchievement } from '@/api/loan'
import { useAchievementStore } from '@/stores/achievement'
import { useUserStore } from '@/stores/user'
import type { LoanStatusResponse } from '@/types/model'

/** 后端在状态里没给规则参数时的兜底值（与 core/config.py 的默认值一致） */
const FALLBACK_RULES = {
  maxAmount: 200_000,
  interestRate: 0.05,
  interestIntervalS: 30,
  dueThreshold: 100_000,
  dueSeconds: 3600,
} as const

export const useLoanStore = defineStore('loan', () => {
  const userStore = useUserStore()
  const achievementStore = useAchievementStore()

  // =========================================================================
  // state
  // =========================================================================
  /** 贷款状态（接口原样返回，含规则参数） */
  const status = ref<LoanStatusResponse | null>(null)

  const loading = ref(false)
  const submitting = ref(false)
  /** 上一次操作的错误文案（面板内联显示，不用全局 toast 以免叠层） */
  const lastError = ref<string | null>(null)

  /**
   * 本地倒计时（秒）。null 表示「没有到期时间」。
   *
   * 它由 status.seconds_left 初始化，然后每秒递减；
   * 归零时会拉一次权威状态（见文件头说明）。
   */
  const secondsLeft = ref<number | null>(null)

  /** 是否已加载过一次（区分「首次加载」与「刷新」） */
  const loaded = ref(false)

  let timer: number | null = null

  /**
   * `loaded` 这份数据属于**哪个用户**。
   *
   * ★ 为什么必须记它（P1-2 修复时发现的隐患）：
   *   本 store 的 `reset()` 目前**全仓没有任何调用点**（登出不会清它），
   *   所以“切换账号后 `loaded` 仍为 true”是可能发生的。
   *   若 `ensureLoaded()` 只看 `loaded`，新账号就会**沿用上一个人的欠款** ——
   *   这比“显示 0”更严重（把别人的负债显示给你）。
   *   记下 owner 后，账号一变就强制重拉。
   */
  let loadedForUserId: number | null = null

  /** 进行中的加载（防止多个组件同时挂载时重复请求） */
  let loadPromise: Promise<void> | null = null

  // =========================================================================
  // getters
  // =========================================================================
  /** 是否有未结清贷款 */
  const hasLoan = computed(() => status.value?.has_loan ?? false)

  /** 当前贷款详情 */
  const loan = computed(() => status.value?.loan ?? null)

  /** 可借款上限（后端下发；未加载时用兜底值） */
  const maxAmount = computed(() => status.value?.max_amount ?? FALLBACK_RULES.maxAmount)

  /** 应付利息（后端按当前时间重算的结果） */
  const accruedInterest = computed(() => status.value?.accrued_interest ?? 0)

  /** 总欠款 = 剩余本金 + 未付利息 */
  const totalDebt = computed(() => status.value?.total_debt ?? 0)

  /** 每期利率（如 0.05 = 5%） */
  const interestRate = computed(() => status.value?.interest_rate ?? FALLBACK_RULES.interestRate)

  /** 计息周期（秒） */
  const interestIntervalS = computed(
    () => status.value?.interest_interval_s ?? FALLBACK_RULES.interestIntervalS,
  )

  /** 大额借款阈值（超过它就必须在 dueSeconds 内还清） */
  const dueThreshold = computed(() => status.value?.due_threshold ?? FALLBACK_RULES.dueThreshold)

  /** 大额借款的还款期限（秒） */
  const dueSeconds = computed(() => status.value?.due_seconds ?? FALLBACK_RULES.dueSeconds)

  /** 是否已逾期（以后端判定为准） */
  const isOverdue = computed(() => status.value?.is_overdue ?? false)

  /**
   * 这笔贷款是否属于「大额」（需要显示倒计时）。
   *
   * 判据用**原始本金 principal** 而不是剩余本金：
   * 期限是在借款那一刻定下的，还款过程中不应该因为「本金还掉一部分了」
   * 就突然不显示倒计时（那会让玩家以为期限消失了）。
   */
  const isLargeLoan = computed(() => {
    const value = loan.value
    if (!value) return false
    return value.principal > dueThreshold.value
  })

  /** 是否显示到期倒计时（大额 + 有期限 + 未还清） */
  const showDueCountdown = computed(
    () => hasLoan.value && loan.value?.due_at != null && secondsLeft.value !== null,
  )

  /** 本地倒计时是否已归零（归零 ≠ 已逾期，见文件头说明） */
  const isCountdownExpired = computed(
    () => secondsLeft.value !== null && secondsLeft.value <= 0,
  )

  /**
   * 还能借多少（0 表示不能借）。
   *
   * ⚠️ 注意「已有未结清贷款时不能借第二笔」这条规则
   *    （后端 LOAN_ALREADY_ACTIVE）。因此这里直接返回 0，
   *    而不是返回 max_amount —— 否则界面会显示「可借 200000」
   *    但一点借款就被拒，属于最难解释的一类体验缺陷。
   */
  const availableToBorrow = computed(() => {
    if (hasLoan.value) return 0
    return maxAmount.value
  })

  /** 当前余额（取用户档案里的实时值） */
  const balance = computed(() => userStore.profile?.balance ?? null)

  // =========================================================================
  // actions：查询
  // =========================================================================

  /**
   * 确保贷款状态已加载（**幂等**，供侧边栏等「常驻组件」在挂载时调用）。
   *
   * ★★ 为什么需要它（这就是 P1-2 的根因）★★
   *   修复前：全仓只有 `LoanForm.vue`（在**弹窗/手机抽屉**里）和写操作后调 `fetchStatus()`。
   *   而侧边栏的 `LoanPanel.vue` **只读 store**，自己从不拉取；
   *   手机端抽屉又在 `Home.vue` 的 `v-if="isMobile"` 里 —— **桌面端（≥1024px）根本不挂载**。
   *   结果：桌面端从头到尾没人调过 `/api/loan/status`，
   *   而 `LoanPanel` 的显示逻辑是 `hasLoan ? 总额 : '0.00'`，
   *   `status` 为 null 时 `hasLoan=false` → 永远显示「当前欠款 0.00 / 应付利息 — / 可借 200,000」。
   *   与此同时 `/profile` 自己单独调了 `getLoanStatus()`，所以那一页是**对的** ——
   *   同一个量两套口径（`docs/09` S8）。
   *
   * 这也是 store 文件头早就写着、却没人实现的约定：
   *   「取值以后端为准……并在这些时机重新同步：· store 初始化 / **页面挂载**」。
   *
   * @param force 忽略缓存强制重拉（如页面重新可见时）
   */
  async function ensureLoaded(force = false): Promise<void> {
    // 游客既没有贷款也没有该接口的权限：不发请求（发出去就是一个 401 噪音源）
    if (!userStore.isLoggedIn) return

    const uid = userStore.profile?.id ?? null
    // 已有「当前账号」的数据 → 直接复用（幂等；并发调用只发一次）
    if (!force && loaded.value && uid !== null && loadedForUserId === uid) return
    if (loadPromise) return loadPromise

    loadPromise = fetchStatus()
      .then(() => {
        // ★ 只在**成功**后记 owner：失败时保持 null，下次还会重试
        if (loaded.value) loadedForUserId = userStore.profile?.id ?? null
      })
      .finally(() => {
        loadPromise = null
      })
    return loadPromise
  }
  /**
   * 拉取贷款状态。
   *
   * 失败不抛：贷款面板在拿不到数据时应显示「—」并允许重试，
   * 而不是让整个页面崩掉（它是侧边栏里的一个附属面板）。
   */
  async function fetchStatus(): Promise<void> {
    loading.value = true
    try {
      const data = await apiGetStatus()
      status.value = data
      loaded.value = true

      // 用后端值**重置**本地倒计时（见文件头说明）
      secondsLeft.value = data.seconds_left ?? null
      syncTimer()
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[loan] 贷款状态加载失败：', error)
    } finally {
      loading.value = false
    }
  }

  // =========================================================================
  // actions：倒计时
  // =========================================================================
  /** 按当前状态决定是否需要跑定时器（没有到期时间就不跑，省得空转） */
  function syncTimer(): void {
    const needed = secondsLeft.value !== null && secondsLeft.value > 0
    if (needed && timer === null) {
      timer = window.setInterval(tick, 1000)
    } else if (!needed) {
      stopTimer()
    }
  }

  function stopTimer(): void {
    if (timer !== null) {
      window.clearInterval(timer)
      timer = null
    }
  }

  function tick(): void {
    if (secondsLeft.value === null) {
      stopTimer()
      return
    }

    const next = secondsLeft.value - 1
    secondsLeft.value = next

    if (next <= 0) {
      // 归零：停表并拉一次**权威值**。
      // 为什么必须拉：本地倒计时可能因休眠/切后台而失准，
      // 是否真的逾期只有后端知道（逾期会触发强制平仓巡检）。
      stopTimer()
      void fetchStatus()
    }
  }

  // =========================================================================
  // actions：写操作
  // =========================================================================
  /**
   * 把响应里带回来的成就推给成就 store（弹 toast）。
   *
   * 为什么响应里的 unlocked 也要处理：成就的 WS 推送可能因断线丢失，
   * 而「解锁了成就却没看到」是很伤体验的事。两路都接，
   * 由 achievement store 内部按 code 去重（见那里说明）。
   */
  function notifyUnlocked(items: LoanUnlockedAchievement[]): void {
    if (items.length === 0) return
    achievementStore.pushUnlocked(
      items.map((item) => ({
        code: item.code,
        name: item.name,
        description: item.description,
      })),
    )
  }

  /**
   * 借款。
   *
   * @returns 成功返回结果；失败返回 null（原因见 lastError）
   */
  async function borrow(amount: number): Promise<LoanBorrowResult | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiBorrow(amount)
      await afterChange()
      notifyUnlocked(result.unlocked)
      return result
    } catch (error) {
      lastError.value = describeLoanError(error, status.value)
      return null
    } finally {
      submitting.value = false
    }
  }

  /**
   * 还款。
   *
   * @returns 成功返回结果；失败返回 null
   */
  async function repay(amount: number): Promise<LoanRepayOut | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await apiRepay(amount)
      await afterChange()
      notifyUnlocked(result.unlocked)
      return result
    } catch (error) {
      lastError.value = describeLoanError(error, status.value)
      return null
    } finally {
      submitting.value = false
    }
  }

  /**
   * 写操作成功后的统一收尾。
   *
   * ★ 为什么用 refreshProfile() 而不是「本地余额 + 借款额」
   *   入账后的余额虽然可以推算（旧余额 + 借款额），但那是**在前端复制
   *   后端的一条业务规则**。一旦以后借款加了手续费或利息预扣，
   *   前端推算就会静默算错 —— 而且错得毫无报错，只是数字不对。
   *   refreshProfile() 拉 /auth/me 拿权威值：代价一次请求，换来绝不会错。
   */
  async function afterChange(): Promise<void> {
    await Promise.all([fetchStatus(), userStore.refreshProfile()])
  }

  /** 清空（登出/切换账号） */
  function reset(): void {
    stopTimer()
    status.value = null
    secondsLeft.value = null
    lastError.value = null
    loaded.value = false
    loadedForUserId = null
    loadPromise = null
  }

  return {
    // state
    status,
    loading,
    submitting,
    lastError,
    secondsLeft,
    loaded,
    // getters
    hasLoan,
    loan,
    maxAmount,
    accruedInterest,
    totalDebt,
    interestRate,
    interestIntervalS,
    dueThreshold,
    dueSeconds,
    isOverdue,
    isLargeLoan,
    showDueCountdown,
    isCountdownExpired,
    availableToBorrow,
    balance,
    // actions
    fetchStatus,
    ensureLoaded,
    borrow,
    repay,
    reset,
  }
})

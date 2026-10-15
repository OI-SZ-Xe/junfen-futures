/**
 * 文件路径: frontend/src/stores/ending.ts
 * 用途: 「本轮结局」画面（EndingModal）的状态与流程。
 *
 * 它解决什么问题
 * ------------------------------------------------------------------
 *   玩家点「重新开始」时，会**先看到本轮结局**（留在实验 / 去布吉 / 上天台），
 *   确认后才真正重置。这样做的理由：
 *     · 重置会抹掉余额、持仓、欠款 —— 结局依据的数据在重置后就不存在了。
 *       先展示、后重置，玩家才看得到「自己这一轮是怎么结束的」。
 *     · 「再来一局」与「先看看」是两个不同的决定，不能用一个确认框糊过去。
 *
 * ★ 关键设计一：结局由**后端**判定，前端只展示
 *   判定树（余额 vs 欠款、还完是否正好归零）的真源在
 *   backend/app/services/liquidation.py。前端若自己算，就成了第二个真源，
 *   后端一改门槛就会出现「弹窗说去布吉、实际是上天台」这类**不报错**的不一致。
 *   所以这里一律调 GET /api/account/outcome 拿结论。
 *
 * ★ 关键设计二：故事文本只在「打开时」随机一次
 *   若用 computed + Math.random()，每次重渲染（倒计时、loading 闪烁）都会
 *   换一句话 —— 玩家会看到文字在跳动。所以随机结果存进 ref，只在 open() 时定。
 *
 * ★ 关键设计三：调用方**不要**自己调 resetAccount
 *   重置入口统一走本 store 的 `requestReset()`，否则会出现
 *   「某处一键重置、没经过结局画面」的旁路（页面一多必然漏改）。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { fetchAccountOutcome } from '@/api/account'
import { usePositionStore } from '@/stores/position'
import type { AccountOutcomeResponse, AccountResetResponse, OutcomeCode } from '@/types/api'
import { STORAGE_KEYS, getItem, setItem } from '@/utils/storage'

// ---------------------------------------------------------------------------
// 结局故事文本
// ---------------------------------------------------------------------------
/**
 * 每类结局多句文案，展示时随机取一句。
 *
 * ⚠️ 文案里的 `{assets}` / `{debt}` 会被替换成玩家的**真实数字** ——
 *    写死金额会立刻出戏（玩家借了多少、亏了多少是他自己的故事）。
 *    取不到数字时整句回退到没有数字的版本。
 */
const STORIES: Record<OutcomeCode, string[]> = {
  rooftop: [
    '你站在鹏城实验的天台上，想起了久留美。她说：只要还有一口气，就要继续赌下去。',
    '风很大。你忽然想起开学第一天，老师在黑板上写下「一分耕耘，一分收获」。',
    '你借了 {debt}，亏光了所有。这一次，没有人会来接你。',
    '天台的门在身后关上了。你终于明白，杠杆放大的是欲望，不是本事。',
  ],
  buji: [
    '你收拾好书包，走出了鹏城实验的校门。布吉中学的操场，听说也不错。',
    '一切归零。没有欠款，也没有钱。至少，你现在是真的干净了。',
    '你把准考证收进抽屉。均分期货教会你的第一件事，是「从头再来」。',
  ],
  stay: [
    '你还留在鹏城实验。口袋里的钱不多，但你还在这里。',
    '你合上了作业本。今天的行情，你看懂了。',
    '班主任从窗外走过，你若无其事地把手机扣在桌上。成绩，还是得自己考。',
  ],
}

/** 结局标题（大字） */
const TITLES: Record<OutcomeCode, string> = {
  rooftop: '上天台',
  buji: '离开鹏城实验',
  stay: '留在深圳实验',
}

/** 结局副标题（一句话说明判定依据，避免玩家困惑「凭什么」） */
const SUBTITLES: Record<OutcomeCode, string> = {
  // ★ 2026-10-15 口径修正：上天台不再只有“资不抵债”一种——
  //   穿仓（资产为负）**即使没有欠款**也直接上天台。
  //   原文案只写了“欠款超过全部资产”，会让「巨额穿仓 + 无欠款」的玩家看不懂。
  rooftop: '资不抵债 —— 资产已经为负，或者欠款超过了全部资产',
  buji: '归零出局 —— 还清欠款后不剩分文',
  stay: '幸存 —— 还清欠款后仍有剩余',
}

export const useEndingStore = defineStore('ending', () => {
  // -------------------------------------------------------------------------
  // 状态
  // -------------------------------------------------------------------------
  /** 画面是否可见 */
  const visible = ref(false)
  /** 正在拉取结局预览 */
  const loading = ref(false)
  /** 后端判定的结局（null = 尚未取到） */
  const outcome = ref<AccountOutcomeResponse | null>(null)
  /** 本次展示的故事文本（★ 只在 open() 时随机一次，见文件头「关键设计二」） */
  const story = ref('')
  /** 本次是否为该结局的**首次**解锁（用于「首次解锁」徽标） */
  const isFirstUnlock = ref(false)
  /** 正在执行重置 */
  const resetting = ref(false)
  /** 重置结果（成功后在画面上展示「你被清掉了什么」） */
  const resetResult = ref<AccountResetResponse | null>(null)

  /** 已解锁过的结局集合 */
  const seen = ref<Record<string, boolean>>(
    getItem<Record<string, boolean>>(STORAGE_KEYS.ENDINGS_SEEN, {}) ?? {},
  )

  // -------------------------------------------------------------------------
  // 派生
  // -------------------------------------------------------------------------
  const code = computed<OutcomeCode | null>(() => outcome.value?.code ?? null)
  const title = computed(() => (code.value ? TITLES[code.value] : ''))
  const subtitle = computed(() => (code.value ? SUBTITLES[code.value] : ''))
  /** 上天台用红底，其余用深色底（用户确认的视觉规则） */
  const isRooftop = computed(() => code.value === 'rooftop')

  /** 该结局是否曾经解锁过（供列表/成就展示） */
  function hasSeen(target: OutcomeCode): boolean {
    return seen.value[target] === true
  }

  // -------------------------------------------------------------------------
  // 内部工具
  // -------------------------------------------------------------------------
  /** 把故事文本里的占位符换成真实数字 */
  function renderStory(template: string): string {
    const assets = outcome.value?.total_assets ?? null
    const debt = outcome.value?.total_debt ?? null
    return template
      .replace('{assets}', assets === null ? '全部家当' : formatMoneyText(assets))
      .replace('{debt}', debt === null ? '一大笔钱' : formatMoneyText(debt))
  }

  /** 轻量金额格式化（避免为了一个数字把 utils/format 的依赖带进来） */
  function formatMoneyText(value: number): string {
    return Math.abs(value).toLocaleString('zh-CN', {
      minimumFractionDigits: 0,
      maximumFractionDigits: 0,
    })
  }

  /** 记录某结局已解锁，返回**本次是否首次** */
  function markSeen(target: OutcomeCode): boolean {
    const first = seen.value[target] !== true
    if (first) {
      seen.value = { ...seen.value, [target]: true }
      setItem(STORAGE_KEYS.ENDINGS_SEEN, seen.value)
    }
    return first
  }

  // -------------------------------------------------------------------------
  // 动作
  // -------------------------------------------------------------------------
  /**
   * 打开结局画面（先拉取本轮结局）。
   *
   * 拉取失败时仍然打开画面并显示「未知」而不是静默不弹 ——
   * 「点了重新开始却什么都没发生」比「提示取不到结局」更让人困惑。
   */
  async function open(): Promise<void> {
    if (visible.value || loading.value) return
    loading.value = true
    resetResult.value = null
    try {
      outcome.value = await fetchAccountOutcome()
      // ★ 随机只在这一次发生（见文件头「关键设计二」）
      const list = STORIES[outcome.value.code]
      const picked = list[Math.floor(Math.random() * list.length)]
      story.value = renderStory(picked)
      isFirstUnlock.value = seen.value[outcome.value.code] !== true
    } catch {
      outcome.value = null
      story.value = '这一轮结束了。'
      isFirstUnlock.value = false
    } finally {
      loading.value = false
      visible.value = true
    }
  }

  /** 关闭画面（「先看看」：不重置，仅关闭） */
  function close(): void {
    visible.value = false
    // 关闭时把「首次解锁」记录落盘：玩家确实看到了这个结局。
    // ⚠️ 返回的「是否首次」这里不用 —— 到这一步徽标已经展示过了，
    //    再改 isFirstUnlock 会导致重开时徽标状态错乱。
    if (code.value) markSeen(code.value)
  }

  /**
   * 执行重置（「再来一局」）。
   *
   * ★ 委派给 positionStore.resetAccount()，**不**自己调接口。
   *   positionStore 那个函数已经做齐了四件事：
   *     调接口 → 同步顶栏余额 → 清本地缓存 → 重拉持仓/规则
   *   若在这里另调一次 api/account.resetAccount，就会出现两条重置路径：
   *   本文件这条会漏掉「清缓存 + 重拉」，重置后界面仍显示旧持仓与负数余额
   *   （不报错，只是数据不对 —— docs/09 那类静默失效）。
   */
  async function reset(): Promise<AccountResetResponse | null> {
    if (resetting.value) return null
    resetting.value = true
    try {
      const positionStore = usePositionStore()
      const result = await positionStore.resetAccount()
      resetResult.value = result
      if (result?.outcome_code) markSeen(result.outcome_code)
      return result
    } finally {
      resetting.value = false
    }
  }

  /**
   * 重置入口（供各页面调用）：先展示结局，再让玩家决定。
   *
   * 若画面已经打开则不重复打开（防连点）。
   */
  async function requestReset(): Promise<void> {
    await open()
  }

  /**
   * 仅记录某结局已解锁（不打开画面）。
   *
   * 用途：RooftopScreen（上天台画面）本身**就是** rooftop 结局的展示，
   * 再弹一次结局画面是重复的。那里调本方法记录解锁即可。
   */
  function recordOutcomeSeen(target: OutcomeCode): boolean {
    return markSeen(target)
  }

  /** 重置到初始状态（供退出登录时清理） */
  function $resetLocal(): void {
    visible.value = false
    loading.value = false
    outcome.value = null
    story.value = ''
    isFirstUnlock.value = false
    resetting.value = false
    resetResult.value = null
  }

  return {
    // state
    visible,
    loading,
    outcome,
    story,
    isFirstUnlock,
    resetting,
    resetResult,
    seen,
    // getters
    code,
    title,
    subtitle,
    isRooftop,
    hasSeen,
    // actions
    open,
    close,
    reset,
    requestReset,
    recordOutcomeSeen,
    $resetLocal,
  }
})

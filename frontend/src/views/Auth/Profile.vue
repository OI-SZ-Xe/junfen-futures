<!--
  文件路径: frontend/src/views/Auth/Profile.vue
  用途: 个人中心 —— 账号信息、战绩统计、成就进度、贷款状态、修改密码、数据导出。

  需求对照
  ------------------------------------------------------------------
   · 用户名、角色、注册时间                    → 账号信息区
   · 余额、累计盈亏、爆仓次数、重置次数        → 战绩区
   · 成就进度（已解锁 N / 总 M）               → 成就区
   · 贷款状态（如有）                          → 贷款区（无贷款时不显示）
   · 修改密码表单（旧密码 + 新密码 + 确认）    → 修改密码区
   · 导出存档 / 下载结算 CSV                   → 数据导出区

  ★★ 五个关键设计决定

  1) ★ **「爆仓次数」必须标注「生涯累计，重置不清零」**
     结算单在账号重置时被**刻意保留**（成就与战绩统计需要），
     因此 `liquidated_count` 是生涯累计。玩家点完「重新开始」会自然地
     期待「战绩也清了」——不标注就会被当成 bug 上报。
     同理「累计盈亏」用的是**盈利榜**的口径（受 `stats_reset_at` 影响，重置后归零），
     与「爆仓次数」（不受影响）**口径不同**。两者放在一起时必须分别说明，
     否则会出现「盈亏归零了但爆仓次数还在」的困惑。

  2) ★★ **修改密码成功后必须换用新令牌**
     `userStore.changePassword()` 内部已经 `saveTokens(新令牌)`。
     这一步不能省：改密码会让改密之前签发的令牌全部失效，
     不换令牌的话下一个请求就 401 —— 用户刚改完密码就被踢到登录页，
     会以为「改密码把账号弄坏了」。

  3) **旧密码错误显示在输入框上，不弹全局 toast**
     后端返回 403 + `INVALID_PASSWORD`（不是 401 —— 调用方是已登录状态）。
     接口层已带 `_silent: true`，这里把错误标在「旧密码」框下方。

  4) **「导出存档」这个词需要诚实处理**
     需求写的是「导出存档按钮（匿名玩家）」。但核对后端后确认：
     **没有存档的导入/导出接口**，也没有任何序列化整个账号的端点。
     因此这里做的是**导出结算单 CSV**（真实存在的数据），
     并明确写出「这不是完整存档」。
     ⚠️ 一个点了没反应、或导出一个空文件的「导出存档」按钮，
        比没有这个按钮更糟。

  5) **重置账号按钮不做成直达**
     重置是破坏性的（清持仓、免债务、余额回 10 万）。
     它的正式入口在「上天台」画面（那个场景下才自然）。
     这里只提供**入口提示 + 当前是否允许**，且要求输入用户名确认 ——
     避免在个人中心里误点。

  ★ 数据来源（四处，都是既有接口，没有新增）
     /auth/me                     账号信息、余额、重置次数
     /leaderboard/profit          累计盈亏（与我名次的权威口径）
     /position/settlements        爆仓次数、结算单（导出用）
     /achievement                 成就进度
     /loan/status                 贷款状态
     /dividend/status             累计分红（顺带展示，分红面板的入口）
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'

import { fetchDividendStatus } from '@/api/dividend'
import { fetchSettlementSummary } from '@/api/account'
import { authApi, changePassword } from '@/api/auth'
import { getAchievements } from '@/api/achievement'
import { getLeaderboard } from '@/api/leaderboard'
import { useEndingStore, useLoanStore, useUserStore } from '@/stores'
import { buildCsv, downloadTextFile, fileStamp } from '@/utils/csv'
import { parseServerTime } from '@/utils/assetCurve'
// ★ 界面偏好（振动反馈开关）+ 能力检测（iOS/桌面浏览器没有 Vibration API）
import { isHapticsSupported, vibrate } from '@/utils/haptics'
import { setBalanceFormat, setHapticsEnabled, setModalVariant, uiPrefs } from '@/utils/prefs'
import {
  POSITION_SIDE_LABELS,
  ROLE_LABELS,
  SETTLEMENT_REASON_LABELS,
  formatBalance,
  formatCompact,
  formatMoney,
  formatPercent,
} from '@/utils/format'
import type {
  AchievementList,
  LeaderboardEntry,
  Settlement,
  SettlementList,
  UserProfile,
} from '@/types/model'

const userStore = useUserStore()

/** 当前用户（store 里的权威值） */
const profile = computed<UserProfile | null>(() => userStore.profile)

// ===========================================================================
// 各区块的数据（并行加载，任一块失败不影响其它块）
// ===========================================================================
const achievements = ref<AchievementList | null>(null)
const settlements = ref<SettlementList | null>(null)
const myProfit = ref<LeaderboardEntry | null>(null)
const dividendReceived = ref<number | null>(null)

/**
 * ★★ 贷款数据**不再自己拉**（2026-10-13，修 P2 #5「倒计时不每秒递减」）。
 *
 * 旧实现的真因（不是“定时器没启动”）：
 *   本页用 `getLoanStatus()` 拿了一个**一次性快照**，
 *   而 `seconds_left` 是服务端算好的**静态值** ——
 *   界面上写着「距应还期限 55 分 53 秒」，但它永远不会变。
 *   （同一页刷三次，三次都是 55 分 53 秒。）
 *
 * 而 `stores/loan.ts` **早就有**一套本地递减的实现（`secondsLeft` + 每秒 tick，
 * 并在归零时拉一次权威值），文件头还写着它为什么这样设计：
 *   「取值以后端为准，**递减在本地做**」（否则每个玩家 1 QPS 去问后端）。
 *
 * 所以修法不是“再加一个 setInterval”（那会变成两套倒计时），而是
 * **改用 store 那一个** —— 顺带把「同一个量两套口径」（侧边栏 vs 本页）也消掉。
 */
const loanStore = useLoanStore()

/** 各块的加载状态（用于骨架/占位，避免显示 0 让人误以为真的是 0） */
const loadingStats = ref(true)

/**
 * 并行加载。
 *
 * ★ 为什么每块单独 catch：这些请求彼此无关（成就是成就、贷款是贷款）。
 *   若用一个 try 包住全部，一块失败会让其它块也显示不出来 ——
 *   而玩家最需要的「余额」信息恰恰来自已经在 store 里的 profile。
 */
async function loadAll(): Promise<void> {
  loadingStats.value = true

  await Promise.all([
    // 累计盈亏（盈利榜里「我」的那一项 —— 与排行榜同一口径）
    // ★ 用 limit: 1：后端会**单独**查「我」的名次（_find_me），
    //   与当前页无关 —— 因此传 1 条就能拿到 me，不必拉整张榜。
    getLeaderboard('profit', { limit: 1 })
      .then((data) => {
        myProfit.value = data.me ?? null
      })
      .catch(() => {
        myProfit.value = null
      }),

    // 结算单汇总（爆仓次数）+ 明细（导出用；这里先取一页，导出时再全量拉）
    fetchSettlementSummary(1)
      .then((data) => {
        settlements.value = data
      })
      .catch(() => {
        settlements.value = null
      }),

    // 成就进度
    getAchievements()
      .then((data) => {
        achievements.value = data
      })
      .catch(() => {
        achievements.value = null
      }),

    // 贷款状态（**交给 store**：它内部是幂等的，且带了本地递减的倒计时）
    // ★ 不再直接调 getLoanStatus() —— 那是“两套口径”的来源
    loanStore.ensureLoaded().catch(() => {
      // store 内部已吞掉并打印错误（贷款面板是附属块，不该让整页失败）
    }),

    // 累计分红（顺带展示；详细面板在 /game/positions 或侧边栏）
    fetchDividendStatus()
      .then((data) => {
        dividendReceived.value = data.mine.received_total
      })
      .catch(() => {
        dividendReceived.value = null
      }),
  ])

  loadingStats.value = false
}

// ===========================================================================
// 展示辅助
// ===========================================================================
/** 注册时间（本地时区） */
const createdAtText = computed(() => {
  const raw = profile.value?.created_at
  if (!raw) return '—'
  const ms = parseServerTime(raw)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
})

/** 角色中文 */
const roleText = computed(() => ROLE_LABELS[userStore.role] ?? userStore.role)

/** 成就进度文案 */
const achievementText = computed(() => {
  const data = achievements.value
  if (!data) return '—'
  return `${data.unlocked_count} / ${data.total}`
})

/** 成就进度百分比（进度条用） */
const achievementPercent = computed(() => {
  const data = achievements.value
  if (!data || data.total === 0) return 0
  return Math.round((data.unlocked_count / data.total) * 100)
})

/** 累计盈亏（盈利榜口径：重置后归零） */
const totalProfit = computed(() => myProfit.value?.value ?? null)

/** 爆仓次数（结算单口径：生涯累计，重置不清零） */
const liquidatedCount = computed(() => settlements.value?.liquidated_count ?? null)

/** 结算单总数 */
const settlementCount = computed(() => settlements.value?.count ?? null)

/** 胜率 */
const winRateText = computed(() => {
  const rate = settlements.value?.win_rate
  if (rate === null || rate === undefined) return '—'
  return `${(rate * 100).toFixed(1)}%`
})

/** 是否已重置过（决定要不要显示「重置次数」这一格） */
const resetCount = computed(() => profile.value?.reset_count ?? 0)

/** 是否有未还清贷款（取自 store —— 与侧边栏同一个真源） */
const hasLoan = computed(() => loanStore.hasLoan)

/** 逾期提示（以后端判定为准，store 透传） */
const isOverdue = computed(() => loanStore.isOverdue)

/**
 * ★ 距应还期限（**每秒递减**）。
 *
 * 取自 store 的本地倒计时（见上面 loanStore 的说明）：
 *   `secondsLeft` 由后端快照初始化，然后每秒减 1；归零时拉一次权威值。
 * ⚠️ 因此模板**不能**再用 `loan.seconds_left` —— 那是静态快照（就是本 bug 的成因）。
 */
const loanSecondsLeft = computed(() => loanStore.secondsLeft)

/** 倒计时文案（分钟 + 秒，负数归零） */
const loanCountdownText = computed(() => {
  const left = loanSecondsLeft.value
  if (left === null || left === undefined) return null
  const safe = Math.max(0, left)
  return { minutes: Math.floor(safe / 60), seconds: safe % 60 }
})

// ===========================================================================
// 修改密码
// ===========================================================================
const pwdForm = reactive({
  oldPassword: '',
  newPassword: '',
  confirmPassword: '',
})

const pwdSubmitting = ref(false)
/** 字段级错误（旧密码错误要标在对应输入框上） */
const pwdErrors = reactive<{ old: string; new: string; confirm: string }>({
  old: '',
  new: '',
  confirm: '',
})

/** 客户端的即时校验（只做能确定判断的项；具体规则仍以后端为准） */
const pwdFormError = computed<string | null>(() => {
  if (!pwdForm.oldPassword) return '请输入当前密码'
  if (!pwdForm.newPassword) return '请输入新密码'
  if (pwdForm.newPassword.length < 6) return '新密码至少 6 位'
  if (new TextEncoder().encode(pwdForm.newPassword).length > 72) {
    return '新密码过长（UTF-8 编码后不得超过 72 字节）'
  }
  if (pwdForm.newPassword !== pwdForm.confirmPassword) return '两次输入的新密码不一致'
  if (pwdForm.newPassword === pwdForm.oldPassword) return '新密码不能与当前密码相同'
  return null
})

function resetPwdErrors(): void {
  pwdErrors.old = ''
  pwdErrors.new = ''
  pwdErrors.confirm = ''
}

async function handleChangePassword(): Promise<void> {
  resetPwdErrors()

  const error = pwdFormError.value
  if (error) {
    ElMessage.warning(error)
    return
  }

  pwdSubmitting.value = true
  try {
    const result = await changePassword({
      old_password: pwdForm.oldPassword,
      new_password: pwdForm.newPassword,
    })

    // ★ 令牌已由 store 换新（见文件头说明 2），这里只需清空表单
    pwdForm.oldPassword = ''
    pwdForm.newPassword = ''
    pwdForm.confirmPassword = ''

    if (result.revoked_others) {
      ElMessage.success('密码已修改，其它设备的登录状态已失效')
    } else {
      // ★ 如实告知（Redis 不可用时的降级）
      ElMessage.warning(result.message)
    }

    // 资料可能变了（last_login 等），刷新一次保持一致
    void userStore.refreshProfile()
  } catch (err) {
    // 旧密码错误 → 标在「旧密码」输入框旁边（不弹全局 toast）
    const fields = authApi.extractFieldErrors(err)
    if (fields.old_password) {
      pwdErrors.old = fields.old_password
    }
    if (fields.new_password) {
      pwdErrors.new = fields.new_password
    }

    const code = (err as { code?: string } | null)?.code
    if (code === 'INVALID_PASSWORD') {
      pwdErrors.old = '旧密码不正确'
    } else if (!pwdErrors.old && !pwdErrors.new) {
      ElMessage.error(authApi.describeAuthError(err))
    }
  } finally {
    pwdSubmitting.value = false
  }
}

// ===========================================================================
// 界面偏好：振动反馈（本轮新增）
// ===========================================================================
/**
 * 当前浏览器是否支持震动。
 *
 * ★ 用 `computed` 而不是 `ref` 在 onMounted 里赋值：
 *   能力检测是**同步且不会变**的（navigator.vibrate 要么在要么不在），
 *   没必要引入一次“挂载后才正确”的渲染。
 *   ⚠️ 不能写成模块级常量：SSR / 测试环境下 `navigator` 可能不同，
 *      放到组件里求值才能拿到当前环境的真实状态。
 */
const hapticsSupported = computed(() => isHapticsSupported())

/**
 * 切换振动开关。
 *
 * ★ 开关打开时**立即试震一下**（如果支持）：
 *   这是 iOS/Android 系统设置里的通行做法 —— 让玩家当场知道“开了会是什么感觉”，
 *   而不是等下一次爆仓才发现。
 * ⚠️ 试震必须在 setHapticsEnabled **之后**调（否则开关还是关的，
 *    vibrate() 会直接返回 false，玩家会觉得“开了没反应”）。
 */
function onToggleHaptics(next: boolean): void {
  setHapticsEnabled(next)
  if (next && isHapticsSupported()) {
    // 短震一下作为反馈（不是那两个“正式场景”，因此直接调 vibrate 而不走 vibrateLiquidation）
    // ⚠️ 静态导入 vibrate，不写动态 import —— 动态/静态混用会触发
    //    Vite 的构建警告（本项目已踩过，见 api/position.ts 文件头说明）。
    vibrate(60)
  }
  ElMessage.success(next ? '已开启振动反馈' : '已关闭振动反馈')
}

/**
 * 设置面板是否展开。
 *
 * ★ 为什么默认展开（而不是折叠）：
 *   彩排后新增了两个偏好，若默认折叠，玩家根本不知道它们存在。
 *   等偏好变多后再考虑默认收起（届时用 localStorage 记住展开态）。
 */
const prefsExpanded = ref(true)

/** 余额格式文案（用于按钮组与提示） */
const BALANCE_FORMAT_OPTIONS = [
  { value: 'number' as const, label: '100,000', hint: '等宽、逗号分隔（默认）' },
  { value: 'wan' as const, label: '10.00万', hint: '简写，窄栏不折行' },
]

/** 弹窗风格选项 */
const MODAL_VARIANT_OPTIONS = [
  { value: 'center' as const, label: '居中卡片', hint: '桌面默认' },
  { value: 'drawer' as const, label: '底部抽屉', hint: '从下方滑入' },
]

/** 切换余额格式（立即生效：所有余额显示点都读同一个偏好） */
function onChangeBalanceFormat(next: 'number' | 'wan'): void {
  setBalanceFormat(next)
  ElMessage.success(next === 'wan' ? '余额改为简写（10.00万）' : '余额改为数字（100,000）')
}

/** 切换弹窗风格 */
function onChangeModalVariant(next: 'center' | 'drawer'): void {
  setModalVariant(next)
  ElMessage.success(next === 'drawer' ? '弹窗改为底部抽屉' : '弹窗改为居中卡片')
}

// ===========================================================================
// 导出结算单 CSV
// ===========================================================================
const exporting = ref(false)

/**
 * 导出结算单（**不是完整存档**，见文件头说明 4）。
 *
 * ★ 分页拉全：后端单页上限 200，因此循环拉直到没有更多。
 *   ⚠️ 必须设上限保护：否则用户在「有几千条记录」的账号上点导出
 *      会把浏览器卡住（每页 200 条循环请求）。这里最多 10 页（2000 条）。
 */
async function handleExport(): Promise<void> {
  exporting.value = true
  const MAX_PAGES = 10
  const PAGE_SIZE = 200

  try {
    const all: Settlement[] = []
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const data = await fetchSettlementSummary(PAGE_SIZE)
      const batch = data.items ?? []
      all.push(...batch)
      if (batch.length < PAGE_SIZE) break
    }

    if (all.length === 0) {
      ElMessage.info('还没有结算记录可以导出')
      return
    }

    const rows = all.map((row) => [
      formatExportTime(row.settled_at),
      row.symbol ?? '',
      row.side ? (POSITION_SIDE_LABELS[row.side] ?? row.side) : '',
      row.quantity ?? '',
      row.open_price ?? '',
      row.close_price ?? '',
      row.pnl ?? '',
      row.fee ?? '',
      row.net_pnl ?? '',
      row.reason ? (SETTLEMENT_REASON_LABELS[row.reason] ?? row.reason) : '',
    ])

    const csv = buildCsv(
      ['结算时间', '合约代码', '方向', '数量', '开仓价', '平仓价', '盈亏', '手续费', '净盈亏', '原因'],
      rows,
    )
    downloadTextFile(`结算单_${fileStamp()}.csv`, csv)

    ElMessage.success(`已导出 ${all.length} 条结算记录`)
  } catch {
    ElMessage.error('导出失败，请稍后重试')
  } finally {
    exporting.value = false
  }
}

/** 导出用的完整时间 */
function formatExportTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return ''
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

// ===========================================================================
// 重置账号（破坏性）
// ===========================================================================
//
// ★ 本步变更：不再在这里直接调 resetAccount，而是交给**结局画面**。
//
//   理由：重置会抹掉余额、持仓、欠款 —— 而「本轮结局」正是依据这些数据判定的。
//   先重置再展示，就只能显示「初始资金 10 万 / 无欠款」→ 结局永远是「留在实验」。
//   所以流程改为：
//     点「重新开始」→ 先拉一次结局（只读）→ 结局画面 →「再来一局」才真正重置
//
//   ⚠️ 原本的「输入用户名确认」保留：它是防误触的最后一道关卡。
//      结局画面只是把确认变得更有一层叙事意义，而不是取代它。
//   ⚠️ 重置入口**只有** stores/ending.ts 一处（避免出现绕过结局画面的旁路）。
const endingStore = useEndingStore()

async function handleReset(): Promise<void> {
  const name = profile.value?.username ?? ''
  try {
    const result = await ElMessageBox.prompt(
      '「重新开始」会立即执行：\n' +
        '· 清空全部持仓（含所有频道）\n' +
        '· 免掉全部欠款与利息\n' +
        '· 余额恢复到 100,000\n' +
        '· 盈利榜重新计算（从此刻开始）\n\n' +
        '会保留：结算单、成交记录、已解锁成就、爆仓次数。\n' +
        '（若账号被运营封禁，则无法重置。）\n\n' +
        `请输入你的用户名「${name}」以确认：`,
      '确认重新开始',
      {
        confirmButtonText: '下一步',
        cancelButtonText: '取消',
        type: 'error',
        inputPlaceholder: name,
        inputValidator: (value: string) =>
          value && value.trim() === name ? true : '输入的用户名不匹配',
        customClass: 'pre-line-message',
      },
    )
    void result
  } catch {
    return // 取消
  }

  // 打开结局画面（它会先拉 GET /api/account/outcome 拿到权威判定）
  await endingStore.requestReset()
}

/**
 * 结局画面关闭后刷新本页数据。
 *
 * ★ 为什么在这里刷新，而不是在结局画面里刷：
 *   两个按钮的结果不同 ——
 *     · 「再来一局」：账号已重置，余额/持仓/统计全变了
 *     · 「先看看」：什么都没发生，刷新也无害
 *   统一在「关闭时」刷一次，比在 store 里分别通知两个入口更简单且不会漏。
 */
watch(
  () => endingStore.visible,
  async (visible, previous) => {
    if (previous && !visible) {
      await userStore.refreshProfile().catch(() => undefined)
      await loadAll()
    }
  },
)

onMounted(async () => {
  await loadAll()
})
</script>

<template>
  <div class="scrollbar-thin h-full overflow-y-auto p-4">
    <div class="mx-auto flex max-w-3xl flex-col gap-4">
      <!-- ================= 标题 ================= -->
      <header class="flex items-center gap-3">
        <span class="text-title-lg">👤</span>
        <div>
          <h1 class="text-title-md text-text-primary">个人中心</h1>
          <p class="text-caption text-text-secondary">
            {{ profile?.username ?? '玩家' }}
            <span v-if="profile?.is_anonymous" class="text-text-disabled">（匿名）</span>
          </p>
        </div>
      </header>

      <!-- ================= 账号信息 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-3 text-title-sm text-text-primary">账号信息</h2>

        <dl class="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4">
          <div>
            <dt class="text-[11px] text-text-disabled">用户名</dt>
            <dd class="truncate-1 text-body text-text-primary">
              {{ profile?.username ?? '—' }}
            </dd>
          </div>
          <div>
            <dt class="text-[11px] text-text-disabled">角色</dt>
            <dd>
              <span
                class="rounded-tag border px-1.5 py-0.5 text-[11px]"
                :class="
                  userStore.isSuperDirector
                    ? 'border-danger/50 text-danger'
                    : userStore.isDirector
                      ? 'border-accent/50 text-accent'
                      : 'border-border text-text-secondary'
                "
              >
                {{ roleText }}
              </span>
            </dd>
          </div>
          <div>
            <dt class="text-[11px] text-text-disabled">注册时间</dt>
            <dd class="num-mono text-caption text-text-secondary">{{ createdAtText }}</dd>
          </div>
          <div>
            <dt class="text-[11px] text-text-disabled">账号 ID</dt>
            <dd class="num-mono text-caption text-text-secondary">#{{ profile?.id ?? '—' }}</dd>
          </div>
        </dl>
      </section>

      <!-- ================= 战绩 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <header class="mb-3 flex items-center justify-between">
          <h2 class="text-title-sm text-text-primary">战绩</h2>
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
            :disabled="loadingStats"
            @click="loadAll"
          >
            {{ loadingStats ? '加载中…' : '刷新' }}
          </button>
        </header>

        <div class="grid grid-cols-2 gap-px overflow-hidden rounded-btn border border-border bg-border sm:grid-cols-4">
          <!-- 余额 -->
          <div class="bg-bg-primary px-3 py-2.5">
            <div class="text-[11px] text-text-secondary">账户余额</div>
            <div
              class="num-mono text-num-md"
              :class="(profile?.balance ?? 0) < 0 ? 'text-danger' : 'text-text-primary'"
            >
              {{ profile ? formatBalance(profile.balance) : '—' }}
            </div>
          </div>

          <!-- 累计盈亏（盈利榜口径） -->
          <div class="bg-bg-primary px-3 py-2.5">
            <div
              class="text-[11px] text-text-secondary"
              title="口径与「盈利榜」一致：账号重置后会从零重新累计"
            >
              累计盈亏
            </div>
            <div
              class="num-mono text-num-md"
              :class="
                totalProfit === null
                  ? 'text-text-disabled'
                  : totalProfit > 0
                    ? 'text-up'
                    : totalProfit < 0
                      ? 'text-down'
                      : 'text-text-secondary'
              "
            >
              {{ totalProfit === null ? '—' : formatCompact(totalProfit) }}
            </div>
            <div class="text-[10px] text-text-disabled">重置后重新累计</div>
          </div>

          <!-- 爆仓次数（生涯累计） -->
          <div class="bg-bg-primary px-3 py-2.5">
            <div
              class="text-[11px] text-text-secondary"
              title="结算单在重置时被刻意保留（成就与战绩统计需要），因此这是生涯累计"
            >
              爆仓次数
            </div>
            <div
              class="num-mono text-num-md"
              :class="(liquidatedCount ?? 0) > 0 ? 'text-danger' : 'text-text-disabled'"
            >
              {{ liquidatedCount === null ? '—' : liquidatedCount }}
            </div>
            <div class="text-[10px] text-text-disabled">生涯累计，重置不清零</div>
          </div>

          <!-- 重置次数 -->
          <div class="bg-bg-primary px-3 py-2.5">
            <div class="text-[11px] text-text-secondary">重新开始</div>
            <div
              class="num-mono text-num-md"
              :class="resetCount > 0 ? 'text-warning' : 'text-text-disabled'"
            >
              {{ resetCount }} 次
            </div>
            <div v-if="resetCount === 0" class="text-[10px] text-text-disabled">还没重置过</div>
          </div>
        </div>

        <!-- 次级统计 -->
        <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-text-disabled">
          <span>
            结算单 <span class="num-mono text-text-secondary">{{ settlementCount ?? '—' }}</span> 笔
          </span>
          <span>
            胜率 <span class="num-mono text-text-secondary">{{ winRateText }}</span>
          </span>
          <span v-if="dividendReceived !== null">
            累计分红
            <span class="num-mono text-text-secondary">{{ formatCompact(dividendReceived) }}</span>
          </span>
        </div>

        <!-- 口径说明（★ 两种「归零」行为不同，必须说清） -->
        <p class="mt-2 text-[10px] leading-relaxed text-text-disabled">
          ⚠️ 注意两个数字的<b>口径不同</b>：「累计盈亏」重置后从零重新累计（与盈利榜一致），
          「爆仓次数」是<b>生涯累计</b>（结算单刻意保留，成就与战绩统计需要）。因此重置后
          会出现「盈亏归零、爆仓次数仍在」——这是设计如此，不是 bug。
        </p>
      </section>

      <!-- ================= 成就进度 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <div class="mb-2 flex items-center justify-between">
          <h2 class="text-title-sm text-text-primary">成就</h2>
          <span class="num-mono text-caption text-text-secondary">{{ achievementText }}</span>
        </div>

        <div class="h-2 w-full overflow-hidden rounded-full bg-bg-tertiary">
          <div
            class="h-full rounded-full bg-accent transition-all"
            :style="{ width: `${achievementPercent}%` }"
          />
        </div>

        <div class="mt-2 flex items-center justify-between">
          <span class="text-[11px] text-text-disabled">
            已解锁 {{ achievementPercent }}%
            <template v-if="achievements && achievements.locked_hidden_count > 0">
              · 还有 {{ achievements.locked_hidden_count }} 个隐藏成就未解锁
            </template>
          </span>
          <router-link
            :to="{ name: 'game-achievements' }"
            class="text-[11px] text-accent hover:underline"
          >
            查看全部 →
          </router-link>
        </div>
      </section>

      <!-- ================= 贷款（有才显示） ================= -->
      <section
        v-if="hasLoan && loanStore.loan"
        class="rounded-card border p-4"
        :class="isOverdue ? 'border-danger/50 bg-danger/5' : 'border-warning/40 bg-warning/5'"
      >
        <header class="mb-2 flex items-center justify-between">
          <h2 class="text-title-sm" :class="isOverdue ? 'text-danger' : 'text-warning'">
            贷款{{ isOverdue ? '（已逾期）' : '' }}
          </h2>
          <router-link
            :to="{ name: 'game-positions' }"
            class="text-[11px] text-accent hover:underline"
          >
            去还款 →
          </router-link>
        </header>

        <dl class="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4">
          <div>
            <dt class="text-[11px] text-text-secondary">剩余本金</dt>
            <dd class="num-mono text-body text-text-primary">
              {{ formatMoney(loanStore.loan.remaining) }}
            </dd>
          </div>
          <div>
            <dt class="text-[11px] text-text-secondary">未付利息</dt>
            <dd class="num-mono text-body text-warning">
              {{ formatMoney(loanStore.accruedInterest) }}
            </dd>
          </div>
          <div>
            <dt class="text-[11px] text-text-secondary">总欠款</dt>
            <dd class="num-mono text-body text-danger">
              {{ formatMoney(loanStore.totalDebt) }}
            </dd>
          </div>
          <!--
            ★ 距应还期限：取自 store 的**本地递减**值（每秒变一次）。
              旧实现用的是快照 `loan.seconds_left` → 永远不动（P2 #5）。
          -->
          <div v-if="loanCountdownText" data-testid="profile-loan-countdown">
            <dt class="text-[11px] text-text-secondary">距应还期限</dt>
            <dd class="num-mono text-body" :class="isOverdue ? 'text-danger' : 'text-text-primary'">
              {{ loanCountdownText.minutes }} 分
              {{ loanCountdownText.seconds }} 秒
            </dd>
          </div>
        </dl>

        <p v-if="isOverdue" class="mt-2 text-[11px] leading-relaxed text-danger">
          已逾期 —— 请尽快在「持仓与账目」里还款。利息按
          {{ formatPercent(loanStore.interestRate) }} /
          {{ loanStore.interestIntervalS }} 秒单利累计。
        </p>
      </section>

      <!-- ================= 修改密码 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-1 text-title-sm text-text-primary">修改密码</h2>
        <p class="mb-3 text-[11px] leading-relaxed text-text-disabled">
          修改成功后，<b class="text-text-secondary">其它设备上的登录状态会立即失效</b>
          （当前设备会自动换用新令牌，不会掉线）。
        </p>

        <div class="flex max-w-md flex-col gap-2.5">
          <!-- 旧密码 -->
          <div class="flex flex-col gap-1">
            <label class="text-caption text-text-secondary" for="pwd-old">当前密码</label>
            <input
              id="pwd-old"
              v-model="pwdForm.oldPassword"
              type="password"
              autocomplete="current-password"
              placeholder="请输入当前密码"
              class="rounded-input border px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
              :class="pwdErrors.old ? 'border-danger bg-danger/5' : 'border-border bg-bg-primary'"
              :disabled="pwdSubmitting"
            />
            <span v-if="pwdErrors.old" class="text-[10px] text-danger">{{ pwdErrors.old }}</span>
          </div>

          <!-- 新密码 -->
          <div class="flex flex-col gap-1">
            <label class="text-caption text-text-secondary" for="pwd-new">新密码</label>
            <input
              id="pwd-new"
              v-model="pwdForm.newPassword"
              type="password"
              autocomplete="new-password"
              placeholder="至少 6 位"
              class="rounded-input border px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
              :class="pwdErrors.new ? 'border-danger bg-danger/5' : 'border-border bg-bg-primary'"
              :disabled="pwdSubmitting"
            />
            <span v-if="pwdErrors.new" class="text-[10px] text-danger">{{ pwdErrors.new }}</span>
          </div>

          <!-- 确认新密码 -->
          <div class="flex flex-col gap-1">
            <label class="text-caption text-text-secondary" for="pwd-confirm">确认新密码</label>
            <input
              id="pwd-confirm"
              v-model="pwdForm.confirmPassword"
              type="password"
              autocomplete="new-password"
              placeholder="再输入一次新密码"
              class="rounded-input border px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
              :class="
                pwdErrors.confirm ||
                (pwdForm.confirmPassword && pwdForm.newPassword !== pwdForm.confirmPassword)
                  ? 'border-danger bg-danger/5'
                  : 'border-border bg-bg-primary'
              "
              :disabled="pwdSubmitting"
              @keyup.enter="handleChangePassword"
            />
            <span
              v-if="pwdForm.confirmPassword && pwdForm.newPassword !== pwdForm.confirmPassword"
              class="text-[10px] text-danger"
            >
              两次输入的新密码不一致
            </span>
          </div>

          <button
            type="button"
            class="self-start rounded-btn bg-accent px-4 py-2 text-caption font-medium text-white transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="pwdSubmitting || !!pwdFormError"
            @click="handleChangePassword"
          >
            {{ pwdSubmitting ? '提交中…' : '确认修改' }}
          </button>
        </div>
      </section>

      <!-- ================= 数据导出 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-1 text-title-sm text-text-primary">数据导出</h2>
        <p class="mb-3 text-[11px] leading-relaxed text-text-disabled">
          导出你的<b class="text-text-secondary">结算单流水</b>（CSV，可直接用 Excel 打开）。
          <!-- ★ 诚实标注：这不是「完整存档」（后端没有存档接口） -->
          <br />
          ⚠️ 这不是完整存档 —— 后端没有提供「导出整个账号」的接口，
          导出的内容只有结算记录（含强平）。最多导出 2000 条。
        </p>

        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="rounded-btn border border-accent/50 px-3 py-1.5 text-caption text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="exporting"
            @click="handleExport"
          >
            {{ exporting ? '导出中…' : '下载结算 CSV' }}
          </button>

          <button
            type="button"
            class="rounded-btn border border-danger/50 px-3 py-1.5 text-caption text-danger transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="endingStore.loading || pwdSubmitting"
            @click="handleReset"
          >
            {{ endingStore.loading ? '加载中…' : '重新开始（重置账号）' }}
          </button>
        </div>

        <p class="mt-2 text-[10px] leading-relaxed text-text-disabled">
          「重新开始」需要输入用户名确认，然后会先展示<b class="text-text-secondary">本轮结局</b>，
          确认后再执行重置。它会清空持仓并免掉欠款，属于破坏性操作。
          （正式入口在「上天台」画面；被运营封禁的账号无法重置。）
        </p>
      </section>

      <!-- ================= 界面偏好（本轮新增） ================= -->
      <!--
        ★★ 为什么放在个人中心而不是单独的设置页
          设置项目前只有「振动反馈」一项，为它开一个页面/路由不值得。
          而个人中心已经是“这台设备上关于我”的页面，语义上是它该在的地方。
          ⚠️ 这些偏好存在**本地**（localStorage，与账号无关）——
             换设备/清浏览器数据后会回到默认值，界面上要如实说明。
      -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <button
          type="button"
          class="flex w-full items-center justify-between gap-2 text-left"
          :aria-expanded="prefsExpanded"
          data-testid="prefs-toggle"
          @click="prefsExpanded = !prefsExpanded"
        >
          <h2 class="text-title-sm text-text-primary">界面偏好</h2>
          <span class="text-[11px] text-text-secondary">
            {{ prefsExpanded ? '收起 ▴' : '展开 ▾' }}
          </span>
        </button>
        <p class="mt-1 text-[11px] leading-relaxed text-text-secondary">
          这些偏好只存在<b class="text-text-primary">本设备</b>，不会跟着账号走。
        </p>

        <div v-show="prefsExpanded" class="mt-4 flex flex-col gap-5">
          <!-- ================= 余额格式（2026-10-13 新增） ================= -->
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="min-w-0">
              <div class="text-caption text-text-primary">余额格式</div>
              <div class="mt-0.5 text-[11px] leading-relaxed text-text-secondary">
                顶栏 / 侧栏 / 账户摘要 / 本页余额都跟着它变（以前是两种写法混用）。
                只影响余额，不影响亏损、贷款这类要逐位对账的金额。
              </div>
            </div>
            <div class="flex shrink-0 gap-1" role="radiogroup" aria-label="余额格式">
              <button
                v-for="opt in BALANCE_FORMAT_OPTIONS"
                :key="opt.value"
                type="button"
                role="radio"
                :aria-checked="uiPrefs.balanceFormat === opt.value"
                :data-testid="`pref-balance-${opt.value}`"
                :title="opt.hint"
                class="num-mono min-h-touch rounded-btn border px-3 text-caption transition-colors"
                :class="
                  uiPrefs.balanceFormat === opt.value
                    ? 'border-accent bg-accent/10 text-accent'
                    : 'border-border text-text-secondary hover:bg-bg-tertiary'
                "
                @click="onChangeBalanceFormat(opt.value)"
              >
                {{ opt.label }}
              </button>
            </div>
          </div>

          <!-- ================= 弹窗风格（2026-10-13 新增） ================= -->
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="min-w-0">
              <div class="text-caption text-text-primary">贷款弹窗风格</div>
              <div class="mt-0.5 text-[11px] leading-relaxed text-text-secondary">
                手机端始终用底部抽屉（窄屏里居中卡片会把表单挤变形）。
              </div>
            </div>
            <div class="flex shrink-0 gap-1" role="radiogroup" aria-label="弹窗风格">
              <button
                v-for="opt in MODAL_VARIANT_OPTIONS"
                :key="opt.value"
                type="button"
                role="radio"
                :aria-checked="uiPrefs.modalVariant === opt.value"
                :data-testid="`pref-modal-${opt.value}`"
                :title="opt.hint"
                class="min-h-touch rounded-btn border px-3 text-caption transition-colors"
                :class="
                  uiPrefs.modalVariant === opt.value
                    ? 'border-accent bg-accent/10 text-accent'
                    : 'border-border text-text-secondary hover:bg-bg-tertiary'
                "
                @click="onChangeModalVariant(opt.value)"
              >
                {{ opt.label }}
              </button>
            </div>
          </div>

          <!-- ================= 振动反馈（原有） ================= -->
          <div class="flex items-center justify-between gap-3">
            <div class="min-w-0">
              <div class="text-caption text-text-primary">振动反馈</div>
              <div class="mt-0.5 text-[11px] leading-relaxed text-text-secondary">
                只在两处触发：<b class="text-text-primary">强平弹窗</b>与
                <b class="text-text-primary">上天台画面</b>。其它场景不震动。
              </div>
            </div>

            <!--
              ★ 用原生 checkbox 而不是组件库的 Switch：
                · 它在手机上无需额外尺寸适配（外面包一层 44px 的 label 即可）；
                · 不增加一个组件库依赖的耦合（本页其余地方也未用 Switch）。
              ★ 整个 label 都是可点区域（≥44px）——在触摸屏上比小方块好点得多。
            -->
            <label
              class="flex min-h-touch shrink-0 cursor-pointer select-none items-center gap-2 rounded-btn px-2"
              :title="!hapticsSupported ? '当前浏览器不支持震动（iPhone 与多数桌面浏览器不支持）' : ''"
            >
              <input
                type="checkbox"
                class="h-6 w-6 cursor-pointer accent-[var(--color-accent)]"
                :checked="uiPrefs.hapticsEnabled"
                :disabled="!hapticsSupported"
                @change="onToggleHaptics(($event.target as HTMLInputElement).checked)"
              />
              <span class="text-caption text-text-secondary">
                {{ uiPrefs.hapticsEnabled ? '已开启' : '已关闭' }}
              </span>
            </label>
          </div>
        </div>

        <!-- 不支持时如实告知（而不是留一个点了也没用的开关） -->
        <p
          v-if="prefsExpanded && !hapticsSupported"
          class="mt-2 rounded-btn border border-border bg-bg-primary/50 px-2 py-1.5 text-[10px] leading-relaxed text-text-secondary"
        >
          当前浏览器不支持震动（iOS Safari 与多数桌面浏览器都没有 Vibration API），
          手机上建议用 Android Chrome / Edge 体验。
        </p>
      </section>
    </div>
  </div>
</template>

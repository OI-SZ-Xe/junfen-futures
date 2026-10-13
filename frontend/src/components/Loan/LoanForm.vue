<!--
  文件路径: frontend/src/components/Loan/LoanForm.vue
  用途: 贷款表单**主体**（概览 + 倒计时 + 借款 + 还款 + 明细 + 规则）——
        不含任何“外壳”（弹窗/抽屉的遮罩与标题栏）。

  ★★ 为什么要拆出这一层（而不是把表单塞进弹窗组件里）
     同一套表单现在有**两个容器**：
       · 桌面：LoanPanel 的「借款 / 还款」按钮 → LoanModal（居中大卡片）
       · 手机：底部导航「贷款」Tab → AppDrawer（底部抽屉）
     如果把表单直接写进 LoanModal，手机端就只能“抽屉里再弹一个弹窗”——
     两层遮罩叠在一起，不仅难看，还会出现「关掉内层后发现外层也关了」的层级 bug。

     拆出 `LoanForm` 后：**表单只有一份**（校验规则、快捷填充、金额口径都在这里），
     弹窗与抽屉各自只负责自己的 chrome。这也避免了“两处各写一遍校验、
     改一处漏一处”的老问题（本项目在别处已经踩过：两份真源必然分叉）。

  ★ 字号与间距为什么整体放大了（本轮需求）
     原面板挤在 200px 宽的侧边栏里，关键数字只有 13~14px，玩家反馈“看不清”。
     现在：
       · 可借额度 / 当前欠款 → **28px 等宽大字**（信息优先级最高）
       · 应付利息 / 应还总额 → 18~20px
       · 标签 12~13px、辅助说明 11~12px
       · 按钮 min-h 44px（Apple HIG 触摸下限）、输入框 h-44px、字号 16px
       16px 还有一层现实意义：**iOS Safari 对 < 16px 的输入框会在聚焦时自动放大页面**，
       放大后布局会错位，玩家得手动缩回去。

  ★ 金额口径（沿用原实现的纪律）
     所有金额取接口响应，**前端不自己算利息**（后端是“按剩余本金重算”，
     见 schemas/loan.py）。前端累加会与还款时的实际扣款不一致。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'

import { useLoanStore, useUserStore } from '@/stores'
import { formatBalance, formatCountdown, formatMoney, formatPercent } from '@/utils/format'
import { parsePositiveNumber, type NumberInputValue } from '@/utils/numberInput'

const props = withDefaults(
  defineProps<{
    /**
     * 布局密度：'lg' 用于弹窗（空间充足），'md' 用于抽屉（略收敛）。
     * 只影响字号与内边距，逻辑完全一致。
     */
    size?: 'md' | 'lg'
  }>(),
  { size: 'lg' },
)

const emit = defineEmits<{
  /** 借到钱 / 还完钱后触发（容器可据此关闭自己，如手机端关掉抽屉） */
  (event: 'done', action: 'borrow' | 'repay'): void
}>()

const loanStore = useLoanStore()
const userStore = useUserStore()

// ===========================================================================
// 字号与控件尺寸映射（一处定义，模板里只用变量，避免满屏 magic number）
// =========================================================================
const isLarge = computed(() => props.size === 'lg')

/**
 * 关键数字（可借额度 / 当前欠款）。
 *
 * ★★ 手机端一律 ≥28px（本轮需求）
 *   实现方式：md 档在**窄屏下**升到 28px（`mobile:` 变体）。
 *   为什么不直接把 md 改成 28px：md 档还用于**桌面**的其它窄容器，
 *   文字放大会导致数字被截断（等宽字体下 200,000.00 需要约 150px）。
 *   ⚠️ 桌面端（≥1024px）字号**完全不变** —— `mobile:` 是 max-width 变体。
 */
const bigNumber = computed(() =>
  isLarge.value ? 'text-[28px]' : 'text-[24px] mobile:text-[28px]',
)

/** 次级数字（利息 / 应还）—— 手机端抬到 20px 保证可读 */
const midNumber = computed(() =>
  isLarge.value ? 'text-[20px]' : 'text-[18px] mobile:text-[20px]',
)

/** 卡片内边距 */
const cardPadding = computed(() => (isLarge.value ? 'p-5' : 'p-4'))

/**
 * 输入框高度。
 *
 * ★★ 手机端必须 ≥48px（本轮需求）
 *   这不只是“好点”的问题：**iOS Safari 对字号 < 16px 的输入框会在聚焦时自动放大页面**，
 *   而放大后布局错位、需要手动缩回。48px 高度 + 16px 字号两者都要。
 * ⚠️ 桌面端保持 h-11（44px）不变，否则弹窗在 560px 宽下会被无谓拉高。
 */
const inputHeight = 'h-11 mobile:h-12'

/**
 * 主按钮高度。
 *
 * ★★ 手机端 ≥56px（本轮需求，比 Apple HIG 的 44px 下限更宽裕）
 *   借款/还款是**不可逆的资金操作**，误触代价高，因此给更大的触摸面积。
 * ⚠️ 桌面端保持 h-11 不变。
 */
const buttonHeight = 'h-11 mobile:h-14'

/** 主按钮最小宽度与字号（手机端加宽，避免“两个字被挤成一行高”） */
const buttonWidth = 'min-w-[104px] mobile:min-w-[120px] mobile:text-[16px]'

// ===========================================================================
// 表单状态
// ===========================================================================
/**
 * 借款金额。
 *
 * ★★ 为什么类型是 `string | number` 而不是 `string`（这是一个真实缺陷的根源）
 *   `<input type="number">` 上的 `v-model` 会被 Vue **自动转成 number**
 *   （见 utils/numberInput.ts 文件头的源码引用）。所以：
 *     · 快捷按钮赋值 `String(x)` → ref 是 string
 *     · 用户**手打**一个数            → ref 变成 number
 *   把类型写成 `ref('')`（string）会让 TS 认为 `.trim()` 合法，
 *   而用户手打时运行期直接抛 TypeError —— 表现在界面上就是「点了没反应」。
 *   ⚠️ 因此：取值一律走 `parseNumberInput()`，不要对这个 ref 用字符串方法。
 */
const borrowInput = ref<NumberInputValue>('')
/** 还款金额（类型与注意点同上） */
const repayInput = ref<NumberInputValue>('')

/** 借款/还款的即时校验提示 */
const borrowHint = ref<string | null>(null)
const repayHint = ref<string | null>(null)
/** 是否显示详细规则说明（默认收起，避免挤占主信息） */
const showRules = ref(false)

// ===========================================================================
// 派生
// ===========================================================================
/** 可借额度（已有贷款时为 0，见 store 说明） */
const available = computed(() => loanStore.availableToBorrow)

/** 借款上限（用于输入框 max 与快捷填充） */
const maxBorrow = computed(() => loanStore.maxAmount)

/** 当前余额（还款能力） */
const balance = computed(() => loanStore.balance)

/** 借款金额解析 */
const borrowAmount = computed<number | null>(() => parseAmount(borrowInput.value))

/** 还款金额解析 */
const repayAmount = computed<number | null>(() => parseAmount(repayInput.value))

/** 可借额度是否已经用完 */
const borrowDisabled = computed(() => available.value <= 0)

/** 是否显示还款区（有贷款才显示） */
const showRepay = computed(() => loanStore.hasLoan)

/** 是否显示借款区（**没有**贷款才显示，见原 LoanPanel 说明 1） */
const showBorrow = computed(() => !loanStore.hasLoan)

/** 倒计时是否剩余不多（≤ 10 分钟时变红，提醒玩家） */
const countdownUrgent = computed(() => {
  const left = loanStore.secondsLeft
  return left !== null && left > 0 && left <= 600
})

/** 倒计时文案 */
const countdownText = computed(() => formatCountdown(loanStore.secondsLeft))

/** 本次借款是否属于大额（用于提交前的二次确认） */
const borrowIsLarge = computed(
  () => borrowAmount.value !== null && borrowAmount.value > loanStore.dueThreshold,
)

/** 借款后若要还清需要多少（本金 + 预估利息）—— 用于大额确认框里警示 */
const largeWarning = computed(() => {
  const seconds = loanStore.dueSeconds
  const minutes = Math.round(seconds / 60)
  return `超过 ${formatMoney(loanStore.dueThreshold)} 属于大额借款，必须在 ${minutes} 分钟内还清，否则会被强制平仓。`
})

// ===========================================================================
// 工具
// ===========================================================================
/**
 * 解析金额输入（统一入口，**同时接受 string 与 number**）。
 *
 * ★★ 为什么不能自己写 `raw.trim()`：
 *   `<input type="number">` 的 v-model 会把值转成 number（见 ref 声明处的说明），
 *   对 number 调 `.trim()` 会抛 TypeError，而这个异常发生在 computed / watcher /
 *   点击处理器里 —— Vue 只打一条 warn，**界面完全没有反应**：
 *   没有错误提示、没有 loading、没有请求。本项目实测踩到过（借款/下单/导演改价三处）。
 *   统一用 parseNumberInput() 后，两种类型都能正确解析，
 *   并且它会把 "100,000" 这类千分位写法也正确当成 100000（而不是被截成 100）。
 */
function parseAmount(raw: unknown): number | null {
  const value = parsePositiveNumber(raw)
  return value
}

/** 金额格式化（千分位 + 两位小数） */
function money(value: number | null): string {
  return value === null ? '—' : formatMoney(value)
}

// ===========================================================================
// 借款
// ===========================================================================
function validateBorrow(): string | null {
  if (borrowDisabled.value) {
    return loanStore.hasLoan ? '已有未结清贷款，请先还清' : '当前无可借额度'
  }
  const amount = borrowAmount.value
  if (amount === null) return '请输入有效的借款金额'

  if (amount > maxBorrow.value) {
    return `超过可借上限 ${money(maxBorrow.value)}`
  }
  return null
}

async function handleBorrow(): Promise<void> {
  // ★★ 整段包 try/catch：**不允许静默失败**
  //   之前这里没有保护 —— 一旦校验或解析抛出异常（本项目真实发生过：
  //   `raw.trim is not a function`），Vue 只会吞掉异常并打一条 warn，
  //   玩家看到的是「点了没反应」：没提示、没 loading、没请求。
  //   现在任何意外都会变成一条可见的错误提示。
  try {
    const problem = validateBorrow()
    if (problem) {
      borrowHint.value = problem
      ElMessage.warning(problem)
      return
    }
    borrowHint.value = null

    const amount = borrowAmount.value
    if (amount === null) {
      // 走到这里说明校验与实际取值不一致 —— 也必须说话，不能默默 return
      const fallback = '请输入有效的借款金额'
      borrowHint.value = fallback
      ElMessage.warning(fallback)
      return
    }

    // 大额借款必须二次确认：它带 1 小时强制还清的压力，逾期直接强平。
    // 直接借出去而不提醒，玩家往往到被强平那一刻才知道有这条规则。
    if (borrowIsLarge.value) {
      try {
        await ElMessageBox.confirm(
        `借款 ${money(amount)}（大额）\n\n${largeWarning.value}\n\n确认借款？`,
        '大额借款提醒',
        {
          confirmButtonText: '确认借款',
          cancelButtonText: '取消',
          type: 'warning',
          // pre-line-message 定义在 assets/styles/global.css（跨组件复用的弹窗样式），
          // 不写在组件 scoped 里 —— ElMessageBox 挂在 body 上，scoped 不会生效。
          customClass: 'pre-line-message',
        },
      )
    } catch {
      return // 取消
    }
  }

    const result = await loanStore.borrow(amount)
    if (!result) {
      // ★ store 失败时必须给出**非空**文案：`?? '借款失败'` 兼容 lastError 为 null 的情况
      const message = loanStore.lastError ?? '借款失败，请稍后重试'
      borrowHint.value = message
      ElMessage.error(message)
      return
    }

    ElMessage.success(`已借入 ${money(amount)}`)
    borrowInput.value = ''
    // 借到钱后预填还款额（玩家多半会想立刻规划怎么还）
    repayInput.value = String(result.total_debt ?? result.principal ?? '')
    emit('done', 'borrow')
  } catch (error) {
    // 意外异常：仍旧要把原因告诉用户，并把细节留在控制台供排查
    // eslint-disable-next-line no-console
    console.error('[loan] 借款时发生未预期的错误：', error)
    const message = '借款失败（界面异常），请刷新页面重试'
    borrowHint.value = message
    ElMessage.error(message)
  }
}

// ===========================================================================
// 还款
// ===========================================================================
function validateRepay(): string | null {
  if (!loanStore.hasLoan) return '当前没有未结清贷款'

  const amount = repayAmount.value
  if (amount === null) return '请输入有效的还款金额'

  // 后端规则：还款金额不得超过应还总额（超出会 LOAN_REPAY_EXCEEDED）。
  // 本地提前拦一道，比让后端报错体验好（也省一次往返）。
  // 用 1e-6 的容差：浮点比较下 50000.0000001 不该被拒。
  if (amount > loanStore.totalDebt + 1e-6) {
    return `超过应还总额 ${money(loanStore.totalDebt)}`
  }

  if (balance.value !== null && amount > balance.value) {
    return `余额不足（可用 ${money(balance.value)}）`
  }
  return null
}

async function handleRepay(): Promise<void> {
  // 同 handleBorrow：不允许静默失败
  try {
    const problem = validateRepay()
    if (problem) {
      repayHint.value = problem
      ElMessage.warning(problem)
      return
    }
    repayHint.value = null

    const amount = repayAmount.value
    if (amount === null) {
      const fallback = '请输入有效的还款金额'
      repayHint.value = fallback
      ElMessage.warning(fallback)
      return
    }

    const result = await loanStore.repay(amount)
    if (!result) {
      const message = loanStore.lastError ?? '还款失败，请稍后重试'
      repayHint.value = message
      ElMessage.error(message)
      return
    }

    ElMessage.success(result.message || '还款成功')
    repayInput.value = ''
    emit('done', 'repay')
  } catch (error) {
    // eslint-disable-next-line no-console
    console.error('[loan] 还款时发生未预期的错误：', error)
    const message = '还款失败（界面异常），请刷新页面重试'
    repayHint.value = message
    ElMessage.error(message)
  }
}

/** 快捷：还清全部（用后端给的总欠款原值，避免手动输入被拒） */
function fillFullRepay(): void {
  repayInput.value = String(loanStore.totalDebt)
}

/** 快捷：还一半本金 */
function fillHalfRepay(): void {
  const half = Math.max(0, loanStore.totalDebt / 2)
  repayInput.value = String(Math.round(half * 100) / 100)
}

/** 快捷：借满额度 */
function fillMaxBorrow(): void {
  borrowInput.value = String(available.value)
}

// ===========================================================================
// 校验提示：输入变化时实时更新（而不是等提交）
// ===========================================================================
watch(borrowInput, () => {
  // 输入过程中只做「超上限」这种确定性提示，空值不报错（会干扰输入）
  const amount = borrowAmount.value
  if (amount !== null && amount > maxBorrow.value) {
    borrowHint.value = `超过可借上限 ${money(maxBorrow.value)}`
  } else {
    borrowHint.value = null
  }
})

watch(repayInput, () => {
  const amount = repayAmount.value
  if (amount === null) {
    repayHint.value = null
    return
  }
  if (amount > loanStore.totalDebt + 1e-6) {
    repayHint.value = `超过应还总额 ${money(loanStore.totalDebt)}`
  } else if (balance.value !== null && amount > balance.value) {
    repayHint.value = `余额不足（可用 ${money(balance.value)}）`
  } else {
    repayHint.value = null
  }
})

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  // 表单出现就拉一次权威状态（含规则参数与剩余期限）
  void loanStore.fetchStatus()
})

/** 登出时清掉输入（避免下一个账号看到上一个人的金额） */
watch(
  () => userStore.isLoggedIn,
  (loggedIn) => {
    if (!loggedIn) {
      borrowInput.value = ''
      repayInput.value = ''
      borrowHint.value = null
      repayHint.value = null
    }
  },
)
</script>

<template>
  <div class="flex flex-col gap-4" :class="cardPadding">
    <!-- ================= 概览：可借额度 / 欠款 / 利息 ================= -->
    <!--
      信息优先级（本轮需求）：
        可借额度 = 我还能借多少 → 最大字
        当前欠款 = 我要还多少   → 最大字 + **红色**（欠钱是风险信号）
        应付利息 = 成本         → 中号字 + 黄色
      三者都是「金额」，一律等宽字体（数字跳动时不左右晃）。
    -->
    <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
      <div class="rounded-card border border-border bg-bg-primary/60 px-3 py-3">
        <div class="text-[13px] text-text-secondary">可借额度</div>
        <div
          class="num-mono mt-0.5"
          :class="[bigNumber, available > 0 ? 'text-text-primary' : 'text-text-disabled']"
          data-testid="loan-available"
        >
          {{ formatMoney(available) }}
        </div>
        <div class="mt-0.5 text-[11px] text-text-disabled">
          上限 <span class="num-mono">{{ money(maxBorrow) }}</span>
        </div>
      </div>

      <div class="rounded-card border border-border bg-bg-primary/60 px-3 py-3">
        <div class="text-[13px] text-text-secondary">当前欠款</div>
        <!-- 欠款用 danger（红）而不是 up（红涨）：这是「风险」语义，不是「涨」的语义。
             两者在本项目里都是红色，但令牌分开，将来调色不会互相牵连。 -->
        <div
          class="num-mono mt-0.5"
          :class="[bigNumber, loanStore.totalDebt > 0 ? 'text-danger' : 'text-text-disabled']"
          data-testid="loan-debt"
        >
          {{ loanStore.hasLoan ? money(loanStore.totalDebt) : '0.00' }}
        </div>
        <div class="mt-0.5 text-[11px] text-text-disabled">
          {{ loanStore.hasLoan ? '本金 + 未付利息' : '当前没有贷款' }}
        </div>
      </div>

      <div class="rounded-card border border-border bg-bg-primary/60 px-3 py-3">
        <div class="text-[13px] text-text-secondary">应付利息</div>
        <div
          class="num-mono mt-0.5"
          :class="[midNumber, loanStore.accruedInterest > 0 ? 'text-warning' : 'text-text-disabled']"
          data-testid="loan-interest"
        >
          {{ loanStore.hasLoan ? money(loanStore.accruedInterest) : '—' }}
        </div>
        <div class="mt-0.5 text-[11px] text-text-disabled">
          每 <span class="num-mono">{{ loanStore.interestIntervalS }}</span> 秒计
          <!-- interestRate 是小数比率（0.05 = 5%）；formatPercent 内部已 ×100（不要再乘） -->
          <span class="num-mono">{{ formatPercent(loanStore.interestRate) }}</span>
        </div>
      </div>
    </div>

    <!-- ================= 大额借款倒计时 ================= -->
    <!--
      只在「大额 + 有期限 + 未还清」时出现。
      用 danger 色 + 明确写出后果（会被强平），因为逾期真的会被强平。
    -->
    <div
      v-if="loanStore.showDueCountdown"
      class="flex flex-col gap-1.5 rounded-card border px-3 py-3"
      :class="
        loanStore.isOverdue || countdownUrgent
          ? 'border-danger/50 bg-danger/10'
          : 'border-warning/40 bg-warning/10'
      "
    >
      <div class="flex items-center justify-between">
        <span
          class="text-[13px] font-medium"
          :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'"
        >
          {{ loanStore.isOverdue ? '贷款已逾期' : '大额借款还款期限' }}
        </span>
        <span
          class="num-mono text-[24px] font-medium"
          :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'"
        >
          {{ loanStore.isOverdue ? '00:00' : countdownText }}
        </span>
      </div>
      <p
        class="text-[12px] leading-relaxed"
        :class="loanStore.isOverdue ? 'text-danger' : 'text-text-secondary'"
      >
        {{
          loanStore.isOverdue
            ? '逾期未还，系统将强制平仓抵债。请立即还款。'
            : `单笔借款超过 ${formatMoney(loanStore.dueThreshold)} 必须在 ${Math.round(
                loanStore.dueSeconds / 60,
              )} 分钟内还清，逾期将被强制平仓。`
        }}
      </p>
    </div>

    <!-- ================= 借款区（未结清时隐藏） ================= -->
    <div v-if="showBorrow" class="flex flex-col gap-2">
      <label
        class="flex items-center justify-between text-[13px] text-text-secondary"
        for="loan-borrow"
      >
        <span>借款金额</span>
        <button
          type="button"
          class="text-[12px] text-accent hover:underline disabled:opacity-40"
          :disabled="borrowDisabled"
          @click="fillMaxBorrow"
        >
          借满
        </button>
      </label>

      <div class="flex items-center gap-3">
        <input
          id="loan-borrow"
          v-model="borrowInput"
          type="number"
          min="0"
          step="1000"
          inputmode="decimal"
          class="num-mono min-w-0 flex-1 rounded-btn border bg-bg-primary px-3 text-[16px] text-text-primary outline-none focus:border-accent"
          :class="[inputHeight, borrowHint ? 'border-danger' : 'border-border']"
          placeholder="0"
          :disabled="loanStore.submitting"
          data-testid="loan-borrow-input"
        />
        <!-- 按钮加宽：等宽 + 最小 44px 高（触摸友好）→ 手机端抬到 56px（本轮需求） -->
        <button
          type="button"
          class="shrink-0 rounded-btn px-5 text-[15px] font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
          :class="[buttonHeight, buttonWidth]"
          style="background-color: var(--color-up)"
          :disabled="loanStore.submitting || borrowDisabled"
          data-testid="loan-borrow-btn"
          @click="handleBorrow"
        >
          {{ loanStore.submitting ? '处理中…' : '借款' }}
        </button>
      </div>

      <p v-if="borrowHint" class="text-[12px] text-danger">{{ borrowHint }}</p>
      <p v-else class="text-[12px] text-text-disabled">
        同时只能有一笔未结清贷款 · 最高可借
        <span class="num-mono">{{ money(maxBorrow) }}</span>
      </p>
    </div>

    <!-- 已有贷款时的说明（替代借款表单） -->
    <p
      v-else
      class="rounded-card border border-border bg-bg-primary/60 px-3 py-2.5 text-[12px] leading-relaxed text-text-secondary"
    >
      当前有未结清贷款，<b>必须先还清才能再借</b>。借款功能会在结清后重新出现。
    </p>

    <!-- ================= 还款区 ================= -->
    <div v-if="showRepay" class="flex flex-col gap-2">
      <label
        class="flex items-center justify-between text-[13px] text-text-secondary"
        for="loan-repay"
      >
        <span>还款金额</span>
        <span class="flex items-center gap-3">
          <button type="button" class="text-[12px] text-accent hover:underline" @click="fillHalfRepay">
            还一半
          </button>
          <button type="button" class="text-[12px] text-accent hover:underline" @click="fillFullRepay">
            全部还清
          </button>
        </span>
      </label>

      <div class="flex items-center gap-3">
        <input
          id="loan-repay"
          v-model="repayInput"
          type="number"
          min="0"
          step="1000"
          inputmode="decimal"
          class="num-mono min-w-0 flex-1 rounded-btn border bg-bg-primary px-3 text-[16px] text-text-primary outline-none focus:border-accent"
          :class="[inputHeight, repayHint ? 'border-danger' : 'border-border']"
          placeholder="0"
          :disabled="loanStore.submitting"
          data-testid="loan-repay-input"
        />
        <button
          type="button"
          class="shrink-0 rounded-btn px-5 text-[15px] font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
          :class="[buttonHeight, buttonWidth]"
          style="background-color: var(--color-down)"
          :disabled="loanStore.submitting"
          data-testid="loan-repay-btn"
          @click="handleRepay"
        >
          {{ loanStore.submitting ? '处理中…' : '还款' }}
        </button>
      </div>

      <p v-if="repayHint" class="text-[12px] text-danger">{{ repayHint }}</p>
      <p v-else class="text-[12px] text-text-disabled">
        先还本金，本金还完利息冻结 · 应还
        <span class="num-mono">{{ money(loanStore.totalDebt) }}</span>
        <template v-if="balance !== null">
          · 余额 <span class="num-mono">{{ formatBalance(balance) }}</span>
        </template>
      </p>

      <!-- 贷款明细：字号整体上调（原先 10px，看不清） -->
      <div
        v-if="loanStore.loan"
        class="flex flex-col gap-1.5 rounded-card border border-border/60 bg-bg-primary/40 px-3 py-2.5 text-[13px]"
      >
        <div class="flex items-center justify-between">
          <span class="text-text-secondary">原始本金</span>
          <span class="num-mono text-text-secondary">{{ money(loanStore.loan.principal) }}</span>
        </div>
        <div class="flex items-center justify-between">
          <span class="text-text-secondary">剩余本金</span>
          <span class="num-mono text-text-primary">{{ money(loanStore.loan.remaining) }}</span>
        </div>
        <div class="flex items-center justify-between">
          <span class="text-text-secondary">未付利息</span>
          <span class="num-mono text-warning">{{ money(loanStore.loan.interest) }}</span>
        </div>
        <div class="flex items-center justify-between">
          <span class="text-text-secondary">借款时间</span>
          <span class="num-mono text-text-disabled">
            {{ loanStore.loan.borrowed_at?.replace('T', ' ').slice(0, 16) ?? '—' }}
          </span>
        </div>
      </div>
    </div>

    <!-- ================= 规则说明（可折叠） ================= -->
    <div class="flex flex-col gap-1.5">
      <button
        type="button"
        class="flex items-center justify-between rounded-btn px-1 py-1 text-[13px] text-text-secondary transition-colors hover:text-text-primary"
        @click="showRules = !showRules"
      >
        <span>贷款规则</span>
        <span class="text-[11px] text-text-disabled">{{ showRules ? '收起 ▲' : '展开 ▼' }}</span>
      </button>

      <ul
        v-if="showRules"
        class="flex flex-col gap-1 rounded-card border border-border bg-bg-primary/40 px-3 py-2.5 text-[12px] leading-relaxed text-text-secondary"
      >
        <li>· 最高借款 {{ formatMoney(loanStore.maxAmount) }}</li>
        <li>
          · 利息 <span class="num-mono">{{ formatPercent(loanStore.interestRate) }}</span>
          / <span class="num-mono">{{ loanStore.interestIntervalS }}</span> 秒（单利）
        </li>
        <li>· 先还本金，本金还完利息冻结（不再增长）</li>
        <li>
          · 单笔超过 {{ formatMoney(loanStore.dueThreshold) }} 属于大额，
          须 {{ Math.round(loanStore.dueSeconds / 60) }} 分钟内还清
        </li>
        <li>· 逾期未还会被强制平仓抵债</li>
        <li>· 同时只能有一笔未结清贷款</li>
      </ul>
    </div>

    <!-- 加载中（首次） -->
    <p v-if="loanStore.loading && !loanStore.loaded" class="text-[12px] text-text-disabled">
      读取贷款状态中…
    </p>
  </div>
</template>

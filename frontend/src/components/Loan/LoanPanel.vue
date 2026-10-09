<!--
  文件路径: frontend/src/components/Loan/LoanPanel.vue
  用途: 贷款面板 —— 可借额度、欠款与利息、借款、还款、大额到期倒计时。

  需求对照
  ------------------------------------------------------------------
   · 显示：可借额度、当前欠款、利息     → 顶部三栏
   · 借款金额输入框 + [借款] 按钮       → 未结清时隐藏（见下）
   · 还款金额输入框 + [还款] 按钮       → 有贷款时显示
   · 大额借款倒计时（> 100000 时显示）  → 见「倒计时」
   · 调 POST /borrow /repay / GET /status → stores/loan.ts

  ★★ 四个关键设计决定

  1) **已有未结清贷款时，借款表单直接隐藏**（而不是显示但禁用）
     后端规则：同一时刻最多一笔未结清贷款（LOAN_ALREADY_ACTIVE）。
     如果显示一个「可借 200000」的表单，玩家填完点提交才被拒 ——
     这是最难解释的体验缺陷。隐藏 + 一句原因说明是最好的处理。
     同时「可借额度」也会显示为 0（在 store 里就返回 0，不是 0 的假象）。

  2) **倒计时只在「大额」时显示**，且判据用**原始本金**而非剩余本金
     规则是「借款超过 due_threshold（默认 10 万）必须 due_seconds（默认 1 小时）内还清」。
     期限在借款那一刻就定下了，因此判据用 principal ——
     若用 remaining，玩家还掉一部分本金后倒计时会神秘消失，
     他会以为「期限没了」，然后被逾期强平。
     阈值与时长都从后端下发（loan_dueThreshold / dueSeconds），不写死。

  3) **逾期是最高优先级的视觉信号**（红底 + 抖动文案）
     逾期会被强制平仓（后端 tasks/loan_task.py 巡检）。
     这比「余额不足」严重得多，因此用 danger 色 + 明确的「会被强平」文案，
     而不是温和的黄色提示。

  4) **还款金额提供「全部还清」快捷按钮**
     手动输入总欠款很容易因小数点差异被拒（LOAN_REPAY_EXCEEDED：
     还款金额不得超过应还总额）。而「还清」是最高频的操作，
     必须一次成功 —— 因此用后端给的总欠款**原值**填入。

  ★ 为什么利息不用前端算
     后端是「按剩余本金重算利息，而不是逐期累加」（见 schemas/loan.py 文件头）。
     前端累加会与还款时的实际扣款不一致 —— 玩家会发现「显示欠 5 万，
     还 5 万却说不够」。所有金额一律取接口响应。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'

import { useLoanStore, useUserStore } from '@/stores'
import { formatCountdown, formatMoney, formatPercent } from '@/utils/format'

const loanStore = useLoanStore()
const userStore = useUserStore()

// ===========================================================================
// 表单状态
// ===========================================================================
/** 借款金额（字符串：允许输入过程中的中间态，如 "1" 或 ""） */
const borrowInput = ref('')
/** 还款金额 */
const repayInput = ref('')

/** 借款/还款的即时校验提示 */
const borrowHint = ref<string | null>(null)
const repayHint = ref<string | null>(null)
/** 是否显示详细规则说明（默认收起，避免侧边栏太满） */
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

/** 是否显示借款区（**没有**贷款才显示，见文件头说明 1） */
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
/** 解析金额输入（非数字或非正数返回 null，避免把空字符串当成 0） */
function parseAmount(raw: string): number | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const value = Number.parseFloat(trimmed)
  if (!Number.isFinite(value) || value <= 0) return null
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
  const problem = validateBorrow()
  if (problem) {
    borrowHint.value = problem
    ElMessage.warning(problem)
    return
  }
  borrowHint.value = null

  const amount = borrowAmount.value
  if (amount === null) return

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
    borrowHint.value = loanStore.lastError
    ElMessage.error(loanStore.lastError ?? '借款失败')
    return
  }

  ElMessage.success(`已借入 ${money(amount)}`)
  borrowInput.value = ''
  // 借到钱后预填还款额（玩家多半会想立刻规划怎么还）
  repayInput.value = String(result.total_debt ?? result.principal ?? '')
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
  const problem = validateRepay()
  if (problem) {
    repayHint.value = problem
    ElMessage.warning(problem)
    return
  }
  repayHint.value = null

  const amount = repayAmount.value
  if (amount === null) return

  const result = await loanStore.repay(amount)
  if (!result) {
    repayHint.value = loanStore.lastError
    ElMessage.error(loanStore.lastError ?? '还款失败')
    return
  }

  ElMessage.success(result.message || '还款成功')
  repayInput.value = ''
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
  // 面板一出现就拉一次权威状态（含规则参数与剩余期限）
  void loanStore.fetchStatus()
})

/** 登出时清掉面板内的输入（避免下一个账号看到上一个人的金额） */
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
  <section class="flex flex-col rounded-card border border-border bg-bg-secondary">
    <!-- ================= 头部 ================= -->
    <header class="flex shrink-0 items-center justify-between border-b border-border px-3 py-2">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">贷款</h3>
        <!-- 逾期状态徽标：最高优先级 -->
        <span
          v-if="loanStore.isOverdue"
          class="rounded-tag border border-danger/50 bg-danger/15 px-1.5 py-0.5 text-[10px] font-medium text-danger"
        >
          已逾期
        </span>
      </div>
      <button
        type="button"
        class="rounded-btn px-1.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        :title="showRules ? '收起规则说明' : '展开规则说明'"
        @click="showRules = !showRules"
      >
        {{ showRules ? '收起' : '规则' }}
      </button>
    </header>

    <div class="flex flex-col gap-3 p-3">
      <!-- ================= 概览：可借额度 / 欠款 / 利息 ================= -->
      <div class="grid grid-cols-3 gap-px overflow-hidden rounded-btn border border-border bg-border">
        <div class="bg-bg-primary px-2 py-1.5">
          <div class="text-[10px] text-text-secondary">可借额度</div>
          <div
            class="num-mono text-num-sm"
            :class="available > 0 ? 'text-text-primary' : 'text-text-disabled'"
          >
            {{ formatMoney(available) }}
          </div>
        </div>
        <div class="bg-bg-primary px-2 py-1.5">
          <div class="text-[10px] text-text-secondary">当前欠款</div>
          <div
            class="num-mono text-num-sm"
            :class="loanStore.totalDebt > 0 ? 'text-up' : 'text-text-disabled'"
          >
            {{ loanStore.hasLoan ? money(loanStore.totalDebt) : '无' }}
          </div>
        </div>
        <div class="bg-bg-primary px-2 py-1.5">
          <div class="text-[10px] text-text-secondary">应付利息</div>
          <div
            class="num-mono text-num-sm"
            :class="loanStore.accruedInterest > 0 ? 'text-warning' : 'text-text-disabled'"
          >
            {{ loanStore.hasLoan ? money(loanStore.accruedInterest) : '—' }}
          </div>
        </div>
      </div>

      <!-- ================= 大额借款倒计时 ================= -->
      <!--
        只在「大额 + 有期限 + 未还清」时出现（见文件头说明 2）。
        用 danger 色 + 明确写出后果（会被强平），因为逾期真的会被强平。
      -->
      <div
        v-if="loanStore.showDueCountdown"
        class="flex flex-col gap-1 rounded-btn border px-2 py-1.5"
        :class="
          loanStore.isOverdue || countdownUrgent
            ? 'border-danger/50 bg-danger/10'
            : 'border-warning/40 bg-warning/10'
        "
      >
        <div class="flex items-center justify-between">
          <span class="text-[11px]" :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'">
            {{ loanStore.isOverdue ? '贷款已逾期' : '大额借款还款期限' }}
          </span>
          <span
            class="num-mono text-num-sm font-medium"
            :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'"
          >
            {{ loanStore.isOverdue ? '00:00' : countdownText }}
          </span>
        </div>
        <p
          class="text-[10px] leading-relaxed"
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

      <!-- ================= 借款区（未结清时隐藏，见文件头说明 1） ================= -->
      <div v-if="showBorrow" class="flex flex-col gap-1.5">
        <label class="flex items-center justify-between text-caption text-text-secondary" for="loan-borrow">
          <span>借款金额</span>
          <button
            type="button"
            class="text-[10px] text-accent hover:underline disabled:opacity-40"
            :disabled="borrowDisabled"
            @click="fillMaxBorrow"
          >
            借满
          </button>
        </label>

        <div class="flex items-center gap-2">
          <input
            id="loan-borrow"
            v-model="borrowInput"
            type="number"
            min="0"
            step="1000"
            inputmode="decimal"
            class="num-mono min-w-0 flex-1 rounded-btn border bg-bg-primary px-2 py-1.5 text-body text-text-primary outline-none focus:border-accent"
            :class="borrowHint ? 'border-danger' : 'border-border'"
            placeholder="0"
            :disabled="loanStore.submitting"
          />
          <button
            type="button"
            class="shrink-0 rounded-btn px-3 py-1.5 text-caption font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
            style="background-color: var(--color-up)"
            :disabled="loanStore.submitting || borrowDisabled"
            @click="handleBorrow"
          >
            {{ loanStore.submitting ? '处理中…' : '借款' }}
          </button>
        </div>

        <p v-if="borrowHint" class="text-[11px] text-danger">{{ borrowHint }}</p>
        <p v-else class="text-[10px] text-text-disabled">
          上限 <span class="num-mono">{{ money(maxBorrow) }}</span>
          · 每 <span class="num-mono">{{ loanStore.interestIntervalS }}</span> 秒计息
          <!-- interestRate 是小数比率（0.05 = 5%）；formatPercent 内部已 ×100（不要再乘） -->
          <span class="num-mono">{{ formatPercent(loanStore.interestRate) }}</span>
          · 同时只能有一笔未结清贷款
        </p>
      </div>

      <!-- 已有贷款时的说明（替代借款表单） -->
      <p
        v-else
        class="rounded-btn border border-border bg-bg-primary/60 px-2 py-1.5 text-[10px] leading-relaxed text-text-secondary"
      >
        当前有未结清贷款，<b>必须先还清才能再借</b>。
        借款功能会在结清后重新出现。
      </p>

      <!-- ================= 还款区 ================= -->
      <div v-if="showRepay" class="flex flex-col gap-1.5">
        <label
          class="flex items-center justify-between text-caption text-text-secondary"
          for="loan-repay"
        >
          <span>还款金额</span>
          <span class="flex items-center gap-1.5">
            <button
              type="button"
              class="text-[10px] text-accent hover:underline"
              @click="fillHalfRepay"
            >
              还一半
            </button>
            <button
              type="button"
              class="text-[10px] text-accent hover:underline"
              @click="fillFullRepay"
            >
              全部还清
            </button>
          </span>
        </label>

        <div class="flex items-center gap-2">
          <input
            id="loan-repay"
            v-model="repayInput"
            type="number"
            min="0"
            step="1000"
            inputmode="decimal"
            class="num-mono min-w-0 flex-1 rounded-btn border bg-bg-primary px-2 py-1.5 text-body text-text-primary outline-none focus:border-accent"
            :class="repayHint ? 'border-danger' : 'border-border'"
            placeholder="0"
            :disabled="loanStore.submitting"
          />
          <button
            type="button"
            class="shrink-0 rounded-btn px-3 py-1.5 text-caption font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
            style="background-color: var(--color-down)"
            :disabled="loanStore.submitting"
            @click="handleRepay"
          >
            {{ loanStore.submitting ? '处理中…' : '还款' }}
          </button>
        </div>

        <p v-if="repayHint" class="text-[11px] text-danger">{{ repayHint }}</p>
        <p v-else class="text-[10px] text-text-disabled">
          先还本金，本金还完利息冻结 · 应还
          <span class="num-mono">{{ money(loanStore.totalDebt) }}</span>
          <template v-if="balance !== null">
            · 余额 <span class="num-mono">{{ money(balance) }}</span>
          </template>
        </p>

        <!-- 贷款明细 -->
        <div
          v-if="loanStore.loan"
          class="flex flex-col gap-0.5 rounded-btn border border-border/60 bg-bg-primary/40 px-2 py-1.5 text-[10px]"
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
      <ul
        v-if="showRules"
        class="flex flex-col gap-0.5 rounded-btn border border-border bg-bg-primary/40 px-2 py-1.5 text-[10px] leading-relaxed text-text-secondary"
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

      <!-- 加载中（首次） -->
      <p v-if="loanStore.loading && !loanStore.loaded" class="text-[11px] text-text-disabled">
        读取贷款状态中…
      </p>
    </div>
  </section>
</template>

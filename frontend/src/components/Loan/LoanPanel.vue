<!--
  文件路径: frontend/src/components/Loan/LoanPanel.vue
  用途: 侧边栏的**贷款概览卡** —— 显示三个关键数字 + 一个按钮，点开后进 LoanModal。

  ★★ 本轮为什么把它从「表单」改成「概览卡 + 弹窗」（需求：贷款界面太小看不清）

   旧形态：整个表单（概览三格 + 输入框 + 按钮 + 明细 + 规则）全塞进 200px 宽的侧栏，
   结果每个元素都被迫缩到 10~13px，输入框与按钮窄得不好点。

   新形态（综合判断后选的方案）：
     · **侧栏只放最该常驻可见的三条信息**：可借额度 / 当前欠款 / 应付利息，
       字号放大到 16~20px（欠款用红色，一眼能看到“我欠钱了”）；
     · 完整的借款/还款表单放进 **LoanModal**（桌面居中大卡片、手机底部抽屉），
       数字做到 28px、按钮 44px 高；
     · 大额/逾期的**倒计时仍留在卡片上** —— 它是有时限的压力信号，
       藏在弹窗里就等于没有（玩家不会为了看倒计时去点开弹窗）。

   ★ 与“把侧栏加宽到 320~360px”相比的取舍：
     那样会把交易区（K 线图）压窄 120~160px，而贷款是**低频**操作、看盘是高频；
     低频操作占用常驻布局不划算。弹窗方案下，侧栏反而能空出空间给导航与余额。

   ★ 表单只有一份：真正的内容在 `LoanForm.vue`，弹窗与手机抽屉共用它，
     本组件不重复任何校验逻辑（避免两份真源分叉）。
-->

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import LoanModal from './LoanModal.vue'

import { useLoanStore } from '@/stores'
import { formatCountdown, formatMoney, formatPercent } from '@/utils/format'

const loanStore = useLoanStore()

/** 弹窗开关 */
const modalOpen = ref(false)

/**
 * ★★ 挂载时主动拉一次贷款状态（P1-2 修复）。
 *
 * 修复前本组件**只读 store、自己从不拉取**，而唯一会拉取的 `LoanForm`
 * 住在弹窗/手机抽屉里（桌面端根本不挂载）——
 * 于是侧边栏永远显示「当前欠款 0.00 / 应付利息 — / 可借 200,000」。
 * `ensureLoaded()` 是幂等的（同账号只发一次），所以本组件与弹窗同时存在也不会重复请求。
 */
onMounted(() => {
  void loanStore.ensureLoaded()
})

/** 主按钮文案：有欠款 → 还款；否则 → 借款 */
const actionLabel = computed(() => (loanStore.hasLoan ? '还款 / 管理' : '借款'))

/** 倒计时文案 */
const countdownText = computed(() => formatCountdown(loanStore.secondsLeft))

/** 倒计时是否紧迫（≤10 分钟） */
const countdownUrgent = computed(() => {
  const left = loanStore.secondsLeft
  return left !== null && left > 0 && left <= 600
})

function openModal(): void {
  modalOpen.value = true
}

/**
 * 三个数字的显示口径（**都是同一个三态**：未加载 → —；无贷款 → 0.00 / —；有贷款 → 真实值）。
 *
 * ★★ 为什么要显式区分「未加载」与「无贷款」：
 *   旧写法是 `hasLoan ? 金额 : '0.00'`。当 `status` 还没拉回来时 `hasLoan=false`，
 *   界面会**先闪一个「当前欠款 0.00」**，然后才变成真实值。
 *   而 P1-2 报的就是“侧边栏永远显示 0” —— 那种“看起来像没事”的 0
 *   正是本系统最怕的一类显示（玩家会以为自己没欠钱）。
 *   「—」在语义上是「还不知道」，不会骗人（与本项目其它面板的约定一致）。
 */
const debtText = computed(() => {
  if (!loanStore.loaded) return '—'
  return loanStore.hasLoan ? formatMoney(loanStore.totalDebt) : '0.00'
})

const interestText = computed(() => {
  if (!loanStore.loaded) return '—'
  return loanStore.hasLoan ? formatMoney(loanStore.accruedInterest) : '—'
})
</script>

<template>
  <section class="flex flex-col gap-2 rounded-card border border-border bg-bg-secondary p-2.5">
    <!-- ================= 头部 ================= -->
    <header class="flex items-center justify-between">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">贷款</h3>
        <!-- 逾期状态徽标：最高优先级的信号 -->
        <span
          v-if="loanStore.isOverdue"
          class="rounded-tag border border-danger/50 bg-danger/15 px-1.5 py-0.5 text-[10px] font-medium text-danger"
        >
          已逾期
        </span>
        <span
          v-else-if="loanStore.hasLoan"
          class="rounded-tag border border-up/40 bg-up/10 px-1.5 py-0.5 text-[10px] text-up"
        >
          有欠款
        </span>
      </div>
    </header>

    <!-- ================= 关键数字（字号放大，信息优先级） ================= -->
    <div class="flex flex-col gap-1.5">
      <div class="flex items-baseline justify-between gap-2">
        <span class="shrink-0 text-[12px] text-text-secondary">可借额度</span>
        <span
          class="num-mono truncate-1 text-[18px]"
          :class="loanStore.availableToBorrow > 0 ? 'text-text-primary' : 'text-text-disabled'"
        >
          {{ loanStore.loaded ? formatMoney(loanStore.availableToBorrow) : '—' }}
        </span>
      </div>

      <div class="flex items-baseline justify-between gap-2">
        <span class="shrink-0 text-[12px] text-text-secondary">当前欠款</span>
        <!-- 红色 = 风险信号（用 danger 而不是 up：语义不同，将来调色不互相牵连） -->
        <span
          class="num-mono truncate-1 text-[20px] font-medium"
          :class="loanStore.totalDebt > 0 ? 'text-danger' : 'text-text-disabled'"
        >
          {{ debtText }}
        </span>
      </div>

      <div class="flex items-baseline justify-between gap-2">
        <span class="shrink-0 text-[12px] text-text-secondary">应付利息</span>
        <span
          class="num-mono truncate-1 text-[15px]"
          :class="loanStore.accruedInterest > 0 ? 'text-warning' : 'text-text-disabled'"
        >
          {{ interestText }}
        </span>
      </div>
    </div>

    <!-- ================= 大额 / 逾期倒计时（不藏进弹窗，见文件头说明） ================= -->
    <div
      v-if="loanStore.showDueCountdown"
      class="flex flex-col gap-0.5 rounded-btn border px-2 py-1.5"
      :class="
        loanStore.isOverdue || countdownUrgent
          ? 'border-danger/50 bg-danger/10'
          : 'border-warning/40 bg-warning/10'
      "
    >
      <div class="flex items-center justify-between gap-2">
        <span class="text-[11px]" :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'">
          {{ loanStore.isOverdue ? '已逾期' : '还款期限' }}
        </span>
        <span
          class="num-mono text-[18px] font-medium"
          :class="loanStore.isOverdue ? 'text-danger' : 'text-warning'"
        >
          {{ loanStore.isOverdue ? '00:00' : countdownText }}
        </span>
      </div>
      <span
        class="text-[10px] leading-relaxed"
        :class="loanStore.isOverdue ? 'text-danger' : 'text-text-disabled'"
      >
        {{ loanStore.isOverdue ? '将被强制平仓，请立即还款' : '逾期未还将被强制平仓' }}
      </span>
    </div>

    <!-- ================= 主按钮（加宽、加高） ================= -->
    <button
      type="button"
      class="h-10 w-full rounded-btn text-[14px] font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
      :style="{
        backgroundColor: loanStore.hasLoan
          ? 'var(--color-down-solid)'
          : 'var(--color-up-solid)',
      }"
      :disabled="loanStore.submitting"
      :title="loanStore.hasLoan ? '打开贷款管理（还款）' : '打开贷款管理（借款）'"
      @click="openModal"
    >
      {{ actionLabel }}
    </button>

    <!--
      ★ 按钮底色用 -solid 令牌（不是 --color-up/--color-down）：
        后两者是“深底上的文字色”，配白字时对比度不足（实测 3.35:1 / 2.54:1），
        浅色主题下会出现“白字压在淡色底上看不见”的历史 bug（docs/08 A88）。
    -->
    <p v-if="!loanStore.hasLoan" class="text-[10px] leading-relaxed text-text-disabled">
      最高可借 <span class="num-mono">{{ formatMoney(loanStore.maxAmount) }}</span>
      · 每 <span class="num-mono">{{ loanStore.interestIntervalS }}</span> 秒计息
      <!-- ⚠️ 利率取后端下发的值，**不要写死 5%**：它可用环境变量调，写死会静默说谎 -->
      <span class="num-mono">{{ formatPercent(loanStore.interestRate) }}</span>
    </p>

    <!-- 弹窗（Teleport 到 body，不会被侧栏的 overflow 裁掉） -->
    <LoanModal v-model="modalOpen" />
  </section>
</template>

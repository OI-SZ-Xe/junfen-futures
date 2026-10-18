<!--
  文件路径: frontend/src/views/Strategy/StrategyPanel.vue
  用途: 策略运行面板 —— 状态、AI 自述、池子余额构成、操作按钮、策略仓、AI 分析日志。

  ★★ 这个页面最重要的三件事（按重要性排序）
    1) **池子余额的构成必须能对账**
       面板显示：入金 − AI 消耗 + 交易盈亏 − 占用保证金 = 池子余额。
       这五项全部来自后端（见 schemas/strategy.py 的 StrategyIncomeSummary）；
       若前端自己从别处拼数字，"校验"就变成恒等式 —— 永远相等，等于没校验。
    2) **策略仓必须标出来**
       它们在持仓页有单独分组，且**不能手动平仓**。面板这里也要显示，
       否则玩家会去持仓页找、然后发现平仓按钮没了。
    3) **AI 自述是装饰，不是状态**
       它是本地每 10 秒换一句的文案（需求要求），不是 AI 的真实判断。
       真实判断在下面的日志里。因此它用斜体 + 次要色，并且旁边写明"风格化自述"。

  ★ 为什么不用轮询
    每 10 秒轮询详情在手机上会明显发热，而且多人低配环境会放大后端压力。
    本页只在**进入页面 / 手动操作 / WS 通知**时刷新（WS 见 stores/game）。
    "看起来在动"由本地定时器承担（AI 自述那句话）。

  ★★ 状态 → 按钮的映射（最容易做错的地方）
    · idle                  → [启动]（需池子够）、[入金]、[出金]
    · running               → [暂停]、[停止]、[入金]、[出金]
    · paused                → [恢复]、[停止]、[入金]、[出金]
    · insufficient_funds    → [恢复]（★ 但必须先入金；否则点了还是报错）
    · stopped               → [出金]（★ 只要池子还有钱就必须给：否则钱永久卡死，见 canWithdraw）
    · liquidated            → 无操作（池子已被清零，没有钱可取）

    ★★★ “终态没有按钮”曾经是个真缺陷（2026-10-18，A298）
      旧写法把出金也写成 `v-if="!isTerminal"` —— 策略一停止，出金入口就消失。
      而后端 `withdraw` **并不拒绝已停止的策略**（只拒绝“还有持仓”），
      钱是可以取出来的，只是前端把入口藏了 → 剩余算力永久卡在策略里。
      ⇒ 界面隐藏一个后端允许的操作，与“后端缺少一个界面需要的字段”同属
         “职责划分错了位置”（同 A298 的主因）。
    出金只要池子里有钱就显示（含**已停止**），但有持仓时后端会拒绝 —— 前端不自己藏，
    因为"为什么不能出金"这件事必须让玩家看到原因（提示里会说"等 AI 平仓"）。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import PasswordConfirm from '@/components/Strategy/PasswordConfirm.vue'
import { useStrategyStore } from '@/stores'
import type { StrategyStatus } from '@/types/strategy'
import { formatMoney, formatSigned, formatTime } from '@/utils/format'
import {
  AI_SELF_TALK,
  AI_SELF_TALK_INTERVAL_MS,
  paramLabel,
  statusMeta,
} from '@/utils/strategyLabels'

const route = useRoute()
const router = useRouter()
const store = useStrategyStore()

/** 策略 ID（来自路由参数） */
const strategyId = computed(() => Number(route.params.id))

/** 密码弹窗的用途（null = 关闭） */
const dialog = ref<'deposit' | 'withdraw' | null>(null)
/** 入金/出金金额 */
const amount = ref<number>(100)

// ===========================================================================
// AI 状态自述（本地循环，每 10 秒一句）
// ===========================================================================
/** 当前显示第几句 */
const talkIndex = ref(0)
let talkTimer: ReturnType<typeof setInterval> | null = null

/**
 * 只在 running 时切换自述。
 *
 * ★ 为什么不一直切：暂停/停止时还在说"我正准备出手"是在骗人 ——
 *   而这块文案的存在意义恰恰是让玩家感到"AI 在思考"。
 *   状态不对时它必须安静。
 */
function syncTalkTimer(): void {
  const running = store.strategy?.status === 'running'
  if (running && talkTimer === null) {
    talkTimer = setInterval(() => {
      talkIndex.value = (talkIndex.value + 1) % AI_SELF_TALK.length
    }, AI_SELF_TALK_INTERVAL_MS)
  } else if (!running && talkTimer !== null) {
    clearInterval(talkTimer)
    talkTimer = null
  }
}

const currentTalk = computed(() => AI_SELF_TALK[talkIndex.value] ?? AI_SELF_TALK[0])

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  void store.fetchDetail(strategyId.value).then(() => {
    if (store.strategy) void store.fetchLogs(strategyId.value, 100)
    syncTalkTimer()
  })
  // 市场也要拉：返回按钮 / 状态徽标要用它（以及卡片按钮的禁用状态）
  if (store.market.length === 0) void store.fetchMarket()
})

onBeforeUnmount(() => {
  if (talkTimer !== null) {
    clearInterval(talkTimer)
    talkTimer = null
  }
  // ★ 清空详情：否则进下一条策略时会先闪一眼上一条的数据
  store.resetCurrent()
})

// ===========================================================================
// 派生状态
// ===========================================================================
const strategy = computed(() => store.strategy)
const status = computed<StrategyStatus>(() => strategy.value?.status ?? 'idle')
const meta = computed(() => statusMeta(status.value))
const isTerminal = computed(
  () => status.value === 'stopped' || status.value === 'liquidated',
)

/** 是否有策略仓（后端给了 snapshot，但这里用占用保证金更可靠） */
const hasPosition = computed(() => (strategy.value?.occupied_margin ?? 0) > 0)

/** 池子余额（没有 income 时按策略对象上的值兜底） */
const poolBalance = computed(
  () => store.income?.pool_balance ?? strategy.value?.margin_pool ?? 0,
)

/**
 * 是否显示「出金」。
 *
 * ★★ 为什么终态（stopped / liquidated）也要显示（2026-10-18，A298 同轮）
 *   旧写法是 `v-if="!isTerminal"` —— 策略一旦停止，出金按钮就消失。
 *   但后端的 `withdraw` **并不拒绝已停止的策略**（它只拒绝“还有持仓”）：
 *   钱确实能取出来，只是前端把入口藏了。后果是停止后池子里的
 *   剩余算力**永久卡在策略里**，玩家没有任何界面可以取回。
 *
 *   所以判据改成“池子里还有钱就能取”：
 *     · 运行/暂停 → 显示（即使有持仓也能点，由后端告诉原因）
 *     · 已停止且池子有余额 → 显示（把剩下的钱取回主账户）
 *     · 已爆仓（池子已被清零）→ 不显示（没有钱可取，不制造多余按钮）
 */
const canWithdraw = computed(() => !isTerminal.value || poolBalance.value > 0)

/** 参数展示（key → 值，中文标签来自本地兜底表，值与后端一致） */
const paramRows = computed<Array<{ key: string; label: string; value: number }>>(() => {
  const params = strategy.value?.params ?? {}
  return Object.entries(params).map(([key, value]) => ({
    key,
    label: paramLabel(key),
    value: Number(value),
  }))
})

// ===========================================================================
// 操作
// ===========================================================================
/** 打开入金/出金弹窗 */
function openDialog(kind: 'deposit' | 'withdraw'): void {
  store.clearError()
  // 出金默认填“小额度”而不是全量：一次手滑就把池清空是高代价错误；
  // 要全取可以自己改数字（后端校验 pool ≥ amount）
  amount.value = kind === 'deposit' ? 100 : Math.min(100, poolBalance.value)
  dialog.value = kind
}

/** 密码确认后的资金操作 */
async function confirmAmount(password: string): Promise<void> {
  const kind = dialog.value
  if (!kind || !strategy.value) return
  const value = Number(amount.value)
  if (!Number.isFinite(value) || value <= 0) return

  const ok =
    kind === 'deposit'
      ? await store.deposit(strategy.value.id, value, password)
      : await store.withdraw(strategy.value.id, value, password)
  if (ok) {
    dialog.value = null
    // 资金变化会影响按钮可用性（池子够不够启动），刷新一次详情
    void store.fetchDetail(strategyId.value)
  }
}

/** 状态流转（start/pause/resume/stop 都不需要密码：不移动钱） */
async function runAction(action: 'start' | 'pause' | 'resume' | 'stop'): Promise<void> {
  if (!strategy.value) return
  switch (action) {
    case 'start':
      await store.start(strategy.value.id)
      break
    case 'pause':
      await store.pause(strategy.value.id)
      break
    case 'resume':
      await store.resume(strategy.value.id)
      break
    case 'stop':
      await store.stop(strategy.value.id)
      break
  }
  syncTalkTimer()
  void store.fetchLogs(strategyId.value, 100)
}

/** 时间展示（后端是 ISO 字符串；空值显示占位） */
function timeText(value: string | null | undefined): string {
  if (!value) return '—'
  try {
    return formatTime(value, 'HH:mm:ss')
  } catch {
    return '—'
  }
}

/** 盈亏上色（红涨绿跌，与项目口径一致） */
function pnlClass(value: number): string {
  if (value > 0) return 'text-up'
  if (value < 0) return 'text-down'
  return 'text-text-primary'
}
</script>

<template>
  <div class="mx-auto w-full px-3 py-4 desktop:px-6">
    <button
      type="button"
      class="mb-3 text-body text-accent hover:underline"
      @click="router.push({ name: 'strategy' })"
    >
      ← 返回策略市场
    </button>

    <div
      v-if="!strategy"
      class="py-10 text-center text-body text-text-secondary"
    >
      {{ store.detailLoading ? '正在加载策略…' : '策略不存在或已删除' }}
    </div>

    <template v-else>
      <!-- ================= 顶部状态卡片 ================= -->
      <section class="mb-3 rounded-card border border-border bg-bg-secondary p-4">
        <div class="mb-1 flex flex-wrap items-center gap-2">
          <h1 class="text-title-lg text-text-primary">{{ strategy.name }}</h1>
          <span
            class="rounded-tag border px-1.5 py-0.5 text-[11px] font-medium"
            :class="meta.className"
            data-testid="strategy-status-badge"
            :data-status="status"
          >
            {{ meta.label }}
          </span>
          <span class="text-caption text-text-disabled">{{ meta.hint }}</span>
        </div>

        <!-- AI 状态自述（斜体、次要色；★ 它是风格化文案，不是真实状态） -->
        <p
          v-if="status === 'running'"
          class="mt-2 text-caption italic text-text-secondary"
          data-testid="strategy-self-talk"
        >
          {{ currentTalk }}
        </p>
        <p
          v-else
          class="mt-2 text-caption italic text-text-disabled"
        >
          （AI 当前未在分析）
        </p>

        <p class="mt-1 text-[11px] text-text-disabled">
          上一行是 AI 的风格化自述，不代表它的真实判断；真实判断见下方「AI 分析日志」。
        </p>

        <!--
          ★ 状态提示（2026-10-18，A298）
            这两条不是装饰：玩家卡在面板里时，必须知道“现在能做什么”。
            · 已停止且有余额 → 钱能取回来（否则玩家会以为钱没了）
            · 已暂停 → 明确告知参数**当前不能改**，不要写成“以后支持”
              那种模糊承诺 —— 玩家会一直在找那个不存在的入口。
        -->
        <p
          v-if="status === 'stopped' && poolBalance > 0"
          class="mt-2 rounded-btn bg-warning/10 px-2 py-1.5 text-caption text-warning"
          data-testid="strategy-stopped-hint"
        >
          策略已停止。池子里还剩
          <span class="num-mono">{{ formatMoney(poolBalance) }}</span>
          点，请点「出金」转回主账户。
        </p>
        <p
          v-else-if="status === 'paused'"
          class="mt-2 rounded-btn bg-bg-primary px-2 py-1.5 text-caption text-text-secondary"
          data-testid="strategy-paused-hint"
        >
          已暂停：AI 不再分析、不计算力。当前版本
          <span class="text-text-primary">不支持修改参数</span>（暂停时也不支持）。
          如需换参数：先出金 → 停止本策略 → 回市场新建一条。
        </p>
      </section>

      <!-- ================= 错误 ================= -->
      <div
        v-if="store.error && !dialog"
        class="mb-3 rounded-card border border-danger/40 bg-danger/10 px-3 py-2 text-body text-danger"
        data-testid="strategy-panel-error"
      >
        {{ store.error }}
      </div>

      <!-- ================= 数值卡片（含合计校验） ================= -->
      <section
        v-if="store.income"
        class="mb-3 rounded-card border border-border bg-bg-secondary p-4"
        data-testid="strategy-income"
      >
        <div class="mb-2 flex items-baseline justify-between">
          <span class="text-body text-text-secondary">池子余额</span>
          <span class="num-mono text-num-md text-text-primary">
            {{ formatMoney(store.income.pool_balance) }} 点
          </span>
        </div>

        <dl class="space-y-1 text-caption">
          <div class="flex justify-between">
            <dt class="text-text-secondary">入金</dt>
            <dd class="num-mono text-text-primary">
              {{ formatMoney(store.income.deposited_total) }}
            </dd>
          </div>
          <div class="flex justify-between">
            <dt class="text-text-secondary">累计 AI 消耗</dt>
            <dd class="num-mono text-text-primary">
              −{{ formatMoney(store.income.ai_cost) }}
            </dd>
          </div>
          <div class="flex justify-between">
            <dt class="text-text-secondary">累计交易盈亏</dt>
            <dd class="num-mono" :class="pnlClass(store.income.trading_pnl)">
              {{ formatSigned(store.income.trading_pnl) }}
            </dd>
          </div>
          <div class="flex justify-between">
            <dt class="text-text-secondary">占用保证金</dt>
            <dd class="num-mono text-text-primary">
              −{{ formatMoney(store.income.occupied_margin) }}
            </dd>
          </div>
        </dl>

        <!--
          ★ 合计校验：只有五项来自后端时它才有意义（见文件头说明）。
            不一致时**只提示，不阻断** —— 它的价值是让人看到异常，
            而不是替玩家做决定（他可能正需要立刻平仓）。
        -->
        <p
          v-if="!store.incomeBalanced"
          class="mt-2 text-[11px] text-warning"
          data-testid="strategy-income-mismatch"
        >
          对账不一致：入金 − AI 消耗 + 盈亏 − 保证金 与池子余额有差异，请刷新页面。
        </p>
      </section>

      <!-- ================= 操作按钮 ================= -->
      <section class="mb-3 flex flex-wrap gap-2">
        <!-- 启动：idle / paused / insufficient_funds 都可能（后端为准） -->
        <button
          v-if="strategy.can_start && status !== 'running'"
          type="button"
          class="min-h-touch flex-1 rounded-btn bg-accent px-3 text-body font-medium text-white disabled:opacity-50"
          :disabled="store.pendingAction !== null"
          data-testid="strategy-action-start"
          @click="runAction(status === 'idle' ? 'start' : 'resume')"
        >
          {{ status === 'idle' ? '启动' : '恢复' }}
        </button>

        <button
          v-if="status === 'running'"
          type="button"
          class="min-h-touch flex-1 rounded-btn border border-warning px-3 text-body font-medium text-warning"
          :disabled="store.pendingAction !== null"
          data-testid="strategy-action-pause"
          @click="runAction('pause')"
        >
          暂停
        </button>

        <button
          v-if="!isTerminal"
          type="button"
          class="min-h-touch flex-1 rounded-btn border border-border px-3 text-body text-text-secondary"
          :disabled="store.pendingAction !== null"
          data-testid="strategy-action-stop"
          @click="runAction('stop')"
        >
          停止
        </button>

        <button
          v-if="!isTerminal"
          type="button"
          class="min-h-touch flex-1 rounded-btn border border-accent px-3 text-body text-accent"
          :disabled="store.pendingAction !== null"
          data-testid="strategy-action-deposit"
          @click="openDialog('deposit')"
        >
          入金
        </button>

        <button
          v-if="canWithdraw"
          type="button"
          class="min-h-touch flex-1 rounded-btn border border-border px-3 text-body text-text-secondary disabled:opacity-50"
          :disabled="store.pendingAction !== null || poolBalance <= 0"
          data-testid="strategy-action-withdraw"
          @click="openDialog('withdraw')"
        >
          出金
        </button>
      </section>

      <!-- ================= 参数（只读） ================= -->
      <section class="mb-3 rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-2 text-title-sm text-text-primary">当前参数</h2>
        <dl class="grid grid-cols-2 gap-x-4 gap-y-1 text-caption">
          <div v-for="row in paramRows" :key="row.key" class="flex justify-between">
            <dt class="text-text-secondary">{{ row.label }}</dt>
            <dd class="num-mono text-text-primary">{{ row.value }}</dd>
          </div>
        </dl>
        <p class="mt-2 text-[11px] text-text-disabled">
          参数在创建时确定，<span class="text-text-secondary">当前版本不支持修改</span>
          （暂停状态下也不支持）。如需换参数：出金 → 停止本策略 → 回策略市场新建一条。
        </p>
      </section>

      <!-- ================= 策略仓 ================= -->
      <section class="mb-3 rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-2 text-title-sm text-text-primary">AI 策略仓</h2>
        <div v-if="hasPosition" class="text-body text-text-primary">
          <p>
            占用保证金
            <span class="num-mono">{{ formatMoney(strategy.occupied_margin) }}</span>
            点。
          </p>
          <p class="mt-1 text-caption text-text-secondary">
            策略仓<span class="text-text-primary">不支持手动平仓</span>：平仓只能由 AI 自己发出卖出信号。
            （手动平仓会让 AI 与自己判断不一致，下一分钟的信号就会算错。）
          </p>
        </div>
        <p v-else class="text-body text-text-secondary">当前无持仓。</p>
      </section>

      <!-- ================= AI 分析日志 ================= -->
      <section class="rounded-card border border-border bg-bg-secondary p-4">
        <div class="mb-2 flex items-center justify-between">
          <h2 class="text-title-sm text-text-primary">AI 分析日志</h2>
          <span class="text-caption text-text-disabled">
            最近 {{ store.logs.length }} 条
          </span>
        </div>

        <ul v-if="store.logs.length > 0" class="space-y-1.5" data-testid="strategy-logs">
          <li
            v-for="log in store.logs"
            :key="log.id"
            class="flex gap-2 text-caption"
            :data-kind="log.kind"
          >
            <span class="num-mono shrink-0 text-text-disabled">
              {{ timeText(log.created_at) }}
            </span>
            <span
              class="shrink-0"
              :class="log.kind === 'error' ? 'text-danger' : 'text-text-secondary'"
            >
              {{
                log.kind === 'signal'
                  ? '🧠'
                  : log.kind === 'order'
                    ? '💸'
                    : log.kind === 'error'
                      ? '⚠️'
                      : '⚙️'
              }}
            </span>
            <span
              class="min-w-0 flex-1 break-words"
              :class="log.kind === 'error' ? 'text-danger' : 'text-text-primary'"
            >
              {{ log.message }}
            </span>
          </li>
        </ul>
        <p v-else class="text-body text-text-secondary">
          还没有日志。启动策略后，AI 每分钟会记录一次分析结果。
        </p>

        <div class="mt-3 flex items-center justify-between text-[11px] text-text-disabled">
          <span>最近分析：{{ timeText(strategy.last_run_at) }}</span>
          <span>最近信号：{{ timeText(strategy.last_signal_at) }}</span>
        </div>
      </section>
    </template>

    <!-- ================= 入金 / 出金密码确认 ================= -->
    <PasswordConfirm
      :model-value="dialog !== null"
      :title="dialog === 'deposit' ? '确认入金' : '确认出金'"
      :description="
        dialog === 'deposit'
          ? '将从主账户转入策略池。策略池与手动仓完全隔离。'
          : '将把资金从策略池转回主账户。还有持仓时无法出金。'
      "
      :confirm-text="dialog === 'deposit' ? '入金' : '出金'"
      :loading="store.pendingAction === 'deposit' || store.pendingAction === 'withdraw'"
      :error="store.error"
      @update:model-value="(open: boolean) => { if (!open) dialog = null }"
      @confirm="confirmAmount"
    >
      <!--
        ★ 金额输入放在弹窗的 extra 插槽里（而不是页面上的浮层）：
          金额与密码是同一个决策的两半，玩家需要看着金额输密码。
          放外面会被遮罩盖住（z-index 必然低于弹窗）；
          抬到弹窗上面又会变成不可键盘导航的叠层。
      -->
      <template #extra>
        <label class="mb-1 block text-caption text-text-secondary">
          {{ dialog === 'deposit' ? '入金金额（点）' : '出金金额（点）' }}
        </label>
        <input
          v-model.number="amount"
          type="number"
          min="0"
          step="10"
          class="num-mono mb-1 w-full rounded-input border border-border bg-bg-primary px-3 py-2 text-body text-text-primary outline-none focus:border-accent"
          data-testid="strategy-amount-input"
        />
        <p class="mb-3 text-[11px] text-text-disabled">
          当前池子余额 {{ formatMoney(store.income?.pool_balance ?? 0) }} 点
        </p>
      </template>
    </PasswordConfirm>
  </div>
</template>

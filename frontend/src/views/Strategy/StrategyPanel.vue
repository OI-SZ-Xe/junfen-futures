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
const dialog = ref<'deposit' | 'withdraw' | 'force_close' | null>(null)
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

  // ★ 强制平仓不需要金额（且金额输入框在弹窗里是不渲染的），
  //   所以必须在下面那道“金额必须为正”的守卫**之前**分流 ——
  //   否则会因为 amount 无意义而被 return，按钮看起来像“点了没反应”。
  if (kind === 'force_close') {
    const closed = await store.forceClose(strategy.value.id, password)
    if (closed) {
      dialog.value = null
      syncTalkTimer()
    }
    return
  }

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

/**
 * 总权益 = 池子可用 + 占用保证金。
 *
 * ★★ 为什么必须多显示这一个数（2026-10-18，A301）
 *   玩家看到「入金 1 亿、池子余额 4900 万」时的第一反应是**钱丢了**：
 *   因为界面上只有“可用”一个数，而“占用”那个数被一个装饰性的“−”
 *   前缀弄成了看起来像**负数**的 `−49,617,498.12`。
 *   实际上钱没丢：4900 万可用 + 4961 万占用 ≈ 9923 万权益（另 77 万是亏的）。
 *   ⇒ 把“可用 / 占用 / 合计”三个数放在一起，才能回答“钱去哪了”。
 */
const totalEquity = computed(() => {
  const data = store.income
  if (!data) return 0
  return data.pool_balance + data.occupied_margin
})

/** 盈亏上色（红涨绿跌，与项目口径一致） */
function pnlClass(value: number): string {
  if (value > 0) return 'text-up'
  if (value < 0) return 'text-down'
  return 'text-text-primary'
}
</script>

<template>
  <!--
    ★★★ 根容器必须自己滚（2026-10-18，A301）

    【症状】面板底部的「AI 分析日志」被页面底部直接截断，也**没有滚动条**。

    【根因】本页面是路由组件，直接被挂在 App.vue 的
        <main class="min-h-0 flex-1 overflow-hidden">
      里。`main` 的 `overflow-hidden` 是故意的（它给内部页面一个**确定高度**）。
      但本页旧的根 div 只有 `mx-auto w-full px-3 py-4 desktop:px-6`：
        · 没有 `h-full`   → 高度=内容高（日志一多就长出 main）
        · 没有 `overflow` → 没有任何元素能在内部滚
      ⇒ 长出去的部分被 main 的 `overflow-hidden` **直接剪掉**，而且**不报错**。

    【为什么它是孤例】全项目 26 个页面里，**只有 3 个 Strategy 页**是
      `mx-auto w-full px-3 py-4`（其余 23 个都带 `h-full`，
      大部分还带 `overflow-y-auto`）。它们是在同一批里写的，一起漏了。

    【修法：整页滚动】本页内容（状态 → 账单 → 按钮 → 参数 → 策略仓 → 日志）
      是一条**纵向阅读流**，没有需要独立滚动的子区块 → 整页滚最自然。
        · `h-full`      给一个确定高度（否则 overflow 不会生效 —— 同 S9）
        · `overflow-y-auto` 内容超过可视区时在本元素内部滚
        · `scrollbar-thin` 与 Profile / SettlementList 同一套滚动条样式
    ⚠️ 这里**不能**只给某个子卡片（如日志列表）加 `h-[400px]`：
      日志条数不定，固定高会让短日志时留大片空白、长日志时又需要两次滚动。
  -->
  <div class="scrollbar-thin mx-auto h-full w-full overflow-y-auto px-3 py-4 desktop:px-6">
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

      <!--
        ================= 数值卡片（含合计校验） =================

        ★★★ 这份账单的展示规则（2026-10-18，A301）

        【旧展示为什么会被误读】
          旧模板写的是 `−{{ formatMoney(occupied) }}`。那个“−”是**装饰性前缀**
          （意思是“这项从池子扣出”），但和数字连在一起后就变成“−49,617,498.12”，
          任何人都会读成**负数**。玩家因此得出“占用保证金是负数，数学崩了”的结论。

          而实际数据是：
              入金     100,000,000.00
            − 消耗            27.00
            + 盈亏      −769,938.42
            − 占用    49,617,498.12    ← 正数，约占入金 49.6%（就是 50% 仓位）
            = 池子余额  49,612,536.46    ← 恒等式精确成立（差额 0.0000000000）

          也就是说：**账是对的，界面在骗人。**

        【新展示的三条规则】
          1. 运算符放进**独立窄列**（w-3），数字列只放**纯数字**。
             这样“−”永远不会被读成符号 —— 与会计表格同一做法。
          2. 金额一律用 `formatMoney(Math.abs(x))`：正负由运算符列表达，
             不靠数字自带符号。否则“负数项”会变成 `−-769,938.42`（双重负号）。
          3. 多一行**总权益**（可用 + 占用）与一行**显式等式**：
             直接回答“钱去哪了”，而不是让玩家自己做减法。
      -->
      <section
        v-if="store.income"
        class="mb-3 rounded-card border border-border bg-bg-secondary p-4"
        data-testid="strategy-income"
      >
        <!-- 顶部：可用 / 合计（两个大数） -->
        <div class="mb-1 flex items-baseline justify-between">
          <span class="text-body text-text-secondary">
            池子可用
            <span class="text-[11px] text-text-disabled">（平仓后退回）</span>
          </span>
          <span
            class="num-mono text-num-md text-text-primary"
            data-testid="strategy-pool-balance"
          >
            {{ formatMoney(store.income.pool_balance) }} 点
          </span>
        </div>
        <div class="mb-2 flex items-baseline justify-between">
          <span class="text-caption text-text-secondary">
            总权益
            <span class="text-[11px] text-text-disabled">（可用 + 占用）</span>
          </span>
          <span
            class="num-mono text-body text-text-primary"
            data-testid="strategy-total-equity"
          >
            {{ formatMoney(totalEquity) }} 点
          </span>
        </div>

        <dl class="space-y-1 border-t border-border/60 pt-2 text-caption">
          <!-- 入金 -->
          <div
            class="flex items-center justify-between gap-2"
            :aria-label="`入金 加上 ${formatMoney(Math.abs(store.income.deposited_total))}`"
          >
            <dt class="flex-1 text-text-secondary">入金</dt>
            <span class="w-3 shrink-0 text-right text-text-disabled">+&nbsp;</span>
            <dd
              class="num-mono w-32 shrink-0 text-right text-text-primary"
              data-testid="strategy-income-deposited"
            >
              {{ formatMoney(Math.abs(store.income.deposited_total)) }}
            </dd>
          </div>

          <!-- 累计 AI 消耗 -->
          <div
            class="flex items-center justify-between gap-2"
            :aria-label="`累计 AI 消耗 减去 ${formatMoney(Math.abs(store.income.ai_cost))}`"
          >
            <dt class="flex-1 text-text-secondary">累计 AI 消耗</dt>
            <span class="w-3 shrink-0 text-right text-text-disabled">−&nbsp;</span>
            <dd
              class="num-mono w-32 shrink-0 text-right text-text-primary"
              data-testid="strategy-income-ai-cost"
            >
              {{ formatMoney(Math.abs(store.income.ai_cost)) }}
            </dd>
          </div>

          <!-- 累计交易盈亏（本身可正可负 → 符号跟着真实值，运算符列留空） -->
          <div
            class="flex items-center justify-between gap-2"
            :aria-label="`累计交易盈亏 ${formatSigned(store.income.trading_pnl)}`"
          >
            <dt class="flex-1 text-text-secondary">累计交易盈亏</dt>
            <span class="w-3 shrink-0 text-right text-text-disabled">
              {{ store.income.trading_pnl < 0 ? '\u00a0' : '+\u00a0' }}
            </span>
            <dd
              class="num-mono w-32 shrink-0 text-right"
              :class="pnlClass(store.income.trading_pnl)"
              data-testid="strategy-income-pnl"
            >
              {{ formatSigned(store.income.trading_pnl) }}
            </dd>
          </div>

          <!-- 占用保证金（★ 正数 + 明确说明它去哪了） -->
          <div
            class="flex items-center justify-between gap-2"
            :aria-label="`占用保证金 减去 ${formatMoney(Math.abs(store.income.occupied_margin))}`"
          >
            <dt class="flex-1 text-text-secondary">
              占用保证金
              <span class="text-[11px] text-text-disabled">（已从池子划出）</span>
            </dt>
            <span class="w-3 shrink-0 text-right text-text-disabled">−&nbsp;</span>
            <dd
              class="num-mono w-32 shrink-0 text-right text-text-primary"
              data-testid="strategy-income-margin"
            >
              {{ formatMoney(Math.abs(store.income.occupied_margin)) }}
            </dd>
          </div>
        </dl>

        <!--
          显式等式（而不是让玩家自己做减法）。
          ★ 值与前面各行**同源**（都读 store.income）—— 不能在这里另算一份，
            否则等式与上面几行可能不一致（S8：同一个量两套口径）。
        -->
        <p
          class="mt-2 border-t border-border/60 pt-2 text-[11px] leading-relaxed text-text-disabled"
          data-testid="strategy-income-equation"
        >
          校验：可用 = 入金 − 消耗 {{ store.income.trading_pnl < 0 ? '−' : '+' }} 盈亏 −
          占用<br />
          <span class="num-mono">
            {{ formatMoney(Math.abs(store.income.deposited_total)) }} −
            {{ formatMoney(Math.abs(store.income.ai_cost)) }}
            {{ store.income.trading_pnl < 0 ? '−' : '+' }}
            {{ formatMoney(Math.abs(store.income.trading_pnl)) }} −
            {{ formatMoney(Math.abs(store.income.occupied_margin)) }}
            = {{ formatMoney(store.income.pool_balance) }}
          </span>
        </p>

        <!--
          ★ 合计校验：只有五项来自后端时它才有意义（见文件头说明）。
            不一致时**只提示，不阻断** —— 它的价值是让人看到异常，
            而不是替玩家做决定（他可能正需要立刻平仓）。
          ★ 这条提示**必须带上差额**：只说“有差异”等于让玩家自己去对账，
            而他正因为对不上才来看这里。
          ★ 实测：正常数据（用户截的那组）差额为 **0.0000000000**。
        -->
        <p
          v-if="!store.incomeBalanced"
          class="mt-2 rounded-btn bg-warning/10 px-2 py-1.5 text-[11px] text-warning"
          data-testid="strategy-income-mismatch"
        >
          对账不一致：等式右边与池子可用相差
          <span class="num-mono" data-testid="strategy-income-delta">
            {{ formatSigned(store.incomeDelta) }}
          </span>
          点。这通常意味着有一笔资金变动没有同步到账单（例如刚成交/刚平仓），
          刷新页面可重新拉取；若持续存在请联系管理员。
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

          <!--
            ★★ 「强制平仓」与警告文案（2026-10-18 A302）

            旧设计写的是「策略仓不支持手动平仓」。它的本意是“AI 是玩家的代理，
            玩家不插手它的仓”，但实测后果是：AI 一旦扛单，玩家
            **三个动作全部被同一个前置条件卡死** ——
              平仓（旧设定禁止）、停止（要求无仓）、出金（要求无仓）。
            资金被永久锁在一笔无法干预的仓里，只能等 AI 自己想通。
            这不是拟真，是死锁。

            按钮用 danger 色：它是一个**不可撤销**的资金动作
            （没有任何“撤销平仓”接口），且会立即把浮亏变成实亏。
          -->
          <div class="mt-2 flex flex-wrap items-center gap-2">
            <button
              type="button"
              class="min-h-touch rounded-btn border border-danger px-3 text-body font-medium text-danger disabled:opacity-50"
              data-testid="strategy-force-close"
              :disabled="store.pendingAction !== null"
              @click="dialog = 'force_close'"
            >
              强制平仓
            </button>
            <span class="text-caption text-warning">
              强制平仓会打断 AI 交易节奏，平仓后释放的资金将退回池子。
            </span>
          </div>

          <p class="mt-1 text-caption text-text-secondary">
            AI 下一轮分析会发现没有持仓，并按新信号重新开仓。
            平仓不会改变策略的运行状态。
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

    <!-- ================= 入金 / 出金 / 强制平仓 密码确认 ================= -->
    <PasswordConfirm
      :model-value="dialog !== null"
      :title="
        dialog === 'deposit' ? '确认入金' : dialog === 'withdraw' ? '确认出金' : '确认强制平仓'
      "
      :description="
        dialog === 'deposit'
          ? '将从主账户转入策略池。策略池与手动仓完全隔离。'
          : dialog === 'withdraw'
            ? '将把资金从策略池转回主账户。还有持仓时无法出金。'
            : '将按当前市价立即平掉策略仓，浮亏将变成实亏，且无法撤销。释放的资金退回策略池。'
      "
      :confirm-text="
        dialog === 'deposit' ? '入金' : dialog === 'withdraw' ? '出金' : '强制平仓'
      "
      :loading="
        store.pendingAction === 'deposit' ||
        store.pendingAction === 'withdraw' ||
        store.pendingAction === 'forceClose'
      "
      :error="store.error"
      @update:model-value="(open: boolean) => { if (!open) dialog = null }"
      @confirm="confirmAmount"
    >
      <!--
        ★ 金额输入放在弹窗的 extra 插槽里（而不是页面上的浮层）：
          金额与密码是同一个决策的两半，玩家需要看着金额输密码。
          放外面会被遮罩盖住（z-index 必然低于弹窗）；
          抬到弹窗上面又会变成不可键盘导航的叠层。

        ★ 强制平仓没有金额：这个动件的“数量”就是“全部”。
          若也渲染一个金额框，玩家会以为可以部分平仓
          （而后端不传 quantity = 全平，两边的理解会错开）。
      -->
      <template v-if="dialog !== 'force_close'" #extra>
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

<!--
  文件路径: frontend/src/components/Dividend/DividendPanel.vue
  用途: 分红面板 —— 我的班级/体育持仓、累计分红、下次分红倒计时、分红规则。

  需求对照
  ------------------------------------------------------------------
   · 显示当前持有的班级现货            → 「我的分红持仓」区
   · 持仓成本、当前价、累计分红        → 每笔持仓一行
   · 下一次分红倒计时                  → 「下次分红」区
   · 分红规则（4 个品种的比例与间隔）  → 「分红规则」区
   · 空状态「当前无分红持仓」          → 见 v-if

  ★★ 四个关键设计决定

  1) ⚠️⚠️ **「累计分红」不来自结算单**（需求原文写错了，必须纠正）
     需求写的是「累计分红（从结算单推导）」，但核对后端后确认：
     分红在 `services/dividend.py` 里是**直接改 user.balance**，
     **不写结算单**（Settlement），只写一条 `AuditLog(action="dividend")`。
     按「从结算单推导」实现的界面会**永远显示 0**，而且不报任何错 ——
     属于 docs/09 的 S5 那一类静默失效。
     因此本轮补了 `GET /api/dividend/status`，数据源是审计日志。

  2) ★★ **「被扣」必须解释清楚，否则会被当成「系统乱扣钱」**
     设计文档的规则是「盈利者收分红、亏损者出资金」：
     全体未平仓持仓出现净亏损时，**亏损者的钱被拿去发分红**。
     因此玩家会看到余额减少但账单上没有对应条目 —— 如果面板只说
     「累计被扣 XX」，他一定会认为这是罚款或 bug。
     所以：被扣那一行旁边常驻一句规则说明（可展开），并把它标成
     **中性色**（不是红色）——它是一个机制，不是处罚。

  3) **倒计时用「约」，并且承认不确定性**
     后端返回 `estimated: true`（调度器启用 coalesce，且「本期无人持有则不发钱」）。
     界面写「约 4:32」而不是「4:32 后发放」。
     `initialized: false` 时显示「未知（调度器未运行）」而不是把 null 当 0 ——
     显示「即将分红」但永远不发，比不显示更糟。

  4) **持仓数据复用 position store，不新增接口**
     「当前持有的班级现货」= `/api/position/list` 里 `symbol ∈ 分红品种` 的行。
     已在 store 里的数据不必再拉一次（也避免了「同一份持仓两个来源」）。
     分红品种代码来自本接口的 `dividend_symbols`（而不是前端硬编码）——
     若哪天后端加了一个分红品种，前端不需要改代码。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { fetchDividendStatus, type DividendStatus } from '@/api/dividend'
import { usePositionStore, useSymbolStore } from '@/stores'
import { formatCompact, formatPercent } from '@/utils/format'
import { parseServerTime } from '@/utils/assetCurve'
import type { Position } from '@/types/model'

const positionStore = usePositionStore()
const symbolStore = useSymbolStore()

/** 分红状态（接口数据） */
const status = ref<DividendStatus | null>(null)
/** 加载中 */
const loading = ref(false)
/** 加载失败（静默 —— 面板是辅助信息，不打断主流程） */
const loadFailed = ref(false)

/** 是否展开「为什么我会被扣钱」的说明 */
const showRuleDetail = ref(false)

/** 本地倒计时（每秒自减，避免为了一个秒数一直打接口） */
const countdownClass = ref<number | null>(null)
const countdownPe = ref<number | null>(null)
let timer: number | null = null

/** 拉取分红状态 */
async function load(): Promise<void> {
  loading.value = true
  loadFailed.value = false
  try {
    const data = await fetchDividendStatus()
    status.value = data
    // 用后端返回的剩余秒数初始化本地倒计时
    countdownClass.value = data.schedule.class_next_in_seconds ?? null
    countdownPe.value = data.schedule.pe_next_in_seconds ?? null
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

/**
 * 本地倒计时每秒自减。
 *
 * ★ 为什么不每秒打一次接口：
 *   分红间隔是 5~10 分钟，为了一个秒数每秒钟发一次请求
 *   （每个开着的页面都发）是明显的浪费。
 *   本地自减 + 归零时重新拉一次（拿到新的真实值）即可。
 *   ⚠️ 归零后**必须重新拉**：因为「到点」不等于「已发放」
 *      （可能本期无人持有而不发钱），只靠本地自减会永远停在 0:00。
 */
function tick(): void {
  let needReload = false

  if (countdownClass.value !== null) {
    countdownClass.value -= 1
    if (countdownClass.value <= 0) {
      countdownClass.value = 0
      needReload = true
    }
  }
  if (countdownPe.value !== null) {
    countdownPe.value -= 1
    if (countdownPe.value <= 0) {
      countdownPe.value = 0
      needReload = true
    }
  }

  if (needReload) void load()
}

/** 秒 → 「约 M:SS」 */
function formatCountdown(seconds: number | null): string {
  if (seconds === null) return '未知'
  const total = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  return `${minutes}:${String(rest).padStart(2, '0')}`
}

// ===========================================================================
// 我的分红持仓
// ===========================================================================
/**
 * 分红品种集合。
 *
 * ⚠️ 来自接口的 `dividend_symbols`，**不是**前端硬编码 ['CLS1','CLS5','CLS8','PE']。
 *    后端若新增一个分红品种（比如「素养班B」），前端不需要改代码。
 *    接口还没回来时退化为空集 → 持仓区显示空状态（短暂），不会误报。
 */
const dividendSymbols = computed(() => new Set(status.value?.dividend_symbols ?? []))

/** 我持有的分红品种持仓（其余科目持仓不参与分红，不显示在这里） */
const dividendPositions = computed<Position[]>(() =>
  positionStore.positions.filter((item) => dividendSymbols.value.has(item.symbol)),
)

/**
 * 每笔分红持仓的「累计分红」。
 *
 * ⚠️ 这里**按品种**展示累计分红做不到 ——
 *    审计日志的 `detail.symbols` 只记「本期派了哪些品种」，不拆到单笔持仓，
 *    而计算分红用的是持仓市值（见 services/dividend.dividend_rate × 市值）。
 *    因此：
 *      · 每行显示「该品种的分红比例」（确定的信息）
 *      · 累计分红在整个面板顶部显示一次（我收到的总额）
 *    比按品种胡乱拆一个数更诚实 —— 一个看起来精确但口径错的数字比没有更糟。
 */
function rateOf(symbol: string): number | null {
  const rule = status.value?.rules.find((item) => item.symbol === symbol)
  return rule ? rule.rate : null
}

/** 该品种的分红间隔（秒） */
function intervalOf(symbol: string): number | null {
  const rule = status.value?.rules.find((item) => item.symbol === symbol)
  return rule ? rule.interval_s : null
}

/** 间隔 → 文案（5 分钟 / 10 分钟） */
function intervalText(symbol: string): string {
  const seconds = intervalOf(symbol)
  if (seconds === null) return '—'
  const minutes = Math.round(seconds / 60)
  return `${minutes} 分钟`
}

/** 持仓的浮动盈亏着色（红涨绿跌） */
function pnlClass(value: number): string {
  if (value === 0) return 'text-text-disabled'
  return value > 0 ? 'text-up' : 'text-down'
}

/** 最近一次分红时间（本地时区） */
const lastDividendText = computed(() => {
  const raw = status.value?.mine.last_at
  if (!raw) return '—'
  const ms = parseServerTime(raw)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}`
})

/** 汇总数字（避免模板里写 `status?.mine.xxx ?? 0` 到处重复） */
const mine = computed(() => status.value?.mine ?? null)

onMounted(async () => {
  // 持仓可能已被别处加载过；这里保证一定有数据（幂等）
  if (positionStore.positions.length === 0) void positionStore.fetchPositions()
  await load()
  timer = window.setInterval(tick, 1_000)
})

onBeforeUnmount(() => {
  if (timer !== null) window.clearInterval(timer)
  timer = null
})
</script>

<template>
  <section class="flex flex-col gap-3 rounded-card border border-border bg-bg-primary p-3">
    <!-- ================= 头部 ================= -->
    <header class="flex items-center justify-between">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">分红</h3>
        <span
          v-if="mine"
          class="num-mono text-[11px] text-text-disabled"
        >
          已参与 {{ mine.record_count }} 期
        </span>
      </div>
      <button
        type="button"
        class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
        :disabled="loading"
        @click="load"
      >
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </header>

    <!-- ================= 加载失败 ================= -->
    <p
      v-if="loadFailed"
      class="rounded-btn border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-[11px] text-warning"
    >
      分红数据暂时取不到（不影响交易）。点击「刷新」重试。
    </p>

    <!-- ================= 累计分红汇总 ================= -->
    <div v-if="mine" class="grid grid-cols-3 gap-px overflow-hidden rounded-btn border border-border bg-border">
      <div class="bg-bg-secondary px-2.5 py-2">
        <div class="text-[10px] text-text-secondary" title="你从分红中收到的总额">累计收到</div>
        <div class="num-mono text-num-sm" :class="mine.received_total > 0 ? 'text-up' : 'text-text-disabled'">
          {{ formatCompact(mine.received_total) }}
        </div>
      </div>
      <div class="bg-bg-secondary px-2.5 py-2">
        <div
          class="text-[10px] text-text-secondary"
          title="规则是「盈利者收分红、亏损者出资金」，因此亏损时你的钱会被拿去发分红 —— 这不是罚款"
        >
          累计出资
        </div>
        <!-- ★ 中性色（不是红色）：这是一个机制，不是处罚 -->
        <div class="num-mono text-num-sm text-text-secondary">
          {{ formatCompact(mine.deducted_total) }}
        </div>
      </div>
      <div class="bg-bg-secondary px-2.5 py-2">
        <div class="text-[10px] text-text-secondary">净额</div>
        <div class="num-mono text-num-sm" :class="pnlClass(mine.net_total)">
          {{ formatCompact(mine.net_total) }}
        </div>
      </div>
    </div>

    <!-- 「为什么我会被扣钱」展开说明 -->
    <div v-if="mine && mine.deducted_total > 0">
      <button
        type="button"
        class="text-[10px] text-accent hover:underline"
        @click="showRuleDetail = !showRuleDetail"
      >
        {{ showRuleDetail ? '收起说明' : '为什么我会有「累计出资」？' }}
      </button>
      <p
        v-if="showRuleDetail"
        class="mt-1 rounded-btn border border-border bg-bg-secondary/60 px-2.5 py-1.5 text-[10px] leading-relaxed text-text-secondary"
      >
        分红规则的资金来源是<b>全体未平仓持仓的净亏损</b>：当一个周期内大家合计亏损时，
        亏损者的部分资金会被拿去发给持有班级现货（素养班 / 平行班 / 差班）与体育的人。
        因此「累计出资」是<b>规则的一部分</b>，不是罚款、也不是系统出错。
        <br />
        持有这些品种本身也会让你<b>收到</b>分红（见下面「累计收到」）。
      </p>
    </div>

    <!-- ================= 下次分红倒计时 ================= -->
    <div v-if="status" class="rounded-btn border border-border bg-bg-secondary/60 px-2.5 py-2">
      <div class="mb-1 flex items-center justify-between">
        <span class="text-[11px] text-text-secondary">下次分红</span>
        <span v-if="status.schedule.estimated" class="text-[10px] text-text-disabled" title="调度器会把卡顿后错过的执行合并，且本期无人持有时不发钱 —— 因此真实时刻可能晚于推算值">
          约
        </span>
      </div>

      <div v-if="status.schedule.initialized" class="flex items-center justify-between gap-3">
        <div class="flex items-baseline gap-1.5">
          <span class="text-[10px] text-text-disabled">班级</span>
          <span class="num-mono text-num-sm text-accent">
            {{ formatCountdown(countdownClass) }}
          </span>
        </div>
        <div class="flex items-baseline gap-1.5">
          <span class="text-[10px] text-text-disabled">体育</span>
          <span class="num-mono text-num-sm text-accent">
            {{ formatCountdown(countdownPe) }}
          </span>
        </div>
      </div>

      <p v-else class="text-[11px] leading-relaxed text-warning">
        未知 —— 分红调度器尚未运行（常见于刚启动后端或单测环境）。
        界面不显示倒计时，是为了不给你一个「即将分红」但其实不会发生的承诺。
      </p>

      <p class="mt-1 text-[10px] text-text-disabled">
        最近一次：
        <span class="num-mono">{{ lastDividendText }}</span>
      </p>
    </div>

    <!-- ================= 我的分红持仓 ================= -->
    <div class="flex flex-col gap-1.5">
      <div class="flex items-center justify-between">
        <span class="text-[11px] text-text-secondary">我的分红持仓</span>
        <span class="num-mono text-[10px] text-text-disabled">
          {{ dividendPositions.length }} 笔
        </span>
      </div>

      <!-- 空状态（需求指定文案） -->
      <div
        v-if="dividendPositions.length === 0"
        class="flex flex-col items-center gap-1 rounded-btn border border-border bg-bg-secondary/40 py-5"
      >
        <span class="text-lg">💤</span>
        <span class="text-caption text-text-secondary">当前无分红持仓</span>
        <span class="px-3 text-center text-[10px] leading-relaxed text-text-disabled">
          持有<b>素养班 / 平行班 / 差班 / 体育</b> 才会参与分红。
          科目（语文、数学…）不派发分红。
        </span>
      </div>

      <!-- 持仓行 -->
      <ul v-else class="scrollbar-thin flex max-h-[220px] flex-col overflow-y-auto">
        <li
          v-for="position in dividendPositions"
          :key="position.id"
          class="grid grid-cols-[1fr_4.5rem_4.5rem_4.5rem_5rem] items-center gap-2 border-b border-border/40 py-1.5 text-[11px]"
        >
          <!-- 品种 + 方向 + 杠杆 -->
          <div class="min-w-0">
            <div class="flex items-center gap-1">
              <span class="truncate-1 text-text-primary">
                {{ symbolStore.nameOf(position.symbol) }}
              </span>
              <span
                class="shrink-0 rounded-tag border px-1 text-[9px]"
                :class="position.side === 'long' ? 'border-up/50 text-up' : 'border-down/50 text-down'"
              >
                {{ position.side === 'long' ? '多' : '空' }}
              </span>
              <span
                v-if="position.leverage > 1"
                class="num-mono shrink-0 text-[9px] text-warning"
              >
                {{ position.leverage }}x
              </span>
            </div>
            <div class="num-mono text-[10px] text-text-disabled">
              {{ position.quantity }} 手 · 每 {{ intervalText(position.symbol) }}
              <template v-if="rateOf(position.symbol) !== null">
                <!-- 分红比例是小数比率（0.05 = 5%）；formatPercent 内部已 ×100（不要再乘） -->
                · {{ formatPercent(rateOf(position.symbol)!) }}
              </template>
            </div>
          </div>

          <!-- 成本（开仓均价） -->
          <div class="text-right">
            <div class="text-[9px] text-text-disabled">成本</div>
            <div class="num-mono text-text-secondary">{{ position.entry_price.toFixed(2) }}</div>
          </div>

          <!-- 当前价 -->
          <div class="text-right">
            <div class="text-[9px] text-text-disabled">当前</div>
            <div
              class="num-mono"
              :class="
                position.current_price > position.entry_price
                  ? 'text-up'
                  : position.current_price < position.entry_price
                    ? 'text-down'
                    : 'text-text-secondary'
              "
            >
              {{ position.current_price.toFixed(2) }}
            </div>
          </div>

          <!-- 浮动盈亏 -->
          <div class="text-right">
            <div class="text-[9px] text-text-disabled">浮动盈亏</div>
            <div class="num-mono" :class="pnlClass(position.unrealized_pnl)">
              {{ formatCompact(position.unrealized_pnl) }}
            </div>
          </div>

          <!-- 市值（分红按它计算） -->
          <div class="text-right">
            <div class="text-[9px] text-text-disabled" title="分红按持仓市值计算（比例 × 市值）">
              市值
            </div>
            <div class="num-mono text-text-secondary">{{ formatCompact(position.notional) }}</div>
          </div>
        </li>
      </ul>

      <p v-if="dividendPositions.length > 0" class="text-[10px] leading-relaxed text-text-disabled">
        分红按「比例 × 持仓市值」计算，与开仓价无关（市值取当前价）。
        ⚠️ 累计分红只按**账户**汇总（见上方合计）——
        后端的分红记录不拆到单笔持仓，因此这里不显示每笔的累计分红，
        避免给出一个看起来精确、实际口径不对的数字。
      </p>
    </div>

    <!-- ================= 分红规则 ================= -->
    <div class="flex flex-col gap-1">
      <span class="text-[11px] text-text-secondary">分红规则</span>

      <div v-if="status" class="grid grid-cols-2 gap-1">
        <div
          v-for="rule in status.rules"
          :key="rule.symbol"
          class="rounded-btn border border-border bg-bg-secondary/40 px-2 py-1.5"
        >
          <div class="flex items-center justify-between">
            <span class="text-[11px] text-text-primary">{{ rule.name }}</span>
            <span class="num-mono text-[11px] text-accent">
              <!-- rule.rate 是后端下发的小数比率（0.05 = 5%，0.025 = 2.5%，0.01 = 1%） -->
              {{ formatPercent(rule.rate) }}
            </span>
          </div>
          <div class="num-mono text-[10px] text-text-disabled">
            每 {{ Math.round(rule.interval_s / 60) }} 分钟
          </div>
        </div>
      </div>

      <p v-else class="text-[10px] text-text-disabled">规则加载中…</p>

      <p class="text-[10px] leading-relaxed text-text-disabled">
        比例与间隔由后端配置下发（可被环境变量调整），因此界面永远显示**当前生效**的值。
      </p>

      <!-- ================= 挂机惩罚（离线收益打折） =================
           规则：断线超过阈值秒数 → 该笔分红 ×倍数（默认 60 秒 / 1/10）。
           ★ 文案直接用后端的 offline_penalty.description（单一真源）：
             阈值与倍数不在前端再写一遍 —— 否则改后端配置而前端不同步时，
             界面会把旧数字说下去（docs/09 S8「同一个量两套口径」）。
           ★ 为什么要告诉玩家：这是一个“看不见就会吃亏”的机制
             （离线时分红默默变成十分之一），不说就会被当成系统算错。 -->
      <div
        v-if="status?.offline_penalty?.enabled"
        class="flex items-start gap-1 rounded-btn border border-border bg-bg-secondary/40 px-2 py-1.5"
        data-testid="offline-penalty-hint"
      >
        <span class="text-[11px] leading-none">🌙</span>
        <p class="text-[10px] leading-relaxed text-text-secondary">
          {{ status.offline_penalty.description }}
        </p>
      </div>
    </div>
  </section>
</template>

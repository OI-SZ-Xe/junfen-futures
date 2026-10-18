<!--
  文件路径: frontend/src/components/Position/PositionItem.vue
  用途: 单行持仓 —— 常态一行摘要，点击展开显示强平价与保证金率等细节。

  需求对照
  ------------------------------------------------------------------
   · 单行持仓渲染                    → 一行 9 列（品种/方向/数量/开仓价/当前价/浮亏/保证金/杠杆/操作）
   · 点击展开显示更多（强平价、保证金率） → 展开区
   · 平仓按钮触发确认对话框           → 见「平仓」

  ★ 为什么「强平价」在多数情况下显示「—」（这是个诚实性问题）
    后端的爆仓判定是**账户级**的：
        margin_ratio = (权益 − 全部保证金) ÷ 全部保证金 ≤ 0.5%
    分子里减的是**全部**保证金，不是单笔的。所以「一笔持仓自己的强平价」
    在后端根本不存在 —— 整个账户是一起被强平的。
    因此：
      · 账户里只有一笔持仓时 → 强平价唯一确定，算出来显示（utils/risk.ts）
      · 有**多笔**持仓时       → 单一强平价没有定义（各品种价格独立变动），
        显示「—」并附上原因说明。
    不编造一个看起来精确、实则错误的数字：玩家会照着它做决策，
    这比没有强平价危险得多。

  ★ 数值全部来自父组件传入的 position（接口数据），不在这里自己算盈亏
    浮盈（unrealized_pnl）、当前价、名义价值后端都已算好并随响应返回，
    前端重算只会引入与后端不一致的风险（例如 Mode B/C 的频道价差异）。
    本组件只做**展示**与两个派生估算：强平价、以及它距当前价的空间。
-->

<script setup lang="ts">
import { computed, ref } from 'vue'

import {
  directionTextClass,
  formatLeverage,
  formatPercent,
  formatPrice,
  formatQuantity,
  formatSigned,
} from '@/utils/format'
import {
  assessMarginRatio,
  estimateAccountLiquidationPrice,
  liquidationDistance,
  riskColor,
  riskTextClass,
} from '@/utils/risk'
import { useSymbolStore } from '@/stores'
import type { Position } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 持仓数据（后端 PositionOut） */
    position: Position
    /** 账户**可用**余额（算强平价需要；不是权益 —— 开仓时保证金已被冻结扣走） */
    balance?: number | null
    /** 账户里的未平仓持仓总数（决定能否显示单笔强平价，见文件头说明） */
    openCount?: number
    /**
     * 爆仓线（比率）。
     *
     * ★ A145：调用方应传**该笔持仓自己的门槛**（`position.maintenance_margin_rate`，
     *   经 `positionStore.marginForPosition(position)` 取）：
     *   门槛在开仓时按杠杆锁定（1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%），
     *   用统一的 0.005 会把低杠杆仓显示成“离爆仓还很远”。
     *   默认值 0.005 仅作为**旧持仓/旧调用方**的回退（与后端 NULL 分支同语义）。
     */
    maintenanceMargin?: number
    /** 是否禁用操作（全局提交中） */
    disabled?: boolean
    /**
     * 是否允许手动平仓（默认 true）。
     *
     * ★★ `false` 时把「平仓」按钮换成「AI 持有中」标签，而**不是**置灰按钮：
     *   置灰的按钮会让人反复点（以为“等一会儿就好了”），
     *   而真相是“这笔仓就轮不到你平”（策略仓）。
     *   一个不会变可点的按钮比一个禁用的按钮诚实。
     */
    closable?: boolean
  }>(),
  {
    balance: null,
    openCount: 1,
    // 回退值 = 改制前旧规则（与后端 position_maintenance_margin 的 NULL 分支一致）；
    // 正常调用方都会传每笔自己的门槛（见 props 注释）
    maintenanceMargin: 0.005,
    disabled: false,
    closable: true,
  },
)

const emit = defineEmits<{
  /** 请求平仓（父组件负责确认与调用） */
  (e: 'close', position: Position): void
}>()

const symbolStore = useSymbolStore()

/** 是否展开细节 */
const expanded = ref(false)

// ===========================================================================
// 基础派生
// ===========================================================================
/** 品种中文名 */
const symbolName = computed(() => symbolStore.nameOf(props.position.symbol))

/** 方向展示：多头=红（看涨）、空头=绿（看跌），与 K 线/下单面板的语义色一致 */
const sideLabel = computed(() => (props.position.side === 'long' ? '多' : '空'))

/** 浮动盈亏方向（1 盈 / -1 亏 / 0 平） */
const pnlDirection = computed<1 | -1 | 0>(() => {
  const pnl = props.position.unrealized_pnl
  if (pnl === 0) return 0
  return pnl > 0 ? 1 : -1
})

/**
 * 收益率（后端已算 roe；保证金为 0 时为 null）。
 *
 * ⚠️ roe 是**小数比率**（0.5 = +50%），formatPercent 内部已 ×100 ——
 *    旧代码写 `formatPercent(props.position.roe * 100)`，显示大 100 倍（历史 P0）。
 */
const roeText = computed(() =>
  props.position.roe === null || props.position.roe === undefined
    ? '—'
    : formatPercent(props.position.roe),
)

// ===========================================================================
// 风险派生（强平价 / 保证金率）
// ===========================================================================
/**
 * 账户强平价。
 *
 * ★ 只在账户里恰好有一笔持仓时才有值（见文件头说明）。
 *   这里把「为什么没有值」的原因也一并算出来，供界面解释。
 */
const liquidationPrice = computed<number | null>(() =>
  estimateAccountLiquidationPrice(
    [props.position],
    props.balance,
    props.maintenanceMargin,
  ),
)

/** 强平价无法计算的原因（用于把「—」解释清楚，而不是丢一个空白） */
const liquidationUnavailableReason = computed<string | null>(() => {
  if (liquidationPrice.value !== null) return null
  if (props.openCount > 1) {
    return `账户有 ${props.openCount} 笔持仓，强平按**账户整体**判定，单笔没有确定的强平价`
  }
  if (props.balance === null || props.balance === undefined) {
    return '尚未取到账户余额'
  }
  return '无法估算'
})

/** 强平价距当前价的空间（负数表示价格需反向变动多少） */
const distance = computed(() =>
  liquidationDistance(liquidationPrice.value, props.position.current_price),
)

/**
 * 单笔持仓的风险等级。
 *
 * ⚠️ 与后端不同：这是**单笔**的粗估（假设只有这一笔时的账户保证金率），
 *    仅用于给该行着色提示。真正的爆仓判定永远是账户级的、由后端做。
 */
const risk = computed(() => {
  const price = liquidationPrice.value
  const current = props.position.current_price
  if (price === null || !Number.isFinite(current) || current === 0) {
    return assessMarginRatio(null, props.maintenanceMargin)
  }
  // 用「距强平价的空间 / 反方向最大空间」粗略映射成一个 0~1 的比例
  const gap = Math.abs((price - current) / current)
  const fakeRatio = gap * props.position.leverage
  return assessMarginRatio(fakeRatio, props.maintenanceMargin)
})

// ===========================================================================
// 操作
// ===========================================================================
function requestClose(): void {
  if (props.disabled) return
  emit('close', props.position)
}

function toggle(): void {
  expanded.value = !expanded.value
}
</script>

<template>
  <div class="border-b border-border/60">
    <!-- ================= 摘要行 ================= -->
    <div
      class="grid cursor-pointer grid-cols-[1.4fr_0.6fr_1fr_1fr_1fr_1.2fr_1fr_0.7fr_auto] items-center gap-2 px-2 py-1.5 text-[11px] transition-colors hover:bg-bg-tertiary/40"
      :title="expanded ? '点击收起详情' : '点击展开详情（强平价、保证金率）'"
      @click="toggle()"
    >
      <!-- 品种 + 方向 -->
      <div class="flex min-w-0 items-center gap-1.5">
        <span class="text-[10px] text-text-disabled">{{ expanded ? '▾' : '▸' }}</span>
        <span class="truncate text-text-primary">{{ symbolName }}</span>
        <span
          class="shrink-0 rounded-tag border px-1 text-[10px]"
          :class="
            position.side === 'long'
              ? 'border-up/40 text-up'
              : 'border-down/40 text-down'
          "
        >
          {{ sideLabel }}
        </span>
      </div>

      <!-- 数量 -->
      <div class="num-mono text-right text-text-secondary">
        {{ formatQuantity(position.quantity) }}
      </div>

      <!-- 开仓价 -->
      <div class="num-mono text-right text-text-secondary">
        {{ formatPrice(position.entry_price) }}
      </div>

      <!-- 当前价 -->
      <div class="num-mono text-right text-text-primary">
        {{ formatPrice(position.current_price) }}
      </div>

      <!-- 浮动盈亏（红涨绿跌）+ 收益率 -->
      <div class="text-right">
        <div class="num-mono" :class="directionTextClass(pnlDirection)">
          {{ formatSigned(position.unrealized_pnl) }}
        </div>
        <div class="num-mono text-[10px] text-text-disabled">{{ roeText }}</div>
      </div>

      <!-- 保证金 -->
      <div class="num-mono text-right text-text-secondary">
        {{ formatPrice(position.margin) }}
      </div>

      <!-- 杠杆 -->
      <div
        class="num-mono text-right"
        :class="position.leverage >= 100 ? 'text-up' : 'text-text-secondary'"
      >
        {{ formatLeverage(position.leverage) }}
      </div>

      <!-- 风险指示点（把「离爆仓多远」压缩成一个颜色） -->
      <div class="flex justify-center">
        <span
          class="h-2 w-2 rounded-full"
          :style="{ backgroundColor: riskColor(risk.level) }"
          :title="risk.label"
        />
      </div>

      <!-- 平仓按钮 -->
      <!--
        用 @click.stop 阻止冒泡：否则点「平仓」会同时触发整行的展开/收起，
        导致弹确认框的同时行还展开了（视觉上很乱）。
      -->
      <button
        v-if="closable"
        type="button"
        class="shrink-0 rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-text-secondary transition-colors hover:border-danger/50 hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="disabled"
        title="平掉该持仓（全平）"
        @click.stop="requestClose()"
      >
        平仓
      </button>
      <!--
        ★ 策略仓：显示一个**标签**而不是禁用按钮。
          禁用按钮会让玩家反复点（以为等一会儿就能平），
          而真相是这笔仓轮不到他平（只能由 AI 发出卖出信号）。
      -->
      <span
        v-else
        class="shrink-0 rounded-tag border border-accent/40 px-1.5 py-0.5 text-[10px] text-accent"
        data-testid="position-strategy-hold"
        title="AI 策略仓：不能手动平仓，只能等 AI 自己平"
      >
        AI 持有
      </span>
    </div>

    <!-- ================= 展开：细节 ================= -->
    <div
      v-if="expanded"
      class="grid gap-x-4 gap-y-1 border-t border-border/40 bg-bg-primary/40 px-6 py-2 text-[11px] sm:grid-cols-2"
    >
      <!-- 强平价 -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">强平价</span>
        <span v-if="liquidationPrice !== null" class="num-mono text-text-primary">
          {{ formatPrice(liquidationPrice) }}
        </span>
        <span v-else class="text-text-disabled" :title="liquidationUnavailableReason ?? ''">—</span>
      </div>

      <!-- 距强平价的空间 -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">距强平空间</span>
        <span
          v-if="distance !== null"
          class="num-mono"
          :class="Math.abs(distance) < 0.05 ? 'text-danger' : 'text-text-primary'"
        >
          {{ distance > 0 ? '+' : '' }}{{ (distance * 100).toFixed(2) }}%
        </span>
        <span v-else class="text-text-disabled">—</span>
      </div>

      <!-- 保证金率（账户级，来自后端） -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">
          账户保证金率
          <span class="text-[10px] text-text-disabled">（账户整体）</span>
        </span>
        <span class="num-mono" :class="riskTextClass(risk.level)">
          <!-- risk.ratio 是小数比率，formatPercent 内部已 ×100（不要再乘） -->
          {{ risk.ratio === null ? '—' : formatPercent(risk.ratio) }}
        </span>
      </div>

      <!-- 名义价值 -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">名义价值</span>
        <span class="num-mono text-text-secondary">{{ formatPrice(position.notional) }}</span>
      </div>

      <!-- 持仓 ID（排查问题时有用；玩家看不太懂但占地小） -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">持仓 ID</span>
        <span class="num-mono text-text-disabled">#{{ position.id }}</span>
      </div>

      <!-- 爆仓线提示 -->
      <div class="flex items-center justify-between gap-2">
        <span class="text-text-secondary">爆仓线</span>
        <span class="num-mono text-text-disabled">
          <!-- maintenanceMargin = 0.005（小数比率）→ 显示「0.50%」；旧代码多乘一次 100 会显示 50% -->
          保证金率 ≤ {{ formatPercent(maintenanceMargin) }}
        </span>
      </div>

      <!-- 强平价缺失的原因：把「—」解释清楚，而不是丢一个空白 -->
      <p
        v-if="liquidationUnavailableReason"
        class="col-span-full rounded-btn border border-border/60 bg-bg-secondary/60 px-2 py-1 text-[10px] leading-relaxed text-text-disabled"
      >
        {{ liquidationUnavailableReason }}
      </p>
    </div>
  </div>
</template>

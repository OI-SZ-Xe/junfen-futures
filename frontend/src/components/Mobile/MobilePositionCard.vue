<!--
  文件路径: frontend/src/components/Mobile/MobilePositionCard.vue
  用途: **手机端单笔持仓卡片** —— 一张卡一个持仓，左滑露出平仓操作。

  为什么是卡片而不是表格
  ------------------------------------------------------------------
  PC 的持仓行是 9 列网格（品种/数量/开仓价/当前价/浮亏/保证金/杠杆/风险/操作）。
  375px 宽下这 9 列每列只有 40px —— 数字会被截断，而且**横向滚动**在金融界面上
  是灾难（玩家会把“滚动”误当成“行情在动”）。
  卡片把信息按**优先级**竖向重排：
    第一行（最大）：品种 + 方向 + 浮盈亏（玩家最关心的两个数）
    第二行：数量 @ 开仓价 → 当前价
    第三行（次要）：保证金 / 杠杆 / 风险点
  展开后：强平价、距强平空间、保证金率、名义价值、持仓 ID（排查用）。

  ★★ 左滑平仓的手势实现（原生 Touch Events，不引依赖）
    结构：外层 `overflow-hidden` 的容器 + 内层可平移的卡片 +
          右侧固定宽度的「平仓」按钮（藏在卡片下面）。
    手势：`touchstart` 记起点 → `touchmove` 算位移并水平平移卡片 →
          `touchend` 判断：
            · 位移 > 44px（ACTION_REVEAL_PX）→ 吸附到「露出」位置；
            · 位移 < -8px（往回滑）→ 收起；
            · 否则回弹到上一次状态。
    ⚠️ **纵向滚动优先**：只有横向位移明显大于纵向时才接管手势
       （见 AXIS_LOCK_PX），否则会把页面滚动“吃掉”，玩家滑不动列表。
    ⚠️ 用 `touch-action: pan-y` 告诉浏览器「横向归我，纵向归你」。

  ★ 为什么**同时**保留一个可见的平仓按钮（展开区里）
    纯手势操作有可发现性问题：新玩家不知道该左滑。
    因此：
      · 卡片上有一行提示「← 左滑平仓」（首次可见，暗示手势存在）；
      · 展开区里放一个完整的「平仓」按钮（≥44px），不做手势也能平仓。
    两个入口走的是**同一个 emit**，不存在两套逻辑。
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
    /** 账户**可用**余额（估算强平价用） */
    balance?: number | null
    /** 账户里未平仓持仓总数（>1 时单笔强平价无定义，见 PC 端 PositionItem 的说明） */
    openCount?: number
    /**
     * 该笔持仓自己的爆仓线（比率）。
     * ★ 必须传 `positionStore.marginForPosition(position)`（A145 按杠杆分档锁定），
     *   用统一的 0.005 会把低杠杆仓显示成“离爆仓还很远”。
     */
    maintenanceMargin?: number
    /** 是否禁用操作（全局提交中） */
    disabled?: boolean
  }>(),
  { balance: null, openCount: 1, maintenanceMargin: 0.005, disabled: false },
)

const emit = defineEmits<{
  /** 请求平仓（父组件负责确认与调用） */
  (e: 'close', position: Position): void
}>()

const symbolStore = useSymbolStore()

// ===========================================================================
// 手势常量
// ===========================================================================
/** 露出平仓按钮的横向拖拽阈值（px）。44px = 一个触摸目标宽，手感上“明显是往左拖” */
const ACTION_REVEAL_PX = 44
/** 判定为「横向手势」的最小位移：小于它就当作点击/纵向滚动 */
const AXIS_LOCK_PX = 8
/** 平仓按钮的宽度（与模板里的 w-[88px] 必须一致） */
const ACTION_WIDTH_PX = 88

// ===========================================================================
// 状态
// ===========================================================================
/** 是否展开详情 */
const expanded = ref(false)
/** 平仓操作是否已露出（吸附态） */
const revealed = ref(false)
/** 拖动中的实时位移（屏幕 px，向右为正） */
const dragX = ref(0)
/** 是否正在拖动（用于关掉过渡动画） */
let dragging = false
/** 手势起点与「轴向锁定」结果 */
let startX = 0
let startY = 0
let axisLocked: 'x' | 'y' | null = null

// ===========================================================================
// 派生（与 PC 端 PositionItem 逐项一致，只是呈现方式不同）
// ===========================================================================
const symbolName = computed(() => symbolStore.nameOf(props.position.symbol))
const sideLabel = computed(() => (props.position.side === 'long' ? '多' : '空'))

const pnlDirection = computed<1 | -1 | 0>(() => {
  const pnl = props.position.unrealized_pnl
  if (pnl === 0) return 0
  return pnl > 0 ? 1 : -1
})

/** 收益率（后端已算；比率进、formatPercent 内部 ×100 —— 不要再乘） */
const roeText = computed(() =>
  props.position.roe === null || props.position.roe === undefined
    ? '—'
    : formatPercent(props.position.roe),
)

const liquidationPrice = computed<number | null>(() =>
  estimateAccountLiquidationPrice([props.position], props.balance, props.maintenanceMargin),
)

const liquidationUnavailableReason = computed<string | null>(() => {
  if (liquidationPrice.value !== null) return null
  if (props.openCount > 1) {
    return `账户有 ${props.openCount} 笔持仓，强平按账户整体判定，单笔没有确定的强平价`
  }
  if (props.balance === null || props.balance === undefined) return '尚未取到账户余额'
  return '无法估算'
})

const distance = computed(() =>
  liquidationDistance(liquidationPrice.value, props.position.current_price),
)

/** 单笔风险（粗估，仅用于着色；真正的爆仓判定永远是后端账户级） */
const risk = computed(() => {
  const price = liquidationPrice.value
  const current = props.position.current_price
  if (price === null || !Number.isFinite(current) || current === 0) {
    return assessMarginRatio(null, props.maintenanceMargin)
  }
  const gap = Math.abs((price - current) / current)
  return assessMarginRatio(gap * props.position.leverage, props.maintenanceMargin)
})

/** 卡片实际位移：拖动中跟手，松手后吸附到 0 或 -ACTION_WIDTH */
const translateX = computed(() => {
  if (dragging) {
    // 只允许向左（负）拖动，向右拖不动（回弹由 CSS transition 处理）
    return Math.max(-ACTION_WIDTH_PX, Math.min(0, dragX.value))
  }
  return revealed.value ? -ACTION_WIDTH_PX : 0
})

// ===========================================================================
// 手势
// ===========================================================================
function onTouchStart(event: TouchEvent): void {
  if (props.disabled || event.touches.length !== 1) return
  startX = event.touches[0].clientX
  startY = event.touches[0].clientY
  axisLocked = null
  // 起点位移以“当前吸附位置”为基准，否则第二次左滑会从头算
  dragX.value = revealed.value ? -ACTION_WIDTH_PX : 0
}

function onTouchMove(event: TouchEvent): void {
  if (props.disabled || event.touches.length !== 1) return
  const dx = event.touches[0].clientX - startX
  const dy = event.touches[0].clientY - startY

  // ★ 轴向锁定：只判定一次，之后不再改（避免手势中途抖动导致来回切换）
  if (axisLocked === null) {
    if (Math.abs(dx) < AXIS_LOCK_PX && Math.abs(dy) < AXIS_LOCK_PX) return
    // 纵向更明显 → 让浏览器滚列表，本卡不参与
    axisLocked = Math.abs(dx) > Math.abs(dy) ? 'x' : 'y'
    if (axisLocked === 'x') dragging = true
  }
  if (axisLocked !== 'x') return

  // 平移量 = 起点基准 + 本次位移
  const base = revealed.value ? -ACTION_WIDTH_PX : 0
  dragX.value = base + dx
}

function onTouchEnd(): void {
  if (!dragging) {
    axisLocked = null
    return
  }
  // 从 0 向左拖超过阈值 → 露出；否则收起（含“往右滑收起”）
  const moved = -dragX.value
  revealed.value = moved > ACTION_REVEAL_PX
  dragging = false
  axisLocked = null
}

/** 点击卡片主体：展开详情（左滑后点击任意处先收起，符合直觉） */
function onCardTap(): void {
  if (revealed.value) {
    revealed.value = false
    return
  }
  expanded.value = !expanded.value
}

/** 请求平仓（手势与按钮共用同一个出口） */
function requestClose(): void {
  if (props.disabled) return
  revealed.value = false
  emit('close', props.position)
}
</script>

<template>
  <!--
    ★ 结构：外层 overflow-hidden 裁剪 → 右侧平仓按钮（绝对定位在底层）
             → 可平移的卡片（上层）
      click / touch 事件都绑在卡片上：按钮被卡片盖住，
      因此「没有露出来的时候点不到它」是天然成立的（不需要额外判断）。
  -->
  <div class="relative overflow-hidden rounded-card border border-border bg-bg-secondary">
    <!-- ============ 底层：平仓操作（左滑露出） ============ -->
    <button
      type="button"
      class="absolute inset-y-0 right-0 flex w-[88px] items-center justify-center bg-danger-solid text-caption font-medium text-white active:opacity-80 disabled:opacity-50"
      :disabled="disabled"
      title="平掉该持仓（全平）"
      @click="requestClose()"
    >
      平仓
    </button>

    <!-- ============ 上层：卡片主体 ============ -->
    <div
      class="touch-pan-y relative bg-bg-secondary transition-transform duration-200 ease-out"
      :style="{ transform: `translateX(${translateX}px)` }"
      :class="dragging ? '!transition-none' : ''"
      @touchstart.passive="onTouchStart"
      @touchmove.passive="onTouchMove"
      @touchend="onTouchEnd"
      @touchcancel="onTouchEnd"
      @click="onCardTap()"
    >
      <!-- ---------- 第一行：品种 / 方向 / 浮盈亏（最大字号） ---------- -->
      <div class="flex items-center justify-between gap-2 px-3 pt-2.5">
        <div class="flex min-w-0 items-center gap-2">
          <span class="truncate text-title-sm text-text-primary">{{ symbolName }}</span>
          <span
            class="shrink-0 rounded-tag border px-1.5 py-0.5 text-[10px]"
            :class="position.side === 'long' ? 'border-up/40 text-up' : 'border-down/40 text-down'"
          >
            {{ sideLabel }}
          </span>
          <span
            class="num-mono shrink-0 rounded-tag border border-border px-1.5 py-0.5 text-[10px] text-text-secondary"
          >
            {{ formatLeverage(position.leverage) }}
          </span>
        </div>

        <!-- 风险点 + 展开箭头 -->
        <div class="flex shrink-0 items-center gap-2">
          <span
            class="h-2.5 w-2.5 rounded-full"
            :style="{ backgroundColor: riskColor(risk.level) }"
            :title="risk.label"
          />
          <span class="text-[10px] text-text-disabled">{{ expanded ? '▾' : '▸' }}</span>
        </div>
      </div>

      <!-- ---------- 第二行：浮盈亏（关键数字 20px）+ 收益率 ---------- -->
      <div class="flex items-baseline justify-between gap-2 px-3 pt-1">
        <div class="flex items-baseline gap-2">
          <!-- ★ 关键数字 ≥20px（用户明确要求） -->
          <span class="num-mono text-num-md" :class="directionTextClass(pnlDirection)">
            {{ formatSigned(position.unrealized_pnl) }}
          </span>
          <span class="num-mono text-caption text-text-disabled">{{ roeText }}</span>
        </div>
        <span class="text-[10px] text-text-disabled">
          {{ formatLeverage(position.leverage) }} · 保证金
          <span class="num-mono">{{ formatPrice(position.margin) }}</span>
        </span>
      </div>

      <!-- ---------- 第三行：数量 @ 开仓价 → 当前价 ---------- -->
      <div class="flex items-center justify-between gap-2 px-3 pb-2 pt-1 text-caption">
        <span class="num-mono text-text-secondary">
          {{ formatQuantity(position.quantity) }} 手 @ {{ formatPrice(position.entry_price) }}
        </span>
        <span class="num-mono text-text-primary">
          现价 {{ formatPrice(position.current_price) }}
        </span>
      </div>

      <!-- ---------- 手势提示（可发现性） ---------- -->
      <p
        v-if="!expanded && !revealed"
        class="border-t border-border/40 px-3 py-1 text-right text-[10px] text-text-disabled"
      >
        ← 左滑平仓
      </p>

      <!-- ---------- 展开：细节 + 备用平仓按钮 ---------- -->
      <div
        v-if="expanded"
        class="grid gap-x-4 gap-y-1.5 border-t border-border/40 bg-bg-primary/40 px-3 py-2 text-caption"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="text-text-secondary">强平价</span>
          <span v-if="liquidationPrice !== null" class="num-mono text-text-primary">
            {{ formatPrice(liquidationPrice) }}
          </span>
          <span v-else class="text-text-disabled" :title="liquidationUnavailableReason ?? ''">—</span>
        </div>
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
        <div class="flex items-center justify-between gap-2">
          <span class="text-text-secondary">账户保证金率</span>
          <span class="num-mono" :class="riskTextClass(risk.level)">
            {{ risk.ratio === null ? '—' : formatPercent(risk.ratio) }}
          </span>
        </div>
        <div class="flex items-center justify-between gap-2">
          <span class="text-text-secondary">名义价值</span>
          <span class="num-mono text-text-secondary">{{ formatPrice(position.notional) }}</span>
        </div>
        <div class="flex items-center justify-between gap-2">
          <span class="text-text-secondary">爆仓线</span>
          <span class="num-mono text-text-disabled">
            保证金率 ≤ {{ formatPercent(maintenanceMargin) }}
          </span>
        </div>

        <p
          v-if="liquidationUnavailableReason"
          class="rounded-btn border border-border/60 bg-bg-secondary/60 px-2 py-1 text-[10px] leading-relaxed text-text-disabled"
        >
          {{ liquidationUnavailableReason }}
        </p>

        <!--
          ★ 备用平仓入口（≥44px）：
            手势有可发现性问题，必须保留一条**不需要手势**的路径 ——
            否则“左滑”没被发现的玩家会以为手机端不能平仓。
        -->
        <button
          type="button"
          class="min-h-touch mt-1 w-full rounded-btn border border-danger/50 text-caption font-medium text-danger transition-colors active:bg-danger/10 disabled:opacity-40"
          :disabled="disabled"
          @click.stop="requestClose()"
        >
          平仓（全部）
        </button>
      </div>
    </div>
  </div>
</template>

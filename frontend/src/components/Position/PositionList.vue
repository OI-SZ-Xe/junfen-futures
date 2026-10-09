<!--
  文件路径: frontend/src/components/Position/PositionList.vue
  用途: 持仓列表 —— 表头（含一键全平）+ 逐行持仓 + 空状态。

  需求对照
  ------------------------------------------------------------------
   · 表格布局：品种、方向、数量、开仓价、当前价、浮动盈亏、保证金、杠杆、操作
       → 表头列与 PositionItem 的列**必须一一对应**（列宽用同一套 grid 模板，
         见下方 COLUMNS 常量）。历史教训：表头与数据行各写一套 grid，
         两边一改就错列，且很难一眼看出来。
   · 浮动盈亏红涨绿跌        → PositionItem 负责
   · 每行右侧「平仓」按钮（全平）→ PositionItem 发出 close 事件，本组件确认后调用
   · 表头右上角「一键全平」（红色，二次确认）→ 表头右侧按钮
   · 空状态提示「暂无持仓」   → 见空状态块

  ★ 两个交互决定
   1) **点击行会展开细节，点击「平仓」不会展开**（PositionItem 里用了 @click.stop），
      否则点平仓时行会同时展开，视觉很乱。
   2) **平仓确认框里显示预估盈亏**。直接平仓是不可逆的，
      玩家在点确认前应该看到「这一下大概亏多少」，而不是平完才知道。
      注意：这里显示的是**当前浮盈**，不是最终结算值
      （成交价与当前价之间会有微小差异，最终以后端返回为准）。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed } from 'vue'

import PositionItem from './PositionItem.vue'

import { usePositionStore } from '@/stores'
import { formatMoney, formatPercent, formatSigned } from '@/utils/format'
import { assessMarginRatio, riskColor, riskTextClass } from '@/utils/risk'
import type { Position } from '@/types/model'

withDefaults(
  defineProps<{
    /** 列表高度模式：fit = 自适应父容器；fixed 由父容器给高度 */
    dense?: boolean
  }>(),
  { dense: false },
)

const positionStore = usePositionStore()

/**
 * 表格列宽模板。
 *
 * ★ 与 PositionItem 里的 grid-cols 必须完全一致（见文件头说明）。
 *   抽成常量后，改列宽只需改这一处；但由于 Vue 模板里用动态 class
 *   无法参与 Tailwind 的 JIT 静态扫描，这里用**字面量**写在两处，
 *   并靠这条注释建立对应关系。
 *   列：品种 | 数量 | 开仓价 | 当前价 | 浮动盈亏 | 保证金 | 杠杆 | 风险 | 操作
 */
const GRID_COLUMNS =
  'grid-cols-[1.4fr_0.6fr_1fr_1fr_1fr_1.2fr_1fr_0.7fr_auto]'

/** 账户汇总 */
const summaryText = computed(() => {
  const store = positionStore
  return {
    count: store.positionCount,
    margin: store.totalMargin,
    pnl: store.totalUnrealizedPnl,
    equity: store.accountEquity,
    ratio: store.marginRatio,
  }
})

/** 账户级风险（基于后端返回的保证金率，权威值） */
const risk = computed(() =>
  assessMarginRatio(positionStore.marginRatio, positionStore.maintenanceMargin),
)

/** 保证金率进度条的填充宽度（把 0~100% 映射成 0~100% 宽度；超过 100% 截断） */
const ratioBarWidth = computed(() => {
  const ratio = positionStore.marginRatio
  if (ratio === null || !Number.isFinite(ratio)) return 0
  return Math.min(100, Math.max(0, ratio * 100))
})

// ===========================================================================
// 平仓
// ===========================================================================
/** 平掉单笔持仓（带二次确认 + 预估盈亏） */
async function handleClose(position: Position): Promise<void> {
  const symbolName = position.symbol
  const pnl = position.unrealized_pnl
  const isProfit = pnl > 0

  try {
    await ElMessageBox.confirm(
      `确定平掉 ${symbolName} 的 ${position.quantity} 手${
        position.side === 'long' ? '多单' : '空单'
      }？\n` +
        `当前浮动盈亏：${formatSigned(pnl)}` +
        (isProfit ? '（盈利）' : '（亏损）') +
        '\n实际成交价以当前行情为准。',
      '确认平仓',
      {
        confirmButtonText: '全部平仓',
        cancelButtonText: '取消',
        type: isProfit ? 'info' : 'warning',
        // 让换行生效（默认会把 \n 显示成空格）
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return // 玩家取消
  }

  const result = await positionStore.closePosition(position.id)
  if (!result) {
    ElMessage.error(positionStore.lastError ?? '平仓失败')
    return
  }

  ElMessage.success(
    `已平 ${result.quantity} 手，盈亏 ${formatSigned(result.pnl)}，手续费 ${formatMoney(result.fee)}`,
  )
}

/** 一键全平（红色按钮 + 二次确认） */
async function handleCloseAll(): Promise<void> {
  if (!positionStore.hasPositions) {
    ElMessage.info('当前没有持仓')
    return
  }

  const totalPnl = positionStore.totalUnrealizedPnl
  try {
    await ElMessageBox.confirm(
      `确定平掉**全部 ${positionStore.positionCount} 笔**持仓？\n` +
        `合计浮动盈亏：${formatSigned(totalPnl ?? 0)}\n` +
        '平仓顺序为「亏损最大优先」（与爆仓强平一致）。',
      '一键全平',
      {
        confirmButtonText: '全部平仓',
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return
  }

  const result = await positionStore.closeAll()
  if (!result) {
    ElMessage.error(positionStore.lastError ?? '平仓失败')
    return
  }

  ElMessage.success(
    result.closed_count > 0
      ? `已平 ${result.closed_count} 笔，合计盈亏 ${formatSigned(result.total_pnl)}`
      : result.message,
  )
}
</script>

<template>
  <section
    class="flex min-h-0 flex-col border-t border-border bg-bg-secondary"
    data-tour="position-list"
  >
    <!-- ================= 表头 ================= -->
    <header
      class="flex h-8 shrink-0 items-center justify-between border-b border-border px-2"
    >
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">持仓</h3>
        <span v-if="summaryText.count > 0" class="text-[11px] text-text-secondary">
          {{ summaryText.count }} 笔
        </span>
        <!-- 账户级风险徽标：把「离爆仓多远」放在最显眼的位置 -->
        <span
          v-if="summaryText.count > 0 && summaryText.ratio !== null"
          class="num-mono rounded-tag border px-1.5 py-0.5 text-[10px]"
          :class="riskTextClass(risk.level)"
          :style="{ borderColor: riskColor(risk.level) }"
          :title="`账户保证金率（账户整体判定）；爆仓线 ${formatPercent(
            positionStore.maintenanceMargin,
          )}`"
        >
          <!--
            ⚠️ 口径（本轮修复的 P0）：`margin_ratio` / `maintenance_margin` 都是
               **小数比率**（0.005 = 0.5%），而 formatPercent 内部已 ×100。
               旧代码在这里写了 `* 100`，于是保证金率显示成 ×10000
               （现场：1,041,776.32%）、爆仓线显示成 50%。
          -->
          保证金率 {{ formatPercent(summaryText.ratio ?? 0) }}
        </span>
      </div>

      <div class="flex items-center gap-2">
        <!-- 合计浮盈 -->
        <span class="num-mono text-[11px]" :class="
          (summaryText.pnl ?? 0) > 0 ? 'text-up' : (summaryText.pnl ?? 0) < 0 ? 'text-down' : 'text-text-secondary'
        ">
          {{ formatSigned(summaryText.pnl ?? 0) }}
        </span>

        <!-- 一键全平（需求要求：红色 + 二次确认） -->
        <button
          type="button"
          class="rounded-btn border border-danger/50 px-2 py-0.5 text-[11px] text-danger transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-40"
          :disabled="!positionStore.hasPositions || positionStore.submitting"
          title="平掉全部持仓"
          @click="handleCloseAll"
        >
          一键全平
        </button>
      </div>
    </header>

    <!-- ================= 列标题 ================= -->
    <div
      v-if="summaryText.count > 0"
      class="grid shrink-0 items-center gap-2 border-b border-border/60 px-2 py-1 text-[10px] uppercase text-text-disabled"
      :class="GRID_COLUMNS"
    >
      <div>品种 / 方向</div>
      <div class="text-right">数量</div>
      <div class="text-right">开仓价</div>
      <div class="text-right">当前价</div>
      <div class="text-right">浮动盈亏</div>
      <div class="text-right">保证金</div>
      <div class="text-right">杠杆</div>
      <div class="text-center">风险</div>
      <div />
    </div>

    <!-- ================= 列表 ================= -->
    <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
      <!-- 加载中（首次） -->
      <div
        v-if="positionStore.loadingPositions && summaryText.count === 0"
        class="flex h-full items-center justify-center"
      >
        <span class="text-caption text-text-secondary">加载持仓中…</span>
      </div>

      <!-- 空状态 -->
      <div
        v-else-if="summaryText.count === 0"
        class="flex h-full flex-col items-center justify-center gap-1 py-4"
      >
        <span class="text-xl">📭</span>
        <span class="text-caption text-text-secondary">暂无持仓</span>
        <span class="text-[11px] text-text-disabled">
          在右侧下单面板选择品种与方向即可开仓
        </span>
      </div>

      <!-- 逐行 -->
      <PositionItem
        v-for="position in positionStore.positions"
        :key="position.id"
        :position="position"
        :balance="positionStore.balance"
        :open-count="summaryText.count"
        :maintenance-margin="positionStore.maintenanceMargin"
        :disabled="positionStore.submitting"
        @close="handleClose"
      />
    </div>

    <!-- ================= 汇总条 ================= -->
    <footer
      v-if="summaryText.count > 0"
      class="flex shrink-0 flex-col gap-1 border-t border-border px-2 py-1.5"
    >
      <div class="flex items-center justify-between text-[11px]">
        <span class="text-text-secondary">账户权益</span>
        <span class="num-mono text-text-primary">
          {{ summaryText.equity === null ? '—' : formatMoney(summaryText.equity) }}
        </span>
      </div>
      <div class="flex items-center justify-between text-[11px]">
        <span class="text-text-secondary">占用保证金</span>
        <span class="num-mono text-text-secondary">
          {{ summaryText.margin === null ? '—' : formatMoney(summaryText.margin) }}
        </span>
      </div>

      <!-- 保证金率进度条：直观显示离 0.5% 爆仓线还有多远 -->
      <div class="flex items-center gap-2 text-[10px]">
        <span class="shrink-0 text-text-secondary">距爆仓</span>
        <div class="h-1 flex-1 overflow-hidden rounded-full bg-bg-tertiary">
          <div
            class="h-full rounded-full transition-all"
            :style="{ width: `${ratioBarWidth}%`, backgroundColor: riskColor(risk.level) }"
          />
        </div>
        <span class="num-mono shrink-0" :class="riskTextClass(risk.level)">
          {{ risk.label }}
        </span>
      </div>
    </footer>
  </section>
</template>


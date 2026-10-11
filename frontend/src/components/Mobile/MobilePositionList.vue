<!--
  文件路径: frontend/src/components/Mobile/MobilePositionList.vue
  用途: **手机端持仓列表** —— 卡片流 + 顶部汇总 + 一键全平。

  与 PC 端 PositionList 的关系
  ------------------------------------------------------------------
  · 数据源与动作**完全相同**（同一个 position store：positions / summary /
    closePosition / closeAll / marginForPosition）——
    绝不在手机端另写一套平仓逻辑（那是两套真源时代的教训）。
  · 只是**呈现**不同：PC 是 9 列表格 + 固定表头；手机是竖向卡片流。
  · 两者都保留：PC 用旧的、手机用新的（本轮约束）。

  ★ 平仓确认框为什么放在这里（而不是卡片里）
    卡片发出 `@close(position)` 请求，列表统一弹确认框 ——
    确认逻辑（含预估盈亏文案）只写一份，且与 PC 端保持同一套说法：
    “这一下大概亏多少”必须让玩家在点确认前看到。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed } from 'vue'

import MobilePositionCard from './MobilePositionCard.vue'

import { usePositionStore } from '@/stores'
import { formatMoney, formatPercent, formatSigned } from '@/utils/format'
import { assessMarginRatio, riskTextClass } from '@/utils/risk'
import type { Position } from '@/types/model'

withDefaults(
  defineProps<{
    /**
     * 钱包域（频道资金独立）：不传 = Mode A（默认行为不变）。
     *
     * ★ 与 PC 端 PositionList 的 prop 同名同义 —— 它声明的是
     *   “本实例属于哪个钱包”，而不是“再传一遍 channel_id”
     *   （取数仍只发生在 store 里，见 PC 端该 prop 的说明）。
     */
    channelId?: number
  }>(),
  { channelId: undefined },
)

const positionStore = usePositionStore()

/** 未平仓持仓（已平仓的历史不在这里显示 —— 那属于结算单） */
const openPositions = computed(() => positionStore.positions.filter((p) => p.status === 'open'))

/** 账户级风险（汇总区着色用） */
const accountRisk = computed(() =>
  assessMarginRatio(positionStore.marginRatio, positionStore.accountMaintenanceMargin),
)

/** 合计浮盈 */
const totalPnl = computed(() => positionStore.totalUnrealizedPnl)

/** 汇总区的盈亏方向 */
const totalPnlDirection = computed<1 | -1 | 0>(() => {
  const pnl = totalPnl.value ?? 0
  if (pnl === 0) return 0
  return pnl > 0 ? 1 : -1
})

/**
 * 单笔平仓（含二次确认）。
 *
 * ★ 确认框里带**预估盈亏**：平仓不可逆，玩家应在点确认前看到代价。
 *   ⚠️ 这里显示的是**当前浮盈**，不是最终结算值（成交价与当前价会有微小差异）。
 */
async function handleClose(position: Position): Promise<void> {
  const pnlText =
    position.unrealized_pnl === 0
      ? '预计不赚不亏'
      : `预计${position.unrealized_pnl > 0 ? '盈利' : '亏损'} ${formatMoney(
          Math.abs(position.unrealized_pnl),
        )}`

  try {
    await ElMessageBox.confirm(
      `确定平掉 ${position.symbol} 的这笔持仓？\n\n${pnlText}（不含手续费，最终以后端结算为准）`,
      '平仓确认',
      {
        confirmButtonText: '确认平仓',
        cancelButtonText: '取消',
        type: position.unrealized_pnl < 0 ? 'warning' : 'info',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return // 取消
  }

  const result = await positionStore.closePosition(position.id)
  if (!result) {
    ElMessage.error(positionStore.lastError ?? '平仓失败')
    return
  }
  ElMessage.success(`已平仓，实际盈亏 ${formatSigned(result.pnl)}`)
}

/** 一键全平（只平**当前钱包域**，见 store 的 closeAll） */
async function handleCloseAll(): Promise<void> {
  const count = openPositions.value.length
  if (count === 0) {
    ElMessage.info('当前没有持仓')
    return
  }

  try {
    await ElMessageBox.confirm(
      `确定平掉全部 ${count} 笔持仓？\n\n此举不可撤销，将按「亏损最大优先」逐笔平仓。`,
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
  <div class="flex h-full min-h-0 flex-col" data-tour="mobile-position-list">
    <!-- ================= 汇总（关键数字 ≥20px） ================= -->
    <div class="shrink-0 border-b border-border bg-bg-secondary px-3 py-2.5">
      <div class="flex items-baseline justify-between">
        <span class="text-caption text-text-secondary">合计浮动盈亏</span>
        <!--
          ★ 涨跌语义色（盈红亏绿，与项目全局一致）：
            不能用 riskTextClass（那是风险等级的配色，与盈亏是两个维度）——
            风隦等级高不代表盈利。
        -->
        <span
          class="num-mono text-num-md"
          :class="
            totalPnlDirection > 0
              ? 'text-up'
              : totalPnlDirection < 0
                ? 'text-down'
                : 'text-text-secondary'
          "
        >
          {{ totalPnl === null ? '—' : formatSigned(totalPnl) }}
        </span>
      </div>

      <div class="mt-1 flex items-center justify-between text-caption text-text-secondary">
        <span>
          持仓 <span class="num-mono text-text-primary">{{ openPositions.length }}</span> 笔 ·
          保证金 <span class="num-mono">{{ formatMoney(positionStore.totalMargin ?? 0) }}</span>
        </span>
        <span>
          保证金率
          <span class="num-mono" :class="riskTextClass(accountRisk.level)">
            {{ positionStore.marginRatio === null ? '无持仓' : formatPercent(positionStore.marginRatio) }}
          </span>
        </span>
      </div>

      <!-- 一键全平：≥44px，且只在有持仓时可点 -->
      <button
        type="button"
        class="min-h-touch mt-2 w-full rounded-btn border border-danger/50 text-caption font-medium text-danger transition-colors active:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="openPositions.length === 0 || positionStore.submitting"
        @click="handleCloseAll"
      >
        一键全平（{{ openPositions.length }} 笔）
      </button>
    </div>

    <!-- ================= 卡片流 ================= -->
    <!--
      ⚠️ 卡片之间用 gap（不是 border-bottom）：
         左滑时卡片会平移，若用底边框会露出“断开的线”。
         gap + 每张卡自带圆角边框，滑动时视觉干净。
    -->
    <div class="scrollbar-thin flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto p-3">
      <MobilePositionCard
        v-for="position in openPositions"
        :key="position.id"
        :position="position"
        :balance="positionStore.balance"
        :open-count="openPositions.length"
        :maintenance-margin="positionStore.marginForPosition(position)"
        :disabled="positionStore.submitting"
        @close="handleClose"
      />

      <!-- 空状态 -->
      <div
        v-if="openPositions.length === 0 && !positionStore.loadingPositions"
        class="flex flex-1 flex-col items-center justify-center gap-2 py-10"
      >
        <span class="text-2xl">📭</span>
        <p class="text-caption text-text-secondary">暂无持仓</p>
        <p class="px-6 text-center text-[11px] leading-relaxed text-text-disabled">
          从底部「下单」进入，选好品种与数量后点大红/大绿按钮即可开仓。
        </p>
      </div>

      <!-- 首次加载中 -->
      <div
        v-else-if="positionStore.loadingPositions && openPositions.length === 0"
        class="flex flex-1 items-center justify-center py-10"
      >
        <span class="text-caption text-text-secondary">正在加载持仓…</span>
      </div>
    </div>
  </div>
</template>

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

  ★★ 滚动与表头（本轮修复，原先是真 bug）

   现象：持仓一多，只有最上面的能看见，下面的看不到也滚不动。

   根因：外层 `section` 没有高度（`flex-col` 默认高度 = 内容高）。
       它被放在 `h-[210px]` 的父容器里时，**自身会长到内容那么高**，
       于是内层的 `flex-1 + overflow-y-auto` 永远拿不到约束高度 →
       根本不会出现滚动条，超出部分直接被父容器裁掉（也看不到）。

   修法（两条缺一不可）：
     1) `section` 加 `h-full`（+ `overflow-hidden`）—— 把父容器的高度**接住**，
        这样 `flex-1` 才有确定的高度可分配，内部滚动才成立；
     2) 列标题移进滚动容器并 `sticky top-0` —— 滚到下面时仍能看到列名。
        ⚠️ sticky 必须配**不透明底色**（bg-bg-secondary）与 z-index，
           否则行内容会从表头底下透出来（看起来像重叠的鬼影）。

   ⚠️ 空态 / 加载态**留在滚动容器之外**：
      它们用 `h-full` 在剩余空间里垂直居中；若放进滚动容器，
      内容高度会超出容器一屏，凭空多出一条滚动条（实际没东西可滚）。

   ★★ `channelId` prop 的**真实**作用（频道资金独立）
   ------------------------------------------------------------------
   本组件的取数（fetchPositions / closeAll）与展示（positionStore.balance、
   positionStore.positions）全部走 store，而 store 的取数是按
   `positionStore.scopeChannelId` 分域的。

   因此这个 prop 不是“再传一遍参数”（那是重复且会分叉的真源），
   而是**声明：本实例属于哪个钱包域**——作用有三个：
     1) 父组件忘了调 `setScope` 时自动补上（否则会显示**大厅**的仓与余额，
        而页面在频道里 —— 两边都有值、全都错，且不报错）；
     2) 作为**接线自检**：与 store 当前域不一致时在控制台提醒（见下）；
     3) 让组件能单独使用（不必依赖调用方记住一句隐形的初始化）。

   ⚠️ **不传 = Mode A**（默认行为不变）：不传时本组件**不做任何声明**，
      也不会去改 store 的域 —— Home.vue / GamePositions.vue 等旧调用点
      因此完全不受影响。

   ⚠️ 声明时机：只在 onMounted / prop 变化时设。
      频道页在 `<script setup>` 顶部（**同步**）就设好了域，
      所以这个补声明在正常路径下永远是个空操作；
      一旦它真的生效了，下面的 warn 会指出来（接线错了却不报错最危险）。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, watch } from 'vue'

import PositionItem from './PositionItem.vue'

import { usePositionStore } from '@/stores'
import { formatMoney, formatPercent, formatSigned } from '@/utils/format'
import { assessMarginRatio, riskColor, riskTextClass } from '@/utils/risk'
import type { Position } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 紧凑模式（预留给窄栏；目前不影响布局） */
    dense?: boolean
    /**
     * 钱包域（频道资金独立）：不传 = Mode A（**默认行为不变**）。
     *
     * ★ 它声明的是“本实例属于哪个钱包”，而不是“再传一遍 channel_id”——
     *   真正的取数仍然只发生在 store 里（单一真源，见文件头长说明）。
     */
    channelId?: number
    /**
     * 可选的最大高度（CSS 长度）。
     *
     * ★ 默认 `'none'`：本组件靠 `h-full` **撑满父容器** + 内部滚动。
     *   既有的调用点都已给定高度，且都落在需求要求的 200~300px 区间：
     *     · Home.vue          h-[210px]
     *     · GamePositions.vue h-[260px]
     *     · GameTrade.vue     h-[200px]
     *     · 手机端持仓抽屉      h-[60vh]（抽屉场景希望填满，不该被截短）
     *   因此默认不额外加限制；若将来把它放进一个**高度不受控**的容器
     *   （例如直接丢进普通 div），传 `max-height="min(30vh, 300px)"` 即可 ——
     *   不用改组件。
     */
    maxHeight?: string
  }>(),
  { dense: false, maxHeight: 'none', channelId: undefined },
)

const positionStore = usePositionStore()

/**
 * 手动仓与 AI 策略仓分组（2026-10-16）。
 *
 * ★★ 为什么必须分组（而不是混在一起）：
 *   两种仓的**可操作性完全不同** ——
 *     · 手动仓：玩家可以自己平；
 *     · 策略仓：玩家**不能**平（只能等 AI 发出卖出信号）。
 *   混在一起时，玩家的第一反应是“为什么这行没有平仓按钮 / 为什么平不了”，
 *   而在一个 10 行的列表里逐个看 tooltip 是不现实的。
 *   分组之后，标题就已经回答了这个问题。
 *
 * ⚠️ 判据是后端下发的 `strategy_id`（见 types/model.ts 的说明），
 *    不在前端按品种/杠杆推断 —— 推不出来，且推错就会让玩家平掉 AI 的仓。
 */
const manualPositions = computed(() =>
  positionStore.positions.filter((position) => position.strategy_id == null),
)
const strategyPositions = computed(() =>
  positionStore.positions.filter((position) => position.strategy_id != null),
)

/**
 * 声明钱包域（仅当传了 channelId；不传时什么都不做，见文件头说明）。
 *
 * ⚠️ 为什么需要它：本组件的取数与展示全部走 store，
 *    而 store 按 `scopeChannelId` 分域。若调用方忘了先 setScope，
 *    这里会看到**大厅**的持仓与余额 —— 页面在频道里、数据是大厅的，
 *    两边都有值、全都错，而且不报错。
 */
function declareScope(channelId: number | undefined): void {
  if (channelId === undefined) return
  if (positionStore.scopeChannelId === channelId) return

  // eslint-disable-next-line no-console
  console.warn(
    `[position-list] 父组件未声明钱包域（当前 ${positionStore.scopeChannelId}，期望 ${channelId}）—— 已自动补上。` +
      '频道页应在 setup 阶段同步调用 positionStore.setScope(id)。',
  )
  positionStore.setScope(channelId)
}

onMounted(() => declareScope(props.channelId))
watch(() => props.channelId, (id) => declareScope(id))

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

/** 账户级风险（基于后端返回的保证金率，权威值）
 *
 * ★ A145：门槛改成 `accountMaintenanceMargin`（= 全部持仓门槛的最大值），
 *   它与后端“任意一笔被击穿即强平”的判定逐字等价。
 *   用全局 0.5% 会让账户徽标偏得离谱（低杠杆档是 0.10%，差 5 倍）。
 */
const risk = computed(() =>
  assessMarginRatio(positionStore.marginRatio, positionStore.accountMaintenanceMargin),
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
  <!--
    ★ `h-full min-h-0 overflow-hidden` 是本次滚动修复的关键两行：
      · h-full       —— 接住父容器的高度（否则 section 会长成“内容高”）；
      · min-h-0      —— flex 子项默认 min-height:auto，会阻止收缩到内容以下；
      · overflow-hidden —— 防止内部内容溢出到下面的区块（如结算单）。
  -->
  <section
    class="flex h-full min-h-0 flex-col overflow-hidden border-t border-border bg-bg-secondary"
    :style="{ maxHeight }"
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
          :title="`账户保证金率（账户整体判定）；逐笔爆仓线见各自行（A145 起按杠杆分档）`"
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

    <!-- ================= 列表（有持仓才渲染滚动区） ================= -->
    <!--
      ★ 为什么要 v-if 分成两段（而不是在一个容器里用 v-if 切换）：
        · 有持仓时：列标题作为 sticky 首行 + 逐行数据，整体滚动；
        · 无持仓/加载中：直接占满剩余空间并垂直居中（h-full）。
        若把空态也塞进滚动容器，它自己的 h-full 会超出容器一屏高度，
        于是会凭空多出一条滚动条 —— 而实际上什么可滚的都没有。
    -->
    <div
      v-if="summaryText.count > 0"
      class="scrollbar-thin min-h-0 flex-1 overflow-y-auto overscroll-contain"
    >
      <!--
        列标题：sticky 固定在滚动区顶部（需求指定）。
        ⚠️ 两个细节不能省：
          · 不透明底色（bg-bg-secondary）—— 否则滚过的行会从表头下面透出来；
          · z-10 —— sticky 元素需要显式层级，否则行内的 hover 背景会盖住它。
      -->
      <div
        class="sticky top-0 z-10 grid items-center gap-2 border-b border-border/60 bg-bg-secondary px-2 py-1 text-[10px] uppercase text-text-disabled"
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

      <!-- 逐行 -->
      <!--
        ★ 门槛改成**逐笔**传入（A145）：每笔持仓的爆仓线在开仓时按杠杆锁定，
          1~10 倍是 0.10%、101~1000 倍是 0.50% —— 不能再用账户级的单一值给所有行着色。
      -->
      <!-- ===== 手动仓（玩家可以自己平） ===== -->
      <PositionItem
        v-for="position in manualPositions"
        :key="position.id"
        :position="position"
        :balance="positionStore.balance"
        :open-count="summaryText.count"
        :maintenance-margin="positionStore.marginForPosition(position)"
        :disabled="positionStore.submitting"
        @close="handleClose"
      />

      <!-- ===== AI 策略仓（不可手动平仓） ===== -->
      <!--
        ★ 分组标题不是装饰：它是“为什么这行没有平仓按钮”的唯一解释位置。
          没有它，玩家会在一个 10 行的列表里逐行找按钮、然后怀疑界面坏了。
      -->
      <template v-if="strategyPositions.length > 0">
        <div
          class="sticky top-[22px] z-10 flex items-center gap-1.5 border-y border-border/60 bg-bg-secondary px-2 py-1 text-[10px] text-text-secondary"
          data-testid="strategy-positions-header"
        >
          <span>🤖 AI 策略仓</span>
          <span class="text-text-disabled">
            {{ strategyPositions.length }} 笔 · 由 AI 自动平仓，不能手动操作
          </span>
        </div>
        <PositionItem
          v-for="position in strategyPositions"
          :key="position.id"
          :position="position"
          :balance="positionStore.balance"
          :open-count="summaryText.count"
          :maintenance-margin="positionStore.marginForPosition(position)"
          :disabled="positionStore.submitting"
          :closable="false"
          @close="handleClose"
        />
      </template>
    </div>

    <!-- 加载中（首次）：占满剩余空间并居中 -->
    <div
      v-else-if="positionStore.loadingPositions"
      class="flex min-h-0 flex-1 items-center justify-center"
    >
      <span class="text-caption text-text-secondary">加载持仓中…</span>
    </div>

    <!-- 空状态（保持居中不变） -->
    <div
      v-else
      class="flex min-h-0 flex-1 flex-col items-center justify-center gap-1 py-4"
    >
      <span class="text-xl">📭</span>
      <span class="text-caption text-text-secondary">暂无持仓</span>
      <span class="text-[11px] text-text-disabled">
        在右侧下单面板选择品种与方向即可开仓
      </span>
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


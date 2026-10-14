<!--
  文件路径: frontend/src/components/Market/MarketList.vue
  用途: 行情列表面板（交易大厅与频道页共用）。

  ★ 为什么把它抽成组件（而不是在两个页面里各写一份）
    移动端适配需要在「底部抽屉」里再渲染一次行情列表。
    若把这段 80 行模板复制一份，就会出现**两份必须同步维护的行情列表** ——
    改了一处忘了另一处，手机上显示的价格与桌面不一致，
    而这类问题是**静默的**（两边都不报错，只是数字不一样）。

    因此抽成组件：桌面三栏与手机抽屉渲染的是**同一个组件**，
    结构、颜色、格式永远一致。

  ★ 数据来源
    直接读 `symbolStore`（品种表）与 `gameStore`（当前价/涨跌方向），
    不通过 props 传入 —— 因为这两个 store 是全局单例，
    传进来只会增加调用方的样板代码。
    唯一的 props 是「当前选中品种」，因为它属于**页面级状态**
    （同一个列表在两个页面里可能选中不同品种）。

  ★ 频道模式说明
    `isChannel` 为 true 时会在顶部显示一条提示：
    频道内 K 线没有进场前的历史（后端不把频道价写入 K 线存储）。
    这条提示**必须在**频道页出现，否则玩家会以为「图是空的」是 bug。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { useGameStore, useMarketStore, useSymbolStore } from '@/stores'
import {
  directionArrow,
  directionTextClass,
  formatAverage,
  formatPrice,
  formatSignedPercent,
} from '@/utils/format'

const props = withDefaults(
  defineProps<{
    /** 当前选中的品种代码 */
    selected: string
    /** 是否处于频道模式（决定顶部提示文案） */
    isChannel?: boolean
    /** 是否显示顶部的连接状态徽标 */
    showStatusBadge?: boolean
  }>(),
  {
    isChannel: false,
    showStatusBadge: true,
  },
)

const emit = defineEmits<{
  (event: 'select', code: string): void
}>()

const symbolStore = useSymbolStore()
const gameStore = useGameStore()
const marketStore = useMarketStore()

/**
 * ★ 熔断倒计时文案（如 `4:32`）。
 *
 * 为什么用 marketStore 的函数而不是自己算：
 *   全站只有**一处**单位换算（秒 → 分:秒）与向上取整口径，
 *   自己再写一份一定会与 K 线图/下单面板的显示不一致（docs/09 S8）。
 */
function lockText(code: string): string {
  return marketStore.lockCountdownText(code)
}

/** 已拿到行情的品种才显示价格；未拿到时显示「—」而不是 0 */
const rows = computed(() =>
  symbolStore.items.map((symbol) => {
    const price = gameStore.priceOf(symbol.code)
    const direction = gameStore.directionOf(symbol.code)
    const changePct = gameStore.changePctOf(symbol.code, symbol.initial)
    return {
      ...symbol,
      price,
      direction,
      changePct,
      hasPrice: price > 0,
      // ★ 分数系统改造：均分/总分优先取**实时帧**里的值（考试后会变），
      //   没有实时帧（刚进页面、WS 未到）才退回接口缓存的那一份。
      //   ⚠️ 不要再写成 `initial × 10`：那永远只是**开局分**，
      //      考试后分数变了它会纹丝不动（本轮要修的就是这个）。
      impliedAverage: marketStore.averageOf(symbol.code) ?? symbol.impliedAverage ?? null,
      // ★ 行情熔断（2026-10-13）：剩余锁定秒数（0 = 未锁定）。
      //   注意：价格**照常跳动**，熔断只是不让开仓 —— 所以行内仍然显示现价，
      //   额外加一个黄色徽标 + 倒计时。
      lockedSeconds: marketStore.lockSecondsLeft(symbol.code),
      // 吃分红的品种（3 个班级 + 体育）打个「息」标记
      paysDividend: symbolStore.isDividend(symbol.code),
    }
  }),
)

/**
 * 按类型分组：科目 / 班级。
 *
 * ★ 为什么要分组（而不是维持原来的单一列表）：
 *   1) 新手引导需要单独高亮「班级期货」这一组（data-tour="class-symbols"），
 *      扁平列表无法作为一个整体被框住。
 *   2) 班级期货与科目期货的规则不同（班级吃分红、波动更小），
 *      在界面上分开本来就是更清楚的表达。
 *
 * ⚠️ 分组不改变排序：后端返回的就是「前 8 个科目 + 后 3 个班级」，
 *    这里只做筛选，不重排。
 */
const subjectRows = computed(() => rows.value.filter((row) => row.type !== 'class'))
const classRows = computed(() => rows.value.filter((row) => row.type === 'class'))

/** 选中品种名（顶部提示用） */
const selectedName = computed(() => symbolStore.nameOf(props.selected))

/**
 * 连接状态徽标。
 *
 * 「行情中断」是需求指定的文案：连接还在但 tick 断了 ——
 * 这比彻底断开更危险，因为界面上价格是静止的，玩家会以为「行情就是这个价」。
 */
const statusBadge = computed(() => {
  const state = gameStore.connectionState
  if (state === 'stalled') {
    return { text: '行情中断', cls: 'bg-danger/10 text-danger border-danger/40' }
  }
  if (state === 'open') {
    return { text: '实时行情', cls: 'bg-down/10 text-down border-down/40' }
  }
  if (state === 'connecting') {
    return { text: '连接中…', cls: 'bg-bg-tertiary text-text-secondary border-border' }
  }
  if (state === 'reconnecting') {
    return { text: '重连中…', cls: 'bg-warning/10 text-warning border-warning/40' }
  }
  if (state === 'failed') {
    return { text: '连接失败', cls: 'bg-danger/10 text-danger border-danger/40' }
  }
  return { text: '未连接', cls: 'bg-bg-tertiary text-text-secondary border-border' }
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col bg-bg-secondary">
    <!-- ================= 头部 ================= -->
    <header class="flex h-9 shrink-0 items-center justify-between border-b border-border px-3">
      <h2 class="text-title-sm text-text-primary">行情</h2>
      <span v-if="showStatusBadge" class="rounded-tag border px-1.5 py-0.5 text-[11px]" :class="statusBadge.cls">
        {{ statusBadge.text }}
      </span>
    </header>

    <!-- ================= 选中提示 ================= -->
    <!-- 避免「点了行情列表却不知道 K 线在看哪个品种」 -->
    <div
      class="flex h-6 shrink-0 items-center gap-1 border-b border-border px-3 text-[11px] text-text-secondary"
    >
      <span>图表</span>
      <span class="text-accent">{{ selectedName }}</span>
      <span class="text-text-disabled">（点击下方切换）</span>
    </div>

    <!-- ================= 频道模式提示 ================= -->
    <div
      v-if="isChannel"
      class="flex shrink-0 items-center gap-1 border-b border-warning/30 bg-warning/10 px-3 py-1 text-[10px] leading-relaxed text-warning"
    >
      <span>ℹ️</span>
      <span>频道内 K 线由实时行情累积，没有进场前历史。</span>
    </div>

    <!-- ================= 列表 ================= -->
    <!--
      ★ 滚动容器从 <ul> 上移到了外层 div。
        原因：现在有两个 <ul>（科目 / 班级），滚动必须在它们**共同的外层**，
        否则两组会各自滚动。
    -->
    <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto" data-tour="market-list">
      <!-- ---- 科目组 ---- -->
      <ul>
        <li
          v-for="row in subjectRows"
          :key="row.code"
          class="flex cursor-pointer items-center justify-between border-b border-border/50 px-3 py-2 transition-colors duration-500 mobile:py-3"
          :class="[
            row.direction > 0 ? 'bg-up-bg' : row.direction < 0 ? 'bg-down-bg' : 'bg-transparent',
            // 选中态：内描一圈强调色，一眼看出 K 线图在看哪个品种
            selected === row.code ? 'ring-1 ring-inset ring-accent/60' : '',
          ]"
          :title="`查看 ${row.name} 的 K 线`"
          @click="emit('select', row.code)"
        >
          <div class="min-w-0">
            <div class="truncate-1 text-body text-text-primary">
              {{ row.name }}
              <!-- 吃分红的品种打个标记：科目不吃分红，班级与体育吃（文字版 5.7/9.2） -->
              <span
                v-if="row.paysDividend"
                class="ml-1 text-[10px] text-accent"
                title="该品种派发分红"
              >
                息
              </span>
            </div>
            <div class="num-mono text-[11px] text-text-disabled">
              {{ row.code }}
              <!-- ★ 当前分数（科目=均分/班级=平均总分）：实时帧优先。
                   旧文案写的是「科目 = 价格 × 10」—— 那是错的：
                   价格每 500ms 都在抖，而分数只在考试时才变，两者不是同一个量。 -->
              <span
                v-if="row.impliedAverage !== null && row.impliedAverage !== undefined"
                :data-score-code="row.code"
              >
                · 均 {{ formatAverage(row.impliedAverage) }}
              </span>
            </div>
          </div>

          <div class="text-right">
            <!-- 价格：等宽字体，保证跳动时不左右晃 -->
            <div class="num-mono text-num-sm" :class="directionTextClass(row.direction)">
              {{ row.hasPrice ? formatPrice(row.price) : '—' }}
            </div>
            <div class="num-mono text-[11px]" :class="directionTextClass(row.direction)">
              <template v-if="row.changePct !== null">
                {{ directionArrow(row.direction) }}
                {{ formatSignedPercent(row.changePct) }}
              </template>
              <template v-else>—</template>
            </div>
            <!-- ★ 行情熔断：黄色「熔断中」徽标 + 倒计时。
                 位置放在价格列**上方**：开仓被拦这件事与“当前能不能交易”相关，
                 与价格本身无关，所以不挤在价格旁边（价格照常跳动）。 -->
            <div
              v-if="row.lockedSeconds > 0"
              class="mt-0.5 inline-flex items-center gap-1 rounded-tag border border-warning/50 bg-warning/10 px-1 text-[10px] text-warning"
              :data-locked-code="row.code"
              :title="`该品种波动过大，已暂停新开仓 ${lockText(row.code)}（平仓不受影响）`"
            >
              <span>⚡ 熔断中</span>
              <span class="num-mono">{{ lockText(row.code) }}</span>
            </div>
          </div>
        </li>
      </ul>

      <!-- ---- 班级组（可吃分红，新手引导会单独高亮这一组） ---- -->
      <div
        class="border-b border-border bg-bg-tertiary/60 px-3 py-1 text-[10px] tracking-widest text-text-secondary"
      >
        班级 · 可分红
      </div>
      <ul data-tour="class-symbols">
        <li
          v-for="row in classRows"
          :key="row.code"
          class="flex cursor-pointer items-center justify-between border-b border-border/50 px-3 py-2 transition-colors duration-500 mobile:py-3"
          :class="[
            row.direction > 0 ? 'bg-up-bg' : row.direction < 0 ? 'bg-down-bg' : 'bg-transparent',
            selected === row.code ? 'ring-1 ring-inset ring-accent/60' : '',
          ]"
          :title="`查看 ${row.name} 的 K 线`"
          @click="emit('select', row.code)"
        >
          <div class="min-w-0">
            <div class="truncate-1 text-body text-text-primary">
              {{ row.name }}
              <span
                v-if="row.paysDividend"
                class="ml-1 text-[10px] text-accent"
                title="该品种派发分红"
              >
                息
              </span>
            </div>
            <div class="num-mono text-[11px] text-text-disabled">
              {{ row.code }}
              <span
                v-if="row.impliedAverage !== null && row.impliedAverage !== undefined"
                :data-score-code="row.code"
              >
                · 均 {{ formatAverage(row.impliedAverage) }}
              </span>
            </div>
          </div>

          <div class="text-right">
            <div class="num-mono text-num-sm" :class="directionTextClass(row.direction)">
              {{ row.hasPrice ? formatPrice(row.price) : '—' }}
            </div>
            <div class="num-mono text-[11px]" :class="directionTextClass(row.direction)">
              <template v-if="row.changePct !== null">
                {{ directionArrow(row.direction) }}
                {{ formatSignedPercent(row.changePct) }}
              </template>
              <template v-else>—</template>
            </div>
            <!-- ★ 行情熔断：同上（班级也会熔断，它们和科目走同一套逻辑） -->
            <div
              v-if="row.lockedSeconds > 0"
              class="mt-0.5 inline-flex items-center gap-1 rounded-tag border border-warning/50 bg-warning/10 px-1 text-[10px] text-warning"
              :data-locked-code="row.code"
              :title="`该品种波动过大，已暂停新开仓 ${lockText(row.code)}（平仓不受影响）`"
            >
              <span>⚡ 熔断中</span>
              <span class="num-mono">{{ lockText(row.code) }}</span>
            </div>
          </div>
        </li>
      </ul>
    </div>
  </div>
</template>

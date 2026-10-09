<!--
  文件路径: frontend/src/components/Signal/SignalModal.vue
  用途: 信号事件全屏弹窗（期末 / 适应性 / 黑天鹅 / 插针 / 导演公告）。

  展示内容（需求指定）
  ------------------------------------------------------------------
    · 事件名称（如「期末考出分」）
    · 受影响科目及涨跌幅
    · 对**当前持仓**的影响（遍历 positionStore 筛出受影响持仓）
    · 底部「知道了」按钮

  设计要点
  ------------------------------------------------------------------
  1) **半透明遮罩** + 居中卡片：能看见背后的行情在动
     （玩家需要判断"要不要马上处理"，全遮挡会让他失去行情感知）。
  2) **黑天鹅：红闪 + 震动**（需求指定）。红闪用固定色（不跟主题），
     理由同强平弹窗：这是警示语义，浅色主题下也必须刺眼。
  3) **手动关闭**：只能点「知道了」或按 Esc；**不做点遮罩关闭**——
     误触一下就当没看见，那这次通知就白发了。
  4) **金额/百分比一律 .num-mono**：等宽字体，位数对齐。
  5) 排队提示：若队列里还有下一条，底部显示「还有 N 条」——
     否则玩家关掉弹窗后突然又冒一个，会以为界面出问题。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import { usePositionStore, useSignalStore, useSymbolStore } from '@/stores'
import type { SignalSymbol } from '@/stores/signal'
import { directionArrow, formatMoney, formatSignedPercent } from '@/utils/format'

const signalStore = useSignalStore()
const positionStore = usePositionStore()
const symbolStore = useSymbolStore()

/** 当前弹窗 */
const notice = computed(() => signalStore.currentModal)

/** 是否红闪（黑天鹅） */
const isFlash = computed(() => notice.value?.flash === true)
/** 是否轻震 */
const isShake = computed(() => notice.value?.shake === true)

/** 是否显示「还有 N 条」 */
const pendingCount = computed(() => signalStore.pendingModalCount)

// ---------------------------------------------------------------------------
// 受影响品种 → 展示行
// ---------------------------------------------------------------------------
/**
 * 受影响科目行。
 *
 * ★ 涨跌幅的来源：事件的 magnitude。
 *   ⚠️ 幅度是**事件级**的（一次事件一个幅度），而方向是**品种级**的
 *   （引擎按品种分别给方向）。所以每个品种的涨跌 = magnitude × 该品种方向。
 *   若取不到 magnitude（事件消息已过期 / 不是同一事件），
 *   只显示方向箭头、**不显示百分比** —— 宁可少一项，也不要编一个数。
 */
interface AffectedRow {
  code: string
  name: string
  direction: 'up' | 'down' | 'neutral' | null
  /** 带符号的百分比文本；幅度未知时为 null */
  pctText: string | null
}

const affectedRows = computed<AffectedRow[]>(() => {
  const current = notice.value
  if (!current) return []

  return current.symbols.map((item: SignalSymbol) => {
    const magnitude = current.magnitude
    let pctText: string | null = null
    if (magnitude !== null && item.direction && item.direction !== 'neutral') {
      const signed = item.direction === 'up' ? magnitude : -magnitude
      pctText = formatSignedPercent(signed)
    }
    return {
      code: item.code,
      name: symbolStore.nameOf(item.code),
      direction: item.direction,
      pctText,
    }
  })
})

/** 方向 → 文字颜色（红涨绿跌） */
function dirClass(direction: AffectedRow['direction']): string {
  if (direction === 'up') return 'text-up'
  if (direction === 'down') return 'text-down'
  return 'text-text-secondary'
}

// ---------------------------------------------------------------------------
// 对当前持仓的影响
// ---------------------------------------------------------------------------
/**
 * 我在这次事件里的持仓。
 *
 * ★ 为什么必须显示：这是需求里最有价值的一项 —— 玩家真正关心的是
 *   「这次事件让我赚了还是亏了」。只告诉他"数学跌了"是不够的。
 * ★ 浮盈用的是后端给的 `unrealized_pnl`（随行情实时算），不在前端重算。
 */
const myPositions = computed(() => {
  const current = notice.value
  if (!current) return []
  const codes = new Set(current.symbols.map((item) => item.code))
  return positionStore.positions.filter((position) => codes.has(position.symbol))
})

/** 本次事件涉及持仓的合计浮动盈亏 */
const affectedPnl = computed(() =>
  myPositions.value.reduce((sum, position) => sum + position.unrealized_pnl, 0),
)

/** 浮动盈亏的着色（红涨绿跌；0 用中性色） */
function pnlClass(value: number): string {
  if (value > 0) return 'text-up'
  if (value < 0) return 'text-down'
  return 'text-text-secondary'
}

// ---------------------------------------------------------------------------
// 交互
// ---------------------------------------------------------------------------
function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' || event.key === 'Enter') {
    signalStore.dismissModal()
  }
}

watch(
  () => signalStore.hasModal,
  (open) => {
    if (open) window.addEventListener('keydown', onKeydown)
    else window.removeEventListener('keydown', onKeydown)
  },
)

onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))

/** 关闭（队列里还有则自动切到下一条） */
function dismiss(): void {
  signalStore.dismissModal()
}

/** 红闪的动画 key：换一条弹窗时重放动画 */
const flashKey = ref(0)
watch(notice, () => {
  flashKey.value += 1
})
</script>

<template>
  <Teleport to="body">
    <Transition name="signal-modal">
      <div
        v-if="notice"
        :key="notice.id"
        class="signal-mask fixed inset-0 z-[3300] flex items-center justify-center overflow-y-auto p-4"
        :class="{ 'signal-shake': isShake }"
        role="dialog"
        aria-modal="true"
        :aria-label="notice.title"
      >
        <!-- 黑天鹅红闪：铺满全屏的红色脉冲，压在卡片下面 -->
        <div v-if="isFlash" :key="flashKey" class="signal-flash pointer-events-none absolute inset-0" />

        <!-- 卡片 -->
        <div
          class="signal-card relative w-full max-w-md rounded-card border border-border bg-bg-secondary p-5 shadow-2xl"
        >
          <!-- ---------- 标题 ---------- -->
          <div class="mb-3 flex items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="mb-1 flex items-center gap-2">
                <span class="text-title-sm">📣</span>
                <h2 class="truncate-1 text-title text-text-primary">{{ notice.title }}</h2>
              </div>
              <p class="text-[11px] text-text-disabled">
                事件已影响行情，请检查持仓与保证金率
              </p>
            </div>
            <!-- 红闪/震动时给一个显眼的徽标，静态截图也看得出严重性 -->
            <span
              v-if="isFlash"
              class="shrink-0 rounded-tag border border-danger/50 bg-danger/10 px-2 py-0.5 text-[11px] text-danger"
            >
              剧烈
            </span>
          </div>

          <!-- ---------- 正文（后端生成的新闻文案）---------- -->
          <p class="mb-4 whitespace-pre-line text-caption leading-relaxed text-text-secondary">
            {{ notice.content }}
          </p>

          <!-- ---------- 受影响科目及涨跌幅 ---------- -->
          <section v-if="affectedRows.length > 0" class="mb-4">
            <h3 class="mb-2 text-caption text-text-secondary">
              受影响科目
              <span class="text-text-disabled">（{{ affectedRows.length }} 个）</span>
            </h3>
            <ul class="flex flex-wrap gap-1.5">
              <li
                v-for="row in affectedRows"
                :key="row.code"
                class="flex items-center gap-1 rounded-tag border border-border bg-bg-primary px-2 py-1 text-[11px]"
              >
                <span class="text-text-primary">{{ row.name }}</span>
                <span class="num-mono" :class="dirClass(row.direction)">
                  {{ directionArrow(row.direction === 'up' ? 1 : row.direction === 'down' ? -1 : 0) }}
                  <template v-if="row.pctText">{{ row.pctText }}</template>
                </span>
              </li>
            </ul>
            <p v-if="notice.magnitude === null" class="mt-1 text-[10px] text-text-disabled">
              幅度未知（事件消息已过期）—— 只说方向，不编数字
            </p>
          </section>

          <!-- ---------- 对当前持仓的影响 ---------- -->
          <section class="mb-4">
            <h3 class="mb-2 text-caption text-text-secondary">对你的持仓</h3>

            <p v-if="myPositions.length === 0" class="text-[11px] text-text-disabled">
              本次事件不涉及你的持仓（你没有持有受影响品种）。
            </p>

            <div v-else class="flex flex-col gap-1">
              <div
                v-for="position in myPositions"
                :key="position.id"
                class="flex items-center justify-between gap-2 rounded-tag border border-border bg-bg-primary px-2 py-1.5 text-[11px]"
              >
                <span class="min-w-0 truncate-1 text-text-primary">
                  {{ symbolStore.nameOf(position.symbol) }}
                  <span class="text-text-disabled">{{ position.side === 'long' ? '多' : '空' }}</span>
                  <span class="num-mono text-text-secondary">×{{ position.quantity }}</span>
                </span>
                <span class="num-mono shrink-0" :class="pnlClass(position.unrealized_pnl)">
                  {{ formatMoney(position.unrealized_pnl) }}
                </span>
              </div>

              <!-- 合计：一笔一笔看容易漏，给个总额 -->
              <div
                v-if="myPositions.length > 1"
                class="flex items-center justify-between px-2 pt-1 text-[11px] text-text-secondary"
              >
                <span>合计浮动盈亏</span>
                <span class="num-mono" :class="pnlClass(affectedPnl)">
                  {{ formatMoney(affectedPnl) }}
                </span>
              </div>
            </div>
          </section>

          <!-- ---------- 底部按钮 ---------- -->
          <div class="flex items-center justify-between gap-3">
            <span class="text-[10px] text-text-disabled">
              <template v-if="pendingCount > 0">还有 {{ pendingCount }} 条通知</template>
            </span>
            <button
              type="button"
              class="shrink-0 rounded-btn bg-accent px-5 py-2 text-caption font-medium text-white transition-opacity hover:opacity-90 focus:outline-none focus:ring-2 focus:ring-accent/60"
              @click="dismiss"
            >
              知道了
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/*
  遮罩：半透明（需求指定），且**固定深色**而不是用主题变量 ——
  浅色主题下若用浅色遮罩，背后的行情会透过来干扰阅读，
  而白色卡片压在浅遮罩上又缺少层次感。
*/
.signal-mask {
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(2px);
}

/* 卡片在浅色主题下用 bg-secondary（白），深色下用 #161b22 —— 跟随主题
   （这里不写死颜色，只控制遮罩与警示效果）。 */

/* 黑天鹅红闪：两层径向渐变脉冲，压低透明度以免完全盖住行情 */
.signal-flash {
  background:
    radial-gradient(ellipse at 50% 50%, rgba(218, 54, 51, 0.42) 0%, rgba(218, 54, 51, 0) 70%);
  animation: signal-flash-pulse 900ms ease-out 2;
}

@keyframes signal-flash-pulse {
  0% {
    opacity: 0.95;
  }
  100% {
    opacity: 0.15;
  }
}

/* 震动：与强平弹窗同一手感（短促、可感知但不夸张） */
.signal-shake {
  animation: signal-shake 420ms ease-in-out 1;
}

@keyframes signal-shake {
  0%,
  100% {
    transform: translate3d(0, 0, 0);
  }
  20% {
    transform: translate3d(-6px, 2px, 0);
  }
  40% {
    transform: translate3d(6px, -2px, 0);
  }
  60% {
    transform: translate3d(-4px, 1px, 0);
  }
  80% {
    transform: translate3d(4px, -1px, 0);
  }
}

/* 入场：轻微放大，强调"突然出现" */
.signal-modal-enter-active {
  transition:
    opacity 0.18s ease,
    transform 0.18s ease;
}

.signal-modal-leave-active {
  transition: opacity 0.15s ease;
}

.signal-modal-enter-from {
  opacity: 0;
  transform: scale(0.97);
}

.signal-modal-leave-to {
  opacity: 0;
}

/* 无障碍：减少动态效果时取消红闪与震动（保留静态警示色） */
@media (prefers-reduced-motion: reduce) {
  .signal-flash,
  .signal-shake {
    animation: none;
  }
}
</style>

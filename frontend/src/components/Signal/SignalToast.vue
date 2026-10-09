<!--
  文件路径: frontend/src/components/Signal/SignalToast.vue
  用途: 信号事件 Toast（右上角滑入 / 自动消失）—— 小测 / 月考 / 分红到账。

  与 SignalModal 的分工（需求指定）
  ------------------------------------------------------------------
    · Toast  = 轻量提示，**不打断操作**，3~4 秒自动消失
    · Modal  = 全屏弹窗，必须手动确认

  设计要点
  ------------------------------------------------------------------
  1) **自动消失的计时器由本组件负责**，到期后调 store.dismissToast(id)。
     ★ 为什么不放在 store 里用 setTimeout：
       组件卸载后定时器仍在跑会改一个已经不存在的状态；而且 HMR 期间
       会累积出多个定时器，表现为「toast 消失得越来越快」。
       放在组件里就能在 onBeforeUnmount 里一并清掉。
  2) **鼠标悬停暂停计时**：玩家正在读的时候不该消失（贸易界面的通行做法）。
     实现方式是「剩余时间」而不是简单 pause —— 见 startTimer 的说明。
  3) 多条 Toast 纵向堆叠（store 里已限制最多 3 条，避免盖住交易区）。
  4) 月考带**轻震**、分红用**中性偏绿**的强调色 —— 视觉上区分"考试"与"到账"。
-->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { useSignalStore, useSymbolStore } from '@/stores'
import type { SignalNotice } from '@/stores/signal'

const signalStore = useSignalStore()
const symbolStore = useSymbolStore()

/** 每条 toast 的计时器句柄（按 id 存，便于悬停时暂停/恢复） */
const timers = new Map<number, number>()
/** 每条 toast 的剩余毫秒（悬停暂停时用它续上，而不是重新计满） */
const remainings = new Map<number, number>()

/** 触发响应式更新的"当前时间"，仅用于渲染剩余进度条 */
const tick = ref(0)

/** 每条 toast 的开始时间（不参与渲染，只用于算剩余） */
const startedAt = new Map<number, number>()

/**
 * 启动/恢复某条 toast 的倒计时。
 *
 * ★ 为什么维护"剩余时间"而不是直接 setTimeout(duration)：
 *   悬停暂停后再移开，若重新计满，玩家会看到它"多活了一次"；
 *   而按剩余时间续上才是符合直觉的行为（也是交易软件里的常见做法）。
 */
function startTimer(notice: SignalNotice): void {
  clearTimer(notice.id)
  const remaining = remainings.get(notice.id) ?? notice.durationMs
  startedAt.set(notice.id, Date.now())
  remainings.set(notice.id, remaining)

  const handle = window.setTimeout(() => {
    timers.delete(notice.id)
    remainings.delete(notice.id)
    startedAt.delete(notice.id)
    signalStore.dismissToast(notice.id)
  }, remaining)
  timers.set(notice.id, handle)
}

/** 清除某条 toast 的计时器，并把剩余时间存下来（供恢复） */
function clearTimer(id: number): void {
  const handle = timers.get(id)
  if (handle !== undefined) {
    window.clearTimeout(handle)
    timers.delete(id)
  }
  const started = startedAt.get(id)
  if (started !== undefined) {
    const elapsed = Date.now() - started
    const before = remainings.get(id) ?? 0
    remainings.set(id, Math.max(250, before - elapsed))
  }
}

/** 悬停：暂停（并冻结进度条动画） */
function onEnter(notice: SignalNotice): void {
  clearTimer(notice.id)
}

/** 移开：按剩余时间继续 */
function onLeave(notice: SignalNotice): void {
  startTimer(notice)
}

/**
 * 监控 toast 列表变化：新来的开始计时，走掉的清理句柄。
 *
 * ⚠️ 这里不能只用 watch —— 首屏可能已经有排队中的 toast
 *    （例如登录瞬间连推两条），onMounted 时要补一次。
 */
function syncTimers(): void {
  const ids = new Set(signalStore.toasts.map((item) => item.id))
  // 新来的：开始计时
  for (const notice of signalStore.toasts) {
    if (!timers.has(notice.id) && !remainings.has(notice.id)) {
      startTimer(notice)
    }
  }
  // 已消失的：清掉残留句柄（避免 map 无限增长）
  for (const id of Array.from(timers.keys())) {
    if (!ids.has(id)) clearTimer(id)
  }
  for (const id of Array.from(remainings.keys())) {
    if (!ids.has(id)) remainings.delete(id)
  }
}

let tickHandle: number | null = null

onMounted(() => {
  syncTimers()
  // 每 100ms 触发一次重新渲染，用于画剩余进度条（很轻）
  tickHandle = window.setInterval(() => {
    tick.value += 1
  }, 100)
})

/**
 * 列表变化时同步计时器。
 *
 * ★ 必须有这个 watch：push 进来的新 Toast 需要**开始计时**，
 *   否则它会永远挂在屏幕上（不会被自动关掉）。
 *   store 每次都是替换整个数组（不可变更新），所以直接 watch ref 即可。
 */
watch(() => signalStore.toasts, syncTimers)

onBeforeUnmount(() => {
  for (const handle of timers.values()) window.clearTimeout(handle)
  timers.clear()
  remainings.clear()
  startedAt.clear()
  if (tickHandle !== null) window.clearInterval(tickHandle)
})

/** 手动关闭 */
function dismiss(id: number): void {
  clearTimer(id)
  remainings.delete(id)
  signalStore.dismissToast(id)
}

/** 剩余比例（1 → 0），用于底部进度条 */
function remainingRatio(notice: SignalNotice): number {
  // 读取 tick 以建立响应式依赖（否则进度条不会动）
  void tick.value
  const started = startedAt.get(notice.id)
  if (started === undefined) return 1
  const total = notice.durationMs || 1
  const left = Math.max(0, total - (Date.now() - started))
  return left / total
}

/**
 * Toast 图标（按事件类型区分）。
 *
 * ★ 为什么不用 `eventType === 'dividend' ? '💰' : '📣'` 这种二选一：
 *   新增 `dividend_deducted` 后会掉进 `else` 分支显示「📣」——
 *   “你的钱被扣了”配一个喇叭图标，语义完全错位（且不会报错）。
 */
const TOAST_EMOJI: Record<string, string> = {
  dividend: '💰',
  dividend_deducted: '💸',
}

/**
 * 分红到账用绿色强调（钱到账是好消息），分摊用**黄色**提醒。
 *
 * ⚠️ 分摊为什么**不用红色**：本项目里红色是「**涨**」（`--color-up`）的语义色。
 *    拿它表示“扣款”会让玩家一眼看去以为“某个品种涨了”。
 *    这正是 docs/09 里反复出现的那类问题：**同一个颜色承担两种语义**。
 *    黄色（warning）= “注意：账户有一笔支出”，不与涨跌冲突。
 */
function accentClass(notice: SignalNotice): string {
  if (notice.eventType === 'dividend') return 'border-down/50'
  if (notice.eventType === 'dividend_deducted') return 'border-warning/50'
  if (notice.shake) return 'border-warning/50'
  return 'border-border'
}
</script>

<template>
  <Teleport to="body">
    <!-- 多条纵向堆叠；z-index 低于全屏弹窗（3300），高于普通内容 -->
    <TransitionGroup
      name="signal-toast"
      tag="div"
      class="pointer-events-none fixed right-3 top-14 z-[2400] flex w-[min(320px,calc(100vw-24px))] flex-col gap-2"
    >
      <div
        v-for="notice in signalStore.toasts"
        :key="notice.id"
        class="signal-toast pointer-events-auto overflow-hidden rounded-card border bg-bg-secondary shadow-lg"
        :class="accentClass(notice)"
        @mouseenter="onEnter(notice)"
        @mouseleave="onLeave(notice)"
      >
        <div class="flex items-start gap-2 p-3">
          <span class="shrink-0 text-title-sm leading-none">
            {{ TOAST_EMOJI[notice.eventType] ?? '📣' }}
          </span>

          <div class="min-w-0 flex-1">
            <div class="mb-0.5 flex items-center gap-2">
              <span class="truncate-1 text-caption font-medium text-text-primary">
                {{ notice.title }}
              </span>
            </div>
            <p class="line-clamp-3 text-[11px] leading-relaxed text-text-secondary">
              {{ notice.content }}
            </p>
            <!-- 受影响品种（最多列 3 个，多了会撑爆 toast） -->
            <p
              v-if="notice.symbols.length > 0"
              class="mt-1 truncate-1 text-[10px] text-text-disabled"
            >
              {{ notice.symbols.slice(0, 3).map((item) => symbolStore.nameOf(item.code)).join('、') }}
              <span v-if="notice.symbols.length > 3">等 {{ notice.symbols.length }} 个</span>
            </p>
          </div>

          <button
            type="button"
            class="shrink-0 rounded-btn px-1 text-caption text-text-disabled transition-colors hover:text-text-primary"
            title="关闭"
            @click="dismiss(notice.id)"
          >
            ✕
          </button>
        </div>

        <!-- 剩余时间进度条：让玩家预期"还有多久消失"（悬停时停住） -->
        <div class="h-0.5 w-full bg-border">
          <div
            class="h-full bg-accent transition-[width] duration-100 ease-linear"
            :style="{ width: `${remainingRatio(notice) * 100}%` }"
          />
        </div>
      </div>
    </TransitionGroup>
  </Teleport>
</template>

<style scoped>
/* 从右侧滑入（需求指定"右上角滑入"） */
.signal-toast-enter-active {
  transition:
    opacity 0.2s ease,
    transform 0.2s ease;
}

.signal-toast-leave-active {
  transition:
    opacity 0.25s ease,
    transform 0.25s ease;
}

.signal-toast-enter-from {
  opacity: 0;
  transform: translateX(24px);
}

.signal-toast-leave-to {
  opacity: 0;
  transform: translateX(24px);
}

/* 列表重排时平滑移动（避免上一条消失时下面的瞬间跳上去） */
.signal-toast-move {
  transition: transform 0.2s ease;
}
</style>

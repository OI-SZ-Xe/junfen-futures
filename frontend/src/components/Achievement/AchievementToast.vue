<!--
  文件路径: frontend/src/components/Achievement/AchievementToast.vue
  用途: 成就解锁弹窗 —— 从右上角滑入，显示成就名与描述，3 秒后自动滑出。

  需求对照
  ------------------------------------------------------------------
   · 成就解锁弹窗（从右上角滑入）  → Teleport + translateX 过渡
   · 显示成就名和描述               → 见模板
   · 3 秒后自动滑出                → AUTO_DISMISS_MS

  ★★ 三个关键设计决定

  1) **只从 achievement store 的 toastQueue 消费**（唯一队列）
     成就解锁有两个来源：WebSocket 推送 与 借款/还款响应体里的 unlocked。
     若本组件听 WS、LoanPanel 又自己弹响应里的成就，同一个成就可能弹两次，
     而且两边会争抢队列 —— 这正是上一轮强平弹窗踩过的 F11 类问题
     （两个组件各自 watch 同一份数据 → 谁先注册谁先消费）。
     因此：入队口在 store 里唯一，本组件是**唯一消费者**。

  2) **一次只显示一条，显示完再取下一条**（而不是叠一堆）
     成就可能瞬间解锁多个（如高杠杆平仓同时触发「杠杆疯子」与「第一个爆仓」）。
     叠七八个 toast 会糊住整个右上角，反而看不清任何一个。
     排队逐条播放，每条 3 秒，节奏清楚。

  3) **点击可提前关闭**，但不影响后续排队
     玩家可能不想等 3 秒 —— 给它一个「点掉」的出路。
     注意：提前关闭只是**跳过当前这条**，队列里后面的仍会继续播
     （否则玩家点一下就把后面所有成就提示都吞了）。

  ★ z-index 的取值约定（与强平/上天台画面协调）
     强平弹窗 3000 / 上天台 3100。成就 toast 必须在它们**之下**：
     爆仓时玩家最该看的是损失，不是成就。
     因此这里用 2000，并且强平弹窗出现时会盖住 toast（视觉上自然）。
-->

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { useAchievementStore } from '@/stores'

const achievementStore = useAchievementStore()

/** 自动滑出的延迟（需求：3 秒） */
const AUTO_DISMISS_MS = 3000

/** 当前展示的条目 */
const current = ref<{ code: string; name: string; description?: string | null } | null>(null)

/** 是否可见（控制过渡） */
const visible = ref(false)

/** 自动关闭定时器 */
let timer: number | null = null

function clearTimer(): void {
  if (timer !== null) {
    window.clearTimeout(timer)
    timer = null
  }
}

/** 隐藏当前条目（滑出动画结束后再清空数据，避免文字在滑出时消失） */
function hide(): void {
  clearTimer()
  visible.value = false
  // 与 CSS 过渡时长保持一致（280ms）—— 提前清空会让文字在滑出途中消失
  window.setTimeout(() => {
    if (!visible.value) {
      current.value = null
      // 展示下一条（若还有）
      showNext()
    }
  }, 300)
}

/** 从队列取一条并展示 */
function showNext(): void {
  if (visible.value || current.value) return

  const next = achievementStore.shiftToast()
  if (!next) return

  current.value = {
    code: next.code,
    name: next.name,
    description: next.description,
  }

  // 下一帧再置 visible，让过渡真正触发
  // （同一个 tick 里同时改数据与 visible，浏览器会合并成一次绘制 → 没有动画）
  requestAnimationFrame(() => {
    visible.value = true
    clearTimer()
    timer = window.setTimeout(hide, AUTO_DISMISS_MS)
  })
}

/** 点击关闭当前条目 */
function handleClick(): void {
  hide()
}

// ---- 队列变化 → 若当前空闲则开始展示 ----
watch(
  () => achievementStore.toastQueue.length,
  () => {
    if (!visible.value && !current.value) {
      showNext()
    }
  },
)

onMounted(() => {
  // 挂载时队列里可能已经有内容（例如首屏就触发了成就）
  showNext()
})

onBeforeUnmount(() => {
  clearTimer()
})
</script>

<template>
  <!-- Teleport 到 body：toast 必须脱离页面容器，否则会被 overflow/z-index 裁切 -->
  <Teleport to="body">
    <Transition name="ach-toast">
      <div
        v-if="visible && current"
        class="fixed right-4 top-16 z-[2000] w-[280px] cursor-pointer select-none"
        role="status"
        aria-live="polite"
        title="点击关闭"
        @click="handleClick"
      >
        <div
          class="flex items-start gap-2.5 rounded-card border border-warning/50 bg-bg-secondary px-3 py-2.5 shadow-high"
        >
          <!-- 图标：奖杯 + 高亮圈，让它在任何主题下都跳出来 -->
          <div
            class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-warning/15 text-title-md"
          >
            🏆
          </div>

          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5">
              <span class="text-[10px] font-medium uppercase tracking-wider text-warning">
                成就解锁
              </span>
            </div>
            <div class="truncate-1 text-title-sm text-text-primary">{{ current.name }}</div>
            <!--
              描述可能为空（后端 description 可空）。
              为空时不留一行空白 —— 空行会让卡片看起来像没加载完。
            -->
            <p
              v-if="current.description"
              class="mt-0.5 text-[11px] leading-relaxed text-text-secondary"
            >
              {{ current.description }}
            </p>
          </div>
        </div>

        <!-- 底部进度条：3 秒倒计时可视化，让玩家知道什么时候会消失 -->
        <div class="mt-0.5 h-0.5 overflow-hidden rounded-full bg-border">
          <div class="ach-progress h-full bg-warning" />
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/*
  从右上角滑入：translateX 从 120% 到 0，同时淡入。
  为什么用 translateX 而不是 right 值：transform 走合成层，不触发重排，
  在行情频繁刷新的页面上不会引起卡顿。
*/
.ach-toast-enter-active {
  transition:
    transform 280ms cubic-bezier(0.16, 1, 0.3, 1),
    opacity 280ms ease;
}

.ach-toast-leave-active {
  transition:
    transform 240ms ease,
    opacity 240ms ease;
}

.ach-toast-enter-from,
.ach-toast-leave-to {
  transform: translateX(120%);
  opacity: 0;
}

/* 进度条：与 3 秒自动关闭同步（宽度 100% → 0） */
.ach-progress {
  width: 100%;
  animation: ach-countdown 3000ms linear forwards;
}

@keyframes ach-countdown {
  from {
    width: 100%;
  }
  to {
    width: 0%;
  }
}

/* 无障碍：减少动态效果时只做淡入淡出，不做位移与进度条动画 */
@media (prefers-reduced-motion: reduce) {
  .ach-toast-enter-from,
  .ach-toast-leave-to {
    transform: none;
  }

  .ach-progress {
    animation: none;
    width: 100%;
  }
}
</style>

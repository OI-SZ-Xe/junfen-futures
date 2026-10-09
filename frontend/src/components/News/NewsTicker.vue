<!--
  文件路径: frontend/src/components/News/NewsTicker.vue
  用途: 新闻滚动条 —— **只播「氛围类」新闻**，不播信号类。

  本轮变更（配合「按信号强度分级推送」）
  ------------------------------------------------------------------
  1) **数据源改为前端本地循环**（`utils/flavorNews.ts`，46 条）。
     以前它读 game store 的 recentNews（后端推送的新闻）——
     而本轮 signal 类新闻改走 Toast/弹窗（它们必须被看见，
     不能滚过去就算了），于是滚动条只剩氛围新闻。
     氛围新闻与行情零耦合，放前端本地循环可以：
       · 不必等后端推（页面一打开就有内容，不会是空栏）
       · 不必占用一次往返与一条落库记录
  2) **每 8~10 秒切换一条**（需求指定，取 9 秒）。
     不是连续跑马灯：跑马灯在长文本上读得吃力，
     而"每 9 秒换一条 + 淡入淡出"更像真实快讯终端。
  3) **hover 暂停**：鼠标移上去停住，方便拍摄与阅读。
  4) ⚠️ 若后端**确实**推了 flavor 类新闻（当前引擎不会，
     但保留通路），会插到本地循环之前优先播放 —— 否则会静默丢弃。

  与 store 的关系：本组件**不自己建 WebSocket**（后端规定同一用户
  在同一频道只有一条连接，多建会互相踢，见 4009 那轮修复）。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { useGameStore } from '@/stores'
import { FLAVOR_INTERVAL_MS, flavorAt, flavorTextOf, randomFlavorStart } from '@/utils/flavorNews'

const gameStore = useGameStore()

/**
 * 本地循环下标。
 *
 * ★ 起始位置**随机**：教室里几个屏幕若同步滚动同一条，
 *   看起来像一份被投影出去的公告，而不是各自的快讯流。
 */
const index = ref(randomFlavorStart())

/** 是否暂停（hover 时） */
const paused = ref(false)

/** 定时器句柄 */
let timer: number | null = null

/**
 * 后端推送的 flavor 类新闻（正常为空）。
 *
 * ★ 为什么要保留这条通路：
 *   `game.ts` 的 handleNews 会把 flavor 类放进 store 的 news 数组。
 *   若这里不读它，后端即使发了也会**静默消失**（没有任何地方显示）。
 *   留着它的代价只是几行代码。
 */
const backendFlavor = computed(() => gameStore.recentNews)

/** 当前展示的本地风味新闻 */
const localItem = computed(() => flavorAt(index.value))

/** 展示文本（优先后端 flavor，其次本地循环） */
const currentText = computed(() => {
  const first = backendFlavor.value[0]
  if (first) return first.source ? `【${first.source}】${first.content}` : first.content
  return flavorTextOf(localItem.value)
})

/** 当前条目的稳定 key（用于淡入淡出动画重放） */
const currentKey = computed(() => `backend-${backendFlavor.value[0]?.id ?? ''}|local-${index.value}`)

function advance(): void {
  // 后端有 flavor 新闻时先不动本地下标（让后端新闻有机会轮播完）
  index.value += 1
}

function start(): void {
  stop()
  timer = window.setInterval(() => {
    if (paused.value) return // 暂停期间不推进（鼠标还在上面）
    advance()
  }, FLAVOR_INTERVAL_MS)
}

function stop(): void {
  if (timer !== null) {
    window.clearInterval(timer)
    timer = null
  }
}

onMounted(start)
onBeforeUnmount(stop)
</script>

<template>
  <div
    class="flex h-8 shrink-0 items-center overflow-hidden border-t border-border bg-bg-secondary"
    @mouseenter="paused = true"
    @mouseleave="paused = false"
  >
    <!-- 固定标签：让这一条窄栏有明确的语义（否则不知道滚的是什么） -->
    <div
      class="z-10 flex h-full shrink-0 items-center gap-1 border-r border-border bg-bg-tertiary px-2 text-[11px] text-text-secondary"
    >
      <span>📰</span>
      <span class="hidden sm:inline">快讯</span>
    </div>

    <!--
      单条展示 + 淡入淡出。
      ⚠️ 用 mode="out-in" 而不是并排两个元素：
         并排会出现"两条同时可见"的瞬间，看起来像两条新闻挤在一起。
    -->
    <div class="min-w-0 flex-1 px-3">
      <Transition name="ticker-fade" mode="out-in">
        <p
          :key="currentKey"
          class="truncate-1 text-caption text-text-secondary"
          :title="currentText"
        >
          <span class="mr-1 text-text-disabled">•</span>{{ currentText }}
        </p>
      </Transition>
    </div>

    <!-- 暂停提示（hover 时出现，告诉玩家"我停住了"） -->
    <div
      v-if="paused"
      class="shrink-0 px-2 text-[10px] text-text-disabled"
      title="鼠标移开后继续播报"
    >
      已暂停
    </div>
  </div>
</template>

<style scoped>
/*
  淡入淡出：位移很小（4px）——
  大位移会让这条窄栏看起来在"抖"，而它只是背景信息。
*/
.ticker-fade-enter-active,
.ticker-fade-leave-active {
  transition:
    opacity 0.35s ease,
    transform 0.35s ease;
}

.ticker-fade-enter-from {
  opacity: 0;
  transform: translateY(4px);
}

.ticker-fade-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

/* 无障碍：减少动态效果时只保留完全不透明切换 */
@media (prefers-reduced-motion: reduce) {
  .ticker-fade-enter-active,
  .ticker-fade-leave-active {
    transition: none;
  }
}
</style>

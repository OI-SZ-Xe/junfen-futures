<!--
  文件路径: frontend/src/components/News/NewsTicker.vue
  用途: 新闻滚动条（UI 文档 6.1 的「新闻滚动条」区域）。

  实现要点
  ------------------------------------------------------------------
   1) **无缝滚动**：内容复制一份并排，动画从 translateX(0) 到 translateX(-50%)，
      在动画结束的瞬间第二份正好接上第一份 —— 因此看不出接缝。
      只用一份内容做往返动画会在两端出现明显停顿。
   2) **hover 暂停**：鼠标移上去停住，方便看清某条新闻（拍摄时常用）。
   3) **空态**：没有新闻时显示占位文案，而不是一条空白栏（空白栏会让人以为界面坏了）。
   4) 数据来自 game store 的 recentNews（由 /ws/game 的 news / announcement 推送）。

  与 store 的关系：本组件**不自己建 WebSocket**。
  后端规定「同一用户在同一频道只有一条连接」，多建会互相踢（4009）。
  因此全局行情/新闻连接统一由 stores/game.ts 持有。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { useGameStore } from '@/stores'

const gameStore = useGameStore()

/** 公告与新闻用不同颜色区分（公告是导演发的，权重更高） */
const items = computed(() => gameStore.recentNews)

/** 是否够长到需要滚动（条数少时居中显示，避免一闪而过的动画） */
const shouldScroll = computed(() => items.value.length >= 3)

/** 单条新闻的展示文本 */
function textOf(item: { content: string; source?: string | null }): string {
  return item.source ? `${item.source}：${item.content}` : item.content
}
</script>

<template>
  <div
    class="flex h-8 shrink-0 items-center overflow-hidden border-t border-border bg-bg-secondary"
  >
    <!-- 固定标签：让这一条窄栏有明确的语义（否则不知道滚的是什么） -->
    <div
      class="z-10 flex h-full shrink-0 items-center gap-1 border-r border-border bg-bg-tertiary px-2 text-[11px] text-text-secondary"
    >
      <span>📰</span>
      <span class="hidden sm:inline">快讯</span>
    </div>

    <!-- 空态 -->
    <div v-if="items.length === 0" class="px-3 text-caption text-text-disabled">
      暂无快讯。行情事件与导演公告会在这里滚动显示。
    </div>

    <!-- 内容多：无缝滚动 -->
    <div v-else-if="shouldScroll" class="group relative h-full min-w-0 flex-1 overflow-hidden">
      <div
        class="flex h-full w-max animate-ticker-scroll items-center group-hover:[animation-play-state:paused]"
      >
        <!-- 两份相同内容：第一份滚出视野时第二份接上，形成无缝循环 -->
        <template v-for="copy in 2" :key="copy">
          <span
            v-for="item in items"
            :key="`${copy}-${item.id}`"
            class="mr-8 whitespace-nowrap text-caption"
            :class="item.kind === 'announcement' ? 'text-warning' : 'text-text-secondary'"
          >
            <span class="mr-1 text-text-disabled">•</span>
            {{ textOf(item) }}
          </span>
        </template>
      </div>
    </div>

    <!-- 内容少：静态列出，不做动画（避免「一闪而过看不清」） -->
    <div v-else class="flex min-w-0 items-center gap-6 px-3">
      <span
        v-for="item in items"
        :key="item.id"
        class="truncate-1 text-caption"
        :class="item.kind === 'announcement' ? 'text-warning' : 'text-text-secondary'"
      >
        <span class="mr-1 text-text-disabled">•</span>
        {{ textOf(item) }}
      </span>
    </div>
  </div>
</template>

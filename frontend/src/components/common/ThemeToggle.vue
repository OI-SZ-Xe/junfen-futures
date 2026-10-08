<!--
  文件路径: frontend/src/components/common/ThemeToggle.vue
  用途: 主题切换按钮 —— 点击循环：深色 → 浅色 → 跟随系统 → 深色（UI 文档 3.1）。

  说明
  ------------------------------------------------------------------
   · 图标用 emoji 而不是图标字体：不额外拉依赖，且在拍摄压缩后依然清晰；
   · tooltip 明确写出「点击后切换到 X」，避免三态循环让人猜下一态是什么；
   · 动效克制：只做透明度/颜色过渡，不做旋转（拍摄时旋转会糊）。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { useThemeStore } from '@/stores'

const themeStore = useThemeStore()

/** 当前模式对应的图标 */
const icon = computed(() => {
  if (themeStore.mode === 'dark') return '🌙'
  if (themeStore.mode === 'light') return '☀️'
  return '🖥️'
})

const title = computed(
  () => `当前：${themeStore.modeLabel}（点击切换到「${themeLabel(themeStore.nextMode)}」）`,
)

function themeLabel(mode: 'dark' | 'light' | 'system'): string {
  if (mode === 'dark') return '深色'
  if (mode === 'light') return '浅色'
  return '跟随系统'
}
</script>

<template>
  <button
    type="button"
    class="flex h-8 items-center gap-1.5 rounded-btn border border-border px-2.5 text-caption text-text-secondary transition-colors duration-200 hover:bg-bg-tertiary hover:text-text-primary"
    :title="title"
    :aria-label="title"
    @click="themeStore.cycleMode()"
  >
    <span class="text-sm leading-none">{{ icon }}</span>
    <span class="hidden sm:inline">{{ themeStore.modeLabel }}</span>
  </button>
</template>

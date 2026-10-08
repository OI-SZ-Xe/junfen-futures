<!--
  文件路径: frontend/src/components/common/DisclaimerBar.vue
  用途: 免责声明条（项目硬性要求：片头片尾都要有）。

  文案来源（需求原文，不得改动）：
    「本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。」

  设计考虑
  ------------------------------------------------------------------
   · 高度固定 32px（UI 文档 6.1 的「底部免责声明高度」），不参与滚动；
   · 字号小、颜色弱（text-disabled）—— 它是必要的合规元素，但不该抢数字的戏
     （UI 文档 1.1「数字是主角」）。**但绝不允许隐藏或缩小到看不清**：
     声明被藏起来等于没有，这是合规要求而不是装饰；
   · 手机端也保留（用 text-[10px] 而不是 hidden）。
-->

<script setup lang="ts">
import { DISCLAIMER_TEXT } from '@/utils/constants'
</script>

<template>
  <div
    class="flex h-app-footer shrink-0 items-center justify-center border-t border-border bg-bg-secondary px-3"
    role="note"
  >
    <p class="truncate-1 text-center text-[11px] text-text-disabled sm:text-caption">
      {{ DISCLAIMER_TEXT }}
    </p>
  </div>
</template>

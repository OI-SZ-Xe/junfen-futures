<!--
  文件路径: frontend/src/components/common/AppFooter.vue
  用途: 页脚 —— 主要承载免责声明条。

  为什么要单独一层 AppFooter 而不是直接在 App.vue 里放 DisclaimerBar
  ------------------------------------------------------------------
   · 页脚后面还可能加别的东西（版本号、连接状态、Git 短哈希），
     放组件里便于加东西而不动根组件；
   · App.vue 只负责「页面骨架」，语义更清楚。
-->

<script setup lang="ts">
import DisclaimerBar from '@/components/common/DisclaimerBar.vue'
</script>

<template>
  <footer class="shrink-0">
    <DisclaimerBar />

    <div
      class="flex h-6 items-center justify-center gap-3 border-t border-border/50 bg-bg-secondary text-[10px] text-text-disabled"
    >
      <span>均分期货模拟交易系统</span>
      <span class="text-border">|</span>
      <span>本系统所有数据均为模拟，与任何真实考试无关</span>
    </div>
  </footer>
</template>

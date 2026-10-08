<!--
  文件路径: frontend/src/views/NotFound.vue
  用途: 404 页。

  说明
  ------------------------------------------------------------------
   · 放在路由表最后（:pathMatch(.*)* 是通配）；
   · 提供「回首页」而不是让玩家卡在死链上；
   · 顺带显示当前路径，方便拍摄时定位问题（截图里就能看到访问了什么地址）。
-->

<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'

const route = useRoute()
const router = useRouter()
</script>

<template>
  <div class="flex h-full flex-col items-center justify-center gap-4 p-6 text-center">
    <div class="text-5xl">🧭</div>

    <h1 class="text-title-lg text-text-primary">页面不存在</h1>

    <p class="text-body text-text-secondary">
      找不到路径
      <code class="rounded-tag bg-bg-tertiary px-1.5 py-0.5 num-mono text-accent">
        {{ route.fullPath }}
      </code>
    </p>

    <div class="mt-2 flex gap-3">
      <button
        class="rounded-btn bg-accent px-4 py-2 text-body font-medium text-white transition-opacity hover:opacity-90"
        @click="router.push('/')"
      >
        回到交易大厅
      </button>
      <button
        class="rounded-btn border border-border px-4 py-2 text-body text-text-primary transition-colors hover:bg-bg-tertiary"
        @click="router.back()"
      >
        返回上一页
      </button>
    </div>
  </div>
</template>

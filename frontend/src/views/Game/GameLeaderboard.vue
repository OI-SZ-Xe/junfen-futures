<!--
  文件路径: frontend/src/views/Game/GameLeaderboard.vue
  用途: 排行榜页 —— 资金榜 / 盈利榜。

  ★ 这一页**不需要登录也能看**（后端用 OptionalUser）
     校园大屏/旁观场景要能直接看榜。因此：
       · 路由**不加** requiresAuth（见 router/routes.ts）
       · 页面内不因未登录就隐藏内容，只提示「登录后可以看到自己的名次」
     本页额外展示一段「口径说明」——因为「余额涨了但盈利榜是负的」
     是玩家最容易来问的问题（分红不算交易盈利），提前讲清楚能省很多解释成本。
-->

<script setup lang="ts">
import { computed, onMounted } from 'vue'

import Leaderboard from '@/components/Leaderboard/Leaderboard.vue'
import { useUserStore } from '@/stores'

const userStore = useUserStore()

/** 未登录时的提示（不阻止看榜，只说明「你的名次看不到」） */
const guestHint = computed(() => !userStore.isLoggedIn)

onMounted(() => {
  // 无需额外拉取：Leaderboard 组件自己在 onMounted 里加载
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- 未登录提示（不遮挡榜单） -->
    <p
      v-if="guestHint"
      class="shrink-0 rounded-btn border border-accent/40 bg-accent/10 px-3 py-1.5 text-[11px] text-accent"
    >
      当前未登录，可以浏览榜单，但看不到自己的名次。登录后底部会显示「我」的排名。
    </p>

    <!-- ================= 榜单 ================= -->
    <div class="flex min-h-0 flex-1 flex-col">
      <Leaderboard class="min-h-0 flex-1" :limit="100" />
    </div>

    <!-- ================= 口径说明 ================= -->
    <section class="shrink-0 rounded-card border border-border bg-bg-secondary p-3">
      <h3 class="mb-1.5 text-caption font-medium text-text-primary">榜单口径说明</h3>
      <ul class="flex flex-col gap-0.5 text-[11px] leading-relaxed text-text-secondary">
        <li>
          · <b>资金榜</b> = 当前账户余额（含借款入账与分红，反映「现在有多少钱」）
        </li>
        <li>
          · <b>盈利榜</b> = Σ(结算单盈亏 − 手续费)，即「靠<b>交易</b>赚了多少」。
          <b>不含</b>分红等非交易收入，也<b>不含</b>未平仓的浮动盈亏
        </li>
        <li>
          · 因此可能出现「余额涨了、盈利榜却是负的」——
          那通常是分红到账、或盈利还在未平仓持仓里。这是刻意的口径，不是 bug
        </li>
        <li>· <b>导演与匿名玩家不上榜</b>（设计规则），因此榜上只有注册的普通玩家</li>
        <li>· 同一数值时按注册先后排序，名次不会来回抖动</li>
      </ul>
    </section>
  </div>
</template>

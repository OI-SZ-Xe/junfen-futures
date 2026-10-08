<!--
  文件路径: frontend/src/views/Game/GameAchievements.vue
  用途: 成就页 —— 成就墙。

  ★ 隐藏成就的处理（这里**不做**任何过滤）
     后端 `/api/achievement/list` 不会返回未解锁的隐藏成就，
     只给一个数量（locked_hidden_count）。
     因此本页**没有**「isHidden 就隐藏」这类逻辑 —— 那样的代码写出来是死代码，
     会让后来的人误以为「需要过滤」。真实内容见 AchievementList.vue 的说明。

  ★ 已解锁成就的时间线
     列表接口不给解锁时间（AchievementOut 只有 unlocked 布尔），
     时间在另一个接口（/unlocked）。这里把两个都展示：
       · 上方成就墙（含进度）
       · 下方「最近解锁」时间线（按解锁时间倒序，最多显示 8 条）
     为什么值得多一个接口调用：成就的「什么时候拿到的」是这个游戏
     很重要的回忆点（尤其是上天台系列），只给一个灰/彩状态太干。
-->

<script setup lang="ts">
import { computed, onMounted } from 'vue'

import AchievementList from '@/components/Achievement/AchievementList.vue'
import { useAchievementStore, useSymbolStore } from '@/stores'
import { parseServerTime } from '@/utils/assetCurve'

const achievementStore = useAchievementStore()
const symbolStore = useSymbolStore()

/** 最近解锁（最多 8 条） */
const recent = computed(() => achievementStore.unlocked.slice(0, 8))

/** 解锁时间格式化（UTC 字符串 → 本地日期） */
function formatUnlockTime(value: string): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

onMounted(() => {
  void symbolStore.ensureLoaded()
  // 两个接口都拉：列表给成就墙，unlocked 给时间线
  void achievementStore.refresh()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- ================= 成就墙 ================= -->
    <div class="flex min-h-0 flex-col rounded-card border border-border bg-bg-primary p-3">
      <AchievementList />
    </div>

    <!-- ================= 最近解锁时间线 ================= -->
    <section
      v-if="recent.length > 0"
      class="shrink-0 rounded-card border border-border bg-bg-secondary p-3"
    >
      <h3 class="mb-2 text-title-sm text-text-primary">最近解锁</h3>
      <ul class="flex flex-col gap-1.5">
        <li
          v-for="item in recent"
          :key="item.code"
          class="flex items-start gap-2.5 border-b border-border/40 pb-1.5 last:border-0"
        >
          <span
            class="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-warning/15 text-caption"
          >
            🏆
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex items-baseline justify-between gap-2">
              <span class="truncate-1 text-caption font-medium text-text-primary">
                {{ item.name }}
              </span>
              <span class="num-mono shrink-0 text-[10px] text-text-disabled">
                {{ formatUnlockTime(item.unlocked_at) }}
              </span>
            </div>
            <p v-if="item.description" class="text-[10px] leading-relaxed text-text-secondary">
              {{ item.description }}
            </p>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

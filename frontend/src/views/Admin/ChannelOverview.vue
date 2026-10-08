<!--
  文件路径: frontend/src/views/Admin/ChannelOverview.vue
  用途: 频道总览 —— 全部频道列表 + 顶部统计。

  需求对照
  ------------------------------------------------------------------
   · 列表：频道名、导演、模式、状态、玩家数、创建时间  → 表格 6 列（+ 在线数）
   · 点击查看详情（跳转 director/channel/:id）        → 见下方「★ 跳转的权限问题」

  ★★ 三个关键设计决定

  1) ★ **跳转前必须说明「你可能没有权限进入」**
     需求写「点击查看详情（跳转 director/channel/:id）」。但核对后端后发现：
       `_require_channel_director` 的判定是
         `user.role == SUPER_DIRECTOR` → 放行（**超管能进任何频道**）
       所以超管点进去是**可以的** —— 这一条没问题。

     ⚠️ 但 `views/Director/DirectorChannel.vue` 的初始化走的是 `GET /api/channel/mine`
        再按 id 匹配（因为详情接口不返回邀请码）。而 `/channel/mine` 对超管返回的是
        **`director_id == 自己` 的频道** —— 超管的 mine 列表里**没有别人的频道**。
        所以会走到「找不到该频道，或你不是它的导演」这个分支。

     这是一个**真实的能力缺口**（不是 bug，是两边口径不同）：
        后端：超管**可以**管理任意频道（`/api/director/*` 都放行）
        前端跳转：依赖 `/channel/mine`，超管拿不到别人的频道 → 页面上显示「找不到」

     处理方式（两选一，我选了保守的一个）：
       a) **本轮不跳转**，改成一个明确的提示，说明「超管查看他频道详情需后端补接口」；
       b) 跳转但预期会看到「找不到」。
     我选 (a)：**不制造一个明知会失败的跳转**。
     已记入缺口表：要真正实现，需要给导演控制台加「按 id 直接取频道（超管可用）」
     的能力 —— 最小改动是让 `DirectorChannel.vue` 在 `/mine` 找不到时
     回退到 `GET /api/channel/{id}`（玩家视角，无邀请码）。
     但那样邀请码会显示为「—」，体验不完整，所以留给你决定。

  2) **「在线数」与「玩家数」分开显示**
     后端给了两个字段：`player_count`（已加入）与 `online_count`（当前 WS 连接数）。
     对超管来说「这个频道有人在玩吗」是最关心的问题，因此两个都列，
     且在线数 > 0 时才用强调色。

  3) **顶部统计卡（总频道 / 进行中 / 全站在线）**
     后端 `AdminChannelList` 直接返回了 `total` / `running_count` / `online_count`
     （由后端聚合，比前端自己数更准 —— 全站在线数是 WS 连接层的真实值）。
     这三个数字是「系统现在活着吗」的第一眼判断，因此放在最上面。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'

import { useAdminStore, useUserStore } from '@/stores'
import { CHANNEL_MODE_LABELS, CHANNEL_STATUS_LABELS } from '@/utils/format'
import { parseServerTime } from '@/utils/assetCurve'
import type { AdminChannel } from '@/api/admin'

const adminStore = useAdminStore()
const userStore = useUserStore()
const router = useRouter()

/** 频道行（按状态排序：进行中优先，然后按 id 倒序） */
const rows = computed(() => {
  const order: Record<string, number> = { running: 0, paused: 1, waiting: 2, ended: 3 }
  return [...adminStore.channels].sort((a, b) => {
    const diff = (order[a.status] ?? 9) - (order[b.status] ?? 9)
    if (diff !== 0) return diff
    return b.id - a.id
  })
})

/** 时间格式化（UTC → 本地，只到分钟） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

/** 状态徽标配色 */
function statusClass(status: string): string {
  switch (status) {
    case 'running':
      return 'border-up/50 bg-up/10 text-up'
    case 'paused':
      return 'border-warning/50 bg-warning/10 text-warning'
    case 'ended':
      return 'border-border text-text-disabled'
    default:
      return 'border-accent/50 bg-accent/10 text-accent'
  }
}

/** 模式徽标 */
function modeLabel(mode: string): string {
  return CHANNEL_MODE_LABELS[mode] ?? `Mode ${mode}`
}

/**
 * 查看频道详情。
 *
 * ★ 见文件头说明 1：超管的 `/channel/mine` 里没有别人的频道，
 *   因此直接跳过去会落在「找不到该频道」分支。
 *   这里改成明确的提示，而不是制造一个明知会失败的跳转。
 */
function viewChannel(channel: AdminChannel): void {
  const isMine = channel.director_id !== null && channel.director_id === userStore.profile?.id

  if (isMine) {
    // 自己的频道 → 正常跳转（导演控制台能正常加载）
    void router.push({ name: 'director-channel', params: { id: String(channel.id) } })
    return
  }

  ElMessage.info(
    `「${channel.name}」由 ${channel.director_username ?? '未知导演'} 创建。\n` +
      '超管目前无法进入他人频道的控制台页面 —— ' +
      '导演控制台依赖「我的频道」列表，而它只返回自己创建的频道。' +
      '（后端权限本身是允许的，缺的是按 ID 直接加载频道的能力。）',
  )
}

onMounted(async () => {
  await adminStore.fetchChannels()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3">
    <!-- ================= 顶部统计 ================= -->
    <section class="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-4">
      <div class="rounded-card border border-border bg-bg-secondary px-3 py-2">
        <div class="text-[10px] text-text-disabled">频道总数</div>
        <div class="num-mono text-num-md text-text-primary">{{ adminStore.channelTotal }}</div>
      </div>
      <div class="rounded-card border border-border bg-bg-secondary px-3 py-2">
        <div class="text-[10px] text-text-disabled">进行中</div>
        <div
          class="num-mono text-num-md"
          :class="adminStore.channelRunningCount > 0 ? 'text-up' : 'text-text-disabled'"
        >
          {{ adminStore.channelRunningCount }}
        </div>
      </div>
      <div class="rounded-card border border-border bg-bg-secondary px-3 py-2">
        <div class="text-[10px] text-text-disabled">全站在线</div>
        <div
          class="num-mono text-num-md"
          :class="adminStore.channelOnlineCount > 0 ? 'text-accent' : 'text-text-disabled'"
        >
          {{ adminStore.channelOnlineCount }}
        </div>
      </div>
      <div class="rounded-card border border-border bg-bg-secondary px-3 py-2">
        <div class="text-[10px] text-text-disabled">参与者合计</div>
        <div class="num-mono text-num-md text-text-secondary">
          {{ adminStore.channels.reduce((sum, c) => sum + c.player_count, 0) }}
        </div>
      </div>
    </section>

    <!-- ================= 错误 ================= -->
    <p
      v-if="adminStore.lastError"
      class="shrink-0 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger"
    >
      {{ adminStore.lastError }}
    </p>

    <!-- ================= 列表 ================= -->
    <section class="flex min-h-0 flex-1 flex-col rounded-card border border-border bg-bg-secondary">
      <header class="flex shrink-0 items-center justify-between border-b border-border px-3 py-1.5">
        <h3 class="text-title-sm text-text-primary">全部频道</h3>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          :disabled="adminStore.loading"
          @click="adminStore.fetchChannels()"
        >
          {{ adminStore.loading ? '加载中…' : '刷新' }}
        </button>
      </header>

      <!-- 表头 -->
      <div
        class="grid shrink-0 grid-cols-[1fr_7rem_5.5rem_5.5rem_4.5rem_4.5rem_8.5rem_4.5rem] items-center gap-2 border-b border-border px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>频道名</div>
        <div>导演</div>
        <div>模式</div>
        <div>状态</div>
        <div class="text-right">玩家数</div>
        <div class="text-right">在线</div>
        <div>创建时间</div>
        <div class="text-center">操作</div>
      </div>

      <!-- 空状态 -->
      <div
        v-if="rows.length === 0"
        class="flex flex-1 flex-col items-center justify-center gap-1 py-10"
      >
        <span class="text-xl">📡</span>
        <span class="text-caption text-text-secondary">还没有任何频道</span>
        <span class="text-[10px] text-text-disabled">导演创建频道后会出现在这里</span>
      </div>

      <!-- 数据行 -->
      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="channel in rows"
          :key="channel.id"
          class="grid grid-cols-[1fr_7rem_5.5rem_5.5rem_4.5rem_4.5rem_8.5rem_4.5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors hover:bg-bg-tertiary/40"
        >
          <!-- 频道名 + ID + 邀请码 -->
          <div class="min-w-0">
            <div class="truncate-1 text-text-primary">{{ channel.name }}</div>
            <div class="num-mono text-[10px] text-text-disabled">
              #{{ channel.id }} · 邀请码 {{ channel.invite_code }}
            </div>
          </div>

          <!-- 导演 -->
          <div class="min-w-0">
            <div class="truncate-1 text-text-secondary">
              {{ channel.director_username ?? '—' }}
            </div>
            <div v-if="channel.director_id" class="num-mono text-[10px] text-text-disabled">
              #{{ channel.director_id }}
            </div>
          </div>

          <!-- 模式 -->
          <div class="text-[10px] text-text-secondary" :title="modeLabel(channel.mode)">
            Mode {{ channel.mode }}
          </div>

          <!-- 状态 -->
          <div>
            <span class="rounded-tag border px-1.5 py-0.5 text-[10px]" :class="statusClass(channel.status)">
              {{ CHANNEL_STATUS_LABELS[channel.status] ?? channel.status }}
            </span>
          </div>

          <!-- 玩家数 -->
          <div class="num-mono text-right text-text-secondary">{{ channel.player_count }}</div>

          <!-- 在线数（>0 用强调色） -->
          <div
            class="num-mono text-right"
            :class="channel.online_count > 0 ? 'text-up' : 'text-text-disabled'"
          >
            {{ channel.online_count }}
          </div>

          <!-- 创建时间（结束的显示结束时间） -->
          <div class="num-mono text-[10px] text-text-secondary">
            {{ formatTime(channel.created_at) }}
            <div v-if="channel.ended_at" class="text-text-disabled">
              结束 {{ formatTime(channel.ended_at) }}
            </div>
          </div>

          <!-- 操作 -->
          <div class="flex items-center justify-center">
            <button
              type="button"
              class="rounded-btn border border-accent/50 px-2 py-0.5 text-[10px] text-accent transition-colors hover:bg-accent/10"
              :title="
                channel.director_id === userStore.profile?.id
                  ? '进入该频道控制台'
                  : '查看详情（超管暂无法进入他人频道控制台）'
              "
              @click="viewChannel(channel)"
            >
              查看
            </button>
          </div>
        </li>
      </ul>

      <!-- 底部说明 -->
      <footer class="shrink-0 border-t border-border px-3 py-1.5">
        <p class="text-[10px] leading-relaxed text-text-disabled">
          本列表**不分页** —— 后端说明：频道由导演手动创建，校园场景数量很小（个位数~几十）。
          「玩家数」是已加入人数，「在线」是当前 WebSocket 连接数（同一人多个标签页会算多条）。
          <template v-if="adminStore.channelOnlineCount > 0">
            全站在线 <span class="num-mono text-accent">{{ adminStore.channelOnlineCount }}</span>
            （由 WS 连接层聚合）。
          </template>
        </p>
      </footer>
    </section>
  </div>
</template>

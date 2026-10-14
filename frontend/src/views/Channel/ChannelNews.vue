<!--
  文件路径: frontend/src/views/Channel/ChannelNews.vue
  用途: 频道内新闻列表 —— 历史新闻 + 实时推送。

  需求对照
  ------------------------------------------------------------------
   · 频道内新闻列表 → channelStore.news（历史来自新接口，实时来自 WS）

  ★★ 为什么这个页面此前做不出来（本步补了后端）
     新闻一直只有**写入方**（导演公告 / 插针 / 事件任务写 News 表）
     与**推送方**（WS 的 news 消息），**没有 HTTP 读取出口** ——
     前端只能显示「连上之后新推的新闻」，一进页面或一刷新就是空白，
     而库里躺着完整历史。本步新增了 `GET /api/channel/{id}/news`。
     这与之前几处缺口（K 线接口、交易规则接口、reset_account）同一类型。

  ★ 只显示本频道新闻，**不含 Mode A 全局新闻**
     后端明确只返回 channel_id 匹配的记录（全局新闻 channel_id 为 NULL）。
     这是对的：Mode B/C 每个频道一套行情，
     把 Mode A 的「数学崩盘」新闻混进来会出现
     「新闻说数学崩了，但本频道数学还在涨」的矛盾。

  ★ 来源着色
     source 是**自由文本**（system / event / director 等，后端不做枚举校验），
     因此这里只做「已知值给特定色 + 未知值给中性色」，
     不为未知来源编造含义。
-->

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { useChannelStore, useSymbolStore } from '@/stores'
import { EVENT_ICONS, EVENT_LABELS } from '@/utils/constants'

const route = useRoute()
const router = useRouter()
const channelStore = useChannelStore()
const symbolStore = useSymbolStore()

/** 频道 ID */
const channelId = computed(() => Number(route.params.id))

/** 只显示某品种的新闻（null = 全部） */
const symbolFilter = ref<string | null>(null)

/** 新闻列表（已按时间倒序） */
const items = computed(() => {
  if (!symbolFilter.value) return channelStore.news
  return channelStore.news.filter((item) => item.symbol === symbolFilter.value)
})

/** 出现过的品种（用于筛选按钮） */
const symbolsInNews = computed(() => {
  const set = new Set<string>()
  channelStore.news.forEach((item) => {
    if (item.symbol) set.add(item.symbol)
  })
  return [...set]
})

/** 来源中文名（只映射已确认的值，见文件头说明） */
function sourceLabel(source: string | null | undefined): string {
  switch (source) {
    case 'director':
      return '导演公告'
    case 'event':
      return '事件'
    case 'system':
      return '系统'
    case 'pin':
      return '插针'
    // ★ 行情熔断（2026-10-13）：后端 services/circuit_notify.py 的
    //   CIRCUIT_NEWS_SOURCE = 'exchange'。
    //   ⚠️ 两边必须同时改 —— 这个 switch 的 default 会把未知 source
    //   **原样显示**，所以后端加了来源而这里没加，界面上就会出现英文 "exchange"。
    case 'exchange':
      return '交易所'
    default:
      return source ?? '未知'
  }
}

/** 来源配色：导演公告用强调色（那是人说的话），事件类用橙色 */
function sourceClass(source: string | null | undefined): string {
  switch (source) {
    case 'director':
      return 'border-accent/50 text-accent'
    case 'event':
    case 'pin':
      return 'border-warning/50 text-warning'
    // 交易所（熔断）用**警告黄**：它是系统自动行为，且需要玩家立刻看到
    case 'exchange':
      return 'border-warning/50 text-warning'
    default:
      return 'border-border text-text-disabled'
  }
}

/** 时间格式化（ts 是**毫秒**，与全系统一致） */
function formatTime(ts: number): string {
  if (!ts) return '—'
  const date = new Date(ts)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`
}

/** 事件图标（按新闻文本里的关键词猜一个，纯展示） */
function iconOf(content: string): string {
  for (const [key, icon] of Object.entries(EVENT_ICONS)) {
    if (content.includes(EVENT_LABELS[key] ?? key)) return icon
  }
  return '📰'
}

onMounted(async () => {
  void symbolStore.ensureLoaded()
  // 历史新闻（新接口）
  await channelStore.fetchNews(channelId.value)
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- ================= 头部 ================= -->
    <section class="shrink-0 rounded-card border border-border bg-bg-secondary">
      <header class="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2">
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="rounded-btn px-1 text-text-secondary transition-colors hover:text-text-primary"
            title="返回频道"
            @click="router.push({ name: 'channel-play', params: { id: String(channelId) } })"
          >
            ←
          </button>
          <h2 class="text-title-sm text-text-primary">
            {{ channelStore.current?.name ?? '频道' }} · 新闻
          </h2>
          <span class="num-mono text-[11px] text-text-disabled">
            共 {{ channelStore.newsTotal ?? channelStore.news.length }} 条
          </span>
        </div>

        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          @click="channelStore.fetchNews(channelId)"
        >
          刷新
        </button>
      </header>

      <!-- 品种筛选（只在有带品种的新闻时出现） -->
      <div v-if="symbolsInNews.length > 0" class="flex flex-wrap items-center gap-1 px-3 py-1.5">
        <span class="text-[10px] text-text-disabled">筛选：</span>
        <button
          type="button"
          class="rounded-btn border px-1.5 py-0.5 text-[10px] transition-colors"
          :class="
            symbolFilter === null
              ? 'border-accent/60 bg-accent/15 text-accent'
              : 'border-border text-text-secondary hover:bg-bg-tertiary'
          "
          @click="symbolFilter = null"
        >
          全部
        </button>
        <button
          v-for="code in symbolsInNews"
          :key="code"
          type="button"
          class="rounded-btn border px-1.5 py-0.5 text-[10px] transition-colors"
          :class="
            symbolFilter === code
              ? 'border-accent/60 bg-accent/15 text-accent'
              : 'border-border text-text-secondary hover:bg-bg-tertiary'
          "
          @click="symbolFilter = code"
        >
          {{ symbolStore.nameOf(code) }}
        </button>
      </div>
    </section>

    <!-- ================= 新闻列表 ================= -->
    <section class="flex min-h-0 flex-1 flex-col rounded-card border border-border bg-bg-secondary">
      <div
        v-if="items.length === 0"
        class="flex min-h-[200px] flex-1 flex-col items-center justify-center gap-1"
      >
        <span class="text-xl">📰</span>
        <span class="text-caption text-text-secondary">暂无新闻</span>
        <span class="text-[11px] text-text-disabled">
          导演发公告、触发事件或插针后，这里会出现记录
        </span>
      </div>

      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="item in items"
          :key="item.id"
          class="flex gap-2.5 border-b border-border/40 px-3 py-2 last:border-0"
        >
          <span class="mt-0.5 shrink-0 text-caption">{{ iconOf(item.content) }}</span>

          <div class="min-w-0 flex-1">
            <p class="text-caption leading-relaxed text-text-primary">{{ item.content }}</p>

            <div class="mt-0.5 flex flex-wrap items-center gap-2 text-[10px]">
              <span class="num-mono text-text-disabled">{{ formatTime(item.ts) }}</span>

              <span
                v-if="item.symbol"
                class="rounded-tag border border-border px-1 text-text-secondary"
              >
                {{ symbolStore.nameOf(item.symbol) }}
              </span>

              <span class="rounded-tag border px-1" :class="sourceClass(item.source)">
                {{ sourceLabel(item.source) }}
              </span>
            </div>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

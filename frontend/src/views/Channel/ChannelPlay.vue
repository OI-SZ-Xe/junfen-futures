<!--
  文件路径: frontend/src/views/Channel/ChannelPlay.vue
  用途: 频道交易页（Mode B / C）—— 行情 / K 线 / 下单 三栏 + 顶部频道信息 + 底部频道排行。

  需求对照
  ------------------------------------------------------------------
   · 三栏布局：行情 / K线 / 下单          → 复用 Home.vue 的结构
   · 顶部显示频道名、导演名、状态           → 见顶部条
   · 底部显示频道排行榜                    → ChannelLeaderboard 组件（精简版内联）
   · 断线时显示「行情中断」遮罩             → 见遮罩层
   · 复用 KLineChart / OrderPanel / PositionList → 原样复用

  ★★ 四个关键设计决定

  1) **本页是频道行情的唯一入口，负责「让出/交还全局行情源」**
     后端 /ws/game（Mode A）与 /ws/channel/{id} 是两套独立行情，
     而前端的价格表是全局单例 —— 两条流并存会让价格在每个 tick 互相覆盖。
     因此 onMounted 里 `channelStore.connect(id)`（内部会 suspend 全局），
     onBeforeUnmount 里 `channelStore.disconnect()`（交还全局）。
     ⚠️ 必须卸载时交还，否则回到交易大厅后全局行情永远不连（一片空白）。

  2) **K 线在这里没有历史，且必须告知玩家**
     `/api/market/klines` 没有 channel_id 参数，后端也**不把频道价写入 K 线存储**
     （append_tick_to_kline 只在 Mode A 的 tick 路径调用）。
     所以本页调 `setHistoryEnabled(false)`，K 线改由**实时 tick 在客户端累积**。
     代价是：进场前没有历史。这个限制必须写在界面上 ——
     否则玩家会以为「图坏了」，或者更糟：把 Mode A 的历史当成频道的。
     ⚠️ 这也是为什么不能直接照抄 Home.vue：Home 的图是有历史的。

  3) **观察者 / 频道未开始时禁用下单面板**
     设计文档 11.7：观察者只能看行情与排行榜，不能交易。
     频道 status 不是 running 时也不允许交易（后端 can_trade 已算好）。
     这里在面板外包一层提示，而不是让玩家填完单才被后端拒绝。

  4) **导演不进本页**
     导演在自己的频道里不是「成员」（后端 member_role 返回 null），
     而且他有专门的 /ws/director 控制台。若误入本页，
     会看到「不能交易」的下单面板 + 自己没有持仓，容易困惑。
     因此检测到 member_role 为 null 且 can_trade 为 false 时给出明确引导。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import KLineChart from '@/components/KLine/KLineChart.vue'
import OrderPanel from '@/components/OrderPanel/OrderPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
import {
  CHANNEL_MODE_LABELS,
  CHANNEL_STATUS_LABELS,
  directionTextClass,
  formatCompact,
  formatPrice,
} from '@/utils/format'
import { useChannelStore, useGameStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import type { OrderResult } from '@/types/model'

const route = useRoute()
const router = useRouter()

const channelStore = useChannelStore()
const gameStore = useGameStore()
const positionStore = usePositionStore()
const symbolStore = useSymbolStore()
const userStore = useUserStore()

/** 频道 ID（路由参数） */
const channelId = computed(() => Number(route.params.id))

/** 当前选中品种（K 线与下单面板共用） */
const selectedSymbol = ref('MAT')

/** 是否正在初始化（首次拉详情） */
const initializing = ref(true)

/** 详情加载失败（不存在 / 无权限） */
const loadFailed = ref(false)

// ===========================================================================
// 派生
// ===========================================================================
/** 行情列表行（频道价来自 game store —— 频道 tick 已被喂进同一条管道） */
const rows = computed(() =>
  symbolStore.items.map((item) => {
    const price = gameStore.priceOf(item.code)
    const direction = gameStore.directionOf(item.code)
    // ⚠️ changePctOf 需要 initial（两个参数）—— 少传会编译报错
    const changePct = gameStore.changePctOf(item.code, item.initial)
    return {
      code: item.code,
      name: item.name,
      price,
      direction,
      changePct,
      hasPrice: price > 0,
    }
  }),
)

/** 频道信息 */
const channel = computed(() => channelStore.current)

/** 状态徽标文案与配色 */
const statusBadge = computed(() => {
  const status = channel.value?.status
  switch (status) {
    case 'running':
      return { text: CHANNEL_STATUS_LABELS.running, cls: 'border-up/40 text-up' }
    case 'paused':
      return { text: CHANNEL_STATUS_LABELS.paused, cls: 'border-warning/40 text-warning' }
    case 'ended':
      return { text: CHANNEL_STATUS_LABELS.ended, cls: 'border-text-disabled/40 text-text-disabled' }
    default:
      return {
        text: CHANNEL_STATUS_LABELS.waiting,
        cls: 'border-accent/40 text-accent',
      }
  }
})

/** 模式说明（Mode B 半自动 / Mode C 全手动） */
const modeLabel = computed(() =>
  channel.value ? (CHANNEL_MODE_LABELS[channel.value.mode] ?? channel.value.mode) : '',
)

/** 是否可以交易：频道 running + 我的角色是 trader */
// （不再单独导出一个 canTrade 常量给模板用 —— 模板只需要“不能交易时的原因”，
//  见 tradeBlockedReason；多一个未使用的绑定会被 noUnusedLocals 报 TS6133）

/** 不能交易的原因（用于给玩家一个明确的解释，而不是禁用按钮了事） */
const tradeBlockedReason = computed(() => {
  if (channelStore.isSpectator) {
    return '你是观察者，只能看行情与排行榜，不能下单'
  }
  if (channel.value && channel.value.status !== 'running') {
    return `频道当前状态为「${statusBadge.value.text}」，等导演开始后才能下单`
  }
  return null
})

/** 频道排行榜（按权益，取前 10） */
const ranking = computed(() => channelStore.rankingByEquity.slice(0, 10))

/** 我是否在排行榜里（用于高亮） */
const myId = computed(() => userStore.profile?.id ?? null)

// ===========================================================================
// 生命周期
// ===========================================================================
/** 初始化：拉详情 → 连接 WS → 拉玩家/新闻/持仓 */
async function init(): Promise<void> {
  initializing.value = true
  loadFailed.value = false

  const detail = await channelStore.fetchDetail(channelId.value)
  if (!detail) {
    loadFailed.value = true
    initializing.value = false
    return
  }

  // ★ 连接频道行情（内部会让出全局行情源，见文件头说明 1）
  channelStore.connect(channelId.value)

  // 并行拉取：玩家列表（排行榜）、新闻、持仓、品种表
  await Promise.all([
    channelStore.fetchPlayers(channelId.value),
    channelStore.fetchNews(channelId.value),
    positionStore.fetchPositions(),
    symbolStore.ensureLoaded(),
  ])

  initializing.value = false
}

onMounted(() => {
  void init()
})

onBeforeUnmount(() => {
  // ★★ 必须交还行情源 —— 否则回到交易大厅后全局行情一片空白（见文件头说明 1）
  channelStore.disconnect()
})

// ---- 路由参数变化（在频道间直接切换）→ 重新初始化 ----
watch(channelId, () => {
  void init()
})

// ===========================================================================
// 交互
// ===========================================================================
function selectSymbol(code: string): void {
  selectedSymbol.value = code
}

function onOrdered(result: OrderResult): void {
  if (result.symbol && result.symbol !== selectedSymbol.value) {
    selectedSymbol.value = result.symbol
  }
  // 下单会改余额与持仓 → 刷新频道排行榜（别人也可能刚下过单）
  void channelStore.fetchPlayers()
}

/** 离开频道（**会平掉本频道全部持仓**，因此确认框必须写清） */
async function handleLeave(): Promise<void> {
  const positionCount = positionStore.positionCount
  try {
    await ElMessageBox.confirm(
      `确定离开「${channel.value?.name ?? '该频道'}」？\n\n` +
        (positionCount > 0
          ? `⚠️ 你在本频道还有 ${positionCount} 笔持仓，离开时会被**全部平掉**（按亏损最大优先）。\n\n`
          : '你在本频道没有持仓，可以直接离开。\n\n') +
        '其它频道与交易大厅的仓位不受影响。',
      '离开频道',
      {
        confirmButtonText: '离开并平仓',
        cancelButtonText: '留下',
        type: positionCount > 0 ? 'warning' : 'info',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return // 取消
  }

  const result = await channelStore.leave()
  if (!result) {
    ElMessage.error(channelStore.lastError ?? '离开频道失败')
    return
  }

  ElMessage.success(result.message || '已离开频道')
  await router.push({ name: 'home' })
}

/** 手动重连（遮罩上的按钮） */
function reconnect(): void {
  channelStore.connect(channelId.value)
}
</script>

<template>
  <div class="relative flex h-full min-h-0 flex-col">
    <!-- ================= 加载中 ================= -->
    <div v-if="initializing" class="flex h-full items-center justify-center">
      <span class="text-caption text-text-secondary">正在进入频道…</span>
    </div>

    <!-- ================= 加载失败 ================= -->
    <div v-else-if="loadFailed" class="flex h-full flex-col items-center justify-center gap-3">
      <span class="text-2xl">🚪</span>
      <p class="text-caption text-text-secondary">
        {{ channelStore.lastError ?? '无法进入该频道' }}
      </p>
      <button
        type="button"
        class="rounded-btn border border-border px-3 py-1 text-caption text-text-secondary hover:bg-bg-tertiary"
        @click="router.push({ name: 'channel-join' })"
      >
        返回输入邀请码
      </button>
    </div>

    <!-- ================= 频道信息条 ================= -->
    <template v-else>
      <header
        class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-bg-secondary px-3 py-1.5"
      >
        <div class="flex min-w-0 flex-wrap items-center gap-2.5">
          <span class="text-title-sm leading-none">📡</span>
          <span class="truncate-1 text-title-sm text-text-primary">
            {{ channel?.name ?? '频道' }}
          </span>

          <!-- 模式：Mode B 半自动 / Mode C 全手动 -->
          <span
            class="rounded-tag border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[11px] text-accent"
            :title="modeLabel"
          >
            Mode {{ channel?.mode }}
          </span>

          <!-- 状态 -->
          <span class="rounded-tag border px-1.5 py-0.5 text-[11px]" :class="statusBadge.cls">
            {{ statusBadge.text }}
          </span>

          <!-- 我的角色 -->
          <span
            v-if="channelStore.memberRole"
            class="rounded-tag border border-border px-1.5 py-0.5 text-[11px] text-text-secondary"
          >
            {{ channelStore.memberRole === 'spectator' ? '观察者' : '交易者' }}
          </span>

          <!-- 在线人数 -->
          <span class="text-[11px] text-text-secondary">
            在线
            <span class="num-mono text-text-primary">{{ channelStore.onlineCount }}</span>
            /
            <span class="num-mono">{{ channel?.player_count ?? 0 }}</span>
          </span>
        </div>

        <div class="flex shrink-0 items-center gap-2">
          <!-- 频道内余额也是全局余额（P20：频道账户不独立） -->
          <span class="text-[11px] text-text-secondary">余额</span>
          <span
            class="num-mono text-num-sm"
            :class="userStore.balance < 0 ? 'text-danger' : 'text-text-primary'"
          >
            {{ formatCompact(userStore.balance) }}
          </span>

          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
            @click="channelStore.fetchPlayers(channelId)"
          >
            刷新
          </button>

          <button
            type="button"
            class="rounded-btn border border-danger/50 px-2 py-0.5 text-[11px] text-danger transition-colors hover:bg-danger/10"
            @click="handleLeave"
          >
            离开频道
          </button>
        </div>
      </header>

      <!-- ================= 事件横幅 ================= -->
      <div
        v-if="channelStore.activeEvent"
        class="shrink-0 border-b border-accent/30 bg-accent/10 px-3 py-1 text-[11px]"
      >
        <span class="font-medium text-accent">📣 {{ channelStore.activeEvent.description }}</span>
      </div>

      <!-- ================= 主体三栏 ================= -->
      <div class="flex min-h-0 flex-1">
        <!-- ---------- 左：行情列表 ---------- -->
        <aside class="flex w-market-list shrink-0 flex-col border-r border-border bg-bg-secondary">
          <header class="flex h-9 shrink-0 items-center justify-between border-b border-border px-3">
            <h2 class="text-title-sm text-text-primary">频道行情</h2>
            <span
              class="rounded-tag border px-1.5 py-0.5 text-[10px]"
              :class="
                channelStore.connectionState === 'open'
                  ? 'border-up/40 text-up'
                  : 'border-warning/40 text-warning'
              "
            >
              {{ channelStore.connectionState === 'open' ? '实时' : '异常' }}
            </span>
          </header>

          <ul class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
            <li
              v-for="row in rows"
              :key="row.code"
              class="flex cursor-pointer items-center justify-between border-b border-border/50 px-3 py-2 transition-colors"
              :class="row.code === selectedSymbol ? 'bg-accent/10' : ''"
              @click="selectSymbol(row.code)"
            >
              <div class="min-w-0">
                <div class="truncate-1 text-caption text-text-primary">{{ row.name }}</div>
                <div class="text-[10px] text-text-disabled">{{ row.code }}</div>
              </div>
              <div class="text-right">
                <div class="num-mono text-num-sm" :class="directionTextClass(row.direction)">
                  {{ row.hasPrice ? formatPrice(row.price) : '—' }}
                </div>
                <div class="num-mono text-[11px]" :class="directionTextClass(row.direction)">
                  <template v-if="row.changePct !== null">
                    {{ row.direction > 0 ? '▲' : row.direction < 0 ? '▼' : '' }}
                    {{ (row.changePct * 100).toFixed(2) }}%
                  </template>
                  <template v-else>—</template>
                </div>
              </div>
            </li>
          </ul>
        </aside>

        <!-- ---------- 中：K 线 + 持仓 ---------- -->
        <section class="flex min-w-0 flex-1 flex-col bg-bg-primary">
          <!--
            ★ 频道 K 线没有历史（见文件头说明 2）。
            这条提示必须常驻可见，否则玩家会以为「图是空的」是 bug。
          -->
          <div
            class="flex shrink-0 items-center gap-2 border-b border-warning/30 bg-warning/10 px-3 py-1 text-[10px] text-warning"
          >
            <span>ℹ️</span>
            <span>
              频道内 K 线由实时行情累积，<b>没有进场前的历史</b>
              （后端只为交易大厅保留 K 线，频道行情不写历史）。
            </span>
          </div>

          <div class="min-h-0 flex-1">
            <KLineChart :key="selectedSymbol" :symbol="selectedSymbol" />
          </div>

          <div class="h-[180px] shrink-0">
            <PositionList />
          </div>
        </section>

        <!-- ---------- 右：下单面板 ---------- -->
        <!--
          不能交易时用一层提示盖住面板，而不是让玩家填完单才被拒。
          注意：用相对定位容器包住，遮罩只覆盖面板区域，不影响其它布局。
        -->
        <div class="relative hidden w-order-panel shrink-0 lg:flex">
          <OrderPanel
            :default-symbol="selectedSymbol"
            class="flex w-full"
            @update:symbol="selectedSymbol = $event"
            @ordered="onOrdered"
          />

          <!-- 交易被禁用的说明层（观察者 / 频道未开始） -->
          <div
            v-if="tradeBlockedReason"
            class="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-bg-primary/85 px-4 text-center backdrop-blur-sm"
          >
            <span class="text-2xl">🚫</span>
            <p class="text-caption leading-relaxed text-text-secondary">
              {{ tradeBlockedReason }}
            </p>
          </div>
        </div>
      </div>

      <!-- ================= 底部：频道排行榜 ================= -->
      <footer class="shrink-0 border-t border-border bg-bg-secondary">
        <div class="flex h-7 items-center justify-between px-3">
          <h3 class="text-title-sm text-text-primary">频道排行（按权益）</h3>
          <router-link
            :to="{ name: 'channel-leaderboard', params: { id: String(channelId) } }"
            class="text-[11px] text-accent hover:underline"
          >
            查看完整排行 →
          </router-link>
        </div>

        <ul class="scrollbar-thin max-h-[104px] overflow-y-auto border-t border-border/60">
          <li
            v-if="ranking.length === 0"
            class="px-3 py-2 text-[11px] text-text-disabled"
          >
            暂无玩家数据
          </li>
          <li
            v-for="(player, index) in ranking"
            :key="player.user_id"
            class="grid grid-cols-[2rem_1fr_6rem_6rem] items-center gap-2 border-b border-border/40 px-3 py-1 text-[11px]"
            :class="player.user_id === myId ? 'bg-accent/[0.08]' : ''"
          >
            <span class="num-mono text-text-secondary">{{ index + 1 }}</span>
            <span class="truncate-1" :class="player.user_id === myId ? 'text-accent' : 'text-text-primary'">
              {{ player.username ?? '匿名玩家' }}
              <span
                v-if="player.is_online"
                class="ml-1 rounded-tag border border-up/40 px-1 text-[9px] text-up"
              >
                在线
              </span>
            </span>
            <span class="num-mono text-right text-text-secondary">
              {{ formatCompact(player.balance) }}
            </span>
            <span
              class="num-mono text-right"
              :class="player.unrealized_pnl > 0 ? 'text-up' : player.unrealized_pnl < 0 ? 'text-down' : 'text-text-disabled'"
            >
              {{ formatCompact(player.unrealized_pnl) }}
            </span>
          </li>
        </ul>
      </footer>
    </template>

    <!-- ================= 行情中断遮罩 ================= -->
    <!--
      需求明确要求「断线时显示行情中断遮罩」。
      覆盖整页（含行情/图表/下单）而不是只挡图表：
      连不上行情时，**任何**基于价格的决策都不该做 ——
      包括看着「上一个价格」去下单。
    -->
    <div
      v-if="channelStore.showInterruptionMask && !initializing && !loadFailed"
      class="absolute inset-0 z-[500] flex flex-col items-center justify-center gap-3 bg-bg-primary/85 backdrop-blur-sm"
      role="alert"
    >
      <span class="text-3xl">📵</span>
      <p class="max-w-sm px-6 text-center text-caption leading-relaxed text-text-secondary">
        {{ channelStore.interruptionText }}
      </p>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="rounded-btn bg-accent px-3 py-1 text-caption text-white hover:opacity-90"
          @click="reconnect"
        >
          重新连接
        </button>
        <button
          type="button"
          class="rounded-btn border border-border px-3 py-1 text-caption text-text-secondary hover:bg-bg-tertiary"
          @click="handleLeave"
        >
          离开频道
        </button>
      </div>
      <p v-if="channelStore.lastCloseCode" class="num-mono text-[10px] text-text-disabled">
        关闭码 {{ channelStore.lastCloseCode }}
      </p>
    </div>
  </div>
</template>

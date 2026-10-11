<!--
  文件路径: frontend/src/views/Channel/ChannelLeaderboard.vue
  用途: 频道内玩家排行 —— 资金榜 / 盈利榜切换。

  需求对照
  ------------------------------------------------------------------
   · 频道内玩家排行        → channelStore.rankingByBalance / rankingByEquity
   · 资金榜 / 盈利榜切换    → 两个分段按钮

  ★★ 两个必须说清楚的口径

  1) **上榜资格：匿名玩家不上榜（用户已确认的规则）**
     而本页的数据源是 `/api/channel/{id}/players`（**导演控制台**用的接口）——
     它列出频道里的**全部**成员（含匿名），因为导演需要看到所有人。
     因此“看过来的数据”比“该上榜的人” **多**，这里必须**显式**收窄（见 rows）。
     （频道页底部那块走的是 `/api/channel/{id}/leaderboard`，
       该接口已在后端强制了资格过滤；本页因为还要展示浮盈，无法直接复用它。
       2026-10-11 起两处的**排序口径一致**：都按**频道钱包余额**。）

  2) **第二个 Tab 是「浮动盈亏榜」，不是全局那个「盈利榜」**
     · 本页 = 按 `unrealized_pnl`（**未落的浮盈浮亏**）
     · 全局榜 = Σ(结算单盈亏 − 手续费)（**已实现**）
     两者**不是同一个东西**，因此界面上必须标明差异（Tab 名已叫「浮动盈亏榜」）——
     否则玩家会发现「我在频道榜第一，全局盈利榜却找不到我」。
     为什么会这样：players 只给当前状态（余额/权益/浮盈/保证金），不给已实现盈亏；
     要给已实现必须另开接口（后端 profit 口径是按 user 而非 channel 聚合的，没有频道维度）。
     这是**如实呈现现状**，不是把浮盈冒充成盈利。

  3) **权益就是「余额」的另一个视角**
     后端 players 给了 balance（频道钱包余额）与 equity（= balance + 浮盈）。
     「资金榜」用 balance（真实到手的钱），「浮动盈亏榜」用 unrealized_pnl（还没落袋的输赢）——
     两者加起来才是 equity，界面把三个数都列出来，玩家自己看得明白。
-->

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { formatCompact, ROLE_LABELS } from '@/utils/format'
import { useChannelStore, useUserStore } from '@/stores'
import type { ChannelPlayer } from '@/types/model'

const route = useRoute()
const router = useRouter()
const channelStore = useChannelStore()
const userStore = useUserStore()

/** 排行维度 */
const scope = ref<'balance' | 'profit'>('balance')

/** 频道 ID */
const channelId = computed(() => Number(route.params.id))

/** 我的 user_id（高亮用） */
const myId = computed(() => userStore.profile?.id ?? null)

/** 排行数据（按当前维度排序） */
/**
 * 上榜行（已按资格收窄）。
 *
 * ★★ 为什么必须过滤掉没有用户名的玩家（= 匿名玩家）：
 *   这是**用户确认过的规则**（与全局榜一致：「匿名玩家不上排行榜」）。
 *   而本页的数据源 `players` 是**导演控制台**用的接口，
 *   它列出频道里的全部成员（含匿名）—— 导演需要看到所有人。
 *   因此这里必须**显式**收窄，否则“频道榜”会比全局榜宽松。
 *
 * ⚠️ 不能用 `player.role === 'player'` 过滤：
 *   `ChannelPlayer.role` 是**频道成员角色**（trader / spectator），
 *   不是用户角色（player / director / super_director）—— 同名不同义。
 *   匿名玩家的唯一特征是 `username` 为 null（后端约定，见 models/user.py）。
 *   而频道成员里**不会**有导演（导演身份记在 channels.director_id，不进 channel_members），
 *   所以这一个条件就够了。
 */
const rows = computed(() => {
  const list = scope.value === 'balance' ? channelStore.rankingByBalance : channelStore.rankingByEquity
  return list.filter((p) => p.username !== null && p.username !== undefined)
})

/**
 * 被资格过滤掉的人数（用于在界面上**如实说明**“为什么少了人”）。
 *
 * ⚠️ 不说明不行：头部写着“在线 1 / 3”而下面只有 2 行，
 *    玩家会以为榜单坏了。给一个可见的解释比默默少两行好。
 */
const excludedCount = computed(() => channelStore.players.length - rows.value.length)

/** 当前维度下用于排序与主色展示的数值 */
function valueOf(player: ChannelPlayer): number {
  return scope.value === 'balance' ? player.balance : player.unrealized_pnl
}

/** 名次（并列不特殊处理：与后端 players 的顺序一致，名次即下标 + 1） */
function rankOf(index: number): number {
  return index + 1
}

/** 前三名奖牌 */
function medalOf(index: number): string {
  return ['🥇', '🥈', '🥉'][index] ?? ''
}

/** 数值着色：盈利红 / 亏损绿（项目约定：红涨绿跌） */
function valueClass(value: number): string {
  if (value === 0) return 'text-text-secondary'
  return value > 0 ? 'text-up' : 'text-down'
}

/** 手动刷新 */
async function refresh(): Promise<void> {
  await channelStore.fetchPlayers(channelId.value)
}

const scopeOptions = [
  { key: 'balance' as const, label: '资金榜', hint: '按账户余额（= 已到手的钱）' },
  { key: 'profit' as const, label: '浮动盈亏榜', hint: '按未平仓浮动盈亏（尚未落袋）' },
]
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- ================= 头部 ================= -->
    <section class="shrink-0 rounded-card border border-border bg-bg-secondary">
      <header class="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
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
            {{ channelStore.current?.name ?? '频道' }} · 排行
          </h2>
          <span class="text-[11px] text-text-disabled">
            在线 <span class="num-mono">{{ channelStore.onlineCount }}</span> /
            <span class="num-mono">{{ channelStore.players.length }}</span>
          </span>
        </div>

        <div class="flex items-center gap-2">
          <div class="flex overflow-hidden rounded-btn border border-border">
            <button
              v-for="option in scopeOptions"
              :key="option.key"
              type="button"
              class="px-3 py-1 text-[11px] transition-colors"
              :class="
                scope === option.key
                  ? 'bg-accent/15 font-medium text-accent'
                  : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
              "
              :title="option.hint"
              @click="scope = option.key"
            >
              {{ option.label }}
            </button>
          </div>

          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
            @click="refresh"
          >
            刷新
          </button>
        </div>
      </header>

      <!-- 口径说明（重要，见文件头说明 1 / 2 / 3） -->
      <p class="px-3 py-1.5 text-[10px] leading-relaxed text-text-disabled">
        <template v-if="scope === 'balance'">
          资金榜 = <b>频道钱包余额</b>（初始值 = 频道初始资金）。
          ⚠️ 它与交易大厅的余额是<b>两个独立的钱包</b> —— 本榜只看频道那一套。
        </template>
        <template v-else>
          ⚠️ 本榜按<b>未平仓浮盈</b>排序（尚未落袋），与全局排行榜的「已实现盈亏」口径<b>不同</b>：
          平仓后浮盈归零、收益转入余额。频道接口不提供已实现盈亏，因此这里如实用浮盈。
        </template>
        <template v-if="excludedCount > 0">
          <br />
          另有 <b class="num-mono">{{ excludedCount }}</b> 人未上榜：
          与全局榜一致，<b>匿名玩家不上排行榜</b>（导演也不在频道成员里）。
        </template>
      </p>
    </section>

    <!-- ================= 表格 ================= -->
    <section class="flex min-h-0 flex-1 flex-col rounded-card border border-border bg-bg-secondary">
      <!-- 表头 -->
      <div
        class="grid shrink-0 grid-cols-[2.5rem_1fr_5.5rem_5.5rem_5.5rem_5rem] items-center gap-2 border-b border-border px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>名次</div>
        <div>玩家</div>
        <div class="text-right">余额</div>
        <div class="text-right">权益</div>
        <div class="text-right">浮动盈亏</div>
        <div class="text-right">持仓</div>
      </div>

      <!-- 空状态 -->
      <div
        v-if="rows.length === 0"
        class="flex h-32 flex-col items-center justify-center gap-1"
      >
        <span class="text-xl">🏅</span>
        <span class="text-caption text-text-secondary">暂无玩家数据</span>
        <span class="text-[11px] text-text-disabled">等同学加入频道后这里会有排名</span>
      </div>

      <!-- 数据行 -->
      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="(player, index) in rows"
          :key="player.user_id"
          class="grid grid-cols-[2.5rem_1fr_5.5rem_5.5rem_5.5rem_5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors"
          :class="player.user_id === myId ? 'bg-accent/[0.08]' : 'hover:bg-bg-tertiary/40'"
        >
          <div class="flex items-center gap-1">
            <span v-if="medalOf(index)" class="text-title-sm leading-none">{{ medalOf(index) }}</span>
            <span class="num-mono text-text-secondary">{{ rankOf(index) }}</span>
          </div>

          <div class="flex min-w-0 items-center gap-1.5">
            <span
              class="truncate-1"
              :class="player.user_id === myId ? 'font-medium text-accent' : 'text-text-primary'"
            >
              {{ player.username ?? '匿名玩家' }}
            </span>
            <span
              v-if="player.user_id === myId"
              class="shrink-0 rounded-tag border border-accent/50 px-1 text-[9px] text-accent"
            >
              我
            </span>
            <span
              v-else-if="player.role === 'spectator'"
              class="shrink-0 rounded-tag border border-border px-1 text-[9px] text-text-disabled"
              :title="ROLE_LABELS[player.role] ?? player.role"
            >
              旁观
            </span>
            <!-- 在线状态点 -->
            <span
              class="h-1.5 w-1.5 shrink-0 rounded-full"
              :class="player.is_online ? 'bg-up' : 'bg-text-disabled'"
              :title="player.is_online ? '在线' : '离线'"
            />
          </div>

          <div class="num-mono text-right text-text-secondary">
            {{ formatCompact(player.balance) }}
          </div>

          <div class="num-mono text-right text-text-primary">
            {{ formatCompact(player.equity) }}
          </div>

          <!-- 当前维度的主色列就是这一列 -->
          <div
            class="num-mono text-right"
            :class="valueClass(valueOf(player))"
            :style="scope === 'profit' ? 'font-weight:600' : ''"
          >
            {{ formatCompact(player.unrealized_pnl) }}
          </div>

          <div class="num-mono text-right text-text-secondary">
            {{ player.position_count }}
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

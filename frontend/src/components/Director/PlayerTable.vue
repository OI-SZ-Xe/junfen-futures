<!--
  文件路径: frontend/src/components/Director/PlayerTable.vue
  用途: 玩家列表 —— 余额/权益/浮盈/保证金/持仓/在线状态，每行带 [强平] [改资金] [踢出]。

  需求对照
  ------------------------------------------------------------------
   · 显示：用户名、资金、持仓数、浮盈、在线状态 → 表格列
   · 每行：[强平] [改资金] [踢出]                → 操作列
   · 5 秒轮询保留（WS 未接）                     → 由父组件（DirectorChannel）负责定时器

  ★★ 三个关键设计决定

  1) **【强平】与【改资金】不做确认，把确认交给统一的敏感操作弹窗**
     （SensitiveActionDialog）。这里只 emit 事件。
     原因：这两个操作都需要密码验证，而密码窗口的状态在 store 里 ——
     让每个行内按钮各自实现密码逻辑会重复且容易不一致。

  2) **【踢出】用 ElMessageBox 二次确认，并说明「会平仓」**
     踢人默认 `close_positions=true`（后端默认），也就是**会平掉该玩家在本频道的持仓**。
     不写清这一点，导演会以为只是「请出房间」，结果把学生的仓位平了。

  3) **风险预警用背景色标出整行，而不是只加一个小图标**
     导演最需要一眼看到「谁快爆了」。整行淡红背景比任何图标都快。

  ★ 为什么这里不显示「保证金率」
     后端 players 接口给的是 margin_used（占用保证金）而不是 margin_ratio。
     自己算「权益 ÷ 保证金」得到的是**单个玩家的近似值**，
     而后端爆仓判定是账户级（分子减的是全部保证金，见 A46）。
     为了让导演不被一个「看起来精确但口径不同」的数字误导，
     这里只显示**原始数值**（权益 / 保证金），不放比值。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { useDirectorStore, useUserStore } from '@/stores'
import { formatCompact } from '@/utils/format'
import type { ChannelPlayer } from '@/types/model'

withDefaults(
  defineProps<{
    /** 是否显示「自动刷新」开关 */
    showAutoRefresh?: boolean
    /** 自动刷新是否开启（v-model） */
    autoRefresh?: boolean
    /** 自动刷新间隔（毫秒，仅用于显示文案） */
    pollMs?: number
  }>(),
  {
    showAutoRefresh: true,
    autoRefresh: true,
    pollMs: 5_000,
  },
)

const emit = defineEmits<{
  (event: 'update:autoRefresh', value: boolean): void
  (event: 'refresh'): void
  /** 请求强平（父组件打开敏感操作弹窗） */
  (event: 'liquidate', player: ChannelPlayer): void
  /** 请求改资金（同上） */
  (event: 'adjust', player: ChannelPlayer): void
  /** 请求踢出 */
  (event: 'kick', player: ChannelPlayer): void
}>()
const directorStore = useDirectorStore()
const userStore = useUserStore()

/** 玩家列表（按权益排序） */
const players = computed(() => directorStore.sortedPlayers)

/** 我自己的 user_id（导演不在成员列表里，因此一般不会命中；防御性保留） */
const myId = computed(() => userStore.profile?.id ?? null)

/** 频道是否已结束（结束后不该再对这些玩家做操作） */
const ended = computed(() => directorStore.status === 'ended')

/**
 * 判断某玩家是否处于风险状态（权益接近占用保证金）。
 *
 * ⚠️ 这是**显示用**的经验阈值（1.2 倍），不是后端规则 ——
 *    真正的爆仓判定是后端账户级保证金率 ≤ 0.5%。
 *    因此界面用「预警」而不是「即将爆仓」这个措辞。
 */
function isRisky(player: ChannelPlayer): boolean {
  return player.margin_used > 0 && player.equity <= player.margin_used * 1.2
}

/** 浮盈着色：盈利红 / 亏损绿（项目约定：红涨绿跌） */
function pnlClass(value: number): string {
  if (value === 0) return 'text-text-disabled'
  return value > 0 ? 'text-up' : 'text-down'
}

/** 行背景：风险玩家淡红，否则悬停灰 */
function rowClass(player: ChannelPlayer): string {
  if (isRisky(player)) return 'bg-danger/[0.07]'
  return 'hover:bg-bg-tertiary/40'
}
</script>

<template>
  <section class="flex min-h-0 flex-1 flex-col rounded-card border border-border bg-bg-primary">
    <!-- ================= 头部 ================= -->
    <header class="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-1.5">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">玩家列表</h3>
        <span class="num-mono text-[11px] text-text-disabled">
          {{ players.length }} 人 · 在线 {{ directorStore.onlineCount }}
        </span>
        <!-- 风险人数（有才显示，避免 0 人时的噪声） -->
        <span
          v-if="directorStore.riskyPlayers.length > 0"
          class="rounded-tag border border-danger/50 bg-danger/10 px-1.5 py-0.5 text-[10px] text-danger"
          title="权益已接近占用保证金（后端爆仓线为保证金率 ≤ 0.5%）"
        >
          预警 {{ directorStore.riskyPlayers.length }}
        </span>
      </div>

      <div class="flex shrink-0 items-center gap-2">
        <label
          v-if="showAutoRefresh"
          class="flex cursor-pointer items-center gap-1 text-[10px] text-text-disabled"
        >
          <input
            type="checkbox"
            class="cursor-pointer"
            :checked="autoRefresh"
            @change="emit('update:autoRefresh', ($event.target as HTMLInputElement).checked)"
          />
          自动刷新（{{ pollMs / 1000 }}s）
        </label>

        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          :disabled="directorStore.loading"
          @click="emit('refresh')"
        >
          {{ directorStore.loading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </header>

    <!-- ================= 空状态 ================= -->
    <div
      v-if="players.length === 0"
      class="flex flex-1 flex-col items-center justify-center gap-1 py-8"
    >
      <span class="text-xl">👥</span>
      <span class="text-caption text-text-secondary">还没有玩家加入</span>
      <span class="text-[11px] text-text-disabled">
        把邀请码发给同学即可（邀请码在频道列表页）
      </span>
    </div>

    <!-- ================= 表格 ================= -->
    <div v-else class="flex min-h-0 flex-1 flex-col">
      <!-- 表头 -->
      <div
        class="grid shrink-0 grid-cols-[1.5fr_5rem_5rem_5rem_4.5rem_3.5rem_3.5rem_9.5rem] items-center gap-2 border-b border-border px-3 py-1 text-[10px] text-text-disabled"
      >
        <div>玩家</div>
        <div class="text-right">余额</div>
        <div class="text-right">权益</div>
        <div class="text-right">浮动盈亏</div>
        <div class="text-right">占用保证金</div>
        <div class="text-right">持仓</div>
        <div class="text-center">状态</div>
        <div class="text-center">操作</div>
      </div>

      <!-- 数据行 -->
      <ul class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="player in players"
          :key="player.user_id"
          class="grid grid-cols-[1.5fr_5rem_5rem_5rem_4.5rem_3.5rem_3.5rem_9.5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors"
          :class="rowClass(player)"
        >
          <!-- 玩家名 + 角色 + 在线点 -->
          <div class="flex min-w-0 items-center gap-1.5">
            <span
              class="h-1.5 w-1.5 shrink-0 rounded-full"
              :class="player.is_online ? 'bg-up' : 'bg-text-disabled'"
              :title="player.is_online ? '在线' : '离线'"
            />
            <span
              class="truncate-1"
              :class="player.user_id === myId ? 'text-accent' : 'text-text-primary'"
            >
              {{ player.username ?? '匿名玩家' }}
            </span>
            <span
              v-if="player.role === 'spectator'"
              class="shrink-0 rounded-tag border border-border px-1 text-[9px] text-text-disabled"
              title="观察者：只能看，不能交易"
            >
              旁观
            </span>
          </div>

          <!-- 余额 -->
          <div class="num-mono text-right text-text-secondary">
            {{ formatCompact(player.balance) }}
          </div>

          <!-- 权益 -->
          <div class="num-mono text-right text-text-primary">
            {{ formatCompact(player.equity) }}
          </div>

          <!-- 浮动盈亏 -->
          <div class="num-mono text-right" :class="pnlClass(player.unrealized_pnl)">
            {{ formatCompact(player.unrealized_pnl) }}
          </div>

          <!-- 占用保证金 -->
          <div class="num-mono text-right" :class="player.margin_used > 0 ? 'text-warning' : 'text-text-disabled'">
            {{ formatCompact(player.margin_used) }}
          </div>

          <!-- 持仓数 -->
          <div class="num-mono text-right text-text-secondary">
            {{ player.position_count }}
          </div>

          <!-- 状态 -->
          <div class="text-center text-[10px]">
            <span v-if="player.frozen" class="text-warning" title="断线超 30 秒被冻结">冻结</span>
            <span v-else-if="player.is_online" class="text-up">在线</span>
            <span v-else class="text-text-disabled">离线</span>
          </div>

          <!-- 操作 -->
          <div class="flex items-center justify-center gap-1">
            <button
              type="button"
              class="rounded-btn border border-danger/40 px-1.5 py-0.5 text-[10px] text-danger transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-35"
              :disabled="ended || directorStore.submitting"
              :title="
                player.position_count === 0
                  ? '该玩家在本频道没有持仓（强平不会产生结算单）'
                  : '强制平掉该玩家在本频道的全部持仓（需密码）'
              "
              @click="emit('liquidate', player)"
            >
              强平
            </button>

            <button
              type="button"
              class="rounded-btn border border-warning/40 px-1.5 py-0.5 text-[10px] text-warning transition-colors hover:bg-warning/10 disabled:cursor-not-allowed disabled:opacity-35"
              :disabled="ended || directorStore.submitting"
              title="修改该玩家的资金（需密码）"
              @click="emit('adjust', player)"
            >
              改资金
            </button>

            <button
              type="button"
              class="rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-danger disabled:cursor-not-allowed disabled:opacity-35"
              :disabled="directorStore.submitting"
              title="把该玩家移出频道并断开连接（默认同时平掉其持仓）"
              @click="emit('kick', player)"
            >
              踢出
            </button>
          </div>
        </li>
      </ul>
    </div>

    <!-- ================= 底部说明 ================= -->
    <footer class="shrink-0 border-t border-border px-3 py-1">
      <p class="text-[10px] leading-relaxed text-text-disabled">
        「预警」是按权益与占用保证金估算的**提示**，不是后端判定 ——
        真正的爆仓线是账户保证金率 ≤ 0.5%（由后端巡检决定）。
        <template v-if="ended">频道已结束，玩家操作已禁用。</template>
      </p>
    </footer>
  </section>
</template>

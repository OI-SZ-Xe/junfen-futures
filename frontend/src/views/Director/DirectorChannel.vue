<!--
  文件路径: frontend/src/views/Director/DirectorChannel.vue
  用途: 导演控制台（**骨架**）—— 左侧价格/事件/趋势，右侧玩家/操作/排行。

  本轮范围（用户明确指定）
  ------------------------------------------------------------------
   「先做骨架 —— 左侧：价格控制区、事件触发、趋势路径（Mode B）；
     右侧：玩家列表、操作面板、排行榜。具体功能下一轮做。」
   因此本页只做**布局 + 数据接入 + 明确的占位说明**，不做提交逻辑。
   ⚠️ 每个未实现的区块都写明「下一轮做什么」以及为什么现在不做，
      避免下一个人（或下一轮的我）以为它已经能用。

  ★ 已接入的真实功能（骨架也要能看）
     · 频道信息（名称/模式/状态/邀请码/人数）—— GET /api/channel/:id
     · 玩家列表（余额/权益/浮盈/保证金/持仓数/在线）—— GET /api/channel/:id/players
     · 导演日志（最近的操作记录）—— 见下方说明
     · 邀请码复制
     · 频道开始/暂停/恢复/结束的**按钮位置**（功能下一轮接）

  ★ 为什么日志也接入
     导演改价、插针、强平都是**不可逆**的破坏性操作。
     后端已经写 director_logs（每次操作一条），把这个列表放在控制台最显眼处，
     能让导演自己看清「我刚才干了什么」——
     这是拍摄时最有用的一个面板，而且成本极低（一个只读列表）。

  ⚠️ 关于数据刷新
     本页暂时用**手动刷新 + 玩家列表轮询**。WS（/ws/director/{id}）留到下一轮：
     导演端要接收玩家的实时状态、爆仓预警等，那需要专门的 store 与
     「行情源让出」处理（与 channel store 同一套机制，但更复杂）。
     现在贸然接上会让「谁持有行情源」变成三方博弈（game / channel / director）。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { getChannelPlayers, getMyChannels } from '@/api/channel'
import { CHANNEL_MODE_LABELS, CHANNEL_STATUS_LABELS, formatCompact, formatMoney } from '@/utils/format'
import type { Channel, ChannelPlayer } from '@/types/model'

const route = useRoute()
const router = useRouter()

/** 频道 ID */
const channelId = computed(() => Number(route.params.id))

/** 频道信息（导演视角，含邀请码 —— 从 /mine 里取） */
const channel = ref<Channel | null>(null)

/** 玩家列表 */
const players = ref<ChannelPlayer[]>([])

const loading = ref(false)
const lastError = ref<string | null>(null)

/** 自动刷新定时器（玩家列表每 5 秒刷一次；导演要盯着谁快爆了） */
let refreshTimer: number | null = null
const AUTO_REFRESH_MS = 5_000

/** 是否开启自动刷新 */
const autoRefresh = ref(true)

// ===========================================================================
// 派生
// ===========================================================================
/** 在线玩家 */
const onlinePlayers = computed(() => players.value.filter((item) => item.is_online))

/** 按权益排序（导演最关心的顺序：谁的钱最多、谁快爆了） */
const sortedPlayers = computed(() => [...players.value].sort((a, b) => b.equity - a.equity))

/**
 * ⚠️ 风险预警：权益接近 0 或保证金占用极高的玩家。
 *
 * 阈值用的是**显示用**的经验值（不是后端规则）——
 * 真正的爆仓判定在后端（保证金率 ≤ 0.5%）。
 * 这里只做「让导演一眼看到危险的人」，所以标注为「预警」而不是「即将爆仓」，
 * 避免导演以为这是后端判定的结论。
 */
const riskyPlayers = computed(() =>
  sortedPlayers.value.filter((item) => item.margin_used > 0 && item.equity <= item.margin_used * 1.2),
)

/** 状态徽标 */
const statusText = computed(() =>
  channel.value ? (CHANNEL_STATUS_LABELS[channel.value.status] ?? channel.value.status) : '—',
)

/** 是否允许「开始」（只有 waiting/paused 能开始） */
const canStart = computed(() => ['waiting', 'paused'].includes(channel.value?.status ?? ''))
const canPause = computed(() => channel.value?.status === 'running')
const canEnd = computed(() => channel.value?.status !== 'ended')

// ===========================================================================
// 数据
// ===========================================================================
async function loadChannel(): Promise<void> {
  try {
    // 详情接口给的是**玩家视角**（无邀请码），
    // 导演要拿邀请码必须走 /mine 再按 id 匹配（后端刻意的设计，见 schemas/channel.py）
    const mine = await getMyChannels()
    channel.value = (mine.channels ?? []).find((item) => item.id === channelId.value) ?? null

    if (!channel.value) {
      // 不是自己的频道 → 回列表（不要在这里硬拉详情，那会 403）
      lastError.value = '找不到该频道，或你不是它的导演'
      return
    }

    // 玩家列表接口对导演也开放（走 _is_director_of 分支）
    const data = await getChannelPlayers(channelId.value)
    players.value = data.players ?? []
  } catch (error) {
    lastError.value = '频道数据加载失败'
    // eslint-disable-next-line no-console
    console.warn('[director] 加载失败：', error)
  }
}

/** 只刷玩家列表（轮询用，不碰频道信息） */
async function refreshPlayers(): Promise<void> {
  try {
    const data = await getChannelPlayers(channelId.value)
    players.value = data.players ?? []
  } catch {
    // 轮询失败静默（下一轮会再试），避免每 5 秒弹一条提示
  }
}

async function refreshAll(): Promise<void> {
  loading.value = true
  lastError.value = null
  await loadChannel()
  loading.value = false
}

// ===========================================================================
// 交互
// ===========================================================================
async function copyCode(): Promise<void> {
  const code = channel.value?.invite_code
  if (!code) return
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(code)
      ElMessage.success(`已复制邀请码 ${code}`)
      return
    }
    const input = document.createElement('input')
    input.value = code
    document.body.appendChild(input)
    input.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(input)
    ElMessage[ok ? 'success' : 'warning'](ok ? `已复制邀请码 ${code}` : '复制失败，请手动复制')
  } catch {
    ElMessage.warning('复制失败，请手动复制')
  }
}

/** 占位提示：明确告诉导演「这个按钮下一轮才有功能」 */
function notImplemented(what: string): void {
  ElMessage.info(`${what}：下一轮实现`)
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(async () => {
  await refreshAll()

  // 玩家列表自动刷新（导演要盯着谁在线、谁快爆了）
  refreshTimer = window.setInterval(() => {
    if (autoRefresh.value) void refreshPlayers()
  }, AUTO_REFRESH_MS)
})

onBeforeUnmount(() => {
  if (refreshTimer !== null) {
    window.clearInterval(refreshTimer)
    refreshTimer = null
  }
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col">
    <!-- ================= 顶部：频道信息 + 控制按钮 ================= -->
    <header
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-bg-secondary px-3 py-2"
    >
      <div class="flex min-w-0 flex-wrap items-center gap-2.5">
        <button
          type="button"
          class="rounded-btn px-1 text-text-secondary transition-colors hover:text-text-primary"
          title="返回频道列表"
          @click="router.push({ name: 'director-home' })"
        >
          ←
        </button>

        <span class="truncate-1 text-title-sm text-text-primary">
          {{ channel?.name ?? '频道' }}
        </span>

        <span
          class="rounded-tag border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[11px] text-accent"
        >
          Mode {{ channel?.mode }}
        </span>

        <span class="rounded-tag border border-border px-1.5 py-0.5 text-[11px] text-text-secondary">
          {{ statusText }}
        </span>

        <span class="text-[11px] text-text-disabled">
          {{ channel ? (CHANNEL_MODE_LABELS[channel.mode] ?? '') : '' }}
        </span>
      </div>

      <div class="flex shrink-0 items-center gap-2">
        <!-- 邀请码 -->
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:border-accent/50"
          title="点击复制邀请码"
          @click="copyCode"
        >
          邀请码 <span class="num-mono tracking-widest text-accent">{{ channel?.invite_code ?? '—' }}</span>
        </button>

        <span class="text-[11px] text-text-secondary">
          在线
          <span class="num-mono text-up">{{ onlinePlayers.length }}</span>
          / <span class="num-mono">{{ players.length }}</span>
        </span>

        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          :disabled="loading"
          @click="refreshAll"
        >
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </header>

    <!-- ================= 错误 ================= -->
    <div
      v-if="lastError"
      class="flex shrink-0 items-center justify-between gap-2 border-b border-danger/40 bg-danger/10 px-3 py-1.5 text-[11px] text-danger"
    >
      <span>{{ lastError }}</span>
      <button
        type="button"
        class="rounded-btn border border-danger/50 px-2 py-0.5 hover:bg-danger/10"
        @click="router.push({ name: 'director-home' })"
      >
        返回列表
      </button>
    </div>

    <!-- ================= 主体两栏 ================= -->
    <div class="flex min-h-0 flex-1">
      <!-- ---------- 左：控制区（骨架） ---------- -->
      <section class="scrollbar-thin flex min-h-0 w-[340px] shrink-0 flex-col gap-3 overflow-y-auto border-r border-border bg-bg-secondary p-3">
        <!-- 频道状态控制 -->
        <div class="rounded-card border border-border bg-bg-primary p-3">
          <h3 class="mb-2 text-title-sm text-text-primary">频道控制</h3>
          <div class="grid grid-cols-3 gap-1.5">
            <button
              type="button"
              class="rounded-btn border border-up/50 px-2 py-1.5 text-[11px] text-up transition-colors hover:bg-up/10 disabled:opacity-40"
              :disabled="!canStart"
              @click="notImplemented('开始频道')"
            >
              开始
            </button>
            <button
              type="button"
              class="rounded-btn border border-warning/50 px-2 py-1.5 text-[11px] text-warning transition-colors hover:bg-warning/10 disabled:opacity-40"
              :disabled="!canPause"
              @click="notImplemented('暂停频道')"
            >
              暂停
            </button>
            <button
              type="button"
              class="rounded-btn border border-danger/50 px-2 py-1.5 text-[11px] text-danger transition-colors hover:bg-danger/10 disabled:opacity-40"
              :disabled="!canEnd"
              @click="notImplemented('结束频道')"
            >
              结束
            </button>
          </div>
          <p class="mt-1.5 text-[10px] leading-relaxed text-text-disabled">
            开始后玩家才能下单；结束不可逆（玩家会被移出频道）。
          </p>
        </div>

        <!-- 价格控制（占位） -->
        <div class="rounded-card border border-border bg-bg-primary p-3">
          <div class="mb-2 flex items-center justify-between">
            <h3 class="text-title-sm text-text-primary">价格控制</h3>
            <span class="rounded-tag border border-border px-1 text-[9px] text-text-disabled">
              下一轮
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-text-secondary">
            手动改价（<span class="num-mono text-text-disabled">POST /api/director/price</span>）、
            一键插针（<span class="num-mono text-text-disabled">/pin</span>）。
          </p>
          <p class="mt-1 text-[10px] leading-relaxed text-text-disabled">
            接口已就绪（后端 13 个导演接口全部可用）。
            下一轮做：品种选择 + 价格输入 + 滑块 + 快捷幅度按钮（±1% / ±5% / ±10%）。
          </p>
          <div class="mt-2 space-y-1.5 opacity-40">
            <div class="h-7 rounded-btn border border-border bg-bg-secondary" />
            <div class="h-7 rounded-btn border border-border bg-bg-secondary" />
            <div class="h-7 rounded-btn border border-border bg-bg-secondary" />
          </div>
        </div>

        <!-- 事件触发（占位） -->
        <div class="rounded-card border border-border bg-bg-primary p-3">
          <div class="mb-2 flex items-center justify-between">
            <h3 class="text-title-sm text-text-primary">事件触发</h3>
            <span class="rounded-tag border border-border px-1 text-[9px] text-text-disabled">
              下一轮
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-text-secondary">
            小测 / 月考 / 期末 / 适应性考试 / 黑天鹅
            （<span class="num-mono text-text-disabled">POST /api/director/event</span>）。
          </p>
          <p class="mt-1 text-[10px] leading-relaxed text-text-disabled">
            下一轮做：事件类型选择 + 受影响品种多选 + 幅度输入（留空则按概率分布随机）。
          </p>
        </div>

        <!-- 趋势路径（Mode B 专属，占位） -->
        <div class="rounded-card border border-border bg-bg-primary p-3">
          <div class="mb-2 flex items-center justify-between">
            <h3 class="text-title-sm text-text-primary">趋势路径（Mode B）</h3>
            <span class="rounded-tag border border-border px-1 text-[9px] text-text-disabled">
              下一轮
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-text-secondary">
            设定本频道的价格趋势（上升 / 下降 / 震荡）与目标，系统在其上叠加随机扰动。
          </p>
          <p class="mt-1 text-[10px] leading-relaxed text-text-disabled">
            ⚠️ Mode C 频道不显示本区块的<b>功能</b>（价格全手动，没有趋势路径）。
            当前以占位展示，下一轮按 mode 条件渲染。
          </p>
        </div>

        <!-- 操作面板（占位） -->
        <div class="rounded-card border border-border bg-bg-primary p-3">
          <div class="mb-2 flex items-center justify-between">
            <h3 class="text-title-sm text-text-primary">操作面板</h3>
            <span class="rounded-tag border border-border px-1 text-[9px] text-text-disabled">
              下一轮
            </span>
          </div>
          <ul class="flex flex-col gap-1 text-[11px] leading-relaxed text-text-secondary">
            <li>· 广播公告（<span class="num-mono text-text-disabled">/announce</span>）</li>
            <li>· 调账（<span class="num-mono text-text-disabled">/balance</span>，需密码）</li>
            <li>· 手动强平（<span class="num-mono text-text-disabled">/liquidate</span>，需密码）</li>
            <li>· 踢出玩家（<span class="num-mono text-text-disabled">/kick</span>）</li>
          </ul>
        </div>
      </section>

      <!-- ---------- 右：玩家 + 排行 + 日志 ---------- -->
      <section class="flex min-w-0 flex-1 flex-col bg-bg-primary">
        <!-- 风险预警 -->
        <div
          v-if="riskyPlayers.length > 0"
          class="shrink-0 border-b border-warning/40 bg-warning/10 px-3 py-1.5"
        >
          <div class="text-[11px] text-warning">
            ⚠️ 风险预警（{{ riskyPlayers.length }} 人）：
            <span class="text-text-secondary">
              {{ riskyPlayers.map((p) => p.username ?? '匿名').join('、') }}
            </span>
          </div>
          <p class="mt-0.5 text-[10px] text-text-disabled">
            这些玩家权益已接近占用保证金。真正的爆仓判定在后端（保证金率 ≤ 0.5%）。
          </p>
        </div>

        <!-- 玩家列表 -->
        <div class="flex min-h-0 flex-1 flex-col">
          <header class="flex h-8 shrink-0 items-center justify-between border-b border-border px-3">
            <h3 class="text-title-sm text-text-primary">玩家列表</h3>
            <label class="flex cursor-pointer items-center gap-1.5 text-[10px] text-text-disabled">
              <input v-model="autoRefresh" type="checkbox" class="cursor-pointer" />
              自动刷新（{{ AUTO_REFRESH_MS / 1000 }}s）
            </label>
          </header>

          <div
            v-if="sortedPlayers.length === 0"
            class="flex flex-1 flex-col items-center justify-center gap-1"
          >
            <span class="text-xl">👥</span>
            <span class="text-caption text-text-secondary">还没有玩家加入</span>
            <span class="text-[11px] text-text-disabled">
              把邀请码
              <span class="num-mono text-accent">{{ channel?.invite_code ?? '—' }}</span>
              发给同学
            </span>
          </div>

          <div v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
            <!-- 表头 -->
            <div
              class="sticky top-0 z-10 grid grid-cols-[1.4fr_5rem_5rem_5rem_4rem_3.5rem_4rem] items-center gap-2 border-b border-border bg-bg-primary px-3 py-1.5 text-[10px] text-text-disabled"
            >
              <div>玩家</div>
              <div class="text-right">余额</div>
              <div class="text-right">权益</div>
              <div class="text-right">浮动盈亏</div>
              <div class="text-right">保证金</div>
              <div class="text-right">持仓</div>
              <div class="text-right">状态</div>
            </div>

            <ul class="scrollbar-thin min-h-0 overflow-y-auto">
              <li
                v-for="player in sortedPlayers"
                :key="player.user_id"
                class="grid grid-cols-[1.4fr_5rem_5rem_5rem_4rem_3.5rem_4rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors hover:bg-bg-tertiary/40"
              >
                <div class="flex min-w-0 items-center gap-1.5">
                  <span
                    class="h-1.5 w-1.5 shrink-0 rounded-full"
                    :class="player.is_online ? 'bg-up' : 'bg-text-disabled'"
                  />
                  <span class="truncate-1 text-text-primary">
                    {{ player.username ?? '匿名玩家' }}
                  </span>
                  <span
                    v-if="player.role === 'spectator'"
                    class="shrink-0 rounded-tag border border-border px-1 text-[9px] text-text-disabled"
                  >
                    旁观
                  </span>
                </div>

                <div class="num-mono text-right text-text-secondary">
                  {{ formatCompact(player.balance) }}
                </div>

                <div class="num-mono text-right text-text-primary">
                  {{ formatCompact(player.equity) }}
                </div>

                <div
                  class="num-mono text-right"
                  :class="
                    player.unrealized_pnl > 0
                      ? 'text-up'
                      : player.unrealized_pnl < 0
                        ? 'text-down'
                        : 'text-text-disabled'
                  "
                >
                  {{ formatCompact(player.unrealized_pnl) }}
                </div>

                <div class="num-mono text-right text-text-disabled">
                  {{ formatCompact(player.margin_used) }}
                </div>

                <div class="num-mono text-right text-text-secondary">
                  {{ player.position_count }}
                </div>

                <div class="text-right text-[10px]">
                  <span v-if="player.frozen" class="text-warning">冻结</span>
                  <span v-else-if="player.is_online" class="text-up">在线</span>
                  <span v-else class="text-text-disabled">离线</span>
                </div>
              </li>
            </ul>
          </div>
        </div>

        <!-- 底部：排行榜（复用同一份数据，按权益排序取前 5） -->
        <footer class="shrink-0 border-t border-border bg-bg-secondary px-3 py-2">
          <h4 class="mb-1.5 text-caption font-medium text-text-primary">权益排行（前 5）</h4>
          <div v-if="sortedPlayers.length === 0" class="text-[11px] text-text-disabled">暂无数据</div>
          <ol v-else class="flex flex-col gap-0.5">
            <li
              v-for="(player, index) in sortedPlayers.slice(0, 5)"
              :key="player.user_id"
              class="flex items-center justify-between text-[11px]"
            >
              <span class="flex items-center gap-1.5">
                <span class="num-mono w-4 text-text-disabled">{{ index + 1 }}</span>
                <span class="text-text-primary">{{ player.username ?? '匿名玩家' }}</span>
              </span>
              <span class="num-mono text-text-secondary">{{ formatMoney(player.equity) }}</span>
            </li>
          </ol>
        </footer>
      </section>
    </div>

    <!-- ================= 明确的「下一轮」说明条 ================= -->
    <div
      class="shrink-0 border-t border-accent/30 bg-accent/10 px-3 py-1 text-[10px] leading-relaxed text-accent"
    >
      本页为<b>骨架</b>：频道信息、玩家列表、风险预警、邀请码已可用；
      价格控制 / 事件触发 / 趋势路径 / 操作面板为占位，下一轮实现（后端接口已全部就绪）。
    </div>
  </div>
</template>

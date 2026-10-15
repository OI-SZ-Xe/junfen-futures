<!--
  文件路径: frontend/src/views/Director/DirectorChannel.vue
  用途: 导演控制台（**完整功能**）—— 左栏价格与事件，右栏玩家与操作与日志。

  本轮完成（用户清单 7 项）
  ------------------------------------------------------------------
   1) 频道状态切换（开始 / 暂停 / 恢复 / 结束，结束二次确认）      → StatusControl
   2) 价格控制 + 插针（品种选择 / 手动改价 / 滑块幅度 ±100%）      → PriceControl
   3) 事件触发（5 个预设 + 自定义：品种 / 方向 / 幅度）            → EventTrigger
   4) 操作面板（公告 / 敏感操作密码状态 / 指引）                    → OperationPanel
   5) 玩家列表增强（余额·权益·浮盈·保证金·持仓·在线 + 行内三按钮）→ PlayerTable
   6) 导演日志查看（最近 50 条：时间 / 操作 / 目标 / 详情）          → DirectorLogs
   7) 左栏 / 右栏布局                                              → 本文件

  ★★ 四个关键设计决定

  1) **敏感操作密码窗口：10 分钟、内存态、延迟验证**（用户确认的方案 (b)）
     详见 stores/director.ts 文件头的长说明。要点：
       · 前端**没有**新增「单独验证密码」接口 ——
         那会变成一个离线爆破密码的预言机（不产生业务痕迹、无频率限制）
       · 第一次做强平 / 改资金时，弹窗里要求输密码；成功后开启 10 分钟窗口
       · 密码只存在 Pinia 的内存 ref 里，**刷新页面即失效**，不写 localStorage
       · 窗口内可手动「锁定」，且密码错误会自动锁定

  2) **为什么价格表 2 秒轮询、玩家列表 5 秒轮询**（两处不同频率）
     价格是「改价 / 插针」的**基准价**：显示滞后会让导演按旧价插针，
     打出意料之外的幅度（比如以为插 -5% 实际是 -12%）。
     玩家列表的变化慢得多（只有开平仓才动），5 秒足够。
     轮询在 `document.hidden` 时**跳过** —— 老师切到别的标签页时不该继续打请求。

  3) **导演端 WS 本轮不接（按用户确认）**
     `/ws/director/{id}` 会推 snapshot + tick，但它会让「谁持有行情源」
     从两方（game / channel）变三方，而现在的 `suspend/resume` 设计只覆盖两方。
     功能先做完，最后统一处理 —— 这也避免了每加一个功能都要重想让出逻辑。

  4) **页面上所有「危险」都有明确措辞与二次确认**
     这个页面上的每个按钮都可能影响真实（模拟）资产：
     插针会让玩家爆仓、强平不可逆、结束频道不可逆、踢人会平仓。
     因此确认框里逐条列出后果，而不是笼统的「确定吗」。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import DirectorLogs from '@/components/Director/DirectorLogs.vue'
import EventTrigger from '@/components/Director/EventTrigger.vue'
import OperationPanel from '@/components/Director/OperationPanel.vue'
import PlayerTable from '@/components/Director/PlayerTable.vue'
import PriceControl from '@/components/Director/PriceControl.vue'
import ScriptPanel from '@/components/Director/ScriptPanel.vue'
import SensitiveActionDialog, {
  type SensitiveMode,
} from '@/components/Director/SensitiveActionDialog.vue'
import StatusControl from '@/components/Director/StatusControl.vue'
import { getMyChannels } from '@/api/channel'
import { useDirectorStore } from '@/stores'
import type { Channel, ChannelPlayer } from '@/types/model'

const route = useRoute()
const router = useRouter()
const directorStore = useDirectorStore()

/** 频道 ID */
const channelId = computed(() => Number(route.params.id))

/** 频道基础信息（含邀请码 —— 从 /channel/mine 取，见下方说明） */
const channelBasic = ref<Channel | null>(null)

/** 初始化状态 */
const initializing = ref(true)
const loadFailed = ref(false)

/** 自动刷新开关（玩家列表 + 价格表共用） */
const autoRefresh = ref(true)

/** 敏感操作弹窗 */
const sensitiveVisible = ref(false)
const sensitiveMode = ref<SensitiveMode>('liquidate')
const sensitiveTarget = ref<ChannelPlayer | null>(null)

/** 定时器 */
let playersTimer: number | null = null
let pricesTimer: number | null = null
let clockTimer: number | null = null

// ===========================================================================
// 初始化与轮询
// ===========================================================================
/**
 * 加载频道基础信息。
 *
 * ⚠️ 为什么要走 `/channel/mine` 而不是 `/channel/{id}`：
 *   后者返回的是**玩家视角**（`ChannelPlayOut`，**没有邀请码**）；
 *   导演要拿邀请码必须用 `/mine` 再按 id 匹配。
 *   这是后端刻意的设计（一个接口只承担一种视角），
 *   因此这里不能图省事直接用详情接口 —— 否则邀请码永远是空的。
 */
async function loadBasic(): Promise<void> {
  try {
    const mine = await getMyChannels()
    const found = (mine.channels ?? []).find((item) => item.id === channelId.value)
    if (!found) {
      loadFailed.value = true
      return
    }
    channelBasic.value = found
  } catch (error) {
    loadFailed.value = true
    // eslint-disable-next-line no-console
    console.warn('[director] 频道信息加载失败：', error)
  }
}

/** 每 tick 执行一次受「页面可见 + 自动刷新」控制的轮询 */
function poll(): void {
  if (!autoRefresh.value) return
  // 页面不可见时跳过：老师切走标签页时不该继续打请求
  if (typeof document !== 'undefined' && document.hidden) return
  void directorStore.fetchPrices()
  void directorStore.fetchPlayers()
}

/** 建立轮询定时器 */
function startTimers(): void {
  stopTimers()
  // 价格：2 秒（改价/插针的基准价，滞后会打出意外幅度）
  pricesTimer = window.setInterval(() => poll(), directorStore.PRICES_POLL_MS)
  // 玩家：5 秒（只有开平仓才变，频率可以低）
  playersTimer = window.setInterval(() => {
    if (!autoRefresh.value || document.hidden) return
    void directorStore.fetchPlayers()
  }, directorStore.PLAYERS_POLL_MS)
  // 密码窗口倒计时：1 秒（纯本地显示，不发请求）
  clockTimer = window.setInterval(() => directorStore.tickClock(), 1_000)
}

function stopTimers(): void {
  if (pricesTimer !== null) window.clearInterval(pricesTimer)
  if (playersTimer !== null) window.clearInterval(playersTimer)
  if (clockTimer !== null) window.clearInterval(clockTimer)
  pricesTimer = null
  playersTimer = null
  clockTimer = null
}

async function init(): Promise<void> {
  initializing.value = true
  loadFailed.value = false

  await loadBasic()
  if (loadFailed.value || !channelBasic.value) {
    initializing.value = false
    return
  }

  // 用频道基础信息初始化 store（状态以 /prices 的返回为准，那里更实时）
  await directorStore.init({
    id: channelBasic.value.id,
    name: channelBasic.value.name,
    mode: channelBasic.value.mode,
    status: channelBasic.value.status,
    initial_fund: channelBasic.value.initial_fund,
    player_count: channelBasic.value.player_count,
    online_count: channelBasic.value.online_count,
    can_trade: channelBasic.value.status === 'running',
    member_role: null,
    created_at: channelBasic.value.created_at,
    ended_at: channelBasic.value.ended_at,
  })

  startTimers()
  initializing.value = false
}

onMounted(() => {
  void init()
})

onBeforeUnmount(() => {
  stopTimers()
  // 清掉密码窗口：离开控制台后不该保留「已验证」状态
  // （这是安全考量 —— 别人接着用这台电脑时不该继承）
  directorStore.lockSensitive()
})

// ---- 在频道间直接切换 → 重新初始化 ----
watch(channelId, () => {
  void init()
})

// ===========================================================================
// 敏感操作
// ===========================================================================
function openSensitive(mode: SensitiveMode, player: ChannelPlayer): void {
  sensitiveMode.value = mode
  sensitiveTarget.value = player
  sensitiveVisible.value = true
}

function handleSensitiveDone(payload: { message: string }): void {
  ElMessage.success(payload.message)
}

// ===========================================================================
// 踢人（需要二次确认，说明会平仓）
// ===========================================================================
async function handleKick(player: ChannelPlayer): Promise<void> {
  const name = player.username ?? '匿名玩家'
  try {
    await ElMessageBox.confirm(
      `确定把「${name}」踢出频道？\n\n` +
        (player.position_count > 0
          ? `⚠️ 该玩家在本频道有 ${player.position_count} 笔持仓，会被**全部平掉**（按正常平仓处理，不算爆仓）。\n\n`
          : '该玩家在本频道没有持仓。\n\n') +
        '· 该玩家的连接会被断开，需要重新用邀请码加入\n' +
        '· 其账户余额与其它频道的持仓不受影响\n\n' +
        '确认踢出？',
      '确认踢出玩家',
      {
        confirmButtonText: '踢出',
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return
  }

  const result = await directorStore.kick(player.user_id)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '踢出失败')
    return
  }
  ElMessage.success(result.message || `已踢出 ${name}`)
}

// ===========================================================================
// 展示
// ===========================================================================
/** 顶部状态徽标 */
const statusMeta = computed(() => directorStore.statusMeta)

/** 邀请码复制 */
async function copyInviteCode(): Promise<void> {
  const code = channelBasic.value?.invite_code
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

/** 频道结束后的提示（所有写操作都会被后端拒绝，这里提前说明） */
const endedHint = computed(() => directorStore.status === 'ended')
</script>

<template>
  <div class="flex h-full min-h-0 flex-col">
    <!-- ================= 加载中 ================= -->
    <div v-if="initializing" class="flex h-full items-center justify-center">
      <span class="text-caption text-text-secondary">正在加载控制台…</span>
    </div>

    <!-- ================= 加载失败 ================= -->
    <div v-else-if="loadFailed" class="flex h-full flex-col items-center justify-center gap-3">
      <span class="text-2xl">🎬</span>
      <p class="text-caption text-text-secondary">找不到该频道，或你不是它的导演</p>
      <button
        type="button"
        class="rounded-btn border border-border px-3 py-1 text-caption text-text-secondary hover:bg-bg-tertiary"
        @click="router.push({ name: 'director-home' })"
      >
        返回频道列表
      </button>
    </div>

    <!-- ================= 主界面 ================= -->
    <template v-else>
      <!-- ---------- 顶部条 ---------- -->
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
            {{ channelBasic?.name ?? '频道' }}
          </span>

          <span
            class="rounded-tag border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[11px] text-accent"
          >
            Mode {{ channelBasic?.mode }}
          </span>

          <span class="rounded-tag border px-1.5 py-0.5 text-[11px]" :class="statusMeta.cls">
            {{ statusMeta.text }}
          </span>

          <span class="text-[11px] text-text-secondary">
            在线
            <span class="num-mono text-up">{{ directorStore.onlineCount }}</span>
            /
            <span class="num-mono">{{ directorStore.players.length }}</span>
          </span>
        </div>

        <div class="flex shrink-0 flex-wrap items-center gap-2">
          <!-- 邀请码（点击复制） -->
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:border-accent/50"
            title="点击复制邀请码"
            @click="copyInviteCode"
          >
            邀请码
            <span class="num-mono tracking-widest text-accent">
              {{ channelBasic?.invite_code ?? '—' }}
            </span>
          </button>

          <!-- 自动刷新开关 -->
          <label class="flex cursor-pointer items-center gap-1 text-[10px] text-text-disabled">
            <input
              v-model="autoRefresh"
              type="checkbox"
              class="cursor-pointer"
              title="关闭后不再自动轮询（可手动刷新）"
            />
            自动刷新
          </label>

          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
            :disabled="directorStore.loading"
            @click="directorStore.refreshAll()"
          >
            {{ directorStore.loading ? '刷新中…' : '刷新' }}
          </button>
        </div>
      </header>

      <!-- ---------- 结束提示 ---------- -->
      <div
        v-if="endedHint"
        class="shrink-0 border-b border-warning/40 bg-warning/10 px-3 py-1 text-[11px] text-warning"
      >
        频道已结束 —— 价格、事件、玩家操作都已禁用（历史日志与数据仍可查看）。
      </div>

      <!-- ---------- 主体两栏 ---------- -->
      <div class="flex min-h-0 flex-1">
        <!-- ============ 左栏：控制区 ============ -->
        <section
          class="scrollbar-thin flex min-h-0 w-[330px] shrink-0 flex-col gap-3 overflow-y-auto border-r border-border bg-bg-secondary p-3"
        >
          <!-- 1. 频道状态 -->
          <StatusControl />

          <!-- 2. 价格控制 + 插针 -->
          <PriceControl />

          <!-- 3. 事件触发 -->
          <EventTrigger />

          <!-- 3.5 剧本库（一键加载剧情，拍摄效率） -->
          <!--   ★ 放在左栏最下：它是“开拍前一次性”的操作，
                 而改价/插针/事件是拍摄中反复点的 —— 顺序按使用频率排。 -->
          <ScriptPanel />
        </section>

        <!-- ============ 右栏：玩家 + 操作 + 日志 ============ -->
        <section class="flex min-w-0 flex-1 flex-col gap-3 overflow-y-auto bg-bg-primary p-3">
          <!-- 4. 玩家列表（含行内 强平 / 改资金 / 踢出） -->
          <div class="flex min-h-[280px] shrink-0 flex-col">
            <PlayerTable
              v-model:auto-refresh="autoRefresh"
              :poll-ms="directorStore.PLAYERS_POLL_MS"
              @refresh="directorStore.fetchPlayers()"
              @liquidate="(player) => openSensitive('liquidate', player)"
              @adjust="(player) => openSensitive('balance', player)"
              @kick="handleKick"
            />
          </div>

          <!-- 5. 操作面板（公告 + 密码状态） -->
          <OperationPanel class="shrink-0" />

          <!-- 6. 操作日志 -->
          <DirectorLogs class="shrink-0" />
        </section>
      </div>
    </template>

    <!-- ================= 敏感操作弹窗 ================= -->
    <SensitiveActionDialog
      v-model="sensitiveVisible"
      :mode="sensitiveMode"
      :target="sensitiveTarget"
      @done="handleSensitiveDone"
    />
  </div>
</template>

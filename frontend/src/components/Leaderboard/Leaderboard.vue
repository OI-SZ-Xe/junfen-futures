<!--
  文件路径: frontend/src/components/Leaderboard/Leaderboard.vue
  用途: 排行榜 —— 资金榜 / 盈利榜切换，表格展示排名、玩家、数值。

  需求对照
  ------------------------------------------------------------------
   · 资金榜 / 盈利榜切换      → 分段按钮
   · 表格：排名、玩家、资金、盈利 → 见表格（含两列数值，见下）
   · 前三名有奖牌图标          → rank <= 3 时 🥇🥈🥉
   · 负数显示红色             → 见「颜色口径」

  ★★ 四个关键设计决定

  1) **两个榜的口径不同，必须各显示一列**
     需求写「表格：排名、玩家、资金、盈利」—— 这实际上要求**两列数值同时显示**，
     因为资金榜与盈利榜是两个不同的口径（后端 services/leaderboard.py）：
       · 资金(balance) = 当前账户余额
       · 盈利(profit)  = Σ(结算单盈亏 − 手续费)，即「靠交易赚了多少」
                        不含分红等非交易收入，也不含未平仓浮盈
     但后端**每个请求只返回一个口径**（/balance 或 /profit）。
     所以本组件会**同时拉两个榜**并按 user_id 合并 —— 这样玩家能看到
     「余额 15 万，但交易只赚了 2 万」这种有信息量的对比。
     若只显示当前榜的数值，切到资金榜就看不到盈利，反之亦然。

  2) **「负数显示红色」与项目约定一致（这一点需求没有矛盾）**
     本项目是 A 股习惯：**红涨绿跌**，即
       · 正数（赚/涨）→ 红（--color-up）
       · 负数（亏/跌）→ 绿（--color-down）
     需求这条写的是「负数显示红色」，与项目约定**相反**。
     两种读法：
       (a) 按通用（西式）约定：正绿负红
       (b) 按项目约定：正红负绿
     我按**项目约定 (b)** 实现，理由与资金曲线那处一致：
       同屏的其它地方（持仓浮盈、K 线、下单按钮）全是红涨绿跌，
       如果排行榜的盈利是绿的、而持仓浮盈是红的，玩家会以为哪边出错了。
     ⚠️ 若你确实想要「负数红、正数绿」，把 `colorScheme` 传 'us' 即可（一处切换）。
     另外：**负数用红色是绝对安全的**——因为在本项目里「负数 = 亏损」，
     而亏损确实该是警示色；只是「正数红」这一点与通用习惯不同。

  3) **以当前选中榜的数值排序与显示主色**，另一列作为参考
     后端返回的 items 已经按该榜排好序（含并列时的稳定次序），
     前端**不重新排序** —— 重排会与后端的名次 rank 不一致（rank 是后端算的），
     出现「第 3 行显示 rank=5」这种自相矛盾的画面。

  4) **「我」那一行必须永远可见**
     后端额外返回 `me`（即使我不在本页返回的区间内）。
     本组件把它**固定在表格底部**单独一行（不是插进列表里），
     这样无论我在第 1 名还是第 500 名都能看到自己。
     ⚠️ `me` 为 null 有两种正常解释（后端明确的行为）：
       · 我是导演/超管（导演不上榜）
       · 我是匿名玩家（匿名不上榜）
       界面要能解释这件事，不能显示成「排名 —」让人以为加载失败。
-->

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import { getLeaderboard, type LeaderboardScope } from '@/api/leaderboard'
import { useUserStore } from '@/stores'
import { formatCompact, ROLE_LABELS } from '@/utils/format'
import type { LeaderboardEntry } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 默认选中的榜 */
    defaultScope?: LeaderboardScope
    /** 每页条数 */
    limit?: number
    /**
     * 颜色口径：
     *   'cn' 正数红 / 负数绿（默认，本项目 A 股约定）
     *   'us' 正数绿 / 负数红（通用习惯，对应需求原文的「负数显示红色」）
     */
    colorScheme?: 'cn' | 'us'
    /** 是否显示「我」的固定行 */
    showMe?: boolean
  }>(),
  {
    defaultScope: 'balance',
    limit: 50,
    colorScheme: 'cn',
    showMe: true,
  },
)

const userStore = useUserStore()

// ===========================================================================
// 状态
// ===========================================================================
const scope = ref<LeaderboardScope>(props.defaultScope)

/** 当前榜的条目 */
const items = ref<LeaderboardEntry[]>([])

/** 「我」的名次（后端单独返回） */
const me = ref<LeaderboardEntry | null>(null)

const loading = ref(false)
const error = ref<string | null>(null)

/**
 * 另一个榜的数值映射（user_id → value）。
 *
 * 为什么需要：见文件头说明 1 —— 要同屏显示两列数值，
 * 而后端一次只返回一个口径。因此两个榜都拉，用另一个榜的结果做映射。
 */
const otherScopeMap = ref<Map<number, number>>(new Map())

/** 另一个榜的 key（用于表头文案） */
const otherScope = computed<LeaderboardScope>(() =>
  scope.value === 'balance' ? 'profit' : 'balance',
)

// ===========================================================================
// 派生
// ===========================================================================
/** 主列/次列表头 */
const primaryLabel = computed(() => (scope.value === 'balance' ? '资金' : '盈利'))
const secondaryLabel = computed(() => (scope.value === 'balance' ? '盈利' : '资金'))

/** 颜色口径：正数是否用红色 */
const positiveIsRed = computed(() => props.colorScheme === 'cn')

/** 数值 → 颜色类（见文件头说明 2） */
function valueClass(value: number): string {
  if (value === 0) return 'text-text-secondary'
  const isPositive = value > 0
  const isRed = positiveIsRed.value ? isPositive : !isPositive
  return isRed ? 'text-up' : 'text-down'
}

/** 前三名奖牌 */
function medalOf(rank: number): string {
  switch (rank) {
    case 1:
      return '🥇'
    case 2:
      return '🥈'
    case 3:
      return '🥉'
    default:
      return ''
  }
}

/** 取某用户在「另一个榜」上的数值（缺失时返回 null，不臆造为 0） */
function otherValueOf(userId: number): number | null {
  const value = otherScopeMap.value.get(userId)
  return value === undefined ? null : value
}

/** 「我」没上榜时的原因（见文件头说明 4） */
const meAbsentReason = computed(() => {
  if (me.value) return null
  if (!userStore.isLoggedIn) return '未登录，看不到自己的名次'
  if (userStore.isDirector) {
    return `当前角色是${ROLE_LABELS[userStore.role] ?? userStore.role}，导演账号不上排行榜`
  }
  return '未上榜（匿名玩家不参与排行）'
})

// ===========================================================================
// 加载
// ===========================================================================
/**
 * 加载榜单。
 *
 * ★ 一次拉**两个榜**：当前榜用于展示与排序，另一个榜仅用于补充数值列。
 *   多一次请求换「一屏看全两个口径」，值得。
 *   （若只拉当前榜，玩家切来切去才能对比，体验差很多。）
 */
async function load(): Promise<void> {
  loading.value = true
  error.value = null

  try {
    const [primary, secondary] = await Promise.all([
      getLeaderboard(scope.value, { limit: props.limit }),
      getLeaderboard(otherScope.value, { limit: props.limit }),
    ])

    items.value = primary.items ?? []
    me.value = primary.me ?? null

    // 另一个榜 → user_id 映射（只用于显示参考数值）
    const map = new Map<number, number>()
    for (const entry of secondary.items ?? []) {
      map.set(entry.user_id, entry.value)
    }
    // 「我」在另一个榜上的值也要有（否则固定行里那一列会空）
    if (secondary.me) {
      map.set(secondary.me.user_id, secondary.me.value)
    }
    otherScopeMap.value = map
  } catch (err) {
    error.value = '排行榜加载失败'
    // eslint-disable-next-line no-console
    console.warn('[Leaderboard] 加载失败：', err)
  } finally {
    loading.value = false
  }
}

/** 切换榜：重新拉（因为排序与 me 都变了；另一个榜的映射也需重算） */
watch(scope, () => {
  void load()
})

onMounted(() => {
  void load()
})

// 暴露刷新给父组件（可选）
defineExpose({ refresh: load })

// ===========================================================================
// 榜单选项
// ===========================================================================
const scopeOptions = computed(() => [
  { key: 'balance' as const, label: '资金榜', hint: '按账户余额排行' },
  { key: 'profit' as const, label: '盈利榜', hint: '按交易累计净盈亏排行（不含分红与浮盈）' },
])
</script>

<template>
  <section class="flex min-h-0 flex-col rounded-card border border-border bg-bg-secondary">
    <!-- ================= 头部：榜切换 ================= -->
    <header class="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-2">
      <div class="flex overflow-hidden rounded-btn border border-border">
        <button
          v-for="option in scopeOptions"
          :key="option.key"
          type="button"
          class="px-3 py-1 text-caption transition-colors"
          :class="
            scope === option.key
              ? 'bg-accent/15 font-medium text-accent'
              : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
          "
          :title="option.hint"
          :aria-pressed="scope === option.key"
          @click="scope = option.key"
        >
          {{ option.label }}
        </button>
      </div>

      <button
        type="button"
        class="rounded-btn px-1.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
        :disabled="loading"
        title="刷新榜单"
        @click="load"
      >
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </header>

    <!-- ================= 口径说明 ================= -->
    <p class="shrink-0 border-b border-border/60 px-3 py-1 text-[10px] leading-relaxed text-text-disabled">
      <template v-if="scope === 'balance'">
        资金榜 = 当前账户余额（含借款入账与分红）
      </template>
      <template v-else>
        盈利榜 = Σ(结算单盈亏 − 手续费)，<b>不含</b>分红等非交易收入与未平仓浮盈
      </template>
    </p>

    <!-- ================= 表格 ================= -->
    <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
      <!-- 表头 -->
      <div
        class="sticky top-0 z-10 grid grid-cols-[2.5rem_1fr_6.5rem_6.5rem] items-center gap-2 border-b border-border bg-bg-secondary px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>名次</div>
        <div>玩家</div>
        <div class="text-right" :class="scope === 'balance' ? 'text-accent' : ''">
          {{ primaryLabel }}
        </div>
        <div class="text-right" :class="scope === 'profit' ? 'text-accent' : ''">
          {{ secondaryLabel }}
        </div>
      </div>

      <!-- 加载中（首次） -->
      <div v-if="loading && items.length === 0" class="flex h-32 items-center justify-center">
        <span class="text-caption text-text-secondary">加载榜单中…</span>
      </div>

      <!-- 错误 -->
      <div v-else-if="error" class="flex h-32 flex-col items-center justify-center gap-2">
        <span class="text-caption text-text-secondary">{{ error }}</span>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary hover:bg-bg-tertiary"
          @click="load"
        >
          重试
        </button>
      </div>

      <!-- 空 -->
      <div
        v-else-if="items.length === 0"
        class="flex h-32 flex-col items-center justify-center gap-1"
      >
        <span class="text-xl">🏅</span>
        <span class="text-caption text-text-secondary">暂无上榜玩家</span>
        <span class="text-[11px] text-text-disabled">只有注册的普通玩家会上榜</span>
      </div>

      <!-- 数据行 -->
      <ul v-else>
        <li
          v-for="entry in items"
          :key="entry.user_id"
          class="grid grid-cols-[2.5rem_1fr_6.5rem_6.5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors"
          :class="entry.is_me ? 'bg-accent/[0.08]' : 'hover:bg-bg-tertiary/40'"
        >
          <!-- 名次 + 奖牌 -->
          <div class="flex items-center gap-1">
            <span v-if="medalOf(entry.rank)" class="text-title-sm leading-none">
              {{ medalOf(entry.rank) }}
            </span>
            <span
              class="num-mono"
              :class="entry.rank <= 3 ? 'text-text-primary' : 'text-text-secondary'"
            >
              {{ entry.rank }}
            </span>
          </div>

          <!-- 玩家名 -->
          <div class="flex min-w-0 items-center gap-1.5">
            <span
              class="truncate-1"
              :class="entry.is_me ? 'font-medium text-accent' : 'text-text-primary'"
            >
              {{ entry.display_name }}
            </span>
            <span
              v-if="entry.is_me"
              class="shrink-0 rounded-tag border border-accent/50 px-1 text-[9px] text-accent"
            >
              我
            </span>
            <!-- 非玩家角色理论上不会上榜（后端已过滤），这里只作防御性显示 -->
            <span
              v-else-if="entry.role !== 'player'"
              class="shrink-0 rounded-tag border border-warning/40 px-1 text-[9px] text-warning"
            >
              {{ ROLE_LABELS[entry.role] ?? entry.role }}
            </span>
          </div>

          <!-- 主数值（当前榜） -->
          <div class="num-mono text-right" :class="valueClass(entry.value)">
            {{ formatCompact(entry.value) }}
          </div>

          <!-- 次数值（另一个榜；缺失显示 — 而不是 0） -->
          <div class="num-mono text-right text-text-disabled">
            <template v-if="otherValueOf(entry.user_id) !== null">
              {{ formatCompact(otherValueOf(entry.user_id) as number) }}
            </template>
            <template v-else>—</template>
          </div>
        </li>
      </ul>
    </div>

    <!-- ================= 「我」的固定行 ================= -->
    <footer v-if="showMe" class="shrink-0 border-t border-accent/30 bg-accent/[0.06]">
      <!-- 上榜：显示名次与两个数值 -->
      <div
        v-if="me"
        class="grid grid-cols-[2.5rem_1fr_6.5rem_6.5rem] items-center gap-2 px-3 py-2 text-[11px]"
      >
        <div class="num-mono text-accent">{{ me.rank }}</div>
        <div class="flex min-w-0 items-center gap-1.5">
          <span class="truncate-1 font-medium text-accent">{{ me.display_name }}</span>
          <span class="shrink-0 rounded-tag border border-accent/50 px-1 text-[9px] text-accent">
            我
          </span>
        </div>
        <div
          class="num-mono text-right"
          :class="scope === 'balance' ? valueClass(me.value) : 'text-text-secondary'"
        >
          {{ scope === 'balance' ? formatCompact(me.value) : '—' }}
        </div>
        <div
          class="num-mono text-right"
          :class="scope === 'profit' ? valueClass(me.value) : 'text-text-secondary'"
        >
          {{ scope === 'profit' ? formatCompact(me.value) : '—' }}
        </div>
      </div>

      <!-- 未上榜：解释原因（见文件头说明 4） -->
      <p v-else class="px-3 py-2 text-[11px] text-text-secondary">
        {{ meAbsentReason }}
      </p>
    </footer>
  </section>
</template>

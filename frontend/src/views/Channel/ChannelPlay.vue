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

  5) ★★ **本页是「频道钱包」的声明者（频道资金独立）**
     Mode A 与频道是两套并行的钱包。本页在挂载时调
     `positionStore.setScope(channelId)`、卸载时 `setScope(null)`，
     于是本页内的**所有**取数与展示自动切到频道口径：
       · 下单 / 平仓 / 全平 / 持仓列表 / 交易规则 全部带 channel_id
       · 顶部余额、`positionStore.balance`、下单面板的“可用余额”都是频道钱包
     ⚠️ 漏掉这一步的后果（改造前就是这个状态）：
        在频道页下单 → 订单不带 channel_id → 后端按 Mode A 处理 →
        仓位落在**大厅**、钱从**大厅钱包**扣，而页面显示的是频道行情。
        玩家会在两个页面看到两套对不上的账，而且不会报任何错。

  6) ★ **本页隐藏贷款入口（D1：频道内不支持贷款）**
     后端在服务层直接拒（`LOAN_NOT_AVAILABLE_IN_CHANNEL`），
     前端也不该把按钮摆出来 —— 点下去才被告知“不支持”是最差的体验。
     手机端的贷款 Tab 在本页不渲染；侧边栏的贷款面板也隐藏
     （侧边栏读 `positionStore.isChannelWallet`，所以那一边不需要本页传参）。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import AppDrawer from '@/components/common/AppDrawer.vue'
import MobileBottomNav, { type MobilePane } from '@/components/common/MobileBottomNav.vue'
// ★ 事件倒计时（2026-10-16）：**仅 Mode B 显示**，Mode C 由组件自己隐藏。
//   为什么 Mode B 能显示、Mode C 不能：
//     · Mode B：价格按目标路径推进 → 事件节奏存在而且对玩家重要；
//     · Mode C：事件全由导演手动触发，没有“下一次”可言。
//   ⚠️ 当前后端只在 **Mode A（大厅）** 维护事件节拍：频道的自动事件尚未实现
//      （频道事件全部是导演手动触发的，见 services/channel_engine.trigger_event）。
//      因此 Mode B 传进来的 schedule 目前仍是**空/null** → 组件不渲染。
//      这是有意为之的“安全默认”：宁可不显示，也不拿大厅的时刻
//      冒充频道的事件节奏（那会是**错误信息**，比没有信息更糟）。
import EventCountdown from '@/components/EventCountdown/EventCountdown.vue'
import KLineChart from '@/components/KLine/KLineChart.vue'
import MarketList from '@/components/Market/MarketList.vue'
// ★ 手机端专用组件（P1-2）：与交易大厅用**同一套**，两页交互保持一致。
//   ⚠️ PC 的 OrderPanel / PositionList **仍然保留**（桌面分支继续用它们）。
import MobileOrderPanel from '@/components/Mobile/MobileOrderPanel.vue'
import MobilePositionList from '@/components/Mobile/MobilePositionList.vue'
import OrderPanel from '@/components/OrderPanel/OrderPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
// ★ 不再导入 LoanForm（D1：频道内不支持贷款，本页不渲染贷款抽屉）
import { getChannelLeaderboard } from '@/api/leaderboard'
import {
  CHANNEL_MODE_LABELS,
  CHANNEL_STATUS_LABELS,
  formatBalance,
  formatCompact,
  formatMoney,
} from '@/utils/format'
import { useMobileLayout } from '@/composables/useMobileLayout'
// ⚠️ 不再导入 useGameStore：行情列表已抽到 MarketList.vue，
//    本页不再直接读行情 store（K 线图/下单面板各自内部读）。
import { useChannelStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
// 事件时刻：与大厅共用同一份 store（频道页下它会因“切换市场源”而 reset，见 setHistoryEnabled）
import { useMarketStore } from '@/stores'
import type { LeaderboardEntry } from '@/types/model'
import type { OrderResult } from '@/types/model'

const route = useRoute()
const router = useRouter()

const channelStore = useChannelStore()
const positionStore = usePositionStore()
const symbolStore = useSymbolStore()
const userStore = useUserStore()
const marketStore = useMarketStore()

/** 频道 ID（路由参数） */
const channelId = computed(() => Number(route.params.id))

/**
 * ★★ 在 `<script setup>` 的**同步阶段**声明白钱包域（频道资金独立）。
 *
 * 为什么必须在这里（而不是 onMounted）：
 *   子组件（PositionList / OrderPanel）在 setup 阶段就会读到 store 的域，
 *   而 Vue 的子组件 onMounted 先于父组件 onMounted ——
 *   若等到父组件 onMounted 再设，子组件会先看到**大厅**的持仓与余额。
 *
 * ⚠️ 传 NaN 的守卫：`route.params.id` 在意外路径下可能非数字，
 *    `setScope(NaN)` 会让后续请求带上 `channel_id=NaN`（后端 422）。
 *    宁可保持 Mode A（一个看得见的错）也不要发一个半个字节都不对的请求。
 */
if (Number.isFinite(channelId.value)) {
  positionStore.setScope(channelId.value)
}

/** 当前选中品种（K 线与下单面板共用） */
const selectedSymbol = ref('MAT')

/** 是否正在初始化（首次拉详情） */
const initializing = ref(true)

/** 详情加载失败（不存在 / 无权限） */
const loadFailed = ref(false)

// ===========================================================================
// 手机端布局（< 1024px）
// ===========================================================================
/**
 * 断点与 tailwind.config.js 的 `mobile`、useMobileLayout.ts 共用同一个值。
 *
 * ★ `isDesktop` 用 v-if 而不是 CSS 隐藏：
 *   K 线图与下单面板内部都有状态（图表实例、表单内容），
 *   两套都挂载会产生两份实例与两份表单。理由与 Home.vue 一致。
 */
const { isMobile, isDesktop } = useMobileLayout((nowMobile) => {
  if (!nowMobile) mobilePane.value = null
})

/**
 * 手机端当前打开的抽屉（null = 正在看图）。
 *
 * ⚠️ 排行榜**不在**这个联合类型里：它是**额外**的弹层（不由底部导航驱动），
 *    且它可以与其它抽屉共存（看图时用），因此单独一个布尔。
 */
const mobilePane = ref<MobilePane | null>(null)

/**
 * 手机端「频道排行」抽屉的开关。
 *
 * ★ 为什么排行榜在手机上改成抽屉（本轮 P1-2 需求）：
 *   原先底部常驻一个 104px 高的列表，在 375×667 的屏幕上它占掉了约 16% 的高度 ——
 *   而手机端主体是 K 线图（看盘是高频、看榜是低频）。
 *   改成抽屉后：需要时点一下就有，不要时把屏幕还给 K 线。
 *   ⚠️ 桌面端**保持底部常驻**不变（宽度充足，常驻反而方便对照行情）。
 */
const mobileBoardOpen = ref(false)

/** 底部导航点击（与 Home.vue 同一逻辑，保持两页交互一致） */
function onMobileNav(pane: MobilePane): void {
  if (pane === 'chart') {
    mobilePane.value = null
    return
  }
  mobilePane.value = mobilePane.value === pane ? null : pane
}

/** 手机端选中品种后关掉行情抽屉 */
function onMobileSelect(code: string): void {
  selectSymbol(code)
  mobilePane.value = null
}

/**
 * 手机端是否**因为断线而不可下单**。
 *
 * ★★ 手机端把「行情中断遮罩」换成**提示条**（本轮 P1-2 需求），
 *    但“不要在过期价格上做决策”这条安全语义必须保住 ——
 *    因此同时**禁用下单入口**（底部导航的「下单」变灰，并给出原因）。
 *    两者加起来 = 桌面遮罩的保护力度，但对小屏友好得多
 *    （遮罩会盖住整屏，玩家连排行榜都看不了）。
 */
const haltedByInterruption = computed(() => channelStore.showInterruptionMask)

/** 手机端下单被拦截的原因（先看断线，再看角色/状态） */
const mobileOrderBlockedReason = computed<string | null>(() => {
  if (haltedByInterruption.value) {
    return `${channelStore.interruptionText}\n\n连不上行情时不应基于过期价格下单。`
  }
  return tradeBlockedReason.value
})

/** 手机端是否允许下单（同时驱动底部导航的置灰与抽屉内容） */
const mobileCanTrade = computed(
  () => canTradeNow.value && !haltedByInterruption.value,
)

// ===========================================================================
// 派生
// ===========================================================================
/** 频道信息 */
const channel = computed(() => channelStore.current)

/**
 * 我在本频道的**钱包余额**（频道资金独立）。
 *
 * ★★ 为什么不能再用 `userStore.balance`：
 *   那是**大厅**（`users.balance`）的钱。频道页要显示的是
 *   `channel_accounts.balance` —— 两者完全隔离（D3）。
 *   用错不会报错，只会显示一个与眼前这个频道无关的数字。
 *
 * ⚠️ `hasBalance` 区分“还没拉到”与“真的是 0”：
 *   前者显示「—」（别让玩家以为钱没了），后者显示 0。
 *   初值由 channelStore.fetchMyAccount() 在进入页面时填入。
 */
const hasChannelBalance = computed(() => userStore.hasBalance(channelId.value))
const channelBalance = computed(() => userStore.getBalance(channelId.value))

/** 频道初始资金（展示“本场起点”，从 my_account / 频道详情里拿） */
const initialFund = computed(() => channel.value?.initial_fund ?? null)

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

/**
 * 状态**圆点**的底色（手机端信息条用）。
 *
 * ★★ 为什么用圆点而不是只写文字：
 *   手机上「频道到底在不在跑」是**最需要一眼确认**的事（不在跑就不能下单）。
 *   一个带颜色的点比两三个汉字更快被扫到，而且占宽不到 12px。
 * ★ 颜色复用 `statusBadge` 的**同一套令牌**（同一 switch 顺序）——
 *   否则会出现“点一个颜色、字另一个颜色”这种自相矛盾的提示。
 */
const statusDotClass = computed(() => {
  switch (channel.value?.status) {
    case 'running':
      return 'bg-up'
    case 'paused':
      return 'bg-warning'
    case 'ended':
      return 'bg-text-disabled'
    default:
      return 'bg-accent'
  }
})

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

/**
 * 当前是否可以下单（给底部导航的「下单」项用）。
 *
 * ★ 为什么单独一个变量而不用 `!tradeBlockedReason`：
 *   `tradeBlockedReason` 是 `string | null`，在模板里写 `!tradeBlockedReason`
 *   虽然能用，但语义是「无原因」，而这里表达的是「允许」。
 *   两者在「未来加了新的阻断条件但忘了写原因」时会分叉，因此显式声明更安全。
 */
const canTradeNow = computed(() => channelStore.canTrade && !channelStore.isSpectator)

/**
 * 频道排行榜（**按频道钱包余额**，走后端新接口）。
 *
 * ★★ 为什么改用 `/api/channel/{id}/leaderboard` 而不再从 `players` 派生：
 *   两者口径不同（后端有意如此）：
 *     · `players`（`/channel/{id}/players`）→ 按**权益**排，含浮盈（导演看“谁快爆了”）
 *     · `leaderboard`                      → 按**频道钱包余额**排（玩家看“谁钱多”）
 *   本页底部是**玩家看的排行榜**，应该是后者（与全局榜同一语义、同一展示）。
 *   而且它就多一个请求，不依赖导演权限（players 接口是导演/成员向的）。
 *
 * ⚠️ 拿到之前先显示空（而不是拿 players 先顶一下）：
 *   两套排序口径不同，先渲染一份再替换会让名次**跳一下** ——
 *   而“榜上的名次突然变了”比“还没加载好”更容易被当成 bug。
 */
const channelBoard = ref<LeaderboardEntry[]>([])
const boardLoading = ref(false)

async function fetchChannelBoard(): Promise<void> {
  boardLoading.value = true
  try {
    const data = await getChannelLeaderboard(channelId.value, { limit: 10 })
    // ★ 防串页：快速切频道时旧响应可能晚到
    if (data.scope !== 'balance') return
    channelBoard.value = data.items ?? []
  } catch (error) {
    // 排行榜失败不影响主界面（行情照常）
    // eslint-disable-next-line no-console
    console.warn('[channel] 频道排行加载失败：', error)
  } finally {
    boardLoading.value = false
  }
}

// ★ 不再需要 myId：频道榜的“我”由后端在每个条目里直接标好（`entry.is_me`），
//   前端不必自己拿 user_id 去比对。

// ===========================================================================
// 生命周期
// ===========================================================================
/** 初始化：拉详情 → 连接 WS → 拉玩家/新闻/持仓 */
async function init(): Promise<void> {
  initializing.value = true
  loadFailed.value = false

  // ★★ 声明白钱包域（频道资金独立）—— 必须在任何取数之前：
  //   它会把本页的余额/持仓/规则/下单全部切到频道口径。
  //   ⚠️ 正常路径下已在 setup 阶段设好（见上方），这里主要覆盖**路由参数变化**
  //      （在频道间直接切换）——setScope 是幂等的，同值时不做任何事。
  positionStore.setScope(channelId.value)

  const detail = await channelStore.fetchDetail(channelId.value)
  if (!detail) {
    loadFailed.value = true
    initializing.value = false
    return
  }

  // ★ 连接频道行情（内部会让出全局行情源，见文件头说明 1）
  channelStore.connect(channelId.value)

  // 并行拉取：玩家列表、新闻、持仓（**已按频道域**）、品种表、频道排行
  await Promise.all([
    channelStore.fetchPlayers(channelId.value),
    channelStore.fetchNews(channelId.value),
    positionStore.fetchPositions(),
    symbolStore.ensureLoaded(),
    fetchChannelBoard(),
  ])

  initializing.value = false
}

onMounted(() => {
  void init()
})

onBeforeUnmount(() => {
  // ★★ 必须交还行情源 —— 否则回到交易大厅后全局行情一片空白（见文件头说明 1）
  channelStore.disconnect()
  // ★★ 同时把钱包域交还大厅（频道资金独立）：
  //   否则下一个页面（如交易大厅）会拿着“频道 5 的口径”去拉数据 ——
  //   它会把频道余额当成大厅余额显示，或者对着一堆不存在的频道仓位操作。
  //   ⚠️ 用 setScope(null) 而不是让它自己清空：换页后必然会重新拉取大厅数据。
  positionStore.setScope(null)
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
  // 下单会改**频道**余额与持仓 → 刷新频道排行与钱包汇总
  void channelStore.fetchPlayers()
  void channelStore.fetchMyAccount(channelId.value)
  void fetchChannelBoard()
}

/**
 * 手机端下单完成：比 onOrdered 多做一件事 —— **关掉下单抽屉**。
 *
 * 与 Home.vue 的 onMobileOrdered 同一考虑：
 * 下单后玩家要看持仓/看图，抽屉盖着什么都看不见。
 */
function onMobileOrdered(result: OrderResult): void {
  onOrdered(result)
  mobilePane.value = null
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
      <!-- ---------- 手机端信息条（本轮 P1-2） ---------- -->
      <!--
        ★ 与桌面信息条分开：手机上横向只有 375px，
          桌面那 6 个徽标（模式/状态/角色/在线/余额/两个按钮）会折成三四行，
          把 K 线挤到只剩半屏。手机只保留「状态圆点 + 频道名 + 余额 + 排行入口」。
        ★ 离开频道与刷新移到「菜单/抽屉」里？→ 不，它们留在抽屉里太深了：
          「离开频道」是逃生口（需要时找不到会很恼火），因此它在手机上也常驻
          ——但只用一个图标，不占文字宽度。
      -->
      <header
        v-if="isMobile"
        class="flex shrink-0 items-center justify-between gap-2 border-b border-border bg-bg-secondary px-3 py-2"
        data-testid="channel-mobile-header"
      >
        <div class="flex min-w-0 items-center gap-2">
          <!-- 状态圆点：颜色令牌与桌面徽标同一套（见 statusDotClass 的说明） -->
          <span
            class="h-2.5 w-2.5 shrink-0 rounded-full"
            :class="statusDotClass"
            :title="statusBadge.text"
            data-testid="channel-status-dot"
          />
          <span class="truncate-1 text-title-sm text-text-primary">
            {{ channel?.name ?? '频道' }}
          </span>
          <span class="shrink-0 rounded-tag border px-1.5 py-0.5 text-[10px]" :class="statusBadge.cls">
            {{ statusBadge.text }}
          </span>
        </div>

        <div class="flex shrink-0 items-center gap-2">
          <span class="text-[10px] text-text-secondary">余额</span>
          <span
            class="num-mono text-num-sm"
            :class="hasChannelBalance && channelBalance < 0 ? 'text-danger' : 'text-text-primary'"
            :title="initialFund !== null ? `本场初始资金 ${formatMoney(initialFund)}` : undefined"
            data-testid="channel-mobile-balance"
          >
            {{ hasChannelBalance ? formatBalance(channelBalance) : '—' }}
          </span>

          <!-- 排行榜入口（改为抽屉，见 mobileBoardOpen 的说明） -->
          <button
            type="button"
            class="flex h-touch w-touch shrink-0 items-center justify-center rounded-btn border border-border text-title-sm transition-colors active:bg-bg-tertiary"
            title="频道排行"
            data-testid="channel-board-button"
            @click="mobileBoardOpen = true"
          >
            🏆
          </button>

          <!-- 离开频道：逃生口，必须常驻可见（见上方说明） -->
          <button
            type="button"
            class="flex h-touch w-touch shrink-0 items-center justify-center rounded-btn border border-danger/50 text-title-sm text-danger transition-colors active:bg-danger/10"
            title="离开频道"
            data-testid="channel-leave-button"
            @click="handleLeave"
          >
            🚪
          </button>
        </div>
      </header>

      <!-- ---------- 手机端：断线提示条（本轮 P1-2） ---------- -->
      <!--
        ★★ 为什么手机端不用全屏遮罩：
          遮罩会盖住整屏（375×667 下尤其粗暴）—— 玩家连排行榜、频道信息都看不到，
          而且它盖住了底部导航，连“离开频道”都要靠遮罩上那个按钮。
          换成顶部提示条后：信息仍然可见，但**下单入口被禁用** ——
          “不要在过期价格上做决策”这条安全语义完整保留（见 mobileCanTrade）。
        ⚠️ 桌面端**仍用原遮罩**（宽屏下它不会把关键信息挤没，且更醒目）。
      -->
      <div
        v-if="isMobile && haltedByInterruption"
        class="flex shrink-0 items-center justify-between gap-2 border-b border-danger/30 bg-danger/10 px-3 py-1.5 text-[11px] text-danger"
        role="alert"
        data-testid="channel-interruption-banner"
      >
        <span class="min-w-0 flex-1 truncate-1">📵 {{ channelStore.interruptionText }}</span>
        <span class="shrink-0 text-danger/80">已暂停下单</span>
        <button
          type="button"
          class="shrink-0 rounded-btn border border-danger/40 px-2 py-0.5"
          @click="reconnect"
        >
          重连
        </button>
      </div>

      <!--
        ★★ 这里用 `v-if="!isMobile"` 而**不是** `v-else`（这是一个真实陷阱）：
          中间隔着一条「手机端断线提示条」（它自己也是一个 v-if）。
          Vue 的 `v-else` 必须**紧跟**在 v-if/v-else-if 之后 ——
          写 v-else 会把它挂到**提示条**上，语义变成
          “不是（手机且断线）” → 手机端未断线时也会渲染出桌面信息条
          （而手机信息条同时也在渲染 → 一个屏幕两个头部）。
          显式写 `!isMobile` 就没有任何依赖相邻性的隐患。
      -->
      <header
        v-if="!isMobile"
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
          <!--
            ★★ 频道内余额 = **频道钱包**（channel_accounts.balance），
               不是大厅的 users.balance —— 两套钱包完全隔离（D3）。
               ⚠️ 未加载到之前显示「—」而不是 0：0 会被误读为“我的钱没了”。
          -->
          <span class="text-[11px] text-text-secondary">频道余额</span>
          <span
            class="num-mono text-num-sm"
            :class="hasChannelBalance && channelBalance < 0 ? 'text-danger' : 'text-text-primary'"
            :title="
              initialFund !== null ? `本场初始资金 ${formatMoney(initialFund)}` : undefined
            "
          >
            {{ hasChannelBalance ? formatBalance(channelBalance) : '—' }}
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

      <!-- ================= 事件倒计时（仅 Mode B） ================= -->
      <!--
        ★ 放在两个 header 之后、事件横幅之前：桌面与手机都在同一位置（共用一行，不重复维护）。
        ★ :channel-mode 直接传 `channel?.mode`：
            · undefined（频道信息还没拉到）→ 组件视为 'A'，会渲染；
              但那时 schedule 也是 null（频道页已 reset），所以仍然不渲染。
            · 'C' → 组件内部直接隐藏。
        ★ schedule 传的是 **market store** 的那份（大厅的）；频道页进入时
          它已被 setHistoryEnabled(false) → reset() → clearSchedule() 清空，
          所以 Mode B 目前也是「隐藏」状态。详见文件头 import 处的说明。
      -->
      <EventCountdown :schedule="marketStore.schedule" :channel-mode="channel?.mode ?? 'A'" />

      <!-- ================= 事件横幅 ================= -->
      <div
        v-if="channelStore.activeEvent"
        class="shrink-0 border-b border-accent/30 bg-accent/10 px-3 py-1 text-[11px]"
      >
        <span class="font-medium text-accent">📣 {{ channelStore.activeEvent.description }}</span>
      </div>

      <!-- ================= 主体（桌面三栏 / 手机单栏） ================= -->
      <!--
        ★ 手机端不用「三栏压缩」而是换成单栏 + 底部抽屉：
          375px 宽下三栏每栏只有 125px，K 线图会变成一条竖线。
          详情见 views/Home.vue 里的同一处说明（两页保持一致的交互）。
      -->
      <div v-if="isDesktop" class="flex min-h-0 flex-1">
        <!-- ---------- 左：行情列表 ---------- -->
        <!--
          行情列表复用 MarketList（手机端抽屉里是同一个组件）——
          避免两份必须同步维护的行情列表。
          is-channel：显示「频道 K 线没有进场前历史」的提示（本页必须告知）。
        -->
        <aside class="flex w-market-list shrink-0 flex-col border-r border-border">
          <MarketList :selected="selectedSymbol" is-channel @select="selectSymbol" />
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
            <!-- ★ 传频道域：持仓列表只展示本频道的仓，余额也读频道钱包 -->
            <PositionList :channel-id="channelId" />
          </div>
        </section>

        <!-- ---------- 右：下单面板 ---------- -->
        <!--
          不能交易时用一层提示盖住面板，而不是让玩家填完单才被拒。
          注意：用相对定位容器包住，遮罩只覆盖面板区域，不影响其它布局。
        -->
        <div class="relative flex w-order-panel shrink-0">
          <!--
            ★★ `:channel-id` 必传（频道资金独立）：
               它在 placeOrder 的请求体里带上 channel_id，
               后端据此把保证金从**频道钱包**扣、把持仓建在**该频道**下。
               ⚠️ 漏传的后果（改造前就是这个状态）：订单不带 channel_id →
                  后端按 Mode A 处理 → 仓位落在大厅、钱从大厅扣，
                  而本页面显示的是频道行情。两套账对不上且**不报任何错**。
          -->
          <OrderPanel
            :default-symbol="selectedSymbol"
            :channel-id="channelId"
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

      <!-- ================= 手机端主体（< 1024px） ================= -->
      <!--
        ★ 顺序：K 线 → （下方共用）频道排行 → 底部导航。
          频道排行在手机上也保留：它是「谁在赢」的唯一常驻入口，
          且只占 104px（可滚动），性价比比藏进抽屉高。
      -->
      <div v-if="isMobile" class="flex min-h-0 flex-1 flex-col">
        <div class="min-h-0 flex-1" data-testid="channel-mobile-kline">
          <KLineChart :key="selectedSymbol" :symbol="selectedSymbol" />
        </div>

        <!-- 常驻精简摘要（手机上横向空间紧张，只放最关键的两个数） -->
        <div
          class="flex shrink-0 items-center justify-between gap-2 border-t border-border bg-bg-secondary px-3 py-1.5"
          data-testid="channel-mobile-summary"
        >
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">余额</span>
            <span
              class="num-mono truncate-1 text-num-sm"
              :class="hasChannelBalance && channelBalance < 0 ? 'text-danger' : 'text-text-primary'"
            >
              {{ hasChannelBalance ? formatBalance(channelBalance) : '—' }}
            </span>
          </div>
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">持仓</span>
            <span class="num-mono truncate-1 text-num-sm text-text-primary">
              {{ positionStore.positionCount }}
            </span>
          </div>
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">在线</span>
            <span class="num-mono truncate-1 text-num-sm text-up">
              {{ channelStore.onlineCount }}
            </span>
          </div>
        </div>
      </div>

      <!-- ================= 底部：频道排行榜 ================= -->
      <!--
        ★ 数据源：`/api/channel/{id}/leaderboard`（按**频道钱包余额**）。
          与侧边栏的“资金排行”（读大厅余额）是两个完全不同的口径 ——
          同一个人在两个榜上的名次本来就可以不一样（两套钱包隔离）。
        ★ 上榜资格沿用全局规则：**导演与匿名玩家不上榜** ——
          因此这里要能解释“我明明在名单里却看不到自己”（见下方空态文案）。
      -->
      <footer
        v-if="isDesktop"
        class="shrink-0 border-t border-border bg-bg-secondary"
        data-testid="channel-board-footer"
      >
        <div class="flex h-7 items-center justify-between px-3">
          <h3 class="text-title-sm text-text-primary">
            频道排行
            <span class="ml-1 text-[10px] font-normal text-text-disabled">按频道余额</span>
          </h3>
          <router-link
            :to="{ name: 'channel-leaderboard', params: { id: String(channelId) } }"
            class="text-[11px] text-accent hover:underline"
          >
            查看完整排行 →
          </router-link>
        </div>

        <ul class="scrollbar-thin max-h-[104px] overflow-y-auto border-t border-border/60">
          <li
            v-if="channelBoard.length === 0"
            class="px-3 py-2 text-[11px] text-text-disabled"
          >
            {{ boardLoading ? '正在加载排行…' : '暂无排行数据（导演与匿名玩家不上榜）' }}
          </li>
          <li
            v-for="entry in channelBoard"
            :key="entry.user_id"
            class="grid grid-cols-[2rem_1fr_8rem] items-center gap-2 border-b border-border/40 px-3 py-1 text-[11px]"
            :class="entry.is_me ? 'bg-accent/[0.08]' : ''"
          >
            <span class="num-mono text-text-secondary">{{ entry.rank }}</span>
            <span class="truncate-1" :class="entry.is_me ? 'text-accent' : 'text-text-primary'">
              {{ entry.display_name }}
            </span>
            <span class="num-mono text-right text-text-primary">
              {{ formatCompact(entry.value) }}
            </span>
          </li>
        </ul>
      </footer>
    </template>

    <!-- ================= 手机端抽屉 + 底部导航 ================= -->
    <!--
      ⚠️ 这几个**必须放在 `v-if="initializing"` 的分支链外面**（用独立的 v-if="isMobile"），
         否则在「加载中」或「加载失败」期间底部导航会消失 ——
         而加载失败时玩家最需要的就是能离开或重试。
    -->
    <template v-if="isMobile && !initializing && !loadFailed">
      <!-- 抽屉：行情 -->
      <AppDrawer
        :model-value="mobilePane === 'market'"
        title="频道行情"
        height="70vh"
        @update:model-value="(open) => { if (!open && mobilePane === 'market') mobilePane = null }"
      >
        <MarketList :selected="selectedSymbol" is-channel @select="onMobileSelect" />
      </AppDrawer>

      <!-- 抽屉：下单 -->
      <AppDrawer
        :model-value="mobilePane === 'order'"
        title="下单"
        height="auto"
        @update:model-value="(open) => { if (!open && mobilePane === 'order') mobilePane = null }"
      >
        <!--
          ★★ 手机端用 MobileOrderPanel（大控件 + 底部常驻主按钮），
             而不是 PC 的 OrderPanel（320px 窄栏、小字号）——
             与交易大厅的手机端保持一致（两页交互一致是本项目的硬要求）。
          ⚠️ `:channel-id` 必传（同桌面端，见那里的长说明）。
             漏传 → 订单落到大厅钱包，两套账对不上且**不报错**。
        -->
        <MobileOrderPanel
          v-if="mobileCanTrade"
          :default-symbol="selectedSymbol"
          :channel-id="channelId"
          @update:symbol="selectedSymbol = $event"
          @ordered="onMobileOrdered"
        />

        <!--
          不能交易时（观察者 / 频道未开始 / 断线）**不渲染表单**，只给原因。
          ★ 为什么不渲染表单：看着价格去填单、点下去才被拒，是最差的体验；
            而且填了一半的表单会让人以为“也许再试一次就行”。
        -->
        <div
          v-else
          class="flex flex-col items-center justify-center gap-2 px-6 py-10 text-center"
          data-testid="channel-order-blocked"
        >
          <span class="text-2xl">🚫</span>
          <p class="pre-line-message text-caption leading-relaxed text-text-secondary">
            {{ mobileOrderBlockedReason ?? '当前不可下单' }}
          </p>
        </div>
      </AppDrawer>

      <!-- 抽屉：持仓 -->
      <AppDrawer
        :model-value="mobilePane === 'positions'"
        title="持仓与账目"
        height="80vh"
        @update:model-value="(open) => { if (!open && mobilePane === 'positions') mobilePane = null }"
      >
        <!-- ★ 手机端用卡片流（与交易大厅一致），并传频道域 -->
        <MobilePositionList :channel-id="channelId" />
      </AppDrawer>

      <!--
        ============ 抽屉：频道排行（本轮 P1-2 新增） ============
        ★ 手机端把底部常驻榜改成抽屉：375×667 下那个 104px 的列表占掉约 16% 高度，
          而手机主体是 K 线（看盘高频、看榜低频）。
        ⚠️ 列表内容与桌面端**完全同一份数据与同一套渲染**（都用 channelBoard），
          只是容器不同 —— 不做第二份实现。
      -->
      <AppDrawer
        :model-value="mobileBoardOpen"
        title="频道排行"
        height="70vh"
        @update:model-value="(open) => { mobileBoardOpen = open }"
      >
        <div data-testid="channel-board-drawer">
          <p class="px-3 py-2 text-[11px] text-text-disabled">
            按**频道钱包余额**排序 · 导演与匿名玩家不上榜
          </p>
          <ul class="border-t border-border/60">
            <li
              v-if="channelBoard.length === 0"
              class="px-3 py-3 text-[12px] text-text-disabled"
            >
              {{ boardLoading ? '正在加载排行…' : '暂无排行数据（导演与匿名玩家不上榜）' }}
            </li>
            <li
              v-for="entry in channelBoard"
              :key="entry.user_id"
              class="flex items-center gap-3 border-b border-border/40 px-3 py-2.5 text-[13px]"
              :class="entry.is_me ? 'bg-accent/[0.08]' : ''"
            >
              <span class="num-mono w-7 shrink-0 text-text-secondary">{{ entry.rank }}</span>
              <span class="min-w-0 flex-1 truncate-1" :class="entry.is_me ? 'text-accent' : 'text-text-primary'">
                {{ entry.display_name }}
              </span>
              <span class="num-mono shrink-0 text-text-primary">{{ formatCompact(entry.value) }}</span>
            </li>
          </ul>
          <div class="p-3">
            <router-link
              :to="{ name: 'channel-leaderboard', params: { id: String(channelId) } }"
              class="flex min-h-touch items-center justify-center rounded-btn border border-accent/50 text-caption text-accent"
            >
              查看完整排行 →
            </router-link>
          </div>
        </div>
      </AppDrawer>

      <!--
        ★★ 贷款抽屉**不渲染**（D1：频道内不支持贷款）。
        后端在服务层会直接拒（LOAN_NOT_AVAILABLE_IN_CHANNEL），
        但把按钮摆出来再报错是最差的体验 —— 所以前端也不给入口。
        ⚠️ 侧边栏的贷款面板同样会隐藏（它读 positionStore.isChannelWallet，
           而本页在挂载时已经 setScope(channelId)）。
      -->

      <!-- 底部导航（hide-loan：频道内没有贷款这个 Tab） -->
      <MobileBottomNav
        :open-pane="mobilePane"
        :order-disabled="!mobileCanTrade"
        :order-disabled-reason="mobileOrderBlockedReason ?? '当前不可下单'"
        hide-loan
        @select="onMobileNav"
      />
    </template>

    <!-- ================= 行情中断遮罩（**仅桌面**） ================= -->
    <!--
      需求明确要求「断线时显示行情中断遮罩」。
      覆盖整页（含行情/图表/下单）而不是只挡图表：
      连不上行情时，**任何**基于价格的决策都不该做 ——
      包括看着「上一个价格」去下单。

      ★★ 手机端改用**顶部提示条 + 禁用下单**（本轮 P1-2）：
        全屏遮罩在 375×667 上会盖住频道信息与排行榜，连“离开频道”都只能靠
        遮罩上那个按钮（而底部导航也被盖住）。提示条方案下：
          信息仍可见 + 下单入口被禁用（mobileCanTrade）——
          “不在过期价格上做决策”的保护力度**没有降低**。
    -->
    <div
      v-if="channelStore.showInterruptionMask && !initializing && !loadFailed && isDesktop"
      class="absolute inset-0 z-[1000] flex flex-col items-center justify-center gap-3 bg-bg-primary/85 backdrop-blur-sm"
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

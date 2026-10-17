<!--
  文件路径: frontend/src/views/Home.vue
  用途: Mode A 交易主界面的**骨架页** —— 已经接上真实行情，交易功能待后续模块补全。

  当前已具备（可用来验证前后端链路是否打通）
  ------------------------------------------------------------------
    · 通过 game store 连接 /ws/game，实时显示各品种价格
    · 涨跌染色 + 闪烁动画（红涨绿跌，UI 文档 2.1 / 8.1）
    · 连接状态徽标：已连接 / 重连中 / **行情中断**（需求指定文案）
    · 顶栏余额随 player_update 实时变化
    · **K 线图**（components/KLine/KLineChart.vue，lightweight-charts）
      支持分时 / 1分 / 5分 / 15分 / 1日切换，实时更新最后一根（不重绘整张图）
    · **下单面板**（components/OrderPanel/OrderPanel.vue）
      品种 / 方向 / 杠杆滑条 / 数量 / 市价限价 / 预估保证金与手续费 / 限价倒计时
    · 新闻滚动条（在 App.vue 里，全局共用）

  还是占位的部分（下一步做）
  ------------------------------------------------------------------
    · 持仓列表（components/Position/PositionList.vue）
    · 资金曲线（components/AssetChart/AssetCurve.vue）
    · 强平弹窗 / 上天台画面（components/Liquidation、components/Rooftop）

  布局依据 UI 文档 6.1：行情列表 240px / K 线 flex-grow / 下单面板 320px。
-->

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import AppDrawer from '@/components/common/AppDrawer.vue'
import MobileBottomNav, { type MobilePane } from '@/components/common/MobileBottomNav.vue'
// ★ 事件倒计时（2026-10-16）：整页共用一条窄条，桌面与手机都在同一位置渲染 ——
//   手机上行情列表在抽屉里，倒计时若放进列表就看不见了。
import EventCountdown from '@/components/EventCountdown/EventCountdown.vue'
import KLineChart from '@/components/KLine/KLineChart.vue'
import MarketList from '@/components/Market/MarketList.vue'
import OrderPanel from '@/components/OrderPanel/OrderPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
// ★ 手机端专用组件（本轮 P0：手机端特化）——
//   与上面两个 PC 组件**共存**：手机分支用 Mobile*，PC 分支用旧的。
import MobileOrderPanel from '@/components/Mobile/MobileOrderPanel.vue'
import MobilePositionList from '@/components/Mobile/MobilePositionList.vue'
// 贷款表单主体（与 LoanModal 共用同一份，不重复实现校验）
import LoanForm from '@/components/Loan/LoanForm.vue'
import { formatBalance, formatMoney, formatPercent } from '@/utils/format'
import { assessMarginRatio, riskTextClass } from '@/utils/risk'
import { useMobileLayout } from '@/composables/useMobileLayout'
import {
  useGameStore,
  useMarketStore,
  usePositionStore,
  useSymbolStore,
  useUserStore,
  useTourStore,
} from '@/stores'
import type { OrderResult } from '@/types/model'

const gameStore = useGameStore()
const userStore = useUserStore()
const positionStore = usePositionStore()
const tourStore = useTourStore()
// 事件倒计时：数据来自 market store（WS 转发 + REST 兕底，见该 store 的 schedule 说明）
const marketStore = useMarketStore()
// 品种表来自 /api/symbols（三级回退：接口 → 缓存 → 本地兜底），
// 不再直接 import 本地常量 —— 那是两份真源时代的写法。
const symbolStore = useSymbolStore()

/**
 * 当前选中的品种 —— K 线图展示它。
 *
 * 默认选数学（MAT）：校园场景里最受关注的科目，也保证首屏一定有图可看。
 */
const selectedSymbol = ref('MAT')

/**
 * 点击行情列表切换 K 线品种。
 *
 * ⚠️ `selectedName`（选中品种的展示名）已随行情列表一起抽到
 *    `components/Market/MarketList.vue` —— 本页不再需要它。
 */
function selectSymbol(code: string): void {
  selectedSymbol.value = code
}

/**
 * 下单成功后的回调。
 *
 * 持仓与规则已由 position store 自己刷新（placeOrder 内部做了），
 * 这里只做一件额外的事：把选中品种**同步**过来。
 *
 * 为什么需要：玩家可能在下单面板里把品种换成了「英语」并下单，
 * 但 K 线图还停在「数学」——面板的 @update:symbol 其实已经同步了，
 * 这里再兜一次是为了防御「面板通过其他途径改了品种」的将来场景，
 * 成本极低而效果是「图与单永远一致」。
 */
function onOrdered(result: OrderResult): void {
  if (result.symbol && result.symbol !== selectedSymbol.value) {
    selectedSymbol.value = result.symbol
  }
}

/**
 * 手机端下单完成：比 onOrdered 多做一件事 —— **关掉下单抽屉**。
 *
 * ★ 为什么要关：
 *   下单成功后玩家的下一个动作是「看持仓」或「看图」，而不是继续填单。
 *   抽屉盖着什么都看不见；不自动关的话玩家得自己发现需要手动关。
 */
function onMobileOrdered(result: OrderResult): void {
  onOrdered(result)
  mobilePane.value = null
}

// ===========================================================================
// 账户摘要（全部来自 position store 的权威值，不在前端重算）
// =========================================================================
/**
 * 手机端布局（< 1024px）。
 *
 * ★ 断点与 tailwind.config.js 的 `mobile`（max-width 1023px）严格对齐，
 *   与 useMobileLayout.ts 共用同一个值 —— 一处定义，三处消费。
 *
 * ★ `isDesktop` 用 v-if 而不是 CSS 隐藏：
 *   K 线图与下单面板内部都有状态（lightweight-charts 实例、表单内容）。
 *   若两套布局都挂载、只靠 CSS 隐掉一套，就会出现
 *   **两份图表实例**（内存 + 重复的价格更新）与**两份下单表单**（内容不同步）。
 *   v-if 保证任何时刻只有一套存在。
 *   代价：跨越断点时会重建组件（毫秒级，可接受）。
 */
const { isMobile, isDesktop } = useMobileLayout((nowMobile) => {
  // 切到桌面布局时把抽屉关掉 ——
  // 否则会留一个 width: 100%（含桌面宽度）的抽屉盖在上面，而底部导航已消失。
  if (!nowMobile) mobilePane.value = null
})

/**
 * 手机端当前打开的抽屉（null = 正在看图，见 MobileBottomNav 说明 2）。
 *
 * ★ 只用一个 ref 而不是四个布尔：
 *   四个布尔允许同时为 true（两个抽屉叠在一起），
 *   而“当前在哪个面板”本来就是一个互斥的状态。
 */
const mobilePane = ref<MobilePane | null>(null)

/** 底部导航点击 */
function onMobileNav(pane: MobilePane): void {
  if (pane === 'chart') {
    // 「图表」= 关闭抽屉，回到背景的 K 线图
    mobilePane.value = null
    return
  }
  // 再点一次已打开的面板 → 关闭（切来切去时很自然）
  mobilePane.value = mobilePane.value === pane ? null : pane
}

/** 手机端选中品种后关掉行情抽屉（否则看不到图已经切了） */
function onMobileSelect(code: string): void {
  selectSymbol(code)
  mobilePane.value = null
}

// ===========================================================================
// 手机端引导的抽屉联动（本轮新增）
// =========================================================================
/**
 * 新手引导请求打开某个抽屉时，页面把它打开。
 *
 * ★★ 为什么需要这个中转（而不是引导直接改 mobilePane）
 *   手机端引导有 3 步要讲抽屉里的内容（行情/下单/持仓）——
 *   而抽屉没打开时那些元素虽然已挂载（v-show），尺寸却是 0，
 *   会被引导的可见性判定当作「不可见」而**跳过整步**。
 *   于是引导必须在展示那一步前**先把抽屉打开**。
 *
 *   而“当前打开哪个抽屉”是**本页面**的状态；引导是全局组件（App.vue），
 *   拿不到页面的 ref。因此在 tour store 里放一个请求值（paneRequest），
 *   页面 watch 它并执行 —— 引导只管声明意图，页面只管实现。
 *
 * ★★★ 这里曾经有一个真 bug（P1 修复）：**回声环**
 *   原来页面处理完请求后调了 `tourStore.clearPaneRequest()`。于是：
 *     ① 引导写 paneRequest = 'market'
 *     ② 页面 watch 触发 → mobilePane = 'market' → 顺手把它清成 null
 *     ③ 清成 null **又触发一次 watch**（值变了）→ mobilePane = null
 *        → **抽屉被立刻关掉**
 *     ④ 引导随后测量 → 元素尺寸为 0 → 判定“不可见” → 跳过整步
 *   现象就是：抽屉闪一下就不见了，且那 3 步全被跳过。
 *
 *   修法：**paneRequest 是“期望状态”，不是一次性命令** ——
 *     · 页面只负责把 UI 调成期望的样子，**不回写** store；
 *     · 清空由引导自己负责（start / finish / skip / abort 时置 null）。
 *   不再回写，回声环就不可能存在。
 *
 * ★ 为什么 watch **两个源**（paneRequest 与 index）：
 *   只 watch paneRequest 时，若玩家在两步之间**手动关掉**了抽屉
 *   （拖下把手），而下一步请求的又是同一个抽屉，值没变 → watch 不触发
 *   → 抽屉不会重新打开 → 那一步又被跳过。
 *   加上 index 后，每一步都会重新应用一次期望状态（同值时 Vue 不重渲染，代价为零）。
 *
 * ⚠️ 只有 `isMobile` 时才处理：PC 端步骤的 mobilePane 恒为 undefined，
 *    这里即使被调到也只是把 mobilePane 设回 null，不会碰 PC 布局。
 */
watch(
  () => [tourStore.paneRequest, tourStore.index] as const,
  ([pane]) => {
    if (!isMobile.value) return
    // undefined / null 都表示“不需要任何抽屉” → 关掉当前那个
    mobilePane.value = pane ?? null
  },
)
// ===========================================================================
// 账户摘要（全部来自 position store 的权威值，不在前端重算）
// ===========================================================================
/** 账户余额（可能为负 = 资不抵债，即「上天台」的状态） */
const balance = computed(() => positionStore.balance)

/** 账户权益（净值）= 可用余额 + 占用保证金 + 全部持仓浮盈（后端 account_equity） */
const accountEquity = computed(() => positionStore.accountEquity)

/** 合计占用保证金（后端 total_margin） */
const totalMargin = computed(() => positionStore.totalMargin)

/** 保证金率（后端 margin_ratio；无持仓时为 null） */
const marginRatio = computed(() => positionStore.marginRatio)

/** 账户级风险等级（进度条/着色用） */
const accountRisk = computed(() =>
  assessMarginRatio(positionStore.marginRatio, positionStore.accountMaintenanceMargin),
)

onMounted(() => {
  // 品种表：确保已加载（幂等，不会重复请求）
  void symbolStore.ensureLoaded()

  // ★ 行情连接：**不再判断登录**。
  //   后端 /ws/game 已改为可选鉴权 —— 匿名访客也能看到实时行情
  //   （Mode A 是开放的沙盒），只是收不到私有消息、也不能下单。
  gameStore.connect()

  // 持仓与交易规则是**账号私有数据**，未登录时请求会 401，因此仍然判断。
  // 放在这里而不是 OrderPanel 里，是因为「持仓」还影响本页的账户摘要区。
  if (userStore.isLoggedIn) {
    void positionStore.fetchPositions()
  }

  // ★ 事件时刻：进页面就把倒计时数据拉下来。
  //   为何不单靠 WS：首屏 snapshot 里也带了一份（ws/game.py），但 snapshot
  //   只在**建连那一刻**发；如果本页是在连接已建立后才挂载，就永远拿不到那一帧。
  //   ⚠️ store 内部有 3 秒防抖 + 在途去重，与 game.ts 里 `connected` 的那次调用不冲突。
  void marketStore.refreshSchedule()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col">
    <!-- ================= 连接异常提示条 ================= -->
    <!-- 只在连接有问题时出现，正常时不占屏幕空间（信息密度原则，UI 文档 1.1） -->
    <div
      v-if="gameStore.showConnectionBanner"
      class="flex shrink-0 items-center justify-between border-b border-warning/30 bg-warning/10 px-4 py-1.5 text-caption text-warning"
    >
      <span>
        {{ gameStore.connectionMessage }}
        <template v-if="gameStore.lastCloseCode">
          （关闭码 {{ gameStore.lastCloseCode }}）
        </template>
      </span>
      <button
        class="rounded-tag border border-warning/40 px-2 py-0.5 hover:bg-warning/20"
        @click="gameStore.reconnect()"
      >
        重新连接
      </button>
    </div>

    <!-- ================= 事件倒计时（下一次事件） ================= -->
    <!--
      ★ 为什么放在「连接提示条」与「事件横幅」之间，而不是需求里写的
        “行情列表顶部”或“底部免责声明上方”：
          · 放行情列表（aside）里 → 手机上行情列表在抽屉中，倒计时就看不见了；
            而手机和 PC 共用这一页，两套位置就要两套维护。
          · 放页面最底部 → 已经在屏幕外了，玩家得滚动才能看到（等于没有）。
        放在顶部窄条（shrink-0）是唯一「桌面与手机都在首屏、且不遮挡 K 线」的位置。
      ★ Mode A 不传 channel-mode（默认 'A'）—— 本页就是大厅。
    -->
    <EventCountdown :schedule="marketStore.schedule" />

    <!-- ================= 事件横幅 ================= -->
    <div
      v-if="gameStore.activeEvent"
      class="shrink-0 border-b border-accent/30 bg-accent/10 px-4 py-1.5 text-caption"
    >
      <span class="font-medium text-accent">📣 {{ gameStore.activeEvent.description }}</span>
      <span class="ml-2 text-text-secondary">
        影响品种：{{ gameStore.activeEvent.symbols.map((code) => symbolStore.nameOf(code)).join('、') }}
      </span>
    </div>

    <!-- ================= 主体（桌面三栏 / 手机单栏） ================= -->
    <!--
      ★ 用 v-if 而不是 CSS 隐藏（见 script 里 isMobile 的说明）：
        否则会同时产生两份 K 线图实例与两份下单表单。
    -->
    <div v-if="isDesktop" class="flex min-h-0 flex-1">
      <!-- ---------- 左：行情列表（240px） ---------- -->
      <!--
        行情列表已抽成 MarketList 组件（手机端抽屉里渲染的是**同一个组件**）——
        避免出现两份必须同步维护的行情列表。抽出的理由见该组件文件头。
      -->
      <aside class="flex w-market-list shrink-0 flex-col border-r border-border">
        <MarketList :selected="selectedSymbol" @select="selectSymbol" />
      </aside>

      <!-- ---------- 中：K 线图 + 持仓列表 + 账户摘要 ---------- -->
      <section class="flex min-w-0 flex-1 flex-col bg-bg-primary">
        <!--
          :key="selectedSymbol" —— 换品种时强制重建组件。
          为什么要这样做：K 线组件内部持有 lightweight-charts 实例与「已应用到图上的
          最后一根时间」等状态；重建能一次性清干净，避免残留上一个品种的数据或
          被旧的时间记录挡住新数据的 update。
          代价是重建一次 canvas（毫秒级），换来的是绝不会画错品种。
        -->
        <div class="min-h-0 flex-1" data-tour="kline">
          <KLineChart :key="selectedSymbol" :symbol="selectedSymbol" />
        </div>

        <!--
          持仓列表。

          ★ 为什么给固定高度（h-[210px]）而不是让它自适应：
            本页是「K 线 + 持仓」上下分栏。若两边都 flex-1，
            K 线图会在持仓变多/变少时不断改变高度，而 lightweight-charts
            对容器高度变化需要 resize —— 频繁 resize 会让图表看起来在抖。
            给持仓一个固定高度（内部自己滚动）能让 K 线保持稳定。
        -->
        <div class="h-[210px] shrink-0" data-tour="position-list">
          <PositionList />
        </div>

        <!-- ================= 底部：账户摘要（数字是主角，UI 文档 1.1） =================
             ★ 数据全部来自 positionStore.summary（后端 PositionListResponse 的汇总字段）。
               不在前端重算：权益、合计保证金、保证金率后端都已给权威值，
               重算只会引入与后端不一致的风险。
        -->
        <div
          class="grid shrink-0 grid-cols-2 gap-px border-t border-border bg-border sm:grid-cols-4"
          data-tour="account-summary"
        >
          <div class="bg-bg-secondary px-3 py-2">
            <div class="text-[11px] text-text-secondary">账户余额</div>
            <div class="num-mono text-num-md" :class="(balance ?? 0) < 0 ? 'text-danger' : 'text-text-primary'">
              {{ balance === null ? '—' : formatBalance(balance) }}
            </div>
          </div>
          <div class="bg-bg-secondary px-3 py-2">
            <div
              class="text-[11px] text-text-secondary"
              title="净值 = 可用余额 + 占用保证金 + 全部持仓浮盈；爆仓看的是权益而不是余额"
            >
              账户权益
            </div>
            <div class="num-mono text-num-md text-text-primary">
              {{ accountEquity === null ? '—' : formatMoney(accountEquity) }}
            </div>
          </div>
          <div class="bg-bg-secondary px-3 py-2">
            <div class="text-[11px] text-text-secondary">占用保证金</div>
            <div class="num-mono text-num-md text-text-secondary">
              {{ totalMargin === null ? '—' : formatMoney(totalMargin) }}
            </div>
          </div>
          <div class="bg-bg-secondary px-3 py-2">
            <div class="text-[11px] text-text-secondary" title="爆仓线 0.5%；无持仓时后端返回 null">
              保证金率
            </div>
            <div class="num-mono text-num-md" :class="riskTextClass(accountRisk.level)">
              <!--
                ⚠️ 口径：marginRatio 是**小数比率**（0.5 = 50%），
                   而 formatPercent 内部已 ×100 —— **这里不能再乘**。
                   旧代码写的是 `formatPercent(marginRatio * 100)`，
                   结果大 100 倍（历史 P0，共 11 处）。
              -->
              {{ marginRatio === null ? '无持仓' : formatPercent(marginRatio) }}
            </div>
          </div>
        </div>
      </section>

      <!-- ---------- 右：下单面板 ---------- -->
      <!--
        品种双向同步（不用 v-model:symbol —— 那个会绑定到 prop `symbol`，
        而本组件的 prop 叫 defaultSymbol；名不对应会静默失效，
        所以这里写显式绑定，意图更清楚也更不容易错）：
          · 点左侧行情列表 → selectedSymbol 变 → 面板跟着变
          · 在面板里改品种 → @update:symbol 回写 → K 线图跟着变
        为什么必须同步：「看图」与「下单」盯的必须是同一个品种，
        否则会出现「看着数学的图、却下了语文的单」。
      -->
      <OrderPanel
        :default-symbol="selectedSymbol"
        class="w-order-panel shrink-0"
        @update:symbol="selectedSymbol = $event"
        @ordered="onOrdered"
      />
    </div>

    <!-- ================= 手机端（< 1024px）：单栏 + 底部抽屉 ================= -->
    <!--
      ★ 设计：主体**永远是 K 线图**，行情/下单/持仓是盖在它上面的抽屉。
        见 MobileBottomNav 说明 2（点「图表」= 关闭抽屉）。
      ★ 为什么不在手机上也放一个持仓列表：
        375px 宽下「K线 + 持仓」上下分栏会把 K 线压到只剩 200px 高，
        而 K 线是这一页的主信息。持仓改从底部导航进入（带笔数徽标）。
    -->
    <div v-if="isMobile" class="mobile-nav-offset flex min-h-0 flex-1 flex-col">
        <!-- K 线：:key 换品种重建（与桌面端同一理由，见上方注释） -->
        <div class="min-h-0 flex-1" data-tour="mobile-kline">
          <KLineChart :key="selectedSymbol" :symbol="selectedSymbol" />
        </div>

        <!--
          手机端常驻的**精简**摘要条（只有两个最关键的数）。
          ⚠️ 它不是桌面那张 4 格摘要的复制品 —— 而是针对窄屏重排的
             独立呈现（一行为两个数，不换行）：
             · 手机上横向空间紧张，4 格会挤成每个 90px，数字看不清；
             · 但完全不放也不行 —— 「我有多少钱」是交易时最需要随时可见的。
        -->
        <div
          class="flex shrink-0 items-center justify-between gap-2 border-t border-border bg-bg-secondary px-3 py-1.5"
          data-tour="mobile-summary"
        >
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">余额</span>
            <span
              class="num-mono truncate-1 text-num-sm"
              :class="(balance ?? 0) < 0 ? 'text-danger' : 'text-text-primary'"
            >
              {{ balance === null ? '—' : formatBalance(balance) }}
            </span>
          </div>
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">权益</span>
            <span class="num-mono truncate-1 text-num-sm text-text-primary">
              {{ accountEquity === null ? '—' : formatMoney(accountEquity) }}
            </span>
          </div>
          <div class="flex min-w-0 items-baseline gap-1.5">
            <span class="shrink-0 text-[10px] text-text-secondary">保证金率</span>
            <span class="num-mono truncate-1 text-num-sm" :class="riskTextClass(accountRisk.level)">
              <!-- 同上：比率进、formatPercent 内部 ×100 —— 不要再乘 100 -->
              {{ marginRatio === null ? '无持仓' : formatPercent(marginRatio) }}
            </span>
          </div>
        </div>

      <!-- ---------- 抽屉：行情 ---------- -->
      <!--
        ⚠️ 抽屉与底部导航都**在** `v-if="isMobile"` 这个 div 内部：
           MobileBottomNav 用的是 `position: fixed`，若放在外面，
           桌面端也会看到一条底部导航栏（而移动端布局根本不存在）。
        ⚠️ 它们用 Teleport 渲染到 body，所以放在这个 div 里不影响定位。
      -->
      <AppDrawer
        :model-value="mobilePane === 'market'"
        title="行情"
        height="70vh"
        @update:model-value="(open) => { if (!open && mobilePane === 'market') mobilePane = null }"
      >
        <MarketList :selected="selectedSymbol" @select="onMobileSelect" />
      </AppDrawer>

      <!-- ---------- 抽屉：下单 ---------- -->
      <AppDrawer
        :model-value="mobilePane === 'order'"
        title="下单"
        height="auto"
        @update:model-value="(open) => { if (!open && mobilePane === 'order') mobilePane = null }"
      >
        <!--
          ★ 手机端用 MobileOrderPanel（大控件 + 底部常驻主按钮），
            而不是 PC 的 OrderPanel（320px 窄栏、小字号）。
          ⚠️ 必须传 `:channel-id`：Mode A 不传（undefined）即大厅钱包；
             频道页（P1 改造）会传频道 ID —— 漏传会让订单落到大厅钱包。
             （本轮只改手机端交易大厅，Mode A 场景下为 undefined）
        -->
        <MobileOrderPanel
          :default-symbol="selectedSymbol"
          @update:symbol="selectedSymbol = $event"
          @ordered="onMobileOrdered"
        />
      </AppDrawer>

      <!-- ---------- 抽屉：持仓 ---------- -->
      <AppDrawer
        :model-value="mobilePane === 'positions'"
        title="持仓与账目"
        height="70vh"
        @update:model-value="(open) => { if (!open && mobilePane === 'positions') mobilePane = null }"
      >
        <!--
          ★ 手机端用 MobilePositionList（卡片流 + 左滑平仓）。
        -->
        <MobilePositionList />
      </AppDrawer>

      <!-- ---------- 抽屉：贷款 ---------- -->
      <!--
        ★ 用 LoanForm（表单主体）而不是 LoanPanel：
          LoanPanel 是**侧栏的概览卡**（自带“打开弹窗”按钮），
          放进抽屉会变成“抽屉里再弹一个弹窗”的双层遮罩。
          抽屉本身就是大空间容器，直接放主体最自然。
        尺寸用 'md'：抽屉宽度是整屏，但高度有限，字号略收一档更好读。
      -->
      <AppDrawer
        :model-value="mobilePane === 'loan'"
        title="贷款"
        height="auto"
        @update:model-value="(open) => { if (!open && mobilePane === 'loan') mobilePane = null }"
      >
        <LoanForm size="md" />
      </AppDrawer>

      <!-- ---------- 底部导航 ---------- -->
      <MobileBottomNav :open-pane="mobilePane" @select="onMobileNav" />
    </div>
  </div>
</template>

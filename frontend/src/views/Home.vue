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
import { computed, onMounted, ref } from 'vue'

import KLineChart from '@/components/KLine/KLineChart.vue'
import OrderPanel from '@/components/OrderPanel/OrderPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
import {
  directionArrow,
  directionTextClass,
  formatMoney,
  formatPercent,
  formatPrice,
  formatSignedPercent,
} from '@/utils/format'
import { assessMarginRatio, riskTextClass } from '@/utils/risk'
import { useGameStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import type { OrderResult } from '@/types/model'

const gameStore = useGameStore()
const userStore = useUserStore()
const positionStore = usePositionStore()
// 品种表来自 /api/symbols（三级回退：接口 → 缓存 → 本地兜底），
// 不再直接 import 本地常量 —— 那是两份真源时代的写法。
const symbolStore = useSymbolStore()

/**
 * 当前选中的品种 —— K 线图展示它。
 *
 * 默认选数学（MAT）：校园场景里最受关注的科目，也保证首屏一定有图可看。
 */
const selectedSymbol = ref('MAT')

/** 选中品种的展示名（取不到就原样显示代码，不显示 undefined） */
const selectedName = computed(() => symbolStore.nameOf(selectedSymbol.value))

/** 点击行情列表切换 K 线品种 */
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

// ===========================================================================
// 账户摘要（全部来自 position store 的权威值，不在前端重算）
// =========================================================================
/** 账户余额（可能为负 = 资不抵债，即「上天台」的状态） */
const balance = computed(() => positionStore.balance)

/** 账户权益 = 余额 + 全部持仓浮盈（后端 account_equity） */
const accountEquity = computed(() => positionStore.accountEquity)

/** 合计占用保证金（后端 total_margin） */
const totalMargin = computed(() => positionStore.totalMargin)

/** 保证金率（后端 margin_ratio；无持仓时为 null） */
const marginRatio = computed(() => positionStore.marginRatio)

/** 账户级风险等级（进度条/着色用） */
const accountRisk = computed(() =>
  assessMarginRatio(positionStore.marginRatio, positionStore.maintenanceMargin),
)

/**
 * 连接状态徽标的展示信息。
 *
 * 「行情中断」是需求指定的文案：连接还在但 tick 断了 —— 这比彻底断开更危险，
 * 因为界面上价格是静止的，玩家会以为「行情就是这个价」。
 */
const statusBadge = computed(() => {
  const state = gameStore.connectionState
  if (state === 'stalled') {
    return { text: '行情中断', cls: 'bg-danger/10 text-danger border-danger/40' }
  }
  if (state === 'open') {
    return { text: '实时行情', cls: 'bg-down/10 text-down border-down/40' }
  }
  if (state === 'connecting') {
    return { text: '连接中…', cls: 'bg-bg-tertiary text-text-secondary border-border' }
  }
  if (state === 'reconnecting') {
    return { text: '重连中…', cls: 'bg-warning/10 text-warning border-warning/40' }
  }
  if (state === 'failed') {
    return { text: '连接失败', cls: 'bg-danger/10 text-danger border-danger/40' }
  }
  return { text: '未连接', cls: 'bg-bg-tertiary text-text-secondary border-border' }
})

/** 已拿到行情的品种才显示价格；未拿到时显示「—」而不是 0 */
const rows = computed(() =>
  symbolStore.items.map((symbol) => {
    const price = gameStore.priceOf(symbol.code)
    const direction = gameStore.directionOf(symbol.code)
    const changePct = gameStore.changePctOf(symbol.code, symbol.initial)
    return {
      ...symbol,
      price,
      direction,
      changePct,
      hasPrice: price > 0,
      // 吃分红的品种（3 个班级 + 体育）打个「息」标记
      paysDividend: symbolStore.isDividend(symbol.code),
    }
  }),
)

onMounted(() => {
  // 品种表：确保已加载（幂等，不会重复请求）
  void symbolStore.ensureLoaded()

  // 已登录才连行情（后端会校验令牌）。
  // 未登录时后端会以 4001 关闭连接并停止重连，因此这里先判断，省掉一次无意义的失败。
  if (userStore.isLoggedIn) {
    gameStore.connect()
    // 持仓与交易规则：下单面板要用杠杆上限，行情列表下方也要显示持仓汇总。
    // 放在这里而不是 OrderPanel 里，是因为「持仓」还影响本页的账户摘要区。
    void positionStore.fetchPositions()
  }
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

    <!-- ================= 主体三栏（UI 文档 6.1） ================= -->
    <div class="flex min-h-0 flex-1">
      <!-- ---------- 左：行情列表（240px） ---------- -->
      <aside
        class="flex w-market-list shrink-0 flex-col border-r border-border bg-bg-secondary"
      >
        <header
          class="flex h-9 shrink-0 items-center justify-between border-b border-border px-3"
        >
          <h2 class="text-title-sm text-text-primary">行情</h2>
          <span
            class="rounded-tag border px-1.5 py-0.5 text-[11px]"
            :class="statusBadge.cls"
          >
            {{ statusBadge.text }}
          </span>
        </header>

        <!-- 选中提示：避免「点了行情列表却不知道 K 线在看哪个品种」 -->
        <div
          class="flex h-6 shrink-0 items-center gap-1 border-b border-border px-3 text-[11px] text-text-secondary"
        >
          <span>图表</span>
          <span class="text-accent">{{ selectedName }}</span>
          <span class="text-text-disabled">（点击左列切换）</span>
        </div>

        <ul class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
          <li
            v-for="row in rows"
            :key="row.code"
            class="flex cursor-pointer items-center justify-between border-b border-border/50 px-3 py-2 transition-colors duration-500"
            :class="[
              row.direction > 0 ? 'bg-up-bg' : row.direction < 0 ? 'bg-down-bg' : 'bg-transparent',
              // 选中态：内描一圈强调色，一眼看出 K 线图在看哪个品种
              selectedSymbol === row.code ? 'ring-1 ring-inset ring-accent/60' : '',
            ]"
            :title="`查看 ${row.name} 的 K 线`"
            @click="selectSymbol(row.code)"
          >
            <div class="min-w-0">
              <div class="truncate-1 text-body text-text-primary">
                {{ row.name }}
                <!-- 吃分红的品种打个标记：科目不吃分红，班级与体育吃（文字版 5.7/9.2） -->
                <span
                  v-if="row.paysDividend"
                  class="ml-1 text-[10px] text-accent"
                  title="该品种派发分红"
                >
                  息
                </span>
              </div>
              <div class="num-mono text-[11px] text-text-disabled">
                {{ row.code }}
                <!-- 隐含均分：科目 = 价格 × 10；班级显示为登记的平均总分（仅展示） -->
                <span v-if="row.impliedAverage !== null && row.impliedAverage !== undefined">
                  · 均 {{ row.impliedAverage }}
                </span>
              </div>
            </div>

            <div class="text-right">
              <!-- 价格：等宽字体，保证跳动时不左右晃 -->
              <div
                class="num-mono text-num-sm"
                :class="directionTextClass(row.direction)"
              >
                {{ row.hasPrice ? formatPrice(row.price) : '—' }}
              </div>
              <div
                class="num-mono text-[11px]"
                :class="directionTextClass(row.direction)"
              >
                <template v-if="row.changePct !== null">
                  {{ directionArrow(row.direction) }}
                  {{ formatSignedPercent(row.changePct) }}
                </template>
                <template v-else>—</template>
              </div>
            </div>
          </li>
        </ul>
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
        <div class="min-h-0 flex-1">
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
        <div class="h-[210px] shrink-0">
          <PositionList />
        </div>

        <!-- ================= 底部：账户摘要（数字是主角，UI 文档 1.1） =================
             ★ 数据全部来自 positionStore.summary（后端 PositionListResponse 的汇总字段）。
               不在前端重算：权益、合计保证金、保证金率后端都已给权威值，
               重算只会引入与后端不一致的风险。
        -->
        <div
          class="grid shrink-0 grid-cols-2 gap-px border-t border-border bg-border sm:grid-cols-4"
        >
          <div class="bg-bg-secondary px-3 py-2">
            <div class="text-[11px] text-text-secondary">账户余额</div>
            <div class="num-mono text-num-md" :class="(balance ?? 0) < 0 ? 'text-danger' : 'text-text-primary'">
              {{ balance === null ? '—' : formatMoney(balance) }}
            </div>
          </div>
          <div class="bg-bg-secondary px-3 py-2">
            <div class="text-[11px] text-text-secondary" title="余额 + 全部持仓浮盈；爆仓看的是权益而不是余额">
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
              {{ marginRatio === null ? '无持仓' : formatPercent(marginRatio * 100) }}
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
        class="hidden w-order-panel shrink-0 lg:flex"
        @update:symbol="selectedSymbol = $event"
        @ordered="onOrdered"
      />
    </div>
  </div>
</template>

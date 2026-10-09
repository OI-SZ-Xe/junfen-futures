<!--
  文件路径: frontend/src/components/AssetChart/AssetCurve.vue
  用途: 资金曲线 —— ECharts 折线图，显示资金随时间变化，支持 1天 / 1周 / 全部切换。

  需求对照
  ------------------------------------------------------------------
   · ECharts 折线图                    → 按需引入（echarts/core + LineChart + 必要组件）
   · 显示资金随时间变化                 → 曲线（口径见下）
   · 支持 1天 / 1周 / 全部 切换         → 分段按钮 + buildAssetCurve 的时间窗
   · 曲线颜色根据盈亏变化               → ⚠️ 见下方「颜色口径」
   · 底部显示：初始资金、当前资金、收益率 → 底部三栏
   · 数据从结算单推导（无资金曲线接口）  → utils/assetCurve.ts

  ⚠️⚠️ 颜色口径：需求里有一处自相矛盾，我按**项目既有约定**实现 ⚠️⚠️
     本组需求第 1 条写「盈利绿，亏损红」，但**同一条需求的第 10 条**
     写「盈亏红涨绿跌」，且本项目从 K 线、持仓浮盈到下单按钮
     一律是 **A 股习惯（红涨绿跌）**（tailwind.config.js 的 up=红 / down=绿，
     并有注释「涨红跌绿（中国市场习惯）」）。
     如果曲线用绿色表示盈利，会出现「曲线是绿的、旁边持仓浮盈数字是红的」
     这种同一屏内互相打脸的画面。
     因此默认按项目约定（**盈利=红=up，亏损=绿=down**），
     并通过 `colorScheme` prop 提供一键切换：
         :color-scheme="'us'"   → 盈利绿 / 亏损红（美式）
     想改全局默认只需把这里的默认值改成 'us'，其它代码无需改动。

  ★ 图的更新策略：不重建实例
     ECharts 的 `setOption(option, { notMerge: false })` 可以增量更新数据，
     切周期时**只换 series.data**，不销毁重建 —— 重建会丢失动画并闪一下。
     只在「主题变化」时才整体重设样式（颜色在 option 里，必须刷新）。

  ★ 关于数据偏差的诚实提示（重要）
     后端**没有余额历史表**，本曲线只能由结算单推导：
         曲线值 = 初始资金 + 累计已实现净盈亏
     它不含贷款入账/还款、分红到账、导演调账。
     因此曲线末端通常**不等于**账户真实余额，我在界面上把这个差额如实显示，
     而不是让玩家自己发现「图不对」。
-->

<script setup lang="ts">
import { LineChart } from 'echarts/charts'
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
} from 'echarts/components'
import * as echarts from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed, markRaw, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'

import { getSettlements } from '@/api/position'
import { useThemeStore, useUserStore } from '@/stores'
import {
  ASSET_RANGE_MS,
  buildAssetCurve,
  parseServerTime,
  profitRate,
  type AssetRange,
} from '@/utils/assetCurve'
import { CHART_COLORS } from '@/utils/constants'
import { formatCompact, formatMoney, formatPercent } from '@/utils/format'
import type { EChartsCoreOption } from 'echarts/core'
import type { Settlement } from '@/types/model'

// ---- 按需注册（不做这一步，ECharts 会提示 "Component series.line not exists"）----
// 只注册用得到的部分，避免把整个 echarts 打进产物（与 K 线图的思路一致）。
echarts.use([
  LineChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkLineComponent,
  CanvasRenderer,
])

// ===========================================================================
// Props
// ===========================================================================
const props = withDefaults(
  defineProps<{
    /** 初始资金（后端 settings.INITIAL_BALANCE；默认 100000） */
    initialBalance?: number
    /** 高度（像素） */
    height?: number
    /**
     * 颜色口径：
     *   'cn' 红涨绿跌（默认，本项目 A 股约定）
     *   'us' 绿涨红跌（美式）
     * 见文件头「颜色口径」说明。
     */
    colorScheme?: 'cn' | 'us'
    /** 是否显示底部汇总栏 */
    showFooter?: boolean
  }>(),
  {
    initialBalance: 100_000,
    height: 220,
    colorScheme: 'cn',
    showFooter: true,
  },
)

const themeStore = useThemeStore()
const userStore = useUserStore()

// ===========================================================================
// 状态
// ===========================================================================
/** 当前时间范围 */
const range = ref<AssetRange>('all')

/** 结算单原始数据（一次拉取，多周期复用 —— 切周期不发请求） */
const settlements = shallowRef<Settlement[]>([])

const loading = ref(false)
const error = ref<string | null>(null)

/** 分页被截断（更早的记录没取到） */
const truncated = ref(false)

/** 图表实例（markRaw：ECharts 实例不能被 Vue 做深层响应式，否则性能灾难） */
const chartRef = ref<HTMLDivElement | null>(null)
const chart = shallowRef<echarts.ECharts | null>(null)

/**
 * 单次最多拉多少页结算单。
 *
 * 后端 limit 上限 200，这里 5 页 = 1000 条。
 * 为什么不拉更多：曲线用于看趋势，1000 笔已远超一局游戏的实际交易量
 * （每笔平仓产生一条）；再多只是白白消耗请求与内存。
 * 达到上限时置 truncated=true，界面明确提示「仅显示最近 1000 笔」。
 */
const PAGE_SIZE = 200
const MAX_PAGES = 5

// ===========================================================================
// 主题色
// ===========================================================================
const colors = computed(() => CHART_COLORS[themeStore.isDark ? 'dark' : 'light'])

/**
 * 「盈利」对应的颜色。
 *
 * cn：盈利 = 涨 = up（红）    us：盈利 = 绿 = down
 * 注意这里的取名很容易绕晕：在本项目里 `up` 色就是红色，
 * 因此「盈利用 up 色」= 盈利显示为红色（A 股习惯）。
 */
const profitColor = computed(() =>
  props.colorScheme === 'cn' ? colors.value.up : colors.value.down,
)
/** 「亏损」对应的颜色（与盈利相反） */
const lossColor = computed(() =>
  props.colorScheme === 'cn' ? colors.value.down : colors.value.up,
)

// ===========================================================================
// 数据推导
// ===========================================================================
/** 曲线推导结果 */
const curve = computed(() =>
  buildAssetCurve(scopedSettlements.value, props.initialBalance, range.value, truncated.value),
)

/**
 * ★ 本轮统计起点（最近一次重置时间，epoch 毫秒；null = 从未重置）。
 *
 * 为什么要用它过滤结算单：
 *   用户规则是「重置会清空排行榜」。后端已按 `users.stats_reset_at`
 *   把**盈利榜**清零（只统计此刻之后的结算单），而本曲线之前不过滤 ——
 *   于是玩家会看到「盈利榜是 0、资金曲线却还在往上爬」这种矛盾。
 *   两者必须用同一个判据，否则数字对不上。
 *
 * ⚠️ parseServerTime 会补 Z 按 UTC 解析（后端存的是无时区 UTC），
 *    不补的话在 UTC+8 的机器上会差 8 小时 ——
 *    表现为「刚重置完曲线还是旧的」（或反之）。
 */
const statsResetAtMs = computed<number | null>(() => {
  const raw = userStore.profile?.stats_reset_at
  if (!raw) return null
  const ms = parseServerTime(raw)
  return ms > 0 ? ms : null
})

/**
 * 过滤后的结算单（只保留统计起点之后的）。
 *
 * 未重置过（stats_reset_at 为 null）时原样返回 ——
 * 与后端排行榜的 `COALESCE(stats_reset_at, 1970-01-01)` 语义一致。
 */
const scopedSettlements = computed<Settlement[]>(() => {
  const from = statsResetAtMs.value
  if (from === null) return settlements.value
  return settlements.value.filter((item) => parseServerTime(item.settled_at) > from)
})

/** 真实余额（权威值，来自 user store） */
const realBalance = computed<number | null>(() =>
  userStore.isLoggedIn ? userStore.balance : null,
)

/**
 * 曲线末端 vs 真实余额的差额。
 *
 * ★ 为什么会不一致（必须向玩家解释，不能装作没这回事）：
 *   曲线只由结算单推导，不含贷款、分红、导演调账 ——
 *   而后端**没有余额流水表**，这些变动无法重建。
 *   因此差额本身是有信息量的：
 *     · 差额 > 0 → 账户里还有「非交易来源」的钱（多半是借款或分红）
 *     · 差额 < 0 → 还了款（钱流出去了）
 *   界面上把差额写在提示里，玩家才不会怀疑图坏了。
 */
const curveGap = computed<number | null>(() => {
  if (realBalance.value === null || !curve.value.hasData) return null
  return realBalance.value - curve.value.derivedBalance
})

/** 差额是否大到值得提示（小于 0.01 视为数值噪声，不提示） */
const showGapNotice = computed(
  () => curveGap.value !== null && Math.abs(curveGap.value) >= 0.01,
)

/** 收益率（用**真实余额**算，不用推导值） */
const rate = computed(() => profitRate(realBalance.value, props.initialBalance))

/** 当前是盈是亏（决定底部数字与曲线颜色） */
const isProfit = computed(() => (realBalance.value ?? props.initialBalance) >= props.initialBalance)

/** 曲线主色：按当前盈亏取（需求：曲线颜色根据盈亏变化） */
const curveColor = computed(() => (isProfit.value ? profitColor.value : lossColor.value))

// ===========================================================================
// 图表
// ===========================================================================
/** 构造 option（按主题与数据实时生成） */
function buildOption(): EChartsCoreOption {
  const data = curve.value.points.map((point) => [point.t, point.v])
  const main = curveColor.value
  const c = colors.value

  return {
    // 背景透明：让容器的 bg 令牌生效（ECharts 画白底会盖掉主题）
    backgroundColor: 'transparent',
    animation: true,
    animationDuration: 320,
    /**
     * 用 grid 而不是 padding：ECharts 的边距只能通过 grid 控制。
     * right 留得小一点，让曲线尽量占满宽度（这是趋势图，不是精确读数的图）。
     */
    grid: { left: 8, right: 12, top: 16, bottom: 22, containLabel: true },
    tooltip: {
      trigger: 'axis',
      // 十字准线：让玩家能对齐到具体时刻
      axisPointer: { type: 'line', lineStyle: { color: c.textDim, width: 1 } },
      backgroundColor: c.panel,
      borderColor: c.grid,
      textStyle: { color: c.text, fontSize: 12 },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const item = list[0] as { value?: [number, number] } | undefined
        const value = item?.value
        if (!value) return ''
        const [ts, amount] = value
        const diff = amount - props.initialBalance
        const cls = diff >= 0 ? profitColor.value : lossColor.value
        return `
          <div style="font-size:11px;color:${c.textDim}">${formatDateTime(ts)}</div>
          <div style="font-family:monospace;font-size:13px;color:${c.text}">
            ${formatMoney(amount)}
          </div>
          <div style="font-family:monospace;font-size:11px;color:${cls}">
            ${diff >= 0 ? '+' : ''}${formatMoney(diff)}
          </div>
        `
      },
    },
    xAxis: {
      type: 'time',
      axisLine: { lineStyle: { color: c.grid } },
      axisLabel: {
        color: c.textDim,
        fontSize: 10,
        // 等宽字体：时间刻度不会随数字变化而抖动
        fontFamily: 'JetBrains Mono, monospace',
        hideOverlap: true,
      },
      axisTick: { show: false },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      // 不强制从 0 开始：资金曲线的变化幅度通常远小于 10 万，
      // 从 0 起画会把所有波动压成一条直线，完全看不出趋势。
      scale: true,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: c.textDim,
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
        // 用紧凑格式（10.0万），否则 6 位数字会挤占绘图区
        formatter: (value: number) => formatCompact(value),
      },
      splitLine: { lineStyle: { color: c.grid, type: 'dashed', opacity: 0.5 } },
    },
    series: [
      {
        name: '推导资金',
        type: 'line',
        data,
        // 关键：不平滑。资金曲线要如实反映每一次盈亏的折点，
        // smooth 会把折角抹圆，看起来像连续变化（失真）。
        smooth: false,
        showSymbol: data.length <= 60, // 点少时显示圆点，点多时隐藏（否则糊成一条）
        symbolSize: 4,
        lineStyle: { color: main, width: 1.8 },
        itemStyle: { color: main },
        /**
         * 面积填充：用渐变让曲线「有体积」，比纯线更容易看出盈亏。
         * 用颜色 + 透明度实现，不引入额外依赖。
         */
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: hexToRgba(main, 0.28) },
            { offset: 1, color: hexToRgba(main, 0) },
          ]),
        },
        // 初始资金基准线：一眼看出「在成本线之上还是之下」
        markLine: {
          silent: true,
          symbol: 'none',
          label: {
            formatter: '初始',
            color: c.textDim,
            fontSize: 10,
            position: 'insideEndTop',
          },
          lineStyle: { color: c.textDim, type: 'dashed', width: 1 },
          data: [{ yAxis: props.initialBalance }],
        },
      },
    ],
  }
}

/** 时间戳 → 本地可读时间（tooltip 用，带日期） */
function formatDateTime(ts: number): string {
  const date = new Date(ts)
  const pad = (value: number): string => String(value).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}`
  )
}

/** hex → rgba（ECharts 的渐变只接受颜色字符串，需要自己拼透明度） */
function hexToRgba(hex: string, alpha: number): string {
  const value = hex.replace('#', '')
  const full =
    value.length === 3
      ? value
          .split('')
          .map((ch) => ch + ch)
          .join('')
      : value
  const r = parseInt(full.slice(0, 2), 16)
  const g = parseInt(full.slice(2, 4), 16)
  const b = parseInt(full.slice(4, 6), 16)
  return `rgba(${r}, ${g}, ${b}, ${alpha})`
}

/** 数据变化 → 更新（不重建实例，见文件头说明） */
function render(): void {
  if (!chart.value) return
  // notMerge: false 表示增量合并；ECharts 会复用已有实例与动画状态
  chart.value.setOption(buildOption(), { notMerge: false, lazyUpdate: true })
}

/** 尺寸变化：容器是 flex 子项，窗口/侧栏变化时必须 resize，否则图被裁切 */
function resize(): void {
  chart.value?.resize()
}

// ===========================================================================
// 数据加载
// ===========================================================================
/**
 * 拉取结算单（分页直到取完或达到上限）。
 *
 * ★ 为什么必须翻页取全量
 *   曲线值 = 初始资金 + **截至该时刻的全部**累计净盈亏。
 *   若只取最近 50 条，「全部」视图的曲线就会从错误的高度开始
 *   （缺少更早的盈亏）。因此这里翻页取到上限为止。
 *
 * ★ 为什么可以停在上限而不报错
 *   达到上限时把 truncated 置真，界面提示「仅显示最近 N 笔」——
 *   诚实地说明曲线左端不完整，而不是让玩家以为那是真实起点。
 */
async function fetchSettlements(): Promise<void> {
  loading.value = true
  error.value = null

  const collected: Settlement[] = []
  let reachedEnd = false

  try {
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const data = await getSettlements({
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      })

      const items = data.items ?? []
      collected.push(...items)

      // 本页不足一页 → 已到末尾；反之继续
      if (items.length < PAGE_SIZE) {
        reachedEnd = true
        break
      }
    }

    settlements.value = collected
    truncated.value = !reachedEnd && collected.length >= PAGE_SIZE * MAX_PAGES
  } catch (err) {
    error.value = '结算数据加载失败'
    // eslint-disable-next-line no-console
    console.warn('[AssetCurve] 结算单加载失败：', err)
  } finally {
    loading.value = false
    // 数据到手后再渲染（此时容器已有尺寸）
    render()
  }
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  if (chartRef.value) {
    chart.value = markRaw(echarts.init(chartRef.value))
    render()
    // ResizeObserver 比 window.resize 可靠：侧边栏折叠、父容器变化也能捕获
    if (typeof ResizeObserver !== 'undefined' && chartRef.value) {
      const observer = new ResizeObserver(() => resize())
      observer.observe(chartRef.value)
      resizeObserver = observer
    }
  }
  void fetchSettlements()
})

let resizeObserver: ResizeObserver | null = null

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  // 必须 dispose：ECharts 实例持有 canvas 与全局事件，不销毁会泄漏
  chart.value?.dispose()
  chart.value = null
})

// ---- 主题或颜色口径变化 → 重设样式（颜色写进了 option，不能只换数据）----
watch(
  () => [themeStore.isDark, props.colorScheme],
  () => render(),
)

// ---- 数据 / 周期变化 → 重新绘制 ----
watch([curve, curveColor], () => render())

/** 周期按钮 */
const rangeOptions: { key: AssetRange; label: string }[] = [
  { key: '1d', label: '1天' },
  { key: '1w', label: '1周' },
  { key: 'all', label: '全部' },
]

/** 当前周期内的区间跨度文案（给玩家一个「我在看多久」的锚点） */
const rangeHint = computed(() => {
  const span = ASSET_RANGE_MS[range.value]
  if (span === null) {
    return curve.value.hasData ? `共 ${settlements.value.length} 笔结算` : '暂无结算'
  }
  return `近 ${range.value === '1d' ? '24 小时' : '7 天'}：${curve.value.windowCount} 笔结算`
})
</script>

<template>
  <section class="flex flex-col rounded-card border border-border bg-bg-secondary">
    <!-- ================= 头部：标题 + 周期切换 ================= -->
    <header class="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-2">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">资金曲线</h3>
        <span class="text-[11px] text-text-disabled">{{ rangeHint }}</span>
      </div>

      <!-- 周期切换：三个分段按钮（需求：1天 / 1周 / 全部） -->
      <div class="flex overflow-hidden rounded-btn border border-border">
        <button
          v-for="option in rangeOptions"
          :key="option.key"
          type="button"
          class="px-2.5 py-1 text-[11px] transition-colors"
          :class="
            range === option.key
              ? 'bg-accent/15 font-medium text-accent'
              : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
          "
          :aria-pressed="range === option.key"
          @click="range = option.key"
        >
          {{ option.label }}
        </button>
      </div>
    </header>

    <!-- ================= 图表区 ================= -->
    <div class="relative shrink-0 px-1 pt-1">
      <div ref="chartRef" :style="{ height: `${height}px`, width: '100%' }" />

      <!-- 加载中 -->
      <div
        v-if="loading"
        class="absolute inset-0 flex items-center justify-center bg-bg-secondary/70"
      >
        <span class="text-caption text-text-secondary">加载曲线中…</span>
      </div>

      <!-- 错误 -->
      <div
        v-else-if="error"
        class="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-bg-secondary/70"
      >
        <span class="text-caption text-text-secondary">{{ error }}</span>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary hover:bg-bg-tertiary"
          @click="fetchSettlements"
        >
          重试
        </button>
      </div>

      <!-- 空状态 -->
      <div
        v-else-if="!curve.hasData"
        class="absolute inset-0 flex flex-col items-center justify-center gap-1 bg-bg-secondary/70"
      >
        <span class="text-lg">📉</span>
        <span class="text-caption text-text-secondary">暂无交易记录</span>
        <span class="text-[11px] text-text-disabled">平掉第一笔持仓后这里会出现曲线</span>
      </div>
    </div>

    <!-- ================= 重置说明（曲线只显示本轮） ================= -->
    <!--
      重置后曲线会“重新开始”，不解释的话玩家会以为数据丢了。
      这与盈利榜的归零是同一个判据（后端 stats_reset_at）。
    -->
    <p
      v-if="statsResetAtMs !== null"
      class="mx-3 mt-1 rounded-btn border border-border bg-bg-primary/50 px-2 py-1 text-[10px] leading-relaxed text-text-disabled"
    >
      你在 <span class="num-mono text-text-secondary">{{ formatDateTime(statsResetAtMs) }}</span>
      重置过账号，因此曲线与盈利榜<b>只统计此后的交易</b>（结算记录仍完整保留）。
    </p>

    <!-- ================= 偏差提示（诚实说明，见文件头） ================= -->
    <p
      v-if="showGapNotice"
      class="mx-3 mt-1 rounded-btn border border-warning/40 bg-warning/10 px-2 py-1 text-[10px] leading-relaxed text-warning"
    >
      曲线由结算单推导，<b>不含贷款、分红与导演调账</b>。
      账户真实余额比曲线
      <span class="num-mono">{{ curveGap !== null && curveGap > 0 ? '多' : '少' }}</span>
      <span class="num-mono">{{ formatMoney(Math.abs(curveGap ?? 0)) }}</span>
      （这部分来自结算单以外的资金变动）。
    </p>

    <!-- 截断提示：曲线左端不完整 -->
    <p
      v-if="truncated"
      class="mx-3 mt-1 text-[10px] leading-relaxed text-text-disabled"
    >
      仅显示最近 {{ PAGE_SIZE * MAX_PAGES }} 笔结算，更早的记录未计入曲线起点。
    </p>

    <!-- ================= 底部汇总（需求：初始资金 / 当前资金 / 收益率） ================= -->
    <footer
      v-if="showFooter"
      class="grid shrink-0 grid-cols-3 gap-px border-t border-border bg-border"
    >
      <div class="bg-bg-secondary px-3 py-2">
        <div class="text-[11px] text-text-secondary">初始资金</div>
        <div class="num-mono text-num-sm text-text-secondary">
          {{ formatMoney(initialBalance) }}
        </div>
      </div>
      <div class="bg-bg-secondary px-3 py-2">
        <div class="text-[11px] text-text-secondary">当前资金</div>
        <div
          class="num-mono text-num-sm"
          :class="isProfit ? 'text-up' : 'text-down'"
        >
          {{ realBalance === null ? '—' : formatMoney(realBalance) }}
        </div>
      </div>
      <div class="bg-bg-secondary px-3 py-2">
        <div class="text-[11px] text-text-secondary">收益率</div>
        <div class="num-mono text-num-sm" :class="isProfit ? 'text-up' : 'text-down'">
          <!-- rate 是小数比率（0.05 = +5%）；formatPercent 内部已 ×100，不要再乘 -->
          {{ rate === null ? '—' : formatPercent(rate) }}
        </div>
      </div>
    </footer>
  </section>
</template>

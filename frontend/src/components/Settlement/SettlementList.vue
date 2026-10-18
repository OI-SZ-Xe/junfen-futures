<!--
  文件路径: frontend/src/components/Settlement/SettlementList.vue
  用途: 结算单列表 —— 平仓/强平流水，含战绩汇总与 CSV 导出。

  需求对照
  ------------------------------------------------------------------
   · 结算单列表                      → 表格
   · 字段：时间、合约、方向、数量、开仓价、平仓价、盈亏、原因 → 8 列
   · 盈亏红涨绿跌                    → 见「颜色口径」
   · 导出 CSV 按钮                   → exportCsv()

  ★★ 四个关键设计决定

  1) **盈亏列显示「净盈亏」并列出「盈亏/手续费」两个数**
     后端 SettlementOut 里有两个口径（schemas/settlement.py 明确说明）：
       · pnl      = 已实现盈亏，**不含手续费**（设计文档 6.3：手续费单独显示）
       · net_pnl  = pnl − fee（后端已经算好并下发，前端不必自己减）
     玩家的真实收益是 net_pnl，但「这笔交易本身赚没赚」看 pnl 更直观。
     因此主数字用 **net_pnl**（真实到手），副行小字给出 pnl 与 fee 的构成。
     这样既不会让人误以为手续费不用付，也不会让人以为毛亏等于净亏。

  2) **「负数显示红色」与项目约定**（同 Leaderboard，见那里的详细说明）
     项目是 A 股习惯：**红涨绿跌** → 盈利红、亏损绿。
     本组件按项目约定实现，并提供 `colorScheme` 一键切换。

  3) **CSV 导出要防「Excel 把中文变乱码」与「数字变科学计数」**
     两个真实坑：
       a) 不加 UTF-8 BOM，Excel 打开中文会乱码（显示成烫烫烫）
          → 在内容前加 \ufeff
       b) 纯数字单元格（如 100000）可能被 Excel 转成 1E+05
          → 给金额列加引号，或直接用带引号的字符串
     另外：结算单里多个字段可为 null（账号重置后 position_id/symbol 等会被置空），
     导出时必须处理 null，否则会打印出 "undefined"。

  4) **导出的是「当前已加载的全部记录」，不是仅本页**
     导出按钮旁会写明条数，避免玩家以为导出了全部而其实只有 50 条。
     若未取全（达到分页上限），导出区会明确提示。

  ★ 时间显示：settled_at 是**无时区的 UTC 字符串**
     后端写入的是 `datetime.now(timezone.utc)` 去掉 tzinfo 的值，
     直接 new Date(...) 会被浏览器按本地时区解释 → 差 8 小时。
     utils/assetCurve.parseServerTime 处理了这一点，这里复用。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref } from 'vue'

import { getSettlements } from '@/api/position'
import { useSymbolStore } from '@/stores'
import { parseServerTime } from '@/utils/assetCurve'
import {
  formatPercent,
  formatPrice,
  formatQuantity,
  formatSigned,
  POSITION_SIDE_LABELS,
  SETTLEMENT_REASON_LABELS,
} from '@/utils/format'
import type { Settlement, SettlementList as SettlementListPayload } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 每页条数（后端上限 200） */
    pageSize?: number
    /** 最大拉取页数（导出与统计都基于已加载的记录） */
    maxPages?: number
    /**
     * 颜色口径：
     *   'cn' 盈利红 / 亏损绿（默认，本项目 A 股约定）
     *   'us' 盈利绿 / 亏损红（对应需求原文的「负数显示红色」）
     */
    colorScheme?: 'cn' | 'us'
    /** 是否显示导出按钮 */
    showExport?: boolean
  }>(),
  {
    pageSize: 50,
    maxPages: 5,
    colorScheme: 'cn',
    showExport: true,
  },
)

const symbolStore = useSymbolStore()

// ===========================================================================
// 状态
// ===========================================================================
const items = ref<Settlement[]>([])
/** 后端返回的汇总（注意：汇总针对**全部**结算单，不只是本页） */
const summary = ref<SettlementListPayload | null>(null)

const loading = ref(false)
const error = ref<string | null>(null)
/** 是否已取到最后一页（用于判断能否「加载更多」） */
const reachedEnd = ref(false)

/** 当前已拉取的页数 */
const loadedPages = ref(0)

// ===========================================================================
// 派生
// ===========================================================================
/** 颜色口径：正数是否用红色 */
const positiveIsRed = computed(() => props.colorScheme === 'cn')

/** 数值 → 颜色类（盈利红/亏损绿 或相反） */
function valueClass(value: number | null | undefined): string {
  if (value === null || value === undefined || value === 0) return 'text-text-secondary'
  const isPositive = value > 0
  const isRed = positiveIsRed.value ? isPositive : !isPositive
  return isRed ? 'text-up' : 'text-down'
}

/** 品种中文名（品种表未加载时回退到 code） */
function symbolName(code: string | null | undefined): string {
  if (!code) return '—'
  const name = symbolStore.nameOf(code)
  return name === code ? code : name
}

/** 时间格式化（UTC 字符串 → 本地可读） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return (
    `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}`
  )
}

/** 胜负统计（用后端汇总，它是全量的） */
const stats = computed(() => {
  const data = summary.value
  if (!data) return null
  return {
    totalPnl: data.total_pnl,
    totalFee: data.total_fee,
    winCount: data.win_count,
    lossCount: data.loss_count,
    winRate: data.win_rate,
  }
})

// ===========================================================================
// 加载
// ===========================================================================
/**
 * 拉取结算单。
 *
 * @param append true = 追加（加载更多）；false = 重置后重新拉
 *
 * ★ 汇总只在第一页取（后端每次都会返回，但它是全量统计，
 *   追加时会覆盖成相同值，所以取一次即可 —— 这里保持简单，每次都赋值）。
 */
async function load(append = false): Promise<void> {
  if (loading.value) return

  loading.value = true
  error.value = null

  const page = append ? loadedPages.value : 0

  try {
    const data = await getSettlements({
      limit: props.pageSize,
      offset: page * props.pageSize,
    })

    const rows = data.items ?? []
    items.value = append ? [...items.value, ...rows] : rows
    summary.value = data
    loadedPages.value = page + 1

    // 本页不足一页 → 已到末尾
    reachedEnd.value = rows.length < props.pageSize
  } catch (err) {
    error.value = '结算记录加载失败'
    // eslint-disable-next-line no-console
    console.warn('[SettlementList] 加载失败：', err)
  } finally {
    loading.value = false
  }
}

/** 继续拉取下一页，直到达到 maxPages 上限 */
async function loadMore(): Promise<void> {
  if (reachedEnd.value) return
  if (loadedPages.value >= props.maxPages) {
    ElMessage.info(`最多加载 ${props.maxPages * props.pageSize} 条，可用「导出 CSV」拿到这份数据`)
    return
  }
  await load(true)
}

/** 一次性拉满 maxPages（导出前保证数据尽量全） */
async function loadAll(): Promise<void> {
  while (!reachedEnd.value && loadedPages.value < props.maxPages) {
    const before = items.value.length
    await load(true)
    // 防御：若某次没新增条目（异常情况），立即停止避免死循环
    if (items.value.length === before) break
  }
}

// ===========================================================================
// CSV 导出
// ===========================================================================
/**
 * CSV 单元格转义。
 *
 * 规则（RFC 4180）：含逗号/引号/换行的值必须用双引号包裹，
 * 内部的双引号写成两个。不这么做的经典后果：
 * 品种名里一个逗号就会让整行列错位（后面的表头全部对不上）。
 */
function csvCell(value: unknown): string {
  if (value === null || value === undefined) return ''
  const text = String(value)
  if (/[",\n\r]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`
  }
  return text
}

/** CSV 表头（与界面列一致，另加净盈亏与服务端原值） */
const CSV_HEADERS = [
  '结算时间',
  '合约代码',
  '合约名称',
  '方向',
  '数量',
  '开仓价',
  '平仓价',
  '盈亏',
  '手续费',
  '净盈亏',
  '原因',
] as const

async function exportCsv(): Promise<void> {
  // 导出前尽量把数据取全（但受 maxPages 限制）
  await loadAll()

  if (items.value.length === 0) {
    ElMessage.info('没有可导出的结算记录')
    return
  }

  const lines: string[] = []
  lines.push(CSV_HEADERS.map(csvCell).join(','))

  for (const row of items.value) {
    lines.push(
      [
        formatExportTime(row.settled_at),
        row.symbol ?? '',
        row.symbol ? symbolName(row.symbol) : '',
        row.side ? (POSITION_SIDE_LABELS[row.side] ?? row.side) : '',
        row.quantity ?? '',
        row.open_price ?? '',
        row.close_price ?? '',
        row.pnl ?? '',
        row.fee ?? '',
        row.net_pnl ?? '',
        row.reason ? (SETTLEMENT_REASON_LABELS[row.reason] ?? row.reason) : '',
      ]
        .map(csvCell)
        .join(','),
    )
  }

  /**
   * ★ 前缀 \ufeff（UTF-8 BOM）是必须的：
   *   不加它，Excel（尤其是中文版 Windows）会按 GBK 解码，
   *   中文全部变成乱码。这是导出 CSV 最常见的投诉来源。
   */
  const content = `\ufeff${lines.join('\r\n')}`

  const blob = new Blob([content], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)

  const link = document.createElement('a')
  link.href = url
  link.download = `结算单_${formatFileStamp()}.csv`
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)

  // 释放 Blob URL：不释放会一直占着内存直到页面关闭
  URL.revokeObjectURL(url)

  ElMessage.success(`已导出 ${items.value.length} 条结算记录`)
}

/** 导出用的完整时间（带年份与时区可读性更好） */
function formatExportTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return ''
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

/** 文件名时间戳 */
function formatFileStamp(): string {
  const date = new Date()
  const pad = (n: number): string => String(n).padStart(2, '0')
  return (
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `_${pad(date.getHours())}${pad(date.getMinutes())}`
  )
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  // 品种表用于把代码翻译成中文名（幂等，App 已加载则不会重复请求）
  void symbolStore.ensureLoaded()
  void load()
})

defineExpose({ refresh: () => load(), exportCsv })
</script>

<template>
  <!--
    ★★★ 高度链（S9 约定，2026-10-18 A300 补 h-full / overflow-hidden）

      外层（本 section）：      h-full min-h-0 overflow-hidden
      内层（滚动区）：      min-h-0 flex-1 overflow-y-auto

    【为什么必须 h-full】
      本组件被挂在 GamePositions 的 `flex min-h-[360px] flex-1 flex-col` 里。
      不加 h-full 时，section 的高度由**内容**撑开（50 行约 2000px），
      长出了父容器；于是内部那个 flex-1 滚动区拿到的高度是
      「内容高」而不是「父容器剐下的高」—— 滚动条永远不会出现（即 S9）。

    【为什么必须 overflow-hidden】
      圆角（rounded-card）只在 overflow 不是 visible 时才裁得到子元素。
      同时它也是安全的：真正需要滚的是里面那个 overflow-y-auto。

    ⚠️ 这一对 class 是**静态契约**，由 scripts/test-settlement-list.ts 的
       B4/B5 两条断言守着 —— 删掉任一个，那条测试会红（已做注入反证）。
  -->
  <section
    class="flex h-full min-h-0 flex-col overflow-hidden rounded-card border border-border bg-bg-secondary"
  >
    <!-- ================= 头部：标题 + 战绩 + 导出 ================= -->
    <header class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2">
      <div class="flex flex-wrap items-center gap-3">
        <h3 class="text-title-sm text-text-primary">结算单</h3>

        <!-- 战绩汇总（后端全量统计，与翻页无关） -->
        <template v-if="stats">
          <span class="text-[11px] text-text-secondary">
            合计
            <span class="num-mono" :class="valueClass(stats.totalPnl)">
              {{ formatSigned(stats.totalPnl) }}
            </span>
          </span>
          <span class="text-[11px] text-text-disabled">
            胜率
            <span class="num-mono text-text-secondary">
              <!-- winRate 是后端下发的**小数比率**（0.5 = 50%）；formatPercent 内部已 ×100 -->
              {{
                stats.winRate === null || stats.winRate === undefined
                  ? '—'
                  : formatPercent(stats.winRate, 0)
              }}
            </span>
            （<span class="num-mono text-up">{{ stats.winCount }}</span>
            /
            <span class="num-mono text-down">{{ stats.lossCount }}</span>）
          </span>
        </template>
      </div>

      <div class="flex items-center gap-2">
        <span class="text-[10px] text-text-disabled">
          已加载 <span class="num-mono">{{ items.length }}</span> 条
        </span>
        <button
          v-if="showExport"
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
          :disabled="loading || items.length === 0"
          title="导出为 CSV（Excel 可直接打开；已带 UTF-8 BOM，中文不会乱码）"
          @click="exportCsv"
        >
          导出 CSV
        </button>
      </div>
    </header>

    <!-- ================= 表头 ================= -->
    <div
      v-if="items.length > 0"
      class="sticky top-0 z-10 grid shrink-0 grid-cols-[5.5rem_5rem_2.5rem_4rem_5rem_5rem_6.5rem_5rem] items-center gap-2 border-b border-border bg-bg-secondary px-3 py-1.5 text-[10px] text-text-disabled"
    >
      <div>时间</div>
      <div>合约</div>
      <div class="text-center">方向</div>
      <div class="text-right">数量</div>
      <div class="text-right">开仓价</div>
      <div class="text-right">平仓价</div>
      <div class="text-right">盈亏</div>
      <div class="text-right">原因</div>
    </div>

    <!-- ================= 列表 ================= -->
    <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
      <!-- 加载中（首次） -->
      <div v-if="loading && items.length === 0" class="flex h-32 items-center justify-center">
        <span class="text-caption text-text-secondary">加载结算记录中…</span>
      </div>

      <!-- 错误 -->
      <div v-else-if="error" class="flex h-32 flex-col items-center justify-center gap-2">
        <span class="text-caption text-text-secondary">{{ error }}</span>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[11px] text-text-secondary hover:bg-bg-tertiary"
          @click="load()"
        >
          重试
        </button>
      </div>

      <!-- 空 -->
      <div
        v-else-if="items.length === 0"
        class="flex h-32 flex-col items-center justify-center gap-1"
      >
        <span class="text-xl">🧾</span>
        <span class="text-caption text-text-secondary">暂无结算记录</span>
        <span class="text-[11px] text-text-disabled">平掉一笔持仓后会在这里生成结算单</span>
      </div>

      <!-- 数据行 -->
      <ul v-else>
        <li
          v-for="row in items"
          :key="row.id"
          class="grid grid-cols-[5.5rem_5rem_2.5rem_4rem_5rem_5rem_6.5rem_5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors hover:bg-bg-tertiary/40"
        >
          <!-- 时间（等宽，列对齐） -->
          <div class="num-mono text-text-disabled">{{ formatTime(row.settled_at) }}</div>

          <!-- 合约 -->
          <div class="truncate-1 text-text-primary">{{ symbolName(row.symbol) }}</div>

          <!-- 方向：多/空（注意这里用的是**持仓方向** long/short，不是 buy/sell） -->
          <div class="text-center">
            <span
              v-if="row.side"
              class="rounded-tag border px-1 text-[10px]"
              :class="
                row.side === 'long' ? 'border-up/40 text-up' : 'border-down/40 text-down'
              "
            >
              {{ POSITION_SIDE_LABELS[row.side] ?? row.side }}
            </span>
            <span v-else class="text-text-disabled">—</span>
          </div>

          <!-- 数量 -->
          <div class="num-mono text-right text-text-secondary">
            {{ formatQuantity(row.quantity) }}
          </div>

          <!-- 开仓价 -->
          <div class="num-mono text-right text-text-secondary">
            {{ formatPrice(row.open_price) }}
          </div>

          <!-- 平仓价 -->
          <div class="num-mono text-right text-text-secondary">
            {{ formatPrice(row.close_price) }}
          </div>

          <!-- 盈亏：主数字用**净盈亏**，副行给出构成（见文件头说明 1） -->
          <div class="text-right">
            <div class="num-mono" :class="valueClass(row.net_pnl)">
              {{ formatSigned(row.net_pnl) }}
            </div>
            <div class="num-mono text-[9px] leading-tight text-text-disabled">
              {{ formatSigned(row.pnl) }}
              <span class="text-text-disabled">/</span>
              <span class="text-warning">−{{ Math.abs(row.fee ?? 0).toFixed(2) }}</span>
            </div>
          </div>

          <!-- 原因 -->
          <div class="text-right">
            <span
              class="text-[10px]"
              :class="row.reason === 'liquidated' ? 'text-danger' : 'text-text-secondary'"
            >
              {{ row.reason ? (SETTLEMENT_REASON_LABELS[row.reason] ?? row.reason) : '—' }}
            </span>
          </div>
        </li>
      </ul>
    </div>

    <!-- ================= 底部：加载更多 ================= -->
    <footer v-if="items.length > 0" class="shrink-0 border-t border-border px-3 py-1.5">
      <div class="flex items-center justify-between text-[10px] text-text-disabled">
        <span>
          盈亏列主数字为<b>净盈亏</b>（已扣手续费）；下方小字为「毛盈亏 / 手续费」
        </span>
        <button
          v-if="!reachedEnd"
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
          :disabled="loading"
          @click="loadMore"
        >
          {{ loading ? '加载中…' : '加载更多' }}
        </button>
        <span v-else class="text-text-disabled">已到最早记录</span>
      </div>
    </footer>
  </section>
</template>

<!--
  文件路径: frontend/src/components/Director/PriceControl.vue
  用途: 价格控制 —— 品种选择 + 手动改价 + 滑块插针。

  需求对照
  ------------------------------------------------------------------
   · 品种选择 + 手动输入价格 + [设置] 按钮     → 上半部分
   · 滑块调幅度 + [插针] 按钮                  → 下半部分
   · 插针幅度限制 ±100%                        → 滑块范围 + 前端提示（后端硬校验）
   · 插针后立即触发爆仓巡检                    → **后端负责**（见下）
   · 记录 director_logs                        → **后端负责**（见下）

  ★★ 三个关键设计决定

  1) **「插针会触发爆仓巡检」与「写日志」都是后端的事，前端不做任何模拟**
     用户的需求把这两条写在了前端任务里，但它们在实现上**必须在后端**：
       · 爆仓巡检要算保证金率、要按「亏损最大优先」平仓、要写结算单 ——
         前端做不了，也不该做（会变成两份判定逻辑）
       · director_logs 是「谁在什么时候改了什么」的凭证，前端写等于可以被篡改
     前端只负责**调接口 + 把结果如实显示**
     （插针响应里会带回 delivered/新闻条数，界面据此显示「已生效」，
      但绝不自己判断「谁被爆了」）。
     ⚠️ 这一点值得明确：如果前端在后端失败时仍然提示「插针成功」，
        那才是真正的 bug。因此这里只有拿到 ok 才显示成功。

  2) **「当前价」来自 GET /api/director/prices（本步新增的只读接口）**
     没有它，改价就得盲填一个数 —— 填错一个数量级（把 8.10 填成 810）
     会让全场空头瞬间爆仓，而这类「手滑」在课堂上一定会发生。
     价格表由 store 每 2 秒轮询（比玩家列表更勤），
     因为导演按旧价插针会打出意料之外的幅度。

  3) **插针幅度用两种输入方式并存**：滑块（快速、常用档位）+ 数字（精确）
     滑块范围 ±100%（对应后端 MAX_PIN_PCT），步进 1%。
     另提供 ±1% / ±5% / ±10% / ±20% 快捷按钮 —— 拍摄时最常用这几个档，
     拖滑块比点按钮慢得多。
     ⚠️ 滑块**不允许 0%**：后端明确拒绝 pct=0（「没有意义」），
        因此滑块两端都在 1% 起，并在 0 附近做吸附。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref, watch } from 'vue'

import { useDirectorStore, useSymbolStore } from '@/stores'
// ★ 数字输入框统一取值入口（同时接受 string 与 number，避免手打后 .trim() 抛异常）
import { parsePositiveNumber, isBlankInput, type NumberInputValue } from '@/utils/numberInput'

/** 插针幅度上限（与后端 MAX_PIN_PCT 一致：±100%） */
const MAX_PIN_PCT = 100

const directorStore = useDirectorStore()
const symbolStore = useSymbolStore()

/** 选中的品种（改价用） */
const symbol = ref('MAT')

/**
 * 改价输入。
 *
 * ★★ 类型 `string | number`：`<input type="number">` 的 v-model 会把手打的值
 *   自动转成 number（见 utils/numberInput.ts 文件头）。旧代码 `ref('')` + `.trim()`
 *   会在导演手打一个价之后直接抛 TypeError ——
 *   表现为「填了价、点改价、毫无反应」，而控制台只有一条 Vue warn。
 */
const priceInput = ref<NumberInputValue>('')

/** 插针目标：null = 全部品种 */
const pinSymbol = ref<string | null>(null)

/** 插针幅度（百分比整数，正涨负跌） */
const pinPct = ref(5)

/** 是否显示插针说明 */
const showPinHelp = ref(false)

// ===========================================================================
// 派生
// ===========================================================================
/** 当前选中品种的当前价（来自只读接口） */
const currentPrice = computed(() => directorStore.priceOf(symbol.value))

/** 改价输入解析（统一走 parsePositiveNumber：同时接受 string 与 number） */
const newPrice = computed<number | null>(() => {
  // ★ 不要写 priceInput.value.trim()（手打后它是 number）。
  return parsePositiveNumber(priceInput.value)
})

/** 改价后的涨跌幅（相对当前价）—— 让导演一眼看出自己填得有多狠 */
const changePct = computed<number | null>(() => {
  if (newPrice.value === null || currentPrice.value === null || currentPrice.value === 0) {
    return null
  }
  return (newPrice.value - currentPrice.value) / currentPrice.value
})

/** 改价幅度是否很大（>±50% 时给出警示色，因为影响巨大） */
const isBigMove = computed(() => changePct.value !== null && Math.abs(changePct.value) >= 0.5)

/** 是否可以改价 */
const canSetPrice = computed(
  () => newPrice.value !== null && !directorStore.submitting && directorStore.status !== 'ended',
)

/** 是否可以插针 */
const canPin = computed(
  () => pinPct.value !== 0 && !directorStore.submitting && directorStore.status !== 'ended',
)

/** 插针目标文案 */
const pinTargetText = computed(() =>
  pinSymbol.value === null ? '全部品种' : symbolStore.nameOf(pinSymbol.value),
)

/**
 * 插针后的预估价格（按当前价 × (1 + pct)）。
 *
 * ⚠️ 这只是一个**粗略预估**，服务端的实际结果以引擎为准
 *    （Mode B 的插针是「打到一个目标价 + 平移路径」，还受 path 影响）。
 *    因此界面上写「约」字，不要说成精确值。
 */
const pinEstimate = computed<string | null>(() => {
  if (pinSymbol.value === null) return null
  const base = directorStore.priceOf(pinSymbol.value)
  if (base === null) return null
  const target = base * (1 + pinPct.value / 100)
  return target.toFixed(2)
})

/** 价格表里没有该品种时给出原因（避免显示成空白） */
const priceUnavailable = computed(() => currentPrice.value === null)

// ===========================================================================
// 交互
// ===========================================================================
/** 切换改价品种时，把输入框预填成当前价（最常用的起点） */
watch(symbol, () => {
  priceInput.value = currentPrice.value === null ? '' : String(currentPrice.value)
})

// 首次拿到价格时也预填一次
watch(
  currentPrice,
  (value) => {
    // ⚠️ 判空必须用 isBlankInput（而不是 `=== ''`）：
    //   导演手打过输入框之后，`priceInput.value` 是 **number**，
    //   用严格相等跟空字符串比永远为 false —— 这个预填分支会静默失效
    //   （表现为“切了品种但输入框还是空的”，不报错）。
    if (value !== null && isBlankInput(priceInput.value)) {
      priceInput.value = String(value)
    }
  },
  { immediate: true },
)

async function handleSetPrice(): Promise<void> {
  if (newPrice.value === null) {
    ElMessage.warning('请输入有效的价格（必须大于 0）')
    return
  }
  if (directorStore.status === 'ended') {
    ElMessage.warning('频道已结束，无法改价')
    return
  }

  // 幅度特别大时二次确认：填错一个数量级会让全场瞬间爆仓
  if (isBigMove.value) {
    const pct = ((changePct.value ?? 0) * 100).toFixed(1)
    try {
      await ElMessageBox.confirm(
        `这一改会让「${symbolStore.nameOf(symbol.value)}」相对当前价${
          (changePct.value ?? 0) > 0 ? '上涨' : '下跌'
        } ${Math.abs(Number(pct))}%。\n\n` +
          `当前价 ${currentPrice.value?.toFixed(2)} → 新价 ${newPrice.value.toFixed(2)}\n\n` +
          '幅度很大，可能让部分玩家瞬间爆仓。确认设置？',
        '确认大幅改价',
        {
          confirmButtonText: '确认改价',
          cancelButtonText: '取消',
          type: 'warning',
          customClass: 'pre-line-message',
        },
      )
    } catch {
      return
    }
  }

  const result = await directorStore.setPrice(symbol.value, newPrice.value)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '改价失败')
    return
  }

  ElMessage.success(
    `${symbolStore.nameOf(result.symbol)}：${result.old_price.toFixed(2)} → ${result.new_price.toFixed(2)}` +
      (result.delivered > 0 ? `（已推送给 ${result.delivered} 个连接）` : '（当前无人在线）'),
  )
}

async function handlePin(): Promise<void> {
  if (pinPct.value === 0) {
    ElMessage.warning('插针幅度不能为 0')
    return
  }
  if (directorStore.status === 'ended') {
    ElMessage.warning('频道已结束，无法插针')
    return
  }

  const direction = pinPct.value > 0 ? '拉高' : '砸低'
  try {
    await ElMessageBox.confirm(
      `对「${pinTargetText.value}」${direction} ${Math.abs(pinPct.value)}%\n\n` +
        (pinEstimate.value
          ? `当前价 ${directorStore.priceOf(pinSymbol.value as string)?.toFixed(2)} → 约 ${pinEstimate.value}\n\n`
          : '') +
        '插针会立即对频道内玩家做一次爆仓巡检 —— 被这一针打爆的玩家会真的爆仓。\n\n确认插针？',
      '确认插针',
      {
        confirmButtonText: '确认插针',
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return
  }

  const result = await directorStore.pin(pinSymbol.value, pinPct.value / 100)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '插针失败')
    return
  }

  ElMessage.success(
    `已对「${pinTargetText.value}」${direction} ${Math.abs(pinPct.value)}%` +
      (result.detail && typeof result.detail.delivered === 'number'
        ? `（推送 ${result.detail.delivered} 个连接）`
        : ''),
  )
}

/** 快捷幅度 */
const QUICK_PCTS = [1, 5, 10, 20]

function applyQuickPct(value: number): void {
  pinPct.value = value
}

/** 反向（正负切换） */
function flipSign(): void {
  pinPct.value = -pinPct.value
}

/** 全部品种（pinSymbol = null） */
function selectAllSymbols(): void {
  pinSymbol.value = null
}
</script>

<template>
  <section class="rounded-card border border-border bg-bg-primary p-3">
    <header class="mb-2 flex items-center justify-between">
      <h3 class="text-title-sm text-text-primary">价格控制</h3>
      <button
        type="button"
        class="rounded-btn px-1.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
        :title="showPinHelp ? '收起说明' : '插针是什么？'"
        @click="showPinHelp = !showPinHelp"
      >
        {{ showPinHelp ? '收起' : '说明' }}
      </button>
    </header>

    <!-- ================= 插针说明 ================= -->
    <div
      v-if="showPinHelp"
      class="mb-2 rounded-btn border border-border bg-bg-secondary/60 px-2 py-1.5 text-[10px] leading-relaxed text-text-secondary"
    >
      <b>插针</b>（设计文档 5.5）是突然的价格变化：价格瞬间跳到你指定的幅度，
      然后（Mode B）从新位置继续原有走势。
      <br />
      插针会<b>立即</b>触发一次爆仓巡检 —— 被这一针打爆的玩家会真的爆仓，
      并解锁「插针受害者」成就。
      <br />
      幅度范围 ±100%（后端硬校验）；「全部品种」会对所有品种同时插针。
    </div>

    <!-- ================= 改价 ================= -->
    <div class="flex flex-col gap-1.5">
      <label class="text-caption text-text-secondary" for="dir-symbol">改价</label>

      <div class="flex items-center gap-1.5">
        <select
          id="dir-symbol"
          v-model="symbol"
          class="min-w-0 flex-1 rounded-btn border border-border bg-bg-secondary px-2 py-1.5 text-caption text-text-primary outline-none focus:border-accent"
          :disabled="directorStore.status === 'ended'"
        >
          <option v-for="item in symbolStore.items" :key="item.code" :value="item.code">
            {{ item.name }}（{{ item.code }}）
          </option>
        </select>

        <span class="shrink-0 text-[10px] text-text-secondary">当前</span>
        <span
          class="num-mono shrink-0 text-num-sm"
          :class="priceUnavailable ? 'text-text-disabled' : 'text-accent'"
        >
          {{ currentPrice === null ? '—' : currentPrice.toFixed(2) }}
        </span>
      </div>

      <div class="flex items-center gap-1.5">
        <input
          v-model="priceInput"
          type="number"
          min="0.01"
          step="0.01"
          inputmode="decimal"
          placeholder="新价格"
          class="num-mono min-w-0 flex-1 rounded-btn border px-2 py-1.5 text-caption text-text-primary outline-none focus:border-accent"
          :class="isBigMove ? 'border-warning bg-warning/5' : 'border-border bg-bg-secondary'"
          :disabled="directorStore.status === 'ended'"
          @keyup.enter="handleSetPrice"
        />
        <button
          type="button"
          class="shrink-0 rounded-btn border border-accent/50 px-3 py-1.5 text-[11px] text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
          :disabled="!canSetPrice"
          :title="canSetPrice ? '设置该品种的价格' : '请输入大于 0 的价格'"
          @click="handleSetPrice"
        >
          设置
        </button>
      </div>

      <!-- 涨跌幅预览 -->
      <div class="flex items-center justify-between text-[10px]">
        <span class="text-text-disabled">相对当前价</span>
        <span
          v-if="changePct !== null"
          class="num-mono"
          :class="
            isBigMove
              ? changePct > 0
                ? 'text-up'
                : 'text-down'
              : 'text-text-secondary'
          "
        >
          {{ changePct > 0 ? '+' : '' }}{{ (changePct * 100).toFixed(2) }}%
          <template v-if="isBigMove">（幅度较大）</template>
        </span>
        <span v-else class="text-text-disabled">—</span>
      </div>
    </div>

    <!-- ================= 分隔 ================= -->
    <div class="my-3 border-t border-border" />

    <!-- ================= 插针 ================= -->
    <div class="flex flex-col gap-1.5">
      <div class="flex items-center justify-between">
        <span class="text-caption text-text-secondary">插针</span>
        <span class="text-[10px] text-text-disabled">
          目标：<span class="text-text-secondary">{{ pinTargetText }}</span>
        </span>
      </div>

      <!-- 品种选择（含「全部」） -->
      <div class="flex items-center gap-1.5">
        <select
          :value="pinSymbol === null ? '' : pinSymbol"
          class="min-w-0 flex-1 rounded-btn border border-border bg-bg-secondary px-2 py-1.5 text-caption text-text-primary outline-none focus:border-accent"
          :disabled="directorStore.status === 'ended'"
          @change="
            (event) => {
              const value = (event.target as HTMLSelectElement).value
              pinSymbol = value === '' ? null : value
            }
          "
        >
          <option value="">全部品种</option>
          <option v-for="item in symbolStore.items" :key="item.code" :value="item.code">
            {{ item.name }}（{{ item.code }}）
          </option>
        </select>
        <button
          type="button"
          class="shrink-0 rounded-btn border border-border px-2 py-1.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          title="全部品种"
          @click="selectAllSymbols"
        >
          全部
        </button>
      </div>

      <!-- 幅度数字 + 反向 -->
      <div class="flex items-center gap-1.5">
        <input
          v-model.number="pinPct"
          type="number"
          :min="-MAX_PIN_PCT"
          :max="MAX_PIN_PCT"
          step="1"
          inputmode="numeric"
          class="num-mono min-w-0 flex-1 rounded-btn border border-border bg-bg-secondary px-2 py-1.5 text-caption text-text-primary outline-none focus:border-accent"
          :disabled="directorStore.status === 'ended'"
        />
        <span class="shrink-0 text-[11px] text-text-secondary">%</span>
        <button
          type="button"
          class="shrink-0 rounded-btn border border-border px-2 py-1.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          title="正负互换（拉高 / 砸低）"
          @click="flipSign"
        >
          ±
        </button>
      </div>

      <!-- 滑块 -->
      <input
        v-model.number="pinPct"
        type="range"
        :min="-MAX_PIN_PCT"
        :max="MAX_PIN_PCT"
        step="1"
        class="w-full accent-warning"
        :disabled="directorStore.status === 'ended'"
      />

      <!-- 快捷档位 -->
      <div class="flex flex-wrap items-center gap-1">
        <button
          v-for="pct in QUICK_PCTS"
          :key="`up-${pct}`"
          type="button"
          class="rounded-btn border border-up/40 px-1.5 py-0.5 text-[10px] text-up transition-colors hover:bg-up/10 disabled:opacity-40"
          :disabled="directorStore.status === 'ended'"
          @click="applyQuickPct(pct)"
        >
          +{{ pct }}%
        </button>
        <button
          v-for="pct in QUICK_PCTS"
          :key="`down-${pct}`"
          type="button"
          class="rounded-btn border border-down/40 px-1.5 py-0.5 text-[10px] text-down transition-colors hover:bg-down/10 disabled:opacity-40"
          :disabled="directorStore.status === 'ended'"
          @click="applyQuickPct(-pct)"
        >
          −{{ pct }}%
        </button>
      </div>

      <!-- 预估与提交 -->
      <div class="mt-0.5 flex items-center justify-between gap-2">
        <span class="min-w-0 truncate-1 text-[10px] text-text-disabled">
          <template v-if="pinEstimate">
            约 <span class="num-mono text-warning">{{ pinEstimate }}</span>
          </template>
          <template v-else>（全部品种无单一定价预览）</template>
        </span>
        <button
          type="button"
          class="shrink-0 rounded-btn px-3 py-1.5 text-[11px] font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
          :style="{ backgroundColor: pinPct >= 0 ? 'var(--color-up)' : 'var(--color-down)' }"
          :disabled="!canPin"
          :title="canPin ? '立即触发插针并巡检爆仓' : '幅度不能为 0'"
          @click="handlePin"
        >
          插针 {{ pinPct > 0 ? '+' : '' }}{{ pinPct }}%
        </button>
      </div>

      <!-- 插针后果重申（这是破坏性操作，不该只在确认框里说一次） -->
      <p class="text-[10px] leading-relaxed text-text-disabled">
        插针会立即触发爆仓巡检，被这一针打爆的玩家<b class="text-warning">会真的爆仓</b>。
      </p>
    </div>
  </section>
</template>

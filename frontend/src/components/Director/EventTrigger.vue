<!--
  文件路径: frontend/src/components/Director/EventTrigger.vue
  用途: 事件触发 —— 5 个预设事件按钮 + 自定义事件（品种 / 方向 / 幅度）。

  需求对照
  ------------------------------------------------------------------
   · 预设事件按钮：小测、月考、期末、适应性考试、黑天鹅 → 见上排
   · 每个按钮点击后弹确认框                            → handlePreset()
   · 自定义事件：选择品种、方向、幅度                   → 见下排
   · 事件触发生成新闻并广播                            → **后端负责**

  ★★ 三个关键设计决定

  1) **「生成新闻并广播」是后端行为，前端不做也不该假装**
     事件的新闻文案由 `services/engine/news.generate_news()` 生成
     （8 个科目 × 5 种事件的玩梗文案），广播走 `broadcast_event` + `broadcast_news`。
     响应里会带回 `description` / `delivered_events` / `delivered_news`，
     前端**如实显示**这些数字 —— 这样导演能看出「事件发了，但没人在线」。
     ⚠️ 若前端在后端失败时仍提示「事件已触发」，那才是真正的 bug。

  2) **「幅度留空 = 按概率分布随机抽取」是最常用的用法，必须显眼**
     后端 `magnitude` 可选：不传则按事件类型的概率分布随机取。
     这是「导演只制造事件、不控制结果」的玩法 —— 比手填幅度更常用。
     因此自定义事件里的幅度输入框有一个明确的「留空 = 随机」说明，
     而不是让人以为必须填。

  3) **确认框里必须写出「会影响哪些品种」**
     事件是**不可逆**的全局冲击（一次月考可能让所有品种同时大跌）。
     只写「触发月考？」导演无法预期后果。
     预设事件默认影响**全部品种**，确认框里要写明这一点。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref } from 'vue'

import { useDirectorStore, useSymbolStore } from '@/stores'
import { EVENT_ICONS, EVENT_LABELS } from '@/utils/constants'
// ★ 数字输入框统一取值入口（同时接受 string 与 number）
import { isBlankInput, parseNumberInput, type NumberInputValue } from '@/utils/numberInput'
import type { DirectorEventType } from '@/api/director'

const directorStore = useDirectorStore()
const symbolStore = useSymbolStore()

// ===========================================================================
// 预设事件
// ===========================================================================
/** 预设事件顺序（与设计文档 7.3 一致） */
const PRESET_EVENTS: DirectorEventType[] = ['quiz', 'monthly', 'final', 'adaptive', 'black_swan']

/** 各事件的简短说明（帮助导演判断该用哪个） */
const EVENT_HINTS: Record<DirectorEventType, string> = {
  quiz: '小测：局部波动，影响较小',
  monthly: '月考：中等波动',
  final: '期末：较大波动，影响较广',
  adaptive: '适应性考试：波动方向常与预期相反',
  black_swan: '黑天鹅：极端冲击，可大幅改变走势',
}

/** 正在提交的事件（防重复点击） */
const pendingPreset = ref<DirectorEventType | null>(null)

async function handlePreset(eventType: DirectorEventType): Promise<void> {
  const label = EVENT_LABELS[eventType] ?? eventType

  try {
    await ElMessageBox.confirm(
      `触发「${label}」事件：\n\n` +
        `· 影响范围：**全部 11 个品种**\n` +
        `· 幅度：由系统按概率分布随机抽取\n` +
        `· 会生成对应的新闻并广播给频道内所有玩家\n\n` +
        `${EVENT_HINTS[eventType]}\n\n` +
        '事件会立刻改变行情，无法撤销。确认触发？',
      `确认触发：${label}`,
      {
        confirmButtonText: `触发${label}`,
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return // 取消
  }

  pendingPreset.value = eventType
  try {
    const result = await directorStore.triggerEvent(eventType)
    if (!result) {
      ElMessage.error(directorStore.lastError ?? '事件触发失败')
      return
    }
    ElMessage.success(
      `${label} 已触发：影响 ${result.symbols.length} 个品种` +
        (result.magnitude !== null && result.magnitude !== undefined
          ? `，幅度 ${(result.magnitude * 100).toFixed(2)}%`
          : '，幅度随机') +
        `（推送 ${result.delivered_events} 个连接 / ${result.delivered_news} 条新闻）`,
    )
  } finally {
    pendingPreset.value = null
  }
}

// ===========================================================================
// 自定义事件
// ===========================================================================
/** 自定义事件类型 */
const customType = ref<DirectorEventType>('quiz')
/** 自定义事件影响的品种（空数组 = 全部） */
const customSymbols = ref<string[]>([])
/**
 * 幅度（**允许留空 = 随机**）。
 *
 * ★★ 类型 `string | number`：`<input type="number">` 的 v-model 会把手打的值
 *   转成 number。旧代码 `ref('')` + `.trim()` → 导演手打幅度后
 *   `parsedMagnitude` / `magnitudeInvalid` 两个 computed 直接抛 TypeError，
 *   界面上就是「填了幅度、点触发、没反应」。
 */
const customMagnitude = ref<NumberInputValue>('')

/** 方向（仅当填了幅度时生效） */
const customDirection = ref<1 | -1>(1)

/** 解析幅度（留空返回 undefined = 让后端随机） */
const parsedMagnitude = computed<number | undefined>(() => {
  // ★ 判空与取值都走统一入口（手打后 ref 里是 number，用字符串方法会崩）
  if (isBlankInput(customMagnitude.value)) return undefined
  const value = parseNumberInput(customMagnitude.value)
  if (value === null || value === 0) return undefined
  return Math.abs(value) * customDirection.value
})

/** 幅度输入是否非法（填了但不是数字 / 是 0） */
const magnitudeInvalid = computed(() => {
  if (isBlankInput(customMagnitude.value)) return false
  const value = parseNumberInput(customMagnitude.value)
  return value === null || value === 0
})

/** 切换品种选择 */
function toggleSymbol(code: string): void {
  const set = new Set(customSymbols.value)
  if (set.has(code)) {
    set.delete(code)
  } else {
    set.add(code)
  }
  customSymbols.value = [...set]
}

/** 全选 / 全不选 */
function selectAllSymbols(): void {
  customSymbols.value = customSymbols.value.length === symbolStore.items.length
    ? []
    : symbolStore.items.map((item) => item.code)
}

/** 目标品种文案 */
const targetText = computed(() =>
  customSymbols.value.length === 0
    ? '全部 11 个品种'
    : customSymbols.value.map((code) => symbolStore.nameOf(code)).join('、'),
)

async function handleCustom(): Promise<void> {
  if (magnitudeInvalid.value) {
    ElMessage.warning('幅度必须是非 0 数字（或留空表示随机）')
    return
  }

  const label = EVENT_LABELS[customType.value] ?? customType.value
  const magnitudeText =
    parsedMagnitude.value === undefined
      ? '由系统按概率分布随机抽取'
      : `${(parsedMagnitude.value * 100).toFixed(2)}%（${customDirection.value > 0 ? '上涨' : '下跌'}）`

  try {
    await ElMessageBox.confirm(
      `触发自定义「${label}」事件：\n\n` +
        `· 影响品种：${targetText.value}\n` +
        `· 幅度：${magnitudeText}\n` +
        '· 会生成新闻并广播\n\n' +
        '事件会立刻改变行情，无法撤销。确认触发？',
      '确认触发自定义事件',
      {
        confirmButtonText: '确认触发',
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return
  }

  const result = await directorStore.triggerEvent(customType.value, {
    symbols: customSymbols.value.length > 0 ? customSymbols.value : undefined,
    magnitude: parsedMagnitude.value,
  })

  if (!result) {
    ElMessage.error(directorStore.lastError ?? '事件触发失败')
    return
  }

  ElMessage.success(
    `自定义事件已触发：影响 ${result.symbols.length} 个品种` +
      (result.magnitude !== null && result.magnitude !== undefined
        ? `，幅度 ${(result.magnitude * 100).toFixed(2)}%`
        : '，幅度随机'),
  )
}

/** 事件类型选项 */
const eventOptions = computed(() =>
  PRESET_EVENTS.map((key) => ({
    key,
    label: EVENT_LABELS[key] ?? key,
    icon: EVENT_ICONS[key] ?? '❓',
  })),
)
</script>

<template>
  <section class="rounded-card border border-border bg-bg-primary p-3">
    <header class="mb-2 flex items-center justify-between">
      <h3 class="text-title-sm text-text-primary">事件触发</h3>
      <span class="text-[10px] text-text-disabled">全部品种 · 幅度随机</span>
    </header>

    <!-- ================= 预设事件 ================= -->
    <div class="grid grid-cols-5 gap-1">
      <button
        v-for="item in eventOptions"
        :key="item.key"
        type="button"
        class="flex flex-col items-center gap-0.5 rounded-btn border border-border px-1 py-1.5 transition-colors hover:border-accent/50 hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="pendingPreset !== null || directorStore.submitting || directorStore.status === 'ended'"
        :title="EVENT_HINTS[item.key]"
        @click="handlePreset(item.key)"
      >
        <span class="text-caption leading-none">{{ item.icon }}</span>
        <span class="text-[10px] leading-tight text-text-secondary">
          {{ pendingPreset === item.key ? '…' : item.label }}
        </span>
      </button>
    </div>

    <p class="mt-1.5 text-[10px] leading-relaxed text-text-disabled">
      预设事件影响<b>全部品种</b>，幅度由系统随机抽取 ——
      适合「制造事件但不控制结果」的玩法。
    </p>

    <!-- ================= 分隔 ================= -->
    <div class="my-3 border-t border-border" />

    <!-- ================= 自定义事件 ================= -->
    <div class="flex flex-col gap-2">
      <span class="text-caption text-text-secondary">自定义事件</span>

      <!-- 类型 -->
      <select
        v-model="customType"
        class="w-full rounded-btn border border-border bg-bg-secondary px-2 py-1.5 text-caption text-text-primary outline-none focus:border-accent"
        :disabled="directorStore.status === 'ended'"
      >
        <option v-for="item in eventOptions" :key="item.key" :value="item.key">
          {{ item.icon }} {{ item.label }}
        </option>
      </select>

      <!-- 品种多选 -->
      <div class="flex flex-col gap-1">
        <div class="flex items-center justify-between">
          <span class="text-[10px] text-text-disabled">影响品种</span>
          <button
            type="button"
            class="rounded-btn px-1 text-[10px] text-accent hover:underline"
            :disabled="directorStore.status === 'ended'"
            @click="selectAllSymbols"
          >
            {{ customSymbols.length === symbolStore.items.length ? '全不选' : '全选' }}
          </button>
        </div>

        <div class="scrollbar-thin flex max-h-[86px] flex-wrap gap-1 overflow-y-auto">
          <button
            v-for="item in symbolStore.items"
            :key="item.code"
            type="button"
            class="rounded-btn border px-1.5 py-0.5 text-[10px] transition-colors disabled:opacity-40"
            :class="
              customSymbols.includes(item.code)
                ? 'border-accent/60 bg-accent/15 text-accent'
                : 'border-border text-text-secondary hover:bg-bg-tertiary'
            "
            :disabled="directorStore.status === 'ended'"
            @click="toggleSymbol(item.code)"
          >
            {{ item.name }}
          </button>
        </div>

        <span class="text-[10px] text-text-disabled">
          不选任何品种 = 影响{{ targetText }}
        </span>
      </div>

      <!-- 幅度 + 方向 -->
      <div class="flex flex-col gap-1">
        <div class="flex items-center gap-1.5">
          <input
            v-model="customMagnitude"
            type="number"
            min="0"
            step="0.5"
            inputmode="decimal"
            placeholder="幅度（留空 = 随机）"
            class="num-mono min-w-0 flex-1 rounded-btn border px-2 py-1.5 text-[11px] text-text-primary outline-none focus:border-accent"
            :class="magnitudeInvalid ? 'border-danger bg-danger/5' : 'border-border bg-bg-secondary'"
            :disabled="directorStore.status === 'ended'"
          />
          <span class="shrink-0 text-[11px] text-text-secondary">%</span>

          <!-- 方向切换（只在填了幅度时有意义） -->
          <div class="flex shrink-0 overflow-hidden rounded-btn border border-border">
            <button
              type="button"
              class="px-2 py-1.5 text-[10px] transition-colors"
              :class="customDirection === 1 ? 'bg-up/15 text-up' : 'text-text-secondary hover:bg-bg-tertiary'"
              :disabled="directorStore.status === 'ended'"
              @click="customDirection = 1"
            >
              涨
            </button>
            <button
              type="button"
              class="px-2 py-1.5 text-[10px] transition-colors"
              :class="customDirection === -1 ? 'bg-down/15 text-down' : 'text-text-secondary hover:bg-bg-tertiary'"
              :disabled="directorStore.status === 'ended'"
              @click="customDirection = -1"
            >
              跌
            </button>
          </div>
        </div>

        <span class="text-[10px] leading-relaxed" :class="magnitudeInvalid ? 'text-danger' : 'text-text-disabled'">
          <template v-if="magnitudeInvalid">幅度必须是非 0 数字</template>
          <template v-else-if="parsedMagnitude !== undefined">
            将按 <span class="num-mono text-text-secondary">{{ (parsedMagnitude * 100).toFixed(2) }}%</span> 触发
          </template>
          <template v-else>留空则按事件类型的概率分布随机抽取（推荐）</template>
        </span>
      </div>

      <!-- 提交 -->
      <button
        type="button"
        class="rounded-btn border border-warning/50 px-3 py-1.5 text-[11px] text-warning transition-colors hover:bg-warning/10 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="directorStore.submitting || directorStore.status === 'ended' || magnitudeInvalid"
        @click="handleCustom"
      >
        触发自定义事件
      </button>

      <p
        v-if="directorStore.status === 'ended'"
        class="text-[10px] text-text-disabled"
      >
        频道已结束，无法触发事件。
      </p>
    </div>
  </section>
</template>

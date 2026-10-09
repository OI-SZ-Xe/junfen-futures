<!--
  文件路径: frontend/src/components/OrderPanel/LeverageSlider.vue
  用途: 杠杆滑动条 —— 独立组件，显示当前倍数与纯资金分级提示。

  需求对照
  ------------------------------------------------------------------
   · Props: modelValue, maxLeverage          → 已实现（另加 minLeverage 等可选）
   · Emits: update:modelValue                → 已实现
   · 显示当前倍数（如 "10x"）                  → 滑块右侧大字 + 等宽字体
   · 显示分级提示（"当前纯资金：50000，可用杠杆 0-100"） → 下方提示行

  ★ 为什么上限必须由外部传入，本组件绝不自己算
     杠杆上限 = f(纯资金)，而纯资金需要跨账户/贷款/持仓计算，
     且「按档位分级」是一条**后端有单测覆盖的业务规则**。
     前端若自己算一遍，就会变成两份真源 ——
     一旦后端调了门槛（比如把 10 万改成 8 万），前端还在用旧门槛，
     玩家会看到「滑块允许 500 倍但下单被拒」这种无法解释的现象。
     因此本组件只做三件事：展示值、夹取值、上报值。

  ★ 为什么用 el-slider 而不是原生 input[type=range]
     Element Plus 的滑块自带键盘操作（方向键微调，对手动调杠杆很实用）、
     无障碍属性、以及跟随主题的样式。而它是**按需引入**的
     （unplugin-vue-components 自动处理 import），不会把整包拖进产物。
-->

<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { formatCompact } from '@/utils/format'

// ===========================================================================
// Props / Emits
// ===========================================================================
const props = withDefaults(
  defineProps<{
    /** 当前杠杆倍数（v-model） */
    modelValue: number
    /** 当前允许的最大杠杆（由后端 rules 提供） */
    maxLeverage: number
    /** 最小杠杆（恒为 0） */
    minLeverage?: number
    /** 纯资金（用于分级提示；不传则不显示该行） */
    pureCapital?: number | null
    /** 完整档位表，用于显示「下一档还差多少」 */
    tiers?: { threshold: number; max_leverage: number }[]
    /** 0 倍对应的有效杠杆（= 1，即全额保证金） */
    zeroEffective?: number
    /** 是否禁用（提交中） */
    disabled?: boolean
  }>(),
  {
    minLeverage: 0,
    pureCapital: null,
    tiers: () => [],
    zeroEffective: 1,
    disabled: false,
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: number): void
}>()

// ===========================================================================
// 状态
// ===========================================================================
/** el-input-number 需要非 null 的绑定值 */
const localValue = ref(props.modelValue)

// ===========================================================================
// 派生
// ===========================================================================
/**
 * 滑块的安全上限。
 *
 * ★ 必须保证 ≥ 1：el-slider 在 max === min 时（例如上限是 0 的极端情况）
 *   会出现除零 / 拖不动的表现。这里兜到 1 与 el-slider 的 min 对齐，
 *   保证组件始终可用（真正的上限校验由后端负责）。
 */
const safeMax = computed(() => Math.max(1, Math.floor(props.maxLeverage)))
const safeMin = computed(() => Math.max(0, Math.floor(props.minLeverage)))

/** 滑块百分比（用于给轨道上色，让玩家一眼看出「离上限还有多远」） */
const percent = computed(() => {
  const span = safeMax.value - safeMin.value
  if (span <= 0) return 0
  return Math.round(((localValue.value - safeMin.value) / span) * 100)
})

/**
 * 杠杆档位的「危险程度」——用于颜色提示。
 *
 * 这不只是装饰：高杠杆在本游戏里意味着极小的爆仓缓冲
 * （爆仓线是保证金率 0.5%），颜色能让玩家**在点下去之前**意识到风险。
 *   低（≤ 10x）：安全  · 中（≤ 100x）：注意  · 高（> 100x）：危险
 */
const riskLevel = computed<'low' | 'medium' | 'high'>(() => {
  const value = localValue.value
  if (value <= 10) return 'low'
  if (value <= 100) return 'medium'
  return 'high'
})

const riskColor = computed(() => {
  // ⚠️ 变量名必须带 `color-` 前缀：项目里不存在 `--up` / `--warning`。
  //    写错不会报错 —— CSS 会直接忽略这条声明，
  //    表现是「颜色变回继承色」而不是崩溃（属于 docs/09 那类静默失效）。
  switch (riskLevel.value) {
    case 'low':
      return { color: 'var(--color-down)', text: '低杠杆' }
    case 'medium':
      return { color: 'var(--color-warning)', text: '中等杠杆' }
    default:
      return { color: 'var(--color-up)', text: '高杠杆' }
  }
})

/** 当前倍数的展示文本（0 显示为「0x 全额」，比单纯的 0 更清楚） */
const leverageText = computed(() =>
  localValue.value === 0 ? '0x（全额）' : `${localValue.value}x`,
)

/**
 * 距离下一档还差多少纯资金。
 *
 * 这是本游戏的一个正反馈点：让玩家知道「再赚 4 万就能开到 1000 倍」。
 * 档位表按纯资金从高到低排列，找第一个门槛高于当前纯资金的档位即可。
 */
const nextTier = computed<{ need: number; max: number } | null>(() => {
  const pure = props.pureCapital
  if (pure === null || pure === undefined || props.tiers.length === 0) return null

  for (const tier of props.tiers) {
    if (tier.threshold > pure) {
      return { need: tier.threshold - pure, max: tier.max_leverage }
    }
  }
  return null // 已在最高档
})

// ===========================================================================
// 同步与夹取
// ===========================================================================
/**
 * 把值夹取到合法区间。
 *
 * ★ 为什么要夹取而不是信任外部传入：见文件头说明。
 *   典型场景：玩家在 500 倍档位下了一单，手续费让纯资金跌到 10 万以下，
 *   上限变成 100 —— 此时 modelValue 可能还是 500，必须夹回 100。
 */
function clamp(value: number): number {
  const floor = Math.floor(Number.isFinite(value) ? value : 0)
  return Math.max(safeMin.value, Math.min(floor, safeMax.value))
}

/**
 * 本地值变化 → 夹取后上报。
 *
 * ⚠️ 参数类型为什么要收得这么宽（number | number[] | undefined）：
 *    同一个函数同时接在两种组件上，而两者的事件签名不同：
 *      · el-slider       的 input 事件 → number | number[]（范围滑块时是数组）
 *      · el-input-number 的 change 事件 → (cur: number | undefined, prev: number | undefined)
 *    若只声明 `number | number[]`，vue-tsc 会报 TS2322
 *    （value 与 cur 不兼容），因为 undefined 不在联合类型里。
 *    这是真实类型错误，不是噪声 —— 清空输入框时 el-input-number
 *    确实会传出 undefined。
 */
function handleChange(value: number | number[] | undefined): void {
  const raw = Array.isArray(value) ? (value[0] ?? 0) : (value ?? 0)
  const next = clamp(raw)
  localValue.value = next
  emit('update:modelValue', next)
}

// ---- 外部值变化：同步到本地并夹取 ----
watch(
  () => props.modelValue,
  (next) => {
    const clamped = clamp(next)
    localValue.value = clamped
    // 若外部的值本身越界（如上限刚变小），**主动上报夹取后的值**，
    // 否则父子状态会不一致（父组件仍以为杠杆是 500，提交时被后端拒绝）
    if (clamped !== next) {
      emit('update:modelValue', clamped)
    }
  },
  { immediate: true },
)

// ---- 上限变化：重新夹取 ----
// 这是「上限降到 100 而滑块还停在 500」这个真实场景的修复点。
watch(safeMax, () => {
  const clamped = clamp(localValue.value)
  if (clamped !== localValue.value) {
    localValue.value = clamped
    emit('update:modelValue', clamped)
  }
})

/** 快捷档位（校园场景下大家最常用的几个倍数，省得拖） */
const QUICK_VALUES = [0, 10, 50, 100] as const

function applyQuick(value: number): void {
  // 快捷值可能超过当前上限（如上限 100 时点 500），夹取后仍然可用
  handleChange(Math.min(value, safeMax.value))
}
</script>

<template>
  <div class="flex flex-col gap-1.5">
    <!-- ---------- 标题行：标签 + 当前倍数 ---------- -->
    <div class="flex items-center justify-between">
      <span class="flex items-center gap-1.5 text-caption text-text-secondary">
        <span>杠杆</span>
        <!-- 档位上限说明：把「为什么最多只能这么多」讲清楚 -->
        <span class="text-[10px] text-text-disabled">
          （当前上限 <span class="num-mono">{{ safeMax }}</span> 倍）
        </span>
      </span>

      <!-- 当前倍数：等宽 + 风险染色（需求指定「显示当前倍数（如 10x）」） -->
      <span
        class="num-mono text-title-sm"
        :style="{ color: riskColor.color }"
        :title="riskColor.text"
      >
        {{ leverageText }}
      </span>
    </div>

    <!-- ---------- 滑块 ---------- -->
    <el-slider
      :model-value="localValue"
      :min="safeMin"
      :max="safeMax"
      :step="1"
      :disabled="disabled"
      :show-tooltip="true"
      :format-tooltip="(value: number) => (value === 0 ? '0x（全额）' : `${value}x`)"
      :style="{ '--el-slider-main-bg-color': riskColor.color }"
      @input="handleChange"
    />

    <!-- ---------- 快捷档位 ---------- -->
    <div class="flex items-center gap-1">
      <button
        v-for="value in QUICK_VALUES"
        :key="value"
        type="button"
        class="rounded-btn border px-1.5 py-0.5 text-[11px] transition-colors disabled:cursor-not-allowed disabled:opacity-40"
        :class="
          localValue === value
            ? 'border-accent/60 bg-accent/15 text-accent'
            : 'border-border text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :disabled="disabled || value > safeMax"
        @click="applyQuick(value)"
      >
        {{ value === 0 ? '全额' : `${value}x` }}
      </button>

      <!-- 精确输入：拖动条在 0~1000 的跨度上很难定到 512 这种数 -->
      <el-input-number
        v-model="localValue"
        :min="safeMin"
        :max="safeMax"
        :step="1"
        :disabled="disabled"
        controls-position="right"
        size="small"
        class="ml-auto w-24"
        @change="handleChange"
      />
    </div>

    <!-- ---------- 分级提示（需求指定的文案）---------- -->
    <p class="text-[11px] leading-relaxed text-text-disabled">
      <template v-if="pureCapital !== null && pureCapital !== undefined">
        当前纯资金：<span class="num-mono text-text-secondary">{{ formatCompact(pureCapital) }}</span>
        ，可用杠杆
        <span class="num-mono text-text-secondary">{{ safeMin }}-{{ safeMax }}</span> 倍
        （<span class="num-mono">{{ percent }}%</span>）
      </template>
      <template v-else> 正在读取账户纯资金… </template>
    </p>

    <!-- 下一档进度：把「再赚多少能开更高杠杆」说清楚 -->
    <p v-if="nextTier" class="text-[11px] text-text-disabled">
      再增加
      <span class="num-mono text-accent">{{ formatCompact(nextTier.need) }}</span>
      纯资金即可解锁最高
      <span class="num-mono text-accent">{{ nextTier.max }}</span> 倍
    </p>
    <p v-else-if="pureCapital !== null && pureCapital !== undefined" class="text-[11px] text-text-disabled">
      已达最高杠杆档位
    </p>
  </div>
</template>

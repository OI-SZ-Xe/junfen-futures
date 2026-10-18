<!--
  文件路径: frontend/src/views/Strategy/StrategyConfig.vue
  用途: 策略配置页 —— 参数表单 + 初始入金 + 创建（需二次密码）。

  ★ 为什么"配置"要单独一页，而不是在市场卡片上直接填
    参数有 3~4 个滑条 + 一个入金输入 + 一个"可运行多久"的预估。
    塞进卡片会让三张卡片都不一样高，而且手机上滑条太窄点不准。

  ★★ 参数范围**不是前端写死的**（见 types/strategy.ts 的说明）
    所有 min/max/default/step 都来自后端 `/api/strategy/market` 的 params_meta。
    前端写死会同时产生两种故障：前端放过、后端拒绝（玩家不知道为什么），
    以及前端拦死、后端放宽（新范围玩家填不到）。

  ★ 入金门槛：后端要求池子 ≥ 单次算力 × 2 才能启动；
    本页按需求建议**至少 ×10**（够跑 10 分钟），并在按钮上直接说明。
-->

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import PasswordConfirm from '@/components/Strategy/PasswordConfirm.vue'
import { useStrategyStore } from '@/stores'
import type { StrategyMarketItem, StrategyParamMeta } from '@/types/strategy'
import { formatMoney } from '@/utils/format'
import { paramLabel } from '@/utils/strategyLabels'

const route = useRoute()
const router = useRouter()
const store = useStrategyStore()

/** 从 query 取的策略代码（市场页跳转时带上） */
const code = computed(() => String(route.query.code ?? ''))

/** 当前策略的元信息（从 store 的市场列表里找） */
const item = computed<StrategyMarketItem | null>(
  () => store.market.find((entry) => entry.code === code.value) ?? null,
)

/** 表单值：key → 数值 */
const form = ref<Record<string, number>>({})
/** 初始入金 */
const initialDeposit = ref<number>(10000)
/** 是否打开密码框 */
const asking = ref(false)

/**
 * 初始化表单：用后端下发的 default 填。
 *
 * ★ 用 watch + immediate 而不是 onMounted：
 *   市场列表是异步拉的，onMounted 时可能还没到（item 为 null）——
 *   那样表单会全是空值，玩家以为这些参数"没有默认值"。
 */
watch(
  item,
  (value) => {
    if (!value) return
    const next: Record<string, number> = {}
    for (const meta of value.params_meta) {
      next[meta.key] = Number(meta.default)
    }
    // 只在表单**还空着**时填，避免覆盖玩家已经调过的值
    if (Object.keys(form.value).length === 0) {
      form.value = next
      // 初始入金默认给"够跑 10 分钟"的量（与后端建议的 ×10 一致）
      initialDeposit.value = Math.max(100, value.cost_per_call * 10)
    }
  },
  { immediate: true },
)

onMounted(() => {
  // 没带 code（或直接输 URL）→ 回市场页，避免停在一个没有数据的表单上
  if (!code.value) {
    void router.replace({ name: 'strategy' })
    return
  }
  if (store.market.length === 0) void store.fetchMarket()
})

/** 入金能跑多久（分钟） */
const runMinutes = computed<number>(() => {
  if (!item.value || item.value.cost_per_call <= 0) return 0
  return Math.floor(initialDeposit.value / item.value.cost_per_call)
})

/** 入金是否达到后端启动门槛（单次算力 × 2） */
const depositEnough = computed<boolean>(() => {
  if (!item.value) return false
  return initialDeposit.value >= item.value.cost_per_call * 2
})

/** 参数是否就绪（所有 key 都填了数字） */
const paramsReady = computed<boolean>(() => {
  if (!item.value) return false
  return item.value.params_meta.every((meta) => {
    const value = form.value[meta.key]
    return typeof value === 'number' && Number.isFinite(value)
  })
})

const canSubmit = computed(
  () => Boolean(item.value) && paramsReady.value && depositEnough.value,
)

/** 参数控件的 step / min / max（全部来自后端元信息） */
function metaOf(meta: StrategyParamMeta) {
  return { min: meta.min, max: meta.max, step: meta.step }
}

/** 格式化参数值（int 型显示整数，float 型保留合适位数） */
function displayValue(meta: StrategyParamMeta): string {
  const value = form.value[meta.key]
  if (typeof value !== 'number') return '—'
  if (meta.kind === 'int') return String(Math.round(value))
  // 步长 0.001 这类需要 3 位（波动过滤阈值），其余 1~2 位够
  const digits = meta.step < 0.01 ? 3 : meta.step < 0.1 ? 2 : 1
  return value.toFixed(digits).replace(/\.?0+$/, '') || '0'
}

/** 提交（先弹密码） */
function askCreate(): void {
  if (!canSubmit.value) return
  store.clearError()
  asking.value = true
}

/** 密码确认 → 真正创建 */
async function confirmCreate(password: string): Promise<void> {
  if (!item.value) return
  const id = await store.create(item.value.code, { ...form.value }, password)
  if (id === null) return
  asking.value = false
  // 创建成功 → 直接进运行面板（那里可以入金与启动）
  void router.push({ name: 'strategy-panel', params: { id: String(id) } })
}
</script>

<template>
    <!--
    ★ 根容器必须自带 h-full + overflow-y-auto（2026-10-18，A301）
      本页与 StrategyPanel 是同一批写的，一起漏了 —— 全项目 26 个页面里
      **只有这 3 个**没有 h-full/overflow，其余 23 个都有。
      后果：页面被挂在 App.vue 的 <main class="... overflow-hidden"> 里，
      内容超过可视区就被**直接剪掉**，且没有滚动条、不报错。
  -->
  <div class="scrollbar-thin mx-auto h-full w-full overflow-y-auto px-3 py-4 desktop:px-6">
    <!-- ================= 返回 ================= -->
    <button
      type="button"
      class="mb-3 text-body text-accent hover:underline"
      @click="router.push({ name: 'strategy' })"
    >
      ← 返回策略市场
    </button>

    <div v-if="!item" class="py-10 text-center text-body text-text-secondary">
      正在加载策略信息…
    </div>

    <template v-else>
      <!-- ================= 标题 ================= -->
      <header class="mb-4">
        <div class="flex items-center gap-2">
          <h1 class="text-title-lg text-text-primary">{{ item.name }}</h1>
          <span
            class="rounded-tag border border-accent/40 px-1.5 py-0.5 text-[11px] text-accent"
          >
            {{ item.tier }}
          </span>
        </div>
        <p class="mt-1 text-body text-text-secondary">
          配置参数并投入算力点。启动后 AI 每分钟分析一次行情。
        </p>
      </header>

      <!-- ================= 错误 ================= -->
      <div
        v-if="store.error && !asking"
        class="mb-3 rounded-card border border-danger/40 bg-danger/10 px-3 py-2 text-body text-danger"
      >
        {{ store.error }}
      </div>

      <!-- ================= 参数 ================= -->
      <section class="mb-4 rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-3 text-title-sm text-text-primary">参数</h2>

        <div v-for="meta in item.params_meta" :key="meta.key" class="mb-4 last:mb-0">
          <div class="mb-1 flex items-baseline justify-between">
            <label :for="`param-${meta.key}`" class="text-body text-text-primary">
              {{ paramLabel(meta.key, meta.label) }}
              <span v-if="meta.unit" class="text-caption text-text-secondary">
                （{{ meta.unit }}）
              </span>
            </label>
            <span class="num-mono text-num-sm text-accent">
              {{ displayValue(meta) }}
            </span>
          </div>

          <!--
            用原生 range 而不是 el-slider：
            · 手机端原生滑块的触摸目标由系统保证，不必自己调 44px；
            · 少一个组件依赖，样式也能直接用项目令牌。
          -->
          <input
            :id="`param-${meta.key}`"
            v-model.number="form[meta.key]"
            type="range"
            class="w-full accent-[var(--color-accent)]"
            :min="metaOf(meta).min"
            :max="metaOf(meta).max"
            :step="metaOf(meta).step"
            :aria-label="paramLabel(meta.key, meta.label)"
          />
          <div class="flex justify-between text-[11px] text-text-disabled">
            <span class="num-mono">{{ meta.min }}</span>
            <span class="num-mono">{{ meta.max }}</span>
          </div>
        </div>
      </section>

      <!-- ================= 初始入金 ================= -->
      <section class="mb-4 rounded-card border border-border bg-bg-secondary p-4">
        <h2 class="mb-1 text-title-sm text-text-primary">初始入金（算力点）</h2>
        <p class="mb-3 text-caption text-text-secondary">
          1 点 = 1 币，从主账户转入策略池。池子的钱与手动仓完全隔离。
        </p>

        <input
          v-model.number="initialDeposit"
          type="number"
          min="0"
          step="100"
          class="num-mono w-full rounded-input border border-border bg-bg-primary px-3 py-2 text-body text-text-primary outline-none focus:border-accent"
          data-testid="strategy-initial-deposit"
        />

        <p class="mt-2 text-caption text-text-secondary">
          当前入金约可运行
          <span class="num-mono text-text-primary">{{ runMinutes }}</span>
          分钟（单次算力 {{ formatMoney(item.cost_per_call) }} 点/分钟）。
        </p>
        <p
          v-if="!depositEnough"
          class="mt-1 text-caption text-warning"
          data-testid="strategy-deposit-warning"
        >
          启动至少需要
          {{ formatMoney(item.cost_per_call * 2) }} 点（单次算力的 2 倍），当前不足。
        </p>
      </section>

      <!-- ================= 提交 ================= -->
      <p class="mb-2 text-caption text-text-disabled">
        启动后 AI 每分钟消耗 {{ formatMoney(item.cost_per_call) }} 点算力。
        算力耗尽会自动暂停。
      </p>

      <button
        type="button"
        class="min-h-touch w-full rounded-btn bg-accent px-3 text-body font-medium text-white transition-opacity disabled:opacity-50"
        :disabled="!canSubmit || store.pendingAction !== null"
        data-testid="strategy-create-submit"
        @click="askCreate"
      >
        创建策略
      </button>
    </template>

    <!-- ================= 密码确认 ================= -->
    <PasswordConfirm
      :model-value="asking"
      title="确认创建策略"
      :description="
        item
          ? `将创建 ${item.name}，并在下一步入金后启动。`
          : ''
      "
      confirm-text="创建"
      :loading="store.pendingAction === 'create'"
      :error="store.error"
      @update:model-value="(open: boolean) => { if (!open) asking = false }"
      @confirm="confirmCreate"
    />
  </div>
</template>

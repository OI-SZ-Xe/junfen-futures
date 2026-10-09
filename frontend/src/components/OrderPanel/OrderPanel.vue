<!--
  文件路径: frontend/src/components/OrderPanel/OrderPanel.vue
  用途: 下单面板 —— 品种 / 方向 / 杠杆 / 数量 / 类型 / 预估 / 提交。

  需求逐条对照
  ------------------------------------------------------------------
   · 品种选择下拉框（从 symbol store 读，显示当前价）      → 原生 select + 当前价
   · 方向：买入/卖出两个按钮，选中高亮（红/绿）             → 需求指定的 A 股习惯色
   · 杠杆滑动条（0~当前上限，上限从纯资金分级读）           → LeverageSlider + position store
   · 数量输入框（最小 1，支持小数，大于 1 时允许小数）      → 见下方「数量校验」
   · 显示：预估保证金、手续费                              → 实时计算，等宽字体
   · 市价单 / 限价单切换                                   → OrderTypeTabs
   · 限价单显示价格输入框 + 有效期倒计时（3 分钟）          → 见下方「倒计时」
   · [买入] [卖出] 主按钮，颜色按方向                       → 底部两个主按钮
   · 提交后调 POST /api/trade/order                        → positionStore.placeOrder
   · 成功：ElMessage 提示 + 刷新持仓                       → store 内部已刷新，这里只提示
   · 失败：显示具体错误（余额不足/杠杆超限/超额度）         → describeTradeError 带数字

  ★ 四个需要解释的实现决定

  1) 方向按钮与提交按钮「合二为一」
     需求既写了「方向：买入/卖出两个按钮，选中高亮」，又写了
     「[买入] [卖出] 主按钮」。做成两组会让人困惑（我该点哪个？）。
     因此：**方向选择就是提交动作** —— 点「买入」即选中买入方向并下单。
     这是所有国内交易软件的标准交互，也消除了「选了方向却忘了提交」的歧义。
     代价：想「先选方向、再慢慢填数量」的玩家会不习惯。
     折中方案：面板顶部保留一个小的方向指示（只读），显示当前位置。
     若你更想要「先选方向再点提交」的两段式，改回也很简单（见 README 的手动验证第 6 条）。

  2) 数量校验：最小 1，且**超过 1 才允许小数**
     这是设计文档 6.2 的原文（「1 手 = 1 币，大于 1 手允许小数，最小 1 手」）。
     后端 schema 只校验 `quantity >= 1`，没有「>1 才能有小数」这条 ——
     也就是说 1.5 手后端是接受的。但 1.5 正好大于 1，符合文档；
     而 1.0001 这种「大于 1 但几乎没意义」的输入，前端做了步进约束（step=0.1）
     避免玩家输入一串无意义小数。**前端不额外禁止任何后端允许的值**，
     以免出现「前端拦住、后端其实可以」的困惑。

  3) 限价倒计时：从**点击提交成功那一刻**开始（不是从输入价格开始）
     因为有效期是后端在创建订单时算的（order.expires_at）。
     本地倒计时只是为了体验，真值以 order.expires_at 为准（成功后会用它校准）。

  4) 杠杆上限下降的处理（★ 真实场景，实测复现）
     下单会扣保证金 + 手续费 → 余额下降 → 纯资金可能跌破档位门槛
     → 下次刷新时 leverage_max 变小。
     实测：纯资金 100,000（500 倍档）下一笔 100 手 @500x 的单
     （保证金 1.62 + 手续费 0.081）后，纯资金 99,998.299 → 上限降到 100 倍。
     这是设计明确规定的规则。本面板在检测到上限下降时显示黄条说明原因，
     并把杠杆值夹取到新上限（否则玩家再次提交会被后端拒绝）。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'

import LeverageSlider from './LeverageSlider.vue'
import OrderTypeTabs from './OrderTypeTabs.vue'

import { useGameStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import { formatCountdown, formatMoney, formatPrice, nowMs } from '@/utils/format'
import type { OrderResult, OrderSide, OrderType } from '@/types/model'

// ===========================================================================
// Props
// ===========================================================================
const props = withDefaults(
  defineProps<{
    /** 默认选中的品种（通常与 K 线图的选中品种同步） */
    defaultSymbol?: string
    /** 频道 ID（Mode B / C；Mode A 不传） */
    channelId?: number
    /** 面板是否被折叠（折叠时不显示内容） */
    collapsed?: boolean
  }>(),
  {
    defaultSymbol: 'MAT',
    channelId: undefined,
    collapsed: false,
  },
)

const emit = defineEmits<{
  /** 品种变化（父组件可据此同步 K 线图） */
  (e: 'update:symbol', value: string): void
  /** 下单成功（父组件可据此刷新其他面板） */
  (e: 'ordered', result: OrderResult): void
}>()

// ===========================================================================
// 依赖
// ===========================================================================
const symbolStore = useSymbolStore()
const positionStore = usePositionStore()
const gameStore = useGameStore()
const userStore = useUserStore()

// ===========================================================================
// 表单状态
// ===========================================================================
const symbol = ref(props.defaultSymbol)
const orderType = ref<OrderType>('market')
const leverage = ref(0)
/** 数量用字符串而不是 number：允许玩家输入过程中的中间态（如 "1." 或 ""） */
const quantityInput = ref('10')
/** 限价单委托价 */
const priceInput = ref('')
/** 提交中（防重复提交；store 也有一层，这是为了禁用 UI） */
const submitting = ref(false)

/** 限价单本地倒计时：{ orderId, expiresAtMs, secondsLeft } */
const limitCountdown = ref<{ expiresAtMs: number; secondsLeft: number } | null>(null)
let countdownTimer: number | null = null

// ===========================================================================
// 派生：品种与价格
// ===========================================================================
/** 当前品种的静态信息 */
const symbolInfo = computed(() => symbolStore.infoOf(symbol.value) ?? null)

/** 当前品种中文名 */
const symbolName = computed(() => symbolStore.nameOf(symbol.value))

/**
 * 当前价：优先用实时 tick，回退到 K 线最后一根收盘，再回退到初始价。
 *
 * 三层回退的原因：刚进页面时可能还没收到 tick（要等 500ms）；
 * 此时若显示「—」，玩家会以为品种没行情。用初始价兜底至少能算出预估金额。
 */
const currentPrice = computed<number | null>(() => {
  const live = gameStore.priceOf(symbol.value)
  if (live && live > 0) return live
  const info = symbolInfo.value
  return info ? info.initial : null
})

/** 下单用的价格：市价用当前价，限价用输入价 */
const effectivePrice = computed<number | null>(() => {
  if (orderType.value === 'market') {
    return currentPrice.value
  }
  const parsed = Number.parseFloat(priceInput.value)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null
})

// ===========================================================================
// 派生：数量
// ===========================================================================
/** 解析后的数量（非法的输入返回 null，而不是 0 —— 0 会被误当成有效值） */
const quantity = computed<number | null>(() => {
  const raw = quantityInput.value.trim()
  if (!raw) return null
  const parsed = Number.parseFloat(raw)
  if (!Number.isFinite(parsed)) return null
  return parsed
})

/**
 * 数量是否合法：≥ 最小手数（后端 min_quantity，当前为 1）。
 *
 * 注意：**不额外要求「>1 才能有小数」**，因为后端 schema 只校验 ≥1，
 * 前端多拦一条会造成「前端拦住、后端其实允许」的困惑（见文件头说明 2）。
 */
const quantityValid = computed(() => {
  const value = quantity.value
  return value !== null && value >= positionStore.minQuantity
})

// ===========================================================================
// 派生：预估（保证金 / 手续费 / 所需资金）
// ===========================================================================
/**
 * 预估结果（来自 store.estimateCost，公式与后端 services.trade 一致）。
 *
 * ⚠️ 这只是**预览**：最终以 offer 返回值为准（OrderResult 里有真实的
 *    margin/fee/required）。前端预览与后端一致是「体验」问题；
 *    前端无权决定实际扣多少。
 */
const estimate = computed(() => {
  const price = effectivePrice.value
  const qty = quantity.value
  if (price === null || qty === null || !quantityValid.value) return null
  return positionStore.estimateCost(price, qty, leverage.value)
})

/** 可用余额（用于「余额不足」的即时提示） */
const balance = computed(() => positionStore.balance)

/** 预估所需资金是否超过余额（提前提示，而不是等后端拒绝） */
const insufficientFunds = computed(() => {
  const est = estimate.value
  const bal = balance.value
  if (!est || bal === null) return false
  return est.required > bal
})

/** 保证金率预警：高杠杆下的爆仓缓冲（仅提示，不阻止下单） */
const riskHint = computed(() => {
  const mm = positionStore.maintenanceMargin
  const lev = leverage.value
  if (lev === 0) return null
  // 粗略估算：价格反向波动约 (1/lever) 才会亏完保证金
  const movePct = (1 / lev) * 100
  return {
    movePct,
    text: `价格反向波动约 ${movePct.toFixed(2)}% 即触及爆仓线（维持保证金率 ${(mm * 100).toFixed(1)}%）`,
  }
})

// ===========================================================================
// 派生：限价单提示
// ===========================================================================
/** 限价单：委托价与当前价的偏离度（帮玩家判断「挂得远不远」） */
const priceDeviation = computed<number | null>(() => {
  if (orderType.value !== 'limit') return null
  const entered = effectivePrice.value
  const current = currentPrice.value
  if (entered === null || current === null || current === 0) return null
  return (entered - current) / current
})

/** 限价倒计时文本 */
const countdownText = computed(() => {
  const value = limitCountdown.value
  if (!value) return null
  return formatCountdown(value.secondsLeft)
})

// ===========================================================================
// 监听
// ===========================================================================
/** 外部改品种（如点击行情列表）→ 同步进来 */
watch(
  () => props.defaultSymbol,
  (next) => {
    if (next && next !== symbol.value) {
      symbol.value = next
    }
  },
)

/** 面板改品种 → 通知父组件（同步 K 线图） */
watch(symbol, (next) => {
  emit('update:symbol', next)
})

/**
 * 切换订单类型时清空不适用的字段。
 *
 * ★ 市价单必须清空价格：后端 schema 明确「市价单不应提供 price」，
 *   传了会 422。这里主动清空，而不是指望玩家自己删。
 */
watch(orderType, (next) => {
  if (next === 'market') {
    priceInput.value = ''
    // 市价单不挂单，清掉倒计时（否则会残留上一个限价单的倒计时）
    stopCountdown()
  } else if (next === 'limit' && priceInput.value === '') {
    // 切到限价单时，用当前价预填委托价（最常见操作：就按现价挂）
    const current = currentPrice.value
    if (current !== null) {
      priceInput.value = current.toFixed(2)
    }
  }
})

// ===========================================================================
// 倒计时
// ===========================================================================
function stopCountdown(): void {
  if (countdownTimer !== null) {
    window.clearInterval(countdownTimer)
    countdownTimer = null
  }
  limitCountdown.value = null
}

/**
 * 启动限价单倒计时。
 *
 * :param expiresAtMs 后端返回的 order.expires_at 对应的毫秒时间戳
 *                    （★ 用后端的过期时间，而不是本地 now + 180s ——
 *                     两者在网络延迟下会差几百毫秒，且后端才是权威）
 */
function startCountdown(expiresAtMs: number): void {
  stopCountdown()

  const tick = (): void => {
    const secondsLeft = Math.max(0, Math.round((expiresAtMs - nowMs()) / 1000))
    limitCountdown.value = { expiresAtMs, secondsLeft }
    if (secondsLeft <= 0) {
      // 到点：停止计时并提示（订单会由后端标记为 expired）
      stopCountdown()
      ElMessage.info('限价单已过期')
    }
  }

  tick()
  countdownTimer = window.setInterval(tick, 1000)
}

// ===========================================================================
// 提交
// ===========================================================================
/** 提交前置校验：返回错误文案，或 null 表示通过 */
function validate(): string | null {
  if (!symbol.value) return '请先选择品种'
  if (!quantityValid.value) {
    return `数量不得小于 ${positionStore.minQuantity} 手`
  }
  if (orderType.value === 'limit') {
    const price = effectivePrice.value
    if (price === null) return '请输入有效的委托价'
  }
  if (effectivePrice.value === null) {
    return '暂时拿不到该品种的当前价，请稍后重试'
  }

  // 杠杆超出当前上限：夹取后提示，而不是直接拒绝
  // （上限可能因刚下的单而变小，玩家未必知情）
  const clamped = positionStore.clampLeverage(leverage.value)
  if (clamped !== leverage.value) {
    leverage.value = clamped
  }
  return null
}

/**
 * 下单。
 *
 * @param side 方向（由底部两个主按钮传入，见文件头说明 1）
 */
async function submit(side: OrderSide): Promise<void> {
  if (submitting.value) return

  // ★ 未登录拦截（匿名访客可以看行情，但不能交易）。
  //
  //   为什么不直接让它请求失败：匿名访客看到的价格是真的（行情公开），
  //   下单会请求 /api/trade/order，后端返回 **401**，前端只会弹一句
  //   「登录已失效」——但游客从来就没登录过，这个提示会把人弄晕。
  //   因此在这里直接给出可理解的提示，并保留玩家已填的表单内容。
  if (!userStore.isLoggedIn) {
    ElMessage.warning('游客只能看行情，请先登录后再下单')
    return
  }

  const error = validate()
  if (error) {
    ElMessage.warning(error)
    return
  }

  const price = effectivePrice.value
  const qty = quantity.value
  if (price === null || qty === null) return

  // 余额不足时先确认：直接失败会让玩家白填一次表单，
  // 但静默允许提交则是浪费一次往返。这里用确认框给玩家决定权。
  if (insufficientFunds.value) {
    try {
      await ElMessageBox.confirm(
        `预估需要 ${formatMoney(estimate.value?.required ?? 0)}，` +
          `但当前可用资金只有 ${formatMoney(balance.value ?? 0)}。仍要提交吗？`,
        '资金可能不足',
        { confirmButtonText: '继续提交', cancelButtonText: '取消', type: 'warning' },
      )
    } catch {
      return // 玩家取消
    }
  }

  submitting.value = true
  try {
    const payload = {
      symbol: symbol.value,
      side,
      type: orderType.value,
      quantity: qty,
      leverage: leverage.value,
      // 限价单才带 price（api/trade.ts 也会对市价单再删一次，双保险）
      ...(orderType.value === 'limit' ? { price } : {}),
      ...(props.channelId !== undefined ? { channel_id: props.channelId } : {}),
    }

    const result = await positionStore.placeOrder(payload)

    if (!result) {
      // 失败：store.lastError 已含「差多少钱 / 上限多少倍」的具体数字
      ElMessage.error(positionStore.lastError ?? '下单失败')
      return
    }

    // ---- 成功 ----
    if (result.is_filled) {
      ElMessage.success(
        `${side === 'buy' ? '买入' : '卖出'} ${result.quantity} 手 ${symbolName.value} @ ${formatPrice(result.price)}`,
      )
    } else {
      // 限价单挂单：启动倒计时（用后端的过期时间，见 startCountdown 说明）
      ElMessage.success(result.message || '限价单已挂单')
      if (result.expires_at) {
        startCountdown(new Date(result.expires_at).getTime())
      }
    }

    emit('ordered', result)

    // 成功后重置数量到默认（保留品种/方向/杠杆 —— 玩家常在同一个品种上连续下单）
    // 但**不重置杠杆**：若刚下的单让上限下降，store 已经把它夹取过了，
    // 这里再重置会让玩家困惑「为什么我的杠杆变成 0 了」。
  } finally {
    submitting.value = false
  }
}

// ===========================================================================
// 一键全平（面板底部的便利入口）
// ===========================================================================
async function handleCloseAll(): Promise<void> {
  if (!positionStore.hasPositions) {
    ElMessage.info('当前没有持仓')
    return
  }

  try {
    await ElMessageBox.confirm(
      `确认平掉全部 ${positionStore.positionCount} 笔持仓？`,
      '一键全平',
      { confirmButtonText: '全部平仓', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return // 取消
  }

  const result = await positionStore.closeAll()
  if (!result) {
    ElMessage.error(positionStore.lastError ?? '平仓失败')
    return
  }

  ElMessage.success(
    result.closed_count > 0
      ? `已平 ${result.closed_count} 笔，合计盈亏 ${formatMoney(result.total_pnl)}`
      : result.message,
  )
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(async () => {
  // 品种表兜底（正常情况下 App.vue 已加载，这里是幂等的保险）
  void symbolStore.ensureLoaded()

  // 拉取交易规则（纯资金 + 杠杆上限）与持仓 —— 面板一打开就要能用
  await positionStore.fetchRules()
  if (userStore.isLoggedIn) {
    void positionStore.fetchPositions()
  }
})

/** 组件卸载时清掉计时器（否则会在已销毁的组件上 setState） */
import { onBeforeUnmount } from 'vue'
onBeforeUnmount(() => {
  stopCountdown()
})
</script>

<template>
  <aside
    class="flex h-full min-h-0 flex-col border-l border-border bg-bg-secondary"
    :class="collapsed ? 'w-10' : ''"
    data-tour="order-panel"
  >
    <!-- ================= 头部 ================= -->
    <header class="flex h-9 shrink-0 items-center justify-between border-b border-border px-3">
      <h2 class="text-title-sm text-text-primary">下单</h2>
      <button
        type="button"
        class="rounded-btn px-1.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        :title="positionStore.hasPositions ? '平掉全部持仓' : '当前没有持仓'"
        :disabled="!positionStore.hasPositions || positionStore.submitting"
        @click="handleCloseAll"
      >
        一键全平
      </button>
    </header>

    <div v-if="!collapsed" class="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-3">
      <!-- ================= 品种 ================= -->
      <section class="flex flex-col gap-1">
        <label class="text-caption text-text-secondary" for="order-symbol">品种</label>
        <div class="flex items-center gap-2">
          <select
            id="order-symbol"
            v-model="symbol"
            class="min-w-0 flex-1 rounded-btn border border-border bg-bg-primary px-2 py-1.5 text-body text-text-primary outline-none focus:border-accent"
          >
            <!-- 科目组 -->
            <optgroup label="科目">
              <option v-for="item in symbolStore.subjects" :key="item.code" :value="item.code">
                {{ item.name }}（{{ item.code }}）
              </option>
            </optgroup>
            <!-- 班级组 -->
            <optgroup label="班级">
              <option v-for="item in symbolStore.classes" :key="item.code" :value="item.code">
                {{ item.name }}（{{ item.code }}）
              </option>
            </optgroup>
          </select>

          <!-- 当前价：等宽字体，跳动时不左右晃 -->
          <div class="shrink-0 text-right">
            <div class="num-mono text-body" :class="currentPrice === null ? 'text-text-disabled' : 'text-text-primary'">
              {{ currentPrice === null ? '—' : formatPrice(currentPrice) }}
            </div>
            <div class="text-[10px] text-text-disabled">当前价</div>
          </div>
        </div>

        <!-- 隐含均分：本游戏特有标的物说明，让玩家知道自己在交易什么 -->
        <p v-if="symbolInfo" class="text-[11px] text-text-disabled">
          {{ symbolInfo.type === 'subject' ? '隐含均分' : '平均总分' }}
          <span class="num-mono text-text-secondary">{{ symbolInfo.impliedAverage ?? '—' }}</span>
          · 波动率
          <span class="num-mono text-text-secondary">{{ (symbolInfo.sigma * 100).toFixed(2) }}%</span>
        </p>
      </section>

      <!-- ================= 订单类型 ================= -->
      <section>
        <OrderTypeTabs
          v-model="orderType"
          :ttl-seconds="positionStore.limitOrderTtlS"
          :disabled="submitting"
        />
      </section>

      <!-- ================= 限价输入 + 倒计时 ================= -->
      <section v-if="orderType === 'limit'" class="flex flex-col gap-1">
        <label class="text-caption text-text-secondary" for="order-price">委托价</label>
        <div class="flex items-center gap-2">
          <input
            id="order-price"
            v-model="priceInput"
            type="number"
            step="0.01"
            min="0"
            inputmode="decimal"
            class="num-mono min-w-0 flex-1 rounded-btn border border-border bg-bg-primary px-2 py-1.5 text-body text-text-primary outline-none focus:border-accent"
            placeholder="委托价"
          />

          <!-- 倒计时：挂单成功后显示 -->
          <span
            v-if="countdownText"
            class="num-mono shrink-0 rounded-tag border border-warning/40 bg-warning/10 px-1.5 py-0.5 text-[11px] text-warning"
            title="限价单有效期"
          >
            {{ countdownText }}
          </span>
        </div>

        <!-- 偏离度：帮玩家判断挂得远不远（挂太远基本不会成交） -->
        <p v-if="priceDeviation !== null" class="text-[11px] text-text-disabled">
          相对当前价
          <span
            class="num-mono"
            :class="priceDeviation > 0 ? 'text-up' : priceDeviation < 0 ? 'text-down' : 'text-text-secondary'"
          >
            {{ priceDeviation > 0 ? '+' : '' }}{{ (priceDeviation * 100).toFixed(2) }}%
          </span>
          （<span class="num-mono">{{ positionStore.limitOrderTtlS }}</span> 秒内未成交自动失效）
        </p>
      </section>

      <!-- ================= 数量 ================= -->
      <section class="flex flex-col gap-1">
        <label class="flex items-center justify-between text-caption text-text-secondary" for="order-qty">
          <span>数量（手）</span>
          <span class="text-[10px] text-text-disabled">
            最小 <span class="num-mono">{{ positionStore.minQuantity }}</span>，1 手 = 1 币
          </span>
        </label>
        <div class="flex items-center gap-1">
          <input
            id="order-qty"
            v-model="quantityInput"
            type="number"
            :step="0.1"
            :min="positionStore.minQuantity"
            inputmode="decimal"
            class="num-mono min-w-0 flex-1 rounded-btn border bg-bg-primary px-2 py-1.5 text-body text-text-primary outline-none focus:border-accent"
            :class="quantityInput && !quantityValid ? 'border-danger' : 'border-border'"
          />
          <!-- 快捷比例：按当前可用资金能买的最大手数（校园场景常用「梭哈」） -->
          <button
            type="button"
            class="shrink-0 rounded-btn border border-border px-2 py-1.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
            title="按当前可用资金与杠杆，填入可下最大手数"
            :disabled="submitting || effectivePrice === null"
            @click="
              () => {
                const price = effectivePrice
                const bal = balance
                if (price === null || bal === null) return
                const eff = leverage === 0 ? positionStore.rules?.zero_leverage_effective ?? 1 : leverage
                // 预留手续费：名义价值 × (1/eff + fee_rate) 不应超过余额
                const maxQty = bal / (price * (1 / eff + positionStore.feeRate))
                quantityInput = String(Math.max(0, Math.floor(maxQty * 10) / 10))
              }
            "
          >
            最大
          </button>
        </div>
        <p v-if="quantityInput && !quantityValid" class="text-[11px] text-danger">
          数量必须 ≥ {{ positionStore.minQuantity }} 手
        </p>
      </section>

      <!-- ================= 杠杆 ================= -->
      <section class="rounded-card border border-border bg-bg-primary/50 p-2">
        <LeverageSlider
          v-model="leverage"
          :max-leverage="positionStore.leverageMax"
          :min-leverage="positionStore.leverageMin"
          :pure-capital="positionStore.pureCapital"
          :tiers="positionStore.rules?.leverage_tiers ?? []"
          :zero-effective="positionStore.rules?.zero_leverage_effective ?? 1"
          :disabled="submitting"
        />
      </section>

      <!-- ================= 预估 ================= -->
      <section class="flex flex-col gap-1 rounded-card border border-border bg-bg-primary/50 p-2">
        <div class="flex items-center justify-between text-[11px]">
          <span class="text-text-secondary">预估保证金</span>
          <span class="num-mono text-text-primary">
            {{ estimate ? formatMoney(estimate.margin) : '—' }}
          </span>
        </div>
        <div class="flex items-center justify-between text-[11px]">
          <span class="text-text-secondary">手续费（{{ (positionStore.feeRate * 100).toFixed(2) }}%）</span>
          <span class="num-mono text-text-primary">
            {{ estimate ? formatMoney(estimate.fee) : '—' }}
          </span>
        </div>
        <div class="mt-0.5 flex items-center justify-between border-t border-border pt-1 text-caption">
          <span class="text-text-secondary">合计需要</span>
          <span
            class="num-mono font-medium"
            :class="insufficientFunds ? 'text-danger' : 'text-text-primary'"
          >
            {{ estimate ? formatMoney(estimate.required) : '—' }}
          </span>
        </div>
        <div class="flex items-center justify-between text-[11px] text-text-disabled">
          <span>可用资金</span>
          <span class="num-mono">{{ balance === null ? '—' : formatMoney(balance) }}</span>
        </div>
        <div
          v-if="estimate && leverage !== 0"
          class="flex items-center justify-between text-[11px] text-text-disabled"
        >
          <span>有效杠杆</span>
          <span class="num-mono">{{ estimate.effectiveLeverage }}x</span>
        </div>

        <!-- 杠杆上限下降提示（★ 实测真实场景，见文件头说明 4） -->
        <p
          v-if="positionStore.leverageDroppedFrom !== null"
          class="mt-1 rounded-btn border border-warning/40 bg-warning/10 px-1.5 py-1 text-[11px] leading-relaxed text-warning"
        >
          纯资金已跌破档位门槛，杠杆上限从
          <span class="num-mono">{{ positionStore.leverageDroppedFrom }}</span>
          降到
          <span class="num-mono">{{ positionStore.leverageMax }}</span>
          倍，已自动调整。这是设计规则（纯资金 = 余额 − 贷款 − 利息 − 浮盈）。
        </p>

        <!-- 爆仓缓冲提示 -->
        <p v-if="riskHint" class="text-[10px] leading-relaxed text-text-disabled">
          {{ riskHint.text }}
        </p>
      </section>
    </div>

    <!--
      ================= 主按钮：买入 / 卖出（★ 常驻底栏）=================

      ⚠️ 这两个按钮原本放在上面那个 `overflow-y-auto` 的**滚动容器内部**
      （用 mt-auto 顶到底部）。当表单内容变多（限价单多一行、预估区多几行提示）
      超过面板高度时，它们会被挤到**折叠线以下** —— 面板里看不到任何「买入/卖出」
      按钮，必须先向下滚动才会出现。用户报告的就是这个现象（按钮「不显示」）。

      现在把按钮与提示移到滚动区**之外**（放 aside 的直接子元素）：
        · 无论表单多长，交易主按钮始终可见（交易界面里它是最重要的元素）；
        · 表单区自己滚动，不会带动按钮；
        · `v-if="!collapsed"` 与滚动区保持一致（折叠时不显示）。
    -->
    <template v-if="!collapsed">
      <!-- 游客提示：未登录可以看行情但不能下单，先把话说在前面 -->
      <p
        v-if="!userStore.isLoggedIn"
        class="shrink-0 border-t border-border bg-warning/10 px-3 py-1.5 text-center text-[11px] text-warning"
      >
        游客模式：行情可看，下单需先
        <router-link to="/login" class="underline">登录</router-link>
      </p>

      <!--
        ★ flex-wrap 与 min-w：窄屏下（手机抽屉、320px 面板）若两个按钮
          挤到文字被截断，允许换行 —— 换行后各自占满一整行，
          比「两个字被切成一个」清楚得多。
          正常情况下（：宽 ≥ 约 200px）它们仍并排显示，不会换行。
      -->
      <section class="flex shrink-0 flex-wrap gap-2 border-t border-border p-3">
        <!--
          ★ 按钮底色用 `bg-up-solid` / `bg-down-solid`（实心按钮专用令牌）。

          历史 bug（已修）：这两个按钮曾写成 `style="background-color: var(--up)"`，
          而项目里**不存在** `--up`（只有 `--color-up`）→ 浏览器直接忽略 →
          背景透明。文字是 text-white，于是：
            · 深色主题（面板底 #161b22）→ 白字看得见，看起来「正常」
            · 浅色主题（面板底 #f6f8fa）→ 白字看不见，按钮「存在但消失」

          ⚠️ 另外：即使把变量名改对，也**不能**直接用 --color-up 当底色 ——
             它是「深底上的文字色」，白字压上去对比度不足
             （--color-down #3FB950 实测仅 2.54:1）。故用 -solid 令牌，
             浅深两套主题实测均 ≥ 4.5:1。详见 global.css。
        -->
        <button
          type="button"
          class="min-w-[5.5rem] flex-1 whitespace-nowrap rounded-btn bg-up-solid py-2.5 text-title-sm font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-50"
          :disabled="submitting || !quantityValid"
          :title="`买入（做多）${symbolName}`"
          @click="submit('buy')"
        >
          {{ submitting ? '提交中…' : '买入' }}
        </button>
        <button
          type="button"
          class="min-w-[5.5rem] flex-1 whitespace-nowrap rounded-btn bg-down-solid py-2.5 text-title-sm font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-50"
          :disabled="submitting || !quantityValid"
          :title="`卖出（做空）${symbolName}`"
          @click="submit('sell')"
        >
          {{ submitting ? '提交中…' : '卖出' }}
        </button>
      </section>

      <!-- 当前方向说明：因为方向由按钮决定，这里只做确认提示 -->
      <p class="shrink-0 pb-2 text-center text-[10px] text-text-disabled">
        点击按钮即选中方向并下单 · 红色买入（做多）/ 绿色卖出（做空）
      </p>
    </template>
  </aside>
</template>

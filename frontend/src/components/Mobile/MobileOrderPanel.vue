<!--
  文件路径: frontend/src/components/Mobile/MobileOrderPanel.vue
  用途: **手机端下单面板** —— 大控件、底部常驻主操作按钮。

  为什么另起一个组件（而不是给 OrderPanel 加 class）
  ------------------------------------------------------------------
  1) PC 的 OrderPanel 是「320px 宽的一列」：字号 12~14px、按钮 32~40px 高、
     控件密集排布。手机端需要的是**完全不同的尺寸体系**（输入 ≥48px、按钮 ≥56px、
     数字 ≥20px），把它改成响应式等于让同一个组件维护两套布局 ——
     而两套布局的**表单状态**（数量、杠杆、限价）必须同步，
     一处改错就是「PC 上填的单手机上看不到」这类难查问题。
  2) 手机端是单栏 + 抽屉：面板是**满宽**的，与 PC 的窄栏不是同一个设计空间。
  3) 本轮约束明确写了「现有组件不删 —— PC 用旧的，手机用新的」。

  ★ 复用了什么（避免两套逻辑）
     · `LeverageSlider` / `OrderTypeTabs`（本来就已经是独立组件）
     · `positionStore` 的全部业务状态与动作（placeOrder / estimateCost / 规则）
     · `utils/numberInput`（数字输入唯一取值入口）
     · `utils/orderMath`（最大手数估算，与 PC 同一公式，见该文件说明）
     **没有任何一处重新实现业务规则**（手续费/保证金/杠杆档位都来自 store/后端）。

  ★★ 触摸友好的硬性尺寸（用户明确要求）
     · 可点元素 ≥ 44×44px（Apple HIG）→ 快捷按钮与主按钮都用 `min-h-touch`
     · 输入框 ≥ 48px（防 iOS 聚焦放大）→ `h-12`（48px）
     · 按钮间距 ≥ 8px（防误触）→ `gap-2` / `gap-3`
     · 关键数字 ≥ 20px → `text-num-md`（20px）/ `text-num-lg`（32px）
     · **底部主操作按钮固定**：放在滚动区之外，表单再长也可见
       （PC 端曾经踩过「按钮被挤到折叠线以下」的坑，这里从结构上避免）
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, ref, watch } from 'vue'

import LeverageSlider from '@/components/OrderPanel/LeverageSlider.vue'
import OrderTypeTabs from '@/components/OrderPanel/OrderTypeTabs.vue'
import { useGameStore, useMarketStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import { formatBalance, formatMoney, formatPrice } from '@/utils/format'
import { parseNumberInput, type NumberInputValue } from '@/utils/numberInput'
import { computeMaxQuantity, estimateRequired, FUNDS_BUFFER } from '@/utils/orderMath'
import type { OrderResult, OrderSide, OrderType } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 默认选中的品种（与 K 线图同步） */
    defaultSymbol?: string
    /**
     * 钱包域（频道资金独立）：Mode A 不传。
     * ★ 与 PC 端 OrderPanel 的 prop 同名同义 —— 漏传会让订单落到大厅钱包。
     */
    channelId?: number
  }>(),
  { defaultSymbol: 'MAT', channelId: undefined },
)

const emit = defineEmits<{
  (e: 'update:symbol', value: string): void
  (e: 'ordered', result: OrderResult): void
}>()

const symbolStore = useSymbolStore()
const positionStore = usePositionStore()
const userStore = useUserStore()
const gameStore = useGameStore()
const marketStore = useMarketStore()

// ===========================================================================
// 表单状态
// ===========================================================================
/**
 * 当前品种。
 *
 * ⚠️ 用 `ref` + watch 与 prop 双向同步（而不是直接把 prop 当 v-model）：
 *   面板内部改品种时要通知父组件（切 K 线），
 *   而父组件改品种（点行情列表）时面板要跟着变 —— 两个方向都要有。
 */
const symbol = ref(props.defaultSymbol)
watch(
  () => props.defaultSymbol,
  (next) => {
    if (next && next !== symbol.value) symbol.value = next
  },
)
/** 面板内改品种 → 通知父组件（它负责切 K 线图） */
function onSymbolChange(): void {
  emit('update:symbol', symbol.value)
}

/**
 * 数量输入。
 *
 * ⚠️ 类型是 `NumberInputValue`（string | number）而不是 number：
 *   `<input>` 的 v-model 在用户清空时会给**空字符串**，
 *   声明成 number 就是类型与运行期不一致（本项目已踩过 `.trim()` 崩溃）。
 *   取值一律走 `parseNumberInput`。
 */
const quantityInput = ref<NumberInputValue>('10')

/** 限价委托价 */
const priceInput = ref<NumberInputValue>('')

/** 杠杆 */
const leverage = ref(0)

/** 订单类型 */
const orderType = ref<OrderType>('market')

const submitting = computed(() => positionStore.submitting)

/**
 * ★ 行情熔断（2026-10-13）：该品种剩余锁定秒数（0 = 未锁定）。
 *
 * 口径与行情列表 / K 线横幅 / 桌面下单面板**共用 marketStore 的同一个函数**；
 * 四处各算一遍必然会出现“同一秒显示 4:32 与 4:33”（docs/09 S8）。
 */
const lockedSeconds = computed(() => marketStore.lockSecondsLeft(symbol.value))
/** 熔断倒计时文案（如 `4:32`） */
const lockedText = computed(() => marketStore.lockCountdownText(symbol.value))

/** 熔断中——开仓按钮的禁用开关（抽成布尔，避免模板里同一条件写 4 遍） */
const isLocked = computed(() => lockedSeconds.value > 0)
const openLockTitle = computed(
  () => `熔断中，剩余 ${lockedText.value}（可平仓，不可开仓）`,
)
const buyTitle = computed(() =>
  isLocked.value ? openLockTitle.value : `买入（做多）${symbolName.value}`,
)
const sellTitle = computed(() =>
  isLocked.value ? openLockTitle.value : `卖出（做空）${symbolName.value}`,
)

// ===========================================================================
// 派生
// ===========================================================================
/** 当前品种的静态信息（初始价兜底用） */
const symbolInfo = computed(() => symbolStore.infoOf(symbol.value) ?? null)

/**
 * 当前价：优先用实时 tick，回退到品种的**初始价**。
 *
 * ★ 与 PC 端 OrderPanel **同一回退策略**（见那里的注释）：
 *   刚进页面时可能还没收到第一个 tick（要等 500ms），
 *   此时显示「—」会让玩家以为品种没行情；用初始价兜底至少能算出预估金额。
 */
const currentPrice = computed<number | null>(() => {
  const live = gameStore.priceOf(symbol.value)
  if (live && live > 0) return live
  const info = symbolInfo.value
  return info ? info.initial : null
})

/** 品种中文名 */
const symbolName = computed(() => symbolStore.nameOf(symbol.value))

/** 解析后的数量（非法为 null） */
const quantity = computed(() => parseNumberInput(quantityInput.value))

/**
 * 生效价格：市价用当前价，限价用输入值。
 *
 * ⚠️ 限价单必须**大于 0**；`0` 会被后端以 INVALID_PRICE 拒绝，
 *    因此这里也当作无效（不发请求，给可读的提示）。
 */
const effectivePrice = computed<number | null>(() => {
  if (orderType.value === 'market') return currentPrice.value
  const parsed = parseNumberInput(priceInput.value)
  return parsed !== null && parsed > 0 ? parsed : null
})

/** 数量是否合法（≥ 最小手数） */
const quantityValid = computed(() => {
  const qty = quantity.value
  return qty !== null && qty >= positionStore.minQuantity
})

/** 可用资金（按当前钱包域，见 positionStore 的 scopeChannelId） */
const balance = computed(() => positionStore.balance)

/** 预估（保证金 / 手续费 / 合计） */
const estimate = computed(() => {
  const price = effectivePrice.value
  const qty = quantity.value
  if (price === null || qty === null || !quantityValid.value) return null
  return positionStore.estimateCost(price, qty, leverage.value)
})

/** 预估是否超出可用资金（提前提示，不等后端拒绝） */
const insufficientFunds = computed(() => {
  const est = estimate.value
  const bal = balance.value
  if (!est || bal === null) return false
  return est.required > bal
})

// ===========================================================================
// 交互
// ===========================================================================
/** 快捷填入数量（最小 / 一半 / 最大） */
function fillQuantity(kind: 'min' | 'half' | 'max'): void {
  const price = effectivePrice.value
  const bal = balance.value
  if (price === null || bal === null) return

  if (kind === 'min') {
    quantityInput.value = String(positionStore.minQuantity)
    return
  }

  const rules = positionStore.rules
  const maxQty = computeMaxQuantity({
    price,
    availableFunds: bal,
    leverage: leverage.value,
    feeRate: positionStore.feeRate,
    zeroLeverageEffective: rules?.zero_leverage_effective ?? 1,
    minQuantity: positionStore.minQuantity,
  })
  if (maxQty === null) {
    // 连最小手数都开不出：给出**具体差多少**，而不是一句「资金不足」
    const need =
      estimateRequired({
        price,
        quantity: positionStore.minQuantity,
        leverage: leverage.value,
        feeRate: positionStore.feeRate,
        zeroLeverageEffective: rules?.zero_leverage_effective ?? 1,
      })?.required ?? 0
    ElMessage.warning(
      `可用资金不足：开最小 ${positionStore.minQuantity} 手需要 ${formatMoney(need)}，` +
        `当前可用 ${formatMoney(bal)}`,
    )
    return
  }

  const value = kind === 'half' ? Math.floor((maxQty / 2) * 10) / 10 : maxQty
  quantityInput.value = String(Math.max(positionStore.minQuantity, value))
}

/** 重置为「每笔新单时的干净状态」（下单成功后调用） */
function resetPriceInputIfLimit(): void {
  if (orderType.value === 'limit') priceInput.value = ''
}

/**
 * 提交下单。
 *
 * @param side 方向（由底部两个大按钮传入）
 */
async function submit(side: OrderSide): Promise<void> {
  if (submitting.value) return

  if (!userStore.isLoggedIn) {
    ElMessage.warning('游客只能看行情，请先登录后再下单')
    return
  }

  // ---- 校验（顺序与 PC 一致：先便宜后昂贵）----
  if (!symbol.value) {
    ElMessage.warning('请先选择品种')
    return
  }
  if (!quantityValid.value) {
    ElMessage.warning(`数量不得小于 ${positionStore.minQuantity} 手`)
    return
  }
  const price = effectivePrice.value
  if (price === null) {
    ElMessage.warning(
      orderType.value === 'limit' ? '请输入有效的委托价' : '暂时拿不到该品种的当前价，请稍后重试',
    )
    return
  }

  // ---- 杠杆夹取（上限可能因刚下的单而变小）----
  const clamped = positionStore.clampLeverage(leverage.value)
  if (clamped !== leverage.value) leverage.value = clamped

  // ---- 资金预检：用**最新**估算（价格可能已动）----
  const qty = quantity.value
  if (qty === null) return
  const latestEstimate = positionStore.estimateCost(price, qty, leverage.value)
  const bal = balance.value
  if (latestEstimate && bal !== null && latestEstimate.required > bal) {
    ElMessage.error(
      `可用资金不足：本单需要 ${formatMoney(latestEstimate.required)}，` +
        `当前可用 ${formatMoney(bal)}。可点「最大」按可用资金自动填手数。`,
    )
    return
  }

  // ---- 下单 ----
  const payload = {
    symbol: symbol.value,
    side,
    type: orderType.value,
    quantity: qty,
    leverage: leverage.value,
    ...(orderType.value === 'limit' ? { price } : {}),
    ...(props.channelId !== undefined ? { channel_id: props.channelId } : {}),
  } as Parameters<typeof positionStore.placeOrder>[0]

  const result = await positionStore.placeOrder(payload)
  if (result === null) {
    ElMessage.error(positionStore.lastError ?? '下单失败')
    return
  }

  const action = side === 'buy' ? '买入' : '卖出'
  if (result.is_filled) {
    ElMessage.success(`${action} ${symbolName.value} ${qty} 手已成交`)
  } else {
    ElMessage.info(`${action} ${symbolName.value} ${qty} 手已挂单（3 分钟内有效）`)
  }
  resetPriceInputIfLimit()
  emit('ordered', result)
}
</script>

<template>
  <!--
    ★ 结构：面板 = 「可滚动表单区」 + 「常驻底部操作栏」。
      这样无论表单多长（限价多一行、提示多几行），
      买入/卖出始终可见 —— 交易界面里它们是最重要的元素。
  -->
  <div class="flex h-full min-h-0 flex-col" data-tour="mobile-order-panel">
    <!-- ================= 表单区（唯一可滚动部分） ================= -->
    <div class="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-3">
      <!-- ---------- 品种 + 当前价 ---------- -->
      <section class="flex flex-col gap-1.5">
        <label class="text-caption text-text-secondary" for="m-order-symbol">品种</label>
        <div class="flex items-center gap-2">
          <!--
            ★ 用**原生 select** 而不是自定义下拉：
              · 手机上原生 select 会唤起系统滚轮选择器，比自绘列表**好用得多**（这是触摸场景的真实优势）；
              · 高度 48px（h-12）满足「输入框 ≥48px」；
              · font-size 16px 由 global.css 的手机端规则保证（防 iOS 聚焦放大）。
          -->
          <select
            id="m-order-symbol"
            v-model="symbol"
            class="h-12 min-w-0 flex-1 rounded-input border border-border bg-bg-primary px-3 text-body text-text-primary outline-none focus:border-accent"
            @change="onSymbolChange"
          >
            <optgroup label="科目">
              <option v-for="item in symbolStore.subjects" :key="item.code" :value="item.code">
                {{ item.name }}（{{ item.code }}）
              </option>
            </optgroup>
            <optgroup label="班级">
              <option v-for="item in symbolStore.classes" :key="item.code" :value="item.code">
                {{ item.name }}（{{ item.code }}）
              </option>
            </optgroup>
          </select>

          <!-- 当前价：关键数字 ≥20px -->
          <div class="shrink-0 text-right">
            <div
              class="num-mono text-num-md"
              :class="currentPrice === null ? 'text-text-disabled' : 'text-text-primary'"
            >
              {{ currentPrice === null ? '—' : formatPrice(currentPrice) }}
            </div>
            <div class="text-[10px] text-text-disabled">当前价</div>
          </div>
        </div>
      </section>

      <!-- ---------- 市价 / 限价 ---------- -->
      <section>
        <OrderTypeTabs
          v-model="orderType"
          :ttl-seconds="positionStore.limitOrderTtlS"
          :disabled="submitting"
        />
      </section>

      <!-- ---------- 限价委托价（仅限价单） ---------- -->
      <section v-if="orderType === 'limit'" class="flex flex-col gap-1.5">
        <label class="text-caption text-text-secondary" for="m-order-price">委托价</label>
        <input
          id="m-order-price"
          v-model="priceInput"
          type="text"
          inputmode="decimal"
          autocomplete="off"
          placeholder="例如 8.00"
          class="num-mono h-12 w-full rounded-input border border-border bg-bg-primary px-3 text-body text-text-primary outline-none focus:border-accent"
        />
      </section>

      <!-- ---------- 数量（输入 + 三个快捷按钮） ---------- -->
      <section class="flex flex-col gap-1.5">
        <label class="flex items-center justify-between text-caption text-text-secondary" for="m-order-qty">
          <span>数量（手）</span>
          <span class="text-[10px] text-text-disabled">
            最小 <span class="num-mono">{{ positionStore.minQuantity }}</span>，1 手 = 1 币
          </span>
        </label>

        <input
          id="m-order-qty"
          v-model="quantityInput"
          type="text"
          inputmode="decimal"
          autocomplete="off"
          class="num-mono h-12 w-full rounded-input border bg-bg-primary px-3 text-body text-text-primary outline-none focus:border-accent"
          :class="quantityInput && !quantityValid ? 'border-danger' : 'border-border'"
        />

        <!--
          快捷按钮：最小 / 一半 / 最大。
          ★ 每个都 ≥44px 高、间隔 8px（gap-2）—— 防误触是硬要求：
            点错「最大」的代价是把全部资金压进去。
        -->
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="min-h-touch flex-1 rounded-btn border border-border text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
            :disabled="submitting"
            @click="fillQuantity('min')"
          >
            最小
          </button>
          <button
            type="button"
            class="min-h-touch flex-1 rounded-btn border border-border text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
            :disabled="submitting || effectivePrice === null"
            @click="fillQuantity('half')"
          >
            一半
          </button>
          <button
            type="button"
            class="min-h-touch flex-1 rounded-btn border border-border text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-40"
            :title="`按可用资金填入接近最大的手数（预留 ${Math.round(FUNDS_BUFFER * 100)}% 缓冲，避免行情跳动导致保证金不足）`"
            :disabled="submitting || effectivePrice === null"
            @click="fillQuantity('max')"
          >
            最大
          </button>
        </div>

        <p v-if="quantityInput && !quantityValid" class="text-[11px] text-danger">
          数量必须 ≥ {{ positionStore.minQuantity }} 手
        </p>
      </section>

      <!-- ---------- 杠杆 ---------- -->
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

      <!-- ---------- 预估（关键数字放大） ---------- -->
      <section class="flex flex-col gap-2 rounded-card border border-border bg-bg-primary/50 p-3">
        <div class="flex items-baseline justify-between">
          <span class="text-caption text-text-secondary">合计需要</span>
          <!-- ★ 关键数字 ≥20px（text-num-md = 20px） -->
          <span
            class="num-mono text-num-md"
            :class="insufficientFunds ? 'text-danger' : 'text-text-primary'"
          >
            {{ estimate ? formatMoney(estimate.required) : '—' }}
          </span>
        </div>
        <div class="flex items-center justify-between text-caption">
          <span class="text-text-secondary">可用资金</span>
          <span class="num-mono text-text-primary">
            {{ balance === null ? '—' : formatBalance(balance) }}
          </span>
        </div>
        <div class="flex items-center justify-between text-caption text-text-disabled">
          <span>保证金 / 手续费</span>
          <span class="num-mono">
            {{ estimate ? formatMoney(estimate.margin) : '—' }} /
            {{ estimate ? formatMoney(estimate.fee) : '—' }}
          </span>
        </div>

        <!-- 杠杆上限下降提示（超限时它直接决定能不能下单，必须显眼） -->
        <p
          v-if="positionStore.leverageDroppedFrom !== null"
          class="rounded-btn border border-warning/40 bg-warning/10 px-2 py-1.5 text-[11px] leading-relaxed text-warning"
        >
          纯资金已跌破档位门槛，杠杆上限从
          <span class="num-mono">{{ positionStore.leverageDroppedFrom }}</span>
          降到 <span class="num-mono">{{ positionStore.leverageMax }}</span> 倍，已自动调整。
        </p>
      </section>
    </div>

    <!-- ================= 常驻底部操作栏 ================= -->
    <!--
      ★★ 行情熔断提示（2026-10-13）
      ⚠️ 手机端**同样需要**：后端在两端都拦开仓（它是一个接口），
        只在桌面端禁用按钮，手机端就会变成“点了没反应”。
    -->
    <p
      v-if="lockedSeconds > 0"
      class="shrink-0 border-t border-warning/40 bg-warning/10 px-3 py-2 text-center text-caption text-warning"
      data-testid="mobile-order-circuit-lock"
      :data-locked-code="symbol"
    >
      ⚡ 熔断中，剩余 <span class="num-mono">{{ lockedText }}</span>（可平仓，不可开仓）
    </p>

    <!-- 游客提示：先说明限制，再禁用按钮（而不是让玩家填完单才被告知） -->
    <p
      v-if="!userStore.isLoggedIn"
      class="shrink-0 border-t border-border bg-warning/10 px-3 py-2 text-center text-caption text-warning"
    >
      游客模式：行情可看，下单需先
      <router-link to="/login" class="underline">登录</router-link>
    </p>

    <!--
      ★ 底部固定：`shrink-0` + 在滚动区之外。
        `pb-safe` 额外留出 iPhone 虚拟 Home 条的高度（见 tailwind.config 的 safe）。
      按钮高 56px（h-14）> 44px 下限；两个按钮间 gap-2（8px）防误触。
    -->
    <section class="safe-bottom flex shrink-0 items-stretch gap-2 border-t border-border p-3">
      <!-- 卖出（做空）：绿色实心（中国市场习惯：绿跌） -->
      <button
        type="button"
        class="h-14 flex-1 whitespace-nowrap rounded-btn bg-down-solid text-title-md font-semibold text-white transition-opacity active:opacity-80 disabled:cursor-not-allowed disabled:opacity-50"
        :disabled="submitting || !quantityValid || isLocked"
        :title="sellTitle"
        :data-tour="'mobile-btn-sell'"
        @click="submit('sell')"
      >
        {{ submitting ? '提交中…' : '卖出' }}
      </button>
      <!-- 买入（做多）：红色实心 -->
      <button
        type="button"
        class="h-14 flex-1 whitespace-nowrap rounded-btn bg-up-solid text-title-md font-semibold text-white transition-opacity active:opacity-80 disabled:cursor-not-allowed disabled:opacity-50"
        :disabled="submitting || !quantityValid || isLocked"
        :title="buyTitle"
        data-tour="mobile-btn-buy"
        @click="submit('buy')"
      >
        {{ submitting ? '提交中…' : '买入' }}
      </button>
    </section>
  </div>
</template>

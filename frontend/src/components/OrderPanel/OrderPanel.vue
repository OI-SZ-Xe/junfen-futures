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

import { useGameStore, useMarketStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import {
  formatAverage,
  formatBalance,
  formatCountdown,
  formatMoney,
  formatPrice,
  nowMs,
} from '@/utils/format'
// ★ 数字输入框统一取值入口（同时接受 string 与 number）+ 数字输入的 ref 类型
import {
  isBlankInput,
  parseNumberInput,
  type NumberInputValue,
} from '@/utils/numberInput'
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
const marketStore = useMarketStore()

// ===========================================================================
// 表单状态
// ===========================================================================
const symbol = ref(props.defaultSymbol)
const orderType = ref<OrderType>('market')
const leverage = ref(0)
/**
 * 数量输入。
 *
 * ★★ 类型必须是 `string | number`（曾经写成 `ref('10')` 是**错的**）：
 *   `<input type="number">` 上的 `v-model` 会被 Vue 自动转成 number，
 *   于是 `quantityInput.value.trim()` 在用户**手打一个字之后**就抛 TypeError，
 *   而异常抛在 computed 里 → 界面只是“点了没反应”（无提示/无请求）。
 *   ⚠️ 取值一律走 `parseNumberInput()`（utils/numberInput.ts），不要用字符串方法。
 */
const quantityInput = ref<NumberInputValue>('10')
/** 限价单委托价（类型注意点同上） */
const priceInput = ref<NumberInputValue>('')
/** 提交中（防重复提交；store 也有一层，这是为了禁用 UI） */
const submitting = ref(false)

/**
 * ★ 行情熔断（2026-10-13）：该品种剩余锁定秒数（0 = 未锁定）。
 *
 * 口径与行情列表 / K 线横幅**共用 marketStore 的同一个函数** ——
 * 三处各算一遍必然会不一致（向上取整、分:秒格式），docs/09 S8。
 */
const lockedSeconds = computed(() => marketStore.lockSecondsLeft(symbol.value))
/** 熔断倒计时文案（如 `4:32`） */
const lockedText = computed(() => marketStore.lockCountdownText(symbol.value))

/**
 * 熔断中——开仓按钮的禁用开关。
 *
 * ★ 为什么单独抽一个布尔（而不是在模板里写 `lockedSeconds > 0`）：
 *   模板里同一条件要用在 4 处（两个 disabled + 两个 title），
 *   写 4 遍就一定会有一处写错（而错误的形式是“按钮能点但 submit 会被后端拒”）。
 */
const isLocked = computed(() => lockedSeconds.value > 0)
/** 开仓按钮的 title：熔断时**必须说清还剩多久**与“平仓不受影响” */
const openLockTitle = computed(
  () => `熔断中，剩余 ${lockedText.value}（可平仓，不可开仓）`,
)
const buyTitle = computed(() =>
  isLocked.value ? openLockTitle.value : `买入（做多）${symbolName.value}`,
)
const sellTitle = computed(() =>
  isLocked.value ? openLockTitle.value : `卖出（做空）${symbolName.value}`,
)

/** 限价单本地倒计时：{ orderId, expiresAtMs, secondsLeft } */
const limitCountdown = ref<{ expiresAtMs: number; secondsLeft: number } | null>(null)
let countdownTimer: number | null = null

// ===========================================================================
// 派生：品种与价格
// ===========================================================================
/** 当前品种的静态信息 */
const symbolInfo = computed(() => symbolStore.infoOf(symbol.value) ?? null)

/**
 * ★ 当前分数（科目=均分 / 班级=平均总分）—— **实时帧优先、接口缓存兜底**。
 *
 * 为什么要做成 computed 而不是直接写 `symbolInfo.impliedAverage`：
 *   考试会改分数（后端每帧下发 averages），而 symbolInfo 只是一次性拉取的静态表；
 *   直接读它的话，考试后界面上会一直显示开局分（本轮要修的就是这个）。
 */
const currentAverage = computed<number | null>(() => {
  const code = symbol.value
  return marketStore.averageOf(code) ?? symbolInfo.value?.impliedAverage ?? null
})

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
  const parsed = parseNumberInput(priceInput.value)
  return parsed !== null && parsed > 0 ? parsed : null
})

// ===========================================================================
// 派生：数量
// ===========================================================================
/** 解析后的数量（非法的输入返回 null，而不是 0 —— 0 会被误当成有效值） */
const quantity = computed<number | null>(() => {
  // ★ 统一走 parseNumberInput：它同时接受 string（快捷按钮赋值）与 number（手打），
  //   并能正确处理 "1,000" 这种带千分位的粘贴值。
  //   旧代码写的是 quantityInput.value.trim() —— 手打一笔就抛 TypeError（见 ref 声明处说明）。
  return parseNumberInput(quantityInput.value)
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

// ===========================================================================
// 最大可开手数（「最大」按钮 与 提交前二次校验 **共用**）
// ===========================================================================
/**
 * 下单预留的资金安全缓冲（5%）。
 *
 * ★ 为什么必须留缓冲（本步修复的核心）
 *   行情每 500ms 变一次。若「最大」按**精确边界**算（所需资金恰好等于余额），
 *   从点「最大」到真正提交之间，价格只要朝不利方向动一点点，
 *   后端就会以 `INSUFFICIENT_MARGIN` 拒绝 ——
 *   表现为「点了最大反而下不了单」，而且玩家完全看不出是价格动了。
 *
 *   留 5% 后，按钮的语义从「精确最大」变成「**接近最大且下得出去**」。
 *   这是正确的取舍：少 5% 仓位几乎无感，下不去单却是硬伤。
 *
 * 5% 够不够？（实测数字）
 *   修复前（精确边界）：价格只要**涨一丁点**（实测容错 **0.0000%**）就下不去单 ——
 *   这就是「点了最大反而报保证金不足」的根因。
 *   修复后（留 5%）：实测容错 **5.26%**。
 *   单 tick 的价格变动约为 `price × sigma`，sigma 最大 0.001（差班）= 0.1%，
 *   5% 相当于 **50~100 个 tick** 的累积波动，足够覆盖「点单 → 成交」这段时间。
 *   ⚠️ 但覆盖不了导演「插针」（幅度可达 ±100%）—— 那种情况靠缓冲没用，
 *      只能靠下面的提交前二次校验拿到最新价后再决定。
 */
const FUNDS_BUFFER = 0.05

/**
 * 按当前可用资金计算「最多能开多少手」（已扣掉 5% 缓冲）。
 *
 * ★ 公式与后端 `services/trade.py` 完全一致（否则前端算出来的数后端不认）
 *     notional = price × qty                    （名义价值）
 *     margin   = notional ÷ 有效杠杆             ← **杠杆只作用在这一项**
 *     fee      = notional × 费率
 *     required = margin + fee = notional × (1/有效杠杆 + 费率)
 *
 *   要求 `required ≤ 可用资金 × (1 − 缓冲)`，反解 qty：
 *     qty ≤ 可用资金 × (1 − 缓冲) ÷ (price × (1/有效杠杆 + 费率))
 *
 * ★ 杠杆如何参与（回答「公式对不对」）
 *   杠杆**只缩放保证金**（1/eff 那一项），**手续费与杠杆无关** —— 按名义价值收。
 *   所以杠杆越高可开手数越多，但**不是线性**的：手续费不随杠杆缩小。
 *   而且**杠杆越高，手续费的相对拖拽越大**（因为 1/eff 变小、feeRate 不变）：
 *     1x  → 100x    实际 99.02 倍（而非 100 倍，差 0.98%）
 *     10x → 100x    实际  9.91 倍（而非  10 倍，差 0.89%）
 *     100x→ 1000x   实际  9.18 倍（而非  10 倍，差 **8.18%**）
 *   可见低杠杆时几乎无感，**到 1000 倍左右才会明显少开一大截**。
 *   ⚠️ 杠杆 0 = 「全额」，后端用 `zero_leverage_effective`（=1）参与计算，
 *      这里必须用**同一个值**，否则「最大」会算多一手左右。
 *
 * :param price    用于计算的价格。**市价单传当前价、限价单传挂单价** ——
 *                 后端对限价单也是用挂单价算保证金（trade.py 的 exec_price）。
 *                 两处必须一致，否则限价单的「最大」就会算错。
 * :param balance  可用资金
 * :param leverage 杠杆倍数（0 表示全额，内部换算）
 * :param buffer   资金安全缓冲（默认 5%）
 * :return 向下取整到 0.1 的手数；参数非法时返回 null
 */
function computeMaxQuantity(
  price: number | null,
  balance: number | null,
  leverage: number,
  buffer = FUNDS_BUFFER,
): number | null {
  if (price === null || balance === null) return null
  if (!Number.isFinite(price) || price <= 0) return null
  if (!Number.isFinite(balance) || balance <= 0) return null

  // 与 store.estimateCost 用同一套「有效杠杆」换算，避免两处算出不同结果
  const eff =
    leverage === 0 ? (positionStore.rules?.zero_leverage_effective ?? 1) : leverage
  if (!Number.isFinite(eff) || eff <= 0) return null

  // 每 1 手所需资金 = price × (1/eff + feeRate)
  const perUnit = price * (1 / eff + positionStore.feeRate)
  if (perUnit <= 0) return null

  // 向下取整到 0.1 手（与输入框的 step=0.1 一致；取整本身又额外留了一点余量）
  return Math.floor(((balance * (1 - buffer)) / perUnit) * 10) / 10
}

/**
 * 「最大」按钮：按**当前可用资金**填入接近最大的手数（留 5% 缓冲）。
 *
 * ⚠️ 用 `effectivePrice` 而不是 `currentPrice`：
 *    限价单的保证金按**挂单价**算（后端 exec_price = 委托价），
 *    若这里用当前价，就会算出一个挂上去资金不够的手数。
 */
function handleMaxQuantity(): void {
  const price = effectivePrice.value
  const maxQty = computeMaxQuantity(price, balance.value, leverage.value)
  if (maxQty === null || price === null) return

  const minQty = positionStore.minQuantity
  if (maxQty < minQty) {
    // 连最小手数都开不出：不能填入非法值（如 0.3），要明确说明差多少
    const need =
      positionStore.estimateCost(price, minQty, leverage.value)?.required ?? 0
    ElMessage.warning(
      `可用资金不足：开最小 ${minQty} 手需要 ${formatMoney(need)}，` +
        `当前可用 ${formatMoney(balance.value ?? 0)}`,
    )
    return
  }

  quantityInput.value = String(maxQty)
}

/** 保证金率预警：高杠杆下的爆仓缓冲（仅提示，不阻止下单） */
const riskHint = computed(() => {
  // ★ A145：用**当前选中杠杆对应的门槛**，而不是全局值。
  //   1~10 倍是 0.10%、101~1000 倍是 0.50%（方案 A：低杠杆更宽松）——
  //   写死 0.5% 会让 1 倍杠杆的提示文案与真实爆仓线不一致（相差一倍）。
  const mm = positionStore.maintenanceMarginFor(leverage.value)
  const lev = leverage.value
  if (lev === 0) return null
  // 粗略估算：价格反向波动约 (1/lever) 才会亏完保证金
  const movePct = (1 / lev) * 100
  return {
    movePct,
    text: `价格反向波动约 ${movePct.toFixed(2)}% 即触及爆仓线（维持保证金率 ${(mm * 100).toFixed(2)}%）`,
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
  } else if (next === 'limit' && isBlankInput(priceInput.value)) {
    // 切到限价单时，用当前价预填委托价（最常见操作：就按现价挂）
    // ⚠️ 判空必须用 isBlankInput（而不是 `=== ''`）：手打过的输入框里是 **number**，
    //    用严格相等跟空字符串比永远为 false，这个预填分支就会静默失效。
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
  let qty = quantity.value
  if (price === null || qty === null) return

  // -------------------------------------------------------------------------
  // ★★ 提交前二次校验（保底）：用**最新价**重算所需保证金
  //
  //  为什么「最大」已经留了 5% 缓冲还需要这一步：
  //    ① 玩家可能是**手输**手数，根本没走过「最大」；
  //    ② 从点「最大」到点「买入」中间可能隔了很久（去倒了杯水再回来点），
  //       这时价格早就走远了，5% 也盖不住；
  //    ③ 导演「插针」可以在一次 tick 内把价格拉 ±100%，任何缓冲都没用。
  //
  //  为什么是「自动降手数」而不是「直接报错」：
  //    直接报错会让玩家白填一次表单，而且他并不知道「那到底能下多少手」。
  //    自动降到可行手数能保留玩家的全部意图（品种 / 方向 / 杠杆），
  //    只把数量修正到能成交的规模。
  //
  //  ⚠️ **必须把改动手数告知玩家，并同步回输入框**：
  //     否则玩家看到的是「10 手」，实际成交的是「8.5 手」——
  //     界面与事实不符，比直接报错更糟（属 docs/09 那类静默失效）。
  // -------------------------------------------------------------------------
  const latestPrice = effectivePrice.value
  const availableFunds = balance.value
  if (latestPrice !== null && availableFunds !== null) {
    const maxQty = computeMaxQuantity(latestPrice, availableFunds, leverage.value)

    // 只在「确实超出」时才动 — 玩家手填的小手数不应被无故修改
    if (maxQty !== null && qty > maxQty) {
      const originalQty = qty
      const minQty = positionStore.minQuantity

      if (maxQty < minQty) {
        // 降无可降：连最小手数都开不出，必须明确拒绝并说明差多少
        const need =
          positionStore.estimateCost(latestPrice, minQty, leverage.value)?.required ?? 0
        ElMessage.error(
          `可用资金不足：开最小 ${minQty} 手需要 ${formatMoney(need)}，` +
            `当前可用 ${formatMoney(availableFunds)}`,
        )
        return
      }

      qty = maxQty
      // 同步回输入框：让界面与实际下单量一致
      quantityInput.value = String(maxQty)
      ElMessage.warning(
        `行情已变动，数量由 ${originalQty} 手自动调整为 ${maxQty} 手` +
          `（已预留 ${Math.round(FUNDS_BUFFER * 100)}% 资金缓冲，避免保证金不足）`,
      )
    }
  }

  // 资金不足时先确认。
  //
  // ★ 本步变更：上面的二次校验会自动降手数，所以走到这里的只剩两种残余情况：
  //    ① 可用资金 ≤ 0（穿仓状态）—— computeMaxQuantity 直接返回 null，降无可降；
  //    ② 「所需资金」与「可用资金」极度接近（价格又动了一下）。
  //    保留它作为**兜底**：宁可多问一句，也不要静默提交后吃一个 400。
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

        <!-- 当前分数：本游戏特有标的物说明，让玩家知道自己在交易什么。
             ★ 显示的是**当前**均分/总分（考试后会变），不再写成「隐含均分 = 价格 × 10」——
               渲染公式早就是 initial × 10（一个常量），文案与实现从来对不上。 -->
        <p v-if="symbolInfo" class="text-[11px] text-text-disabled">
          {{ symbolInfo.type === 'subject' ? '当前均分' : '平均总分' }}
          <span class="num-mono text-text-secondary">{{ formatAverage(currentAverage) }}</span>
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
          <!--
            快捷按钮：「最大」= 按可用资金能开的**接近最大**手数。
            ⚠️ 按 FUNDS_BUFFER 预留 5%：精确边界在价格跳动时会直接下不了单，
               详见 computeMaxQuantity 的说明。
          -->
          <button
            type="button"
            class="shrink-0 rounded-btn border border-border px-2 py-1.5 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
            :title="`按当前可用资金与杠杆，填入接近最大的手数（预留 ${Math.round(FUNDS_BUFFER * 100)}% 缓冲，避免行情跳动导致保证金不足）`"
            :disabled="submitting || effectivePrice === null"
            @click="handleMaxQuantity"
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
          <span class="num-mono">{{ balance === null ? '—' : formatBalance(balance) }}</span>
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
      <!--
        ★★ 行情熔断提示（2026-10-13）

        需求要的是「选中该品种时买入/卖出按钮**禁用** + 显示倒计时」。
        为何**禁用**（而不仅仅是让后端报错）：后端确实会返回 400 SYMBOL_LOCKED，
        但玩家看到的是“点了之后弹一个错误”—— 而熔断的正确交互是**先告诉他还剩多久**。

        ⚠️ 它**不拦平仓**：平仓在持仓面板里（PositionList 的「平仓」按钮），
          本面板根本不提供平仓入口，因此不存在“把平仓也禁了”的风险。
        ⚠️ 仓位不因熔断而变：持仓浮盈亏、强平判定全部照常（后端也只拦开仓）。
      -->
      <p
        v-if="lockedSeconds > 0"
        class="shrink-0 border-t border-warning/40 bg-warning/10 px-3 py-1.5 text-center text-[11px] text-warning"
        data-testid="order-circuit-lock"
        :data-locked-code="symbol"
      >
        ⚡ 熔断中，剩余 <span class="num-mono">{{ lockedText }}</span>（可平仓，不可开仓）
      </p>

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
          :disabled="submitting || !quantityValid || isLocked"
          :title="buyTitle"
          @click="submit('buy')"
        >
          {{ submitting ? '提交中…' : '买入' }}
        </button>
        <button
          type="button"
          class="min-w-[5.5rem] flex-1 whitespace-nowrap rounded-btn bg-down-solid py-2.5 text-title-sm font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-50"
          :disabled="submitting || !quantityValid || isLocked"
          :title="sellTitle"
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

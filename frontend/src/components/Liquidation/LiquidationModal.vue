<!--
  文件路径: frontend/src/components/Liquidation/LiquidationModal.vue
  用途: 强平弹窗 —— 全屏红底白字，显示亏损金额/强平价格/原因，3 秒倒计时后解锁确认按钮。

  需求对照
  ------------------------------------------------------------------
   · 全屏弹窗（Teleport 到 body）        → <Teleport to="body">
   · 显示：亏损金额（大字）、强平价格、原因 → 见模板
   · 全屏红底白字                        → 用**固定色**而不是主题变量（见下）
   · 3 秒倒计时不可关闭                   → 3 秒内：无按钮、Esc 无效、点遮罩无效
   · 3 秒后显示确认按钮                   → 倒计时归零后出现
   · 可选震动效果（CSS animation）        → shake 动画

  ★★★ 大字「本次亏损」的口径（A140，容易改错，所以写清楚）

    大字直接用后端的 `total_loss`（**不自己算**），它是：

        账户真实变化额 = −(平仓盈亏 − 平仓手续费 − 开仓手续费)

    为什么要把**开仓**手续费也减掉：开仓那笔费在开仓时就已从余额扣了，
    而玩家问的是“这一下我账户少了多少”。以前只减平仓费，
    弹窗写「亏 5,585」而账户实际少了 6,525（差 940 = 开仓费），
    玩家会以为系统算错账。

    ⚠️ **拆分行必须把三项都列出来**（平仓盈亏 / 开仓手续费 / 平仓手续费），
      否则「明细相加 ≠ 总数」—— 那比数字本身不准更糟（玩家会同时不信任两个数）。
      三者的关是：`总数 = |平仓盈亏| + 开仓费 + 平仓费`（亏损时）。

    ⚠️ 三项拆分值可能各自四舍五入过，相加与 `total_loss` 差 0.01 以内。
      因此**总数永远以 total_loss 为准**，拆分行只标注“约”。

  ★★ 三个关键设计决定

  1) **3 秒内不允许关闭，是刻意的**（不是偷懒）
     爆仓是本游戏最重的负面反馈。允许秒关会让人条件反射地按掉，
     完全没看清发生了什么 —— 而「看清损失」正是这个模拟盘的教育意义所在。
     3 秒是「读得完一行大字」的最短时间，也是我们能接受的最长强制等待。
     实现上同时挡住三条关闭路径：Esc 键、点遮罩、点关闭按钮（3 秒内根本不渲染按钮）。

  2) **颜色用固定值（红底白字），不跟随主题**
     这是本项目**唯一**不随主题变化的全屏画面。理由：
       · 浅色主题下的「淡红」在情绪冲击力上完全不够；
       · 这个画面的语义是「出事了」，不是「换个配色」。
     因此直接写死 #DC2626 底色 + 白字，在两种主题下表现一致。
     （UI 文档 6.6 对上天台/爆仓画面的要求也是「全屏红/黑」而非常规配色。）

  3) **去向决定按钮文案**（这是需求里三种文案的落点）
     后端在强平通知里给 `action_code`：
       buji    离开鹏城实验，前往布吉中学
       stay    留在深圳实验
       rooftop 上天台（→ 本组件关闭后由 RooftopScreen 接管）
     若后端没给（老数据/降级），则只显示「我知道了」，绝不猜测去向。

  ⚠️ 一个必须处理的契约细节：去向字段有两种形状
     导演强平/插针路径给的是**嵌套** `action: {code,label,...}`；
     自动强平路径给的是**扁平** `action_code` / `action_label`。
     本组件把两者都读，优先扁平（见 computed actionCode）。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { formatMoney, formatSigned, POSITION_SIDE_LABELS } from '@/utils/format'
// ★ 振动反馈（强平弹窗出现时震一下；开关/能力检测在该模块内部）
import { vibrateLiquidation } from '@/utils/haptics'
import { prefersReducedMotion } from '@/utils/motion'
import { usePositionStore, useSymbolStore } from '@/stores'
import type { WsLiquidationClosedItem } from '@/types/ws'

const positionStore = usePositionStore()
const symbolStore = useSymbolStore()

/** 强制不可关闭的时长（毫秒）。3 秒：读得完一行大字，又不至于让人烦躁。 */
const LOCK_MS = 3000

/** 当前展示的通知（从 store 里取一次，避免中途被新通知替换掉画面） */
const notice = ref<ReturnType<typeof positionStore.consumeLiquidation>>(null)

/** 是否可见 */
const visible = ref(false)

/** 剩余锁定毫秒（每 100ms 递减，用于倒计时显示与进度条） */
const remainingMs = ref(LOCK_MS)

/** 倒计时定时器 */
let tickTimer: number | null = null

/** 3 秒锁定是否已过（过了才显示确认按钮） */
const unlocked = computed(() => remainingMs.value <= 0)

/** 倒计时秒数（用于显示「3」） */
const countdownSeconds = computed(() => Math.ceil(remainingMs.value / 1000))

/** 锁定进度（1 → 0，用于进度条宽度） */
const progress = computed(() => Math.max(0, remainingMs.value / LOCK_MS))

/**
 * ★★ 是否因「减少动态效果」而关掉了震动动画（2026-10-13，回应彩排 P2 #3）。
 *
 * 【为什么要把它显示出来】
 *   彩排报告写「弹窗内所有元素 animationName 均为 none」，于是看起来像
 *   “震动没做”。实际上震动**一直都在**（`.liq-shaking` 的 `liq-shake` 关键帧），
 *   只是被下面这条无障碍规则关掉了：
 *       @media (prefers-reduced-motion: reduce) { .liq-shaking { animation: none } }
 *   而**无头浏览器/自动化环境常常报告 reduce**（保存动画会干扰截图与稳定性），
 *   于是“开着减少动态效果的机器”上永远看不到抖动 —— 却看不出原因。
 *
 *   现在把事实写到 DOM 属性上，任何人一眼能判：
 *     document.querySelector('.liq-root').dataset.motion  →  'reduced' | 'full'
 *     并在 Console 里可直接验：matchMedia('(prefers-reduced-motion: reduce)').matches
 *
 * ⚠️ 注意：**不会**因为“拍摄需要”而去掉无障碍适配 ——
 *   那是前庭敏感用户的真实需求（用户明确要求保留）。
 *   若拍摄机器被设成了“减少动态效果”，请改系统设置，而不是改代码。
 */
const motionReduced = computed(() => prefersReducedMotion())

/** 去向代码（兼容扁平与嵌套两种形状，见文件头说明） */
const actionCode = computed<string | null>(() => {
  const data = notice.value
  if (!data) return null
  return data.action_code ?? data.action?.code ?? null
})

/** 去向文案（后端给的中文优先；没给则用本地兜底表） */
const actionLabel = computed<string | null>(() => {
  const data = notice.value
  if (!data) return null
  const fromServer = data.action_label ?? data.action?.label
  if (fromServer) return fromServer

  switch (actionCode.value) {
    case 'buji':
      return '离开鹏城实验，前往布吉中学'
    case 'stay':
      return '留在深圳实验'
    case 'rooftop':
      return '上天台'
    default:
      return null
  }
})

/** 是否上天台（true 时本组件只管展示，关闭后由 RooftopScreen 接手） */
const isRooftop = computed(() => actionCode.value === 'rooftop')

/**
 * 亏损金额（正数展示；后端 total_loss 为负表示亏损）。
 *
 * ★ 后端现在传的是**净盈亏（含手续费）** = 平仓盈亏 − 手续费。
 *   以前传的是毛盈亏，玩家会疑惑“我明明只亏了 2.95，怎么余额少了更多”。
 */
const lossAmount = computed(() => {
  const value = notice.value?.total_loss
  if (typeof value !== 'number' || !Number.isFinite(value)) return null
  return Math.abs(value)
})

/**
 * 亏损拆分文本（如「平仓盈亏 −2.16 · 开仓手续费 0.79 · 平仓手续费 0.79」）。
 *
 * ★★ 为什么必须把**开仓手续费**也列出来（A140）：
 *   大字（total_loss）已经把开仓费算进去了，如果这里只写「平仓盈亏 + 平仓手续费」，
 *   玩家自己一加会发现**对不上**（差的就是开仓费）——
 *   那比数字不准更糟：他会同时怀疑这两个数。
 *
 * 容错：旧后端（或降级路径）可能不给 `open_fee`，
 *   那就**不显示开仓费这一段**（而不是当成 0 显示“开仓手续费 0.00”去凑数）。
 *
 * 两个值都有且至少一个非零时才显示 —— 数据缺失时不编数字（宁可不显示）。
 */
const lossBreakdown = computed<string | null>(() => {
  const data = notice.value
  if (!data) return null
  const pnl = data.pnl
  const fee = data.fee
  if (typeof pnl !== 'number' || typeof fee !== 'number') return null
  if (pnl === 0 && fee === 0) return null

  const parts = [`平仓盈亏 ${formatMoney(pnl)}`]
  const openFee = data.open_fee
  if (typeof openFee === 'number' && Number.isFinite(openFee) && openFee !== 0) {
    parts.push(`开仓手续费 ${formatMoney(openFee)}`)
  }
  parts.push(`平仓手续费 ${formatMoney(fee)}`)
  return parts.join(' · ')
})

/** 被强平的持仓明细（含强平价） */
const closedItems = computed<WsLiquidationClosedItem[]>(() => notice.value?.closed ?? [])

/**
 * 主强平价格：取金额最大的那笔的平仓价。
 *
 * 为什么取「最大的一笔」而不是平均：多笔被同时强平时，
 * 平均价是一个现实中不存在的数；而「你最大那笔被 7.85 强平了」
 * 是玩家真正关心的信息。
 */
const primaryClosePrice = computed<number | null>(() => {
  const items = closedItems.value
  if (items.length === 0) return null

  let best = items[0]
  for (const item of items) {
    if (Math.abs(item.quantity * item.close_price) > Math.abs(best.quantity * best.close_price)) {
      best = item
    }
  }
  return best.close_price
})

/** 原因文案：后端 message 优先，其次按 reason 映射，最后给通用文案 */
const reasonText = computed(() => {
  const data = notice.value
  if (!data) return ''
  if (data.message) return data.message

  switch (data.reason) {
    case 'liquidation_insufficient':
      return '保证金率低于 0.5%，已被强制平仓'
    case 'insert_pin':
      return '行情剧烈波动（插针）触发强制平仓'
    case 'loan_overdue':
      return '贷款逾期未还，强制平仓'
    default:
      return '保证金不足，已被强制平仓'
  }
})

/** 强平后余额（可能为负） */
const balanceAfter = computed<number | null>(() =>
  typeof notice.value?.balance_after === 'number' ? notice.value.balance_after : null,
)

// ===========================================================================
// 生命周期与倒计时
// ===========================================================================
function stopTimer(): void {
  if (tickTimer !== null) {
    window.clearInterval(tickTimer)
    tickTimer = null
  }
}

function startCountdown(): void {
  stopTimer()
  remainingMs.value = LOCK_MS

  const startedAt = Date.now()
  tickTimer = window.setInterval(() => {
    const elapsed = Date.now() - startedAt
    remainingMs.value = Math.max(0, LOCK_MS - elapsed)
    if (remainingMs.value <= 0) {
      stopTimer()
    }
  }, 100)
}

/** 打开弹窗（消费一条通知） */
function open(): void {
  const data = positionStore.consumeLiquidation()
  if (!data) return

  notice.value = data
  visible.value = true
  startCountdown()

  /**
   * ★ 振动反馈（用户明确要求「只做这两处」之一）。
   *
   * 为什么值得震：爆仓是**不可逆**的损失，而且玩家此刻很可能正在看别处
   * （手机上是全屏抽屉/图表模式，他不一定盯着弹窗区域）。
   * 震一下是唯一能“把注意力拉回来”的手段。
   *
   * ⚠️ 必须放在 open() 里（而不是 watcher 里）：
   *    挂载时的接管路径（onMounted）也走 open()，两处共用一份，不会漏震也不会震两次。
   * ⚠️ 开关与能力检测都在 vibrateLiquidation 内部（见 utils/haptics）：
   *    桌面浏览器/iOS Safari 没有 Vibration API，那里会安静地返回 false。
   */
  vibrateLiquidation()
}

/** 关闭（仅解锁后可用） */
function close(): void {
  if (!unlocked.value) return

  // ★ 上天台时把通知**移交给上天台画面**（见 store 里 rooftopNotice 的说明）。
  //   必须在清空 notice 之前拿住它，否则移交的数据就没了。
  const data = notice.value
  if (data && isRooftop.value) {
    positionStore.handoffRooftop(data)
  }

  visible.value = false
  notice.value = null
  stopTimer()
}

/**
 * 键盘拦截：锁定期间屏蔽 Escape 等关闭键。
 *
 * 用 capture 阶段监听，确保比 Element Plus 等库自己的 Esc 处理更早拿到事件。
 */
function handleKeydown(event: KeyboardEvent): void {
  if (!visible.value) return
  if (unlocked.value) return
  if (event.key === 'Escape' || event.key === 'Esc') {
    event.preventDefault()
    event.stopPropagation()
  }
}

// ---- 监听 store 里的新通知 ----
watch(
  () => positionStore.pendingLiquidation,
  (next) => {
    // 已有弹窗在展示时不打断（避免第二条通知把第一条画面顶掉）
    if (next && !visible.value) {
      open()
    }
  },
  { deep: true },
)

onMounted(() => {
  window.addEventListener('keydown', handleKeydown, true)

  // 挂载时可能已经有待处理的通知（例如 App 先挂载、WS 后到；或热更新）
  if (positionStore.pendingLiquidation && !visible.value) {
    open()
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown, true)
  stopTimer()
})
</script>

<template>
  <!--
    Teleport 到 body：弹窗必须脱离页面的 stacking context 与 overflow 容器，
    否则会被 z-index 或 overflow:hidden 裁切（本项目主体是 flex 布局，很容易踩到）。
  -->
  <Teleport to="body">
    <Transition name="liq-fade">
      <div
        v-if="visible"
        class="liq-root fixed inset-0 z-[3000] flex flex-col items-center justify-center overflow-hidden"
        :class="{ 'liq-shaking': !unlocked }"
        :data-motion="motionReduced ? 'reduced' : 'full'"
        :data-shake="!unlocked ? 'on' : 'off'"
        role="alertdialog"
        aria-modal="true"
        :aria-label="isRooftop ? '已爆仓，即将上天台' : '已爆仓'"
      >
        <div class="flex max-w-2xl flex-col items-center gap-4 px-6 text-center">
          <!-- ---------- 标题 ---------- -->
          <div class="text-[11px] uppercase tracking-[0.3em] text-white/70">
            {{ notice && notice.by_director ? '导演强平' : '强制平仓' }}
          </div>

          <!-- ---------- 大字：亏损金额（净额，含开仓 + 平仓两份手续费）---------- -->
          <div class="flex flex-col items-baseline gap-1">
            <!--
              标题写「含手续费」而不是「含平仓手续费」：两份费都含在内。
              ★ 这个数与账户实际减少额是**同一个数**（A140），可以拿着去对账。
            -->
            <div class="text-caption text-white/80">本次亏损（含手续费）</div>
            <div class="num-mono text-[56px] font-bold leading-none text-white drop-shadow-lg">
              {{ lossAmount === null ? '—' : formatMoney(lossAmount) }}
            </div>
            <!-- 拆分：让玩家能自己对上帐（平仓盈亏 + 开仓费 + 平仓费） -->
            <div v-if="lossBreakdown" class="num-mono text-[11px] text-white/70">
              {{ lossBreakdown }}
            </div>
          </div>

          <!-- ---------- 强平价格 ---------- -->
          <div class="flex flex-wrap items-baseline justify-center gap-x-6 gap-y-1 text-white/90">
            <div class="flex items-baseline gap-2">
              <span class="text-caption text-white/70">强平价格</span>
              <span class="num-mono text-num-md">
                {{ primaryClosePrice === null ? '—' : formatMoney(primaryClosePrice) }}
              </span>
            </div>
            <div v-if="balanceAfter !== null" class="flex items-baseline gap-2">
              <span class="text-caption text-white/70">强平后余额</span>
              <span
                class="num-mono text-num-md"
                :class="balanceAfter < 0 ? 'font-bold text-white' : ''"
              >
                {{ formatMoney(balanceAfter) }}
              </span>
            </div>
          </div>

          <!-- ---------- 原因 ---------- -->
          <p class="max-w-md text-body leading-relaxed text-white/90">{{ reasonText }}</p>

          <!-- ---------- 被强平的持仓明细 ---------- -->
          <div
            v-if="closedItems.length > 0"
            class="w-full max-w-lg rounded-card border border-white/25 bg-white/10 px-3 py-2 text-left"
          >
            <div class="mb-1 text-[11px] text-white/70">
              被强平 {{ notice?.closed_count ?? closedItems.length }} 笔
            </div>
            <div
              v-for="(item, index) in closedItems"
              :key="index"
              class="flex items-center justify-between gap-3 py-0.5 text-[11px]"
            >
              <span class="flex items-center gap-2">
                <span class="text-white">{{ symbolStore.nameOf(item.symbol) }}</span>
                <span class="text-white/70">
                  {{ POSITION_SIDE_LABELS[item.side] ?? item.side }}
                </span>
              </span>
              <span class="num-mono text-white/90">
                {{ item.quantity }} 手 @ {{ formatMoney(item.close_price) }}
              </span>
              <span class="num-mono text-white/90">{{ formatSigned(item.pnl) }}</span>
            </div>
          </div>

          <!-- ---------- 去向 ---------- -->
          <div v-if="actionLabel" class="flex flex-col items-center gap-1">
            <div class="text-caption text-white/70">
              {{ isRooftop ? '你的去向' : '结算后去向' }}
            </div>
            <div class="text-title-md font-medium text-white">{{ actionLabel }}</div>
          </div>

          <!-- ---------- 3 秒锁定：倒计时 + 进度条 ---------- -->
          <div v-if="!unlocked" class="mt-1 flex w-56 flex-col items-center gap-2">
            <div class="num-mono text-caption text-white/80">
              {{ countdownSeconds }} 秒后可确认…
            </div>
            <div class="h-1 w-full overflow-hidden rounded-full bg-white/25">
              <div
                class="h-full rounded-full bg-white transition-all duration-100 ease-linear"
                :style="{ width: `${progress * 100}%` }"
              />
            </div>
          </div>

          <!-- ---------- 确认按钮（3 秒后出现） ---------- -->
          <button
            v-else
            type="button"
            class="liq-button mt-1 rounded-btn bg-white px-8 py-2.5 text-title-sm font-medium text-[#DC2626] shadow-lg transition-transform hover:scale-[1.03] focus:outline-none focus:ring-2 focus:ring-white/70"
            @click="close"
          >
            {{ isRooftop ? '继续' : '我知道了' }}
          </button>
        </div>

        <!-- ---------- 底部免责声明（项目硬性要求） ---------- -->
        <div
          class="absolute bottom-4 left-0 right-0 px-6 text-center text-[11px] leading-relaxed text-white/60"
        >
          本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/*
  全屏红底：刻意用固定色值而非主题变量。
  理由见文件头说明 2 —— 这个画面在两种主题下都必须是同样强烈的红。
  用渐变压暗四角，让中间的白色数字更聚焦。
*/
.liq-root {
  background:
    radial-gradient(circle at 50% 42%, #ef4444 0%, #dc2626 45%, #7f1d1d 100%);
}

/*
  震动效果：横向小幅位移 + 轻微旋转。
  为什么用 animation 而不是 transition：需要「来回多次」的连续抖动，
  transition 只能表达一次状态变化。
  为什么只在锁定期抖动：3 秒后画面必须稳定下来，否则玩家看不清按钮。
  prefers-reduced-motion 下会关掉（见下方媒体查询）—— 对前庭敏感的用户，
  强动画可能引起不适，这属于无障碍要求。
*/
.liq-shaking {
  animation: liq-shake 0.45s cubic-bezier(0.36, 0.07, 0.19, 0.97) 2;
}

@keyframes liq-shake {
  0%,
  100% {
    transform: translate3d(0, 0, 0) rotate(0deg);
  }
  10% {
    transform: translate3d(-8px, 0, 0) rotate(-0.4deg);
  }
  30% {
    transform: translate3d(7px, 0, 0) rotate(0.4deg);
  }
  50% {
    transform: translate3d(-5px, 0, 0) rotate(-0.3deg);
  }
  70% {
    transform: translate3d(4px, 0, 0) rotate(0.2deg);
  }
  90% {
    transform: translate3d(-2px, 0, 0) rotate(0deg);
  }
}

/* 确认按钮出现的轻微强调 */
.liq-button {
  animation: liq-pop 0.24s ease-out;
}

@keyframes liq-pop {
  from {
    opacity: 0;
    transform: scale(0.92);
  }
  to {
    opacity: 1;
    transform: scale(1);
  }
}

/* 弹窗淡入 */
.liq-fade-enter-active,
.liq-fade-leave-active {
  transition: opacity 0.18s ease;
}

.liq-fade-enter-from,
.liq-fade-leave-to {
  opacity: 0;
}

/* 无障碍：用户要求减少动态效果时关掉震动与缩放 */
@media (prefers-reduced-motion: reduce) {
  .liq-shaking {
    animation: none;
  }

  .liq-button {
    animation: none;
  }
}
</style>

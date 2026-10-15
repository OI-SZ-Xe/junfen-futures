<!--
  文件路径: frontend/src/components/Rooftop/RooftopScreen.vue
  用途: 上天台画面 —— 全屏黑屏、48px 大字、小故事文本、3 秒后出现「重新开始」。

  需求对照
  ------------------------------------------------------------------
   · 全屏黑屏                    → 固定黑底（不跟随主题，理由同强平弹窗）
   · 大字「上天台」（48px）        → text-[48px]
   · 小故事文本（斜体）           → italic + 分行逐句淡入
   · 3 秒后显示「重新开始」按钮     → 与强平弹窗同一套锁定期机制
   · 点击后调重置逻辑             → positionStore.resetAccount()

  ★★ 触发条件：只有真上天台才显示
     后端的去向判定（services/liquidation.py::decide_outcome_code）：
       1) assets < 0  → rooftop（★★ 穿仓优先，不看欠款）
       2) 无欠款：assets == 0 → buji 布吉 ｜ assets > 0 → stay 留在实验
       3) 有欠款：还得上（还完归零→buji / 有剩余→stay）｜ 还不上 → rooftop
     本画面只在 rooftop 时显示。

  ⚠️ 口径于 2026-10-15 **修正过**（帮助页也已同步）：
     旧口径把「资产<0」与「资产=0」混为一个条件（`assets <= 0`），
     于是**穿仓被判成“归零出局（布吉）”**，本画面反而不会出现 ——
     现场症状：总资产 -2.44e12、总欠款 0 → 系统说「离开鹏城实验」。
     正确规则：**穿仓（资产<0）就是上天台**，不需要欠款也算。
     所以本画面出现的前提是「资产 < 0 **或** 资产 < 欠款」。

  ★ 关于「重不重置」的最新规则（已变更，旧注释已废弃）：
     重置门槛现在是「只要没被封禁就能重置（随时可重开）」——
     旧规则「必须资不抵债才能重置」已废弃，因为它会诱导玩家为了重开而故意爆仓，
     与本项目「看清杠杆后果」的教育目的相背。详见 services/account.py 与
     core/exceptions.AccountResetNotAllowedError。
     因此本画面上点「重新开始」**不会**被后端以「不欠债」为由拒绝。

  ★ 为什么故事文本要逐句淡入
     这是游戏里唯一一处叙事时刻（灵感来自《FX 战士久留美》）。
     一次性全部显示会像一段说明文字，逐句淡入才像「旁白在说话」。
     总时长控制在 1.5 秒内 —— 玩家刚爆仓，情绪已经够重，
     叙事不该变成等待。

  ★ 重置是不可逆的，所以按钮要二次确认
     文本里明确写清「余额回到 100,000、持仓清空、欠款免除」，
     让玩家在点之前就知道会发生什么。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { useEndingStore, usePositionStore } from '@/stores'
import { formatMoney } from '@/utils/format'
// ★ 振动反馈（上天台画面出现时用心跳式节奏；开关/能力检测在该模块内部）
import { vibrateRooftop } from '@/utils/haptics'

const positionStore = usePositionStore()
/** 用于登记「rooftop 结局已解锁」（见 open() 内说明） */
const endingStore = useEndingStore()

/** 强制不可操作的时长（毫秒）—— 与强平弹窗保持一致的手感 */
const LOCK_MS = 3000

/** 是否可见 */
const visible = ref(false)

/** 剩余锁定毫秒 */
const remainingMs = ref(LOCK_MS)

/** 倒计时定时器 */
let tickTimer: number | null = null

/** 叙事句淡入的定时器集合 */
const textTimers: number[] = []

/** 已显示的叙事句数（逐句淡入） */
const revealedLines = ref(0)

/** 重置中（防重复点击） */
const resetting = ref(false)

/** 重置结果（成功后在画面上展示「你被清掉了什么」） */
const resetResult = ref<Awaited<ReturnType<typeof positionStore.resetAccount>>>(null)

/** 3 秒锁定是否已过 */
const unlocked = computed(() => remainingMs.value <= 0)

/** 倒计时秒数 */
const countdownSeconds = computed(() => Math.ceil(remainingMs.value / 1000))

/** 锁定进度（1 → 0） */
const progress = computed(() => Math.max(0, remainingMs.value / LOCK_MS))

/**
 * 叙事文本。
 *
 * 文案按需求提供，逐句排列：
 *   「你借了 200,000，亏光了所有。
 *     你站在鹏城实验的天台上，想起了久留美。
 *     她说：只要还有一口气，就要继续赌下去。」
 *
 * ⚠️ 第一句里的金额用**实际欠款/亏损**替换占位符，而不是写死 200,000 ——
 *    玩家借了多少、亏了多少是他自己的故事，写死会立刻出戏。
 *    取不到时回退到需求给的原文案。
 */
const storyLines = computed<string[]>(() => {
  const before = positionStore.summary?.balance ?? null
  // 用「重置前余额的绝对值」近似玩家亏掉的规模（余额为负 = 资不抵债）
  const lostText =
    before !== null && before < 0
      ? formatMoney(Math.abs(before))
      : null

  return [
    lostText
      ? `${lostText}，你亏光了所有。`
      : '你借了很多钱，亏光了所有。',
    '你站在鹏城实验的天台上，想起了久留美。',
    '她说：只要还有一口气，就要继续赌下去。',
  ]
})

// ===========================================================================
// 倒计时与叙事
// ===========================================================================
function stopTimers(): void {
  if (tickTimer !== null) {
    window.clearInterval(tickTimer)
    tickTimer = null
  }
  while (textTimers.length > 0) {
    const id = textTimers.pop()
    if (id !== undefined) window.clearTimeout(id)
  }
}

function startCountdown(): void {
  stopTimers()
  remainingMs.value = LOCK_MS
  revealedLines.value = 0

  // ---- 叙事逐句淡入：每句间隔 480ms（总计约 1.4s，锁定期内播完）----
  storyLines.value.forEach((_, index) => {
    const id = window.setTimeout(() => {
      revealedLines.value = index + 1
    }, index * 480)
    textTimers.push(id)
  })

  // ---- 锁定倒计时 ----
  const startedAt = Date.now()
  tickTimer = window.setInterval(() => {
    const elapsed = Date.now() - startedAt
    remainingMs.value = Math.max(0, LOCK_MS - elapsed)
    if (remainingMs.value <= 0) {
      stopTimers()
    }
  }, 100)
}

/** 打开画面 */
function open(): void {
  visible.value = true
  resetResult.value = null

  // -------------------------------------------------------------------------
  // ★ 登记「rooftop 结局已解锁」
  //
  //   本画面**就是** rooftop 结局的叙事展示（比 EndingModal 更完整）。
  //   若不在这里登记，就会出现：
  //     爆仓 → 看到上天台画面 → 之后在个人中心点「重新开始」看结局时，
  //     又被告知「首次解锁上天台」—— 明明是第二次看到，徽标却说首次。
  //
  //   ⚠️ 这里刻意**不**弹 EndingModal：玩家刚刚就在看上天台画面，
  //      再叠一层「你上天台了」的弹窗是重复且扰人的。
  //      所以本画面保留自己的重置流程，只把「已解锁」记录同步过去。
  // -------------------------------------------------------------------------
  endingStore.recordOutcomeSeen('rooftop')

  /**
   * ★ 振动反馈（用户明确要求「只做这两处」之二）。
   *
   * 为什么这里用「心跳式」长节奏（[100,100,100,100,200]）而不是单次长震：
   *   · 它就是「上天台」这个梗的叙事高潮 —— 单次震动显得平淡；
   *   · 心跳节奏在触感上更像“事情变严重了”，与画面上的逐句淡入叙事同步。
   *
   * ⚠️ 放在 open() 而不是 watcher：onMounted 的接管路径也走 open()，
   *    两处共用一份，不会漏震也不会重复震。
   * ⚠️ 开关与能力检测在 vibrateRooftop 内部（见 utils/haptics）。
   */
  vibrateRooftop()

  startCountdown()
}

/** 关闭画面（重置成功后调用） */
function close(): void {
  visible.value = false
  stopTimers()
}

// ===========================================================================
// 重置（「重新开始」）
// ===========================================================================
async function handleRestart(): Promise<void> {
  if (!unlocked.value || resetting.value) return

  // 已重置过：直接关闭（避免重复请求 —— 重置只有第一次是有效的）
  if (resetResult.value) {
    dismiss()
    return
  }

  try {
    await ElMessageBox.confirm(
      '重新开始会：\n' +
        '· 余额恢复到 100,000\n' +
        '· 清空全部持仓\n' +
        '· 免除全部欠款\n' +
        '· 重置次数 +1\n\n' +
        '成交记录与结算单会保留。此操作不可撤销，确定吗？',
      '重新开始',
      {
        confirmButtonText: '重新开始',
        cancelButtonText: '再想想',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return // 玩家选择「再想想」
  }

  resetting.value = true
  try {
    const result = await positionStore.resetAccount()

    if (!result) {
      // 失败原因由后端给出（如「未资不抵债，无法重置」）
      ElMessage.error(positionStore.lastError ?? '重置失败')
      return
    }

    resetResult.value = result
    ElMessage.success(result.message || '已重新开始')

    // 成功后**不立即关闭**：先把「你被清掉了什么」展示出来，
    // 让玩家确认真实发生了重置，再由他自己点「回到交易大厅」。
    // （直接闪回大厅会让人怀疑「到底重置成功了吗」）
  } finally {
    resetting.value = false
  }
}

// ===========================================================================
// 生命周期
// ===========================================================================
/**
 * 监听「上天台通知」。
 *
 * ★ 时序完全由**强平弹窗移交**驱动（见 store 里 rooftopNotice 的说明）：
 *     收到强平 → 弹窗展示（3 秒锁定）→ 玩家确认关闭
 *        → 若去向是 rooftop，弹窗调用 handoffRooftop()
 *        → 本画面的 watcher 被触发 → 展示
 *   好处：与组件挂载顺序无关，也不会两个画面叠在一起。
 */
watch(
  () => positionStore.rooftopNotice,
  (next) => {
    if (next && !visible.value) {
      open()
    }
  },
  { deep: true },
)

/** 关闭本画面（消费掉通知，避免重复弹） */
function dismiss(): void {
  positionStore.consumeRooftop()
  close()
}

onMounted(() => {
  // 挂载时若已经有待展示的上天台通知（例如热更新后），直接接管
  if (positionStore.rooftopNotice && !visible.value) {
    open()
  }
})

onBeforeUnmount(() => {
  stopTimers()
})
</script>

<template>
  <Teleport to="body">
    <Transition name="rooftop-fade">
      <div
        v-if="visible"
        class="rooftop-root fixed inset-0 z-[3100] flex flex-col items-center justify-center overflow-hidden bg-black"
        role="dialog"
        aria-modal="true"
        aria-label="上天台"
      >
        <div class="flex w-full max-w-xl flex-col items-center gap-6 px-8 text-center">
          <!-- ---------- 大字「上天台」（48px） ---------- -->
          <h1
            class="rooftop-title select-none text-[48px] font-bold leading-none tracking-[0.2em] text-white"
          >
            上天台
          </h1>

          <!-- ---------- 小故事文本（斜体，逐句淡入） ---------- -->
          <div class="flex min-h-[96px] flex-col gap-2">
            <p
              v-for="(line, index) in storyLines"
              :key="index"
              class="rooftop-line italic leading-relaxed text-white/75"
              :class="{ 'rooftop-line--shown': index < revealedLines }"
            >
              {{ line }}
            </p>
          </div>

          <!-- ---------- 重置结果（成功后展示「你被清掉了什么」） ---------- -->
          <div
            v-if="resetResult"
            class="w-full max-w-md rounded-card border border-white/20 bg-white/[0.06] px-4 py-3 text-left text-[11px] leading-relaxed text-white/80"
          >
            <div class="mb-1 text-white">已重新开始（第 {{ resetResult.reset_count }} 次）</div>
            <div class="num-mono">
              余额 {{ formatMoney(resetResult.balance_before) }} →
              {{ formatMoney(resetResult.balance_after) }}
            </div>
            <div>清除持仓 {{ resetResult.closed_positions }} 笔</div>
            <div>取消挂单 {{ resetResult.cancelled_orders }} 笔</div>
            <div>
              结清贷款 {{ resetResult.cleared_loans }} 笔，免除欠款
              <span class="num-mono">{{ formatMoney(resetResult.waived_debt) }}</span>
            </div>
            <div
              v-if="resetResult.unlocked.length > 0"
              class="mt-1 text-white"
            >
              🏆 解锁成就：{{ resetResult.unlocked.map((item) => item.name).join('、') }}
            </div>
          </div>

          <!-- ---------- 3 秒锁定：倒计时 ---------- -->
          <div v-if="!unlocked" class="flex w-48 flex-col items-center gap-2">
            <div class="num-mono text-[11px] text-white/60">
              {{ countdownSeconds }} 秒后可以重新开始…
            </div>
            <div class="h-px w-full overflow-hidden bg-white/20">
              <div
                class="h-full bg-white/70 transition-all duration-100 ease-linear"
                :style="{ width: `${progress * 100}%` }"
              />
            </div>
          </div>

          <!-- ---------- 按钮（3 秒后出现） ---------- -->
          <div v-else class="flex items-center gap-3">
            <!-- 已重置：只提供「回到交易大厅」 -->
            <button
              v-if="resetResult"
              type="button"
              class="rounded-btn bg-white px-6 py-2 text-body font-medium text-black transition-transform hover:scale-[1.03] focus:outline-none focus:ring-2 focus:ring-white/60"
              @click="dismiss"
            >
              回到交易大厅
            </button>

            <!-- 未重置：提供「重新开始」（主）+「留在天台」（次） -->
            <template v-else>
              <button
                type="button"
                class="rounded-btn border border-white/30 px-5 py-2 text-body text-white/70 transition-colors hover:bg-white/10 hover:text-white disabled:cursor-not-allowed disabled:opacity-50"
                :disabled="resetting"
                title="暂不重置，先看看行情（持仓已被强平，余额仍为负）"
                @click="dismiss"
              >
                再想想
              </button>
              <button
                type="button"
                class="rounded-btn bg-white px-6 py-2 text-body font-medium text-black transition-transform hover:scale-[1.03] focus:outline-none focus:ring-2 focus:ring-white/60 disabled:cursor-not-allowed disabled:opacity-50"
                :disabled="resetting"
                @click="handleRestart"
              >
                {{ resetting ? '重置中…' : '重新开始' }}
              </button>
            </template>
          </div>

          <!-- ---------- 免责声明（项目硬性要求） ---------- -->
          <p class="mt-2 text-[11px] leading-relaxed text-white/40">
            本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。
          </p>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/*
  全屏纯黑：与强平弹窗同理，这是叙事画面，不跟随主题。
  用一层极淡的径向渐变做出「天台夜空的压迫感」，纯 #000 会显得像加载失败。
*/
.rooftop-root {
  background:
    radial-gradient(ellipse at 50% 120%, #1a1a1a 0%, #0a0a0a 45%, #000 100%);
}

/* 大字：轻微呼吸感的入场 */
.rooftop-title {
  animation: rooftop-title-in 1.1s ease-out both;
  text-shadow: 0 0 40px rgba(255, 255, 255, 0.18);
}

@keyframes rooftop-title-in {
  from {
    opacity: 0;
    transform: translateY(10px) scale(0.96);
    letter-spacing: 0.5em;
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
    letter-spacing: 0.2em;
  }
}

/* 叙事句：默认隐藏，加上 --shown 后淡入 */
.rooftop-line {
  opacity: 0;
  transform: translateY(6px);
  transition:
    opacity 0.6s ease,
    transform 0.6s ease;
}

.rooftop-line--shown {
  opacity: 1;
  transform: translateY(0);
}

.rooftop-fade-enter-active,
.rooftop-fade-leave-active {
  transition: opacity 0.35s ease;
}

.rooftop-fade-enter-from,
.rooftop-fade-leave-to {
  opacity: 0;
}

/* 无障碍：减少动态效果时取消标题动画与逐句位移 */
@media (prefers-reduced-motion: reduce) {
  .rooftop-title {
    animation: none;
  }

  .rooftop-line {
    transition: opacity 0.2s ease;
    transform: none;
  }
}
</style>

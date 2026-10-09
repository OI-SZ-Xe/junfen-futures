<!--
  文件路径: frontend/src/components/Ending/EndingModal.vue
  用途: 「本轮结局」全屏画面 —— 玩家点「重新开始」时先展示这一轮怎么结束的。

  设计要点
  ------------------------------------------------------------------
  1) **全屏叙事画面，不跟随主题**
     与 LiquidationModal / RooftopScreen 同理：这是叙事时刻，不是信息面板。
     上天台用红底，其余两类用深色底（用户确认的视觉规则）。
     两种底都足够深，所以文字统一用白色，不引入主题变量（避免浅色主题下
     变成「白底白字」—— 这正是本轮修复的那个 P0 bug 的成因）。

  2) **数字用等宽字体（num-mono）**
     资产/欠款/免债额都需要对齐比较，比例字体下位数不同会跳。

  3) **「首次解锁」徽标**
     由 stores/ending.ts 依据本地记录决定（localStorage，仅 UI 徽标，
     不跨设备 —— 该取舍写在 storage.ts 的 ENDINGS_SEEN 注释里）。

  4) **重置成功后不直接关闭**
     先展示「你被清掉了什么」（清除持仓数 / 结清贷款数 / 免掉多少钱），
     再由玩家点「回到交易大厅」。直接闪回大厅会让人怀疑「到底重置成功没有」。

  免责声明：项目硬性要求，片头片尾都要有 → 本画面底部常驻。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'

import { useEndingStore } from '@/stores/ending'
import { usePositionStore } from '@/stores/position'
import { formatMoney } from '@/utils/format'

const router = useRouter()
const endingStore = useEndingStore()
const positionStore = usePositionStore()

/** 是否正在执行重置（防连点） */
const resetting = computed(() => endingStore.resetting)
/** 重置是否已完成（完成后按钮变成「回到交易大厅」） */
const done = computed(() => endingStore.resetResult !== null)

/**
 * 结局标题与故事。
 *
 * ⚠️ `story` 取自 store 的 ref，而不是在这里用 Math.random 生成 ——
 *    组件重渲染（loading 闪烁、响应式更新）会让随机结果变化，
 *    玩家会看到文字在跳。随机只在 store.open() 里发生一次。
 */
const title = computed(() => endingStore.title)
const subtitle = computed(() => endingStore.subtitle)
const story = computed(() => endingStore.story)
const isRooftop = computed(() => endingStore.isRooftop)
const outcome = computed(() => endingStore.outcome)
const resetResult = computed(() => endingStore.resetResult)

/** 拉取失败（后端不可用）：标题回退，不让画面变成空白 */
const failed = computed(() => endingStore.visible && outcome.value === null && !endingStore.loading)

// ---------------------------------------------------------------------------
// 键盘：Esc 关闭（仅在未重置时允许）
// ---------------------------------------------------------------------------
function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && !resetting.value && !done.value) {
    endingStore.close()
  }
}

watch(
  () => endingStore.visible,
  (visible) => {
    if (visible) window.addEventListener('keydown', onKeydown)
    else window.removeEventListener('keydown', onKeydown)
  },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})

// ---------------------------------------------------------------------------
// 动作
// ---------------------------------------------------------------------------
/** 「先看看」：不重置，关闭画面（保留当前账号状态） */
function handleLater(): void {
  endingStore.close()
}

/** 「再来一局」：执行重置 */
async function handleRestart(): Promise<void> {
  // positionStore.resetAccount() 内部已经「同步余额 + 清缓存 + 重拉持仓」，
  // 所以这里不需要再刷一次 —— 重复拉取只会多两次请求。
  const result = await endingStore.reset()
  if (!result) {
    // 失败原因由后端给出（唯一可能的拒绝原因是账号被封禁）
    ElMessage.error(positionStore.lastError ?? '重置失败，请稍后再试')
    return
  }
  ElMessage.success(result.message || '已重新开始')
}

/** 重置完成后回到交易大厅并关闭画面 */
function handleBackToHall(): void {
  endingStore.close()
  void router.push('/')
}
</script>

<template>
  <Teleport to="body">
    <Transition name="ending-fade">
      <div
        v-if="endingStore.visible"
        class="ending-root fixed inset-0 z-[3200] flex flex-col items-center justify-center overflow-y-auto"
        :class="isRooftop ? 'ending-root--rooftop' : 'ending-root--neutral'"
        role="dialog"
        aria-modal="true"
        :aria-label="failed ? '本轮结局' : title"
      >
        <div class="flex w-full max-w-lg flex-col items-center gap-5 px-6 py-10 text-center">
          <!-- ---------- 首次解锁徽标 ---------- -->
          <div
            v-if="endingStore.isFirstUnlock"
            class="rounded-full border border-yellow-300/60 bg-yellow-300/15 px-3 py-1 text-[11px] tracking-widest text-yellow-200"
          >
            ★ 首次解锁
          </div>

          <!-- ---------- 大字标题 ---------- -->
          <h1
            class="ending-title select-none font-bold leading-none tracking-[0.16em] text-white"
            :class="isRooftop ? 'text-[44px] sm:text-[56px]' : 'text-[40px] sm:text-[52px]'"
          >
            {{ failed ? '本轮结束' : title }}
          </h1>

          <!-- ---------- 副标题：说明判定依据（避免玩家困惑「凭什么」） ---------- -->
          <p v-if="!failed" class="text-caption text-white/60">
            {{ subtitle }}
          </p>

          <!-- ---------- 故事文本（斜体） ---------- -->
          <p class="ending-line min-h-[3.5rem] text-body italic leading-relaxed text-white/85">
            {{ failed ? '这一轮结束了，但结局暂时取不到。' : story }}
          </p>

          <!-- ---------- 判定依据：资产 vs 欠款（数字用等宽） ---------- -->
          <div
            v-if="outcome"
            class="grid w-full max-w-sm grid-cols-3 gap-px overflow-hidden rounded-card border border-white/15 bg-white/15"
          >
            <div class="bg-black/40 px-2 py-2">
              <div class="text-[10px] text-white/55">总资产</div>
              <div class="num-mono text-caption text-white">
                {{ formatMoney(outcome.total_assets) }}
              </div>
            </div>
            <div class="bg-black/40 px-2 py-2">
              <div class="text-[10px] text-white/55">总欠款</div>
              <div class="num-mono text-caption text-white">
                {{ formatMoney(outcome.total_debt) }}
              </div>
            </div>
            <div class="bg-black/40 px-2 py-2">
              <div class="text-[10px] text-white/55">还清后余额</div>
              <div class="num-mono text-caption text-white">
                {{ formatMoney(outcome.net_after_repay) }}
              </div>
            </div>
          </div>

          <!-- ---------- 重置结果（成功后展示「你被清掉了什么」） ---------- -->
          <div
            v-if="resetResult"
            class="w-full max-w-sm rounded-card border border-white/20 bg-white/[0.06] px-4 py-3 text-left text-[11px] leading-relaxed text-white/80"
          >
            <div class="mb-1 text-white">
              已重新开始（第 {{ resetResult.reset_count }} 次）
            </div>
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
            <div v-if="resetResult.unlocked.length > 0" class="mt-1 text-white">
              🏆 解锁成就：{{ resetResult.unlocked.map((item) => item.name).join('、') }}
            </div>
          </div>

          <!-- ---------- 按钮区 ---------- -->
          <div class="mt-1 flex flex-wrap items-center justify-center gap-3">
            <!-- 已重置完成：只提供「回到交易大厅」 -->
            <button
              v-if="done"
              type="button"
              class="rounded-btn bg-white px-6 py-2 text-body font-medium text-black transition-transform hover:scale-[1.03] focus:outline-none focus:ring-2 focus:ring-white/60"
              @click="handleBackToHall"
            >
              回到交易大厅
            </button>

            <!-- 未重置：「先看看」（次）+「再来一局」（主） -->
            <template v-else>
              <button
                type="button"
                class="rounded-btn border border-white/30 px-5 py-2 text-body text-white/75 transition-colors hover:bg-white/10 hover:text-white disabled:cursor-not-allowed disabled:opacity-50"
                :disabled="resetting"
                title="暂不重置，保留当前账号状态"
                @click="handleLater"
              >
                先看看
              </button>
              <button
                type="button"
                class="rounded-btn bg-white px-6 py-2 text-body font-medium text-black transition-transform hover:scale-[1.03] focus:outline-none focus:ring-2 focus:ring-white/60 disabled:cursor-not-allowed disabled:opacity-50"
                :disabled="resetting || endingStore.loading"
                @click="handleRestart"
              >
                {{ resetting ? '重置中…' : '再来一局' }}
              </button>
            </template>
          </div>

          <!-- 被封禁时提前说明，避免点下去才报错 -->
          <p v-if="outcome && !outcome.can_reset && !done" class="text-[11px] text-white/60">
            账号已被封禁，无法重新开始（请联系超级导演）
          </p>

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
  两种底色。
  ⚠️ 与主题变量无关 —— 叙事画面固定用深色，确保白字在任何主题下都可读。
     若这里改用 var(--bg-primary)，浅色主题下会变成「白底白字看不见」，
     与本轮修复的 P0 是同一个坑。
*/

/* 上天台：暗红（径向渐变，纯红会刺眼且像报错页） */
.ending-root--rooftop {
  background: radial-gradient(ellipse at 50% 110%, #4a0d0d 0%, #2a0808 45%, #120404 100%);
}

/* 布吉 / 留在实验：中性深色（偏冷，与红色的天台区分开） */
.ending-root--neutral {
  background: radial-gradient(ellipse at 50% 110%, #1b2430 0%, #10161d 50%, #070a0e 100%);
}

/* 标题入场：轻微上浮 + 字距收紧 */
.ending-title {
  animation: ending-title-in 0.9s ease-out both;
  text-shadow: 0 0 36px rgba(255, 255, 255, 0.16);
}

@keyframes ending-title-in {
  from {
    opacity: 0;
    transform: translateY(12px) scale(0.97);
    letter-spacing: 0.34em;
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
    letter-spacing: 0.16em;
  }
}

/* 故事句：淡入 */
.ending-line {
  animation: ending-line-in 0.7s ease-out 0.35s both;
}

@keyframes ending-line-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.ending-fade-enter-active,
.ending-fade-leave-active {
  transition: opacity 0.3s ease;
}

.ending-fade-enter-from,
.ending-fade-leave-to {
  opacity: 0;
}

/* 无障碍：减少动态效果时取消动画 */
@media (prefers-reduced-motion: reduce) {
  .ending-title,
  .ending-line {
    animation: none;
  }
}
</style>

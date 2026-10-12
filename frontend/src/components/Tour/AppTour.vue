<!--
  文件路径: frontend/src/components/Tour/AppTour.vue
  用途: 新手引导 —— 遮罩高亮 + 提示卡片（自写，不引入 driver.js）。

  为什么自写而不是用 driver.js
  ------------------------------------------------------------------
  1) **主题一致性**：本项目的深/浅色主题走 CSS 变量，而 driver.js 用自己的一套
     类名与内联样式，要做成一致得大量覆写，反而比自己写更脆弱。
  2) **体积**：引导只在一处使用，为它引入一个运行时依赖（含自己的 CSS）
     与项目「按需引入、能不加就不加」的既有取向不符。
  3) 需求本身就是二选一（「用 driver.js 或自写遮罩组件」）。

  实现要点
  ------------------------------------------------------------------
  1) **高亮用 box-shadow 而不是四个遮罩块**
     `box-shadow: 0 0 0 9999px rgba(0,0,0,.72)` 让一个元素就产生
     「中间镂空」的效果。四个 div 拼边需要同步四个坐标，且圆角对不齐。
     用 box-shadow 还能让高亮框的移动被 transition 平滑插值。

  2) **目标找不到就跳过（不报错、不空转）**
     手机端三栏布局不存在（行情/下单/持仓在抽屉里，未打开时 DOM 中没有）。
     需求要的是「首登引导」，不能因为断点不同就卡死在某一步。

  3) **滚动时实时跟随**
     目标可能不在视口内（如持仓列表在下方）。先 scrollIntoView，
     再由 scroll/resize 监听重算坐标 —— 否则高亮框会停在错误位置。
     ⚠️ 用 rAF 节流：scroll 事件每秒可触发上百次，每次都改样式会掉帧。

  4) **定位卡片时做边界夹取**
     窄屏下若卡片按「目标中心」定位会越出视口一半，文字被裁掉。
     所以横向夹到 [12, 视口宽 − 卡片宽 − 12]，纵向放不下就翻到另一侧。
-->
<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'

import { useTourStore } from '@/stores/tour'

import { decideMissingTarget, hasAnyVisibleTourTarget, queryVisibleBox, waitForTargetVisible } from './guard'

const tourStore = useTourStore()

/** 高亮区域（目标元素的位置尺寸），null = 无目标（居中展示） */
const rect = ref<DOMRect | null>(null)
/** 提示卡片的定位样式 */
const cardStyle = ref<Record<string, string>>({})
/** 正在测量（避免闪烁） */
const measuring = ref(false)

/** 卡片宽高上限（与下面的 CSS 保持一致，用于边界夹取） */
const CARD_MAX_W = 320
const CARD_MAX_H = 190
/** 卡片与高亮框的间距 */
const GAP = 12
/** 视口内边距 */
const EDGE = 12

/** 当前步骤 */
const step = computed(() => tourStore.current)
/** 是否为无目标的居中步骤（欢迎页 / 结束页） */
const isCentered = computed(() => step.value?.target === null || rect.value === null)
/**
 * 带目标（需要高亮）的步骤总数 —— 用于「全部被跳过」的兜底判定。
 *
 * ★ 必须取 **tourStore.steps**（随宽窄屏变）而非常量 TOUR_STEPS：
 *   手机端是另一套步骤集（8 步 vs 7 步，且目标不同）。
 *   若拿 PC 的总数去比，手机端会出现“跳够 PC 的步数就中止”的错位判定。
 */
const targetStepCount = computed(() => tourStore.steps.filter((s) => s.target !== null).length)

// ---------------------------------------------------------------------------
// 坐标计算
// ---------------------------------------------------------------------------
/**
 * 当前步的目标不可见时的分支。
 *
 * ★★ 这里不能用「一律 next()」（本次线上 bug 的根因）
 *   过去每一步找不到目标就 next()，于是从**帮助页**重播时 ——
 *   帮助页一个引导目标都没有 —— 就会一路跳到最后的「开始吧」结束页。
 *   玩家看到的是「点重播 → 直接跳到最好一步」。
 *
 *   现在交给 guard 判定：**该跳的跳（手机端布局差异），该中止的中止**，
 *   而且中止必须给玩家**看得见的**原因（ElMessage），不允许静默消失。
 */
function handleMissingTarget(): void {
  rect.value = null
  const verdict = decideMissingTarget({
    targetVisible: false,
    // ★★ 传入**当前变体**的步骤集（不能依赖 hasAnyVisibleTourTarget 的默认值！）：
    //   它的默认参数是 PC 的常量 TOUR_STEPS —— 在手机上判定“这一页到底有没有引导目标”
    //   时，拿 PC 的目标去问就会得到偏乐观/偏悲观的结论。
    anyTargetVisible: hasAnyVisibleTourTarget(undefined, tourStore.steps),
    // +1 = 连本步一起算
    skippedCount: tourStore.missingSkips + 1,
    targetStepCount: targetStepCount.value,
  })

  if (verdict.action === 'abort') {
    tourStore.abort(verdict.reason)
    // 引导整个消失，必须告诉玩家为什么 —— 否则又是一次「点了没反应」
    ElMessage.warning(verdict.reason)
    return
  }

  tourStore.skipMissingStep()
}

function measure(): void {
  const current = step.value
  if (!current) return

  // 无目标步骤（欢迎页 / 结束页）→ 居中展示，不需要测量
  if (!current.target) {
    rect.value = null
    cardStyle.value = {}
    return
  }

  // ★ 可见性判定（存在 / 有尺寸 / 与视口相交）集中在 guard.queryVisibleBox，
  //   与判定函数用的是**同一套**定义 —— 避免「组件认为可见、守卫认为不可见」。
  const box = queryVisibleBox(current.target)
  if (!box) {
    handleMissingTarget()
    return
  }

  rect.value = box

  // ---- 计算卡片位置 ----
  const vw = window.innerWidth
  const vh = window.innerHeight
  const cardW = Math.min(CARD_MAX_W, vw - EDGE * 2)

  // 横向：以目标中心对齐，再夹取到视口内
  let left = box.left + box.width / 2 - cardW / 2
  left = Math.max(EDGE, Math.min(left, vw - cardW - EDGE))

  // 纵向：优先放在目标下方；下方放不下就翻到上方；上方也放不下则贴在视口底部
  const spaceBelow = vh - box.bottom
  const spaceAbove = box.top
  let top: number
  if (current.placement !== 'top' && spaceBelow >= CARD_MAX_H + GAP) {
    top = box.bottom + GAP
  } else if (spaceAbove >= CARD_MAX_H + GAP) {
    top = box.top - CARD_MAX_H - GAP
  } else {
    top = Math.max(EDGE, vh - CARD_MAX_H - EDGE)
  }

  cardStyle.value = {
    left: `${left}px`,
    top: `${top}px`,
    width: `${cardW}px`,
  }
}

// ---------------------------------------------------------------------------
// 事件
// ---------------------------------------------------------------------------
let rafId: number | null = null

/** rAF 节流：scroll/resize 高频触发，直接重算会掉帧 */
function scheduleMeasure(): void {
  if (rafId !== null) return
  rafId = window.requestAnimationFrame(() => {
    rafId = null
    measure()
  })
}

function onKeydown(event: KeyboardEvent): void {
  if (!tourStore.active) return
  if (event.key === 'Escape') tourStore.skip()
  else if (event.key === 'ArrowRight') tourStore.next()
  else if (event.key === 'ArrowLeft') tourStore.prev()
}

function bindListeners(): void {
  window.addEventListener('resize', scheduleMeasure)
  window.addEventListener('scroll', scheduleMeasure, true)
  window.addEventListener('keydown', onKeydown)
}

function unbindListeners(): void {
  window.removeEventListener('resize', scheduleMeasure)
  window.removeEventListener('scroll', scheduleMeasure, true)
  window.removeEventListener('keydown', onKeydown)
  if (rafId !== null) {
    window.cancelAnimationFrame(rafId)
    rafId = null
  }
}

// ---------------------------------------------------------------------------
// 生命周期：每次进入新步骤都重新测量
// ---------------------------------------------------------------------------
watch(
  () => [tourStore.active, tourStore.index],
  async ([active]) => {
    if (!active) {
      unbindListeners()
      rect.value = null
      return
    }
    measuring.value = true

    /**
     * ★★ 先声明“本步需要哪个手机端抽屉打开”（手机步骤专有）。
     *
     * 为什么必须在测量**之前**：抽屉里的元素（行情列表/下单面板/持仓）
     * 在抽屉未打开时尺寸为 0，会被 guard 判为不可见 → 这一步被跳过。
     * 而“打开抽屉”是页面的事（引导不能直接改页面的 ref），
     * 因此只写请求值，由页面 watch 它并打开。
     *
     * ★★ 为什么不再只等两个 tick（P1 修复）
     *   打开抽屉是**异步**的（页面 watch → 一次渲染 flush），
     *   而且 display:none → 可见之间可能还隔着一帧布局。
     *   只等固定两个 tick 就测量，**在真机上很容易测到尺寸为 0 的时刻**
     *   → 被判“不可见” → 整步跳过（而这几步恰是手机端最该讲的）。
     *
     *   现在改成：先等一次 flush（让 paneRequest 生效），
     *   再**轮询等待目标真的可见**（最多 waitForTargetVisible 的 timeoutMs）。
     *   ⚠️ 若目标**根本不存在**，`waitForTargetVisible` 会**立即**返回
     *      （不等待）—— 否则“走错页面/手机端没有 PC 目标”这类情况
     *      会被白白拖慢，手机上会表现为“点了下一步没反应”。
     *
     * PC 步骤的 `step.mobilePane` 为 undefined → requestPane(null)，
     * 于是自动关闭上一次的抽屉（保证进入无目标步骤时屏幕是干净的）。
     */
    tourStore.requestPane(step.value?.mobilePane ?? null)
    // 先等一次 flush：让页面把 paneRequest 应用到 mobilePane 上（异步 watcher）
    await nextTick()

    // 再滚动目标到视口中央（如果它已经存在）
    const target = step.value?.target
    if (target) {
      const el = document.querySelector(target)
      el?.scrollIntoView({ block: 'center', behavior: 'auto' })

      // 轮询等它真的可见（抽屉打开 / 布局稳定）——最多 500ms，不存在则立即返回
      await waitForTargetVisible(target)
      await nextTick()
    }
    // ★ measure() 内部的失败分支已交给 guard：
    //   本步目标不可见时，要么**跳过**（布局差异），要么**中止 + 提示**
    //   （整页没有目标）。绝不再「无条件 next()」—— 那会让重播一路跳到结束页。
    measure()
    measuring.value = false
    bindListeners()
  },
  { immediate: true },
)

onBeforeUnmount(unbindListeners)
</script>

<template>
  <Teleport to="body">
    <Transition name="tour-fade">
      <div
        v-if="tourStore.active"
        class="fixed inset-0 z-[4000]"
        role="dialog"
        aria-modal="true"
        aria-label="新手引导"
      >
        <!-- ============ 高亮框（box-shadow 产生四周遮罩） ============ -->
        <!--
          ⚠️ 无目标步骤（欢迎/结束）不显示高亮框，改为一层纯遮罩 ——
             否则会留下一个停在上一位置的镂空。
        -->
        <div
          v-if="rect && !isCentered"
          class="tour-spot pointer-events-none absolute rounded-card transition-all duration-200 ease-out"
          :style="{
            left: `${rect.left - 6}px`,
            top: `${rect.top - 6}px`,
            width: `${rect.width + 12}px`,
            height: `${rect.height + 12}px`,
          }"
        />
        <div v-else class="pointer-events-none absolute inset-0 bg-black/70" />

        <!-- ============ 提示卡片 ============ -->
        <div
          class="absolute rounded-card border border-white/15 bg-[#161b22] p-4 text-white shadow-2xl"
          :class="
            isCentered
              ? 'left-1/2 top-1/2 w-[min(320px,calc(100vw-24px))] -translate-x-1/2 -translate-y-1/2'
              : ''
          "
          :style="isCentered ? {} : cardStyle"
        >
          <!-- 步骤进度 -->
          <div class="mb-2 flex items-center justify-between">
            <span class="text-[10px] tracking-widest text-white/45">新手引导</span>
            <span class="num-mono text-[10px] text-white/60">{{ tourStore.progress }}</span>
          </div>

          <h3 class="mb-1 text-title-sm font-medium">{{ step?.title }}</h3>
          <p class="mb-4 text-caption leading-relaxed text-white/75">{{ step?.body }}</p>

          <!-- 进度点（可点击跳转） -->
          <div class="mb-3 flex items-center gap-1.5">
            <button
              v-for="(item, i) in tourStore.steps"
              :key="item.key"
              type="button"
              class="h-1.5 rounded-full transition-all"
              :class="i === tourStore.index ? 'w-4 bg-white' : 'w-1.5 bg-white/30 hover:bg-white/50'"
              :title="item.title"
              @click="tourStore.goTo(i)"
            />
          </div>

          <div class="flex items-center justify-between gap-2">
            <button
              type="button"
              class="rounded-btn px-2 py-1.5 text-caption text-white/55 transition-colors hover:text-white"
              @click="tourStore.skip()"
            >
              跳过
            </button>
            <div class="flex items-center gap-2">
              <button
                v-if="!tourStore.isFirst"
                type="button"
                class="rounded-btn border border-white/25 px-3 py-1.5 text-caption text-white/75 transition-colors hover:bg-white/10 hover:text-white"
                @click="tourStore.prev()"
              >
                上一步
              </button>
              <button
                type="button"
                class="rounded-btn bg-white px-4 py-1.5 text-caption font-medium text-black transition-transform hover:scale-[1.03]"
                @click="tourStore.next()"
              >
                {{ tourStore.isLast ? '完成' : '下一步' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/*
  高亮框：一圈粗描边 + 超大扩散阴影形成四周遮罩（中间镂空）。
  ⚠️ 阴影颜色写死 rgba 而不是用主题变量：遮罩必须是深色，
     浅色主题下如果用浅色变量会变成「没遮住」。
*/
.tour-spot {
  box-shadow:
    0 0 0 2px rgba(255, 255, 255, 0.9),
    0 0 0 9999px rgba(0, 0, 0, 0.72);
}

.tour-fade-enter-active,
.tour-fade-leave-active {
  transition: opacity 0.2s ease;
}

.tour-fade-enter-from,
.tour-fade-leave-to {
  opacity: 0;
}
</style>

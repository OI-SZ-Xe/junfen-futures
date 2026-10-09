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
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'

import { useTourStore } from '@/stores/tour'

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

// ---------------------------------------------------------------------------
// 坐标计算
// ---------------------------------------------------------------------------
function measure(): void {
  const target = step.value?.target
  if (!target) {
    rect.value = null
    cardStyle.value = {}
    return
  }

  const el = document.querySelector(target)
  if (!el) {
    // 目标不存在（手机端布局 / 元素被 v-if 移除）→ 跳过本步
    rect.value = null
    tourStore.next()
    return
  }

  const box = el.getBoundingClientRect()

  // -------------------------------------------------------------------------
  // ★ 可见性判定：只「存在」不意味着「看得见」
  //
  //   手机端的行情 / 下单 / 持仓都在抽屉里（AppDrawer 用 v-show 控制）：
  //   抽屉未打开时元素**已挂载**但 `display:none` → 量出来尺寸全是 0。
  //   若不判这一条，高亮框会被放到屏幕外（`box-shadow: 0 0 0 9999px`
  //   依旧遮住整屏，但中央没有任何镂空）—— 页面看起来就像「卡住了」。
  //
  //   另：即使尺寸非 0，若**完全落在视口外**（如固定定位在屏幕下方），
  //   也无法有效高亮，同样跳过。
  // -------------------------------------------------------------------------
  const invisible = box.width < 4 || box.height < 4
  const outsideViewport =
    box.bottom <= 0 ||
    box.top >= window.innerHeight ||
    box.right <= 0 ||
    box.left >= window.innerWidth
  if (invisible || outsideViewport) {
    rect.value = null
    tourStore.next()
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
  if (step.value?.placement !== 'top' && spaceBelow >= CARD_MAX_H + GAP) {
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
    // 先滚动目标到视口中央，再测量
    const target = step.value?.target
    if (target) {
      const el = document.querySelector(target)
      el?.scrollIntoView({ block: 'center', behavior: 'auto' })
    }
    await nextTick()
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

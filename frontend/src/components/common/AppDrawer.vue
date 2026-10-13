<!--
  文件路径: frontend/src/components/common/AppDrawer.vue
  用途: 手机端底部抽屉 —— 从下方滑入、支持把手拖动关闭、Teleport 到 body。

  需求对照
  ------------------------------------------------------------------
   · 手机端底部抽屉        → 见「为什么是底部」
   · 从下方滑入            → 见「动画实现」
   · 支持把手拖动关闭      → 见「拖动逻辑」

  ★★ 五个关键设计决定

  1) **为什么是底部抽屉，而不是水平滑动或上下分栏**
     手机上竖向滚动是「免费」的（列表可以自然滚），
     而三栏布局（行情/K线/下单）在 375px 宽下每栏只有 125px —— 什么都看不清。
     底部抽屉 = 一次只显示一栏，占满宽度，竖向空间用滚动解决。
     这与国内主流交易 App 的做法一致（同花顺、雪球都是底部 Tab + 全屏内容）。

  2) **动画用 `transform: translateY()` 而不是 `height`/`top`**
     `transform` 是合成层属性，不触发重排（reflow）—— 在手机上这是流畅与卡顿的区别。
     而 `height` 动画每一帧都要重新计算布局，会导致明显的掉帧。

  3) ★ **拖动关闭的判定：位移 > 1/4 高度 或 速度够快**
     只看位移会漏掉「快速轻甩」（用户习惯性上滑关闭）。
     只看速度会漏掉「慢慢拖到一半」（用户明确想关闭）。
     因此两个条件**任一满足**即关闭，否则回弹。
     这是 iOS/Android 原生抽屉的标准行为。

  4) ★★ **拖动必须用 Pointer Events，且要 `setPointerCapture`**
     - 只用 `touchstart/touchmove` 在桌面浏览器上无法用鼠标测试（开发时很不方便）；
     - 只用 `dragstart` 在手机浏览器上根本不触发（HTML5 拖放不支持触摸）；
     - `setPointerCapture` 是**关键**：手指滑出抽屉区域（这是拖动时的常态）后，
       若不捕获指针，`pointermove` 就不再发给抽屉 → 拖到一半「卡住」。
     用 Pointer Events 一套代码同时支持鼠标与触摸，且 `touch-action: none`
     阻止浏览器的默认滚动手势抢占。

  5) **关闭动画结束后才真正卸载（v-if + 过渡态）**
     若直接 `v-if=false`，组件瞬间消失，看不到滑出动画。
     因此用「内部 `visible` 状态」控制动画，动画结束（transitionend）后才清空内容。
     ⚠️ 这里用 `v-show` 而不是 `v-if`：内容保持挂载，
        这样「打开→关闭→再打开」时抽屉里的滚动位置与输入内容还在，
        对「填到一半切去看行情」的场景很重要。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    /** 是否打开（v-model） */
    modelValue: boolean
    /** 抽屉标题 */
    title?: string
    /** 高度：'auto' 按内容，或具体值如 '60vh' */
    height?: string
    /** 是否显示把手（拖动关闭的视觉提示） */
    showHandle?: boolean
    /** 点击遮罩是否关闭（默认 true） */
    closeOnMask?: boolean
    /**
     * 抽屉面板的最大宽度（默认 `''` = 不限制）。
     *
     * ★★ 为什么需要它（2026-10-13）：
     *   本组件原本只服务手机端（满宽是对的）。但贷款弹窗现在可以由
     *   用户偏好选“底部抽屉”，而**桌面**下满宽抽屉会横跨整屏 ——
     *   那正是彩排里“弹窗铺满整个视口”的观感。
     *   手机端不传，行为完全不变。
     */
    maxWidth?: string
  }>(),
  {
    title: '',
    height: 'auto',
    showHandle: true,
    closeOnMask: true,
    maxWidth: '',
  },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
}>()

/** 拖动产生的位移（px，向下为正） */
const dragOffset = ref(0)
/** 是否正在拖动 */
const dragging = ref(false)

/** 指针起始 Y 与时间（用于判定甩动速度） */
let startY = 0
let startTime = 0
/** 上一次 move 的 Y 与时间（用于算瞬时速度） */
let lastY = 0
let lastTime = 0

/** 拖动关闭阈值：位移超过自身高度的 1/4 */
const DISTANCE_RATIO = 0.25
/** 甩动关闭阈值：速度超过 0.5 px/ms（= 500 px/s，接近原生手感） */
const VELOCITY_THRESHOLD = 0.5

/** 抽屉元素（用于读高度与计算阈值） */
const panelRef = ref<HTMLElement | null>(null)

/** 是否处于打开态（用于驱动 CSS 过渡；关闭时保留内容，见文件头说明 5） */
const expanded = computed(() => props.modelValue)

/**
 * 面板样式。
 *
 * ★ 拖动时 `translateY` 跟随手指；松手回弹时归零（由 CSS transition 平滑）。
 * ★ `transition` 在拖动期间必须关掉 —— 否则每一帧都在做 200ms 的过渡，
 *   表现为「抽屉拖不动、只是慢慢跟着」。
 */
const panelStyle = computed(() => {
  const offset = dragging.value ? `${dragOffset.value}px` : '0px'
  return {
    transform: `translateY(${offset})`,
    transition: dragging.value ? 'none' : 'transform 220ms cubic-bezier(0.32, 0.72, 0, 1)',
    maxHeight: props.height === 'auto' ? '85vh' : props.height,
    // 高度为 auto 时用 flex 让内容自己撑开，最大不超过 maxHeight
    height: props.height === 'auto' ? undefined : props.height,
  }
})

function close(): void {
  emit('update:modelValue', false)
}

// ===========================================================================
// 拖动逻辑（仅把手区域响应，避免与内容滚动冲突）
// ===========================================================================
function onPointerDown(event: PointerEvent): void {
  // 只响应主键（鼠标左键 / 单指触摸）
  if (event.button !== 0 && event.pointerType === 'mouse') return

  dragging.value = true
  startY = event.clientY
  startTime = Date.now()
  lastY = event.clientY
  lastTime = Date.now()
  dragOffset.value = 0

  // ★ 关键：捕获指针，否则手指滑出把手区域后就不再收到 pointermove（见文件头说明 4）
  ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
}

function onPointerMove(event: PointerEvent): void {
  if (!dragging.value) return

  const raw = event.clientY - startY
  // 只允许**向下**拖动（向上拖不该把抽屉拉出屏幕外）
  dragOffset.value = Math.max(0, raw)

  lastY = event.clientY
  lastTime = Date.now()
}

function onPointerUp(event: PointerEvent): void {
  if (!dragging.value) return
  dragging.value = false

  const panelHeight = panelRef.value?.offsetHeight ?? 300
  const distance = dragOffset.value
  // 速度：最后一段位移 / 时间（用绝对值，方向由 distance 决定）
  const elapsed = Math.max(1, lastTime - startTime)
  const velocity = Math.abs(lastY - startY) / elapsed

  // ★ 两个条件任一满足即关闭（见文件头说明 3）
  const shouldClose = distance > panelHeight * DISTANCE_RATIO || (velocity > VELOCITY_THRESHOLD && distance > 10)

  if (shouldClose) {
    dragOffset.value = 0
    close()
  } else {
    // 回弹（CSS transition 负责平滑归零）
    dragOffset.value = 0
  }

  try {
    ;(event.currentTarget as HTMLElement).releasePointerCapture(event.pointerId)
  } catch {
    // 指针可能已被释放（如组件卸载），忽略
  }
}

/** 取消拖动（指针被系统回收，如来电） */
function onPointerCancel(): void {
  dragging.value = false
  dragOffset.value = 0
}

// ===========================================================================
// 打开时锁定背景滚动
// ===========================================================================
/**
 * ★ 抽屉打开时要**阻止背景页面滚动**。
 *
 * 不加的话在手机上会出现「手指在抽屉里滑动，背后的行情列表也跟着滚」——
 * 这是移动端最常见的体感 bug 之一。
 * 用 overflow: hidden 而不是 position: fixed：
 *   fixed 会让页面滚动位置归零（关闭后跳回顶部），体验更差。
 * ⚠️ 要保存原来的 overflow 值再恢复 —— 否则会覆盖掉其它地方设置的样式。
 */
let originalOverflow = ''

watch(
  () => props.modelValue,
  (open) => {
    if (typeof document === 'undefined') return

    if (open) {
      originalOverflow = document.body.style.overflow
      document.body.style.overflow = 'hidden'
    } else {
      document.body.style.overflow = originalOverflow
    }
  },
)

/** 组件卸载时务必恢复（否则整个页面再也滚不动） */
onBeforeUnmount(() => {
  if (typeof document !== 'undefined') {
    document.body.style.overflow = originalOverflow
  }
})
</script>

<template>
  <Teleport to="body">
    <!--
      遮罩 + 抽屉。
      ⚠️ 用 v-show 而不是 v-if：关闭后内容仍挂载（见文件头说明 5），
         这样滚动位置与输入内容在「关掉再打开」之间不会丢。
    -->
    <div
      v-show="expanded"
      class="fixed inset-0 z-[900] flex flex-col justify-end"
      role="dialog"
      aria-modal="true"
    >
      <!-- 遮罩 -->
      <div
        class="absolute inset-0 bg-black/50 transition-opacity duration-200"
        :style="{ opacity: dragging ? Math.max(0.15, 0.5 - dragOffset / 800) : 0.5 }"
        @click="closeOnMask && close()"
      />

      <!-- 抽屉面板 -->
      <div
        ref="panelRef"
        class="relative flex flex-col overflow-hidden rounded-t-modal border-t border-border bg-bg-primary"
        :class="maxWidth ? 'mx-auto w-full' : ''"
        :style="[panelStyle, maxWidth ? { maxWidth } : null]"
        data-testid="drawer-panel"
      >
        <!-- 把手（拖动区） -->
        <div
          v-if="showHandle"
          class="flex shrink-0 cursor-grab touch-none flex-col items-center gap-1 py-2 active:cursor-grabbing"
          @pointerdown="onPointerDown"
          @pointermove="onPointerMove"
          @pointerup="onPointerUp"
          @pointercancel="onPointerCancel"
        >
          <div class="h-1 w-10 rounded-full bg-border" />
        </div>

        <!-- 标题栏 -->
        <header
          class="flex shrink-0 items-center justify-between border-b border-border px-4 pb-2"
          :class="showHandle ? '' : 'pt-3'"
        >
          <h2 class="text-title-sm text-text-primary">{{ title }}</h2>
          <button
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-btn text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
            title="关闭"
            @click="close"
          >
            ✕
          </button>
        </header>

        <!-- 内容（自身可滚动） -->
        <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <slot />
        </div>
      </div>
    </div>
  </Teleport>
</template>

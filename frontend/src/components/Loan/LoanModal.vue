<!--
  文件路径: frontend/src/components/Loan/LoanModal.vue
  用途: 贷款弹窗 —— 把 LoanForm（贷款表单主体）放进一个「大空间」容器里。

  ★★ 为什么要有这个弹窗（本轮需求：贷款界面太小、数字挤在一起）
     侧边栏只有 200px 宽，能放的信息量与字号都受限：
       · 「200,000.00」这种 9 位数字在 13px 等宽下就要 85px，加上标签与间距基本占满；
       · 再塞进输入框、两个按钮、倒计时、明细、规则 → 只能全部缩到 10~12px。
     两条出路：把侧栏加宽到 320~360px（会挤掉交易区），或者**弹窗**给足空间。
     这里选弹窗：桌面端居中大卡片（max-w 560px），手机上就是底部抽屉 ——
     两种形态都不占常驻布局，且数字可以放大到 28px。

  ★ 为什么自己写而不是用 Element Plus 的 el-dialog
     · 本项目手机端已有一套「底部抽屉」范式（AppDrawer），el-dialog 在窄屏下是
       居中弹窗 + 96% 宽度，与抽屉体验不一致；
     · 这里需要的交互（遮罩点击关闭 / ESC 关闭 / 锁定背景滚动 / 手机端贴底）
       一共不到 40 行，自写反而更可控，也避免为它引入 dialog 的样式覆盖；
     · 与 AppDrawer / SignalModal / LiquidationModal 保持同一套视觉语言。

  ★ 三个必须处理的细节
    1) **Teleport 到 body**：否则弹窗会被父级的 overflow/transform 裁剪
       （侧边栏正是 `overflow-y-auto`，不 Teleport 会直接被切掉）。
    2) **打开时锁背景滚动**：手机上不锁会出现「手指在弹窗里滑、背后页面跟着滚」。
       用 overflow:hidden 而不是 position:fixed —— 后者会让页面滚回顶部。
       ⚠️ 必须**保存并恢复**原来的值，否则会把其它地方设的样式冲掉。
    3) **ESC 关闭**：键盘用户的基本预期；只在打开时挂监听、关闭时移除。

  ★★ 手机端改为**真正的底部 Sheet**（本轮需求）
     旧实现：手机上是 `items-end` 的贴底 div —— 看上去像底部弹层，但它**没有把手**、
     不能拖动关闭，本质仍是一个“贴底的居中弹窗”。
     现在：手机端直接复用 `AppDrawer`（项目已有的底部抽屉原语）——
       · 带把手且支持**向下拖动关闭**（带速度/位移双阈值判定）；
       · 处理了 `env(safe-area-inset-bottom)`（iPhone 的虚拟 Home 条）；
       · 与行情/下单/持仓/贷款 Tab 的弹层**完全同一套手感**。
     ⚠️ 桌面端（≥1024px）**一行没改**：仍是居中大卡片（`sm:items-center`）。
     两边用 `v-if` 切换而不是 CSS 隐藏 —— 否则两套弹窗会**同时挂载**
     （两份 LoanForm、两个滚动锁定、两个 ESC 监听）。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import AppDrawer from '@/components/common/AppDrawer.vue'
import { useMobileLayout } from '@/composables/useMobileLayout'
import { uiPrefs } from '@/utils/prefs'

import LoanForm from './LoanForm.vue'

const props = withDefaults(
  defineProps<{
    /** 是否打开（v-model） */
    modelValue: boolean
    /** 标题 */
    title?: string
    /** 点击遮罩是否关闭（默认 true） */
    closeOnMask?: boolean
    /**
     * 弹窗形态（2026-10-13，彩排 P2 #2 做成可选项）。
     *
     * · 不传（默认）→ 读用户偏好 `uiPrefs.modalVariant`（默认居中卡片）
     * · `'center'` → 居中大卡片
     * · `'drawer'` → 底部抽屉（复用 AppDrawer）
     *
     * ★★ 为什么只在**桌面端**生效：
     *   手机端保持底部抽屉 —— 窄屏上的居中卡片会把表单挤变形，
     *   而彩排反馈的“弹窗铺满全屏”问题只发生在桌面。
     */
    variant?: 'center' | 'drawer'
  }>(),
  { title: '贷款', closeOnMask: true },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
}>()

function close(): void {
  emit('update:modelValue', false)
}

/** 是否手机端（< 1024px）—— 决定用底部 Sheet 还是居中大卡片 */
const { isMobile } = useMobileLayout()

/**
 * 实际使用哪种形态。
 *
 * ★★ 优先级：手机端 > 显式 prop > 用户偏好
 *   手机端必须最高——用户把偏好设成“居中卡片”也不应该在窄屏上生效
 *   （那样表单会挤成一团，比“风格不合心意”严重得多）。
 */
const useDrawer = computed<boolean>(() => {
  if (isMobile.value) return true
  return (props.variant ?? uiPrefs.value.modalVariant) === 'drawer'
})

/**
 * 抽屉在**桌面**上需要用最大宽度约束。
 *
 * 否则底部抽屉会在 1440px 屏幕上横跨整屏 —— 那正是彩排里
 * “贷款弹窗铺满整个视口（x=0 w=1440）”的那个观感。
 * 手机端不限制（它本来就该满宽）。
 */
const drawerMaxWidth = computed(() => (isMobile.value ? '' : '30rem'))

/** 表单操作成功后的回调（借到钱/还完钱不自动关：玩家常要接着做下一步） */
const lastAction = ref<'borrow' | 'repay' | null>(null)
function onDone(action: 'borrow' | 'repay'): void {
  lastAction.value = action
}

// ===========================================================================
// 打开时：锁背景滚动 + 监听 ESC
// ===========================================================================
/** 打开前的 body overflow（关闭时原样恢复） */
let originalOverflow = ''
/** ESC 监听（只在打开期间存在） */
let escHandler: ((event: KeyboardEvent) => void) | null = null

function lockScroll(): void {
  if (typeof document === 'undefined') return
  originalOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
}

function unlockScroll(): void {
  if (typeof document === 'undefined') return
  document.body.style.overflow = originalOverflow
}

function bindEsc(): void {
  if (typeof window === 'undefined' || escHandler) return
  escHandler = (event: KeyboardEvent): void => {
    if (event.key === 'Escape') close()
  }
  window.addEventListener('keydown', escHandler)
}

function unbindEsc(): void {
  if (typeof window === 'undefined' || !escHandler) return
  window.removeEventListener('keydown', escHandler)
  escHandler = null
}

watch(
  () => props.modelValue,
  (open) => {
    // ★★ 抽屉形态（手机 / 用户偏好选了抽屉）不自己做滚动锁定/ESC —— 那些由 AppDrawer 负责。
    //   两边都做会出现「先关 A 再关 B」的恢复顺序问题（body overflow 被提前恢复）。
    if (useDrawer.value) return
    if (open) {
      lockScroll()
      bindEsc()
    } else {
      unlockScroll()
      unbindEsc()
    }
  },
  { immediate: true },
)

/** 跨越断点时的收尾：桌面卡片 → 抽屉时要**交还**滚动锁定与 ESC（交给 AppDrawer） */
watch(useDrawer, (nowDrawer) => {
  if (nowDrawer) {
    unlockScroll()
    unbindEsc()
  } else if (props.modelValue) {
    lockScroll()
    bindEsc()
  }
})

/** 组件卸载务必恢复（否则整个页面再也滚不动） */
onBeforeUnmount(() => {
  unlockScroll()
  unbindEsc()
})
</script>

<template>
  <!--
    ★★ 两套容器用 v-if 切换（不用 CSS 隐藏）：
       否则桌面卡片与手机 Sheet 会**同时挂载** ——
       两份 LoanForm（两份输入状态）、两个滚动锁定、两个 ESC 监听，
       而且“哪个在屏幕上”会变得很难判断。
  -->

  <!-- ============ 抽屉形态：手机端恒用；桌面端由偏好决定 ============ -->
  <AppDrawer
    v-if="useDrawer"
    :model-value="modelValue"
    :title="title"
    height="auto"
    :max-width="drawerMaxWidth"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div data-testid="loan-sheet">
      <!--
        ⚠️ 不把 `done` 转成自动关闭：借到钱之后玩家多半还要按「全部还清」规划，
           还款之后也可能想再借。自动关掉会强迫他再点一次打开。
      -->
      <LoanForm size="lg" @done="onDone" />
    </div>
  </AppDrawer>

  <!-- ============ 桌面端：居中大卡片 ============ -->
  <Teleport v-else to="body">
    <div
      v-if="modelValue"
      data-testid="loan-card"
      class="fixed inset-0 z-[950] flex items-end justify-center sm:items-center"
      role="dialog"
      aria-modal="true"
    >
      <!-- 遮罩：点击关闭（与 AppDrawer 一致用半透明黑，两套主题下都成立） -->
      <div
        class="absolute inset-0 bg-black/50"
        @click="closeOnMask && close()"
      />

      <!--
        面板：
          · 桌面（sm 及以上）：居中卡片，最大 560px 宽、86vh 高；
          · 手机：贴底全宽、最大 90vh（用 rounded-t-modal 与抽屉视觉统一）。
        ★ 使用 `max-h` + 内部 `overflow-y-auto`：内容再长也不会顶出屏幕，
          且关闭按钮始终可见（标题栏不滚动）。
      -->
      <div
        class="relative flex max-h-[90vh] w-full flex-col overflow-hidden rounded-t-modal border border-border bg-bg-primary shadow-low sm:max-h-[86vh] sm:w-[min(560px,92vw)] sm:rounded-card"
      >
        <!-- 标题栏（不参与滚动） -->
        <header
          class="flex shrink-0 items-center justify-between border-b border-border px-4 py-3 sm:px-5"
        >
          <h2 class="text-title-sm text-text-primary">{{ title }}</h2>
          <button
            type="button"
            class="flex h-9 w-9 items-center justify-center rounded-btn text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
            title="关闭"
            @click="close"
          >
            ✕
          </button>
        </header>

        <!-- 表单主体（自身可滚动） -->
        <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <!--
            ⚠️ 不把 `done` 转成自动关闭：借到钱之后玩家多半还要按「全部还清」规划，
               还款之后也可能想再借。自动关掉会强迫他再点一次打开。
          -->
          <LoanForm size="lg" @done="onDone" />
        </div>
      </div>
    </div>
  </Teleport>
</template>

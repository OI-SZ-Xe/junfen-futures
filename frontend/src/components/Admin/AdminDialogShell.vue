<!--
  文件路径: frontend/src/components/Admin/AdminDialogShell.vue
  用途: 超管后台的**对话框外壳**（遮罩 / ESC / 滚动锁定 / 标题 / 底部按钮）—— 三个用户管理弹窗共用。

  ★★ 为什么抽一个外壳（而不是三个弹窗各写一遍）
    本项目的弹窗已经被踩过几次同样的坑，且每次都是同一个形态：
      · **Teleport 到 body**：侧栏/面板是 `overflow-y-auto` + flex，不 Teleport 会被裁掉；
      · **滚动锁定**：打开时要锁 `body`，关闭时**必须原样恢复**（恢复错值会让整页再也滚不动）；
      · **ESC 关闭**：监听要成对增删，否则关掉弹窗后按 ESC 会「幽灵关闭」别的东西；
      · **关闭期间不能重复提交**：否则一次点击变两次请求（删两次 = 第二次 404 报错）。
    三份复制粘贴的代码，最可能的结局是**其中一份忘了恢复 overflow**。
    抽成外壳后，这些只在**一处**实现，三处弹窗只写「内容 + 一个 confirm 事件」。

  ★ z-index 取值（本项目的一层约定，改之前先看这里）
    · `z-[900]`  手机端底部抽屉（AppDrawer）
    · `z-[950]`  桌面居中弹窗（贷款）
    · `z-[1200]` 后台管理弹窗（本文件）—— 它在「应用界面」之上，
                 但要**低于**强平/上天台那类全屏告警
    · `z-[3000]` 强平弹窗（LiquidationModal）—— 必须永远压在最上面
    · `z-[4000]` 新手引导遮罩（Tour）—— 按需求压过一切
    ⚠️ 顺序错了会出「弹窗被遮住」或「弹窗遮住了强平告警」这类很难一眼看出的问题。

  ★ 无障碍
    `role="dialog"` + `aria-modal="true"` + `aria-labelledby` 指到真实标题元素。
    不自己做**焦点陷阱**（本项目其余弹窗也没有）—— 这是已知取舍：
    键盘用户可能 Tab 到背景元素上。已记在交付说明的“未做”清单里。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    /** 是否可见（v-model） */
    modelValue: boolean
    /** 标题 */
    title: string
    /** 确认按钮文案 */
    confirmText?: string
    /** 确认按钮禁用（例如必填项没填完、或提交中） */
    confirmDisabled?: boolean
    /** 是否提交中（提交中会禁用两个按钮并拦住 ESC / 点遮罩关闭） */
    busy?: boolean
    /** 是否是危险操作（确认按钮用红色实心） */
    danger?: boolean
    /** 面板最大宽度 */
    maxWidth?: string
  }>(),
  {
    confirmText: '确认',
    confirmDisabled: false,
    busy: false,
    danger: false,
    maxWidth: '30rem',
  },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'confirm'): void
}>()

/** 标题元素的 id（供 aria-labelledby 指向） */
const titleId = 'admin-dialog-title'

function close(): void {
  // ★ 提交中不关闭：此时后端可能已经执行了一半，
  //   关掉弹窗会让用户以为“取消了”，而操作其实生效了。
  if (props.busy) return
  emit('update:modelValue', false)
}

// ===========================================================================
// 打开时：锁背景滚动 + 监听 ESC（关闭时**原样恢复**）
// ===========================================================================
/** 打开前的 body overflow（关闭时恢复它，而不是硬写成 ''） */
let originalOverflow = ''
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

// ★ 组件卸载务必恢复（否则整个页面再也滚不动 —— 本项目真实踩过）
onBeforeUnmount(() => {
  unlockScroll()
  unbindEsc()
})

/** 面板内联样式（最大宽度） */
const panelStyle = computed(() => ({ maxWidth: props.maxWidth }))
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue"
      class="fixed inset-0 z-[1200] flex items-end justify-center sm:items-center"
      role="dialog"
      aria-modal="true"
      :aria-labelledby="titleId"
      data-testid="admin-dialog"
    >
      <!-- 遮罩：点击关闭（与项目其它弹窗一致用半透明黑，两套主题下都成立） -->
      <div class="absolute inset-0 bg-black/50" @click="close" />

      <!-- 面板（手机上贴底，桌面居中） -->
      <div
        class="relative max-h-[90vh] w-full overflow-hidden rounded-t-modal border border-border bg-bg-primary shadow-xl sm:rounded-modal"
        :style="panelStyle"
      >
        <!-- 标题 -->
        <header class="flex shrink-0 items-center justify-between border-b border-border px-4 py-3">
          <h2 :id="titleId" class="text-title-sm" :class="danger ? 'text-danger' : 'text-text-primary'">
            {{ title }}
          </h2>
          <button
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-btn text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-40"
            title="关闭"
            :disabled="busy"
            @click="close"
          >
            ✕
          </button>
        </header>

        <!-- 内容（自身可滚动） -->
        <div class="scrollbar-thin max-h-[60vh] overflow-y-auto px-4 py-3">
          <slot />
        </div>

        <!-- 底部按钮 -->
        <footer class="flex shrink-0 justify-end gap-2 border-t border-border px-4 py-3">
          <button
            type="button"
            class="min-h-touch rounded-btn border border-border px-3 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="busy"
            @click="close"
          >
            取消
          </button>
          <button
            type="button"
            data-testid="admin-dialog-confirm"
            class="min-h-touch rounded-btn px-4 text-caption font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
            :class="danger ? 'bg-danger-solid' : 'bg-accent'"
            :disabled="confirmDisabled || busy"
            @click="emit('confirm')"
          >
            {{ busy ? '处理中…' : confirmText }}
          </button>
        </footer>

        <!-- 固定槽（底部按钮之上的附加操作，例如“带 force 再试一次”） -->
        <slot name="extra" />
      </div>
    </div>
  </Teleport>
</template>

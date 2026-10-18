<!--
  文件路径: frontend/src/components/Strategy/PasswordConfirm.vue
  用途: 策略模块的**二次密码确认**弹窗（解锁 / 创建 / 入金 / 出金共用）。

  为什么三个页面共用一个组件
  ------------------------------------------------------------------
    这四个动作都需要"再输一次密码"，且失败后的处理完全一样。
    若各写一份，最容易漂移的是**错误提示与聚焦**：
      · 有一处忘了把焦点放回密码框 → 手机上要再点一次输入框；
      · 有一处把 403 当成"未登录" → 把人踢到登录页（而他只是打错了密码）。
    共用一份就没有"某一处忘了"的可能。

  ★★ 三个必须处理的细节（照抄 LoanModal 的成熟做法，保持同一套手感）
    1) **Teleport 到 body**：不 Teleport 会被父级的 overflow/transform 裁掉
       （策略市场是滚动容器，弹窗会被直接切掉）。
    2) **锁背景滚动**：手机上不锁会出现"手指在弹窗里滑、背后页面跟着滚"。
       必须**保存并恢复**原值，否则会把别处设的 overflow 冲掉。
    3) **ESC 关闭 + 打开时自动聚焦密码框**：键盘用户的基本预期。

  ★ 为什么不用 el-dialog
    与 LoanModal 同一理由：手机端本项目统一用底部抽屉/自绘弹层，
    el-dialog 在窄屏下是"居中 + 96% 宽"，与整套视觉语言不一致。
-->

<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    /** 是否打开（v-model） */
    modelValue: boolean
    /** 标题（如「确认解锁」） */
    title: string
    /** 说明文字（告诉玩家这一步会发生什么，尤其是要扣多少钱） */
    description?: string
    /** 确认按钮文案 */
    confirmText?: string
    /** 是否在处理中（禁用按钮，防双击重复扣钱） */
    loading?: boolean
    /** 错误文案（由父组件传入，弹窗只负责显示） */
    error?: string | null
  }>(),
  { description: '', confirmText: '确认', loading: false, error: null },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'confirm', password: string): void
}>()

/** 密码输入（本地状态；关闭时清空 —— 绝不能留在内存里被下一次误用） */
const password = ref('')
/** 密码框 DOM（打开时聚焦） */
const inputEl = ref<HTMLInputElement | null>(null)

function close(): void {
  if (props.loading) return // 处理中不允许关（避免"关掉了但钱已经扣了"的错觉）
  emit('update:modelValue', false)
}

function submit(): void {
  const value = password.value.trim()
  if (!value || props.loading) return
  emit('confirm', value)
}

// ===========================================================================
// 打开时的副作用：锁滚动 + ESC + 聚焦
// ===========================================================================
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
      // ★ 每次打开都清空：上一次输到一半的密码不该被带进来
      password.value = ''
      lockScroll()
      bindEsc()
      void nextTick(() => inputEl.value?.focus())
    } else {
      unlockScroll()
      unbindEsc()
    }
  },
  { immediate: true },
)

/** 组件卸载务必修复（否则整个页面再也滚不动） */
onBeforeUnmount(() => {
  unlockScroll()
  unbindEsc()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue"
      class="fixed inset-0 z-50 flex items-end justify-center bg-black/60 p-0 desktop:items-center desktop:p-4"
      role="dialog"
      aria-modal="true"
      :aria-label="title"
      data-testid="strategy-password-modal"
      @click.self="close"
    >
      <div
        class="w-full max-w-md rounded-t-modal border border-border bg-bg-secondary p-4 shadow-high desktop:rounded-modal"
      >
        <h2 class="mb-1 text-title-md text-text-primary">{{ title }}</h2>

        <!-- L 说明：要把"会发生什么"写清楚（尤其涉及扣钱） -->
        <p v-if="description" class="mb-3 text-caption text-text-secondary">
          {{ description }}
        </p>

        <!--
          额外内容插槽（如入金/出金的金额输入框）。
          ★ 为什么放在**弹窗里**而不是页面上的另一个浮层：
            金额与密码是同一个决策的两半 —— 玩家要看着金额输密码。
            若金额在弹窗外面，它会被遮罩盖住（z-index 必然低于弹窗），
            而把金额浮层抬到弹窗上面又会变成不可键盘导航的叠层。
        -->
        <slot name="extra" />

        <label class="mb-1 block text-caption text-text-secondary" for="strategy-password">
          请输入登录密码以确认
        </label>
        <input
          id="strategy-password"
          ref="inputEl"
          v-model="password"
          type="password"
          autocomplete="current-password"
          class="num-mono mb-2 w-full rounded-input border border-border bg-bg-primary px-3 py-2 text-body text-text-primary outline-none focus:border-accent"
          placeholder="登录密码"
          data-testid="strategy-password-input"
          @keyup.enter="submit"
        />

        <!-- 错误：红字原地显示（不弹 toast —— toast 会盖住输入框） -->
        <p
          v-if="error"
          class="mb-2 text-caption text-danger"
          data-testid="strategy-password-error"
        >
          {{ error }}
        </p>

        <div class="mt-3 flex gap-2">
          <button
            type="button"
            class="min-h-touch flex-1 rounded-btn border border-border px-3 text-body text-text-secondary transition-colors hover:bg-bg-tertiary"
            :disabled="loading"
            @click="close"
          >
            取消
          </button>
          <button
            type="button"
            class="min-h-touch flex-1 rounded-btn bg-accent px-3 text-body font-medium text-white transition-opacity disabled:opacity-50"
            :disabled="loading || password.trim().length === 0"
            data-testid="strategy-password-confirm"
            @click="submit"
          >
            {{ loading ? '处理中…' : confirmText }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

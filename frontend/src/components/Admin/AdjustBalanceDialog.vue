<!--
  文件路径: frontend/src/components/Admin/AdjustBalanceDialog.vue
  用途: 修改用户余额（P25）—— set / add / subtract 三种模式 + 原因 + 二次密码。

  ★★ 四个关键设计决定

  1) **三种模式分开选，不做“正数加、负数减”**
     导演端改资金用的是“amount 正负”的写法，但后台这里**必须分开**：
     `set`（设为）与 `add`（加）在**对账**时的含义完全不同 ——
     备份恢复要的是“设为 X”，发奖励要的是“加 X”。
     混在一个符号里，日后看审计无法区分「他本想设为 10000」还是「原本 5000，加了 5000」。

  2) ★★ **金额用 `type="text"` + `parseNumberInput`，不用 `type="number"`**
     本项目在 `type="number"` 上有过真实事故：Vue 会把绑定的 ref **自动转成 number**，
     于是代码里的 `.trim()` 在用户手打一个字之后抛 TypeError，
     而异常被 Vue 吞掉 → **界面上一点反应都没有**（点按钮能用、手打不行）。
     用 text + `parseNumberInput`（它同时接受 string/number、还处理全角与千分位）
     **从结构上避开**这条路径，而不是依赖“记得别调 trim”。
     （`npm run check:number-input` 守卫也是为它而写。）

  3) **金额非负，由模式决定方向**
     `add`/`subtract` 用 0 没有意义（后端 422）；`set` 用 0 = 清零（合法）。
     输入框下方会实时说明“会发生什么”，避免用户以为 0 是“不改动”。

  4) ★ **只在本地预览“改后余额”，并明确标注“以服务器为准”**
     `subtract` 可以扣成负数（资不抵债），这**不是**非法状态；
     本地预览只是帮助理解，真正生效的数字一律用后端返回的 `balance_before/after`。
     同时把「他在频道里还有多少钱」一并提示：本接口**只改大厅余额**，
     不改频道钱包 —— 不说清的话，用户会以为“没改成功”。
-->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import type { AdminUser, BalanceAdjustMode } from '@/api/admin'
import { useAdminStore } from '@/stores'
import { formatMoney } from '@/utils/format'
import { parseNumberInput } from '@/utils/numberInput'

import AdminDialogShell from './AdminDialogShell.vue'

const props = defineProps<{
  /** 是否可见（v-model） */
  modelValue: boolean
  /** 目标用户；null = 没有目标 */
  user: AdminUser | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  /** 成功；payload 是后端返回的说明（含 before → after） */
  (event: 'done', message: string): void
}>()

const adminStore = useAdminStore()

/** 模式（默认「加」：后台最常见的用途是补发/追回，而不是覆盖） */
const mode = ref<BalanceAdjustMode>('add')
/**
 * ⚠️ 用字符串 ref 绑定 text 输入框（见文件头说明 2）。
 *    不做 `type="number"`，因此 Vue 不会把它转成 number。
 */
const amountText = ref('')
/** 原因（必填，写进审计） */
const reason = ref('')
/** 二次验证密码 */
const password = ref('')
/** 本地提示 */
const hint = ref<string | null>(null)

/** 模式选项（label 就是界面上显示的中文） */
const MODE_OPTIONS: { value: BalanceAdjustMode; label: string; hint: string }[] = [
  { value: 'set', label: '设为', hint: '直接把余额改成该值（0 = 清零）' },
  { value: 'add', label: '增加', hint: '在原余额上加钱' },
  { value: 'subtract', label: '减少', hint: '从原余额扣钱（可扣成负数）' },
]

/** 解析后的金额（null = 还没填好） */
const amount = computed(() => parseNumberInput(amountText.value))

/** 当前余额（来自列表快照；权威值要看响应里的 before） */
const currentBalance = computed(() => props.user?.balance ?? null)

/**
 * 本地预览的“改后余额”。
 *
 * ⚠️ 只是预览：服务端才是权威（并发下玩家可能同时在交易）。
 *    数值用 `Math.min/max` 之类**不做**额外限制 —— 扣成负数是合法状态。
 */
const previewAfter = computed<number | null>(() => {
  const before = currentBalance.value
  const value = amount.value
  if (before === null || value === null) return null
  if (mode.value === 'set') return value
  if (mode.value === 'add') return before + value
  return before - value
})

/** 金额是否合法（add/subtract 必须 > 0；set 允许 0） */
const amountValid = computed(() => {
  const value = amount.value
  if (value === null) return false
  if (value < 0) return false
  if (mode.value !== 'set' && value === 0) return false
  return true
})

/** 是否可以提交 */
const canSubmit = computed(
  () => amountValid.value && reason.value.trim().length > 0 && password.value.length > 0,
)

/** 模式说明（实时变化，避免用户猜） */
const modeHint = computed(
  () => MODE_OPTIONS.find((option) => option.value === mode.value)?.hint ?? '',
)

/** 打开/换目标时重置（不保留上一次的密码） */
watch(
  () => [props.modelValue, props.user?.id] as const,
  ([open]) => {
    if (open) {
      mode.value = 'add'
      amountText.value = ''
      reason.value = ''
      password.value = ''
      hint.value = null
    }
  },
  { immediate: true },
)

async function onConfirm(): Promise<void> {
  const user = props.user
  if (!user) return
  const value = amount.value
  if (value === null) {
    hint.value = '请填写金额'
    return
  }
  if (value < 0) {
    hint.value = '金额必须是非负数；方向请用「增加 / 减少」选择'
    return
  }
  if (mode.value !== 'set' && value === 0) {
    hint.value = '「增加 / 减少」的金额不能为 0（没有任何效果）'
    return
  }
  if (!reason.value.trim()) {
    hint.value = '请填写改动原因（会写进审计日志）'
    return
  }
  if (!password.value) {
    hint.value = '请输入你的登录密码（二次验证）'
    return
  }

  hint.value = null
  const result = await adminStore.adjustBalance(user.id, {
    mode: mode.value,
    // 传字符串：后端是 Decimal，避免 JS 浮点在传输层引入误差
    amount: amountText.value.trim(),
    reason: reason.value.trim(),
    confirmPassword: password.value,
  })

  if (!result) {
    hint.value = adminStore.lastError ?? '调整失败'
    // ★ 密码类错误时清掉密码框，避免用户反复点同一份错误输入
    password.value = ''
    return
  }

  emit('done', result.message)
  emit('update:modelValue', false)
}
</script>

<template>
  <AdminDialogShell
    :model-value="modelValue"
    title="修改余额"
    confirm-text="确认调整"
    :busy="adminStore.submitting"
    :confirm-disabled="!canSubmit"
    @update:model-value="emit('update:modelValue', $event)"
    @confirm="onConfirm"
  >
    <div v-if="user" class="flex flex-col gap-3 text-caption text-text-secondary">
      <!-- 目标 + 当前余额 -->
      <div class="rounded-card border border-border bg-bg-secondary p-3">
        <div class="flex items-baseline justify-between gap-2">
          <span class="truncate-1 text-text-primary">{{ user.username ?? '匿名玩家' }}</span>
          <span class="num-mono shrink-0 text-text-secondary">#{{ user.id }}</span>
        </div>
        <div class="mt-1 flex items-baseline justify-between gap-2 text-[11px]">
          <span>当前大厅余额</span>
          <span class="num-mono text-text-primary">
            {{ currentBalance === null ? '—' : formatMoney(currentBalance) }}
          </span>
        </div>
      </div>

      <!-- 模式 -->
      <div class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">调整方式</span>
        <div class="flex gap-1" role="radiogroup" aria-label="调整方式">
          <button
            v-for="option in MODE_OPTIONS"
            :key="option.value"
            type="button"
            role="radio"
            :aria-checked="mode === option.value"
            :data-testid="`balance-mode-${option.value}`"
            :title="option.hint"
            class="min-h-touch flex-1 rounded-btn border text-caption transition-colors"
            :class="
              mode === option.value
                ? 'border-accent bg-accent/10 text-accent'
                : 'border-border text-text-secondary hover:bg-bg-tertiary'
            "
            @click="mode = option.value"
          >
            {{ option.label }}
          </button>
        </div>
        <span class="text-[10px] text-text-disabled">{{ modeHint }}</span>
      </div>

      <!-- 金额 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">金额（非负）</span>
        <!--
          ★ type="text" + inputmode：手机上仍弹数字键盘，但不触发 Vue 的 number 转换
            （见文件头说明 2）。parseNumberInput 会处理全角数字与千分位。
        -->
        <input
          v-model="amountText"
          type="text"
          inputmode="decimal"
          data-testid="balance-amount"
          class="num-mono min-h-touch rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
          placeholder="例如 10000"
          autocomplete="off"
        />
      </label>

      <!-- 预览（明确标注非权威值） -->
      <div
        v-if="previewAfter !== null"
        class="rounded-btn border border-border bg-bg-primary/50 px-2 py-1.5 text-[11px]"
      >
        <span class="text-text-secondary">预计结果：</span>
        <span class="num-mono text-text-primary">
          {{ currentBalance === null ? '—' : formatMoney(currentBalance) }}
          →
          {{ formatMoney(previewAfter) }}
        </span>
        <span class="text-text-disabled">（以服务器返回为准）</span>
      </div>

      <!-- 原因 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">
          改动原因（<b class="text-text-primary">必填</b>，写入审计日志）
        </span>
        <input
          v-model="reason"
          type="text"
          data-testid="balance-reason"
          maxlength="200"
          class="min-h-touch rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
          placeholder="例如：彩排后清理"
          autocomplete="off"
        />
      </label>

      <!-- 二次密码 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">
          你的登录密码（二次验证）
        </span>
        <input
          v-model="password"
          type="password"
          data-testid="balance-password"
          class="min-h-touch rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
          autocomplete="current-password"
        />
      </label>

      <!-- 只改大厅的说明（否则会以为“没改成功”） -->
      <p class="text-[10px] leading-relaxed text-text-disabled">
        只调整<b class="text-text-secondary">大厅（全局）余额</b>；
        他在各频道钱包里的钱不受影响（响应里会列出来，便于核对）。
      </p>

      <p
        v-if="hint"
        data-testid="balance-hint"
        class="rounded-btn border border-danger/40 bg-danger/10 px-2 py-1.5 text-[11px] leading-relaxed text-danger"
      >
        {{ hint }}
      </p>
    </div>
  </AdminDialogShell>
</template>

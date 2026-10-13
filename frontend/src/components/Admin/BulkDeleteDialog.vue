<!--
  文件路径: frontend/src/components/Admin/BulkDeleteDialog.vue
  用途: 批量清理测试账号（P25）—— 输入前缀 → 预览 → 输入密码 → 真删。

  ★★ 四个关键设计决定

  1) ★★ **强制“先预览”：没预览过就不给删**
     需求写的是「输入前缀 + 预览数量 + 密码」，本弹窗把顺序当**硬约束**：
     换前缀（或没点过预览）时，确认按钮保持禁用。
     理由：这个操作的规模由**一个字符串**决定 ——
     少打一个字符（`e2e` vs `e2e_`）可能把 4 个账号变成 400 个。
     预览是唯一能在“按下删除”之前看到规模的时刻。

  2) ★ **超管命中：预览就告诉你，真删整批被拒**
     后端在前缀命中超级导演时返回 403 并且**一个都不删**（fail-closed）。
     本弹窗在预览结果里就把 `blocked` 显示成醒目警告，
     免得用户按下删除才吃一个 403 —— 那时他会以为“操作失败了”，
     而不知道真正的原因是自己输的前缀太宽。

  3) **前缀里的 `_` / `%` 会被后端转义**（`e2e_` 不会匹配 `e2eXbar`）
     界面上要把这件事讲出来：否则用户会以为“前缀匹配是模糊的”，
     从而不敢用 `e2e_`，或者反过来以为 `%` 能当通配符用。

  4) ★ **单次上限：命中过多时“预览就报警”，而不是让他填完密码再吃 400**
     上限取自**后端下发**的 `limit`（`settings.BULK_DELETE_MAX`，默认 200），
     前端**不写死 200** —— 否则改配置后两边不一致（同一事实两套口径，docs/09 S8）。
     `exceeds_limit` 为真时：预览里显示红框警告 + **禁用确认按钮**。

  4) **密码框只在“真删”这一步要求**
     预览是只读操作（后端也不要求密码）。
     若预览也要密码，用户会把密码一直留在输入框里 —— 反而更不安全。
-->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import type { AdminBulkDeleteResult } from '@/api/admin'
import { useAdminStore } from '@/stores'

import AdminDialogShell from './AdminDialogShell.vue'

const props = defineProps<{
  /** 是否可见（v-model） */
  modelValue: boolean
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  /** 真删成功；payload 是后端返回的说明 */
  (event: 'done', message: string, result: AdminBulkDeleteResult): void
}>()

const adminStore = useAdminStore()

/** 前缀 */
const prefix = ref('')
/** 预览结果（null = 还没预览过 / 已失效） */
const preview = ref<AdminBulkDeleteResult | null>(null)
/** 二次密码（只在真删时用） */
const password = ref('')
/** 本地提示 */
const hint = ref<string | null>(null)

/**
 * 预览是否对**当前**前缀有效。
 *
 * ★ 为什么必须绑定到具体前缀（而不是只看“预览过没有”）：
 *   用户很容易“预览 e2e_ → 改成 e2e_bulk_ → 直接点删除”。
 *   若只看“预览过”，他就会在**没看过新规模**的情况下删掉一批人。
 *   因此预览结果里记下 `username_prefix`，与当前输入逐字比对。
 */
const previewFresh = computed(
  () =>
    preview.value !== null &&
    preview.value.preview === true &&
    preview.value.username_prefix === prefix.value.trim(),
)

/** 受保护账号（超管）命中数 */
const blocked = computed(() => preview.value?.blocked ?? [])

/** 是否超过单次上限（由**后端下发**的 limit 判定，前端不写死 200） */
const exceedsLimit = computed(() => preview.value?.exceeds_limit === true)

/** 上限（预览结果里给；没预览时为 null，界面不猜） */
const limit = computed(() => preview.value?.limit ?? null)

const canDelete = computed(
  () =>
    previewFresh.value &&
    prefix.value.trim().length > 0 &&
    password.value.length > 0 &&
    blocked.value.length === 0 &&
    // ★ 超上限时直接禁用：让他先把前缀改精确，而不是先填密码再吃 400
    !exceedsLimit.value,
)

/** 预览里展示的名字（后端只给前 10 个） */
const previewNames = computed(() => preview.value?.usernames ?? [])

/** 打开时重置 */
watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      prefix.value = ''
      preview.value = null
      password.value = ''
      hint.value = null
    }
  },
  { immediate: true },
)

/** 前缀变了就把预览作废（并把提示清掉） */
watch(prefix, () => {
  preview.value = null
  hint.value = null
})

async function onPreview(): Promise<void> {
  const value = prefix.value.trim()
  if (!value) {
    hint.value = '前缀不能为空（空串会匹配到全部用户）'
    return
  }
  hint.value = null
  const result = await adminStore.bulkRemove(value, { preview: true })
  if (!result) {
    hint.value = adminStore.lastError ?? '预览失败'
    return
  }
  preview.value = result
  if (result.matched === 0) {
    hint.value = '没有匹配到任何用户 —— 检查一下前缀是否写错了'
  }
}

async function onConfirm(): Promise<void> {
  const value = prefix.value.trim()
  if (!value) {
    hint.value = '前缀不能为空'
    return
  }
  if (!previewFresh.value) {
    hint.value = '前缀已改动或还没预览 —— 请先点「预览」确认将要删除的账号'
    return
  }
  if (blocked.value.length > 0) {
    hint.value = `前缀匹配到了受保护账号（${blocked.value.join('、')}），整批将被拒绝。请改用更精确的前缀。`
    return
  }
  if (exceedsLimit.value) {
    // ★ 后端也会拦（400 BULK_DELETE_LIMIT_EXCEEDED），但这里先拦住可以省一次白填的密码
    hint.value = `匹配到 ${preview.value?.matched ?? 0} 个，超过单次上限 ${
      limit.value ?? ''
    } 个 —— 请缩小前缀范围（或分批执行）`
    return
  }
  if (!password.value) {
    hint.value = '请输入你的登录密码（二次验证）'
    return
  }

  hint.value = null
  const result = await adminStore.bulkRemove(value, {
    preview: false,
    confirmPassword: password.value,
  })
  if (!result) {
    hint.value = adminStore.lastError ?? '删除失败'
    password.value = ''
    return
  }
  emit('done', result.message, result)
  emit('update:modelValue', false)
}
</script>

<template>
  <AdminDialogShell
    :model-value="modelValue"
    title="批量清理测试账号"
    :confirm-text="preview?.matched ? `删除 ${preview.matched} 个账号` : '确认删除'"
    danger
    :busy="adminStore.submitting"
    :confirm-disabled="!canDelete"
    @update:model-value="emit('update:modelValue', $event)"
    @confirm="onConfirm"
  >
    <div class="flex flex-col gap-3 text-caption text-text-secondary">
      <!-- 前缀 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">
          用户名前缀（<b class="text-text-primary">大小写不敏感</b>）
        </span>
        <div class="flex gap-2">
          <input
            v-model="prefix"
            type="text"
            data-testid="bulk-prefix"
            class="num-mono min-h-touch min-w-0 flex-1 rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
            placeholder="例如 e2e_"
            autocomplete="off"
            spellcheck="false"
          />
          <button
            type="button"
            data-testid="bulk-preview"
            class="min-h-touch shrink-0 rounded-btn border border-accent/50 px-3 text-caption text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="adminStore.submitting || prefix.trim().length === 0"
            @click="onPreview"
          >
            预览
          </button>
        </div>
        <span class="text-[10px] leading-relaxed text-text-disabled">
          前缀里的 <b class="text-text-secondary">_</b> 与
          <b class="text-text-secondary">%</b> 会被当作**普通字符**（不是通配符）：
          <span class="num-mono">e2e_</span> 只匹配字面以 <span class="num-mono">e2e_</span> 开头的用户名。
        </span>
      </label>

      <!-- 预览结果 -->
      <div
        v-if="preview"
        data-testid="bulk-preview-result"
        class="rounded-card border p-3"
        :class="
          blocked.length > 0
            ? 'border-danger/50 bg-danger/5'
            : preview.matched > 0
              ? 'border-border bg-bg-secondary'
              : 'border-border bg-bg-secondary'
        "
      >
        <div class="flex items-baseline justify-between gap-2">
          <span class="text-[11px] text-text-secondary">匹配到的用户</span>
          <span
            class="num-mono text-body"
            :class="exceedsLimit ? 'text-danger' : 'text-text-primary'"
          >
            {{ preview.matched }} 个
          </span>
        </div>
        <!-- 单次上限：常驻显示（不只在超限时）—— 让用户先知道规则，再决定前缀 -->
        <div class="mt-0.5 text-[10px] text-text-disabled">
          单次上限 <span class="num-mono">{{ preview.limit }}</span> 个
        </div>
        <div v-if="previewNames.length > 0" class="mt-1 text-[11px] leading-relaxed">
          <span class="text-text-secondary">前 {{ previewNames.length }} 个：</span>
          <span class="num-mono break-all text-text-primary">{{ previewNames.join('、') }}</span>
          <span v-if="preview.matched > previewNames.length" class="text-text-disabled">
            ……（共 {{ preview.matched }} 个）
          </span>
        </div>
        <p v-else class="mt-1 text-[11px] text-text-secondary">没有匹配到任何用户。</p>

        <!-- ★ 超单次上限：预览里就说清（否则用户会填完密码再吃 400） -->
        <p
          v-if="exceedsLimit"
          data-testid="bulk-limit"
          class="mt-2 rounded-btn border border-danger/40 bg-danger/10 px-2 py-1.5 text-[11px] leading-relaxed text-danger"
        >
          ⚠️ 匹配到 {{ preview.matched }} 个，**超过单次上限 {{ preview.limit }} 个** ——
          请缩小前缀范围（或分批执行）。删除按钮已禁用。
        </p>

        <!-- ★ 超管命中：必须在预览里就说清“整批会被拒绝” -->
        <p
          v-if="blocked.length > 0"
          data-testid="bulk-blocked"
          class="mt-2 rounded-btn border border-danger/40 bg-danger/10 px-2 py-1.5 text-[11px] leading-relaxed text-danger"
        >
          ⚠️ 该前缀匹配到了受保护账号（{{ blocked.join('、') }}）。
          后端会**整批拒绝**（不会跳过它们删掉其余的）—— 请改用更精确的前缀。
        </p>
      </div>

      <!-- 真删的二次密码 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-text-secondary">
          你的登录密码（二次验证；<b class="text-text-primary">预览不需要</b>）
        </span>
        <input
          v-model="password"
          type="password"
          data-testid="bulk-password"
          class="min-h-touch rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
          autocomplete="current-password"
        />
      </label>

      <!-- 后果说明 -->
      <div class="rounded-card border border-danger/40 bg-danger/5 p-3 text-[11px] leading-relaxed">
        <div class="mb-1 font-medium text-danger">硬删除，不可撤销</div>
        <div>每个匹配到的账号会被整体清掉（持仓、订单、成交、结算单、贷款、频道钱包）。</div>
        <div>频道本身、导演日志、审批记录、审计日志会保留。</div>
        <div class="mt-1">
          每个被删账号写一条审计，另写一条汇总 —— 事后能查出“谁删的、删了哪些”。
        </div>
        <div class="mt-1">
          单次最多删
          <b class="num-mono text-text-primary">{{ limit ?? '—' }}</b>
          个（服务端 `BULK_DELETE_MAX`）：防止前缀打错一不小心删掉一整批。
        </div>
      </div>

      <p
        v-if="hint"
        data-testid="bulk-hint"
        class="rounded-btn border border-danger/40 bg-danger/10 px-2 py-1.5 text-[11px] leading-relaxed text-danger"
      >
        {{ hint }}
      </p>

      <p v-if="adminStore.lastError && !hint" class="text-[11px] text-danger">
        {{ adminStore.lastError }}
      </p>
    </div>
  </AdminDialogShell>
</template>

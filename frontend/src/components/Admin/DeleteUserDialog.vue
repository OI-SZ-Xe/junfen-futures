<!--
  文件路径: frontend/src/components/Admin/DeleteUserDialog.vue
  用途: 删除单个用户（P25）—— 二次确认用户名 + 持仓 force 二次确认。

  ★★ 四个关键设计决定

  1) **要求逐字输入用户名**（大小写敏感）
     需求指定的二次确认形式。为什么不是“再点一次确定”：
     列表里每行只差一个数字（#12 / #121），误点一行就是**不可逆**的数据销毁。
     输入用户名把「手滑」变成「得连续错两次」。

  2) ★★ **持仓不是“错误”，是“需要再确认一次”**
     后端在目标有未平仓持仓时返回 409 `USER_HAS_ACTIVE_POSITIONS`（**不删**）。
     本弹窗的处理是：
       · 第一次确认 → 后端 409 → **弹窗不关**，把提示显示在里面；
       · 同时出现一个「连同持仓一起删」的勾选框，勾上后再次点确认才带 `force=true` 重发。
       （⚠️ 不是另冒一个按钮：二次确认的按钮仍然是同一颗，
         但**不勾选就无法进入 force 分支** —— 提交前会先拦下来。）
     为什么不第一次就直接带 force：那等于让「有持仓」这个风险点**不被察觉地**
     被绕过 —— 而删除是不可逆的。

  3) **客户端也做一次“名字是否一致”的判定，但它只是提示**
     按钮在名字不一致时保持禁用（少一次无效请求），
     真正的判定仍在后端（前端判定永远不能当成安全边界）。

  4) **成功后把结果拿给父组件显示**
     删除是硬删、并可能连带清掉持仓/结算单，用户需要看到「删了什么」。
     因此 `done` 事件把后端返回的 message（含影响摘要）抛给父组件去弹提示。
-->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import type { AdminUser } from '@/api/admin'
import { useAdminStore } from '@/stores'
import { formatMoney } from '@/utils/format'

import AdminDialogShell from './AdminDialogShell.vue'

const props = defineProps<{
  /** 是否可见（v-model） */
  modelValue: boolean
  /** 目标用户；null = 没有目标（弹窗不渲染） */
  user: AdminUser | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  /** 删除成功；payload 是后端返回的说明文案（含影响摘要） */
  (event: 'done', message: string): void
}>()

const adminStore = useAdminStore()

/** 用户输入的用户名（用于逐字比对） */
const typed = ref('')
/**
 * 是否已进入「持仓二次确认」分支（控制那一块的显示）。
 *
 * ★★ 为什么必须与 `forceChecked` **分开**（本轮测试抓到的一个真 bug）：
 *   第一版只用一个 `force` ref，既当“显示这一块”又当“勾选框状态”。
 *   于是后端返回 409 后执行 `force.value = false`（本意是“把勾选框重置”）——
 *   而 `v-if="force"` 跟着变成 false，**整块被藏起来**，
 *   用户永远看不到那个勾选框，也就永远进不了 force 分支。
 *   同一个 ref 背两个语义时，这种“擦一个影响另一个”几乎必然发生。
 *   现在：`forceNeeded` 只负责显示、`forceChecked` 只负责勾选。
 */
const forceNeeded = ref(false)
/** 是否勾选了“连同持仓一起删” */
const forceChecked = ref(false)
/** 本地的即时错误提示（例如名字不一致） */
const hint = ref<string | null>(null)

/** 目标用户名（匿名玩家为 null → 这种账号没有名字，不能走这条路径） */
const targetName = computed(() => props.user?.username ?? null)

/**
 * 名字是否逐字一致。
 * ⚠️ 用 `===` 且**不去空格、不转小写** —— 与后端校验口径一致。
 *    （去空格会让 “e2e_1 ” 通过，而用户以为自己打对了；这正是要防的。）
 */
const nameMatches = computed(
  () => targetName.value !== null && typed.value === targetName.value,
)

/** 打开/换目标时重置内部状态（否则上一次的 force / 输入会残留） */
watch(
  () => [props.modelValue, props.user?.id] as const,
  ([open]) => {
    if (open) {
      typed.value = ''
      forceNeeded.value = false
      forceChecked.value = false
      hint.value = null
      // ⚠️ 不到这里手动清 store 的 lastError：
      //   每次 action 开头都会自己清（见 stores/admin.ts），
      //   在这里再清一次就是“同一个状态两个写入口”，日后必出分歧。
    }
  },
  { immediate: true },
)

async function onConfirm(): Promise<void> {
  const user = props.user
  if (!user) return
  if (targetName.value === null) {
    hint.value = '匿名玩家没有用户名，无法用这条路径删除（需要按 ID 走数据库操作）。'
    return
  }
  if (!nameMatches.value) {
    hint.value = `请逐字输入「${targetName.value}」（区分大小写）`
    return
  }

  hint.value = null
  const result = await adminStore.removeUser(user.id, typed.value, forceChecked.value)
  if (result.ok) {
    emit('done', result.message ?? `已删除 ${targetName.value}`)
    emit('update:modelValue', false)
    return
  }
  if (result.forceRequired) {
    // ★ 不是失败：进入“持仓二次确认”分支（见文件头说明 2）
    hint.value =
      result.message ??
      '该用户还有未平仓持仓。删除会连同持仓一起清掉，请确认后再次提交。'
    forceNeeded.value = true
    forceChecked.value = false
    return
  }
  hint.value = result.message ?? '删除失败'
}
</script>

<template>
  <AdminDialogShell
    :model-value="modelValue"
    title="删除用户"
    confirm-text="确认删除"
    danger
    :busy="adminStore.submitting"
    :confirm-disabled="!nameMatches"
    @update:model-value="emit('update:modelValue', $event)"
    @confirm="onConfirm"
  >
    <div v-if="user" class="flex flex-col gap-3 text-caption text-text-secondary">
      <!-- 目标快照 -->
      <div class="rounded-card border border-border bg-bg-secondary p-3">
        <div class="flex items-baseline justify-between gap-2">
          <span class="truncate-1 text-text-primary">
            {{ user.username ?? '匿名玩家' }}
          </span>
          <span class="num-mono shrink-0 text-text-secondary">#{{ user.id }}</span>
        </div>
        <div class="mt-1 flex items-baseline justify-between gap-2 text-[11px]">
          <span>余额</span>
          <span class="num-mono text-text-primary">{{ formatMoney(user.balance) }}</span>
        </div>
      </div>

      <!-- 后果说明：必须说清“删什么/留什么”，否则是不可逆操作的盲区 -->
      <div class="rounded-card border border-danger/40 bg-danger/5 p-3 text-[11px] leading-relaxed">
        <div class="mb-1 font-medium text-danger">这是硬删除，不可撤销</div>
        <div>会被一起清掉：持仓、订单、成交、结算单、贷款、各频道钱包与该用户的成员关系。</div>
        <div>会保留：频道本身（只是不再有导演）、导演日志、导演申请记录、审计日志。</div>
      </div>

      <!-- 名字确认 -->
      <label class="flex flex-col gap-1">
        <span class="text-[11px]">
          请输入该用户的用户名以确认（<b class="text-text-primary">区分大小写</b>）：
          <b class="num-mono text-text-primary">{{ targetName ?? '（匿名玩家无用户名）' }}</b>
        </span>
        <input
          v-model="typed"
          type="text"
          data-testid="delete-confirm-name"
          class="min-h-touch rounded-btn border border-border bg-bg-primary px-2 text-body text-text-primary outline-none focus:border-accent"
          :placeholder="targetName ?? ''"
          autocomplete="off"
          spellcheck="false"
        />
      </label>

      <!-- 提示条（本地校验 / 后端错误 / 持仓分支） -->
      <p
        v-if="hint"
        data-testid="delete-hint"
        class="rounded-btn border px-2 py-1.5 text-[11px] leading-relaxed"
        :class="
          forceNeeded
            ? 'border-warning/40 bg-warning/10 text-warning'
            : 'border-danger/40 bg-danger/10 text-danger'
        "
      >
        {{ hint }}
      </p>

      <!-- ★ 持仓分支：只有第一次被门控住之后才出现 -->
      <div
        v-if="forceNeeded"
        class="flex flex-wrap items-center justify-between gap-2 rounded-card border border-warning/50 bg-warning/10 p-3"
      >
        <span class="text-[11px] leading-relaxed text-warning">
          已确认要连同持仓一起删除？请勾选后再次点击「确认删除」。
        </span>
        <label class="flex min-h-touch cursor-pointer items-center gap-1.5">
          <input
            v-model="forceChecked"
            type="checkbox"
            data-testid="delete-force"
            class="h-5 w-5 cursor-pointer accent-[var(--color-warning)]"
          />
          <span class="text-[11px] text-text-secondary">连同持仓一起删</span>
        </label>
      </div>
    </div>
  </AdminDialogShell>
</template>

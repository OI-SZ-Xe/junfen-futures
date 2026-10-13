<!--
  文件路径: frontend/src/components/Director/SensitiveActionDialog.vue
  用途: 敏感操作（强平 / 改资金）的统一确认弹窗 —— 含密码验证（10 分钟窗口）。

  需求对照
  ------------------------------------------------------------------
   · 强平指定账户（需密码验证，10分钟有效）   → mode='liquidate'
   · 修改玩家资金（同上）                     → mode='balance'
   · 敏感操作先验密码（10分钟有效）           → 见下「密码窗口」

  ★★ 四个关键设计决定

  1) **密码是「延迟验证」的**（与 stores/director.ts 的说明一致）
     这里**没有**单独的「验证密码」接口 —— 后端只在 /liquidate 与 /balance 时校验。
     因此：
       · 处于已验证窗口内 → 弹窗里**不显示**密码框，只显示剩余时间
       · 未验证        → 弹窗里显示密码框，本次操作成功即开启 10 分钟窗口
     好处是比「先单独验一次密码」**少一次往返**，且不引入额外攻击面
     （单独验证接口会变成离线爆破密码的预言机，见 store 里的长说明）。

  2) **改资金的输入语义必须写清楚：是「变动金额」不是「设定值」**
     后端 `amount` 正加负减。用户最自然的理解却是「把余额改成 X」。
     这种误解**不会报错**，只会悄悄把钱加错（想设成 5 万 → 实际变成 +5 万）。
     因此这里两个措施：
       · 输入框旁明确写出「变动金额（+加 / −减）」
       · 实时显示「操作前 → 操作后」的预览，让导演在按确认前就看到结果

  3) **强平的后果要逐条列出，并说明「去向」**
     强平会把玩家所有持仓平掉，并按结果判定去向（离开鹏城实验 / 留在深圳实验 / 上天台）——
     这是本游戏最有戏剧性的机制之一，也是**不可逆**的。
     导演需要知道自己在触发什么，而不是笼统的「确认强平？」。

  4) **弹窗不自动关闭**（除非操作成功）
     操作失败时保持打开，让导演能看到错误、直接改输入重试。
     关掉再重开会让「改资金」这种需要看余额的操作很烦。
-->

<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { useDirectorStore } from '@/stores'
import { formatCompact, formatMoney } from '@/utils/format'
// ★ 数字输入框统一取值入口（同时接受 string 与 number，避免手打后 .trim() 抛异常）
import { parseNumberInput, type NumberInputValue } from '@/utils/numberInput'
import type { ChannelPlayer } from '@/types/model'

/** 操作类型 */
export type SensitiveMode = 'liquidate' | 'balance'

const props = defineProps<{
  /** 是否显示 */
  modelValue: boolean
  /** 操作类型 */
  mode: SensitiveMode
  /** 目标玩家（null 表示未选中，弹窗不渲染内容） */
  target: ChannelPlayer | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  /** 操作成功（父组件据此弹 toast / 刷新） */
  (event: 'done', payload: { mode: SensitiveMode; userId: number; message: string }): void
}>()

const directorStore = useDirectorStore()

/** 密码输入（仅在未验证窗口内时使用） */
const password = ref('')
/**
 * 改资金金额（**可为负**，允许输入中间态）。
 *
 * ★★ 类型 `string | number`：`<input type="number">` 的 v-model 会把手打的值
 *   转成 number。旧代码 `ref('')` + `.trim()` → 导演手打金额后
 *   `amount` computed 抛 TypeError，弹窗里“确认”按钮看上去点了没反应。
 */
const amountInput = ref<NumberInputValue>('')
/** 本地校验提示 */
const localError = ref<string | null>(null)

// ===========================================================================
// 派生
// ===========================================================================
/** 是否已处于验证窗口内 */
const unlocked = computed(() => directorStore.isSensitiveUnlocked)

/** 剩余有效时间文案 */
const remainText = computed(() => directorStore.unlockRemainingText)

/** 改资金金额解析（可为负；0 或非法返回 null） */
const amount = computed<number | null>(() => {
  // ★ 不要写 amountInput.value.trim()（手打后它是 number）
  const value = parseNumberInput(amountInput.value)
  if (value === null || value === 0) return null
  return value
})

/** 目标玩家当前余额 */
const currentBalance = computed(() => (props.target ? props.target.balance : null))

/** 改动后的余额预览（**这是本弹窗最有价值的一处**，见文件头说明 2） */
const balanceAfter = computed<number | null>(() => {
  if (currentBalance.value === null || amount.value === null) return null
  return Math.round((currentBalance.value + amount.value) * 100) / 100
})

/** 改动后余额为负的警示（后端允许负数，但导演该知道自己在制造负资产） */
const willGoNegative = computed(() => balanceAfter.value !== null && balanceAfter.value < 0)

/** 标题 */
const title = computed(() =>
  props.mode === 'liquidate' ? '强制平仓' : '修改玩家资金',
)

/** 是否可以提交 */
const canSubmit = computed(() => {
  if (!props.target) return false
  if (directorStore.submitting) return false
  // 未验证时必须填密码
  if (!unlocked.value && password.value.trim().length === 0) return false
  if (props.mode === 'balance' && amount.value === null) return false
  return true
})

// ===========================================================================
// 交互
// ===========================================================================
/** 打开时重置输入（每次都是新的操作，不该继承上一次的密码/金额） */
watch(
  () => props.modelValue,
  (visible) => {
    if (visible) {
      password.value = ''
      amountInput.value = ''
      localError.value = null
    }
  },
)

/** 切换目标玩家时也重置金额 */
watch(
  () => props.target?.user_id,
  () => {
    amountInput.value = ''
    localError.value = null
  },
)

function close(): void {
  emit('update:modelValue', false)
}

/** 快捷金额（改资金用） */
const QUICK_AMOUNTS = [10_000, -10_000, 50_000, -50_000]

function applyQuickAmount(value: number): void {
  amountInput.value = String(value)
}

async function handleSubmit(): Promise<void> {
  const target = props.target
  if (!target) return
  localError.value = null

  if (!unlocked.value && !password.value.trim()) {
    localError.value = '请输入登录密码'
    return
  }

  let ok = false

  if (props.mode === 'liquidate') {
    const result = await directorStore.liquidate(target.user_id, password.value)
    if (!result) {
      localError.value = directorStore.lastError ?? '强平失败'
      return
    }
    ok = true
    emit('done', {
      mode: 'liquidate',
      userId: target.user_id,
      message:
        `已强平 ${target.username ?? '玩家'}：平掉 ${result.closed_count} 笔，` +
        `盈亏 ${formatMoney(result.total_pnl)}` +
        (result.action_label ? `，去向：${result.action_label}` : ''),
    })
  } else {
    const value = amount.value
    if (value === null) {
      localError.value = '请输入非 0 的金额'
      return
    }
    const result = await directorStore.adjustBalance(target.user_id, value, password.value)
    if (!result) {
      localError.value = directorStore.lastError ?? '修改资金失败'
      return
    }
    ok = true
    emit('done', {
      mode: 'balance',
      userId: target.user_id,
      message:
        `${target.username ?? '玩家'} 资金 ${formatMoney(result.balance_before)} → ` +
        `${formatMoney(result.balance_after)}`,
    })
  }

  if (ok) close()
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue && target"
      class="fixed inset-0 z-[1000] flex items-center justify-center bg-black/50 p-4"
      @click.self="close"
    >
      <div class="w-full max-w-md rounded-modal border border-border bg-bg-secondary p-5 shadow-ultra">
        <!-- ================= 标题 ================= -->
        <div class="mb-3 flex items-start justify-between gap-2">
          <div>
            <h2 class="text-title-md" :class="mode === 'liquidate' ? 'text-danger' : 'text-warning'">
              {{ title }}
            </h2>
            <p class="mt-0.5 text-caption text-text-secondary">
              目标：<span class="num-mono text-text-primary">{{ target.username ?? '匿名玩家' }}</span>
              <span class="ml-1 text-text-disabled">#{{ target.user_id }}</span>
            </p>
          </div>
          <span
            class="shrink-0 rounded-tag border px-1.5 py-0.5 text-[10px]"
            :class="
              unlocked
                ? 'border-up/40 text-up'
                : 'border-warning/40 text-warning'
            "
          >
            {{ unlocked ? `已验密码 ${remainText}` : '需密码' }}
          </span>
        </div>

        <!-- ================= 目标当前状态 ================= -->
        <div class="mb-3 grid grid-cols-3 gap-px overflow-hidden rounded-btn border border-border bg-border">
          <div class="bg-bg-primary px-2 py-1.5">
            <div class="text-[10px] text-text-disabled">余额</div>
            <div class="num-mono text-num-xs text-text-primary">{{ formatCompact(target.balance) }}</div>
          </div>
          <div class="bg-bg-primary px-2 py-1.5">
            <div class="text-[10px] text-text-disabled">权益</div>
            <div class="num-mono text-num-xs text-text-primary">{{ formatCompact(target.equity) }}</div>
          </div>
          <div class="bg-bg-primary px-2 py-1.5">
            <div class="text-[10px] text-text-disabled">持仓</div>
            <div class="num-mono text-num-xs text-text-primary">{{ target.position_count }} 笔</div>
          </div>
        </div>

        <!-- ================= 强平：后果说明 ================= -->
        <div
          v-if="mode === 'liquidate'"
          class="mb-3 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-2 text-[11px] leading-relaxed text-danger"
        >
          <b>⚠️ 此操作不可撤销，会立即执行：</b>
          <ul class="mt-1 flex flex-col gap-0.5">
            <li>· 平掉该玩家在<b>本频道</b>的 {{ target.position_count }} 笔持仓</li>
            <li>· 按账户结果判定去向（离开鹏城实验 / 留在深圳实验 / 上天台）</li>
            <li>· 可能解锁相关成就（包括「插针受害者」类）</li>
            <li>· 玩家在交易大厅与其它频道的持仓<b>不受影响</b></li>
          </ul>
        </div>

        <!-- ================= 改资金：金额输入 ================= -->
        <div v-else class="mb-3 flex flex-col gap-1.5">
          <label class="text-caption text-text-secondary" for="dir-amount">
            变动金额
            <span class="text-text-disabled">（正数加钱，负数扣钱）</span>
          </label>

          <input
            id="dir-amount"
            v-model="amountInput"
            type="number"
            step="1000"
            inputmode="decimal"
            placeholder="例如 50000 或 -20000"
            class="num-mono w-full rounded-input border px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
            :class="
              willGoNegative ? 'border-warning bg-warning/5' : 'border-border bg-bg-primary'
            "
            :disabled="directorStore.submitting"
            @keyup.enter="handleSubmit"
          />

          <!-- 快捷金额 -->
          <div class="flex flex-wrap gap-1">
            <button
              v-for="value in QUICK_AMOUNTS"
              :key="value"
              type="button"
              class="rounded-btn border px-1.5 py-0.5 text-[10px] transition-colors"
              :class="
                value > 0
                  ? 'border-up/40 text-up hover:bg-up/10'
                  : 'border-down/40 text-down hover:bg-down/10'
              "
              :disabled="directorStore.submitting"
              @click="applyQuickAmount(value)"
            >
              {{ value > 0 ? '+' : '' }}{{ value.toLocaleString('zh-CN') }}
            </button>
          </div>

          <!-- ★ 预览：操作前 → 操作后（防止「设定值 / 变动值」混淆） -->
          <div
            v-if="balanceAfter !== null"
            class="rounded-btn border px-2.5 py-1.5 text-[11px]"
            :class="willGoNegative ? 'border-warning/50 bg-warning/10' : 'border-border bg-bg-primary/50'"
          >
            <span class="text-text-secondary">余额：</span>
            <span class="num-mono text-text-secondary">{{ formatMoney(currentBalance ?? 0) }}</span>
            <span class="mx-1 text-text-disabled">→</span>
            <span class="num-mono text-text-primary">{{ formatMoney(balanceAfter) }}</span>
            <template v-if="willGoNegative">
              <br />
              <span class="text-warning">⚠️ 操作后余额为负 —— 该玩家将进入资不抵债状态</span>
            </template>
          </div>
          <p v-else class="text-[10px] text-text-disabled">
            这是<b>变动金额</b>，不是「设定为多少」——
            想设成 50000 请填「当前余额与 50000 的差额」。
          </p>
        </div>

        <!-- ================= 密码验证 ================= -->
        <div v-if="!unlocked" class="mb-3 flex flex-col gap-1.5">
          <label class="text-caption text-text-secondary" for="dir-password">
            登录密码
            <span class="text-text-disabled">（验证成功后 10 分钟内无需重复输入）</span>
          </label>
          <input
            id="dir-password"
            v-model="password"
            type="password"
            autocomplete="current-password"
            placeholder="请输入你的登录密码"
            class="w-full rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
            :disabled="directorStore.submitting"
            @keyup.enter="handleSubmit"
          />
          <p class="text-[10px] leading-relaxed text-text-disabled">
            密码只保存在本次页面会话的内存中，<b>刷新页面即失效，不会被写入本地存储</b>。
          </p>
        </div>

        <div
          v-else
          class="mb-3 rounded-btn border border-up/40 bg-up/10 px-2.5 py-1.5 text-[11px] text-up"
        >
          已通过密码验证，剩余 <span class="num-mono">{{ remainText }}</span> ——
          此期间做敏感操作无需再输密码。
        </div>

        <!-- ================= 错误 ================= -->
        <p
          v-if="localError"
          class="mb-3 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-2 text-[11px] leading-relaxed text-danger"
        >
          {{ localError }}
        </p>

        <!-- ================= 按钮 ================= -->
        <div class="flex justify-end gap-2">
          <button
            type="button"
            class="rounded-btn border border-border px-4 py-1.5 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary"
            :disabled="directorStore.submitting"
            @click="close"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-btn px-4 py-1.5 text-caption font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
            :style="{
              backgroundColor:
                mode === 'liquidate' ? 'var(--color-danger-solid)' : 'var(--color-warning)',
            }"
            :disabled="!canSubmit"
            @click="handleSubmit"
          >
            {{ directorStore.submitting ? '执行中…' : mode === 'liquidate' ? '确认强平' : '确认修改' }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

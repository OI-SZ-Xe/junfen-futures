<!--
  文件路径: frontend/src/views/Channel/ChannelJoin.vue
  用途: 加入频道页 —— 输入 6 位邀请码，成功后跳转 /channel/:id/play。

  需求对照
  ------------------------------------------------------------------
   · 输入邀请码（6 位，大小写不敏感）→ 输入框自动转大写 + 6 格视觉
   · 提交后调 POST /api/channel/join → channelStore.join()
   · 成功后跳转 /play/:channelId    → router.push

  ★★ 三个关键设计决定

  1) **大小写不敏感是后端保证的，前端只做「显示层」的转大写**
     后端 schema 会把输入 `.strip().upper()` 并去掉空格与连字符，
     所以 `ab12cd` / `AB12CD` / `A B 1 2 C D` 都能进。
     前端也转大写只是为了让玩家**看得见自己输入的是什么**（心里有底），
     而不是「必须转对了才能进」——若前端也去校验，就变成了第二份规则来源。
     ⚠️ 因此这里**不做**「必须 6 位字母数字」的前置校验：
        邀请码字典里排除了 0/O/1/I/L，玩家手抄错一位时，
        后端会回一个明确的「邀请码 XXX 不存在」——
        比前端一句「格式不对」有用得多（后者还会让人怀疑是不是长度错了）。

  2) **输入框按 6 格显示但用单输入框实现**
     6 个独立 <input> 的「自动跳下一格」交互在手机上会因为输入法
     预输入（composition）而非常难写对，粘贴也很难处理。
     这里用一个输入框 + 等宽字体 + 字间距，兼顾可读性与健壮性。

  3) **加入成功不在这里建连**
     WS 连接由 ChannelPlay 页面在 onMounted 里建 ——
     若这里也建一条，跳转时会出现「旧连接还没关、新连接已建」的短暂重叠，
     而频道连接与全局连接的让出/收回是一对一的关系（见 stores/channel.ts），
     重叠会让行情源状态错乱。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'

import { useChannelStore, useUserStore } from '@/stores'

/** 邀请码长度（后端约定 6 位；这里只用于显示提示与网格视觉） */
const CODE_LENGTH = 6

const router = useRouter()
const channelStore = useChannelStore()
const userStore = useUserStore()

/** 输入值（字符串） */
const code = ref('')

/** 是否以观察者身份加入 */
const asSpectator = ref(false)

/** 提交中 */
const submitting = ref(false)

/** 输入框引用（用于自动聚焦） */
const inputRef = ref<HTMLInputElement | null>(null)

/** 规范化后的码（大写、去掉空格与连字符） */
const normalized = computed(() =>
  code.value.toUpperCase().replace(/[\s-]/g, ''),
)

/** 已输入位数（用于下面的进度提示） */
const entered = computed(() => normalized.value.length)

/** 是否可以提交（只要求非空；格式由后端判，见文件头说明 1） */
const canSubmit = computed(() => normalized.value.length > 0 && !submitting.value)

/**
 * 输入处理：实时转大写、过滤空白。
 *
 * 为什么要过滤而不是原样发给后端：
 *   后端也会做同样处理，但若不在输入框里去掉空格，
 *   玩家看到的是一串带空格的码，而实际提交的去掉了 —— 观感不一致会让人困惑。
 */
function onInput(event: Event): void {
  const target = event.target as HTMLInputElement
  const cleaned = target.value.toUpperCase().replace(/[\s-]/g, '').slice(0, CODE_LENGTH + 2)
  code.value = cleaned
  // 受控回写：直接改 DOM 值，避免光标跳到末尾（Vue 的 v-model 在这里会被我们覆盖）
  target.value = cleaned
}

async function handleSubmit(): Promise<void> {
  if (!canSubmit.value) return

  submitting.value = true
  try {
    const channel = await channelStore.join(
      normalized.value,
      asSpectator.value ? 'spectator' : 'trader',
    )

    if (!channel) {
      // 失败原因由 store 整理好（可能是「邀请码不存在」/「已结束」/「你已在频道内」）
      ElMessage.error(channelStore.lastError ?? '加入频道失败')
      return
    }

    ElMessage.success(`已加入「${channel.name}」`)
    // 用 replace 而不是 push：加入一次就够了，
    // 返回时不该再回到「输入邀请码」页（那里已经没有任何意义）
    await router.replace({
      name: 'channel-play',
      params: { id: String(channel.id) },
    })
  } finally {
    submitting.value = false
  }
}

/** 聚焦输入框 */
function focusInput(): void {
  inputRef.value?.focus()
}

// 进页面即聚焦：这个页面只有一个任务，不需要玩家再点一下
focusInput()
</script>

<template>
  <div class="flex h-full items-center justify-center p-6">
    <div class="w-full max-w-md rounded-card border border-border bg-bg-secondary p-6 shadow-mid">
      <!-- ================= 标题 ================= -->
      <header class="mb-5 text-center">
        <div class="mb-1 text-title-lg">🎫</div>
        <h1 class="text-title-md text-text-primary">加入频道</h1>
        <p class="mt-1 text-caption leading-relaxed text-text-secondary">
          输入老师或同学给你的 6 位邀请码。
          <br />
          字母不区分大小写。
        </p>
      </header>

      <!-- ================= 邀请码输入 ================= -->
      <label class="mb-1.5 block text-caption text-text-secondary" for="invite-code">
        邀请码
      </label>

      <input
        id="invite-code"
        ref="inputRef"
        :value="code"
        type="text"
        inputmode="text"
        autocomplete="off"
        autocapitalize="characters"
        spellcheck="false"
        :maxlength="CODE_LENGTH + 2"
        :disabled="submitting"
        placeholder="ABC123"
        class="num-mono w-full rounded-input border border-border bg-bg-primary px-3 py-3 text-center text-title-lg uppercase tracking-[0.4em] text-text-primary outline-none transition-colors focus:border-accent disabled:opacity-50"
        @input="onInput"
        @keyup.enter="handleSubmit"
      />

      <!-- 位数提示：不做硬校验，只让玩家心里有数 -->
      <div class="mt-1.5 flex items-center justify-between text-[11px]">
        <span class="text-text-disabled">已输入 {{ entered }} / {{ CODE_LENGTH }} 位</span>
        <span v-if="entered > 0 && entered < CODE_LENGTH" class="text-warning">
          似乎少了几位？
        </span>
        <span v-else-if="entered >= CODE_LENGTH" class="text-text-disabled">
          可以提交了
        </span>
      </div>

      <!-- ================= 身份选择 ================= -->
      <div class="mt-4 flex items-start gap-2 rounded-btn border border-border bg-bg-primary/50 px-3 py-2">
        <input
          id="as-spectator"
          v-model="asSpectator"
          type="checkbox"
          class="mt-0.5 cursor-pointer"
          :disabled="submitting"
        />
        <label for="as-spectator" class="cursor-pointer text-[11px] leading-relaxed text-text-secondary">
          以<b>观察者</b>身份加入（只看行情与排行榜，不能下单）
          <br />
          <span class="text-text-disabled">不勾选则为交易者，可以正常下单。</span>
        </label>
      </div>

      <!-- ================= 错误提示 ================= -->
      <p
        v-if="channelStore.lastError"
        class="mt-3 rounded-btn border border-danger/40 bg-danger/10 px-3 py-2 text-[11px] leading-relaxed text-danger"
      >
        {{ channelStore.lastError }}
      </p>

      <!-- ================= 提交 ================= -->
      <button
        type="button"
        class="mt-4 w-full rounded-btn bg-accent py-2.5 text-body font-medium text-white transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="!canSubmit"
        @click="handleSubmit"
      >
        {{ submitting ? '加入中…' : '加入频道' }}
      </button>

      <!-- ================= 返回 ================= -->
      <button
        type="button"
        class="mt-2 w-full rounded-btn border border-border py-2 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        @click="router.push({ name: 'home' })"
      >
        返回交易大厅
      </button>

      <!-- ================= 说明 ================= -->
      <p class="mt-4 text-[11px] leading-relaxed text-text-disabled">
        当前登录：<span class="num-mono text-text-secondary">{{ userStore.displayName }}</span>
        <br />
        频道内的行情由导演控制，与交易大厅（Mode A）<b>不是同一套价格</b>。
      </p>
    </div>
  </div>
</template>

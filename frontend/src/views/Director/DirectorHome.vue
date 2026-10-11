<!--
  文件路径: frontend/src/views/Director/DirectorHome.vue
  用途: 导演首页 —— 列出自己创建的频道，并可以新建频道。

  需求对照
  ------------------------------------------------------------------
   · 列出自己创建的频道                              → 卡片列表
   · 「创建频道」按钮 → 弹窗                          → 见弹窗
   · 每个频道显示：名称、模式、邀请码、状态、玩家数     → 见卡片
   · 点击进入 DirectorChannel                        → router.push

  ★★ 三个关键设计决定

  1) **只有导演能进这个页面**（路由 meta.roles）
     后端 `/api/channel/create` 会校验角色，前端不该让玩家走到这一步
     再被 403 —— 那是「点了才被告知没权限」，体验最差。
     路由守卫会拦下来（roles: ['director', 'super_director']）。

  2) **邀请码做成「点一下复制」**
     邀请码是要念给同班同学、或抄到黑板上的东西。手动选中再复制
     在手机上非常难操作（尤其等宽字间距调过之后）。
     `navigator.clipboard` 在非 HTTPS 环境下不可用，
     因此必须**有降级路径**（失败时提示「请手动复制」而不是静默失败）。

  3) **频道状态用颜色区分，而不是只写文字**
     导演最需要一眼看出「哪个频道正在跑」（running）。
     状态徽标沿用与玩家端一致的配色（running 用 up 色）。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { createChannel, getMyChannels } from '@/api/channel'
import {
  CHANNEL_INITIAL_FUND_DEFAULT,
  CHANNEL_INITIAL_FUND_MAX,
} from '@/utils/constants'
import { CHANNEL_MODE_LABELS, CHANNEL_STATUS_LABELS } from '@/utils/format'
// ★ 数字输入框统一取值入口（同时接受 string 与 number）+ 数字输入的 ref 类型
import { isBlankInput, parseNumberInput, type NumberInputValue } from '@/utils/numberInput'
import { useUserStore } from '@/stores'
import type { Channel } from '@/types/model'

const router = useRouter()
const userStore = useUserStore()

/** 我的频道 */
const channels = ref<Channel[]>([])

const loading = ref(false)
const creating = ref(false)
const lastError = ref<string | null>(null)

// ===========================================================================
// 创建弹窗
// ===========================================================================
const dialogVisible = ref(false)

/**
 * 创建表单。
 *
 * ★★ `initialFund` 的声明类型是 `NumberInputValue`（string | number），
 *   而不是 `number`。原因见 utils/numberInput.ts 文件头——
 *   Vue 对 `<input type="number">` 的 v-model 会**自动把值转成 number**，
 *   但用户清空输入框时值会变成**空字符串**：
 *     ref<number>(100000) → 用户全选删除 → ''  →  对 number 类型是谎言。
 *   声明成 `NumberInputValue` 让类型与运行期一致，取值一律走 parseNumberInput()。
 *
 *   ⚠️ 这里**不再用 `v-model.number`**：它会在每次按键时转换，
 *      导致“输到一半的 1”被当成完整输入（而玩家其实要打 100000）。
 *      改成普通 v-model + 提交时解析，输入过程完全不受干扰。
 */
const form = ref<{
  name: string
  mode: 'B' | 'C'
  initialFund: NumberInputValue
}>({ name: '', mode: 'C', initialFund: CHANNEL_INITIAL_FUND_DEFAULT })

/** 解析后的初始资金（未填/非法时为 null） */
const parsedFund = computed(() => parseNumberInput(form.value.initialFund))

/** 弹窗里的即时校验 */
const formError = computed(() => {
  const name = form.value.name.trim()
  if (!name) return '请输入频道名称'
  if (name.length > 64) return '频道名称不能超过 64 个字'

  // ★ 空值单独提示（而不是报“必须大于 0”）：
  //   玩家清空了输入框，告诉他“要填”比“数字不对”更有指导性。
  if (isBlankInput(form.value.initialFund)) return '请输入初始资金'

  const fund = parsedFund.value
  if (fund === null) return '初始资金必须是数字'
  if (fund <= 0) return '初始资金必须大于 0'
  // ★ 上限（用户确认规则 > 0 且 <= 1,000,000）：
  //   没有上限时，手滑多打两个 0 会让整局的风险尺度直接消失（人人都是百万富翁）。
  if (fund > CHANNEL_INITIAL_FUND_MAX) {
    return `初始资金不能超过 ${CHANNEL_INITIAL_FUND_MAX.toLocaleString('en-US')}`
  }
  return null
})

const modeOptions = [
  {
    key: 'B' as const,
    label: 'Mode B · 半自动',
    desc: '导演设定趋势路径，系统在其上叠加随机扰动',
  },
  {
    key: 'C' as const,
    label: 'Mode C · 全手动',
    desc: '价格完全由导演手动控制（每改一次价，全场立刻生效）',
  },
]

// ===========================================================================
// 数据
// ===========================================================================
async function load(): Promise<void> {
  loading.value = true
  lastError.value = null
  try {
    const data = await getMyChannels()
    channels.value = data.channels ?? []
  } catch (error) {
    lastError.value = '频道列表加载失败'
    // eslint-disable-next-line no-console
    console.warn('[director] 频道列表加载失败：', error)
  } finally {
    loading.value = false
  }
}

function openCreateDialog(): void {
  form.value = { name: '', mode: 'C', initialFund: CHANNEL_INITIAL_FUND_DEFAULT }
  dialogVisible.value = true
}

async function handleCreate(): Promise<void> {
  if (formError.value) {
    ElMessage.warning(formError.value)
    return
  }

  // ★ 提交前再解析一次并把 null 排掉：上面已校验过，这里只是给 TS 一个保证
  //   （与“后端才是真源”一致：前端校验只是提前给出友好提示）
  const fund = parsedFund.value
  if (fund === null) {
    ElMessage.warning('初始资金必须是数字')
    return
  }

  creating.value = true
  try {
    const channel = await createChannel({
      name: form.value.name.trim(),
      mode: form.value.mode,
      initial_fund: fund,
    })

    ElMessage.success(`频道「${channel.name}」已创建，邀请码 ${channel.invite_code}`)
    dialogVisible.value = false
    await load()
  } catch (error) {
    const message =
      (error as { message?: string })?.message ?? '创建失败，请稍后重试'
    ElMessage.error(message)
  } finally {
    creating.value = false
  }
}

// ===========================================================================
// 复制邀请码
// ===========================================================================
async function copyCode(code: string): Promise<void> {
  try {
    // ⚠️ navigator.clipboard 在 http（非 localhost）下不可用，
    //    校园里用局域网 IP 访问时正好会踩到 —— 必须有降级。
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(code)
      ElMessage.success(`已复制邀请码 ${code}`)
      return
    }
    // 降级：旧式 execCommand（已废弃但仍有广泛支持，用于非安全上下文）
    const input = document.createElement('input')
    input.value = code
    document.body.appendChild(input)
    input.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(input)
    ElMessage[ok ? 'success' : 'warning'](
      ok ? `已复制邀请码 ${code}` : '复制失败，请手动选中复制',
    )
  } catch {
    ElMessage.warning('复制失败，请手动选中复制')
  }
}

// ===========================================================================
// 展示
// ===========================================================================
/** 状态徽标配色 */
function statusClass(status: Channel['status']): string {
  switch (status) {
    case 'running':
      return 'border-up/40 bg-up/10 text-up'
    case 'paused':
      return 'border-warning/40 bg-warning/10 text-warning'
    case 'ended':
      return 'border-border text-text-disabled'
    default:
      return 'border-accent/40 bg-accent/10 text-accent'
  }
}

function statusText(status: Channel['status']): string {
  return CHANNEL_STATUS_LABELS[status] ?? status
}

/** 进入导演控制台 */
function enter(channel: Channel): void {
  void router.push({ name: 'director-channel', params: { id: String(channel.id) } })
}

onMounted(() => {
  void load()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- ================= 头部 ================= -->
    <header class="flex shrink-0 flex-wrap items-center justify-between gap-2">
      <div>
        <h1 class="text-title-md text-text-primary">导演控制台</h1>
        <p class="mt-0.5 text-caption text-text-secondary">
          {{ userStore.displayName }} · 共 {{ channels.length }} 个频道
        </p>
      </div>

      <div class="flex items-center gap-2">
        <button
          type="button"
          class="rounded-btn border border-border px-3 py-1.5 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary"
          :disabled="loading"
          @click="load"
        >
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button
          type="button"
          class="rounded-btn bg-accent px-3 py-1.5 text-caption font-medium text-white transition-opacity hover:opacity-90"
          @click="openCreateDialog"
        >
          + 创建频道
        </button>
      </div>
    </header>

    <!-- ================= 错误 ================= -->
    <p
      v-if="lastError"
      class="shrink-0 rounded-btn border border-danger/40 bg-danger/10 px-3 py-2 text-[11px] text-danger"
    >
      {{ lastError }}
    </p>

    <!-- ================= 空状态 ================= -->
    <div
      v-if="!loading && channels.length === 0"
      class="flex flex-1 flex-col items-center justify-center gap-2"
    >
      <span class="text-2xl">🎬</span>
      <p class="text-caption text-text-secondary">你还没有创建过频道</p>
      <p class="text-[11px] text-text-disabled">
        创建一个频道后，把邀请码发给同学即可开始
      </p>
      <button
        type="button"
        class="mt-1 rounded-btn bg-accent px-4 py-1.5 text-caption text-white hover:opacity-90"
        @click="openCreateDialog"
      >
        创建第一个频道
      </button>
    </div>

    <!-- ================= 频道卡片 ================= -->
    <ul v-else class="grid shrink-0 gap-3 sm:grid-cols-2 xl:grid-cols-3">
      <li
        v-for="channel in channels"
        :key="channel.id"
        class="flex cursor-pointer flex-col gap-2 rounded-card border border-border bg-bg-secondary p-3 transition-all hover:border-accent/50 hover:shadow-mid"
        @click="enter(channel)"
      >
        <!-- 名称 + 状态 -->
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <div class="truncate-1 text-title-sm text-text-primary">{{ channel.name }}</div>
            <div class="mt-0.5 text-[10px] text-text-disabled">
              {{ CHANNEL_MODE_LABELS[channel.mode] ?? channel.mode }}
            </div>
          </div>
          <span
            class="shrink-0 rounded-tag border px-1.5 py-0.5 text-[10px]"
            :class="statusClass(channel.status)"
          >
            {{ statusText(channel.status) }}
          </span>
        </div>

        <!-- 邀请码（点击复制） -->
        <button
          type="button"
          class="flex items-center justify-between rounded-btn border border-border bg-bg-primary px-2 py-1.5 transition-colors hover:border-accent/50"
          title="点击复制邀请码"
          @click.stop="copyCode(channel.invite_code)"
        >
          <span class="text-[10px] text-text-secondary">邀请码</span>
          <span class="num-mono text-title-sm tracking-widest text-accent">
            {{ channel.invite_code }}
          </span>
          <span class="text-[10px] text-text-disabled">复制</span>
        </button>

        <!-- 统计 -->
        <div class="grid grid-cols-3 gap-px overflow-hidden rounded-btn border border-border bg-border">
          <div class="bg-bg-primary px-2 py-1">
            <div class="text-[10px] text-text-disabled">玩家</div>
            <div class="num-mono text-num-xs text-text-primary">{{ channel.player_count }}</div>
          </div>
          <div class="bg-bg-primary px-2 py-1">
            <div class="text-[10px] text-text-disabled">在线</div>
            <div class="num-mono text-num-xs text-up">{{ channel.online_count }}</div>
          </div>
          <div class="bg-bg-primary px-2 py-1">
            <div class="text-[10px] text-text-disabled">初始资金</div>
            <div class="num-mono text-num-xs text-text-secondary">
              {{ (channel.initial_fund / 10000).toFixed(0) }}万
            </div>
          </div>
        </div>

        <div class="text-right text-[11px] text-accent">进入控制台 →</div>
      </li>
    </ul>

    <!-- ================= 创建弹窗 ================= -->
    <Teleport to="body">
      <div
        v-if="dialogVisible"
        class="fixed inset-0 z-[1000] flex items-center justify-center bg-black/50 p-4"
        @click.self="dialogVisible = false"
      >
        <div class="w-full max-w-md rounded-modal border border-border bg-bg-secondary p-5 shadow-ultra">
          <h2 class="mb-4 text-title-md text-text-primary">创建频道</h2>

          <!-- 名称 -->
          <label class="mb-1 block text-caption text-text-secondary" for="ch-name">频道名称</label>
          <input
            id="ch-name"
            v-model="form.name"
            type="text"
            maxlength="64"
            placeholder="例如：高一(3)班模拟盘"
            class="mb-3 w-full rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
          />

          <!-- 模式 -->
          <div class="mb-1 text-caption text-text-secondary">模式</div>
          <div class="mb-3 flex flex-col gap-1.5">
            <button
              v-for="option in modeOptions"
              :key="option.key"
              type="button"
              class="rounded-btn border px-3 py-2 text-left transition-colors"
              :class="
                form.mode === option.key
                  ? 'border-accent/60 bg-accent/10'
                  : 'border-border hover:bg-bg-tertiary'
              "
              @click="form.mode = option.key"
            >
              <div class="text-caption" :class="form.mode === option.key ? 'text-accent' : 'text-text-primary'">
                {{ option.label }}
              </div>
              <div class="mt-0.5 text-[10px] leading-relaxed text-text-disabled">
                {{ option.desc }}
              </div>
            </button>
          </div>

          <!-- 初始资金 -->
          <label class="mb-1 block text-caption text-text-secondary" for="ch-fund">
            初始资金
          </label>
          <!--
            ⚠️ **不要**写 `v-model.number`（也不用 `type="number"`）：
              · `v-model.number` 会在每次按键时转换，输到一半的“1”会被当成完整输入；
              · `type="number"` 在部分浏览器上还会因滚动轮/上下键静默改值。
            这里用普通 text + inputmode="decimal"（手机端弹数字键盘）+ 提交时解析，
            解析统一走 utils/numberInput.parseNumberInput（它同时接受 string/number，
            还会剔除千分位逗号、归一全角数字 —— 见该文件头）。
          -->
          <input
            id="ch-fund"
            v-model="form.initialFund"
            type="text"
            inputmode="decimal"
            autocomplete="off"
            class="num-mono mb-1 w-full rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
          />
          <p class="mb-3 text-[10px] text-text-disabled">
            加入频道的玩家会以这个金额开局（默认
            {{ CHANNEL_INITIAL_FUND_DEFAULT.toLocaleString('en-US') }}，
            最大 {{ CHANNEL_INITIAL_FUND_MAX.toLocaleString('en-US') }}）。
          </p>

          <!-- 提示：Mode A 不能建频道 -->
          <p class="mb-4 rounded-btn border border-border bg-bg-primary/50 px-2.5 py-1.5 text-[10px] leading-relaxed text-text-disabled">
            交易大厅（Mode A）是全局沙盒，不需要也不能创建频道 ——
            只有 Mode B / C 才需要邀请码。
          </p>

          <p v-if="formError" class="mb-3 text-[11px] text-danger">{{ formError }}</p>

          <div class="flex justify-end gap-2">
            <button
              type="button"
              class="rounded-btn border border-border px-4 py-1.5 text-caption text-text-secondary hover:bg-bg-tertiary"
              :disabled="creating"
              @click="dialogVisible = false"
            >
              取消
            </button>
            <button
              type="button"
              class="rounded-btn bg-accent px-4 py-1.5 text-caption font-medium text-white hover:opacity-90 disabled:opacity-40"
              :disabled="creating || !!formError"
              @click="handleCreate"
            >
              {{ creating ? '创建中…' : '创建' }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

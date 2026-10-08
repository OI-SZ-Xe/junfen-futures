<!--
  文件路径: frontend/src/components/Director/OperationPanel.vue
  用途: 操作面板 —— 广播公告 + 敏感操作密码状态 + 其它操作的入口说明。

  需求对照
  ------------------------------------------------------------------
   · 广播公告（不需密码）   → 见上方
   · 强平指定账户（需密码） → **在玩家列表每行的 [强平] 按钮上**（见 PlayerTable）
   · 修改玩家资金（同上）   → 同上
   · 踢出玩家（需确认）     → 同上
   · 敏感操作密码状态       → 见中间那块（含「立即锁定」）

  ★★ 三个关键设计决定

  1) **强平 / 改资金 / 踢人 的按钮放在玩家列表行内，而不是这个面板里**
     这三个操作都需要「选一个玩家」。如果放在面板里，就必须先做一个玩家下拉框 ——
     多两次点击，而且导演要一边看权益一边选人，来回切换视野。
     行内按钮是唯一合理的做法（需求原文其实也是这么列的）。
     因此本面板只承担：公告 + 密码状态 + 「去哪里做敏感操作」的指引。

  2) **密码状态必须显眼可见、且能手动锁定**
     敏感操作窗口 10 分钟自动过期，但导演可能中途离开座位。
     给一个「立即锁定」按钮，等于一个手动保险栓。
     倒计时显示在按钮旁（剩余 X:XX），让导演知道什么时候会要求重新输密码。

  3) **公告是「无副作用」操作，因此不做二次确认**
     发一条公告不影响任何人的钱，最多是文案写错 —— 再确认一次只是增加摩擦。
     但长度限制要在前端提示（后端 max_length=500），
     否则导演写了一长段才发现被截 / 422。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, ref } from 'vue'

import { useDirectorStore } from '@/stores'

/** 公告长度上限（与后端 DirectorAnnounceRequest.content 的 max_length 一致） */
const MAX_ANNOUNCE_LENGTH = 500

const directorStore = useDirectorStore()

/** 公告内容 */
const content = ref('')

/** 是否已通过密码验证 */
const unlocked = computed(() => directorStore.isSensitiveUnlocked)

/** 剩余有效时间文案 */
const remainText = computed(() => directorStore.unlockRemainingText)

/** 是否可以发送 */
const canSend = computed(
  () => content.value.trim().length > 0 && !directorStore.submitting,
)

/** 字数提示（接近上限时变色） */
const lengthClass = computed(() => {
  const length = content.value.length
  if (length > MAX_ANNOUNCE_LENGTH) return 'text-danger'
  if (length > MAX_ANNOUNCE_LENGTH * 0.9) return 'text-warning'
  return 'text-text-disabled'
})

/** 常用公告模板（拍摄与课堂上最常用的几句） */
const TEMPLATES = [
  '注意：本次小测难度较高，请做好风险控制。',
  '提醒：距离收盘还有一段时间，注意保证金率。',
  '公告：本次考试为适应性考试，结果可能出人意料。',
]

function applyTemplate(text: string): void {
  content.value = text
}

async function handleSend(): Promise<void> {
  const text = content.value.trim()
  if (!text) {
    ElMessage.warning('请输入公告内容')
    return
  }
  if (text.length > MAX_ANNOUNCE_LENGTH) {
    ElMessage.warning(`公告不能超过 ${MAX_ANNOUNCE_LENGTH} 个字`)
    return
  }

  const result = await directorStore.announce(text)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '公告发送失败')
    return
  }

  const delivered = typeof result.detail?.delivered === 'number' ? result.detail.delivered : 0
  ElMessage.success(
    delivered > 0 ? `公告已推送给 ${delivered} 个连接` : '公告已发布（当前无人在线）',
  )
  content.value = ''
}

/** 手动锁定密码窗口 */
function handleLock(): void {
  directorStore.lockSensitive()
  ElMessage.info('已锁定 —— 下次敏感操作需要重新输入密码')
}
</script>

<template>
  <section class="rounded-card border border-border bg-bg-primary p-3">
    <header class="mb-2 flex items-center justify-between">
      <h3 class="text-title-sm text-text-primary">操作面板</h3>
    </header>

    <!-- ================= 敏感操作密码状态 ================= -->
    <div
      class="mb-3 flex items-center justify-between gap-2 rounded-btn border px-2.5 py-2"
      :class="unlocked ? 'border-up/40 bg-up/10' : 'border-warning/40 bg-warning/10'"
    >
      <div class="flex min-w-0 flex-col">
        <span class="text-[11px]" :class="unlocked ? 'text-up' : 'text-warning'">
          {{ unlocked ? `敏感操作已验证（剩余 ${remainText}）` : '敏感操作未验证' }}
        </span>
        <span class="text-[10px] leading-relaxed text-text-disabled">
          {{
            unlocked
              ? '期间强平 / 改资金无需再输密码'
              : '首次做强平 / 改资金时会要求输入登录密码，验证后 10 分钟内有效'
          }}
        </span>
      </div>

      <button
        v-if="unlocked"
        type="button"
        class="shrink-0 rounded-btn border border-border px-2 py-1 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
        title="立即失效（离开座位前用）"
        @click="handleLock"
      >
        锁定
      </button>
    </div>

    <!-- ================= 公告 ================= -->
    <div class="flex flex-col gap-1.5">
      <label class="flex items-center justify-between text-caption text-text-secondary" for="dir-announce">
        <span>广播公告</span>
        <span class="text-[10px]" :class="lengthClass">
          {{ content.length }} / {{ MAX_ANNOUNCE_LENGTH }}
        </span>
      </label>

      <textarea
        id="dir-announce"
        v-model="content"
        rows="2"
        :maxlength="MAX_ANNOUNCE_LENGTH + 50"
        placeholder="对频道内所有玩家广播一条公告…"
        class="w-full resize-none rounded-input border border-border bg-bg-secondary px-2 py-1.5 text-[11px] leading-relaxed text-text-primary outline-none focus:border-accent"
        :disabled="directorStore.submitting"
        @keydown.ctrl.enter="handleSend"
      />

      <!-- 常用模板 -->
      <div class="flex flex-col gap-1">
        <span class="text-[10px] text-text-disabled">常用：</span>
        <div class="flex flex-wrap gap-1">
          <button
            v-for="(text, index) in TEMPLATES"
            :key="index"
            type="button"
            class="rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
            :disabled="directorStore.submitting"
            :title="text"
            @click="applyTemplate(text)"
          >
            模板 {{ index + 1 }}
          </button>
        </div>
      </div>

      <button
        type="button"
        class="rounded-btn border border-accent/50 px-3 py-1.5 text-[11px] text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="!canSend"
        :title="canSend ? '发送公告（Ctrl+Enter）' : '请输入公告内容'"
        @click="handleSend"
      >
        发送公告
      </button>

      <p class="text-[10px] leading-relaxed text-text-disabled">
        公告会推送给频道内所有连接，也会记入频道新闻与导演日志。不需要密码。
      </p>
    </div>

    <!-- ================= 敏感操作指引 ================= -->
    <div class="mt-3 border-t border-border pt-2.5">
      <span class="text-[10px] text-text-disabled">需要密码的操作</span>
      <ul class="mt-1 flex flex-col gap-0.5 text-[10px] leading-relaxed text-text-secondary">
        <li>
          · <b>强平 / 改资金</b> —— 在右侧「玩家列表」对应那一行的按钮上（需密码）
        </li>
        <li>· <b>踢出玩家</b> —— 同上（不需要密码，但会二次确认）</li>
      </ul>
      <p class="mt-1 text-[10px] leading-relaxed text-text-disabled">
        为什么不放在这里：这三个操作都要先选中一个玩家。
        行内按钮可以直接点，不用在下拉框里找人。
      </p>
    </div>
  </section>
</template>

<!--
  文件路径: frontend/src/components/common/AppHeader.vue
  用途: 顶部导航栏 —— Logo、模式徽标、余额与杠杆、主题切换、用户区（UI 文档 6.1）。

  关键点
  ------------------------------------------------------------------
   · 高度固定 56px；用 flex 三段式（左 Logo / 中信息 / 右操作）；
   · 「余额」用等宽字体 + 中等字号：它是玩家最关心的数字之一（UI 文档 1.1）；
   · 余额来自 user store，由 /ws/game 的 player_update 实时更新 —— 这里只读，
     不主动轮询（轮询会与推送打架，还会浪费配额）；
   · 未登录时右侧显示「登录」占位按钮：登录页尚未实现，点击给出明确提示，
     而不是给一个点了没反应的死按钮；
   · 手机端隐藏部分次要信息（余额仍保留），保证关键数字可见。
-->

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'

import { ElMessage, ElMessageBox } from 'element-plus'

import ThemeToggle from '@/components/common/ThemeToggle.vue'
import { ROLE_LABELS, formatCompact } from '@/utils/format'
import { useUserStore } from '@/stores'

const userStore = useUserStore()
const router = useRouter()

/** 角色徽标文案（导演/超管需要显眼，避免误操作） */
const roleLabel = computed(() => ROLE_LABELS[userStore.role] ?? userStore.role)

/** 是否显示角色徽标（玩家不显示，减少噪声） */
const showRoleBadge = computed(() => userStore.isDirector)

/** 余额显示：等宽 + 千分位 */
const balanceText = computed(() =>
  userStore.isLoggedIn ? formatCompact(userStore.balance) : '—',
)

/** 冻结/封禁时的提示（两者文案不同，后端也用了不同的错误码） */
const frozenTip = computed(() => {
  const profile = userStore.profile
  if (!profile) return ''
  if (profile.banned) return '账号已被封禁'
  if (profile.frozen) return '断线冻结中（重连后自动解除）'
  return ''
})

function handleLoginClick(): void {
  // 登录页已实现（本步），直接跳转
  void router.push({ name: 'login' })
}

/**
 * 登出。
 *
 * 加一层确认：教室里多人共用设备，误点登出会让玩家丢掉当前游戏会话。
 * 用 ElMessageBox.confirm 而不是浏览器原生 confirm —— 后者样式无法跟随深色主题，
 * 在深色界面上会看到一块刺眼的白色原生弹窗（拍摄时很显眼）。
 */
async function handleLogout(): Promise<void> {
  try {
    await ElMessageBox.confirm('确认退出当前账号？', '退出登录', {
      confirmButtonText: '退出',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    // 用户取消：ElMessageBox 用 reject 表示取消，不是错误
    return
  }

  await userStore.logout()
  ElMessage.success('已退出登录')
  void router.push({ name: 'login' })
}
</script>

<template>
  <header
    class="flex h-app-header shrink-0 items-center justify-between gap-3 border-b border-border bg-bg-secondary px-3 sm:px-4"
  >
    <!-- ---------- 左：Logo 与模式 ---------- -->
    <div class="flex min-w-0 items-center gap-2 sm:gap-3">
      <span class="text-title-md leading-none">📊</span>
      <span class="truncate-1 text-title-sm text-text-primary">均分期货</span>

      <span
        class="rounded-tag border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[11px] text-accent"
        title="Mode A：纯随机沙盒"
      >
        Mode A
      </span>

      <span
        v-if="showRoleBadge"
        class="rounded-tag border border-warning/40 bg-warning/10 px-1.5 py-0.5 text-[11px] text-warning"
      >
        {{ roleLabel }}
      </span>
    </div>

    <!-- ---------- 中：账户信息 ---------- -->
    <div class="flex min-w-0 items-center gap-3 sm:gap-5">
      <div class="flex items-baseline gap-1.5">
        <span class="hidden text-caption text-text-secondary sm:inline">余额</span>
        <span class="num-mono text-num-sm text-text-primary sm:text-num-md">
          {{ balanceText }}
        </span>
      </div>

      <!-- 冻结提示：只在异常时出现 -->
      <span v-if="frozenTip" class="text-[11px] text-danger">{{ frozenTip }}</span>
    </div>

    <!-- ---------- 右：主题与用户 ---------- -->
    <div class="flex shrink-0 items-center gap-2">
      <ThemeToggle />

      <template v-if="userStore.isLoggedIn">
        <span class="hidden max-w-[10rem] truncate-1 text-caption text-text-secondary sm:inline">
          {{ userStore.displayName }}
        </span>
        <button
          type="button"
          class="rounded-btn border border-border px-2.5 py-1 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
          @click="handleLogout"
        >
          登出
        </button>
      </template>

      <template v-else>
        <button
          type="button"
          class="rounded-btn border border-border px-2.5 py-1 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
          @click="handleLoginClick"
        >
          登录
        </button>
      </template>
    </div>
  </header>
</template>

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
 *
 *  ★★ 手机端 ☰ 菜单按钮（本轮 P1 补丁）
 *     背景：手机端此前只有底部 5 个 Tab，**排行榜 / 成就 / 个人中心 /
 *     加入频道 / 帮助 / 导演控制台 / 超级后台 全部没有入口**（真实可用性缺陷）。
 *     桌面侧边栏是 `hidden lg:flex`（手机端隐藏），所以必须另给一个入口。
 *
 *     ★ 按钮只在**手机端**渲染（`v-if="isMobile"`，不是 CSS 隐藏）：
 *       桌面端已经有完整侧边栏，再放一个 ☰ 是多余的视觉噪声；
 *       而且 CSS 隐藏会留一个“看不见但可被 Tab 聚焦”的按钮（无障碍问题）。
 *     ★ 它在最左侧（Logo 之前）：拇指从左边缘滑入是单手最容易够到的区域。
 *     ★ 尺寸 ≥44px（`h-touch w-touch`）—— 触摸目标的硬要求。
 -->

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'

import { ElMessage, ElMessageBox } from 'element-plus'

import ThemeToggle from '@/components/common/ThemeToggle.vue'
import { useMobileLayout } from '@/composables/useMobileLayout'
import { useMobileMenu } from '@/composables/useMobileMenu'
import { ROLE_LABELS, formatCompact } from '@/utils/format'
import { useUserStore } from '@/stores'

const userStore = useUserStore()
const router = useRouter()

/** 是否手机端（决定要不要显示 ☰） */
const { isMobile } = useMobileLayout()
/** 菜单开关（与根组件里的 MobileMenuSheet 共享同一份状态） */
const { toggleMenu } = useMobileMenu()

/** 角色徽标文案（导演/超管需要显眼，避免误操作） */
const roleLabel = computed(() => ROLE_LABELS[userStore.role] ?? userStore.role)

/** 是否显示角色徽标（玩家不显示，减少噪声） */
const showRoleBadge = computed(() => userStore.isDirector)

/** 余额显示：等宽 + 千分位 */
const balanceText = computed(() =>
  userStore.isLoggedIn ? formatCompact(userStore.balance) : '—',
)

/**
 * 异常状态提示（封禁 / 断线两条，文案必须不同 —— 后端也用了不同的错误码）。
 *
 * ★★【A122】`frozen` 的语义已经改了：它**不再阻止下单**，
 *   只是「这个会话断过线」的会话状态。因此这里的文案改了：
 *   · 旧文案「断线冻结中（重连后自动解除）」会让人以为**现在不能交易** ——
 *     那是错的（现在断线不影响交易），玩家会因此不敢下单；
 *   · 新文案说明「只是连接断过、不影响下单」，避免误导。
 *
 * ⚠️ 封禁（banned）**必须**与它区分：那条是真的不能交易，且不会自动解除。
 *    两条混用会让玩家以为“等一会儿就好”或者“我是不是被封号了”。
 *
 * ⚠️ 实际运行时这条几乎不会显示：连接一建立就会清除 frozen（见 stores/game.ts 的
 *    connected 处理 + 后端 `manager.thaw_on_connect`）。留着它是**兼底**，
 *    应对“页面打开着、连接还没恢复”的那一小段时间。
 */
const frozenTip = computed(() => {
  const profile = userStore.profile
  if (!profile) return ''
  if (profile.banned) return '账号已被封禁'
  // 连接中断过：只提示连接状态，**不暗示不能交易**
  if (profile.frozen) return '连接已中断（不影响下单）'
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
    <!-- ---------- 左：☰（仅手机） + Logo 与模式 ---------- -->
    <div class="flex min-w-0 items-center gap-2 sm:gap-3">
      <!--
        ★★ 手机端 ☰ 菜单按钮（本轮 P1 补丁）：补回侧边栏在手机上隐藏后
           丢失的全部入口（排行榜/成就/个人中心/频道/帮助/导演/超管）。
      -->
      <button
        v-if="isMobile"
        type="button"
        class="flex h-touch w-touch shrink-0 items-center justify-center rounded-btn border border-border text-title-md text-text-primary transition-colors active:bg-bg-tertiary"
        title="菜单（排行榜、成就、个人中心、频道、帮助…）"
        aria-label="打开菜单"
        data-testid="mobile-menu-button"
        @click="toggleMenu"
      >
        ☰
      </button>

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

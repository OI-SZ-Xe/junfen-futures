<!--
  文件路径: frontend/src/views/Admin/AdminPanel.vue
  用途: 超级导演后台 —— Tab 容器（导演申请 / 用户管理 / 审计日志 / 频道总览）。

  需求对照
  ------------------------------------------------------------------
   · Tab 布局：导演申请 / 用户管理 / 审计日志 / 频道总览  → 本文件
   · 四个子页面各自独立                                → 见 components

  ★★ 四个关键设计决定

  1) ★ **不用 Element Plus 的 el-tabs，自己写 Tab**
     理由（三条，都是实际问题）：
       · el-tabs 会把**所有** panel 都挂载（只是 CSS 隐藏）→ 四个页面的
         `onMounted` 会**同时**触发，一进后台就打 4 组请求（申请 + 用户 + 日志 + 频道），
         其中日志请求是最重的（带分页与筛选）。
       · 而且四组 `onMounted` 里的错误会**互相覆盖** `adminStore.lastError` ——
         用户会看到「日志加载失败」但当前在看的是「导演申请」标签。
     自己的 Tab 用 `v-if`（而非 `v-show`）**懒挂载**：只有点到的标签才请求、才渲染。
     代价是切回来会重新请求 —— 对管理后台（低频操作）完全可接受。

  2) **每个标签自己管自己的加载状态与错误**
     四个子页面都从 `adminStore` 读数，但**各自的 `onMounted` 只请求自己需要的数据**。
     这意味着「切到用户管理」不会重新拉申请列表（反之亦然）。
     切回已访问过的标签时，`v-if` 会重新触发 `onMounted` —— 这是刻意的：
     管理操作后数据变化快，重新拉一次比显示过期数据更安全。

  3) **待审批数量做成角标**
     导演申请是**唯一需要主动处理**的任务（用户/日志/频道都是查看）。
     因此把 pending 数量做在 Tab 上，管理员一眼看到「有活要干」。
     角标数据由 `fetchPendingCount()` 单独查询（不是数当前列表 —— 见 store 说明）。

  4) **权限：路由守卫已拦，这里是第二道**
     路由 meta 里配了 `roles: ['super_director']`，非超管会被守卫送回首页。
     本组件仍然在开头检查一次角色 —— 因为**标签页直接访问 /admin 时，
     守卫是异步的**（要先 `restore()` 拿用户信息），理论上存在极短的窗口。
     多一道判断的成本极低，而「非超管看到管理后台界面」是不可接受的。
-->

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import AuditLogs from '@/views/Admin/AuditLogs.vue'
import ChannelOverview from '@/views/Admin/ChannelOverview.vue'
import DirectorApplications from '@/views/Admin/DirectorApplications.vue'
import UserManagement from '@/views/Admin/UserManagement.vue'
import { useAdminStore, useUserStore } from '@/stores'

const adminStore = useAdminStore()
const userStore = useUserStore()

/** 当前标签 */
type TabKey = 'applications' | 'users' | 'logs' | 'channels'
const activeTab = ref<TabKey>('applications')

/** 标签配置 */
const tabs: { key: TabKey; label: string; icon: string; hint: string }[] = [
  {
    key: 'applications',
    label: '导演申请',
    icon: '📋',
    hint: '审批导演申请 —— 批准会创建导演账号',
  },
  { key: 'users', label: '用户管理', icon: '👥', hint: '查看用户、封禁 / 解封账号' },
  { key: 'logs', label: '审计日志', icon: '🗒️', hint: '按操作 / 用户 / 时间检索审计记录' },
  { key: 'channels', label: '频道总览', icon: '📡', hint: '全部频道与在线情况' },
]

/** 是否为超级导演（第二道权限判断，见文件头说明 4） */
const isSuperDirector = computed(() => userStore.isSuperDirector)

/** 待审批数量（只有它需要主动处理，因此做成角标） */
const pendingCount = computed(() => adminStore.pendingApplicationCount)

function selectTab(key: TabKey): void {
  activeTab.value = key
}

onMounted(async () => {
  if (!isSuperDirector.value) return
  // 只拉「待审批数量」—— 具体列表由各标签自己的 onMounted 拉
  await adminStore.fetchPendingCount()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col">
    <!-- ================= 无权限（第二道判断） ================= -->
    <div
      v-if="!isSuperDirector"
      class="flex h-full flex-col items-center justify-center gap-2"
    >
      <span class="text-2xl">🔒</span>
      <p class="text-caption text-text-secondary">该页面仅超级导演可访问</p>
      <p class="text-[11px] text-text-disabled">
        你的角色：{{ userStore.role }}
      </p>
    </div>

    <!-- ================= 主体 ================= -->
    <template v-else>
      <!-- ---------- 顶部：标题 + Tab ---------- -->
      <header
        class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-bg-secondary px-3 py-2"
      >
        <div class="flex items-center gap-2">
          <span class="text-title-sm">🛡️</span>
          <h1 class="text-title-md text-text-primary">超级导演后台</h1>
          <span class="rounded-tag border border-danger/50 bg-danger/10 px-1.5 py-0.5 text-[10px] text-danger">
            全系统唯一
          </span>
        </div>

        <div class="flex items-center gap-2 text-[11px] text-text-disabled">
          <span>{{ userStore.displayName }}</span>
        </div>
      </header>

      <!-- ---------- Tab 栏 ---------- -->
      <nav class="flex shrink-0 items-center gap-1 border-b border-border bg-bg-secondary px-3">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          class="relative flex items-center gap-1.5 border-b-2 px-3 py-1.5 text-[11px] transition-colors"
          :class="
            activeTab === tab.key
              ? 'border-accent font-medium text-accent'
              : 'border-transparent text-text-secondary hover:text-text-primary'
          "
          :title="tab.hint"
          @click="selectTab(tab.key)"
        >
          <span class="text-caption leading-none">{{ tab.icon }}</span>
          <span>{{ tab.label }}</span>

          <!-- 待审批角标（只有导演申请有） -->
          <span
            v-if="tab.key === 'applications' && pendingCount > 0"
            class="rounded-tag bg-warning/20 px-1 text-[10px] text-warning"
          >
            {{ pendingCount }}
          </span>
        </button>
      </nav>

      <!-- ---------- 内容区 ---------- -->
      <!--
        ★ 用 v-if 而不是 v-show（见文件头说明 1）：
          只有当前标签的组件会被挂载 → 只有它会发请求、只有它会写 lastError。
      -->
      <div class="min-h-0 flex-1 overflow-hidden p-3">
        <DirectorApplications v-if="activeTab === 'applications'" />
        <UserManagement v-else-if="activeTab === 'users'" />
        <AuditLogs v-else-if="activeTab === 'logs'" />
        <ChannelOverview v-else-if="activeTab === 'channels'" />
      </div>
    </template>
  </div>
</template>

<!--
  文件路径: frontend/src/views/Admin/DirectorApplications.vue
  用途: 导演申请审批 —— 待审批列表（批准/拒绝）+ 历史申请（只读）。

  需求对照
  ------------------------------------------------------------------
   · 列表：申请人、用户名、理由、状态、申请时间   → 表格 5 列
   · 待审批：批准/拒绝按钮（拒绝需填理由）        → 见下方
   · 历史申请：只读                              → 非 pending 不显示操作按钮

  ★★ 四个关键设计决定

  1) **「申请人」与「用户名」是同一个东西，但界面分两列显示没有意义** ——
     需求里写了这两列，实际数据只有 `username`（申请人此时还没有账号）。
     因此合并成一列「用户名」，并把 `applied_ip` 放在下面作为辅助信息
     （超级导演判断「是不是同一个人在刷申请」时 IP 有用）。
     ⚠️ 如果以后加了「申请人备注名」之类的字段，再拆成两列。

  2) **拒绝必须填理由，且弹窗里就能填**
     后端 `DirectorRejectRequest.reason` 是 `min_length=1`（必填）。
     用 ElMessageBox.prompt 而不是 confirm：**在弹窗里直接输入**比
     「先确认 → 再弹一个输入框」少一步，而且填完就地提交。

  3) **批准要二次确认，并明确说明「会创建账号」**
     批准不是「改个状态」——它会在 `users` 表**创建一个导演账号**，
     密码就是申请人提交时填的那个。误点一下就会多出一个有建频道权限的账号，
     而且申请人会立刻能用这个账号登录。因此必须确认，
     且确认文案要写明「会用申请时填写的密码创建账号」。

  4) **非 pending 的行不显示操作按钮，但显示「谁、什么时候、为什么」**
     审批留痕的意义就在复盘。因此已批准显示审批人 ID，已拒绝显示拒绝理由。
     ⚠️ 后端只给 `reviewed_by`（用户 ID）而不是用户名 —— 界面如实显示 `#ID`，
        **不猜测**（要显示名字需要额外查用户，属于另一个接口的职责）。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted } from 'vue'

import { APPLICATION_STATUS_LABELS, type DirectorApplication, type DirectorApplicationStatus } from '@/api/admin'
import { useAdminStore } from '@/stores'
import { parseServerTime } from '@/utils/assetCurve'

const adminStore = useAdminStore()

/** 筛选选项 */
const statusOptions: { key: DirectorApplicationStatus | 'all'; label: string }[] = [
  { key: 'pending', label: '待审批' },
  { key: 'approved', label: '已批准' },
  { key: 'rejected', label: '已拒绝' },
  { key: 'all', label: '全部' },
]

/** 当前列表 */
const rows = computed(() => adminStore.applications)

/** 是否还有下一页 */
const hasMore = computed(() => adminStore.applicationHasMore)
const hasPrev = computed(() => adminStore.applicationOffset > 0)

/** 时间格式化（后端 UTC → 本地；见 utils/assetCurve.parseServerTime 的说明） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

/** 状态徽标配色 */
function statusClass(status: DirectorApplicationStatus): string {
  switch (status) {
    case 'pending':
      return 'border-warning/50 bg-warning/10 text-warning'
    case 'approved':
      return 'border-up/50 bg-up/10 text-up'
    default:
      return 'border-border text-text-disabled'
  }
}

/** 切换筛选 */
async function changeFilter(key: DirectorApplicationStatus | 'all'): Promise<void> {
  adminStore.applicationStatusFilter = key
  await adminStore.fetchApplications(true)
}

/**
 * 批准申请。
 *
 * ⚠️ 必须二次确认：这不是「改状态」，而是**创建一个导演账号**。
 */
async function handleApprove(app: DirectorApplication): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `批准「${app.username}」成为导演？\n\n` +
        '会立即执行：\n' +
        '· 用申请时填写的**密码**创建一个导演账号\n' +
        '· 该账号可以创建频道、控制行情与玩家\n\n' +
        '（密码由申请人在提交时设定，后台看不到也不应该看到。）\n\n' +
        '确认批准？',
      '确认批准导演申请',
      {
        confirmButtonText: '批准',
        cancelButtonText: '取消',
        type: 'warning',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    return
  }

  const ok = await adminStore.approve(app.id)
  if (!ok) {
    ElMessage.error(adminStore.lastError ?? '批准失败')
    return
  }
  ElMessage.success(`已批准 ${app.username}，导演账号已创建`)
}

/** 拒绝申请（理由必填，弹窗里直接填） */
async function handleReject(app: DirectorApplication): Promise<void> {
  let reason = ''
  try {
    const result = await ElMessageBox.prompt(
      `拒绝「${app.username}」的导演申请。\n\n拒绝理由必填 —— 审批留痕的意义就在「为什么没通过」。`,
      '拒绝导演申请',
      {
        confirmButtonText: '确认拒绝',
        cancelButtonText: '取消',
        type: 'warning',
        inputPlaceholder: '例如：本学期不需要新导演 / 理由不充分',
        inputValidator: (value: string) => (value && value.trim().length > 0 ? true : '请填写拒绝理由'),
        customClass: 'pre-line-message',
      },
    )
    reason = String(result.value).trim()
  } catch {
    return // 取消
  }

  const ok = await adminStore.reject(app.id, reason)
  if (!ok) {
    ElMessage.error(adminStore.lastError ?? '拒绝失败')
    return
  }
  ElMessage.success(`已拒绝 ${app.username} 的申请`)
}

onMounted(async () => {
  await Promise.all([adminStore.fetchApplications(true), adminStore.fetchPendingCount()])
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3">
    <!-- ================= 筛选 ================= -->
    <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <div class="flex overflow-hidden rounded-btn border border-border">
          <button
            v-for="option in statusOptions"
            :key="option.key"
            type="button"
            class="px-3 py-1 text-[11px] transition-colors"
            :class="
              adminStore.applicationStatusFilter === option.key
                ? 'bg-accent/15 font-medium text-accent'
                : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
            "
            @click="changeFilter(option.key)"
          >
            {{ option.label }}
            <span
              v-if="option.key === 'pending' && adminStore.pendingApplicationCount > 0"
              class="ml-1 rounded-tag bg-warning/20 px-1 text-[10px] text-warning"
            >
              {{ adminStore.pendingApplicationCount }}
            </span>
          </button>
        </div>

        <span class="text-[11px] text-text-disabled">
          共 <span class="num-mono">{{ adminStore.applicationTotal }}</span> 条
        </span>
      </div>

      <button
        type="button"
        class="rounded-btn border border-border px-2 py-1 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
        :disabled="adminStore.loading"
        @click="adminStore.fetchApplications(false)"
      >
        {{ adminStore.loading ? '加载中…' : '刷新' }}
      </button>
    </div>

    <!-- ================= 错误 ================= -->
    <p
      v-if="adminStore.lastError"
      class="shrink-0 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger"
    >
      {{ adminStore.lastError }}
    </p>

    <!-- ================= 列表 ================= -->
    <section class="flex min-h-0 flex-1 flex-col rounded-card border border-border bg-bg-secondary">
      <!-- 表头 -->
      <div
        class="grid shrink-0 grid-cols-[10rem_1fr_7rem_9rem_9rem] items-center gap-2 border-b border-border px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>用户名</div>
        <div>申请理由</div>
        <div>状态</div>
        <div>申请时间</div>
        <div class="text-center">操作</div>
      </div>

      <!-- 空状态 -->
      <div
        v-if="rows.length === 0"
        class="flex flex-1 flex-col items-center justify-center gap-1 py-10"
      >
        <span class="text-xl">📋</span>
        <span class="text-caption text-text-secondary">
          {{
            adminStore.applicationStatusFilter === 'pending'
              ? '没有待审批的申请'
              : '没有符合条件的申请'
          }}
        </span>
      </div>

      <!-- 数据行 -->
      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="app in rows"
          :key="app.id"
          class="grid grid-cols-[10rem_1fr_7rem_9rem_9rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors hover:bg-bg-tertiary/40"
        >
          <!-- 用户名 + 来源 IP -->
          <div class="min-w-0">
            <div class="truncate-1 text-text-primary">{{ app.username }}</div>
            <div v-if="app.applied_ip" class="num-mono text-[10px] text-text-disabled">
              {{ app.applied_ip }}
            </div>
          </div>

          <!-- 理由 -->
          <div class="min-w-0">
            <div v-if="app.reason" class="truncate-1 text-text-secondary" :title="app.reason">
              {{ app.reason }}
            </div>
            <div v-else class="text-text-disabled">（未填写理由）</div>

            <!-- 已拒绝时把拒绝理由显示出来（审批留痕的核心） -->
            <div v-if="app.status === 'rejected' && app.reject_reason" class="mt-0.5 truncate-1 text-[10px] text-danger" :title="app.reject_reason">
              拒绝理由：{{ app.reject_reason }}
            </div>
          </div>

          <!-- 状态 -->
          <div>
            <span class="rounded-tag border px-1.5 py-0.5 text-[10px]" :class="statusClass(app.status)">
              {{ APPLICATION_STATUS_LABELS[app.status] }}
            </span>
          </div>

          <!-- 时间（申请 + 审批信息） -->
          <div>
            <div class="num-mono text-[10px] text-text-secondary">{{ formatTime(app.created_at) }}</div>
            <div v-if="app.reviewed_at" class="num-mono text-[10px] text-text-disabled">
              审批 {{ formatTime(app.reviewed_at) }}
              <template v-if="app.reviewed_by">· #{{ app.reviewed_by }}</template>
            </div>
          </div>

          <!-- 操作：只有待审批才有按钮 -->
          <div class="flex items-center justify-center gap-1">
            <template v-if="app.status === 'pending'">
              <button
                type="button"
                class="rounded-btn border border-up/50 px-2 py-0.5 text-[10px] text-up transition-colors hover:bg-up/10 disabled:opacity-40"
                :disabled="adminStore.submitting"
                title="批准并创建导演账号"
                @click="handleApprove(app)"
              >
                批准
              </button>
              <button
                type="button"
                class="rounded-btn border border-danger/50 px-2 py-0.5 text-[10px] text-danger transition-colors hover:bg-danger/10 disabled:opacity-40"
                :disabled="adminStore.submitting"
                title="拒绝（需填理由）"
                @click="handleReject(app)"
              >
                拒绝
              </button>
            </template>
            <template v-else-if="app.status === 'approved'">
              <span class="num-mono text-[10px] text-text-disabled">
                账号 #{{ app.created_user_id ?? '—' }}
              </span>
            </template>
            <template v-else>
              <span class="text-[10px] text-text-disabled">已处理</span>
            </template>
          </div>
        </li>
      </ul>

      <!-- 分页 -->
      <footer class="flex shrink-0 items-center justify-between border-t border-border px-3 py-1.5">
        <span class="text-[10px] text-text-disabled">
          显示第 <span class="num-mono">{{ adminStore.applicationOffset + 1 }}</span> ~
          <span class="num-mono">{{ adminStore.applicationOffset + rows.length }}</span> 条
        </span>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="!hasPrev || adminStore.loading"
            @click="adminStore.applicationPrevPage()"
          >
            上一页
          </button>
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="!hasMore || adminStore.loading"
            @click="adminStore.applicationNextPage()"
          >
            下一页
          </button>
        </div>
      </footer>
    </section>

    <!-- ================= 说明 ================= -->
    <p class="shrink-0 text-[10px] leading-relaxed text-text-disabled">
      批准会**用申请时填写的密码创建导演账号**（后台看不到密码，也不应该看到）。
      拒绝理由必填 —— 审批留痕的意义就在于「为什么没通过」。
    </p>
  </div>
</template>

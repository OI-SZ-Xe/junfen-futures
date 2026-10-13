<!--
  文件路径: frontend/src/views/Admin/UserManagement.vue
  用途: 用户管理 —— 列表 + 角色/状态筛选 + 封禁/解封。

  需求对照
  ------------------------------------------------------------------
   · 列表：用户名、角色、余额、状态、注册时间          → 表格 5 列（+ 更多辅助列）
   · 筛选：角色、状态（正常/冻结/封禁）                → 见下方「★ 状态筛选的局限」
   · 每行：冻结/解冻按钮（显式布尔，幂等）              → 见下方「★★ 按钮文案」

  ★★ 四个关键设计决定

  1) ★★ **按钮文案是「封禁 / 解封」，不是「冻结 / 解冻」**
     需求写的是「冻结/解冻」，但核对后端后发现一个**命名陷阱**：
       接口路径：`POST /api/admin/users/{id}/freeze`
       body 参数：`{frozen: bool}`
       **实际写入：`users.banned`**
     而 `users.frozen` 是**断线自动冻结**（WS 巡检：离线超 30 秒置位，重连自动清除）。
     两者是**刻意分开**的（docs/08 A49）：若封禁复用 frozen，
     则「后台封禁 → 玩家离线 → 巡检认领 → 玩家重连 → **封禁被静默解除**」。

     所以：
       · 按钮写「封禁 / 解封」——这才是它真正做的事
       · 列表里把两个状态**分开显示**（断线冻结 vs 已封禁）
       · `frozen` 那一列只读（它是系统自动维护的，人工改没有意义）

     ⚠️ 若把按钮写成「解冻」，管理员会以为「这个玩家只是断线了，点一下就好」，
        而实际上他在解封一个被封禁的账号 —— **这是会把封禁放跑的错误**。

  2) **参数是显式布尔（幂等），不是翻转**
     后端刻意如此：翻转语义在**超时重试**下会把「封禁」变成「解封」。
     因此前端传 `setBanned(id, true)` —— 重复点击结果相同，不会来回翻转。

  3) ★ **状态筛选是前端筛选，且有明确局限（必须让管理员知道）**
     后端 `GET /admin/users` **只支持 role 筛选**，没有状态参数。
     因此「正常/冻结/封禁」只能前端做，而前端做就只覆盖**已加载的数据**：
       · 选状态筛选时会自动把每页提到上限 200（后端 max），
         校园规模下基本够用；
       · 若后端总数 > 200，界面会**明确警示「筛选可能不完整」**；
       · 分页时**禁用状态筛选**（否则变成「在每页里各自筛选」，毫无意义）。
     理想方案是后端加 `banned` 参数；本轮要求后端不受影响，故记入缺口表。

  4) **禁止封禁自己，并解释后果**
     后端会返回 `SELF_OPERATION_FORBIDDEN`。超级导演是**全系统唯一**，
     封了自己就再没人能解封（后台永久锁死、只能改库）。
     因此确认框里要把这条说清，而不是等后端报错。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'

import {
  USER_STATUS_LABELS,
  userStatusOf,
  type AdminUser,
  type UserStatus,
} from '@/api/admin'
// ⚠️ UserStatusFilter 定义在 stores/admin.ts（它是「筛选值」而不是接口契约），
//    从 store 导入而不是从 api 层 —— 那边没有这个导出（会报 TS2724）。
import { useAdminStore, useUserStore, type UserStatusFilter } from '@/stores'
import { formatCompact, ROLE_LABELS } from '@/utils/format'
import { parseServerTime } from '@/utils/assetCurve'
import type { UserRole } from '@/types/model'

// ★ P25：三个用户销毁/资金调整弹窗（它们内部共用 AdminDialogShell）
import AdjustBalanceDialog from '@/components/Admin/AdjustBalanceDialog.vue'
import BulkDeleteDialog from '@/components/Admin/BulkDeleteDialog.vue'
import DeleteUserDialog from '@/components/Admin/DeleteUserDialog.vue'

const adminStore = useAdminStore()
const userStore = useUserStore()

/** 我自己的 user_id（用于禁用「封禁自己」按钮） */
const myId = computed(() => userStore.profile?.id ?? null)

/** 角色筛选项 */
const roleOptions: { key: UserRole | 'all'; label: string }[] = [
  { key: 'all', label: '全部角色' },
  { key: 'player', label: '玩家' },
  { key: 'director', label: '导演' },
  { key: 'super_director', label: '超级导演' },
]

/** 状态筛选项（新增：见文件头说明 3） */
const statusOptions: { key: UserStatusFilter; label: string }[] = [
  { key: 'all', label: '全部状态' },
  { key: 'normal', label: '正常' },
  { key: 'frozen', label: '断线冻结' },
  { key: 'banned', label: '已封禁' },
]

/** 显示的行（状态筛选后） */
const rows = computed(() => adminStore.filteredUsers)

/** 时间格式化（UTC → 本地） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

/** 用户状态（三态） */
function statusOf(user: AdminUser): UserStatus {
  return userStatusOf(user)
}

/** 状态徽标配色 */
function statusClass(status: UserStatus): string {
  switch (status) {
    case 'banned':
      return 'border-danger/50 bg-danger/10 text-danger'
    case 'frozen':
      return 'border-warning/50 bg-warning/10 text-warning'
    default:
      return 'border-up/40 text-up'
  }
}

/** 角色徽标配色 */
function roleClass(role: UserRole): string {
  switch (role) {
    case 'super_director':
      return 'border-danger/50 text-danger'
    case 'director':
      return 'border-accent/50 text-accent'
    default:
      return 'border-border text-text-secondary'
  }
}

/** 切换角色筛选 */
async function changeRole(key: UserRole | 'all'): Promise<void> {
  adminStore.userRoleFilter = key
  await adminStore.fetchUsers(true)
}

/**
 * 切换状态筛选。
 *
 * ★ 切回「全部状态」时要重置分页：筛选期间用的是 200 条/页，
 *   切回来后步长变回 50，若 offset 不变会导致跳过或重复数据。
 */
async function changeStatus(key: UserStatusFilter): Promise<void> {
  adminStore.userStatusFilter = key
  adminStore.userOffset = 0
  await adminStore.fetchUsers(true)
}

/**
 * 封禁 / 解封。
 *
 * ⚠️ 传的是**目标状态的显式布尔**（幂等），不是翻转（见文件头说明 2）。
 */
async function handleToggleBan(user: AdminUser): Promise<void> {
  const name = user.username ?? `#${user.id}`
  const currentlyBanned = user.banned
  const targetBanned = !currentlyBanned

  // 自我保护：不允许封禁自己（后端也会拦，但提前拦体验更好）
  if (targetBanned && user.id === myId.value) {
    ElMessage.warning('不能封禁自己的账号 —— 超级导演全系统唯一，封了自己将无法解封')
    return
  }

  try {
    if (targetBanned) {
      await ElMessageBox.confirm(
        `确定封禁「${name}」？\n\n` +
          '· 该玩家**无法登录与交易**（错误码 USER_BANNED）\n' +
          '· 需要**手动解封**才会恢复（不会自动解除）\n' +
          '· 与该玩家的「断线冻结」无关 —— 那是系统自动维护的，重连即解\n\n' +
          '确认封禁？',
        '确认封禁账号',
        {
          confirmButtonText: '封禁',
          cancelButtonText: '取消',
          type: 'warning',
          customClass: 'pre-line-message',
        },
      )
    } else {
      await ElMessageBox.confirm(
        `确定解封「${name}」？\n\n解封后该玩家可以立即登录并正常交易。\n\n确认解封？`,
        '确认解封账号',
        {
          confirmButtonText: '解封',
          cancelButtonText: '取消',
          type: 'info',
          customClass: 'pre-line-message',
        },
      )
    }
  } catch {
    return // 取消
  }

  const ok = await adminStore.setBanned(user.id, targetBanned)
  if (!ok) {
    ElMessage.error(adminStore.lastError ?? '操作失败')
    return
  }
  ElMessage.success(targetBanned ? `已封禁 ${name}` : `已解封 ${name}`)
}

onMounted(async () => {
  await adminStore.fetchUsers(true)
})

// ===========================================================================
// P25：删除用户 / 改余额 / 批量清理
// =========================================================================
/** 删除弹窗可见 */
const deleteOpen = ref(false)
const deleteTarget = ref<AdminUser | null>(null)
/** 改余额弹窗 */
const balanceOpen = ref(false)
const balanceTarget = ref<AdminUser | null>(null)
/** 批量清理弹窗 */
const bulkOpen = ref(false)

/** 打开「删除」（目标就是这一行） */
function openDelete(user: AdminUser): void {
  deleteTarget.value = user
  deleteOpen.value = true
}

/** 打开「改余额」 */
function openBalance(user: AdminUser): void {
  balanceTarget.value = user
  balanceOpen.value = true
}

/** 删除成功（提示文案由后端给，含“连带清了几个仓/几个频道变成无导演”） */
function onDeleted(message: string): void {
  ElMessage.success(message)
}

/** 改余额成功（提示里带 before → after，后台改钱必须能看到这个变化） */
function onBalanceDone(message: string): void {
  ElMessage.success(message)
}

/** 批量清理完成 */
function onBulkDone(message: string): void {
  ElMessage.success(message)
}
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3">
    <!-- ================= 筛选 ================= -->
    <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <!-- 角色筛选（后端支持） -->
        <div class="flex items-center gap-1">
          <span class="text-[10px] text-text-disabled">角色</span>
          <select
            :value="adminStore.userRoleFilter"
            class="rounded-btn border border-border bg-bg-secondary px-2 py-1 text-[11px] text-text-primary outline-none focus:border-accent"
            @change="changeRole(($event.target as HTMLSelectElement).value as UserRole | 'all')"
          >
            <option v-for="option in roleOptions" :key="option.key" :value="option.key">
              {{ option.label }}
            </option>
          </select>
        </div>

        <!-- 状态筛选（前端筛选，见文件头说明 3） -->
        <div class="flex items-center gap-1">
          <span class="text-[10px] text-text-disabled">状态</span>
          <select
            :value="adminStore.userStatusFilter"
            class="rounded-btn border border-border bg-bg-secondary px-2 py-1 text-[11px] text-text-primary outline-none focus:border-accent"
            @change="changeStatus(($event.target as HTMLSelectElement).value as UserStatusFilter)"
          >
            <option v-for="option in statusOptions" :key="option.key" :value="option.key">
              {{ option.label }}
            </option>
          </select>
        </div>

        <span class="text-[11px] text-text-disabled">
          共 <span class="num-mono">{{ adminStore.userTotal }}</span> 人
          <template v-if="adminStore.userStatusFilter !== 'all'">
            · 本页筛选出 <span class="num-mono text-text-secondary">{{ rows.length }}</span>
          </template>
        </span>
      </div>

      <div class="flex items-center gap-1">
        <button
          type="button"
          data-testid="bulk-delete-open"
          class="rounded-btn border border-danger/50 px-2 py-1 text-[11px] text-danger transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-40"
          :disabled="adminStore.loading"
          title="按用户名前缀批量清理（先预览，再输密码确认）"
          @click="bulkOpen = true"
        >
          🧹 清理测试账号
        </button>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-1 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          :disabled="adminStore.loading"
          @click="adminStore.fetchUsers(false)"
        >
          {{ adminStore.loading ? '加载中…' : '刷新' }}
        </button>
      </div>
    </div>

    <!-- ================= ★ 状态筛选局限警示 ================= -->
    <!--
      这条警示是**必须**的：前端筛选只覆盖已加载的数据，
      若总数超过单页上限（200），未加载的用户里可能还有符合条件的人。
      不说的话管理员会以为「只有这几个被封禁的账号」。
    -->
    <p
      v-if="adminStore.statusFilterIncomplete"
      class="shrink-0 rounded-btn border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-[10px] leading-relaxed text-warning"
    >
      ⚠️ 状态筛选由**前端**完成（后端用户接口只支持按角色筛选），
      只覆盖已加载的 {{ adminStore.MAX_LIMIT }} 条。
      当前系统共 <span class="num-mono">{{ adminStore.userTotal }}</span> 人，
      **筛选结果可能不完整**。请先用「角色」筛小范围，或按需刷新。
    </p>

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
        class="grid shrink-0 grid-cols-[1.4fr_6rem_6.5rem_6rem_6rem_6rem_11.5rem] items-center gap-2 border-b border-border px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>用户名</div>
        <div>角色</div>
        <div class="text-right">余额</div>
        <div class="text-center">状态</div>
        <div class="text-center">断线冻结</div>
        <div>注册时间</div>
        <div class="text-center">操作</div>
      </div>

      <!-- 空状态 -->
      <div
        v-if="rows.length === 0"
        class="flex flex-1 flex-col items-center justify-center gap-1 py-10"
      >
        <span class="text-xl">👤</span>
        <span class="text-caption text-text-secondary">没有符合条件的用户</span>
      </div>

      <!-- 数据行 -->
      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="user in rows"
          :key="user.id"
          class="grid grid-cols-[1.4fr_6rem_6.5rem_6rem_6rem_6rem_11.5rem] items-center gap-2 border-b border-border/40 px-3 py-1.5 text-[11px] transition-colors"
          :class="user.banned ? 'bg-danger/[0.06]' : 'hover:bg-bg-tertiary/40'"
        >
          <!-- 用户名 + ID -->
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <span class="truncate-1" :class="user.username ? 'text-text-primary' : 'text-text-disabled italic'">
                {{ user.username ?? '匿名玩家' }}
              </span>
              <span
                v-if="user.id === myId"
                class="shrink-0 rounded-tag border border-accent/50 px-1 text-[9px] text-accent"
              >
                我
              </span>
            </div>
            <div class="num-mono text-[10px] text-text-disabled">
              #{{ user.id }}
              <template v-if="user.reset_count > 0">· 重置 {{ user.reset_count }} 次</template>
            </div>
          </div>

          <!-- 角色 -->
          <div>
            <span class="rounded-tag border px-1.5 py-0.5 text-[10px]" :class="roleClass(user.role)">
              {{ ROLE_LABELS[user.role] ?? user.role }}
            </span>
          </div>

          <!-- 余额 -->
          <div class="num-mono text-right" :class="user.balance < 0 ? 'text-danger' : 'text-text-secondary'">
            {{ formatCompact(user.balance) }}
          </div>

          <!-- 状态（三态合并显示：封禁 > 断线冻结 > 正常） -->
          <div class="text-center">
            <span class="rounded-tag border px-1.5 py-0.5 text-[10px]" :class="statusClass(statusOf(user))">
              {{ USER_STATUS_LABELS[statusOf(user)] }}
            </span>
          </div>

          <!-- 断线冻结（只读：系统自动维护，人工改没有意义） -->
          <div class="text-center text-[10px]">
            <span v-if="user.frozen" class="text-warning" title="离线超 30 秒被系统冻结，玩家重连即自动解除">
              已冻结
            </span>
            <span v-else class="text-text-disabled">—</span>
          </div>

          <!-- 注册时间 -->
          <div class="num-mono text-[10px] text-text-secondary">{{ formatTime(user.created_at) }}</div>

          <!-- 操作：封禁/解封 + 改余额 + 删除 -->
          <div class="flex items-center justify-center gap-1">
            <button
              type="button"
              class="rounded-btn border px-2 py-0.5 text-[10px] transition-colors disabled:cursor-not-allowed disabled:opacity-35"
              :class="
                user.banned
                  ? 'border-up/50 text-up hover:bg-up/10'
                  : 'border-danger/50 text-danger hover:bg-danger/10'
              "
              :disabled="adminStore.submitting || (user.id === myId && !user.banned)"
              :title="
                user.id === myId && !user.banned
                  ? '不能封禁自己 —— 超级导演全系统唯一，封了自己将无法解封'
                  : user.banned
                    ? '解封该账号（需手动解封，不会自动解除）'
                    : '封禁该账号（错误码 USER_BANNED，需手动解封）'
              "
              @click="handleToggleBan(user)"
            >
              {{ user.banned ? '解封' : '封禁' }}
            </button>

            <button
              type="button"
              data-testid="adjust-balance"
              class="rounded-btn border border-accent/50 px-2 py-0.5 text-[10px] text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-35"
              :disabled="adminStore.submitting"
              title="修改该用户的大厅余额（set / add / subtract，需二次密码）"
              @click="openBalance(user)"
            >
              改余额
            </button>

            <!--
              ★ 删除按钮对「自己」和「超管」都是禁用的（与服务端一致）：
                服务端会 400/403 拦住，但**禁用了才不会让人白点一次**。
            -->
            <button
              type="button"
              data-testid="delete-user"
              class="rounded-btn border border-danger/50 px-2 py-0.5 text-[10px] text-danger transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-35"
              :disabled="adminStore.submitting || user.id === myId || user.role === 'super_director'"
              :title="
                user.id === myId
                  ? '不能删除自己 —— 超级导演全系统唯一，删了将无法再管理后台'
                  : user.role === 'super_director'
                    ? '超级导演账号受保护，不可删除'
                    : '硬删除该账号（需逐字输入用户名确认；有持仓时需二次确认）'
              "
              @click="openDelete(user)"
            >
              删除
            </button>
          </div>
        </li>
      </ul>

      <!-- 分页 -->
      <footer class="flex shrink-0 items-center justify-between border-t border-border px-3 py-1.5">
        <span class="text-[10px] text-text-disabled">
          显示第 <span class="num-mono">{{ adminStore.userOffset + 1 }}</span> ~
          <span class="num-mono">{{ adminStore.userOffset + adminStore.users.length }}</span> 条
        </span>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="adminStore.userOffset <= 0 || adminStore.loading"
            @click="adminStore.userPrevPage()"
          >
            上一页
          </button>
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="!adminStore.userHasMore || adminStore.loading || adminStore.userStatusFilter !== 'all'"
            :title="
              adminStore.userStatusFilter !== 'all'
                ? '状态筛选启用时不能翻页 —— 否则会变成「在每一页里各自筛选」，结果没有意义'
                : '下一页'
            "
            @click="adminStore.userNextPage()"
          >
            下一页
          </button>
        </div>
      </footer>
    </section>

    <!-- ================= 说明 ================= -->
    <p class="shrink-0 text-[10px] leading-relaxed text-text-disabled">
      界面上的「封禁 / 解封」操作的是 <b class="text-text-secondary">banned</b>（运营封禁，需手动解封）。
      「断线冻结」是 <b class="text-text-secondary">frozen</b>，由系统在玩家离线超 30 秒时自动设置、
      重连时自动解除 —— 两者互不干扰，因此这里把 frozen 单独显示且不可手动修改。
      「改余额」只动<b class="text-text-secondary">大厅余额</b>（不动频道钱包）；
      「删除」是<b class="text-text-secondary">硬删除</b>，会连带清掉他的持仓/订单/结算单/贷款。
    </p>

    <!-- ================= P25：三个弹窗 ================= -->
    <DeleteUserDialog v-model="deleteOpen" :user="deleteTarget" @done="onDeleted" />
    <AdjustBalanceDialog v-model="balanceOpen" :user="balanceTarget" @done="onBalanceDone" />
    <BulkDeleteDialog v-model="bulkOpen" @done="onBulkDone" />
  </div>
</template>

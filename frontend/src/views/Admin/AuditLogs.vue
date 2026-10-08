<!--
  文件路径: frontend/src/views/Admin/AuditLogs.vue
  用途: 审计日志 —— 按 action / user_id / 时间范围筛选 + 分页。

  需求对照
  ------------------------------------------------------------------
   · 筛选：action、user_id、时间范围  → 筛选栏
   · 列表：时间、用户、操作、详情     → 表格 4 列（+ IP）
   · 分页                            → 底部

  ★★ 四个关键设计决定

  1) ★ **`action` 用「下拉选择」而不是「自由文本输入」**
     后端的 `action` 筛选是**精确匹配**（`AuditLog.action == action`）。
     若做成自由文本，管理员打错一个字母就得到空结果，
     而界面上不会提示「没有这个 action」—— 看起来像「这段时间没有日志」。
     因此这里列出了**代码里实际会写入的全部 action**（已逐个核对写入点）：

       导演操作（api/director.py） set_price / trigger_event / pin / liquidate /
                                  balance / director_balance / announce /
                                  start / pause / resume / end / kick
       后台操作（api/admin.py）    director_apply / director_approve /
                                  director_account_created / director_reject /
                                  admin_freeze / admin_unfreeze
       资金动作（services）        borrow / repay / dividend

     ⚠️ 仍保留「自定义输入」入口：万一后端加了新 action 而前端还没更新，
        不能因为下拉框里没有就完全查不到（这是**降级而非阻断**）。
        但选择「自定义」时会提示「必须与后端 action 完全一致，否则查不到」。

  2) **时间范围用两个 datetime-local 输入，并交给 `toISOString()`**
     后端会 `_to_naive_utc` 转换；若前端拼一个本地时间字符串（无时区）会差 8 小时
     ——表现为「查今天的日志，结果是昨天下午的」。
     因此这里把 `datetime-local` 的值转成 Date 再 `toISOString()`（带 Z），
     由 api 层统一处理（见 api/admin.ts 说明 5）。
     另外后端区间是**闭区间**，所以「当天 23:59:59」能查到最后一秒。

  3) **「结束时间」自动补一个「当天 23:59:59」的快捷按钮**
     管理员最常用的筛选是「今天」。而 `datetime-local` 手动填到秒很烦，
     因此提供「今天 / 最近 1 小时 / 最近 24 小时」三个快捷区间。

  4) **详情列从 detail 里提取，且键名逐个核对过后端**
     ⚠️ 这条参照 **docs/09 S5** 的教训：`detail` 是 `Dict[str, Any]`，
        TypeScript 拦不住任何键名错误 —— 写错了只是显示空，不报错。
        因此这里的键名都来自后端**写入点**（api/admin.py:140 的 AuditLog 构造）。

     ⚠️ 特别提醒：后端有个 `detail` 里存的是 `changed: bool`（本次是否真的改变了状态），
        而不是「改成什么」—— 因为封禁接口是幂等的，重复封禁一次 `changed=False`。
        界面上要如实显示这一点，否则管理员会以为操作没生效。
-->

<script setup lang="ts">
import { computed, onMounted } from 'vue'

import type { AuditLog } from '@/api/admin'
import { useAdminStore } from '@/stores'
import { parseServerTime } from '@/utils/assetCurve'

const adminStore = useAdminStore()

/**
 * action → 中文。
 *
 * ⚠️ 与后端各处 `action="..."` 字面量对应。未命中的 action **原样显示**
 *    （而不是显示「未知」）—— 后端加新动作时前端不该把它藏起来。
 */
const ACTION_LABELS: Record<string, string> = {
  // ---- 导演操作 ----
  set_price: '导演改价',
  trigger_event: '导演触发事件',
  pin: '导演插针',
  liquidate: '导演强平玩家',
  balance: '导演修改资金',
  director_balance: '导演改资金（审计）',
  announce: '导演广播公告',
  start: '频道开始',
  pause: '频道暂停',
  resume: '频道恢复',
  end: '频道结束',
  kick: '踢出玩家',
  // ---- 后台操作 ----
  director_apply: '提交导演申请',
  director_approve: '批准导演申请',
  director_account_created: '创建导演账号',
  director_reject: '拒绝导演申请',
  admin_freeze: '封禁账号',
  admin_unfreeze: '解封账号',
  // ---- 资金动作 ----
  borrow: '借款',
  repay: '还款',
  dividend: '分红发放',
}

/** 下拉选项（含「全部」与「自定义」） */
const ACTION_OPTIONS = Object.keys(ACTION_LABELS).sort()

/** 是否使用自定义 action 输入 */
const useCustomAction = computed(() => !ACTION_OPTIONS.includes(adminStore.logActionFilter) && adminStore.logActionFilter !== '')

/** 「危险 / 值得注意」的 action（整行高亮，便于扫视） */
const NOTE_WORTHY_ACTIONS = new Set([
  'liquidate',
  'balance',
  'director_balance',
  'admin_freeze',
  'admin_unfreeze',
  'director_approve',
  'director_reject',
  'kick',
])

function actionLabel(action: string | null | undefined): string {
  if (!action) return '—'
  return ACTION_LABELS[action] ?? action
}

function isNoteworthy(action: string | null | undefined): boolean {
  return action ? NOTE_WORTHY_ACTIONS.has(action) : false
}

/** 时间格式化到秒（审计日志需要精确到秒） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** 从 detail 取数字/字符串（兼容后端写字符串的情况） */
function pick(detail: Record<string, unknown> | null | undefined, key: string): string | null {
  if (!detail) return null
  const value = detail[key]
  if (value === null || value === undefined) return null
  if (typeof value === 'number') return String(value)
  if (typeof value === 'string') return value
  if (typeof value === 'boolean') return value ? '是' : '否'
  return null
}

/**
 * 详情摘要。
 *
 * ⚠️ 键名逐个核对过后端**写入点**（见文件头说明 4）。
 */
function detailText(log: AuditLog): string {
  const detail = log.detail ?? {}
  const action = log.action ?? ''
  const parts: string[] = []

  if (action === 'admin_freeze' || action === 'admin_unfreeze') {
    const operator = pick(detail, 'operator_username')
    const target = pick(detail, 'target_username')
    if (operator) parts.push(`操作人 ${operator}`)
    if (target) parts.push(`目标 ${target}`)
    // ★ changed=false 表示「状态本来就是那样」—— 幂等接口的必然结果，必须如实说
    const changed = detail.changed
    if (typeof changed === 'boolean') {
      parts.push(changed ? '状态已变更' : '状态未变化（本就如此）')
    }
    const reason = pick(detail, 'reason')
    if (reason) parts.push(`理由 ${reason}`)
  } else if (action === 'director_apply') {
    const username = pick(detail, 'username')
    if (username) parts.push(`申请人 ${username}`)
  } else if (action === 'director_approve' || action === 'director_reject') {
    const appId = pick(detail, 'application_id')
    if (appId) parts.push(`申请 #${appId}`)
    const reason = pick(detail, 'reason')
    if (reason) parts.push(`理由 ${reason}`)
  } else if (action === 'director_account_created') {
    const username = pick(detail, 'username')
    const userId = pick(detail, 'created_user_id') ?? pick(detail, 'user_id')
    if (username) parts.push(`账号 ${username}`)
    if (userId) parts.push(`#${userId}`)
  } else if (action === 'borrow' || action === 'repay') {
    const amount = pick(detail, 'amount')
    if (amount) parts.push(`金额 ${amount}`)
  } else if (action === 'dividend') {
    const amount = pick(detail, 'amount')
    if (amount) parts.push(`金额 ${amount}`)
  }

  if (parts.length === 0) {
    // 兜底：列出键名。
    // ⚠️ 看到这种输出就说明这里漏了一个 action 的解析（漏解 = 需要修的代码），
    //    而不是「后端字段变了」的常态。见 docs/09 S5。
    const keys = Object.keys(detail)
    return keys.length > 0 ? keys.join(', ') : '—'
  }
  return parts.join(' · ')
}

/** 切换 action 筛选 */
async function applyFilters(): Promise<void> {
  await adminStore.fetchLogs(true)
}

/** 快捷时间区间 */
async function applyQuickRange(range: 'today' | 'hour' | 'day'): Promise<void> {
  const now = new Date()
  if (range === 'today') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0, 0)
    // 结束时间用「今天 23:59:59」——后端是闭区间，能覆盖最后一秒
    const end = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59, 59)
    adminStore.logStart = start
    adminStore.logEnd = end
  } else if (range === 'hour') {
    adminStore.logStart = new Date(now.getTime() - 60 * 60 * 1000)
    adminStore.logEnd = now
  } else {
    adminStore.logStart = new Date(now.getTime() - 24 * 60 * 60 * 1000)
    adminStore.logEnd = now
  }
  await applyFilters()
}

/** 清空筛选 */
async function clearFilters(): Promise<void> {
  adminStore.clearLogFilters()
  await applyFilters()
}

/** datetime-local 输入 → store（Date） */
function onStartInput(event: Event): void {
  const value = (event.target as HTMLInputElement).value
  adminStore.logStart = value ? new Date(value) : null
}

function onEndInput(event: Event): void {
  const value = (event.target as HTMLInputElement).value
  adminStore.logEnd = value ? new Date(value) : null
}

/** Date → datetime-local 的 value（本地时间格式，供输入框回显） */
function toLocalInputValue(date: Date | null): string {
  if (!date) return ''
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** user_id 输入（数字） */
function onUserIdInput(event: Event): void {
  const raw = (event.target as HTMLInputElement).value.trim()
  const parsed = Number.parseInt(raw, 10)
  adminStore.logUserIdFilter = Number.isFinite(parsed) && parsed > 0 ? parsed : null
}

onMounted(async () => {
  await adminStore.fetchLogs(true)
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3">
    <!-- ================= 筛选栏 ================= -->
    <section class="shrink-0 rounded-card border border-border bg-bg-secondary p-2.5">
      <div class="flex flex-wrap items-center gap-2">
        <!-- action -->
        <div class="flex items-center gap-1">
          <span class="text-[10px] text-text-disabled">操作</span>
          <select
            :value="useCustomAction ? '__custom__' : adminStore.logActionFilter"
            class="rounded-btn border border-border bg-bg-primary px-2 py-1 text-[11px] text-text-primary outline-none focus:border-accent"
            @change="
              (event) => {
                const value = (event.target as HTMLSelectElement).value
                adminStore.logActionFilter = value === '__custom__' ? ' ' : value === '' ? '' : value
              }
            "
          >
            <option value="">全部操作</option>
            <option v-for="key in ACTION_OPTIONS" :key="key" :value="key">
              {{ ACTION_LABELS[key] }}（{{ key }}）
            </option>
            <option value="__custom__">自定义…</option>
          </select>
        </div>

        <!-- 自定义 action 输入（仅在选择「自定义」时出现） -->
        <input
          v-if="useCustomAction"
          :value="adminStore.logActionFilter.trim()"
          type="text"
          placeholder="action（需与后端完全一致）"
          class="num-mono w-40 rounded-btn border border-warning/50 bg-bg-primary px-2 py-1 text-[11px] text-text-primary outline-none focus:border-accent"
          @input="adminStore.logActionFilter = ($event.target as HTMLInputElement).value"
        />

        <!-- user_id -->
        <div class="flex items-center gap-1">
          <span class="text-[10px] text-text-disabled">用户 ID</span>
          <input
            :value="adminStore.logUserIdFilter ?? ''"
            type="number"
            min="1"
            placeholder="全部"
            class="num-mono w-20 rounded-btn border border-border bg-bg-primary px-2 py-1 text-[11px] text-text-primary outline-none focus:border-accent"
            @input="onUserIdInput"
          />
        </div>

        <!-- 时间范围 -->
        <div class="flex items-center gap-1">
          <span class="text-[10px] text-text-disabled">从</span>
          <input
            :value="toLocalInputValue(adminStore.logStart)"
            type="datetime-local"
            step="1"
            class="num-mono rounded-btn border border-border bg-bg-primary px-1.5 py-1 text-[10px] text-text-primary outline-none focus:border-accent"
            @input="onStartInput"
          />
          <span class="text-[10px] text-text-disabled">到</span>
          <input
            :value="toLocalInputValue(adminStore.logEnd)"
            type="datetime-local"
            step="1"
            class="num-mono rounded-btn border border-border bg-bg-primary px-1.5 py-1 text-[10px] text-text-primary outline-none focus:border-accent"
            @input="onEndInput"
          />
        </div>

        <!-- 操作按钮 -->
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="rounded-btn bg-accent px-3 py-1 text-[11px] text-white transition-opacity hover:opacity-90 disabled:opacity-40"
            :disabled="adminStore.loading"
            @click="applyFilters"
          >
            {{ adminStore.loading ? '查询中…' : '查询' }}
          </button>
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-1 text-[11px] text-text-secondary transition-colors hover:bg-bg-tertiary"
            @click="clearFilters"
          >
            清空
          </button>
        </div>
      </div>

      <!-- 快捷区间 -->
      <div class="mt-2 flex flex-wrap items-center gap-1.5">
        <span class="text-[10px] text-text-disabled">快捷：</span>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          @click="applyQuickRange('today')"
        >
          今天
        </button>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          @click="applyQuickRange('hour')"
        >
          最近 1 小时
        </button>
        <button
          type="button"
          class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
          @click="applyQuickRange('day')"
        >
          最近 24 小时
        </button>

        <span class="ml-1 text-[11px] text-text-disabled">
          共 <span class="num-mono">{{ adminStore.logTotal }}</span> 条
        </span>
      </div>

      <!-- 自定义 action 的提醒 -->
      <p v-if="useCustomAction" class="mt-1.5 text-[10px] text-warning">
        ⚠️ 后端 action 筛选是**精确匹配** —— 必须与后端完全一致（区分大小写），否则查不到任何记录。
      </p>
    </section>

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
        class="grid shrink-0 grid-cols-[11rem_5rem_9rem_1fr_7.5rem] items-center gap-2 border-b border-border px-3 py-1.5 text-[10px] text-text-disabled"
      >
        <div>时间</div>
        <div>用户</div>
        <div>操作</div>
        <div>详情</div>
        <div>来源 IP</div>
      </div>

      <!-- 空状态 -->
      <div
        v-if="adminStore.logs.length === 0"
        class="flex flex-1 flex-col items-center justify-center gap-1 py-10"
      >
        <span class="text-xl">🗒️</span>
        <span class="text-caption text-text-secondary">没有符合条件的日志</span>
        <span class="text-[10px] text-text-disabled">试试放宽时间范围，或清空筛选</span>
      </div>

      <!-- 数据行 -->
      <ul v-else class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="log in adminStore.logs"
          :key="log.id"
          class="grid grid-cols-[11rem_5rem_9rem_1fr_7.5rem] items-start gap-2 border-b border-border/40 px-3 py-1 text-[10px] transition-colors"
          :class="isNoteworthy(log.action) ? 'bg-warning/[0.04]' : 'hover:bg-bg-tertiary/40'"
        >
          <div class="num-mono text-text-secondary">{{ formatTime(log.created_at) }}</div>

          <div class="num-mono text-text-disabled">
            {{ log.user_id !== null && log.user_id !== undefined ? `#${log.user_id}` : '系统' }}
          </div>

          <div>
            <span
              class="rounded-tag border px-1"
              :class="
                isNoteworthy(log.action)
                  ? 'border-warning/50 text-warning'
                  : 'border-border text-text-secondary'
              "
              :title="log.action ?? ''"
            >
              {{ actionLabel(log.action) }}
            </span>
          </div>

          <div class="min-w-0 break-words text-text-disabled" :title="detailText(log)">
            {{ detailText(log) }}
          </div>

          <div class="num-mono text-text-disabled">{{ log.ip ?? '—' }}</div>
        </li>
      </ul>

      <!-- 分页 -->
      <footer class="flex shrink-0 items-center justify-between border-t border-border px-3 py-1.5">
        <span class="text-[10px] text-text-disabled">
          显示第 <span class="num-mono">{{ adminStore.logOffset + 1 }}</span> ~
          <span class="num-mono">{{ adminStore.logOffset + adminStore.logs.length }}</span> 条
          （共 <span class="num-mono">{{ adminStore.logTotal }}</span> 条）
        </span>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="adminStore.logOffset <= 0 || adminStore.loading"
            @click="adminStore.logPrevPage()"
          >
            上一页
          </button>
          <button
            type="button"
            class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary disabled:cursor-not-allowed disabled:opacity-35"
            :disabled="!adminStore.logHasMore || adminStore.loading"
            @click="adminStore.logNextPage()"
          >
            下一页
          </button>
        </div>
      </footer>
    </section>

    <!-- ================= 说明 ================= -->
    <p class="shrink-0 text-[10px] leading-relaxed text-text-disabled">
      时间区间是<b class="text-text-secondary">闭区间</b>（含首尾），因此「今天 23:59:59」能覆盖最后一秒。
      时间已按你的本地时区显示（后端存的是 UTC）。
      <template v-if="adminStore.logs.some((l) => detailText(l).includes('状态未变化'))">
        其中出现「状态未变化（本就如此）」的封禁记录，表示该账号当时已是目标状态 ——
        <b class="text-text-secondary">这是幂等接口的正常结果，不是操作失败</b>。
      </template>
    </p>
  </div>
</template>

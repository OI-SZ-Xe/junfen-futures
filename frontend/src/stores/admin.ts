/**
 * 文件路径: frontend/src/stores/admin.ts
 * 用途: 超级导演后台 store —— 导演申请 / 用户管理 / 审计日志 / 频道总览。
 *
 * ★★ 四个关键设计决定
 *
 *   1) ⚠️⚠️ **「封禁」改的是 `banned`，不是 `frozen`**（最容易踩，必须读懂）
 *      `users` 表有两个看起来很像的字段（docs/08 A49 刻意拆分）：
 *        frozen ← **断线自动冻结**：WS 巡检发现离线超 30 秒就置位，玩家重连**自动清除**
 *        banned ← **运营封禁**：管理员手动设置，**必须人工解封**
 *      后端接口路径叫 `/users/{id}/freeze`、body 参数叫 `frozen`，
 *      但写入的是 **`banned`** —— 这是历史命名，改不动了。
 *      **后果**：如果前端把这个按钮写成「解冻」，管理员会以为
 *      「这个玩家只是断线了，点一下就好」，而实际上他在解封一个被封禁的账号。
 *      因此本文件里的方法名统一叫 `setBanned`，UI 文案统一叫「封禁 / 解封」，
 *      并在列表里把两个状态**分开显示**。
 *
 *   2) **参数是「目标状态的显式布尔」，不是「翻转」**
 *      后端刻意如此：翻转语义在**超时重试**下会出错 ——
 *      网络超时后前端重发一次就把「封禁」变成了「解封」，
 *      而调用方以为自己只是封了一次。因此 `setUserBanned(id, true)` 是幂等的。
 *      前端也**没有**「点一次切换一次」的写法。
 *
 *   3) ⚠️ **用户列表的「状态筛选」是前端筛选，有明确局限**（必须知道）
 *      后端 `GET /admin/users` **只支持 `role` 筛选**，没有状态参数。
 *      因此「正常 / 冻结 / 封禁」只能在前端做 —— 而前端做就有两个坑：
 *        · **只覆盖已加载的那一页**（若只加载了 50 条，筛选结果也只在这 50 条里）
 *        · **`total` 数字不会变**（后端返回的是未筛选的总数）
 *      本 store 的处理方式：
 *        a) 选择「状态筛选」时，**自动把每页条数提到上限 200**（后端 max=200），
 *           这样在校园规模（用户量几十~几百）下筛选实际上是完整的；
 *        b) 若 `total > 200`，在界面上**明确警示**「筛选可能不完整」，
 *           而不是假装筛选是全量的；
 *        c) 分页时**禁用状态筛选**（否则会变成「在每一页里各自筛选」，结果毫无意义）。
 *      **这不是理想方案**，理想方案是后端加一个 `banned` 查询参数。
 *      已记入 README 缺口表 —— 但当前不做后端改动（本轮要求后端不受影响）。
 *
 *   4) **审计日志的时间筛选用 `toISOString()`**
 *      后端会 `_to_naive_utc` 把传入时间转成 naive UTC；
 *      若前端拼一个本地时间字符串（无时区），会差 8 小时 ——
 *      表现为「查今天的日志，结果查出来的是昨天下午的」。
 *      因此统一交给 `toISOString()`（带 Z 后缀），后端能正确解释。
 *      另外后端区间是**闭区间**（含首尾），所以「当天 23:59:59」能查到最后一秒。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  adminApi,
  approveApplication,
  describeAdminError,
  listAllChannels,
  listApplications,
  listAuditLogs,
  listUsers,
  rejectApplication,
  setUserBanned,
  userStatusOf,
  type AdminAdjustBalanceResult,
  type AdminBulkDeleteResult,
  type AdminChannel,
  type AdminUser,
  type AuditLog,
  type BalanceAdjustMode,
  type DirectorApplication,
  type DirectorApplicationStatus,
  type UserStatus,
} from '@/api/admin'
import { ERROR_CODES, isApiError, type ApiError } from '@/utils/request'
import type { UserRole } from '@/types/model'

/** 默认每页条数（与后端 DEFAULT_PAGE_LIMIT 一致） */
const DEFAULT_LIMIT = 50
/** 每页条数上限（与后端 MAX_PAGE_LIMIT 一致） */
const MAX_LIMIT = 200

/** 用户列表的「状态」筛选值（含「全部」） */
export type UserStatusFilter = UserStatus | 'all'

export const useAdminStore = defineStore('admin', () => {
  // =========================================================================
  // state：导演申请
  // =========================================================================
  const applications = ref<DirectorApplication[]>([])
  const applicationTotal = ref(0)
  const applicationStatusFilter = ref<DirectorApplicationStatus | 'all'>('pending')
  const applicationOffset = ref(0)
  const applicationHasMore = ref(false)

  /** 待审批数量（侧栏/角标用；单独查一次 pending） */
  const pendingCount = ref(0)

  // =========================================================================
  // state：用户管理
  // =========================================================================
  const users = ref<AdminUser[]>([])
  const userTotal = ref(0)
  const userRoleFilter = ref<UserRole | 'all'>('all')
  const userStatusFilter = ref<UserStatusFilter>('all')
  const userOffset = ref(0)
  const userHasMore = ref(false)

  // =========================================================================
  // state：审计日志
  // =========================================================================
  const logs = ref<AuditLog[]>([])
  const logTotal = ref(0)
  const logActionFilter = ref('')
  const logUserIdFilter = ref<number | null>(null)
  const logStart = ref<Date | null>(null)
  const logEnd = ref<Date | null>(null)
  const logOffset = ref(0)
  const logHasMore = ref(false)

  // =========================================================================
  // state：频道总览
  // =========================================================================
  const channels = ref<AdminChannel[]>([])
  const channelTotal = ref(0)
  const channelRunningCount = ref(0)
  const channelOnlineCount = ref(0)

  // =========================================================================
  // state：通用
  // =========================================================================
  const loading = ref(false)
  const submitting = ref(false)
  const lastError = ref<string | null>(null)

  // =========================================================================
  // getters
  // =========================================================================
  /** 当前页的用户（**状态筛选后**） */
  const filteredUsers = computed<AdminUser[]>(() => {
    const status = userStatusFilter.value
    if (status === 'all') return users.value
    return users.value.filter((item) => userStatusOf(item) === status)
  })

  /**
   * 状态筛选是否「可能不完整」。
   *
   * ★ 这是本 store 最重要的一条诚实提示（见文件头说明 3）：
   *   前端筛选只能覆盖**已加载的数据**。当后端总数超过单页上限（200）时，
   *   未加载的用户里可能还有符合条件的人，而此时 `filteredUsers` 看起来
   *   「就是全部」—— 那种假象会让管理员以为「只有 3 个被封禁的账号」。
   *   因此这里主动给出信号，由界面显示警示。
   */
  const statusFilterIncomplete = computed(
    () => userStatusFilter.value !== 'all' && userTotal.value > MAX_LIMIT,
  )

  /** 待审批数量（= pending 的总数） */
  const pendingApplicationCount = computed(() => pendingCount.value)

  /** 当前页的待审批申请（列表里只对 pending 显示操作按钮） */
  const pendingApplications = computed(() =>
    applications.value.filter((item) => item.status === 'pending'),
  )

  // =========================================================================
  // actions：导演申请
  // =========================================================================
  /**
   * 拉取申请列表。
   *
   * @param resetOffset 是否重置到第一页（切换筛选时用）
   */
  async function fetchApplications(resetOffset = true): Promise<void> {
    if (resetOffset) applicationOffset.value = 0
    loading.value = true
    lastError.value = null

    try {
      const data = await listApplications({
        status: applicationStatusFilter.value === 'all' ? undefined : applicationStatusFilter.value,
        limit: DEFAULT_LIMIT,
        offset: applicationOffset.value,
      })
      applications.value = data.applications ?? []
      applicationTotal.value = data.total
      applicationHasMore.value = data.has_more
    } catch (error) {
      lastError.value = describeAdminError(error)
    } finally {
      loading.value = false
    }
  }

  /**
   * 单独拉一次「待审批」总数（用于角标）。
   *
   * ★ 为什么单独查而不是用当前列表的 length：
   *   当筛选切到「已批准」时，`applications` 里没有 pending 的记录，
   *   但角标仍然应该显示有多少待审批 —— 否则管理员切一下筛选就看不到待办了。
   */
  async function fetchPendingCount(): Promise<void> {
    try {
      const data = await listApplications({ status: 'pending', limit: 1, offset: 0 })
      pendingCount.value = data.total
    } catch {
      // 角标失败不打扰用户（列表本身会显示错误）
    }
  }

  /** 批准申请 */
  async function approve(applicationId: number): Promise<boolean> {
    if (submitting.value) return false
    submitting.value = true
    lastError.value = null
    try {
      await approveApplication(applicationId)
      await Promise.all([fetchApplications(false), fetchPendingCount()])
      return true
    } catch (error) {
      lastError.value = describeAdminError(error)
      return false
    } finally {
      submitting.value = false
    }
  }

  /** 拒绝申请（理由必填） */
  async function reject(applicationId: number, reason: string): Promise<boolean> {
    if (submitting.value) return false
    submitting.value = true
    lastError.value = null
    try {
      await rejectApplication(applicationId, reason)
      await Promise.all([fetchApplications(false), fetchPendingCount()])
      return true
    } catch (error) {
      lastError.value = describeAdminError(error)
      return false
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // actions：用户管理
  // =========================================================================
  /**
   * 拉取用户列表。
   *
   * ★ 每页条数的选择逻辑（见文件头说明 3）：
   *   状态筛选打开时用**上限 200**，让前端筛选尽量完整；
   *   否则用默认 50（够用，且请求更轻）。
   */
  async function fetchUsers(resetOffset = true): Promise<void> {
    if (resetOffset) userOffset.value = 0
    loading.value = true
    lastError.value = null

    const limit = userStatusFilter.value === 'all' ? DEFAULT_LIMIT : MAX_LIMIT

    try {
      const data = await listUsers({
        role: userRoleFilter.value === 'all' ? undefined : userRoleFilter.value,
        limit,
        offset: userOffset.value,
      })
      users.value = data.users ?? []
      userTotal.value = data.total
      userHasMore.value = data.has_more
    } catch (error) {
      lastError.value = describeAdminError(error)
    } finally {
      loading.value = false
    }
  }

  /**
   * 封禁 / 解封用户。
   *
   * ⚠️ 参数是**目标状态的显式布尔**（幂等），不是翻转（见文件头说明 2）。
   * ⚠️ 改的是 `banned`（运营封禁），不是 `frozen`（断线冻结，见说明 1）。
   */
  async function setBanned(userId: number, banned: boolean, reason?: string): Promise<boolean> {
    if (submitting.value) return false
    submitting.value = true
    lastError.value = null
    try {
      await setUserBanned(userId, banned, reason)
      await fetchUsers(false)
      return true
    } catch (error) {
      lastError.value = describeAdminError(error)
      return false
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // actions：用户销毁与资金调整（P25）
  // =========================================================================
  /**
   * 删除用户（硬删，不可逆）。
   *
   * :return `{ ok, forceRequired, message }`
   *   · ok=true → 删成功，列表已刷新
   *   · ok=false 且 forceRequired=true → 后端说“他还有持仓”，
   *     界面应弹“连仓一起删吗？”，用户确认后再调一次并传 `force=true`。
   *
   * ★ 为什么把 forceRequired 当返回值而不是抛异常：
   *   它不是错误，是**流程的下一步**（一个需要用户再点一次确认的分支）。
   *   用异常表达控制流会逼调用方写一堆 try/catch，
   *   而且极易把“需要确认”当成“删除失败”去弹红色报错。
   */
  async function removeUser(
    userId: number,
    confirmUsername: string,
    force = false,
  ): Promise<{ ok: boolean; forceRequired: boolean; message: string | null }> {
    if (submitting.value) return { ok: false, forceRequired: false, message: null }
    submitting.value = true
    lastError.value = null
    try {
      const result = await adminApi.deleteUser(userId, { confirmUsername, force })
      await fetchUsers(false)
      return { ok: true, forceRequired: false, message: result.message }
    } catch (error) {
      lastError.value = describeAdminError(error)
      const code = isApiError(error) ? (error as ApiError).code : ''
      return {
        ok: false,
        forceRequired: code === ERROR_CODES.USER_HAS_ACTIVE_POSITIONS,
        message: lastError.value,
      }
    } finally {
      submitting.value = false
    }
  }

  /**
   * 调整用户大厅余额。成功返回结果（含 before/after 与频道钱包余额），失败返回 null。
   *
   * ⚠️ 只改**大厅**钱包；频道钱包的钱会在返回值里列出来（不改它们）。
   */
  async function adjustBalance(
    userId: number,
    payload: {
      mode: BalanceAdjustMode
      amount: number | string
      reason: string
      confirmPassword: string
    },
  ): Promise<AdminAdjustBalanceResult | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null
    try {
      const result = await adminApi.adjustUserBalance(userId, payload)
      await fetchUsers(false)
      return result
    } catch (error) {
      lastError.value = describeAdminError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  /**
   * 批量清理（预览 / 真删）。
   *
   * :return 结果（失败时为 null）。
   * ★ 预览也走这里 —— 两边返回同一个形状，界面就不用写两套分支。
   */
  async function bulkRemove(
    prefix: string,
    options: { preview: boolean; confirmPassword?: string },
  ): Promise<AdminBulkDeleteResult | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null
    try {
      const result = await adminApi.bulkDeleteUsers({
        prefix,
        preview: options.preview,
        confirmPassword: options.confirmPassword,
      })
      // 真删完要刷新列表；预览不改数据，不必刷（刷了反而把用户的筛选重置掉）
      if (!result.preview) await fetchUsers(true)
      return result
    } catch (error) {
      lastError.value = describeAdminError(error)
      return null
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // actions：审计日志
  // =========================================================================
  /** 拉取审计日志 */
  async function fetchLogs(resetOffset = true): Promise<void> {
    if (resetOffset) logOffset.value = 0
    loading.value = true
    lastError.value = null

    try {
      const data = await listAuditLogs({
        action: logActionFilter.value.trim() || undefined,
        userId: logUserIdFilter.value ?? undefined,
        // ★ 传 Date 对象，由 api 层统一 toISOString()（见 api/admin.ts 说明 5）
        start: logStart.value ?? undefined,
        end: logEnd.value ?? undefined,
        limit: DEFAULT_LIMIT,
        offset: logOffset.value,
      })
      logs.value = data.logs ?? []
      logTotal.value = data.total
      logHasMore.value = data.has_more
    } catch (error) {
      lastError.value = describeAdminError(error)
    } finally {
      loading.value = false
    }
  }

  /** 清空日志筛选条件 */
  function clearLogFilters(): void {
    logActionFilter.value = ''
    logUserIdFilter.value = null
    logStart.value = null
    logEnd.value = null
  }

  // =========================================================================
  // actions：频道总览
  // =========================================================================
  async function fetchChannels(): Promise<void> {
    loading.value = true
    lastError.value = null
    try {
      const data = await listAllChannels()
      channels.value = data.channels ?? []
      channelTotal.value = data.total
      channelRunningCount.value = data.running_count
      channelOnlineCount.value = data.online_count
    } catch (error) {
      lastError.value = describeAdminError(error)
    } finally {
      loading.value = false
    }
  }

  // =========================================================================
  // actions：申请成为导演（公开接口）
  // =========================================================================
  /**
   * 提交导演申请（**不需要登录**）。
   *
   * 放在 admin store 而不是 auth store：它是后台业务的一部分，
   * 且申请成功后**不会**让当前用户变成导演（要等审批）。
   */
  async function applyAsDirector(payload: {
    username: string
    password: string
    reason?: string
  }): Promise<boolean> {
    if (submitting.value) return false
    submitting.value = true
    lastError.value = null
    try {
      await adminApi.applyDirector(payload)
      return true
    } catch (error) {
      lastError.value = describeAdminError(error)
      return false
    } finally {
      submitting.value = false
    }
  }

  // =========================================================================
  // 工具
  // =========================================================================
  /** 翻页（申请） */
  function applicationNextPage(): void {
    if (!applicationHasMore.value) return
    applicationOffset.value += DEFAULT_LIMIT
    void fetchApplications(false)
  }

  function applicationPrevPage(): void {
    if (applicationOffset.value <= 0) return
    applicationOffset.value = Math.max(0, applicationOffset.value - DEFAULT_LIMIT)
    void fetchApplications(false)
  }

  /** 翻页（用户） */
  function userNextPage(): void {
    if (!userHasMore.value) return
    // ⚠️ 步长必须与请求时用的 limit 一致，否则会漏行或重复
    userOffset.value += userStatusFilter.value === 'all' ? DEFAULT_LIMIT : MAX_LIMIT
    void fetchUsers(false)
  }

  function userPrevPage(): void {
    if (userOffset.value <= 0) return
    const step = userStatusFilter.value === 'all' ? DEFAULT_LIMIT : MAX_LIMIT
    userOffset.value = Math.max(0, userOffset.value - step)
    void fetchUsers(false)
  }

  /** 翻页（日志） */
  function logNextPage(): void {
    if (!logHasMore.value) return
    logOffset.value += DEFAULT_LIMIT
    void fetchLogs(false)
  }

  function logPrevPage(): void {
    if (logOffset.value <= 0) return
    logOffset.value = Math.max(0, logOffset.value - DEFAULT_LIMIT)
    void fetchLogs(false)
  }

  /** 清空全部（登出时调用） */
  function reset(): void {
    applications.value = []
    applicationTotal.value = 0
    applicationStatusFilter.value = 'pending'
    applicationOffset.value = 0
    applicationHasMore.value = false
    pendingCount.value = 0

    users.value = []
    userTotal.value = 0
    userRoleFilter.value = 'all'
    userStatusFilter.value = 'all'
    userOffset.value = 0
    userHasMore.value = false

    logs.value = []
    logTotal.value = 0
    clearLogFilters()
    logOffset.value = 0
    logHasMore.value = false

    channels.value = []
    channelTotal.value = 0
    channelRunningCount.value = 0
    channelOnlineCount.value = 0

    lastError.value = null
  }

  return {
    // state
    applications,
    applicationTotal,
    applicationStatusFilter,
    applicationOffset,
    applicationHasMore,
    pendingCount,
    users,
    userTotal,
    userRoleFilter,
    userStatusFilter,
    userOffset,
    userHasMore,
    logs,
    logTotal,
    logActionFilter,
    logUserIdFilter,
    logStart,
    logEnd,
    logOffset,
    logHasMore,
    channels,
    channelTotal,
    channelRunningCount,
    channelOnlineCount,
    loading,
    submitting,
    lastError,
    // getters
    filteredUsers,
    statusFilterIncomplete,
    pendingApplicationCount,
    pendingApplications,
    // 常量（供界面显示）
    DEFAULT_LIMIT,
    MAX_LIMIT,
    // actions
    fetchApplications,
    fetchPendingCount,
    approve,
    reject,
    fetchUsers,
    setBanned,
    removeUser,
    adjustBalance,
    bulkRemove,
    fetchLogs,
    clearLogFilters,
    fetchChannels,
    applyAsDirector,
    applicationNextPage,
    applicationPrevPage,
    userNextPage,
    userPrevPage,
    logNextPage,
    logPrevPage,
    reset,
  }
})

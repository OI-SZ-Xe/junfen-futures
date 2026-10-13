/**
 * 文件路径: frontend/src/api/admin.ts
 * 用途: 超级导演后台接口封装 —— 导演申请审批 / 用户管理 / 审计日志 / 频道总览 / 用户销毁。
 *
 * 对应后端：backend/app/api/admin.py（11 个接口）
 *   POST /api/admin/director/apply            → DirectorApplication    **公开接口**
 *   GET  /api/admin/director/applications     → DirectorApplicationList（?status=）
 *   POST /api/admin/director/approve          → DirectorReviewResult
 *   POST /api/admin/director/reject           → DirectorReviewResult
 *   GET  /api/admin/users                     → AdminUserList（?role=）
 *   POST /api/admin/users/{id}/freeze         → AdminFreezeResult
 *   GET  /api/admin/logs                      → AuditLogList（?action=&user_id=&start=&end=）
 *   GET  /api/admin/channels                  → AdminChannelList
 *   POST /api/admin/events/trigger            → AdminEventTriggerResult
 *   DELETE /api/admin/users/{id}              → AdminDeleteUserResult      **P25**
 *   POST /api/admin/users/{id}/balance        → AdminAdjustBalanceResult   **P25**
 *   POST /api/admin/users/bulk-delete         → AdminBulkDeleteResult      **P25**
 *
 * ★★ 六个必须知道的契约点
 *
 *   1) ⚠️⚠️ **`/users/{id}/freeze` 改的是 `banned`，不是 `frozen`**（最容易踩）
 *      路径叫 freeze、body 参数叫 `frozen`，但后端写的是 `users.banned`。
 *      而 `users.frozen` 是**断线自动冻结**（WS 巡检维护，重连即解）。
 *      两者互不干扰是刻意设计的（docs/08 A49）：
 *        frozen ← 断线超 30 秒，WS 自动置位；玩家重连自动清除
 *        banned ← 运营封禁，必须人工解封
 *      前端**必须把这个区别讲清楚**，否则管理员会以为「解冻」能解决封禁。
 *
 *   2) **`frozen` 是显式布尔，不是「翻转」**（后端刻意设计）
 *      `{frozen: true}` 封禁、`{frozen: false}` 解封，**幂等**。
 *      为什么不用 toggle：翻转语义在**超时重试**下会出错 ——
 *      网络超时后前端重发一次，账号就被解封了，而调用方以为自己只是封了一次。
 *      因此前端也**不能**写成「点一次翻转一次」，必须显式传目标状态。
 *
 *   3) **`apply` 是公开接口**（不需要令牌）
 *      P24 规则：任何人可申请成为导演。申请人此时**还没有账号**
 *      （账号要等审批通过才创建），所以自然不能要求带令牌。
 *
 *   4) **用户列表只有 `role` 筛选，没有状态筛选**
 *      后端 `list_users` 只接受 `role`。而「正常 / 冻结 / 封禁」的筛选
 *      需要在**前端**做（见 stores/admin.ts 的说明与局限）。
 *
 *   5) **审计日志的时间筛选是闭区间**（`>=` / `<=`）
 *      后端刻意用闭区间：前端习惯传「当天 23:59:59」，
 *      若用开区间会让最后一秒的记录查不到（经典的「差一条」bug）。
 *      ⚠️ 且后端会把传入时间**转成 naive UTC**（`_to_naive_utc`），
 *        因此前端应传**带时区的 ISO 字符串**（如 `toISOString()`），
 *        而不是自己拼一个本地时间的字符串 —— 否则会差 8 小时。
 *
 *   6) **判断某个用户是否「被封禁」要用 `banned`，不是 `frozen`**
 *      列表里两个字段都有，专门为了区分这两种状态（见第 1 点）。
 */

import { request, isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type { ChannelMode, ChannelStatus, UserRole } from '@/types/model'
// ===========================================================================
// 响应类型（与后端 schemas/admin.py 一一对应）
// ===========================================================================
/** 导演审批状态 */
export type DirectorApplicationStatus = 'pending' | 'approved' | 'rejected'

/** 一条导演申请（后端**不含 password_hash**，见 schemas/admin.py 文件头） */
export interface DirectorApplication {
  id: number
  username: string
  reason?: string | null
  status: DirectorApplicationStatus
  reviewed_by?: number | null
  reviewed_at?: string | null
  reject_reason?: string | null
  /** 批准后创建的导演账号 ID */
  created_user_id?: number | null
  applied_ip?: string | null
  created_at: string
}

/** 申请列表（分页） */
export interface DirectorApplicationList {
  applications: DirectorApplication[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

/** 审批结果（批准 / 拒绝共用） */
export interface DirectorReviewResult {
  application: DirectorApplication
  message: string
  /** 批准时才有值：新建的导演账号 ID */
  created_user_id?: number | null
}

/**
 * 用户信息（超级导演视角）。
 *
 * ⚠️ 同时暴露 `frozen` 与 `banned`，两者含义完全不同（见文件头说明 1）。
 */
export interface AdminUser {
  id: number
  /** 匿名玩家为 null */
  username?: string | null
  role: UserRole
  email?: string | null
  balance: number
  /** 断线冻结（WS 自动维护，重连即解） */
  frozen: boolean
  /** 运营封禁（手动设置，需手动解封） */
  banned: boolean
  last_login?: string | null
  last_ip?: string | null
  reset_count: number
  created_at: string
}

/** 用户列表（分页） */
export interface AdminUserList {
  users: AdminUser[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

/** 封禁 / 解封结果 */
export interface AdminFreezeResult {
  user: AdminUser
  message: string
}

/** 一条审计日志 */
export interface AuditLog {
  id: number
  /** 系统动作为 null */
  user_id?: number | null
  action?: string | null
  detail?: Record<string, unknown> | null
  ip?: string | null
  created_at: string
}

/** 审计日志列表（分页） */
export interface AuditLogList {
  logs: AuditLog[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

/** 频道总览里的一项 */
export interface AdminChannel {
  id: number
  name: string
  mode: ChannelMode
  status: ChannelStatus
  invite_code: string
  director_id?: number | null
  director_username?: string | null
  initial_fund: number
  player_count: number
  online_count: number
  created_at: string
  ended_at?: string | null
}

/** 频道总览（**不分页**，见后端说明：校园场景数量很小） */
export interface AdminChannelList {
  channels: AdminChannel[]
  total: number
  /** 进行中的频道数 */
  running_count: number
  /** 全站在线用户数 */
  online_count: number
}

// ===========================================================================
// 导演申请
// ===========================================================================
/**
 * 提交导演申请（**公开接口，不需要登录**）。
 *
 * ⚠️ 这是 `api/` 目录下唯一的公开 POST —— 它不带令牌，也不该带。
 */
export function applyDirector(payload: {
  username: string
  password: string
  reason?: string
}): Promise<DirectorApplication> {
  return request.post<DirectorApplication>('/admin/director/apply', payload)
}

/**
 * 导演申请列表（超管）。
 *
 * @param status 按状态筛选；不传 = 全部
 */
export function listApplications(options?: {
  status?: DirectorApplicationStatus
  limit?: number
  offset?: number
}): Promise<DirectorApplicationList> {
  const params: Record<string, unknown> = {}
  if (options?.status) params.status = options.status
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<DirectorApplicationList>('/admin/director/applications', params, {
    _silent: true,
  })
}

/** 批准导演申请（超管） */
export function approveApplication(applicationId: number): Promise<DirectorReviewResult> {
  return request.post<DirectorReviewResult>('/admin/director/approve', {
    application_id: applicationId,
  })
}

/**
 * 拒绝导演申请（超管）。
 *
 * ⚠️ `reason` **必填**（后端 min_length=1）。
 * 审批留痕的意义就在「为什么没通过」；留空的话这条记录等于什么都没说。
 */
export function rejectApplication(
  applicationId: number,
  reason: string,
): Promise<DirectorReviewResult> {
  return request.post<DirectorReviewResult>('/admin/director/reject', {
    application_id: applicationId,
    reason,
  })
}

// ===========================================================================
// 用户管理
// ===========================================================================
/**
 * 用户列表（超管）。
 *
 * ⚠️ 后端**只支持 `role` 筛选**，没有状态（正常/冻结/封禁）筛选 ——
 *    状态筛选在前端做，且**有局限**（只覆盖已加载的那一页）。
 *    详见 stores/admin.ts 的说明。
 */
export function listUsers(options?: {
  role?: UserRole
  limit?: number
  offset?: number
}): Promise<AdminUserList> {
  const params: Record<string, unknown> = {}
  if (options?.role) params.role = options.role
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<AdminUserList>('/admin/users', params, { _silent: true })
}

/**
 * 封禁 / 解封用户（超管）。
 *
 * ⚠️⚠️ 两个容易搞错的点（见文件头说明 1、2）：
 *   · 它改的是 `banned`（运营封禁），**不是** `frozen`（断线冻结）
 *   · 参数是**目标状态的显式布尔**，不是「翻转」
 *
 * @param banned true = 封禁，false = 解封（幂等）
 */
export function setUserBanned(
  userId: number,
  banned: boolean,
  reason?: string,
): Promise<AdminFreezeResult> {
  const payload: Record<string, unknown> = { frozen: banned }
  if (reason) payload.reason = reason
  return request.post<AdminFreezeResult>(`/admin/users/${userId}/freeze`, payload)
}

// ===========================================================================
// 审计日志
// ===========================================================================
/**
 * 审计日志查询（超管）。
 *
 * ⚠️ 时间参数必须传**带时区的 ISO 字符串**（`date.toISOString()`）。
 *    后端会 `_to_naive_utc` 转换；若传本地时间字符串（无时区）会差 8 小时。
 *    区间是**闭区间**（含首尾），因此「当天 23:59:59」能查到最后一秒。
 */
export function listAuditLogs(options?: {
  action?: string
  userId?: number
  /** 起始时间（含）；传 Date 或 ISO 字符串 */
  start?: Date | string
  /** 结束时间（含） */
  end?: Date | string
  limit?: number
  offset?: number
}): Promise<AuditLogList> {
  const params: Record<string, unknown> = {}
  if (options?.action) params.action = options.action
  if (options?.userId !== undefined) params.user_id = options.userId
  // ★ 统一用 toISOString()：带 Z 后缀，后端能正确转成 naive UTC
  if (options?.start) {
    params.start = options.start instanceof Date ? options.start.toISOString() : options.start
  }
  if (options?.end) {
    params.end = options.end instanceof Date ? options.end.toISOString() : options.end
  }
  if (options?.limit !== undefined) params.limit = options.limit
  if (options?.offset !== undefined) params.offset = options.offset

  return request.get<AuditLogList>('/admin/logs', params, { _silent: true })
}

// ===========================================================================
// 频道总览
// ===========================================================================
/** 频道总览（超管；后端不分页） */
export function listAllChannels(): Promise<AdminChannelList> {
  return request.get<AdminChannelList>('/admin/channels', undefined, { _silent: true })
}

// ===========================================================================
// 用户销毁与资金调整（P25）
// ===========================================================================
/**
 * 被删用户的快照（删完就查不到了，后端把它回给我们）。
 */
export interface AdminDeletedUser {
  id: number
  username?: string | null
  role: UserRole
  balance: number
}

/**
 * 删除用户的返回。
 *
 * ★ `purged` 的 key 有两种形态，**不是笔误**：
 *   · `"positions": 3`        → 真的删掉了 3 行
 *   · `"channels(director_id->NULL)": 1` → **没有删行**，只是把外键置空了
 *     混在一起会让人以为“把频道也删了 1 个”。
 */
export interface AdminDeleteUserResult {
  ok: boolean
  deleted: AdminDeletedUser
  purged: Record<string, number>
  open_positions: number
  orphaned_channels: number
  message: string
}

/** 余额调整模式（与后端 Literal 对齐） */
export type BalanceAdjustMode = 'set' | 'add' | 'subtract'

/** 余额调整的返回 */
export interface AdminAdjustBalanceResult {
  ok: boolean
  user: AdminUser
  mode: BalanceAdjustMode
  amount: number
  balance_before: number
  balance_after: number
  /**
   * 该玩家在**各频道钱包**里的余额（本接口不改它们）。
   * key 是频道 ID 的字符串形式。
   *
   * ★ 为什么必须展示给操作者：只改大厅余额时，
   *   若玩家在频道里还有钱，界面会显示“我明明改成 0 了，他在频道里还有 5 万”——
   *   数字都对，但看上去像 bug。
   */
  channel_balances: Record<string, number>
  /** 是否推了 player_update（玩家不在线时为 false，属正常） */
  notified: boolean
  message: string
}

/** 批量清理的返回（预览与真删共用同一个形状） */
export interface AdminBulkDeleteResult {
  preview: boolean
  username_prefix: string
  matched: number
  /** 只列前 10 个 —— 界面不要指望拿到全量名单 */
  usernames: string[]
  /** 匹配到的**受保护账号**（超管）；非空时真删会被整批拒绝 */
  blocked: string[]
  /**
   * 单次批量删除的**上限**（来自服务端配置 `BULK_DELETE_MAX`，默认 200）。
   *
   * ★ 为什么由后端下发、而不是前端写死 200：
   *   上限是**服务端可配置**的（改 `.env` 就变）。前端写死的话，
   *   两边一旦不一致就会出现“界面以为能删、后端报 400”或者反过来 ——
   *   同一事实两套口径（`docs/09` S8）。
   */
  limit: number
  /** 匹配数是否超过上限。⚠️ 预览为 true 时仍然**只是预览**（不会删任何东西） */
  exceeds_limit: boolean
  deleted: number
  purged: Record<string, number>
  orphaned_channels: number
  message: string
}

/**
 * 删除单个用户（**危险，不可逆**）。
 *
 * ⚠️⚠️ 三个必须在界面上说清的点：
 *   1. `confirmUsername` 必须与目标用户名**逐字一致**（大小写敏感）；
 *   2. 目标有未平仓持仓时，后端返回 409 `USER_HAS_ACTIVE_POSITIONS`，
 *      需要用户二次确认后带 `force=true` 重试；
 *   3. 这是**硬删** —— 持仓/订单/成交/结算单/贷款/频道钱包会一起消失，
 *      而频道、导演日志、审批历史、审计日志会保留。
 *
 * ★ 为什么 confirm_username 走**请求体**（DELETE 带 body 不常见）：
 *   需求指定如此，且用户名逐字比对是这次操作的**最后一道防错**
 *   （路径里只有 id，很容易删错行）。
 *   ⚠️ 代价：少数反代/CDN 会丢掉 DELETE 的 body。本项目前端直连后端，
 *      可接受；若将来上 CDN，要么改成 POST，要么把确认放到 header。
 */
export function deleteUser(
  userId: number,
  options: { confirmUsername: string; force?: boolean },
): Promise<AdminDeleteUserResult> {
  const params: Record<string, unknown> = {}
  if (options.force) params.force = true
  // ★ `_silent: true`：错误由**弹窗内联展示**（见 DeleteUserDialog 的 hint）。
  //   不加的话会同时弹一个全局 toast，而其中 409（有持仓）不是错误、是“需要再确认一步”，
  //   弹红色 toast 会让人以为删失败了。
  return request.delete<AdminDeleteUserResult>(`/admin/users/${userId}`, params, {
    data: { confirm_username: options.confirmUsername },
    _silent: true,
  })
}

/**
 * 调整用户的**大厅（全局）钱包**余额。
 *
 * ⚠️ 不碰频道钱包（见 AdminAdjustBalanceResult.channel_balances 的说明）。
 * ⚠️ `reason` 必填、`confirmPassword` 是二次验证（密码错 → 403 INVALID_PASSWORD）。
 */
export function adjustUserBalance(
  userId: number,
  payload: {
    mode: BalanceAdjustMode
    /** 非负；`set` 允许 0，`add`/`subtract` 必须 > 0 */
    amount: number | string
    reason: string
    confirmPassword: string
  },
): Promise<AdminAdjustBalanceResult> {
  return request.post<AdminAdjustBalanceResult>(`/admin/users/${userId}/balance`, {
    mode: payload.mode,
    // ★ 传字符串（后端是 Decimal）：避免 JS 浮点在传输层引入 0.1+0.2 这类误差。
    //   后端 pydantic 会精确解析 "10000" → Decimal("10000")。
    amount: String(payload.amount),
    reason: payload.reason,
    confirm_password: payload.confirmPassword,
  }, { _silent: true })  // 错误在弹窗里内联展示（含密码错 → 聚焦密码框）
}

/**
 * 批量清理用户（按用户名前缀）。
 *
 * ★ 先 `preview` 再删是**既定用法**（不是可选项）：
 *   预览会告诉你将命中多少人、其中有没有受保护账号，
 *   真删还需要密码。两步分开能防住绝大多数误操作。
 *
 * ⚠️ `preview=true` 时**不需要密码**（只读操作，见后端 schemas/admin.py 的说明）。
 * ⚠️ 单次上限：命中超过 `limit`（默认 200）时真删返回 **400 `BULK_DELETE_LIMIT_EXCEEDED`**。
 *    预览不受限，但会回 `exceeds_limit` —— 界面应当据此在按删除**之前**就提醒。
 */
export function bulkDeleteUsers(payload: {
  prefix: string
  preview: boolean
  /** `preview=false` 时必填 */
  confirmPassword?: string
}): Promise<AdminBulkDeleteResult> {
  const body: Record<string, unknown> = {
    username_prefix: payload.prefix,
    preview: payload.preview,
  }
  if (payload.confirmPassword) body.confirm_password = payload.confirmPassword
  // ★ 同 deleteUser：403（命中超管）不是“系统错误”，弹窗里已经有一块专门的警告，
  //   再弹全局 toast 只会重复。
  return request.post<AdminBulkDeleteResult>('/admin/users/bulk-delete', body, { _silent: true })
}

// ===========================================================================
// 文案辅助
// ===========================================================================
/** 审批状态 → 中文 */
export const APPLICATION_STATUS_LABELS: Record<DirectorApplicationStatus, string> = {
  pending: '待审批',
  approved: '已批准',
  rejected: '已拒绝',
}

/**
 * 用户状态的**三态**判定（正常 / 冻结 / 封禁）。
 *
 * ★ 为什么做成函数而不是在模板里写三元：
 *   这两个字段是**独立的**（可以同时为真），而界面上要显示成一个状态。
 *   优先级必须有明确理由：
 *     banned 优先 —— 因为「被封禁」是运营决定，比「断线了」严重得多，
 *     且 banned 不会自动解除。若反过来的话，一个被封禁且刚断线的账号
 *     会显示成「冻结」，管理员会以为等玩家重连就好了。
 */
export type UserStatus = 'banned' | 'frozen' | 'normal'

export function userStatusOf(user: Pick<AdminUser, 'banned' | 'frozen'>): UserStatus {
  if (user.banned) return 'banned'
  if (user.frozen) return 'frozen'
  return 'normal'
}

/** 用户状态 → 中文 */
export const USER_STATUS_LABELS: Record<UserStatus, string> = {
  banned: '已封禁',
  frozen: '断线冻结',
  normal: '正常',
}

// ===========================================================================
// 错误文案
// ===========================================================================
/**
 * 把后台类错误翻成人话。
 *
 * ★ 两个特别值得单独说的：
 *   · `SELF_OPERATION_FORBIDDEN` —— 试图封禁自己。
 *     超级导演是**全系统唯一**，封了自己就再没人能解封（后台永久锁死、只能改库）。
 *     这个提示必须说清后果，否则管理员可能以为是权限 bug 而反复尝试。
 *   · 审批类冲突（申请已被处理 / 用户名已存在）—— 多半是「另一个管理员刚处理过」，
 *     提示要引导刷新，而不是笼统的「操作失败」。
 */
export function describeAdminError(error: unknown): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  const detail = (apiError.detail ?? {}) as Record<string, unknown>

  switch (apiError.code) {
    case ERROR_CODES.SELF_OPERATION_FORBIDDEN:
      // 这条后果极重，必须讲清楚
      return (
        apiError.message ||
        '不能封禁自己的账号 —— 超级导演全系统唯一，封了自己将无法解封'
      )

    case ERROR_CODES.SUPER_DIRECTOR_PROTECTED:
      // ★ 批量场景下这条意味着“整批被拒、一个都没删”，必须说清
      return (
        apiError.message ||
        '超级导演账号受保护，不可删除（批量清理若命中超管会整批拒绝，不会删掉其余账号）'
      )

    case ERROR_CODES.USER_HAS_ACTIVE_POSITIONS: {
      // ★ 这条不是“失败”，而是“需要再确认一次” —— 文案要给出下一步动作
      const count =
        typeof detail.open_positions === 'number' ? detail.open_positions : null
      return count !== null
        ? `该用户还有 ${count} 个未平仓持仓。删除会连同持仓一起清掉，需要再确认一次（force）。`
        : '该用户还有未平仓持仓，删除会连同持仓一起清掉，需要再确认一次（force）。'
    }

    case ERROR_CODES.USER_CONFIRMATION_MISMATCH: {
      const expected = typeof detail.expected === 'string' ? detail.expected : null
      return expected
        ? `确认的用户名与目标不一致 —— 请输入完全一致的「${expected}」（区分大小写）`
        : '确认的用户名与目标不一致，请逐字输入要删除的用户名（区分大小写）'
    }

    case ERROR_CODES.BULK_DELETE_LIMIT_EXCEEDED: {
      // ★ 这条不是“系统坏了”，而是“请把范围改小” —— 提示必须给出下一步动作
      const matched = typeof detail.matched === 'number' ? detail.matched : null
      const limit = typeof detail.limit === 'number' ? detail.limit : null
      if (matched !== null && limit !== null) {
        return `匹配到 ${matched} 个用户，超过单次上限 ${limit} 个 —— 请缩小前缀范围（或分批执行）`
      }
      return apiError.message || '单次批量删除数量超过上限，请缩小前缀范围'
    }

    case ERROR_CODES.INVALID_PASSWORD:
      // ⚠️ 二次验证失败。**不能**让人以为令牌过期（前端不会走刷新流程）
      return apiError.message || '密码验证失败，操作已取消'

    case ERROR_CODES.FORBIDDEN:
      return apiError.message || '该操作需要超级导演权限'

    case ERROR_CODES.CONFLICT:
      return apiError.message || '操作冲突，可能已被其他管理员处理，请刷新后重试'

    case ERROR_CODES.USERNAME_TAKEN:
      return '该用户名已被占用'

    case ERROR_CODES.USER_NOT_FOUND:
      return '用户不存在'

    case ERROR_CODES.DIRECTOR_APPLICATION_NOT_FOUND: {
      const id = typeof detail.application_id === 'number' ? detail.application_id : null
      return id !== null ? `申请 #${id} 不存在` : '导演申请不存在'
    }

    case ERROR_CODES.VALIDATION_ERROR:
      return apiError.message || '提交的内容不合法'

    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'

    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

// ===========================================================================
// 导出集合
// ===========================================================================
export const adminApi = {
  applyDirector,
  listApplications,
  approveApplication,
  rejectApplication,
  listUsers,
  setUserBanned,
  listAuditLogs,
  listAllChannels,
  deleteUser,
  adjustUserBalance,
  bulkDeleteUsers,
  userStatusOf,
  describeAdminError,
}

export default adminApi

/**
 * 文件路径: frontend/src/api/auth.ts
 * 用途: 认证接口封装（注册 / 登录 / 刷新 / 登出 / 当前用户）。
 *
 * 为什么要单独一层 api/ 而不是页面里直接 request.post
 * ------------------------------------------------------------------
 *   1) **路径字符串只写一次**：后端改路由时（比如 /auth/me → /auth/profile），
 *      只改这里，不用全局搜索替换（漏一处就是线上 404）。
 *   2) **错误提示策略集中**：登录/注册的失败必须显示在表单上而不是弹 toast，
 *      因此这两个接口统一带 `_silent: true`。散在页面里写，迟早有人漏掉，
 *      于是「用户名或密码错误」会同时出现在表单和右上角弹窗里，很吵。
 *   3) 页面只关心「调函数、拿结果、处理异常」，不关心 HTTP 细节。
 *
 * 对应后端（backend/app/api/auth.py）
 * ------------------------------------------------------------------
 *   POST /api/auth/register  → LoginResponse（**注册即发令牌**，可直接进游戏）
 *   POST /api/auth/login     → LoginResponse
 *   POST /api/auth/refresh   → TokenPair
 *   POST /api/auth/logout    → MessageResponse
 *   GET  /api/auth/me        → UserProfile
 *
 * ★ 令牌的读写不在这里做
 *   本文件只负责「发请求」。令牌落盘（saveTokens / clearAuth）统一由
 *   stores/user.ts 调用 utils/storage 完成 —— 让「谁改令牌」只有一个地方，
 *   否则很容易出现某条路径忘了清 refresh 而留下「登出后又自动登回去」的 bug。
 *   （例外：request.ts 的 401 拦截器在刷新令牌后也会直接写盘，
 *     那是为了「刷新」这一个动作的原子性，见该文件说明。）
 */

import { request } from '@/utils/request'
import { isApiError, ERROR_CODES, type ApiError } from '@/utils/request'
import type {
  ChangePasswordResponse,
  LoginRequest,
  LoginResponse,
  MessageResponse,
  RefreshRequest,
  RegisterRequest,
  TokenPair,
} from '@/types/api'
import type { UserProfile } from '@/types/model'

// ===========================================================================
// 接口
// ===========================================================================
/**
 * 注册。
 *
 * `_silent: true`：注册失败的原因很多（用户名占用、密码太短、格式非法），
 * 必须逐项标在对应的输入框上，而不是飘一个全局 toast。
 */
export function register(payload: RegisterRequest): Promise<LoginResponse> {
  return request.post<LoginResponse>('/auth/register', payload, { _silent: true })
}

/** 登录。同样 `_silent`：错误信息要显示在表单上。 */
export function login(payload: LoginRequest): Promise<LoginResponse> {
  return request.post<LoginResponse>('/auth/login', payload, { _silent: true })
}

/**
 * 刷新令牌。
 *
 * ⚠️ 一般**不需要**手动调用：request.ts 的 401 拦截器会自动刷新并重放请求。
 *    这里导出它只是为「需要在非请求上下文里提前续期」的场景留口子；
 *    手动调用时务必把返回的新令牌写盘（后端会轮换 refresh，旧的立即失效）。
 */
export function refresh(refreshToken: string): Promise<TokenPair> {
  const payload: RefreshRequest = { refresh_token: refreshToken }
  return request.post<TokenPair>('/auth/refresh', payload, { _silent: true })
}

/**
 * 登出。
 *
 * 传入 refresh_token 可让后端把它一并加入黑名单（否则只登出当前 access）。
 * `_silent`：登出失败不需要打扰玩家 —— 本地会话已经被清掉了，
 * 玩家在意的「我已经退出了」这件事是成立的。
 */
export function logout(refreshToken?: string | null): Promise<MessageResponse> {
  return request.post<MessageResponse>(
    '/auth/logout',
    { refresh_token: refreshToken ?? null },
    { _silent: true },
  )
}

/** 拉取当前登录用户信息（用于刷新页面后校准本地缓存）。 */
export function fetchMe(): Promise<UserProfile> {
  return request.get<UserProfile>('/auth/me', undefined, { _silent: true })
}

/**
 * 修改密码。
 *
 * ★★ 为什么必须用返回值里的新令牌（而不是只当它是个「成功通知」）
 *   改密码会让「签于此刻之前的令牌」全部失效（见后端 services/auth.py）：
 *     · 当前设备：拿旧令牌 → 下一个请求就 401，用户以为「改密码把账号弄坏了」
 *     · 其它设备：下次请求 401，这是我们要的效果
 *   因此后端在成功时**顺便签发了一对新令牌**，调用方必须把它们存下来。
 *   本函数只负责发请求 + 返回结果，**存盘交给 stores/user.ts**
 *   （与 login/register 同一约定：谁改令牌只能有一个地方，见文件头说明）。
 *
 * ⚠️ `_silent: true`：旧密码错误要标在「旧密码」输入框上，
 *    而不是飘一个全局 toast。后端此时返回 403 + `INVALID_PASSWORD`
 *    （不是 401 —— 调用方是已登录状态，用 401 会让人误以为令牌过期）。
 */
export function changePassword(payload: {
  old_password: string
  new_password: string
}): Promise<ChangePasswordResponse> {
  return request.post<ChangePasswordResponse>('/auth/change-password', payload, {
    _silent: true,
  })
}

// ===========================================================================
// 错误提示（把后端 code 翻成玩家能看懂的一句话）
// ===========================================================================
/**
 * 认证类错误的友好文案。
 *
 * ★ 为什么按 code 而不是直接用后端 message
 *   后端 core/exceptions.py 明确约定：「前端按 code 做分支处理，
 *   不要依赖 message 文案（文案可能改动）」。
 *   这里的映射只覆盖**认证相关的 code**，其余回落到后端 message
 *   （后端 message 本来就是给玩家看的中文，没必要再维护一份）。
 *
 * ★ 为什么不区分「用户名不存在」与「密码错误」
 *   后端两个都返回 AUTH_FAILED（不暴露用户名是否存在），
 *   前端也保持同样的模糊，避免成为用户枚举的帮凶。
 */
export function describeAuthError(error: unknown): string {
  if (!isApiError(error)) {
    return '操作失败，请稍后重试'
  }

  const apiError = error as ApiError
  switch (apiError.code) {
    case ERROR_CODES.AUTH_FAILED:
      return '用户名或密码错误'
    case ERROR_CODES.USERNAME_TAKEN:
      return '该用户名已被占用，请换一个'
    case ERROR_CODES.VALIDATION_ERROR:
      // 具体是哪个字段不合法由表单自己标注（见各页面的 applyServerErrors）
      return '填写内容不合法，请检查后重试'
    case ERROR_CODES.RATE_LIMITED:
      // 后端有「按用户名锁定：15 分钟内 5 次失败」的策略（P13 相关）
      return '尝试过于频繁，请稍后再试'
    case ERROR_CODES.USER_BANNED:
      return '账号已被封禁，无法登录'
    case ERROR_CODES.INVALID_PASSWORD:
      // 修改密码时旧密码错误（403）——与登录失败区分开：
      // 这里调用方是登录状态，**不能**引导他去登录页。
      return '旧密码不正确'
    case ERROR_CODES.DATABASE_UNAVAILABLE:
      return '服务暂不可用，请稍后重试'
    default:
      return apiError.message || '操作失败，请稍后重试'
  }
}

/**
 * 从 422 校验错误里取出「字段名 → 错误信息」。
 *
 * 后端统一错误体的 detail 形状（core/exceptions.validation_exception_handler）：
 *   { "code": "VALIDATION_ERROR",
 *     "detail": { "errors": [ {"field": "username", "message": "...", "type": "..."} ] } }
 * 把 field 映射成表单能用的 prop 名后，页面就能把错误直接标在对应输入框下，
 * 而不是让玩家自己猜哪里写错了。
 */
export function extractFieldErrors(error: unknown): Record<string, string> {
  const result: Record<string, string> = {}
  if (!isApiError(error)) return result

  const detail = (error as ApiError).detail
  if (!detail || typeof detail !== 'object') return result

  const errors = (detail as { errors?: unknown }).errors
  if (!Array.isArray(errors)) return result

  for (const item of errors) {
    if (!item || typeof item !== 'object') continue
    const { field, message } = item as { field?: unknown; message?: unknown }
    if (typeof field !== 'string') continue

    // 后端 pydantic 的 loc 可能是 "password" 或嵌套的 "body.password"，
    // 只取最后一段作为表单字段名。
    const key = field.split('.').pop() ?? field
    // 同一个字段可能有多条错误（如密码既太短又不合法），保留第一条即可
    if (!result[key] && typeof message === 'string') {
      result[key] = message
    }
  }
  return result
}

/** 认证接口集合（便于 `import { authApi } from '@/api'` 这种用法） */
export const authApi = {
  register,
  login,
  refresh,
  logout,
  fetchMe,
  changePassword,
  describeAuthError,
  extractFieldErrors,
}

export default authApi

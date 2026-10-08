/**
 * 文件路径: frontend/src/stores/user.ts
 * 用途: 用户与会话 store —— 登录态、当前用户、令牌生命周期、WS 令牌同步。
 *
 * 对应后端
 * ------------------------------------------------------------------
 *   POST /api/auth/register  → LoginResponse（注册也直接发令牌，可直接进游戏）
 *   POST /api/auth/login     → LoginResponse
 *   POST /api/auth/refresh   → TokenPair
 *   POST /api/auth/logout    → MessageResponse
 *   GET  /api/auth/me        → UserProfile
 *
 * ★ 令牌放在哪、为什么
 *   放在 localStorage（utils/storage 的 saveTokens），而不是内存：
 *   刷新页面后要能保持登录。代价是被 XSS 读取的风险 —— 本项目是校园模拟盘、
 *   无真实资产，这个取舍可接受；若将来要更严，应换成 httpOnly Cookie + CSRF。
 *   本 store 只做「读写令牌 + 维护用户信息」，不做加密（不是它的职责）。
 *
 * ★ 为什么 /auth/me 只在必要时调用
 *   登录/注册响应里已经带了完整 UserProfile（后端刻意这么设计，
 *   前端不必多跑一次请求）。因此只有「用本地缓存启动但令牌可能已过期」时
 *   才需要 /auth/me 校准 —— 见 restore()。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { authApi } from '@/api/auth'
import { resetRefreshState } from '@/utils/request'
import {
  STORAGE_KEYS,
  clearAuth,
  getAccessToken,
  getItem,
  getRefreshToken,
  saveTokens,
  setItem,
} from '@/utils/storage'
import type { ChangePasswordResponse, LoginRequest, RegisterRequest } from '@/types/api'
import type { UserProfile } from '@/types/model'

export const useUserStore = defineStore('user', () => {
  // ---- state ----
  /**
   * 当前用户。
   * 初值取本地缓存：刷新页面时先渲染出余额与昵称，避免顶栏空白一下
   * （随后由 restore() 用 /auth/me 校准为真实值）。
   */
  const profile = ref<UserProfile | null>(getItem<UserProfile | null>(STORAGE_KEYS.USER, null))

  /** 是否正在登录/注册（防重复提交） */
  const loading = ref(false)

  /** 是否已完成「启动恢复」（路由守卫要等它，否则刷新页面会被误判为未登录） */
  const restored = ref(false)

  // ---- getters ----
  /** 是否已登录（有用户信息即视为已登录） */
  const isLoggedIn = computed(() => profile.value !== null)

  const balance = computed(() => profile.value?.balance ?? 0)

  const displayName = computed(() => {
    if (!profile.value) return '未登录'
    // 匿名玩家 username 为 null（后端约定），统一显示为「匿名玩家」
    return profile.value.username ?? '匿名玩家'
  })

  const role = computed(() => profile.value?.role ?? 'player')

  /** 是否导演或超级导演（决定是否显示导演控制台入口） */
  const isDirector = computed(() => !!profile.value?.is_director)

  const isSuperDirector = computed(() => !!profile.value?.is_super_director)

  /** 是否可以交易：断线冻结与运营封禁任一为真都不行。
   *  与后端 User.can_trade 保持一致（那里用 not (frozen or banned)）。 */
  const canTrade = computed(() => {
    if (!profile.value) return false
    return !profile.value.frozen && !profile.value.banned
  })

  // ---- actions ----
  /** 写入用户信息（同时落本地缓存，供下次启动先渲染） */
  function setProfile(user: UserProfile | null): void {
    profile.value = user
    if (user) {
      setItem(STORAGE_KEYS.USER, user)
    } else {
      // 传 null 表示登出：必须连缓存一起清，否则重启又「登回去」了
      clearAuth()
    }
  }

  /** 更新单个字段（如 WS 推来新的余额），避免整份替换导致的闪烁 */
  function patchProfile(patch: Partial<UserProfile>): void {
    if (!profile.value) return
    setProfile({ ...profile.value, ...patch })
  }

  /** 登录 */
  async function login(payload: LoginRequest): Promise<UserProfile> {
    loading.value = true
    try {
      // 走 api/auth 封装（那里统一带了 _silent: true —— 登录失败要显示在表单上，
      // 而不是飘一个全局 toast）
      const data = await authApi.login(payload)
      saveTokens(data.access_token, data.refresh_token)
      setProfile(data.user)
      restored.value = true
      return data.user
    } finally {
      loading.value = false
    }
  }

  /** 注册（后端注册后直接发令牌，因此注册完就是登录态） */
  async function register(payload: RegisterRequest): Promise<UserProfile> {
    loading.value = true
    try {
      const data = await authApi.register(payload)
      saveTokens(data.access_token, data.refresh_token)
      setProfile(data.user)
      restored.value = true
      return data.user
    } finally {
      loading.value = false
    }
  }

  /**
   * 登出。
   *
   * 即使后端调用失败也必须清本地会话：
   * 否则网络异常时玩家会「点了登出但还是登录着」，这在共用电脑的教室里是个真问题。
   */
  async function logout(): Promise<void> {
    const refreshToken = getRefreshToken()
    try {
      if (getAccessToken()) {
        await authApi.logout(refreshToken)
      }
    } catch {
      // 忽略：本地清理才是关键
    } finally {
      setProfile(null)
      // 通知 request.ts 清掉可能残留的刷新 Promise（否则下次 401 会复用到旧逻辑）
      resetRefreshState()
    }
  }

  /**
   * 拉取当前用户信息（校准缓存）。
   *
   * 失败时**不抛异常**（返回 null）：启动阶段网络抖动不该把玩家挡在登录页。
   * 调用方按返回值判断即可。
   */
  async function fetchMe(): Promise<UserProfile | null> {
    try {
      const data = await authApi.fetchMe()
      setProfile(data)
      return data
    } catch {
      return null
    }
  }

  /**
   * 启动恢复：决定「这次打开页面是已登录还是未登录」。
   *
   * 策略（顺序很重要）：
   *   1) 没有 access token → 直接判定未登录（不请求，省一次 401）
   *   2) 有 token → 调 /auth/me 校准
   *      · 成功 → 更新用户信息（顺带验证令牌有效）
   *      · 401 → request.ts 的拦截器会自动尝试刷新；刷新也失败时会清空
   *        本地会话并触发 sessionExpired 回调，这里只需把 user 置空
   *   3) 无论结果如何都标记 restored = true（路由守卫据此放行）
   */
  async function restore(): Promise<UserProfile | null> {
    if (!getAccessToken()) {
      profile.value = null
      restored.value = true
      return null
    }

    const user = await fetchMe()
    if (!user) {
      // 校准失败：令牌可能已失效（拦截器负责清理 storage），这里保证内存态一致
      profile.value = null
    }
    restored.value = true
    return user
  }

  /** 名称与角色的便捷刷新（导演被任命/被撤销后调用） */
  async function refreshProfile(): Promise<void> {
    await fetchMe()
  }

  /**
   * 修改密码。
   *
   * ★★ 这里必须把返回的**新令牌对写盘**（不能只当成一个「成功通知」）：
   *   改密码会让改密之前签发的令牌全部失效（后端 services/auth.py）。
   *   若不换用新令牌，当前设备手里的旧令牌在下一个请求就会 401 ——
   *   用户刚改完密码就被踢到登录页，他会以为「改密码把账号弄坏了」。
   *
   *   所以完整的闭环是：
   *     后端：改哈希 → 标记失效时刻 → 给当前设备签发新令牌
   *     前端：saveTokens(新令牌) → 后续请求自动带上新令牌（request.ts 读 storage）
   *
   * ⚠️ 不在这里清 profile：用户名、角色、余额都没变（改的只是密码），
   *    清掉反而会让界面闪一下。
   *
   * @returns 后端返回体（含 `revoked_others`，界面据此提示其它设备是否已失效）
   */
  async function changePassword(payload: {
    old_password: string
    new_password: string
  }): Promise<ChangePasswordResponse> {
    loading.value = true
    try {
      const data = await authApi.changePassword(payload)
      // ★ 关键：换用新令牌（旧令牌此刻已失效）
      saveTokens(data.access_token, data.refresh_token)
      return data
    } finally {
      loading.value = false
    }
  }

  return {
    // state
    profile,
    loading,
    restored,
    // getters
    isLoggedIn,
    balance,
    displayName,
    role,
    isDirector,
    isSuperDirector,
    canTrade,
    // actions
    setProfile,
    patchProfile,
    login,
    register,
    logout,
    fetchMe,
    restore,
    refreshProfile,
    changePassword,
  }
})

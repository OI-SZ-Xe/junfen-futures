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
 *
 * ★★ 余额为什么是一张**表**而不是一个数（频道资金独立改造）
 * ------------------------------------------------------------------
 *   Mode A（交易大厅）与频道是**两套完全并行的钱包**：
 *     大厅 → `users.balance`；频道 → `channel_accounts.balance`
 *   后端已按域分开（services/wallet.py），前端若只有一个 `balance`，
 *   就会出现「进频道下完单回大厅，发现大厅余额被改了」——
 *   而这类错误不会报错，只是数字慢慢变得没道理。
 *
 *   因此本 store 维护 `balances: Record<string, number>`：
 *     · 键 `'global'` → 大厅（Mode A）
 *     · 键 `'5'`      → 频道 5
 *   读写一律经 `getBalance(channelId?)` / `setBalance(amount, channelId?)`。
 *
 *   ⚠️ 键用字符串而不是数字：数字 0 与“频道 ID”同名同型，
 *      将来真出现 id=0 或某处误传 0 会静默算错到同一个格子里。
 *
 *   ★ `balance` getter **保留**（返回大厅余额）：
 *     全仓有十几处在读它（顶栏、侧边栏、下单面板……），
 *     全部改成 getBalance() 只会增加改动面而不增加任何安全性 ——
 *     因为那些地方要的本来就是“大厅余额”。
 *     而**频道页**必须显式调 `getBalance(channelId)`（见 ChannelPlay.vue）。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { authApi } from '@/api/auth'
import { resetRefreshState } from '@/utils/request'
import { BALANCE_SCOPE_GLOBAL } from '@/utils/constants'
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

/**
 * 钱包域：`undefined` / `null` = Mode A（大厅）；数字 = 频道 ID。
 *
 * ★ 允许三种写法（不强制区分 undefined 与 null）是因为调用点天然有三种：
 *   `getBalance()`（不传）、`getBalance(null)`（计算出来是 null）、
 *   `getBalance(5)`。强行区分只会让调用方到处写 `?? undefined`。
 */
export type BalanceScope = number | null | undefined

/**
 * 把钱包域归一成余额表的键。
 *
 * ⚠️ 这里是**全前端唯一**的「域 → 键」映射处。
 *    任何地方再写一遍 `channelId ?? 'global'` 都会在某一处写错而无人发现。
 */
export function balanceScopeKey(channelId?: BalanceScope): string {
  return channelId === undefined || channelId === null ? BALANCE_SCOPE_GLOBAL : String(channelId)
}

export const useUserStore = defineStore('user', () => {
  // ---- state ----
  /**
   * 当前用户。
   * 初值取本地缓存：刷新页面时先渲染出余额与昵称，避免顶栏空白一下
   * （随后由 restore() 用 /auth/me 校准为真实值）。
   */
  const profile = ref<UserProfile | null>(getItem<UserProfile | null>(STORAGE_KEYS.USER, null))

  /**
   * 余额表：`{ global: 100000, '5': 50000 }`。
   *
   * ★ 初值：从缓存的 profile 里把大厅余额填进去（刷新页面时先渲染出数字，
   *   避免顶栏空白一下），频道余额等下拉接口回来后再填。
   *   ⚠️ 频道余额**不做本地缓存**：它是服务端真源，且可能与上次会话已经不同
   *      （别人分红/强平过），缓存它只会显示一个过时的数字。
   */
  const balances = ref<Record<string, number>>({
    [BALANCE_SCOPE_GLOBAL]: getItem<UserProfile | null>(STORAGE_KEYS.USER, null)?.balance ?? 0,
  })

  /** 是否正在登录/注册（防重复提交） */
  const loading = ref(false)

  /** 是否已完成「启动恢复」（路由守卫要等它，否则刷新页面会被误判为未登录） */
  const restored = ref(false)

  // ---- getters ----
  /** 是否已登录（有用户信息即视为已登录） */
  const isLoggedIn = computed(() => profile.value !== null)

  /**
   * 大厅（Mode A）余额。
   *
   * ★ 保留这个名字与语义：全仓十几处（顶栏/侧边栏/下单面板……）要的
   *   本来就是“大厅余额”。**频道页必须用 getBalance(channelId)**。
   */
  const balance = computed(() => getBalance())

  /**
   * 读某个钱包的余额。
   *
   * :param channelId undefined / null = 大厅；数字 = 频道
   * :return 已知则返回数字；**未知返回 0**（见 hasBalance 的说明）
   *
   * ★★ 为什么「未知 = 0」需要一个配套的 hasBalance()：
   *   “还没拉到”与“真的是 0”在界面上都应该显示不同东西：
   *     · 未知 → 显示「—」（正在加载，别让玩家以为钱没了）
   *     · 0    → 显示「0」（他真的没钱了）
   *   若只有 getBalance()，组件无法区分这两者。
   *   ⚠️ 不做“未知时抛异常”：余额读取会在渲染路径上被高频调用，
   *      抛异常会直接把页面打白 —— 而这种错误对玩家毫无帮助。
   */
  function getBalance(channelId?: BalanceScope): number {
    return balances.value[balanceScopeKey(channelId)] ?? 0
  }

  /** 该钱包的余额是否**已知**（已从接口或 WS 拿到过） */
  function hasBalance(channelId?: BalanceScope): boolean {
    return Object.prototype.hasOwnProperty.call(balances.value, balanceScopeKey(channelId))
  }

  /**
   * 设置某个钱包的余额。
   *
   * :return 设置后的值
   *
   * ★★ 为什么返回值是数值而不是 void：
   *   调用方写日志/拼文案时很可能“设完再读一次”——而那次读**可能读到另一个键**
   *   （写 `setBalance(x, 5)` 却读 `getBalance()`）。返回新值让这件事不必靠记忆。
   *
   * ⚠️ 归入**大厅**时额外同步 `profile.balance`：
   *   profile 会被持久化到 localStorage（刷新后先渲染），
   *   两份不同步就会出现“刷新一下余额又变回去了”。
   *   频道余额**不进 profile**（它不该被缓存，见 balances 的说明）。
   */
  function setBalance(amount: number, channelId?: BalanceScope): number {
    const key = balanceScopeKey(channelId)
    balances.value = { ...balances.value, [key]: amount }

    if (key === BALANCE_SCOPE_GLOBAL && profile.value) {
      // 直接改字段并落盘（不走 setProfile —— 那会把整份对象重建一次）
      profile.value = { ...profile.value, balance: amount }
      setItem(STORAGE_KEYS.USER, profile.value)
    }

    return amount
  }

  /** 清掉某个钱包的已知值（登出/离开频道时用，避免下次误显示旧值） */
  function clearBalance(channelId?: BalanceScope): void {
    const key = balanceScopeKey(channelId)
    if (!Object.prototype.hasOwnProperty.call(balances.value, key)) return
    const next = { ...balances.value }
    delete next[key]
    balances.value = next
  }

  /** 清掉**除大厅之外**的全部钱包（登出时用） */
  function clearChannelBalances(): void {
    balances.value = {
      [BALANCE_SCOPE_GLOBAL]: balances.value[BALANCE_SCOPE_GLOBAL] ?? 0,
    }
  }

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
  /**
   * 写入用户信息（同时落本地缓存，供下次启动先渲染）。
   *
   * ★★ 必须**同时**重建余额表里的大厅项：
   *   接口回来的 `user.balance` 永远是最新的真源。若只改 profile 而不改表，
   *   就会出现两份“大厅余额”（表里的旧值 vs profile 里的新值），
   *   而 `balance` getter 读的是表 —— 界面会停在旧值上。
   *
   * ★ 登出（user = null）时把**频道余额一并清掉**：
   *   否则换一个账号登录后，该账号在同一个频道 ID 上会看到上一个玩家的余额
   *   （频道 ID 是全局自增的，两个人完全可能都在频道 5 里）。
   *   这不是“可能发生”，而是“一定会发生”：只要 A 登出、B 登录且都加入了频道 5。
   */
  function setProfile(user: UserProfile | null): void {
    profile.value = user
    if (user) {
      balances.value = { ...balances.value, [BALANCE_SCOPE_GLOBAL]: user.balance }
      setItem(STORAGE_KEYS.USER, user)
    } else {
      // 传 null 表示登出：必须连缓存一起清，否则重启又「登回去」了
      balances.value = { [BALANCE_SCOPE_GLOBAL]: 0 }
      clearAuth()
    }
  }

  /**
   * 更新单个字段（如 WS 推来新的余额），避免整份替换导致的闪烁。
   *
   * ★★ 为什么 `balance` 要**特殊处理**：
   *   `profile.balance` 与 `balances['global']` 是同一个事实的两份表达。
   *   若只把 patch 合并进 profile，余额表不会变 —— 而 `balance` getter 与
   *   频道页都读余额表，于是“WS 推了新余额，界面却不动”。
   *   这里把 balance 改走 `setBalance`（单一入口），其余字段照旧合并。
   *
   * :param patch.balance 大厅余额（频道余额不走这里 —— 它带自己的 channel_id）
   */
  function patchProfile(patch: Partial<UserProfile>): void {
    if (!profile.value) return

    const { balance: patchedBalance, ...rest } = patch
    if (Object.keys(rest).length > 0) {
      profile.value = { ...profile.value, ...rest }
    }
    if (typeof patchedBalance === 'number') {
      // 走 setBalance：它会同时更新表与 profile，并落盘
      setBalance(patchedBalance)
    } else if (Object.keys(rest).length > 0) {
      // 只改了非余额字段时也要落盘（否则刷新后丢）
      setItem(STORAGE_KEYS.USER, profile.value)
    }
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
    balances,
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
    // ★ 钱包（频道资金独立）：按域读写余额
    getBalance,
    setBalance,
    hasBalance,
    clearBalance,
    clearChannelBalances,
    login,
    register,
    logout,
    fetchMe,
    restore,
    refreshProfile,
    changePassword,
  }
})

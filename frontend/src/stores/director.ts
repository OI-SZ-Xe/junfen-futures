/**
 * 文件路径: frontend/src/stores/director.ts
 * 用途: 导演控制台 store —— 频道状态、实时价格、玩家列表、日志，以及**敏感操作密码窗口**。
 *
 * ★★ 本文件最需要读懂的部分：敏感操作的「密码窗口」（10 分钟）
 * ------------------------------------------------------------------
 *   用户确认的方案是「会话内验证一次、10 分钟有效」（选 (b)）：
 *     前端存 `verifiedUntil` 时间戳，会话级、**不持久化**；
 *     超过 10 分钟或刷新页面需重新验证。
 *
 *   ★ 为此我**刻意没有**新增一个「单独验证密码」的后端接口。原因：
 *     后端只在 `/liquidate` 与 `/balance` 里校验密码（`confirm_password`），
 *     如果再加一个只做校验、没有副作用的 `POST /verify-password`，
 *     它就变成一个**离线爆破密码的预言机** ——
 *     拿到令牌的人可以无限次试密码，而且不产生任何业务痕迹
 *     （走 /balance 试的话至少会留下失败日志、且需要有效的 user_id）。
 *     校园模拟盘不值得为「少点一次弹窗」引入这个风险。
 *
 *   ★ 因此实现是「**延迟验证**」：
 *     第 1 次做敏感操作时，弹窗里带密码输入框；
 *     后端验过（操作真的执行了）→ 记为已验证，开始 10 分钟倒计时；
 *     窗口内的后续操作不再要密码。
 *     这仍然满足用户要的可见行为（「验证一次，10 分钟有效」），
 *     而且比单独验证接口**更省一次往返**、且没有额外攻击面。
 *
 *   ★ 密码存在哪里：一个 Pinia 的 **ref（内存）**，不是 localStorage。
 *     页面刷新即丢失 —— 与用户要求的「会话级、不持久化」一致。
 *     ⚠️ 明文密码停留在内存里确实不理想，但它是**必须**的：
 *        后端每个敏感操作都要求 `confirm_password`，前端要么存明文、
 *        要么每次都问。考虑到本项目是模拟盘、密码由玩家自设、
 *        且内存中的值随页面关闭即消失，这个取舍是可接受的。
 *        （要彻底避免，需要后端改成「验证一次发一个短期 unlock token」，
 *         那是后端接口改造，不在本轮范围。）
 *
 * ★ 轮询策略
 *   导演端 WS（/ws/director/{id}）本轮**不接**（用户确认）。
 *   原因是接上会让「谁持有行情源」从两方（game / channel）变三方，
 *   而现在的 suspend/resume 设计只覆盖两方（docs/08 A62）。
 *   因此这里用**定时轮询**：
 *     · 玩家列表：5 秒（导演要盯着谁快爆了）
 *     · 价格表：2 秒（比玩家列表更勤 —— 价格是「改价/插针」的基准，
 *       显示滞后会让导演按旧价插针，打出意料之外的幅度）
 *   轮询只在页面可见时进行（`document.hidden` 时跳过），
 *   避免老师切到别的标签页后还在空转打请求。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  abortDirectorScript,
  adjustPlayerBalance,
  announceToChannel,
  deleteDirectorScript,
  describeDirectorError,
  getDirectorLogs,
  getDirectorPrices,
  getDirectorScripts,
  getDirectorScriptStatus,
  isPasswordFailure,
  kickPlayer,
  liquidatePlayer,
  pinDirectorPrice,
  runDirectorScript,
  saveDirectorScript,
  setDirectorPrice,
  switchChannelStatus,
  triggerDirectorEvent,
  type DirectorEventType,
  type DirectorLogEntry,
  type DirectorScript,
  type DirectorScriptRunState,
  type DirectorScriptStep,
  type DirectorStatusAction,
  type DirectorSymbolPrice,
} from '@/api/director'
import { getChannelPlayers } from '@/api/channel'
import { useUserStore } from '@/stores/user'
import type { ChannelPlay, ChannelPlayer, ChannelStatus } from '@/types/model'

/** 敏感操作密码有效期（用户确认：10 分钟） */
export const PASSWORD_WINDOW_MS = 10 * 60 * 1000

/** 轮询间隔 */
const PLAYERS_POLL_MS = 5_000
const PRICES_POLL_MS = 2_000

export const useDirectorStore = defineStore('director', () => {
  const userStore = useUserStore()

  // =========================================================================
  // state：频道与数据
  // =========================================================================
  /** 当前频道（导演视角：从 /channel/mine 里取，含邀请码） */
  const channel = ref<ChannelPlay | null>(null)

  /** 频道状态（单独存：状态切换后立即更新，不必等重新拉详情） */
  const status = ref<ChannelStatus>('waiting')

  /** 引擎是否在推进 tick */
  const running = ref(false)

  /** 引擎模式 B / C */
  const engineMode = ref<string | null>(null)

  /** 各品种当前价（**改价 / 插针的基准价**） */
  const prices = ref<DirectorSymbolPrice[]>([])

  /** 玩家列表 */
  const players = ref<ChannelPlayer[]>([])

  /** 操作日志（最新在前） */
  const logs = ref<DirectorLogEntry[]>([])

  /** 累计 tick / 广播次数（排查用，显示在顶部） */
  const tickCount = ref(0)
  const broadcastCount = ref(0)

  /** 在线人数（来自 /prices 的 online_count） */
  const onlineCount = ref(0)

  const loading = ref(false)
  const submitting = ref(false)
  const lastError = ref<string | null>(null)

  // =========================================================================
  // state：敏感操作密码窗口
  // =========================================================================
  /**
   * 已验证的密码（**内存态，不持久化**，见文件头说明）。
   *
   * 只在 `verifiedUntil` 未过期时被使用。
   */
  const verifiedPassword = ref<string | null>(null)

  /** 验证有效期截止时间（epoch 毫秒）；0 表示未验证 */
  const verifiedUntil = ref(0)

  /** 用于驱动倒计时显示的「当前时间」（每秒更新一次） */
  const nowTick = ref(Date.now())

  // =========================================================================
  // getters
  // =========================================================================
  /** 是否已通过敏感操作验证（且未过期） */
  const isSensitiveUnlocked = computed(
    () => verifiedPassword.value !== null && verifiedUntil.value > nowTick.value,
  )

  /** 距离失效还剩多少毫秒（未验证时为 0） */
  const unlockRemainingMs = computed(() =>
    isSensitiveUnlocked.value ? Math.max(0, verifiedUntil.value - nowTick.value) : 0,
  )

  /** 剩余时间文案（如 "9:32"） */
  const unlockRemainingText = computed(() => {
    const total = Math.floor(unlockRemainingMs.value / 1000)
    if (total <= 0) return ''
    const minutes = Math.floor(total / 60)
    const seconds = total % 60
    return `${minutes}:${String(seconds).padStart(2, '0')}`
  })

  /** 是否可以交易（频道 running） */
  const canTrade = computed(() => status.value === 'running')

  /** 状态中文 + 徽标配色（多处复用，放这里避免各组件各写一遍） */
  const statusMeta = computed(() => {
    switch (status.value) {
      case 'running':
        return { text: '进行中', cls: 'border-up/40 bg-up/10 text-up' }
      case 'paused':
        return { text: '已暂停', cls: 'border-warning/40 bg-warning/10 text-warning' }
      case 'ended':
        return { text: '已结束', cls: 'border-border text-text-disabled' }
      default:
        return { text: '等待开始', cls: 'border-accent/40 bg-accent/10 text-accent' }
    }
  })

  /**
   * 状态流转：每个状态下**允许**的动作（与后端 `allowed_from` 一致）。
   *
   * ★ 为什么要前端的这份映射（它不是第二份业务规则）：
   *   后端才是权威（非法流转返回 409）。但控制台如果允许点「暂停」然后又回一个
   *   409 错误，导演会以为是自己点错了 —— 而实际上是「当前状态本来就不允许」。
   *   把不允许的按钮置灰 + 给出原因，是**纯 UI 提示**，不改变任何判定：
   *   后端仍是唯一的裁决者（万一前端这份映射过时，后端照样拦得住）。
   */
  const allowedActions = computed<DirectorStatusAction[]>(() => {
    switch (status.value) {
      case 'waiting':
        return ['start', 'end']
      case 'running':
        return ['pause', 'end']
      case 'paused':
        return ['resume', 'end']
      default:
        return []
    }
  })

  /** 某个状态动作当前是否允许 */
  function canDoAction(action: DirectorStatusAction): boolean {
    return allowedActions.value.includes(action)
  }

  /** 不可用时的原因（用于按钮 title，避免「点了没反应」） */
  function actionDisabledReason(action: DirectorStatusAction): string {
    if (canDoAction(action)) return ''
    if (status.value === 'ended') return '频道已结束，无法再操作'
    return `当前状态「${statusMeta.value.text}」下不能执行该操作`
  }

  /** 按权益排序的玩家（导演最关心的顺序） */
  const sortedPlayers = computed(() =>
    [...players.value].sort((a, b) => b.equity - a.equity),
  )

  /**
   * 风险预警：权益已接近占用保证金的玩家。
   *
   * ⚠️ 阈值是**显示用**的经验值（1.2 倍保证金），不是后端规则 ——
   *    真正的爆仓判定是后端账户级保证金率 ≤ 0.5%。
   *    因此界面上把它标为「预警」而不是「即将爆仓」，
   *    避免导演以为这是后端的结论。
   */
  const riskyPlayers = computed(() =>
    sortedPlayers.value.filter(
      (item) => item.margin_used > 0 && item.equity <= item.margin_used * 1.2,
    ),
  )

  /** 当前价查询（供改价面板显示「当前价」） */
  function priceOf(symbol: string): number | null {
    const hit = prices.value.find((item) => item.symbol === symbol)
    return hit ? hit.price : null
  }

  // =========================================================================
  // actions：数据加载
  // =========================================================================
  /** 初始化（进页面时调用一次） */
  async function init(targetChannel: ChannelPlay): Promise<void> {
    channel.value = targetChannel
    status.value = targetChannel.status
    await Promise.all([fetchPrices(), fetchPlayers(), fetchLogs()])
  }

  /** 拉频道当前价（只读接口） */
  async function fetchPrices(): Promise<void> {
    const id = channel.value?.id
    if (!id) return
    try {
      const data = await getDirectorPrices(id)
      prices.value = data.prices ?? []
      status.value = data.status
      running.value = data.running
      engineMode.value = data.mode ?? null
      tickCount.value = data.tick_count ?? 0
      broadcastCount.value = data.broadcast_count ?? 0
      onlineCount.value = data.online_count ?? 0
    } catch (error) {
      // 轮询失败静默（下一轮会再试）—— 但记一次日志便于排查
      // eslint-disable-next-line no-console
      console.warn('[director] 价格加载失败：', describeDirectorError(error))
    }
  }

  /** 拉玩家列表 */
  async function fetchPlayers(): Promise<void> {
    const id = channel.value?.id
    if (!id) return
    try {
      const data = await getChannelPlayers(id)
      players.value = data.players ?? []
      // 玩家列表本身不改状态；在线人数以 /prices 的为准（那边是实时连接数）
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[director] 玩家列表加载失败：', describeDirectorError(error))
    }
  }

  /** 拉操作日志 */
  async function fetchLogs(limit = 50): Promise<void> {
    const id = channel.value?.id
    if (!id) return
    try {
      const data = await getDirectorLogs(id, limit)
      logs.value = data.logs ?? []
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[director] 日志加载失败：', describeDirectorError(error))
    }
  }

  /** 全量刷新（手动「刷新」按钮） */
  async function refreshAll(): Promise<void> {
    loading.value = true
    lastError.value = null
    await Promise.all([fetchPrices(), fetchPlayers(), fetchLogs()])
    loading.value = false
  }

  /**
   * 一次「操作后刷新」：价格 + 玩家 + 日志。
   *
   * ★ 为什么每个写操作后都要刷这三样：
   *   · 价格：改价/插针后不刷新，界面还显示旧价，导演会以为没生效而重复改
   *   · 玩家：强平/改资金/踢人都会改玩家状态
   *   · 日志：后端**每次都写日志**，这个面板是「我刚才干了什么」的凭证，
   *          不同步就会显得日志漏记（其实只是前端没拉）
   */
  async function refreshAfterAction(): Promise<void> {
    await Promise.all([fetchPrices(), fetchPlayers(), fetchLogs()])
  }

  // =========================================================================
  // actions：密码窗口
  // =========================================================================
  /** 标记为已验证（操作成功后调用），开始 10 分钟倒计时 */
  function markVerified(password: string): void {
    verifiedPassword.value = password
    verifiedUntil.value = Date.now() + PASSWORD_WINDOW_MS
    nowTick.value = Date.now()
  }

  /** 手动锁定（立即失效） */
  function lockSensitive(): void {
    verifiedPassword.value = null
    verifiedUntil.value = 0
  }

  /**
   * 取出当前可用于提交的密码。
   *
   * @param inputPassword 用户在弹窗里临时输入的密码（未验证时提供）
   * @returns 应该随请求发送的密码；null 表示既没验证也没输入
   */
  function resolvePassword(inputPassword?: string | null): string | null {
    const typed = (inputPassword ?? '').trim()
    if (typed) return typed
    if (isSensitiveUnlocked.value) return verifiedPassword.value
    return null
  }

  /** 每秒推进「当前时间」，驱动倒计时显示，并在过期时自动锁定 */
  function tickClock(): void {
    nowTick.value = Date.now()
    // 过期即清掉明文密码（不要留着一个已经无用的凭据在内存里）
    if (verifiedPassword.value !== null && verifiedUntil.value <= nowTick.value) {
      lockSensitive()
    }
  }

  // =========================================================================
  // actions：写操作（每个都返回是否成功，失败原因在 lastError）
  // =========================================================================
  /** 统一包装：跑一个写操作，成功后刷新，失败后记错误 */
  async function runAction<T>(task: () => Promise<T>, refresh = true): Promise<T | null> {
    if (submitting.value) return null
    submitting.value = true
    lastError.value = null

    try {
      const result = await task()
      if (refresh) await refreshAfterAction()
      return result
    } catch (error) {
      lastError.value = describeDirectorError(error)
      // ★ 密码错了 → 清掉「已验证」状态，否则会一直以为在窗口内而反复失败
      if (isPasswordFailure(error)) {
        lockSensitive()
      }
      return null
    } finally {
      submitting.value = false
    }
  }

  /** 改价 */
  async function setPrice(symbol: string, value: number) {
    const id = channel.value?.id
    if (!id) return null
    return runAction(() => setDirectorPrice(id, symbol, value))
  }

  /** 插针（symbol 为 null = 全部品种） */
  async function pin(symbol: string | null, pct: number, shiftPath = true) {
    const id = channel.value?.id
    if (!id) return null
    return runAction(() => pinDirectorPrice(id, symbol, pct, shiftPath))
  }

  /** 触发事件 */
  async function triggerEvent(
    eventType: DirectorEventType,
    options?: { symbols?: string[]; magnitude?: number },
  ) {
    const id = channel.value?.id
    if (!id) return null
    return runAction(() => triggerDirectorEvent(id, eventType, options))
  }

  /** 广播公告 */
  async function announce(content: string) {
    const id = channel.value?.id
    if (!id) return null
    return runAction(() => announceToChannel(id, content))
  }

  /** 频道状态切换 */
  async function switchStatus(action: DirectorStatusAction) {
    const id = channel.value?.id
    if (!id) return null
    const result = await runAction(() => switchChannelStatus(action, id))
    if (result) {
      // 立即更新本地状态（/prices 也会带回，但用户希望点完立刻看到变化）
      status.value = result.status
      running.value = result.status === 'running'
    }
    return result
  }

  /**
   * 强平指定玩家（敏感操作）。
   *
   * @param inputPassword 未验证时用户临时输入的密码
   */
  async function liquidate(userId: number, inputPassword?: string | null) {
    const id = channel.value?.id
    if (!id) return null

    const password = resolvePassword(inputPassword)
    if (!password) {
      lastError.value = '需要密码验证'
      return null
    }

    const result = await runAction(() => liquidatePlayer(id, userId, password))
    // 成功即视为密码正确 → 开启 10 分钟窗口
    if (result) markVerified(password)
    return result
  }

  /**
   * 修改玩家资金（敏感操作）。
   *
   * ⚠️ `amount` 是**变动金额**（正加负减），不是设定值。
   */
  async function adjustBalance(
    userId: number,
    amount: number,
    inputPassword?: string | null,
  ) {
    const id = channel.value?.id
    if (!id) return null

    const password = resolvePassword(inputPassword)
    if (!password) {
      lastError.value = '需要密码验证'
      return null
    }

    const result = await runAction(() => adjustPlayerBalance(id, userId, amount, password))
    if (result) markVerified(password)
    return result
  }

  /** 踢出玩家 */
  async function kick(userId: number, closePositions = true) {
    const id = channel.value?.id
    if (!id) return null
    return runAction(() => kickPlayer(id, userId, 'director_kick', closePositions))
  }

  // =========================================================================
  // 剧本库（一键加载剧情，2026-10-15）
  // =========================================================================
  /** 该频道已保存的剧本 */
  const scripts = ref<DirectorScript[]>([])
  /** 当前剧本的运行进度（null = 从未跑过） */
  const scriptRun = ref<DirectorScriptRunState | null>(null)
  /** 正在跑剧本的频道 ID（用于“跑完就停轮询”） */
  const scriptRunChannelId = ref<number | null>(null)

  /** 是否正在跑（驱动进度条与“中止”按钮的可用性） */
  const scriptRunning = computed(() => scriptRun.value?.status === 'running')

  /**
   * 进度百分比（0~100）。
   *
   * ★ 用 `done_steps / total_steps`，**不要**用 current_step ——
   *   current_step 是“正在执行的那一步”，在它完成前把它算成“已完成”
   *   会让进度条先跑到 100% 再停一下（看起来像卡住）。
   *   后端两个字段都给，就是为了让前端能选对那个。
   */
  const scriptProgress = computed(() => {
    const state = scriptRun.value
    if (!state || state.total_steps <= 0) return 0
    return Math.min(100, Math.round((state.done_steps / state.total_steps) * 100))
  })

  /** 拉剧本列表 */
  async function fetchScripts(): Promise<void> {
    const id = channel.value?.id
    if (!id) return
    try {
      const data = await getDirectorScripts(id)
      scripts.value = data.scripts
    } catch (error) {
      lastError.value = describeDirectorError(error)
    }
  }

  /** 保存剧本（同名覆盖） */
  async function saveScript(
    name: string,
    description: string,
    steps: DirectorScriptStep[],
  ) {
    const id = channel.value?.id
    if (!id) return null
    const result = await runAction(() => saveDirectorScript(id, name, description, steps), false)
    if (result) await fetchScripts()
    return result
  }

  /** 删除剧本 */
  async function removeScript(name: string) {
    const id = channel.value?.id
    if (!id) return null
    const result = await runAction(() => deleteDirectorScript(id, name), false)
    if (result) await fetchScripts()
    return result
  }

  /**
   * 运行剧本。
   *
   * ★ 返回的是“**已启动**”，不是“已跑完”——
   *   进度由 `pollScriptStatus()` 轮询（剧本里有几十秒的等待）。
   */
  async function runScript(name: string) {
    const id = channel.value?.id
    if (!id) return null
    const result = await runAction(() => runDirectorScript(id, name), false)
    if (result) {
      scriptRunChannelId.value = id
      await pollScriptStatus() // 立刻拿一次，界面无需等第一个轮询周期
    }
    return result
  }

  /** 中止剧本 */
  async function abortScript() {
    const id = channel.value?.id
    if (!id) return null
    try {
      const data = await abortDirectorScript(id)
      scriptRun.value = data.state
      return data
    } catch (error) {
      lastError.value = describeDirectorError(error)
      return null
    }
  }

  /**
   * 拉一次进度。
   *
   * ★★ 【为什么用 `scriptRunChannelId` 当**唯一**的开关（而不是回退到 channel.id）】
   *   第一版写的是 `scriptRunChannelId.value ?? channel.value?.id` —— 看似“更健壮”，
   *   实际上是个**真缺陷**：跑完之后 `scriptRunChannelId` 被置空，
   *   但下一次 poll 又会用 `channel.id` 回退，于是「已经停了」的轮询
   *   被重新叫起来。表现就是：控制台开着就永远每 2 秒请求一次。
   *   （由 test-director-script 的 B7 当场拦住。）
   *   ⇒ 现在：没开启轮询就直接返回；
   *     “进入页面时先查一次”由组件显式调 `setScriptPolling(true)` 实现。
   */
  async function pollScriptStatus(): Promise<void> {
    const id = scriptRunChannelId.value
    if (!id) return
    try {
      const data = await getDirectorScriptStatus(id)
      scriptRun.value = data.state
      if (!data.running) scriptRunChannelId.value = null
    } catch (error) {
      // 轮询失败不弹错（可能是临时断网）—— 但要把轮询停掉，避免持续报错刷屏
      scriptRunChannelId.value = null
      lastError.value = describeDirectorError(error)
    }
  }

  /**
   * 启停剧本进度轮询（由组件在挂载/卸载时调用）。
   *
   * :param active true = 开启（并立即可以 poll）；false = 关掉，之后 poll 直接返回
   */
  function setScriptPolling(active: boolean): void {
    scriptRunChannelId.value = active ? channel.value?.id ?? null : null
  }

  /** 清空（离开控制台 / 登出时调用） */
  function reset(): void {
    channel.value = null
    status.value = 'waiting'
    running.value = false
    engineMode.value = null
    prices.value = []
    players.value = []
    logs.value = []
    tickCount.value = 0
    broadcastCount.value = 0
    onlineCount.value = 0
    lastError.value = null
    // 剧本也清掉（否则换频道后会看到上一场频道的剧本）
    scripts.value = []
    scriptRun.value = null
    scriptRunChannelId.value = null
    // ★ 密码窗口也一并清掉：换账号后不该继承上一个人的「已验证」状态
    lockSensitive()
  }

  /** 供 UI 显示的当前登录名（日志区用） */
  const directorName = computed(() => userStore.displayName)

  return {
    // state
    channel,
    status,
    running,
    engineMode,
    prices,
    players,
    logs,
    tickCount,
    broadcastCount,
    onlineCount,
    loading,
    submitting,
    lastError,
    verifiedUntil,
    nowTick,
    // getters
    isSensitiveUnlocked,
    unlockRemainingMs,
    unlockRemainingText,
    canTrade,
    statusMeta,
    allowedActions,
    sortedPlayers,
    riskyPlayers,
    directorName,
    // 工具
    priceOf,
    canDoAction,
    actionDisabledReason,
    resolvePassword,
    // actions：数据
    init,
    fetchPrices,
    fetchPlayers,
    fetchLogs,
    refreshAll,
    refreshAfterAction,
    // actions：密码
    markVerified,
    lockSensitive,
    tickClock,
    // actions：写
    setPrice,
    pin,
    triggerEvent,
    announce,
    switchStatus,
    liquidate,
    adjustBalance,
    kick,
    // 剧本库（一键加载剧情）
    scripts,
    scriptRun,
    scriptRunning,
    scriptProgress,
    fetchScripts,
    saveScript,
    removeScript,
    runScript,
    abortScript,
    pollScriptStatus,
    setScriptPolling,
    reset,
    // 轮询常量（供组件建定时器）
    PLAYERS_POLL_MS,
    PRICES_POLL_MS,
  }
})

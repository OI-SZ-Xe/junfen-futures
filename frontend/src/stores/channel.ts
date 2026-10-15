/**
 * 文件路径: frontend/src/stores/channel.ts
 * 用途: 频道 store —— 当前频道、玩家列表、新闻、加入/离开，以及**频道内的 WS 连接**。
 *
 * ★★ 本文件最核心的责任：频道行情源的「独占」（与 game store 的一对一让出）
 * ------------------------------------------------------------------
 *   后端有三个 WS 端点，对应三种行情：
 *     /ws/game              Mode A 全局行情（channel_id = 0）
 *     /ws/channel/{id}      Mode B/C 频道行情（每个频道一套价）
 *     /ws/director/{id}     导演端（本文件不管）
 *
 *   而 `manager.connect()` 的去重键是 **(channel_id, user_id)** ——
 *   所以同时连 /ws/game 与 /ws/channel/5 **不会互相踢**，技术上可以并存。
 *
 *   ⚠️ 但前端**不能**让它们并存：`stores/game.ts` 的 `prices` 是全局单例，
 *      两条流都会写它。Mode A 的数学价（8.10）与频道里导演拉到 3.00 的数学价
 *      会每 500ms 互相覆盖 —— 玩家看到价格在两个值之间乱跳，
 *      K 线也会变成一张缝合怪。
 *
 *   因此本 store 进入频道时调 `gameStore.suspend()`（让出行情源），
 *   离开时调 `gameStore.resume()`（收回）。
 *   **同一时刻只有一个行情源拥有者** —— 与「全局行情 WS 只能有一个持有者」
 *   是同一条原则，只是这次是「多了一个竞争者」。
 *
 * ★ 频道 tick 为什么喂给 game store 而不是自建一份价格表
 *     K 线图、下单面板、行情列表全都读 game store 的 prices。
 *     若频道另建一套，那些组件全要改造成「双模式读两个源」——
 *     改动大、易漏。喂进同一条管道，保住「页面只认一个价格源」的简单结构。
 *
 * ★ K 线历史的限制（已在 UI 上如实告知）
 *     `/api/market/klines` 没有 channel_id 参数，后端也**不把频道价格写进 K 线存储**
 *     （`append_tick_to_kline` 只在 Mode A 的 tick 路径上调用）。
 *     因此频道内的 K 线**没有进场前的历史**：靠 channel store 关掉历史拉取
 *     （`marketStore.setHistoryEnabled(false)`），由实时 tick 在客户端累积。
 */

import { defineStore } from 'pinia'
import { computed, ref, shallowRef } from 'vue'

import {
  getChannel,
  getChannelNews,
  getChannelPlayers,
  getMyChannelAccount,
  joinChannel as apiJoinChannel,
  leaveChannel as apiLeaveChannel,
  describeChannelError,
} from '@/api/channel'
import { useGameStore } from '@/stores/game'
import { useMarketStore } from '@/stores/market'
// kindOrDefault：频道新闻同样要按 kind 分流（signal → 全局弹窗/Toast）
import { kindOrDefault } from '@/types/ws'
import { useSignalStore } from '@/stores/signal'
import { useUserStore } from '@/stores/user'
import { isMarketFrameForChannel, WSClient, type WsState } from '@/utils/websocket'
import { nowMs } from '@/utils/format'
// isApiError / ERROR_CODES：用于识别「你已在该频道内」这一种加入失败
import { isApiError, ERROR_CODES } from '@/utils/request'
import type { ChannelNewsList, ChannelPlay, ChannelPlayer, ChannelPlayers } from '@/types/model'
import type {
  WsAnnouncementData,
  WsChannelStatusData,
  WsEventData,
  WsNewsData,
} from '@/types/ws'

/** 频道新闻保留上限（避免长时间挂机后无限增长） */
const MAX_NEWS = 100

/** 频道内的新闻条目（在 WS/接口载荷上补一个本地 id 供 v-for 用） */
export interface ChannelNewsItem {
  id: number
  content: string
  symbol?: string | null
  source?: string | null
  /** epoch 毫秒 */
  ts: number
}

/**
 * 从加入失败的错误里提取「已在频道内」的频道 ID。
 *
 * 返回 null 的三种情形（必须区分清楚，否则会变成「把无关错误也当成已在频道内」）：
 *   · 不是 ApiError（网络异常等）；
 *   · code 不是 CHANNEL_JOIN_FAILED（如邀请码不存在是 CHANNEL_NOT_FOUND）；
 *   · detail 里没有数字型的 channel_id（频道已结束 / 你是该频道的导演 —— 这两种 detail 里
 *     虽然也带 channel_id，但**语义不同**，不能拿它去跳转）。
 *
 * ⚠️ 所以本函数**不能**只看 detail.channel_id 是否存在：
 *    后端的「你是该频道导演」也带 channel_id（那是导演自己的频道），
 *    若据此跳转会把他送进一个自己不是成员的页面。
 *    唯一的判据是**后端 message** —— 但那属于文案，不能用文案当契约，
 *    因此改用「code + detail 里的 role」这个更稳的组合：
 *    只有「已在频道内」那一种会带 `role`（成员角色）。
 */
function extractAlreadyInChannelId(error: unknown): number | null {
  if (!isApiError(error)) return null
  if (error.code !== ERROR_CODES.CHANNEL_JOIN_FAILED) return null

  const detail = (error.detail ?? {}) as Record<string, unknown>
  const channelId = detail.channel_id
  const role = detail.role

  // 无 role 或 role 不是字符串 → 不是「已在频道内」那一支（见上方说明）
  if (typeof channelId !== 'number' || typeof role !== 'string') return null
  return channelId
}

export const useChannelStore = defineStore('channel', () => {
  const gameStore = useGameStore()
  const marketStore = useMarketStore()
  const userStore = useUserStore()

  // =========================================================================
  // state
  // =========================================================================
  /** 当前频道（玩家视角，无邀请码） */
  const current = ref<ChannelPlay | null>(null)

  /** 频道玩家列表 */
  const players = ref<ChannelPlayer[]>([])

  /** 频道新闻（最新在前） */
  const news = ref<ChannelNewsItem[]>([])

  /** 新闻总数（后端全量统计，用于「仅显示最近 N 条」提示） */
  const newsTotal = ref<number | null>(null)

  /** 频道内的 WS 客户端（与 game store 的全局客户端是两个独立实例） */
  const client = shallowRef<WSClient | null>(null)

  /** 频道 WS 的连接状态 */
  const connectionState = ref<WsState>('idle')
  const connectionMessage = ref('未连接')
  const lastCloseCode = ref<number | undefined>(undefined)

  const loading = ref(false)
  const lastError = ref<string | null>(null)

  /**
   * 上一次「加入失败、且原因是**你已在频道内**」时，后端告知的频道 ID。
   *
   * ★★ 为什么单独存这个值（而不是只存一句错误文案）
   *   后端把三种加入失败都归到 `CHANNEL_JOIN_FAILED`：
   *     「频道已结束」/「你已在该频道内」/「你是该频道导演」，
   *   但 detail 里**只有「已在频道内」那一种带 channel_id**
   *   （见 backend/app/api/channel.py 的 join_channel）。
   *
   *   而「你已在该频道内」对玩家来说**不是失败，是走错入口了** ——
   *   例如浏览器刷新后 store 空掉、侧边栏显示的还是「加入频道」，
   *   玩家把码再输一遍才被告知「你已经在了」。有了这个值，
   *   加入页可以**直接把他送进那个频道**，而不是停在错误提示上。
   *
   * ⚠️ 与 `lastError` 同步维护：两者在同一次 join() 里一起写，
   *    并在下次 join() 开始时一起清（否则会拿到上一次的陈旧频道 ID）。
   */
  const alreadyInChannelId = ref<number | null>(null)

  /** 最近一次事件（频道内） */
  const activeEvent = ref<(WsEventData & { at: number }) | null>(null)

  /** 最近一次公告（频道内） */
  const lastAnnouncement = ref<(WsAnnouncementData & { at: number }) | null>(null)

  /** 自增序号（新闻本地 id） */
  let seq = 0

  /** 当前已连接的频道 ID（用于幂等判断） */
  let connectedChannelId: number | null = null

  // =========================================================================
  // getters
  // =========================================================================
  /** 是否在某个频道内 */
  const inChannel = computed(() => current.value !== null)

  /** 当前频道是否允许交易（status === 'running'） */
  const canTrade = computed(() => current.value?.can_trade ?? false)

  /**
   * 我在本频道的角色。
   *
   * trader 可交易；spectator（观察者）只能看行情与排行榜、不能交易（设计文档 11.7）。
   * 导演在本频道不是「成员」，后端返回 member_role 为 null —— 那也意味着不可交易
   * （导演控制台是通过 /ws/director 干活的，不走玩家下单面板）。
   */
  const memberRole = computed(() => current.value?.member_role ?? null)

  /** 是否为观察者（只能看，不能交易） */
  const isSpectator = computed(() => memberRole.value === 'spectator')

  /** 在线玩家数 */
  const onlineCount = computed(
    () => players.value.filter((item) => item.is_online).length,
  )

  /** 是否处于行情中断（UI 显示遮罩：需求要求「断线时显示行情中断遮罩」） */
  const isMarketStalled = computed(() => connectionState.value === 'stalled')

  /**
   * 是否应该显示「行情中断」遮罩。
   *
   * 覆盖三种情况：
   *   · stalled   —— 连着但 3 秒没有 tick（价格停住比转圈更危险）
   *   · reconnecting —— 正在重连
   *   · failed/closed —— 彻底断了（终止性关闭码，不会自己好）
   */
  const showInterruptionMask = computed(() =>
    ['stalled', 'reconnecting', 'failed', 'closed'].includes(connectionState.value),
  )

  /** 遮罩文案 */
  const interruptionText = computed(() => {
    switch (connectionState.value) {
      case 'stalled':
        return '行情中断：已停止接收行情推送，显示的价格可能已过期'
      case 'reconnecting':
        return connectionMessage.value || '正在重新连接…'
      case 'closed':
        return connectionMessage.value || '连接已断开'
      case 'failed':
        return '连接失败，请检查网络后重试'
      default:
        return ''
    }
  })

  /** 频道排行榜数据（按权益倒序，前端从 players 派生，不需要额外接口） */
  const rankingByEquity = computed(() =>
    [...players.value].sort((a, b) => b.equity - a.equity),
  )

  /** 频道排行榜数据（按余额倒序） */
  const rankingByBalance = computed(() =>
    [...players.value].sort((a, b) => b.balance - a.balance),
  )

  // =========================================================================
  // actions：钱包（频道资金独立）
  // =========================================================================
  /**
   * 拉取并缓存**我在当前频道的钱包**（余额/权益/保证金）。
   *
   * ★★ 为什么必须有这一步：
   *   后端的余额是两套钱包（`users.balance` / `channel_accounts.balance`）。
   *   前端如果只拉“账户信息”，拿到的是**大厅**那个 —— 而频道页要显示的是频道钱包。
   *   本函数把它写进 user store 的余额表（键 = channelId），
   *   此后频道页的 getBalance(channelId) 就有值了。
   *
   * ★ 调用的三个时机（缺一不可）：
   *   1) `join()` 成功后 —— 第一次进这个频道，钱包刚刚被后端创建；
   *   2) `fetchDetail()` 成功后 —— 直接打开 `/channel/:id/play`（刷新/书签）时
   *      `current` 是空的，此时钱包必须自己去拉；
   *   3) 离开频道后**不调** —— 但也不清（存档制 D4：回来时余额还在；
   *      下次进频道再拉一次会拿到最新值）。
   *
   * ⚠️ 失败**不抛**（也只记日志）：拉不到钱包余额不应该把整个频道页打挂 ——
   *    行情、K 线、持仓面板全部还能用（它们各自有接口），
   *    而余额会退化为“显示 —”（见 userStore.hasBalance）。
   *    静默失败在这里是可接受的：**它不会显示一个错的数字**，只是暂时空着。
   */
  async function fetchMyAccount(channelId?: number): Promise<void> {
    const id = channelId ?? current.value?.id
    if (!id) return

    try {
      const account = await getMyChannelAccount(id)
      // ★ 防串页：后端在响应里带了 channel_id，两者不一致说明请求与响应不是同一场
      //   （例如快速切频道时旧请求晚到）—— 这种时候**宁可不写**，
      //   否则会把 A 频道的钱包写成 B 频道的余额。
      if (account.channel_id !== id) {
        // eslint-disable-next-line no-console
        console.warn(
          `[channel] 钱包响应的频道不一致（请求 ${id} / 响应 ${account.channel_id}），已忽略`,
        )
        return
      }
      userStore.setBalance(account.balance, id)
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[channel] 频道钱包加载失败：', error)
    }
  }

  // =========================================================================
  // actions：加入 / 离开
  // =========================================================================
  /**
   * 凭邀请码加入频道。
   *
   * @returns 成功返回频道信息；失败返回 null（原因见 lastError）
   */
  async function join(inviteCode: string, role?: 'trader' | 'spectator'): Promise<ChannelPlay | null> {
    loading.value = true
    lastError.value = null
    // ★ 清掉上一次的「已在频道内」提示 —— 否则本次失败（如邀请码不存在）
    //   会沿用上一次的频道 ID，把玩家送进一个他没打算去的频道。
    alreadyInChannelId.value = null

    try {
      const channel = await apiJoinChannel(inviteCode, role)
      current.value = channel
      // ★ 加入成功 → 后端此时才创建了钱包，**立刻拉一次余额**
      await fetchMyAccount(channel.id)
      return channel
    } catch (error) {
      lastError.value = describeChannelError(error)
      alreadyInChannelId.value = extractAlreadyInChannelId(error)
      return null
    } finally {
      loading.value = false
    }
  }

  /**
   * 离开频道（**会平掉本频道全部持仓**）。
   *
   * 调用方必须先二次确认（确认框里要写清会平仓）。
   *
   * @returns 成功返回结果；失败返回 null
   */
  async function leave(): Promise<{ closed_count: number; total_pnl: number; message: string } | null> {
    const channel = current.value
    if (!channel) return null

    loading.value = true
    lastError.value = null

    try {
      const result = await apiLeaveChannel(channel.id)
      // ★ 顺序很重要：先断开频道连接（并收回全局行情源），再清 state，
      //   否则断开过程中到达的 tick 会写进已经清空的状态里。
      disconnect()
      reset()
      return result
    } catch (error) {
      lastError.value = describeChannelError(error)
      return null
    } finally {
      loading.value = false
    }
  }

  // =========================================================================
  // actions：详情 / 玩家 / 新闻
  // =========================================================================
  /** 拉频道详情（进入页面时用；含成员身份与在线数） */
  async function fetchDetail(channelId: number): Promise<ChannelPlay | null> {
    try {
      const channel = await getChannel(channelId)
      current.value = channel
      // ★ 直接打开频道页（刷新 / 书签 / 从侧边栏进来）时，store 里没有余额 ——
      //   这里补拉一次，否则频道页顶部会一直显示「—」。
      await fetchMyAccount(channelId)
      return channel
    } catch (error) {
      lastError.value = describeChannelError(error)
      return null
    }
  }

  /** 拉玩家列表（频道排行榜与导演控制台共用） */
  async function fetchPlayers(channelId?: number): Promise<void> {
    const id = channelId ?? current.value?.id
    if (!id) return
    try {
      const data: ChannelPlayers = await getChannelPlayers(id)
      players.value = data.players ?? []
    } catch (error) {
      // 玩家列表失败不影响主界面（行情照常），只记日志
      // eslint-disable-next-line no-console
      console.warn('[channel] 玩家列表加载失败：', error)
    }
  }

  /** 拉频道新闻（本步新增的读取出口） */
  async function fetchNews(channelId?: number, limit = 50): Promise<void> {
    const id = channelId ?? current.value?.id
    if (!id) return
    try {
      const data: ChannelNewsList = await getChannelNews(id, { limit })
      news.value = (data.items ?? []).map((item) => ({
        id: item.id,
        content: item.content,
        symbol: item.symbol,
        source: item.source,
        ts: item.ts,
      }))
      newsTotal.value = data.total ?? null
    } catch (error) {
      // eslint-disable-next-line no-console
      console.warn('[channel] 新闻加载失败：', error)
    }
  }

  // =========================================================================
  // actions：WS 连接
  // =========================================================================
  /**
   * 连接频道 WS（幂等）。
   *
   * 步骤（顺序很重要）：
   *   1) 让 game store 让出全局行情源（suspend）
   *   2) 关闭 Mode A 的历史拉取，K 线改由频道 tick 客户端累积
   *   3) 建立 /ws/channel/{id} 连接
   */
  function connect(channelId: number): void {
    if (connectedChannelId === channelId && client.value) {
      client.value.connect()
      return
    }

    // 换频道：先彻底断开旧的（否则会同时存在两条频道连接，
    // 旧频道若与新人频道的 channel_id 不同，后端不会互踢 —— 会变成幽灵连接）
    if (client.value && connectedChannelId !== channelId) {
      client.value.close('切换频道')
      client.value = null
    }

    // ---- 1) 让出全局行情源（见文件头说明）----
    gameStore.suspend()
    // 1b) 声明「接下来的行情属于这个频道」——
    //     持仓 store 靠它区分「这一帧价该算到哪些仓上」：
    //     只有 channel_id 等于本频道（或 null = Mode A）的仓才重算，
    //     否则频道价会把 Mode A 的仓算出一个假的浮盈亏。
    //     ⚠️ 必须在建立连接**之前**设好：第一帧 snapshot 到达时就要是对的。
    gameStore.setPriceScope(channelId)

    // ---- 2) 关闭 Mode A 历史（频道没有 K 线历史，见文件头说明）----
    marketStore.setHistoryEnabled(false)

    const ws = new WSClient({
      path: `/channel/${channelId}`,
      // 频道由导演手动改价或按 tick 推进，两种节奏都可能；
      // 3 秒（默认阈值）足够灵敏，且与全局一致，便于排查
      staleThresholdMs: 3_000,
      debug: import.meta.env.DEV,
    })

    ws.onStateChange((event) => {
      connectionState.value = event.state
      connectionMessage.value = event.message
      lastCloseCode.value = event.code
    })

    // ---- 行情：喂给全局行情管道（K 线图/下单面板都读它）----
    // ⚠️ 不写 `payload as WsPricesData` 这类断言：ws.on 的泛型会把 payload
    //    自动收窄（见 utils/websocket 的 WsHandler）。
    //    tick 处理器要用**第二个参数**（消息信封）才能拿到服务端时间戳。
    // ★★ 必须按信封的 channel_id 过滤（真实缺陷的修复，2026-10-13）
    //   服务端曾把**大厅**行情帧广播给所有房间，于是本连接每 500ms 交替收到
    //   “频道价”与“大厅价”，而两者都写进同一个 gameStore.prices →
    //   界面价格来回跳（6.48 ↔ 8.10）、K 线变锯齿、持仓浮盈亏剧烈抖动。
    //   后端已改为只发 room 0，但这里也要守住 —— 一条连接只认自己的域
    //   （与本文件处理 player_update 时“用闭包里的 channelId”同一条纪律）。
    const acceptMarketFrame = (message: { channel_id?: number }): boolean =>
      isMarketFrameForChannel(message, channelId)

    ws.on('snapshot', (payload, message) => {
      if (!acceptMarketFrame(message)) return
      gameStore.ingestPrices(payload, message.timestamp)
    })
    ws.on('tick', (payload, message) => {
      if (!acceptMarketFrame(message)) return
      gameStore.ingestPrices(payload, message.timestamp)
    })

    // ---- 事件 / 公告 / 新闻：写本 store 的状态 ----
    ws.on('event', (payload: WsEventData) => {
      activeEvent.value = { ...payload, at: nowMs() }
    })

    ws.on('announcement', (payload: WsAnnouncementData) => {
      lastAnnouncement.value = { ...payload, at: nowMs() }
      // 公告也进新闻流（与全局一致：导演公告会出现在滚动条/新闻列表里）
      pushNews({
        content: payload.content,
        source: 'director',
        symbol: null,
        ts: nowMs(),
      })
    })

    ws.on('news', (payload: WsNewsData) => {
      pushNews({
        content: payload.content,
        symbol: payload.symbol ?? null,
        source: payload.source ?? null,
        // ⚠️ WS 载荷里新闻带 ts（毫秒），优先用它 —— 本地时间只作兜底
        ts: typeof payload.ts === 'number' ? payload.ts : nowMs(),
      })

      // ★ 频道内的事件新闻也必须走**全局分级推送**（Toast / 弹窗）。
      //
      //   为什么不能只进频道新闻列表：
      //     频道里的期末/黑天鹅同样会改行情、影响持仓，
      //     而频道新闻列表是「点进去才看」的页面 ——
      //     玩家在交易面板上根本看不到它。结果是「价格突然跳了、毫无提示」，
      //     这比全局模式还危险（频道里导演动作更猛）。
      //
      //   ★ 幅度的取值：频道事件没有全局的 activeEvent（那是 Mode A 的），
      //     因此传 null —— 弹窗会显示「幅度未知」并**只给方向不编数字**。
      //     频道价格的变动玩家自己在 K 线上看得到，不需要弹窗替他算。
      if (kindOrDefault(payload.kind) === 'signal') {
        useSignalStore().pushSignalNews(payload, null)
      }
    })

    // ---- 玩家状态：余额变化立即反映到**本频道**的余额（频道资金独立）----
    ws.on('player_update', (payload) => {
      if (typeof payload?.balance === 'number') {
        // ★★ 必须写进**频道钱包**那一格，不能写大厅：
        //   这是频道 WS，推来的每一个余额都是该频道钱包的。
        //   旧实现 `patchProfile({balance})` 恒写大厅 —— 于是：
        //     玩家在频道里下单 → 推到“频道余额 49,919” → 当成大厅余额 →
        //     回大厅（或刷新）一看又变回 10 万，玩家以为是“钱自己回来了”。
        //   ⚠️ 用**闭包里的 channelId**（本连接所属频道）而不是 payload.channel_id：
        //      这里是 /ws/channel/{id}，连接本身的频道才是真源；
        //      万一后端漏发该字段，用 payload 会静默退化成大厅（错得更隐蔽）。
        userStore.setBalance(payload.balance, channelId)
      }
      // 频道内别人进出/加仓都可能影响排行榜，顺手刷新（后台静默）
      void fetchPlayers(channelId)
    })

    // ---- 频道状态变化（导演 start/pause/end 会推这个）----
    ws.on('channel_status', (payload: WsChannelStatusData) => {
      const status = payload.status
      const canTradeNow = payload.can_trade
      if (current.value && status) {
        current.value = {
          ...current.value,
          status: status as ChannelPlay['status'],
          can_trade: typeof canTradeNow === 'boolean' ? canTradeNow : current.value.can_trade,
        }
      }
    })

    // ---- 被移出频道（后端踢人时会以终止性关闭码断开，这里也兜一层）----
    ws.on('error', (payload) => {
      const message = (payload as { message?: string })?.message
      if (message) {
        // eslint-disable-next-line no-console
        console.warn('[channel] 服务端提示：', message)
      }
    })

    client.value = ws
    connectedChannelId = channelId
    ws.connect()
  }

  /** 断开频道 WS，并把行情源交还给全局（离开频道 / 页面卸载时调用） */
  function disconnect(): void {
    // ★ 用 dispose() 而不是 close()：dispose 额外移除 window 上的
    //   'online'/'offline' 监听。只 close() 会让监听泄漏 ——
    //   被弃用的频道客户端在浏览器“网络恢复”时会自己去 connect()，
    //   而此时已经回到 Mode A（或换了另一个频道）→
    //   同一令牌/同一频道出现两条连接 → **4009**。
    //   （游戏大厅的全局连接同理，已在 stores/game.ts 收敛为 teardownClient。）
    client.value?.dispose('离开频道')
    client.value = null
    connectedChannelId = null
    connectionState.value = 'idle'
    connectionMessage.value = '未连接'

    // ---- 交还全局行情源 ----
    // 顺序：先开回历史拉取（否则回 Mode A 后 K 线还是空的历史），再 resume。
    // resume() 内部会把行情域置回 null（Mode A），因此不必在这里重复设置。
    marketStore.setHistoryEnabled(true)
    gameStore.resume()
  }

  /** 往新闻流里插一条（按 ts 倒序插入，并裁剪到上限） */
  function pushNews(item: { content: string; symbol?: string | null; source?: string | null; ts: number }): void {
    const entry: ChannelNewsItem = {
      id: ++seq,
      content: item.content,
      symbol: item.symbol ?? null,
      source: item.source ?? null,
      ts: item.ts,
    }
    // 新新闻放最前（列表按时间倒序展示）
    news.value = [entry, ...news.value].slice(0, MAX_NEWS)
    if (newsTotal.value !== null) newsTotal.value += 1
  }

  /** 清空频道状态（离开频道 / 登出时调用；**不动** news 之外的一切全局状态） */
  function reset(): void {
    current.value = null
    players.value = []
    news.value = []
    newsTotal.value = null
    activeEvent.value = null
    lastAnnouncement.value = null
    lastError.value = null
    alreadyInChannelId.value = null
    seq = 0
  }

  /**
   * 彻底重置（登出时调用）。
   *
   * 与 reset() 的区别：这里连连接与行情源一起处理，
   * 保证登出后不会留一条「没人管的频道连接」在后台跑。
   *
   * ★ 还要清掉**频道余额**（`userStore.clearChannelBalances`）：
   *   频道 ID 是全局自增的，两个玩家完全可能都在频道 5 里。
   *   若 A 登出、B 登录而余额表还留着 `'5'` 那一格，
   *   B 会看到 **A 的钱** —— 这不是“可能发生”，而是“只要两人都加入频道 5 就必然发生”。
   */
  function fullReset(): void {
    if (client.value) {
      disconnect()
    }
    reset()
    connectionState.value = 'idle'
    connectionMessage.value = '未连接'
    lastCloseCode.value = undefined
    userStore.clearChannelBalances()
  }

  return {
    // state
    current,
    players,
    news,
    newsTotal,
    client,
    connectionState,
    connectionMessage,
    lastCloseCode,
    loading,
    lastError,
    alreadyInChannelId,
    activeEvent,
    lastAnnouncement,
    // getters
    inChannel,
    canTrade,
    memberRole,
    isSpectator,
    onlineCount,
    isMarketStalled,
    showInterruptionMask,
    interruptionText,
    rankingByEquity,
    rankingByBalance,
    // actions
    join,
    leave,
    fetchDetail,
    fetchPlayers,
    fetchNews,
    fetchMyAccount,
    connect,
    disconnect,
    pushNews,
    reset,
    fullReset,
  }
})

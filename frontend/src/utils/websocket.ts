/**
 * 文件路径: frontend/src/utils/websocket.ts
 * 用途: WebSocket 客户端 —— 自动重连、心跳、按消息类型分发、断线与行情中断提示。
 *
 * 对应后端
 * ------------------------------------------------------------------
 *   · 端点   /ws/game（Mode A 全局）、/ws/channel/{id}、/ws/director/{id}
 *   · 鉴权   `?token=<jwt>`（浏览器 WebSocket 不能自定义请求头，后端因此支持查询参数）
 *   · 信封   {type, channel_id, timestamp, data}，timestamp 是**毫秒**
 *   · 关闭码 见 @/types/ws（4001 认证失败 / 4003 无权限 / 4005 被踢 / 4009 被顶替 …）
 *
 * ⚠️ 本模块**刻意不 import request.ts**：request.ts 是 HTTP 层，
 *    WS 客户端不需要它（令牌直接从 storage 读）。若在这里 import，
 *    会让 request → ws 的依赖反转为 ws → request，将来 request 想用
 *    WS 的能力（如刷新成功后通知重连）就会形成循环依赖。
 *    需要协作时用本文件末尾的 reconnectAfterTokenRefresh（由 store 调用）。
 *
 * 【重连策略：为什么要按关闭码区别对待（这是本文件最重要的设计）】
 *   一刀切「断了就重连」会制造出比断线更难查的问题：
 *     · 4001（认证失败）：令牌已失效。无限重连 = 每几秒打一次后端登录校验，
 *       日志被刷爆，且用户永远停在「一直在连」的界面，看不到「请重新登录」。
 *     · 4005（被导演移出频道）：自动重连 → 立刻被再踢 → 再重连，
 *       形成重连风暴（后端 schemas/ws.py 特意与连接层的 4008/4009 区分开，
 *       就是为了让前端能做出这个判断）。
 *     · 4009（同一账号在别处登录，新连接顶掉旧的）：两个标签页会无限互踢。
 *   因此这些「终止性关闭码」一律**不再自动重连**，由调用方决定后续动作
 *   （跳登录页 / 提示已他处登录 / 显示被踢原因）。相反：
 *     · 1006 / 1001 / 1013（网络中断、服务重启、依赖熔断）→ 必须自动重连；
 *     · 4008（客户端消费太慢被重置）→ 重连（换新连接重新排队）。
 *
 * 【行情中断（需求点）】
 *   连接还在、但 tick 不再来，是交易界面最危险的假象（价格停住却看不出异常）。
 *   因此除「连接断开」外，还维护一个**数据静默看门狗**：
 *   超过 staleThresholdMs 没收到任何 tick/snapshot 就进入 'stalled' 状态，
 *   由调用方在行情区打出「行情中断」。恢复收到数据后立即解除。
 */

import { WS_TERMINAL_CLOSE_CODES } from '@/types/ws'
import type { WsDataOf, WsMessageType, WsServerMessage } from '@/types/ws'
import { getAccessToken } from '@/utils/storage'

// ===========================================================================
// 类型
// ===========================================================================
/** 连接状态（供 UI 显示） */
export type WsState =
  /** 从未连接 / 已主动关闭 */
  | 'idle'
  /** 正在建立连接 */
  | 'connecting'
  /** 已连接 */
  | 'open'
  /** 已断开，等待重连 */
  | 'reconnecting'
  /** 连接在，但行情数据静默（看门狗触发）——UI 应显示「行情中断」 */
  | 'stalled'
  /** 触达终止性关闭码，不会自动重连 */
  | 'closed'
  /** 不可恢复的失败（重连次数用尽） */
  | 'failed'

/** 状态变化事件 */
export interface WsStateEvent {
  state: WsState
  /** 面向玩家的说明（如「行情中断」「你已被导演移出频道」） */
  message: string
  /** 关闭码（仅 close 类事件有） */
  code?: number
  /** 已重试次数 */
  retryCount: number
}

/**
 * 消息处理器。
 *
 * 泛型参数 T 被**真正使用**了（payload 的类型随 T 收窄）——
 * 写成 `WsHandler<T>` 却不在函数体里用 T 会触发 TS6133（声明但未使用）。
 * 好处是订阅时能拿到精确的载荷类型：
 *   ws.on('tick', (payload) => payload.prices)   // payload 自动就是 WsPricesData
 */
export type WsHandler<T extends WsMessageType = WsMessageType> = (
  payload: WsDataOf<T>,
  message: WsServerMessage,
) => void

/** 状态监听器 */
export type WsStateListener = (event: WsStateEvent) => void

/** 构造参数 */
export interface WsClientOptions {
  /**
   * 端点路径，如 '/game'、'/channel/12'、'/director/12'。
   * 会拼到 wsBase 之后（wsBase 已含 /ws 前缀）。
   */
  path: string
  /**
   * 是否在连接时带上令牌。
   * 默认 true —— 三个端点都要求鉴权（后端 ws/deps.authenticate_ws）。
   */
  withToken?: boolean
  /** 心跳间隔（毫秒）。默认 25s；连接后会以后端 connected.heartbeat_interval_s 为准 */
  heartbeatMs?: number
  /** 心跳超时：发出 ping 后多久没等到 pong 就认为连接已死（毫秒） */
  pongTimeoutMs?: number
  /** 数据静默阈值：多久没收到 tick/snapshot 就判定「行情中断」（毫秒） */
  staleThresholdMs?: number
  /** 最大重连次数（用尽后进入 'failed'）；默认 12 次 */
  maxRetries?: number
  /** 首次重连延迟（毫秒），后续按指数退避 */
  baseRetryDelayMs?: number
  /** 重连延迟上限（毫秒） */
  maxRetryDelayMs?: number
  /** 是否启用调试日志 */
  debug?: boolean
}

// ===========================================================================
// 默认值
// ===========================================================================
/** tick 间隔是 500ms，5 秒（10 帧）都没动静才算异常，避免网络抖动就报警 */
const DEFAULT_STALE_THRESHOLD_MS = 5_000
const DEFAULT_HEARTBEAT_MS = 25_000
const DEFAULT_PONG_TIMEOUT_MS = 10_000
const DEFAULT_MAX_RETRIES = 12
const DEFAULT_BASE_RETRY_DELAY_MS = 1_000
const DEFAULT_MAX_RETRY_DELAY_MS = 30_000

/**
 * 行情帧是否属于**指定频道**（防“两套行情互相覆盖”）。
 *
 * ★★ 为什么需要它（这是一个真实缺陷留下的疤，2026-10-13）
 *
 *   现象：玩家在频道里，导演插针后界面上的价格在**插针价与 Mode A 椅定价之间来回跳**
 *        （如 6.48 ↔ 8.10，每 500ms 交替），K 线变成锯齿，持仓浮盈亏剧烈抖动。
 *
 *   根因：服务端曾把 `channel_id = 0` 的大厅行情帧 `broadcast_all` 给**所有房间**，
 *        而前端把 tick **一律**写进同一个 `prices` 表 —— 于是一条频道连接收到两套价。
 *        后端已同步修掉（`services/broadcast.broadcast_market` 改为只发 room 0），
 *        但**前端也必须守住自己这一层**：
 *          · 服务端可能因将来改动重新引入同类广播（如又加一个 broadcast_all）；
 *          · 一个“静默写进错误的表”的帧，比报错难查得多。
 *
 *   ★ 这是**客户端与连接自身频道的一致性检查**，与 `stores/channel.ts`
 *     处理 `player_update` 时“用闭包里的 channelId 而不是 payload.channel_id”同一条纪律：
 *     一条连接只认它自己的那个域。
 *
 * :param message           WS 信封（取 `channel_id`）
 * :param expectedChannelId  本连接所属频道（大厅 = GLOBAL_CHANNEL_ID = 0）
 * :return true = 属于本域（应该应用）；false = 别域的帧（丢弃）
 *
 * ⚠️ `channel_id` 缺失/非数字时**放行（fail-open）**：
 *    老后端/未来新端点可能不带该字段 —— 那种情况下丢帧会让行情彻底不动，
 *    比“可能多应用一帧”严重得多。宁可多画一帧，不可白屏。
 */
export function isMarketFrameForChannel(
  message: { channel_id?: number } | null | undefined,
  expectedChannelId: number,
): boolean {
  const cid = message?.channel_id
  if (typeof cid !== 'number' || !Number.isFinite(cid)) return true
  return cid === expectedChannelId
}

/**
 * 解析 WebSocket 基础地址（含 /ws 前缀）。
 *
 * 优先级：
 *   1) VITE_WS_BASE_URL（显式配置，生产常用完整域名）
 *   2) 由当前页面推导 —— 开发期这样最省事：ws://localhost:5173/ws 会经 Vite 代理
 *      转发到后端，与生产（同域）行为一致，一份代码两边都能跑。
 *      ⚠️ 注意协议要跟着页面走：https 页面下用 wss，否则浏览器会拦截混合内容。
 */
export function resolveWsBase(): string {
  const configured = import.meta.env.VITE_WS_BASE_URL
  if (configured) {
    // 去掉结尾斜杠，避免拼出 '//game'
    return configured.replace(/\/+$/, '')
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}/ws`
}

/** 生成带令牌的完整连接 URL（导出便于调试与单测） */
export function buildWsUrl(path: string, withToken = true): string {
  const base = resolveWsBase()
  // 统一 path 形状：既接受 'game' 也接受 '/game'
  const normalized = path.startsWith('/') ? path : `/${path}`
  const url = `${base}${normalized}`

  if (!withToken) {
    return url
  }
  const token = getAccessToken()
  if (!token) {
    return url
  }
  // token 需要 encodeURIComponent：JWT 虽只含 base64url 字符，但保险起见
  return `${url}?token=${encodeURIComponent(token)}`
}

// ===========================================================================
// WSClient
// ===========================================================================
export class WSClient {
  private readonly options: Required<Omit<WsClientOptions, 'path'>> & { path: string }

  private ws: WebSocket | null = null

  private state: WsState = 'idle'

  /** 是否由调用方主动关闭（主动关闭后不再重连） */
  private manualClosed = false

  private retryCount = 0

  private reconnectTimer: ReturnType<typeof setTimeout> | null = null

  private heartbeatTimer: ReturnType<typeof setInterval> | null = null

  /** 发出 ping 后等待 pong 的超时定时器 */
  private pongTimer: ReturnType<typeof setTimeout> | null = null

  /** 数据静默看门狗定时器 */
  private watchdogTimer: ReturnType<typeof setInterval> | null = null

  /** 最近一次收到行情数据的时间（毫秒） */
  private lastTickAt = 0

  /** 服务端告知的心跳间隔（秒），优先于本地默认值 */
  private serverHeartbeatMs: number | null = null

  /** 按类型分发的处理器 */
  private readonly handlers = new Map<string, Set<WsHandler>>()

  /** 全局处理器（无论什么类型都会调用，便于日志与调试） */
  private readonly globalHandlers = new Set<WsHandler>()

  /** 状态监听器 */
  private readonly stateListeners = new Set<WsStateListener>()

  /** 已告警过的未知消息类型（每个类型只告警一次，避免刷屏） */
  private readonly warnedUnknownTypes = new Set<string>()

  /** 浏览器在线状态（offline 时不重连，等 online 事件再连，省电且日志干净） */
  private browserOnline = true

  /**
   * 本条连接是否以**匿名身份**建立（连接时未带令牌）。
   *
   * ★ 为什么存在连接实例上而不是读 storage：
   *   身份是在**握手那一刻**固定的（URL 里带没带 token），
   *   之后用户登录/登出都不会改变**已有连接**的身份。
   *   若每次去读 storage，就会出现「登录后认为已认证、实际连接仍是匿名的」
   *   这种错位 —— 而它不会报错，只会表现为「收不到持仓/强平」（docs/09 那类静默失效）。
   *   store 据此判断「是否需要换一条连接」。
   */
  isAnonymous = true

  constructor(options: WsClientOptions) {
    this.options = {
      path: options.path,
      withToken: options.withToken ?? true,
      heartbeatMs: options.heartbeatMs ?? DEFAULT_HEARTBEAT_MS,
      pongTimeoutMs: options.pongTimeoutMs ?? DEFAULT_PONG_TIMEOUT_MS,
      staleThresholdMs: options.staleThresholdMs ?? DEFAULT_STALE_THRESHOLD_MS,
      maxRetries: options.maxRetries ?? DEFAULT_MAX_RETRIES,
      baseRetryDelayMs: options.baseRetryDelayMs ?? DEFAULT_BASE_RETRY_DELAY_MS,
      maxRetryDelayMs: options.maxRetryDelayMs ?? DEFAULT_MAX_RETRY_DELAY_MS,
      debug: options.debug ?? false,
    }

    // 网络恢复时立刻重连（而不是干等退避计时器）
    window.addEventListener('online', this.handleBrowserOnline)
    window.addEventListener('offline', this.handleBrowserOffline)
  }

  // -------------------------------------------------------------------------
  // 事件订阅
  // -------------------------------------------------------------------------
  /**
   * 订阅某类型的消息（载荷类型会根据 type 自动收窄）。
   *
   * :return 取消订阅函数（务必在组件 onUnmounted 里调用，否则会内存泄漏 +
   *         组件销毁后仍被回调，可能触发「响应式对象已失效」的报错）
   */
  on<T extends WsMessageType>(type: T, handler: WsHandler<T>): () => void {
    let set = this.handlers.get(type)
    if (!set) {
      set = new Set()
      this.handlers.set(type, set)
    }
    set.add(handler as WsHandler)

    return () => {
      const current = this.handlers.get(type)
      if (!current) return
      current.delete(handler as WsHandler)
      if (current.size === 0) {
        this.handlers.delete(type)
      }
    }
  }

  /** 订阅所有消息（日志/调试用） */
  onAny(handler: WsHandler): () => void {
    this.globalHandlers.add(handler)
    return () => {
      this.globalHandlers.delete(handler)
    }
  }

  /** 订阅连接状态变化 */
  onStateChange(listener: WsStateListener): () => void {
    this.stateListeners.add(listener)
    // 订阅时立刻推一次当前状态，避免调用方「漏掉」订阅前的状态
    listener(this.buildStateEvent())
    return () => {
      this.stateListeners.delete(listener)
    }
  }

  // -------------------------------------------------------------------------
  // 连接管理
  // -------------------------------------------------------------------------
  /** 建立连接（幂等：已连接/连接中时直接返回） */
  connect(): void {
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return
    }

    this.manualClosed = false
    this.clearReconnectTimer()
    this.setState('connecting')

    // ★ 在**建 URL 的那一刻**记录身份：reconnectNow() 会重新走一遍本函数，
    //   因此用户登录后重连能自动带上新令牌（而旧连接的 isAnonymous 保持不变）。
    const tokenForThisConnection = this.options.withToken ? getAccessToken() : null
    this.isAnonymous = !tokenForThisConnection

    const url = buildWsUrl(this.options.path, this.options.withToken)

    let socket: WebSocket
    try {
      socket = new WebSocket(url)
    } catch (error) {
      // 构造失败通常是 URL 非法（如配置写错），不会触发 onclose，必须自己兜底重试
      this.log('创建 WebSocket 失败', error)
      this.scheduleReconnect('连接创建失败')
      return
    }

    this.ws = socket

    // ---------------------------------------------------------------------
    // ★ 陈旧 socket 守卫（本轮修复 4009 的核心）
    //
    //   背景：本类的 socket 会被**主动替换**（reconnectNow / close），
    //   而 `ws.close()` 是**异步**的 —— 旧 socket 的 onopen/onmessage/onclose
    //   可能在“它已经被换掉”之后才到达。
    //
    //   不加守卫时会出两个真问题（都会导致**重复建连 → 后端 4009 互踢**）：
    //     ① 旧 socket 的 onclose 里写了 `this.ws = null` ——
    //        而此刻 this.ws 已经是**新 socket**，于是新连接被“抹掉引用”，
    //        后续 ping / 看门狗全部失效，状态机跟着错乱；
    //     ② 旧 socket 的 onclose 会走到 scheduleReconnect() →
    //        定时器到点又建**第三条**连接。
    //        而此刻第一条（新）已经携带着同样的令牌连上了 ——
    //        后端按 (channel_id, user_id) 去重 → 4009。
    //
    //   ⚠️ 为什么必须比较**实例**而不是 readyState：
    //     旧 socket 被 close 后 readyState 会经历 CLOSING → CLOSED，
    //     与“当前 socket 是否正常”没有对应关系，判定不了“这是谁的事件”。
    //   ⚠️ 早退里**不能**只 return 而不清理定时器：
    //     旧 socket 的句柄在替换时已由 reconnectNow() 显式停掉（见那里）。
    // ---------------------------------------------------------------------
    socket.onopen = () => {
      if (this.ws !== socket) return // 陈旧事件：该 socket 已被替换
      this.retryCount = 0
      this.lastTickAt = Date.now()
      this.setState('open')
      this.startHeartbeat()
      this.startWatchdog()
      this.log('连接已建立', url.replace(/token=[^&]+/, 'token=***'))
    }

    socket.onmessage = (event: MessageEvent<string>) => {
      if (this.ws !== socket) return // 陈旧事件：旧连接的消息一律丢弃
      this.handleMessage(event.data)
    }

    socket.onerror = () => {
      // onerror 之后必然跟一个 onclose，那里统一处理重连。
      // 这里只记日志 —— 若在此处也触发重连，会出现「一次断开连两次」。
      this.log('连接出错（随后会触发 close）')
    }

    socket.onclose = (event: CloseEvent) => {
      // ★ 关键：陈旧 socket 的 close 事件直接丢弃。
      //   否则会 null 掉新 socket 的引用、并多建一条连接（见上方长说明）。
      if (this.ws !== socket) {
        this.log('忽略陈旧连接的 close 事件', event.code)
        return
      }

      this.stopHeartbeat()
      this.stopWatchdog()
      this.ws = null

      if (this.manualClosed) {
        this.setState('idle', '连接已关闭')
        return
      }

      // 终止性关闭码：不再自动重连
      if (WS_TERMINAL_CLOSE_CODES.includes(event.code)) {
        this.setState('closed', this.describeClose(event), event.code)
        this.log('终止性关闭，停止重连', event.code, event.reason)
        return
      }

      this.scheduleReconnect(this.describeClose(event), event.code)
    }
  }

  /** 主动关闭（组件卸载、登出时调用）——之后不会再自动重连 */
  close(reason = '主动关闭'): void {
    this.manualClosed = true
    this.clearReconnectTimer()
    this.stopHeartbeat()
    this.stopWatchdog()

    if (this.ws) {
      // 1000 是正常关闭码，后端据此记 debug 级日志而不是错误
      this.ws.close(1000, reason)
      this.ws = null
    }
    this.setState('idle', '连接已关闭')
  }

  /** 强制重连（如令牌刷新成功后、用户点击「重新连接」） */
  reconnectNow(): void {
    this.retryCount = 0
    this.clearReconnectTimer()

    if (this.ws) {
      // ★ 顺序与清理都很重要（本轮修复 4009 相关）：
      //   1) 先把旧 socket 的**所有定时器**停掉 ——
      //      旧 socket 的 onclose 现在会被“陈旧守卫”丢弃，
      //      它不会再帮忙 stopHeartbeat / stopWatchdog，
      //      但心跳定时器仍活着，会拿**新** socket 发 ping（无害但脏）。
      //   2) 置 manualClosed = true 之后再 close —— 保证即便某些实现
      //      提前同步触发 onclose，也不会被当成“意外断开”去重连。
      //   3) this.ws = null 必须在 close() 之后 —— 先置 null 会让
      //      onclose 里的“陈旧守卫”提前命中，从而跳过必要的清理（幸好上一步已手动清了）。
      this.stopHeartbeat()
      this.stopWatchdog()
      this.manualClosed = true // 先让旧连接的 onclose 不要触发重连
      this.ws.close(1000, '手动重连')
      this.ws = null
    }
    this.connect()
  }

  /**
   * 释放资源（移除全局事件监听）——组件/应用卸载、切换客户端时调用。
   *
   * ★ **必须用 dispose() 而不是只 close()**（本轮修复 4009 的第二个根因）：
   *   构造函数里 `window.addEventListener('online'|'offline')` 注册了两个监听，
   *   而 close() **不会**移除它们。旧客户端被丢弃后监听仍在，
   *   于是浏览器一次「网络恢复」就会让**已被弃用**的客户端自己去 connect() ——
   *   此时新客户端早已用**同一令牌**连上了 → 后端按 (channel_id, user_id)
   *   去重 → 4009「该账号已在其它位置登录」。
   *   表现就是：只开了一个页面、什么都没做，却收到互踢提示。
   *
   * ⚠️ 这是“监听器泄漏”的典型形态：泄漏本身不报错，
   *    要等到某个全局事件触发时才以完全无关的报错形式暴露出来。
   */
  dispose(reason = '客户端销毁'): void {
    this.close(reason)
    this.handlers.clear()
    this.globalHandlers.clear()
    this.stateListeners.clear()
    window.removeEventListener('online', this.handleBrowserOnline)
    window.removeEventListener('offline', this.handleBrowserOffline)
  }

  // -------------------------------------------------------------------------
  // 发送
  // -------------------------------------------------------------------------
  /**
   * 发送消息。
   *
   * :return 是否成功入队（连接未就绪时返回 false 而**不抛异常**）
   *
   * 设计取舍：不做「离线消息队列」。
   *   本系统里 WS 是**单向推送**为主（后端 ws/game.py 明确说「只推不收交易指令」，
   *   下单一律走 REST），客户端只会发 ping / subscribe —— 这类消息过期即无意义，
   *   排队反而会在重连后一次性发出十几个过期 ping。
   */
  send(payload: Record<string, unknown>): boolean {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      this.log('连接未就绪，丢弃消息', payload)
      return false
    }
    try {
      this.ws.send(JSON.stringify(payload))
      return true
    } catch (error) {
      this.log('发送失败', error)
      return false
    }
  }

  /** 发送心跳（后端收到 ping 会回 pong） */
  ping(): boolean {
    return this.send({ type: 'ping' })
  }

  // -------------------------------------------------------------------------
  // 消息处理
  // -------------------------------------------------------------------------
  private handleMessage(raw: string): void {
    let message: WsServerMessage
    try {
      message = JSON.parse(raw) as WsServerMessage
    } catch {
      // 后端理论上只发 JSON；收到非 JSON 说明链路异常，记一笔但不影响连接
      this.log('收到非 JSON 消息，已忽略')
      return
    }

    const type = message?.type

    if (type === 'tick' || type === 'snapshot') {
      // 收到行情即视为「数据恢复」，解除 stalled
      this.lastTickAt = Date.now()
      if (this.state === 'stalled') {
        this.setState('open', '行情已恢复')
      }
    }

    if (type === 'connected') {
      // 用服务端给的心跳间隔覆盖本地默认值，两端节奏一致
      const data = (message as { data?: { heartbeat_interval_s?: number } }).data
      const seconds = data?.heartbeat_interval_s
      if (typeof seconds === 'number' && seconds > 0) {
        this.serverHeartbeatMs = seconds * 1000
        // 重启心跳定时器以应用新间隔
        this.startHeartbeat()
      }
    }

    if (type === 'pong') {
      this.clearPongTimer()
    }

    // ---- 分发 ----
    if (typeof type === 'string') {
      const set = this.handlers.get(type)
      if (set) {
        // 复制一份再遍历：处理器里可能调用 off()（取消订阅），
        // 直接遍历原 Set 会在迭代中修改集合，行为不确定。
        for (const handler of Array.from(set)) {
          this.safeInvoke(handler, message, type)
        }
      } else if (!this.warnedUnknownTypes.has(type)) {
        // 后端会做增量扩展（schemas/ws.py 明确说「客户端不认识时忽略即可」），
        // 因此这里的告警**每个类型只打一次**，避免未知类型刷爆控制台。
        this.warnedUnknownTypes.add(type)
        this.log(`未订阅的消息类型：${type}（已忽略；如需处理请用 on('${type}', ...) 订阅）`)
      }
    }

    for (const handler of Array.from(this.globalHandlers)) {
      this.safeInvoke(handler, message, String(type))
    }
  }

  /**
   * 调用处理器并隔离异常。
   *
   * ★ 必须隔离：某个业务处理器抛异常不应影响其它处理器，
   *   更不该让 WebSocket 的 onmessage 崩掉（浏览器会打未处理异常）。
   */
  private safeInvoke(handler: WsHandler, message: WsServerMessage, type: string): void {
    try {
      // 载荷类型在此处收窄为联合（各订阅点在 on() 时已按 T 精确过）
      handler((message as { data: WsDataOf<WsMessageType> }).data, message)
    } catch (error) {
      // eslint-disable-next-line no-console
      console.error(`[ws] 处理 ${type} 消息时出错：`, error)
    }
  }

  // -------------------------------------------------------------------------
  // 心跳
  // -------------------------------------------------------------------------
  private startHeartbeat(): void {
    this.stopHeartbeat()
    const interval = this.serverHeartbeatMs ?? this.options.heartbeatMs
    this.heartbeatTimer = setInterval(() => {
      const sent = this.ping()
      if (!sent) return
      // 发出 ping 后启动超时：超时未收到 pong 说明连接是「假活」，
      // 主动关掉它让 onclose 走重连流程（比干等到浏览器判定死连接快得多）。
      this.clearPongTimer()
      this.pongTimer = setTimeout(() => {
        this.log('心跳超时（未收到 pong），主动断开以触发重连')
        // 4000 是应用自定义区间里的通用码；此处仅用于本地触发关闭
        this.ws?.close(4000, '心跳超时')
      }, this.options.pongTimeoutMs)
    }, interval)
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer) {
      clearInterval(this.heartbeatTimer)
      this.heartbeatTimer = null
    }
    this.clearPongTimer()
  }

  private clearPongTimer(): void {
    if (this.pongTimer) {
      clearTimeout(this.pongTimer)
      this.pongTimer = null
    }
  }

  // -------------------------------------------------------------------------
  // 数据静默看门狗（「行情中断」）
  // -------------------------------------------------------------------------
  private startWatchdog(): void {
    this.stopWatchdog()
    // 检查频率取阈值的一半：既能及时报警，又不会太频繁
    const interval = Math.max(1_000, Math.floor(this.options.staleThresholdMs / 2))
    this.watchdogTimer = setInterval(() => {
      if (this.state !== 'open') return
      const silence = Date.now() - this.lastTickAt
      if (silence >= this.options.staleThresholdMs) {
        this.setState('stalled', '行情中断')
      }
    }, interval)
  }

  private stopWatchdog(): void {
    if (this.watchdogTimer) {
      clearInterval(this.watchdogTimer)
      this.watchdogTimer = null
    }
  }

  // -------------------------------------------------------------------------
  // 重连（指数退避 + 抖动）
  // -------------------------------------------------------------------------
  private scheduleReconnect(reason: string, code?: number): void {
    // 浏览器离线时不重连：等 online 事件（此时重连必然失败，只会白刷日志）
    if (!this.browserOnline) {
      this.setState('reconnecting', '网络已断开，等待网络恢复')
      return
    }

    if (this.retryCount >= this.options.maxRetries) {
      this.setState('failed', `连接失败（已重试 ${this.retryCount} 次），请刷新页面`)
      return
    }

    this.retryCount += 1

    // 指数退避 + 抖动：
    //   没有抖动时，多个客户端会在同一毫秒一起重连（惊群），
    //   后端刚起来就会被瞬间打满。
    const exponential = this.options.baseRetryDelayMs * Math.pow(1.7, this.retryCount - 1)
    const capped = Math.min(exponential, this.options.maxRetryDelayMs)
    const jitter = capped * (0.8 + Math.random() * 0.4) // ±20%
    const delay = Math.round(jitter)

    this.setState('reconnecting', `${reason}，${Math.round(delay / 1000)} 秒后重连…`, code)

    this.clearReconnectTimer()
    this.reconnectTimer = setTimeout(() => {
      this.log(`第 ${this.retryCount} 次重连`)
      this.connect()
    }, delay)
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  // -------------------------------------------------------------------------
  // 浏览器网络状态
  // -------------------------------------------------------------------------
  private readonly handleBrowserOnline = (): void => {
    this.browserOnline = true
    this.log('网络已恢复')
    // 立刻重连，不等退避计时器
    if (this.state === 'reconnecting' || this.state === 'failed') {
      this.retryCount = 0
      this.clearReconnectTimer()
      this.connect()
    }
  }

  private readonly handleBrowserOffline = (): void => {
    this.browserOnline = false
    this.log('网络已断开')
    this.setState('reconnecting', '网络已断开，等待网络恢复')
  }

  // -------------------------------------------------------------------------
  // 状态
  // -------------------------------------------------------------------------
  private setState(state: WsState, message = '', code?: number): void {
    this.state = state
    const event = this.buildStateEvent(message, code)
    for (const listener of Array.from(this.stateListeners)) {
      try {
        listener(event)
      } catch (error) {
        // eslint-disable-next-line no-console
        console.error('[ws] 状态监听器出错：', error)
      }
    }
  }

  private buildStateEvent(message = '', code?: number): WsStateEvent {
    return {
      state: this.state,
      message: message || this.describeState(this.state),
      code,
      retryCount: this.retryCount,
    }
  }

  private describeState(state: WsState): string {
    switch (state) {
      case 'idle':
        return '未连接'
      case 'connecting':
        return '正在连接…'
      case 'open':
        return '已连接'
      case 'reconnecting':
        return '连接已断开，正在重连…'
      case 'stalled':
        // 需求指定的文案
        return '行情中断'
      case 'closed':
        return '连接已关闭'
      case 'failed':
        return '连接失败'
      default:
        return ''
    }
  }

  /** 把关闭码翻成玩家能看懂的话（优先用本地文案表，回退到后端 reason） */
  private describeClose(event: CloseEvent): string {
    const known = CLOSE_CODE_MESSAGES[event.code]
    if (known) return known
    if (event.reason) return event.reason
    return '连接已断开'
  }

  // -------------------------------------------------------------------------
  // 只读访问
  // -------------------------------------------------------------------------
  get currentState(): WsState {
    return this.state
  }

  get isConnected(): boolean {
    return this.state === 'open' || this.state === 'stalled'
  }

  /** 是否处于「看起来连着、其实没数据」的危险状态（UI 应显示行情中断） */
  get isStalled(): boolean {
    return this.state === 'stalled'
  }

  /** 距离上次收到行情数据的毫秒数（用于调试面板） */
  get silenceMs(): number {
    return this.lastTickAt === 0 ? 0 : Date.now() - this.lastTickAt
  }

  private log(...args: unknown[]): void {
    if (this.options.debug) {
      // eslint-disable-next-line no-console
      console.debug(`[ws ${this.options.path}]`, ...args)
    }
  }
}

// ===========================================================================
// 关闭码文案（与后端 schemas/ws.py 的常量对应）
// ===========================================================================
/**
 * 关闭码 → 文案。
 *
 * 为什么不复用 @/types/ws 的 WS_CLOSE_MESSAGES：
 *   那边是「协议字典」，会被 UI 组件直接引用；这里是「客户端展示文案」，
 *   两者用途不同（例如 4000 是本地心跳超时用的，不属于协议约定）。
 *   为避免两份表漂移，这里**只补充**协议表里没有的码，其余复用。
 */
const CLOSE_CODE_MESSAGES: Record<number, string> = {
  1000: '连接已关闭',
  1001: '服务正在重启，稍后自动重连…',
  // 1006 是浏览器在「异常断开」时给的码（没有握手关闭帧），最常见的就是断网/弱网
  1006: '与服务器的连接中断，正在重连…',
  1013: '服务暂不可用，正在重连…',
  4000: '心跳超时，正在重连…',
  4001: '登录已失效，请重新登录',
  4003: '没有访问该频道的权限',
  4004: '频道不存在或已结束',
  4005: '你已被导演移出频道',
  4008: '网络较慢，连接已重置，正在重连…',
  4009: '该账号已在其它位置登录',
}

// ===========================================================================
// 与 request.ts 的协作：刷新令牌后重连
// ===========================================================================
/**
 * 处理「令牌刷新后重连」。
 *
 * 为什么需要：WS 的连接参数里带的是**建立连接那一刻**的令牌。
 * 令牌过期后即使 HTTP 侧已经刷新成功，WS 也不会自动换新令牌 ——
 * 它会一直用一个旧令牌连着（直到后端踢它，或它自己断）。
 * 因此 store 在刷新成功后应调用本函数，让活跃的 WS 用新令牌重连一次。
 *
 * :param clients 需要处理的客户端列表（由调用方维护，如 pinia store 里的实例）
 */
export function reconnectAfterTokenRefresh(clients: WSClient[]): void {
  for (const client of clients) {
    if (client.currentState === 'reconnecting' || client.currentState === 'failed') {
      client.reconnectNow()
    }
  }
}

export default WSClient

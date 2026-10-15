// @ts-nocheck —— 测试替身，不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-stub-ws-recorder.ts
 * 用途: 测试替身 —— `@/utils/websocket` 的「**记录并回放**」实现。
 *
 * ★★ 为什么需要它（而不是用现有的 test-stub-websocket.ts）
 *   现有的空实现把 `on()` 变成 no-op —— 那适合「只关心组件挂载后 DOM」的测试。
 *   但本轮要验的恰恰是**消息处理器的接线**：
 *     「一条频道连接收到 `channel_id = 0` 的大厅行情帧时，会不会写进 prices？」
 *   这个判断写在 `ws.on('tick', (payload, message) => ...)` 的处理器里，
 *   用空实现就永远测不到（处理器根本没被注册过）。
 *
 *   于是本替身把处理器**记录下来**，测试可以拿任意信封手动投递，
 *   从而精确复现「同一个客户端收到两套行情」这个真实缺陷。
 *
 * ★ 替身范围：只把「建连接」变成空操作 + 记录处理器。
 *   所有业务逻辑（store 的 ingestPrices / 域过滤 / K 线分桶）仍然是真实代码。
 *
 * ★★ `isMarketFrameForChannel` **必须是真实现**（从真实模块再导出）：
 *   它是本轮的修复本体，用替身测替身等于没测。
 *   注意路径用**相对路径**（`../src/utils/websocket`）——
 *   esbuild 的 alias 只作用于 `@/utils/websocket` 这个说明符，
 *   相对路径会解析到真实文件，不会被本替身自己替换（否则就成自引用死循环）。
 */

// ★ 真实现，直接再导出（见上方说明）
export { isMarketFrameForChannel } from '../src/utils/websocket'

/** 与产品同名，避免调用方 switch 落到未知分支 */
export type WsState = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'stalled' | 'closed' | 'failed'

export interface WsStateEvent {
  state: WsState
  message: string
  code?: number
}

export interface WsClientOptions {
  path: string
  withToken?: boolean
  staleThresholdMs?: number
  debug?: boolean
}

type Handler = (payload: unknown, message: unknown) => void

/** 记录一次「谁在哪个路径上订阅了什么」 */
export interface SubscriptionRecord {
  path: string
  type: string
}

export class WSClient {
  /** 全部被创建过的客户端（按创建顺序），测试据此拿“最近那条连接” */
  static instances: WSClient[] = []
  static subscriptions: SubscriptionRecord[] = []

  static reset(): void {
    WSClient.instances = []
    WSClient.subscriptions = []
  }

  /** 最近创建的那条连接 */
  static latest(): WSClient {
    const last = WSClient.instances[WSClient.instances.length - 1]
    if (!last) throw new Error('没有任何 WSClient 实例')
    return last
  }

  readonly options: WsClientOptions
  readonly handlers = new Map<string, Set<Handler>>()
  readonly stateHandlers: Array<(event: WsStateEvent) => void> = []
  connected = false
  disposed = false
  isAnonymous = false

  constructor(options: WsClientOptions) {
    this.options = options
    WSClient.instances.push(this)
  }

  connect(): void {
    this.connected = true
  }

  close(_reason?: string): void {
    this.connected = false
  }

  dispose(_reason?: string): void {
    this.disposed = true
    this.connected = false
  }

  reconnectNow(): void {
    this.connected = true
  }

  send(_data: unknown): boolean {
    return true
  }

  on(type: string, handler: Handler): () => void {
    let set = this.handlers.get(type)
    if (!set) {
      set = new Set()
      this.handlers.set(type, set)
    }
    set.add(handler)
    WSClient.subscriptions.push({ path: this.options.path, type })
    return () => this.off(type, handler)
  }

  off(type: string, handler: Handler): void {
    this.handlers.get(type)?.delete(handler)
  }

  onStateChange(handler: (event: WsStateEvent) => void): void {
    this.stateHandlers.push(handler)
  }

  // =========================================================================
  // 测试辅助：投递一条服务端消息
  // =========================================================================
  /**
   * 把一条消息投递给所有订阅者（与真实 WSClient 的分发语义一致）。
   *
   * :param type     消息类型（tick / snapshot / ...）
   * :param payload  载荷（信封里的 data）
   * :param message  信封（含 channel_id 与 timestamp）——
   *                 ★ 本轮缺陷的关键就在这个参数上，所以必须能自由构造。
   */
  emit(type: string, payload: unknown, message: Record<string, unknown>): number {
    const set = this.handlers.get(type)
    if (!set) return 0
    let delivered = 0
    for (const handler of Array.from(set)) {
      handler(payload, { type, channel_id: 0, timestamp: 0, ...message })
      delivered += 1
    }
    return delivered
  }

  /** 某类型注册了几个处理器（用于断言“接线真的接上了”） */
  handlerCount(type: string): number {
    return this.handlers.get(type)?.size ?? 0
  }
}

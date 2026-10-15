/**
 * 文件路径: frontend/scripts/test-stub-websocket.ts
 * 用途: 测试替身 —— `@/utils/websocket` 的**空实现**（P1 移动端测试专用）。
 *
 * ★★ 为什么需要它
 *   把真实的 `Home.vue` 挂起来时，它会调 `gameStore.connect()` → 真实的
 *   `WSClient.connect()` → `new WebSocket(url)`。
 *   在 Node 里 WebSocket 是**全局可用**的（Node 22+），于是它会真的去连一个
 *   不存在的地址 → 异步 onerror/onclose → 触发**重连定时器**。
 *   后果有两个，都是测试环境问题（不是产品问题）：
 *     · 测试进程里留着未清理的定时器（可能让进程挂住、或在断言之后再报错）；
 *     · 一堆异步噪音掩盖真正的失败。
 *
 * ★ 替身范围很小：只把「建连接」这件事变成空操作。
 *   所有**业务逻辑**（store 的 ingestPrices / 断线语义 / 强平分发……）
 *   仍然是被真实代码调用的 —— 只是没有真实网络。
 *
 * ⚠️ 这是**测试替身**，不是产品代码；产品仍用 utils/websocket.ts。
 *    真实 WS 行为由 `npm run test:ws`（专门的测试）覆盖。
 *
 * ★★ 【必读】本文件是 `@/utils/websocket` 的**影子模块**，必须与真模块的
 *   `export` 面**保持同步**——否则凡是“导入真模块的其他导出 + 同时把连接换成
 *   空实现”的测试会在**构建期**直接报：
 *     `No matching export in "scripts/test-stub-websocket.ts" for import "xxx"`
 *   （2026-10-13 真实发生：真模块新增了 `isMarketFrameForChannel`，
 *     而 stores/game.ts 与 stores/channel.ts 都 import 了它 → mobile-p1 等测试全红）。
 *   好在它**报的是构建错误而非静默失效**（docs/09 的“静默失效”反面样本）：
 *   一旦有人给真模块加导出，相关测试会立刻红，而不是默默放过。
 */

// ★ 再导出真实现（本函数是**纯判定**，与“建连接”无关，替身没有必要重写它）。
//   ⚠️ 用**相对路径**：esbuild 的 alias 只作用于 `@/utils/websocket` 这个说明符，
//      相对路径会解析到真文件，不会被本替身自己替换（否则成自引用死循环）。
export { isMarketFrameForChannel } from '../src/utils/websocket'

/** 连接状态（与产品同名字面量，避免调用方 switch 落到未知分支） */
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

/** 空实现的客户端：接口与产品一致，行为全是 no-op */
export class WSClient {
  readonly options: WsClientOptions

  constructor(options: WsClientOptions) {
    this.options = options
  }

  connect(): void {
    // 不建连接：测试不关心网络，只关心“组件挂载后 DOM 变成什么样”
  }

  close(_reason?: string): void {}
  dispose(_reason?: string): void {}
  reconnectNow(): void {}
  send(_data: unknown): boolean {
    return false
  }
  on(_type: string, _handler: unknown): void {}
  off(_type: string, _handler: unknown): void {}
  onStateChange(_listener: (event: WsStateEvent) => void): void {}
}

export function resolveWsBase(): string {
  return 'ws://localhost:8000'
}

export function buildWsUrl(path: string): string {
  return `ws://localhost:8000/ws${path}`
}

export function reconnectAfterTokenRefresh(_clients: WSClient[]): void {}

export default WSClient

#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/test-ws-4009.mjs
 * 用途: WebSocket 客户端的 4009 回归测试（同页面重复建连）。
 *
 * 为什么需要这个脚本（而不是 vitest 单测）
 * ------------------------------------------------------------------
 *   本项目**没有前端测试框架**（package.json 里没有 vitest/jest），
 *   为了一次修复去引入一整套测试依赖并不划算。
 *   而 vite 本来就带 esbuild，于是这里：
 *     1) 用 esbuild 把 `src/utils/websocket.ts` 打成一份 ESM；
 *     2) 注入**伪造的** WebSocket / window / localStorage；
 *     3) 用 Node 内置的 node:test 跑断言。
 *   零新增依赖，且测的是**真实源码**（不是复制粘贴的影子实现）。
 *
 * 背景：4009 是怎么来的
 * ------------------------------------------------------------------
 *   后端 `manager.connect()` 按 (channel_id, user_id) 去重，
 *   同一身份的第二条连接会把第一条顶掉并回 4009
 *   「该账号已在其它位置登录」。所以**前端只要多建一条连接**，
 *   玩家就会看到这个提示 —— 哪怕他只开了一个页面。
 *
 *   真实原因有两个，都在本文件里被钉住：
 *     A) `reconnectNow()` 里旧 socket 的 close 是**异步**的，
 *        它的 onclose 迟到时：
 *          · 会把 `this.ws`（此刻已是新 socket）置空；
 *          · manualClosed 已被新 connect() 重置为 false，
 *            于是走到 scheduleReconnect() → 又建**第三条**连接。
 *     B) `dispose()` 从未被调用 → 每个被弃用的客户端都遗留
 *        window 的 online/offline 监听 → 浏览器一次「网络恢复」
 *        就会让旧客户端自己去 connect()。
 *
 * 用法
 * ------------------------------------------------------------------
 *   npm run test:ws        （见 package.json）
 *   退出码 0 = 通过；1 = 有失败
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(HERE, '..')

// ---------------------------------------------------------------------------
// 1) 伪造宿主环境（必须在导入被测模块**之前**准备好）
// ---------------------------------------------------------------------------

/** 伪造的 WebSocket：可手动控制 open/close 时机 */
class FakeWebSocket {
  static instances = []
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3

  constructor(url) {
    this.url = url
    this.readyState = FakeWebSocket.CONNECTING
    this.sent = []
    this.onopen = null
    this.onmessage = null
    this.onerror = null
    this.onclose = null
    FakeWebSocket.instances.push(this)
  }

  send(data) {
    this.sent.push(data)
  }

  /**
   * ★ 刻意**不同步**触发 onclose —— 真实浏览器里 close() 之后
   *   关闭握手是异步的，onclose 会晚一拍到达。
   *   本次修复的整个问题就出在「迟到的那一拍」上，
   *   所以伪造实现绝不能"贴心"地同步回调（那会把 bug 藏起来）。
   */
  close(code = 1000, reason = '') {
    this.readyState = FakeWebSocket.CLOSING
    this._pendingClose = { code, reason }
  }

  // ---- 测试辅助 ----
  _open() {
    this.readyState = FakeWebSocket.OPEN
    this.onopen?.({})
  }

  /** 投递「迟到的」close 事件 */
  _deliverClose(code = 1000, reason = '') {
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code, reason })
  }

  static reset() {
    FakeWebSocket.instances = []
  }

  static get count() {
    return FakeWebSocket.instances.length
  }
}

/** 伪造 window：记录监听器数量，便于断言 dispose 是否真的移除了 */
function createFakeWindow() {
  const listeners = new Map()
  return {
    location: { protocol: 'http:', host: 'localhost:5173' },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(handler)
    },
    removeEventListener(type, handler) {
      listeners.get(type)?.delete(handler)
    },
    listenerCount(type) {
      return listeners.get(type)?.size ?? 0
    },
    dispatch(type) {
      for (const handler of Array.from(listeners.get(type) ?? [])) handler({ type })
    },
  }
}

/** 伪造 localStorage（getAccessToken 会读它） */
function createFakeStorage() {
  const map = new Map()
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => map.set(key, String(value)),
    removeItem: (key) => map.delete(key),
    clear: () => map.clear(),
    key: (index) => Array.from(map.keys())[index] ?? null,
    get length() {
      return map.size
    },
  }
}

// ---------------------------------------------------------------------------
// 2) 用 esbuild 打包被测源码
// ---------------------------------------------------------------------------
const esbuild = await import('esbuild')

const build = await esbuild.build({
  entryPoints: [join(ROOT, 'src/utils/websocket.ts')],
  bundle: true,
  format: 'esm',
  platform: 'node',
  target: 'node18',
  write: false,
  // 把 `@/xxx` 别名指到 src（与 vite.config.ts 的 alias 一致）
  alias: { '@': join(ROOT, 'src') },
  // import.meta.env.VITE_WS_BASE_URL：留空 → 走 window.location 推导分支
  define: {
    'import.meta.env.VITE_WS_BASE_URL': 'undefined',
    'import.meta.env.DEV': 'false',
  },
  logLevel: 'silent',
})

const tmp = mkdtempSync(join(tmpdir(), 'jf-ws-test-'))
const bundlePath = join(tmp, 'websocket.bundle.mjs')
writeFileSync(bundlePath, build.outputFiles[0].text, 'utf8')

// 注入伪造环境（模块内的 `window` / `WebSocket` 都是运行时读取）
const fakeWindow = createFakeWindow()
const fakeStorage = createFakeStorage()
globalThis.window = fakeWindow
globalThis.WebSocket = FakeWebSocket
globalThis.localStorage = fakeStorage

const { WSClient } = await import(pathToFileURL(bundlePath).href)

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** 建一个测试用客户端（退避时间调到很小，让测试秒级结束） */
function makeClient() {
  return new WSClient({
    path: '/game',
    withToken: false, // 不读令牌，专注连接生命周期
    baseRetryDelayMs: 20,
    maxRetryDelayMs: 40,
    heartbeatMs: 10_000,
    staleThresholdMs: 10_000,
    debug: false,
  })
}

// ---------------------------------------------------------------------------
// 3) 测试
// ---------------------------------------------------------------------------

test('① connect() 幂等：重复调用不会多建连接', () => {
  FakeWebSocket.reset()
  const client = makeClient()
  client.connect()
  assert.equal(FakeWebSocket.count, 1, '第一次 connect 应建 1 条')

  client.connect()
  client.connect()
  assert.equal(FakeWebSocket.count, 1, '重复 connect 不应多建连接')

  client.dispose()
})

test('② reconnectNow()：旧 socket 的迟到 onclose 不得产生第三条连接（4009 核心）', async () => {
  FakeWebSocket.reset()
  const client = makeClient()

  const states = []
  client.onStateChange((event) => states.push(event.state))

  client.connect()
  const first = FakeWebSocket.instances[0]
  first._open()
  assert.equal(states.at(-1), 'open')

  // 身份变化（登录/登出）→ 重建
  client.reconnectNow()
  assert.equal(FakeWebSocket.count, 2, 'reconnectNow 应建新连接')

  const second = FakeWebSocket.instances[1]
  second._open()

  // ★★ 关键一步：投递旧 socket **迟到**的 close 事件。
  //
  //   修复前：它会 (a) 把 this.ws（此时指向新 socket）置空，
  //           (b) 因为 manualClosed 已被 connect() 重置为 false，
  //               走到 scheduleReconnect → 定时器到点又建一条。
  first._deliverClose(1000, '手动重连')

  // 等到超过退避时间，确认没有第三条连接冒出来
  await sleep(160)
  assert.equal(
    FakeWebSocket.count,
    2,
    `旧 socket 的 onclose 触发了额外重连 → 会出现两条同身份连接 → 后端 4009（实际 ${FakeWebSocket.count} 条）`,
  )

  // 状态也不该被旧事件改坏（修复前会变成 reconnecting）
  assert.equal(
    states.includes('reconnecting'),
    false,
    `旧 socket 的 close 不应让状态进入重连：${states.join(' → ')}`,
  )
  assert.equal(states.at(-1), 'open', `最终状态应为 open，实际 ${states.at(-1)}`)

  client.dispose()
})

test('③ 陈旧 socket 的 onopen / onmessage 同样被忽略', async () => {
  FakeWebSocket.reset()
  const client = makeClient()

  const states = []
  client.onStateChange((event) => states.push(event.state))

  client.connect()
  const first = FakeWebSocket.instances[0]
  // 先不 open，直接重建（模拟"连接中"就被替换）
  client.reconnectNow()
  const second = FakeWebSocket.instances[1]
  second._open()

  // 旧 socket 现在才 open —— 不能把状态改回 open 之外的任何东西，
  // 也不能启动第二套心跳/看门狗
  first._open()
  await sleep(20)

  assert.equal(states.at(-1), 'open', `旧 socket 的 onopen 不应影响状态：${states.join(' → ')}`)

  client.dispose()
})

test('④ dispose() 必须移除 window 监听：网络恢复不再触发旧客户端重连', async () => {
  FakeWebSocket.reset()
  const client = makeClient()

  client.connect()
  const socket = FakeWebSocket.instances[0]
  socket._open()

  // 断网 → 进入重连等待状态
  socket._deliverClose(1006, '网络中断')
  assert.equal(fakeWindow.listenerCount('online'), 1, '连接期间应有 online 监听')

  // 丢弃该客户端
  client.dispose()
  assert.equal(fakeWindow.listenerCount('online'), 0, 'dispose 必须移除 online 监听')
  assert.equal(fakeWindow.listenerCount('offline'), 0, 'dispose 必须移除 offline 监听')

  const before = FakeWebSocket.count
  fakeWindow.dispatch('online') // 浏览器网络恢复
  await sleep(160)

  assert.equal(
    FakeWebSocket.count,
    before,
    '被弃用的客户端在"网络恢复"时又建了连接 → 同身份两条连接 → 4009',
  )
})

test('⑤ 静态检查：store 必须用 dispose 拆连接（而不是只 close）', () => {
  // ⚠️ 这是**源码级**检查，理由是行为测试覆盖不到 store：
  //    要跑 stores/game.ts 就得拉起 pinia 与整个 store 依赖树。
  //    而这里的疏漏恰恰是真实 bug 的来源（dispose 从未被调用），
  //    用一条静态断言把它钉住，成本远低于搭一套 store 测试环境。
  const game = readFileSync(join(ROOT, 'src/stores/game.ts'), 'utf8')

  assert.match(game, /teardownClient\(/, 'game store 应通过 teardownClient 收敛拆连接逻辑')
  assert.match(game, /\.dispose\(/, 'teardownClient 必须调用 dispose（移除 window 监听）')
  assert.doesNotMatch(
    game,
    /client\.value\?\.close\(/,
    '不要直接 close()：那样会遗留 online/offline 监听 → 旧客户端自己重连 → 4009',
  )

  const channel = readFileSync(join(ROOT, 'src/stores/channel.ts'), 'utf8')
  assert.match(channel, /client\.value\?\.dispose\(/, 'channel store 同样必须用 dispose')
})

test('⑥ 静态检查：陈旧 socket 守卫必须存在于三个事件里', () => {
  const source = readFileSync(join(ROOT, 'src/utils/websocket.ts'), 'utf8')
  const guards = source.match(/if \(this\.ws !== socket\)/g) ?? []
  assert.ok(
    guards.length >= 3,
    `onopen / onmessage / onclose 都应带陈旧守卫，实际只找到 ${guards.length} 处`,
  )
})

// 清理临时目录（进程退出时）
process.on('exit', () => {
  try {
    rmSync(tmp, { recursive: true, force: true })
  } catch {
    /* 清理失败不影响测试结论 */
  }
})

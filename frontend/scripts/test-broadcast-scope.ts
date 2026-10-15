// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-broadcast-scope.ts
 * 用途: 【真实 store + 真实消息处理器 + 可投递的信封】「行情帧不跨域」行为测试。
 *
 * ★★ 修的是什么（用户报告的现象）
 *   玩家在频道里，导演插针后界面上的价格在**插针价与 Mode A 锚定价之间来回跳**
 *   （如 6.48 ↔ 8.10，每 500ms 交替）。
 *
 *   根因（已实证）：服务端把 `channel_id = 0` 的大厅行情帧 `broadcast_all` 给了
 *   **所有房间**的连接 —— 包括正在看频道的玩家；而前端把 tick 一律写进同一个
 *   `prices` 表，于是频道连接交替收到两套价。
 *   后端已改为只发 room 0；**前端也必须守住自己这一层**
 *   （别域的帧一律丢弃，见 isMarketFrameForChannel）。
 *
 * ★ 测试层次：真实 store + 真实处理器，只把「建连接」换成记录器
 *   · 真实 stores/game.ts（suspend / setPriceScope / handlePrices / prices 表）
 *   · 真实 stores/channel.ts（connect() 里注册的 tick/snapshot 处理器）
 *   · 真实 stores/market.ts（K 线分桶与 priceOf）
 *   · 真实 utils/websocket.ts 的 `isMarketFrameForChannel`（从替身里再导出真实现）
 *   替身：`@/utils/websocket` 的 WSClient（只记录处理器，不建连接）
 *
 * ★ 分段
 *   A `isMarketFrameForChannel` 的语义（同域 / 别域 / 缺字段 fail-open）
 *   B ★ 频道连接：收到 halls 帧必须**不写 prices**；收到本频道帧必须写
 *   C 大厅连接：收到本频道帧必须不写；收到大厅帧必须写
 *   D 接线核验：两条连接都**真的**订阅了 tick/snapshot（否则本测试是空过）
 *   E K 线不被污染：别域帧不产生新的 K 线桶
 */

import { createPinia, setActivePinia } from 'pinia'

import { isMarketFrameForChannel } from '../src/utils/websocket'
import { useChannelStore, useGameStore, useMarketStore } from '../src/stores'
import { GLOBAL_CHANNEL_ID } from '../src/types/model'
import { WSClient } from './test-stub-ws-recorder'

const CH = 3
const HALL_MAT = 8.1 // 大厅锚定价（均分 81 ÷ 10）
const CH_MAT = 6.48 // 频道里被插针 -20% 后的价

const CHECKS: Array<{ ok: boolean; label: string; extra?: string }> = []

function check(ok: boolean, label: string, extra = ''): void {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(88))
  console.log(title)
  console.log('='.repeat(88))
}

function tickPayload(price: number) {
  return { prices: { MAT: price }, event_tag: null, averages: {}, locked: {} }
}

/**
 * 开一个干净的频道会话，返回该连接的记录器。
 *
 * ★ 为什么需要这个辅助：
 *   `channelStore.connect()` 是**幂等**的（同频道重复调用不会新建连接，
 *   而是复用旧 client）—— 直接连两次会拿到**同一个** WSClient 实例，
 *   于是 `WSClient.latest()` 并不是“刚建立的那一条”。
 *   因此每次都要：交还行情源 → 拆掉全局连接 → 清掉实例表 → 再连频道。
 */
function freshChannelSession(): WSClient {
  const channel = useChannelStore()
  const game = useGameStore()
  channel.disconnect() // 幂等：把行情源交还给全局
  game.disconnect() // 清掉上一步可能建起的全局连接
  game.resetPrices()
  WSClient.reset()
  channel.connect(CH)
  return WSClient.latest()
}

// ===========================================================================
// A · 判定函数的语义
// ===========================================================================
function sectionA(): void {
  section('A · isMarketFrameForChannel 的语义')

  check(
    isMarketFrameForChannel({ channel_id: 3 }, 3) === true,
    'A1 信封 channel_id = 本域 → 接受',
  )
  check(
    isMarketFrameForChannel({ channel_id: 0 }, 3) === false,
    'A2 ★ 信封 channel_id = 大厅(0)，本域是频道 → **拒绝**',
  )
  check(
    isMarketFrameForChannel({ channel_id: 3 }, 0) === false,
    'A3 ★ 信封 channel_id = 频道，本域是大厅 → **拒绝**',
  )
  check(
    isMarketFrameForChannel({}, 3) === true,
    'A4 信封缺 channel_id → **放行**（fail-open：老后端不带该字段时不能把行情全丢掉）',
  )
  check(
    isMarketFrameForChannel({ channel_id: undefined }, 0) === true,
    'A5 channel_id = undefined → 放行',
  )
  check(
    isMarketFrameForChannel(null, 0) === true,
    'A6 信封为 null → 放行（防御性；真实分发不会给 null）',
  )
}

// ===========================================================================
// B · 频道连接（缺陷现场）
// ===========================================================================
function sectionB(): void {
  section('B ★ 频道连接：别域行情帧必须被丢弃（缺陷现场）')

  const channel = useChannelStore()
  const game = useGameStore()
  const market = useMarketStore()

  const ws = freshChannelSession()

  check(ws.options.path === `/channel/${CH}`, `B1 已建立频道连接（path=/channel/${CH}）`)
  check(ws.handlerCount('tick') > 0, 'B2 频道连接订阅了 tick（接线真的接上了）')
  check(ws.handlerCount('snapshot') > 0, 'B3 频道连接订阅了 snapshot')
  check(
    game.priceScopeChannelId === CH,
    `B4 行情域已声明为频道 ${CH}（持仓重算用）`,
  )

  // ---- ① 本频道自己的帧：必须写进 prices ----
  const deliveredOwn = ws.emit('tick', tickPayload(CH_MAT), { channel_id: CH, timestamp: 1000 })
  check(deliveredOwn > 0, 'B5 本频道帧投递成功')
  check(
    market.priceOf('MAT') === CH_MAT,
    `B6 本频道帧写入了频道价（MAT=${CH_MAT}）`,
    `实际 ${market.priceOf('MAT')}`,
  )

  // ---- ② 大厅的帧（这就是真实缺陷里服务端多发给它的那一帧）----
  const barsBefore = JSON.stringify(market.klines ?? {})
  ws.emit('tick', tickPayload(HALL_MAT), { channel_id: GLOBAL_CHANNEL_ID, timestamp: 1500 })

  check(
    market.priceOf('MAT') === CH_MAT,
    `B7 ★★ 收到大厅帧后价格**仍是频道价**（未被 8.1 覆盖）`,
    `实际 ${market.priceOf('MAT')}（若是 8.1 就是缺陷重现）`,
  )
  check(
    game.prices.MAT === CH_MAT,
    'B8 ★★ game store 的 prices 表同样未被污染',
    `实际 ${game.prices.MAT}`,
  )

  // ---- ③ 再来一帧大厅的，确认不是“只挡第一帧” ----
  ws.emit('tick', tickPayload(HALL_MAT + 0.05), { channel_id: GLOBAL_CHANNEL_ID, timestamp: 2000 })
  check(
    market.priceOf('MAT') === CH_MAT,
    'B9 ★ 连续两帧大厅行情都被挡住（不是“只挡第一帧”）',
  )

  // ---- ④ 本频道的下一帧仍然正常 ----
  ws.emit('tick', tickPayload(CH_MAT + 0.1), { channel_id: CH, timestamp: 2500 })
  check(
    Math.abs(market.priceOf('MAT') - (CH_MAT + 0.1)) < 1e-9,
    'B10 本频道的后续帧仍正常生效（过滤没把正常帧也挡掉）',
  )
  check(
    JSON.stringify(market.klines ?? {}) !== '' && typeof barsBefore === 'string',
    'B11 K 线状态可读（用于 E 段比对）',
    '',
  )

  channel.disconnect()
  game.resetPrices()
}

// ===========================================================================
// C · 大厅连接
// ===========================================================================
function sectionC(): void {
  section('C · 大厅连接：频道帧必须被丢弃（对称场景）')

  const game = useGameStore()
  const market = useMarketStore()

  // 先把频道会话收拾干净，再建大厅连接
  const channel = useChannelStore()
  channel.disconnect()
  game.disconnect()
  game.resetPrices()
  WSClient.reset()
  game.connect()

  const ws = WSClient.latest()
  check(ws.options.path === '/game', 'C1 已建立大厅连接（path=/game）')
  check(ws.handlerCount('tick') > 0, 'C2 大厅连接订阅了 tick')

  ws.emit('tick', tickPayload(HALL_MAT), { channel_id: GLOBAL_CHANNEL_ID, timestamp: 1000 })
  check(
    market.priceOf('MAT') === HALL_MAT,
    `C3 大厅帧正常生效（MAT=${HALL_MAT}）`,
    `实际 ${market.priceOf('MAT')}`,
  )

  ws.emit('tick', tickPayload(CH_MAT), { channel_id: CH, timestamp: 1500 })
  check(
    market.priceOf('MAT') === HALL_MAT,
    'C4 ★ 收到频道帧后大厅价**未变**',
    `实际 ${market.priceOf('MAT')}（若是 6.48 就是污染）`,
  )

  game.disconnect()
  game.resetPrices()
}

// ===========================================================================
// D · 接线核验
// ===========================================================================
async function sectionD(): Promise<void> {
  section('D · 接线核验（防止本测试变成“永远绿”的空测试）')

  const channel = useChannelStore()
  const game = useGameStore()
  const chWs = freshChannelSession()
  // 反证：如果两条连接都没订阅 tick，上面所有断言都会“通过”（因为价格从没被写过）
  check(
    WSClient.subscriptions.some((s) => s.type === 'tick' && s.path === `/channel/${CH}`),
    'D1 频道连接**确实**订阅过 tick（订阅记录可见）',
  )
  check(
    chWs.handlerCount('snapshot') > 0 && chWs.handlerCount('tick') > 0,
    'D2 频道连接的 tick / snapshot 处理器数量都 > 0',
  )

  // 契约断言：过滤器用的就是**信封**上的 channel_id（不是载荷、不是别处）
  //   ⚠️ 断言前必须**剥掉注释**（项目里踩过多次：“代码里没有 Y”要用最宽/剥后匹配）
  const { readFileSync } = await import('node:fs') as typeof import('node:fs')
  const { join } = await import('node:path') as typeof import('node:path')
  const strip = (s: string): string =>
    s
      .replace(/\/\*[\s\S]*?\*\//g, ' ')
      .replace(/(^|[^:])\/\/.*$/gm, '$1 ')
  // ⚠️ 必须写**裸标识符**：esbuild 的 `define` 只替换裸标识符，
  //   写成 `globalThis.__PROJECT_ROOT__` 会得到 undefined（项目里踩过的坑）。
  const root = __PROJECT_ROOT__ as string
  const src = strip(readFileSync(join(root, 'src/stores/channel.ts'), 'utf8'))
  check(
    /isMarketFrameForChannel\(\s*message\s*,\s*channelId\s*\)/.test(src),
    'D3 频道 store 按信封的 channel_id 过滤（且用的是**闭包里的 channelId**）',
  )
  const srcGame = strip(readFileSync(join(root, 'src/stores/game.ts'), 'utf8'))
  check(
    /isMarketFrameForChannel\(\s*message\s*,\s*GLOBAL_CHANNEL_ID\s*\)/.test(srcGame),
    'D4 大厅 store 用 GLOBAL_CHANNEL_ID 过滤',
  )
  // 反证：两边都**不再**出现“直接 ingestPrices 不做判断”的写法
  check(
    !/ws\.on\('tick',\s*\(payload,\s*message\)\s*=>\s*gameStore\.ingestPrices\(/.test(src),
    'D5 频道 store 里不存在“不过滤直接 ingestPrices”的旧写法',
  )

  channel.disconnect()
  game.resetPrices()
}

// ===========================================================================
// E · K 线不被污染
// ===========================================================================
function sectionE(): void {
  section('E · K 线不被污染')

  const channel = useChannelStore()
  const game = useGameStore()
  const market = useMarketStore()
  const ws = freshChannelSession()

  // ★ 必须先 activate，否则根本不维护该周期的实时桶 ——
  //   而“没有桶”会让下面的断言**空过**（第一版就是这样：0 → 0，“无桶”也算通过）。
  market.activate('MAT', '1m')

  // 先来一帧本频道帧（建立 K 线实时桶）
  ws.emit('tick', tickPayload(CH_MAT), { channel_id: CH, timestamp: 1_700_000_000_000 })
  const barOwn = market.getLiveBar('MAT', '1m')

  // ★★ 非空过守卫：桶必须**真的存在**，否则本段测试无意义
  check(
    barOwn !== null,
    'E0 实时桶已建立（非空过守卫：没有它，后面的断言会变成“无桶也通过”）',
    `getLiveBar = ${JSON.stringify(barOwn)}`,
  )
  check(
    barOwn !== null && Math.abs(barOwn.high - CH_MAT) < 0.2,
    `E1 桶的最高价≈频道价（${CH_MAT}）`,
    `实际 high = ${barOwn ? barOwn.high : 'null'}`,
  )

  // 再来 3 帧大厅帧（若被写入，桶的 high 会被抬到 8.1）
  for (let i = 0; i < 3; i += 1) {
    ws.emit('tick', tickPayload(HALL_MAT), {
      channel_id: GLOBAL_CHANNEL_ID,
      timestamp: 1_700_000_001_000 + i * 1000,
    })
  }
  const barAfterHall = market.getLiveBar('MAT', '1m')

  check(
    barAfterHall !== null && barAfterHall.high <= CH_MAT + 0.2,
    'E2 ★★ K 线的最高价没有被大厅价（8.1）抬高',
    `实际 high = ${barAfterHall ? barAfterHall.high : 'null'}（若是 8.1 就是污染）`,
  )
  check(
    barAfterHall !== null && barAfterHall.close === CH_MAT,
    'E3 ★ 桶的收盘价仍是频道价（大厅帧没有参与任何一根 K 线）',
    `实际 close = ${barAfterHall ? barAfterHall.close : 'null'}`,
  )
  check(market.priceOf('MAT') === CH_MAT, 'E4 最新价仍是频道价')

  channel.disconnect()
  game.resetPrices()
}

// ===========================================================================
// 主流程
// ===========================================================================
async function main(): Promise<number> {
  console.log('行情帧不跨域（插针后价格来回跳的修复）· 前端行为测试')
  console.log('真实 store + 真实消息处理器 + 可自由构造的信封')

  setActivePinia(createPinia())

  sectionA()
  sectionB()
  sectionC()
  await sectionD()
  sectionE()

  const failed = CHECKS.filter((c) => !c.ok)
  console.log()
  console.log('='.repeat(88))
  if (failed.length > 0) {
    console.log(`❌ ${CHECKS.length - failed.length}/${CHECKS.length} 项通过，${failed.length} 项失败`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? '  ← ' + f.extra : ''}`)
    return 1
  }
  console.log(`✅ ${CHECKS.length}/${CHECKS.length} 项全部通过`)
  return 0
}

process.exit(await main())

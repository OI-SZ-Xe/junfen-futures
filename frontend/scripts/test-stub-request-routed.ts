/**
 * 文件路径: frontend/scripts/test-stub-request-routed.ts
 * 用途: 测试替身 —— `@/utils/request` 的**可编程**版本（比 test-stub-request.ts 多一个假 HTTP 层）。
 *
 * ★★ 与 test-stub-request.ts 的分工
 *   · test-stub-request.ts        —— 只提供类型与错误类；`request.get/post` 一调用就抛错。
 *     适合「api 模块本身被 alias 替身接管」的测试（贷款表单 / K 线）。
 *   · 本文件（test-stub-request-routed）—— 额外提供一个**能登记路由的假 HTTP 层**，
 *     使测试可以拦在 `request` 这一层，而**让 api 模块与 store 全部保持真实**。
 *
 * ★★ 为什么这个测试必须用「路由式」替身，而不是直接替身 `@/api/channel`
 *   本步要验的 bug 恰好在 **api 层与 store 的协作处**：
 *     · api/channel.ts 的 `describeChannelError()` 负责把后端的 code 翻成中文；
 *     · stores/channel.ts 负责识别「你已在该频道内」并从 `detail.channel_id` 取出频道。
 *   若把 `@/api/channel` 整个替身掉，上面两段**都是产品代码**、就一起被替掉了 ——
 *   测试会变成「在验我自己的替身」，毫无意义。
 *   拦在 request 层则相反：除了网络本身，其余全部真实。
 *
 * ★ 用法
 * ```ts
 * setRoute('POST', '/channel/join', (req) => { throw conflictError(7) })
 * ```
 * 未登记的路由**立刻抛错**（大声失败）——
 * 如果某个 store 悄悄发了别的请求，测试会直接告诉我们，而不是静默返回 undefined。
 */

import { ApiError, ERROR_CODES } from './test-stub-request'

// 错误类 / 错误码 / 令牌等：全部复用既有的桩（避免第三份重复定义）
export * from './test-stub-request'

/** 一次假请求的记录（断言「到底发没发、发了什么」用） */
export interface RecordedCall {
  method: string
  path: string
  /** post/put 的 body */
  data?: unknown
  /** get 的查询参数（post 也可以从 options.params 带，见下方 request.post） */
  params?: unknown
}

/** 已发生的请求（按顺序） */
export const calls: RecordedCall[] = []

type Handler = (call: RecordedCall) => unknown

/** 路由表：`METHOD /path` → 处理器 */
const routes = new Map<string, Handler>()

/** 登记一条路由。path 需与 api 层拼接后的路径完全一致（本项目的 request 会自动加 /api 前缀） */
export function setRoute(method: string, path: string, handler: Handler): void {
  routes.set(`${method.toUpperCase()} ${path}`, handler)
}

/** 清空路由表与调用记录（每个用例开头调） */
export function resetRoutes(): void {
  routes.clear()
  calls.length = 0
}

/**
 * 造一个「加入失败：你已在该频道内」的错误（**与后端形状完全一致**）。
 *
 * 后端 `api/channel.py::join_channel` 的这一支：
 *   raise ChannelJoinFailedError("你已在该频道内", detail={"channel_id": ..., "role": ...})
 * → code=CHANNEL_JOIN_FAILED，detail 里带 channel_id **与 role**。
 * （role 是区分「已在频道内」与「你是该频道导演」的关键，见 stores/channel.ts 的说明。）
 */
export function joinConflictError(channelId: number, role = 'trader'): ApiError {
  return new ApiError({
    code: ERROR_CODES.CHANNEL_JOIN_FAILED,
    message: '你已在该频道内',
    status: 400,
    detail: { channel_id: channelId, role },
  })
}

/** 造一个「邀请码不存在」的错误（不应被当成「已在频道内」） */
export function inviteCodeMissingError(code = 'ABC123'): ApiError {
  return new ApiError({
    code: ERROR_CODES.CHANNEL_NOT_FOUND,
    message: `邀请码 ${code} 不存在`,
    status: 404,
    detail: { invite_code: code },
  })
}

/** 造一个「你是该频道导演」的错误：detail 里也有 channel_id，但**没有 role** */
export function joinFailedAsDirectorError(channelId: number): ApiError {
  return new ApiError({
    code: ERROR_CODES.CHANNEL_JOIN_FAILED,
    message: '你是该频道的导演，无需加入',
    status: 400,
    detail: { channel_id: channelId },
  })
}

// ---------------------------------------------------------------------------
// 假 HTTP 层
// ---------------------------------------------------------------------------
function dispatch(method: string, path: string, data?: unknown, params?: unknown): unknown {
  const key = `${method} ${path}`
  const call: RecordedCall = { method, path, data, params }
  calls.push(call)

  const handler = routes.get(key)
  if (!handler) {
    // ★ 大声失败：未登记的请求说明「有东西在偷偷发网络请求」，
    //   静默返回 undefined 会让测试给出假结论（docs/09 附录 B 的元原则）。
    throw new Error(
      `测试的假 HTTP 层没有登记路由「${key}」。\n` +
        `已登记的：${[...routes.keys()].join(', ') || '（无）'}\n` +
        '请在用例里 setRoute() 登记它；若这是意外请求，也能由此发现。',
    )
  }
  return handler(call)
}

/** api 层可能传 Promise 或值；统一成 Promise（与真实 request 一致） */
async function run(method: string, path: string, data?: unknown, params?: unknown): Promise<never> {
  return dispatch(method, path, data, params) as never
}

export const request = {
  get: (path: string, params?: unknown) => run('GET', path, undefined, params),
  // ★ post/put/patch/delete 的**第三个参数**（options）里可能带 `params`：
  //   本项目有几处用 `request.post(url, undefined, { params })` 传查询参数
  //   （如 /trade/close-all?channel_id=5 —— 后端把域放在 query 而不是 body 里）。
  //   不读它就无法断言“请求真的带上了域”，而那种断言正是本轮要测的东西。
  post: (path: string, data?: unknown, options?: { params?: unknown }) =>
    run('POST', path, data, options?.params),
  put: (path: string, data?: unknown, options?: { params?: unknown }) =>
    run('PUT', path, data, options?.params),
  patch: (path: string, data?: unknown, options?: { params?: unknown }) =>
    run('PATCH', path, data, options?.params),
  /**
   * DELETE：第二参是查询参数，**第三参 options 里可以带 data**。
   *
   * ★★ 【2026-10-15 修】原实现只接两个参数，于是 `options.data` 被丢掉了一
   *   而真实现（`utils/request.ts` 的 `request.delete`）是
   *   `requestData({ method: 'DELETE', url, params, ...options })` ——
   *   会把 `options.data` 展开进 axios 配置，**请求体是真的会发出去的**。
   *   后果：`deleteDirectorScript` 在测试里看起来“没带 body”（假失败），
   *   而一旦有人为了“让测试变绿”把 body 改到第二参，**真实请求就会把它当 query** ——
   *   那才是真的错。所以这里修的是**替身与真接口的不一致**，不是产品代码。
   *   （与 `test-stub-websocket.ts` 影子模块漂移是同一类问题。）
   */
  delete: (path: string, params?: unknown, options?: { data?: unknown; params?: unknown }) =>
    run('DELETE', path, options?.data, options?.params ?? params),
  raw: () => {
    throw new Error('测试的假 HTTP 层未实现 request.raw')
  },
}

export const http = {
  get: () => {
    throw new Error('测试不应直接使用 http（应走 request）')
  },
  post: () => {
    throw new Error('测试不应直接使用 http（应走 request）')
  },
}

// ⚠️ 注意：下面这行必须在文件末尾 —— `export *` 会导出 test-stub-request 的
//    默认导出（http）。显式导出优先于星号导出，因此上面的 request/http 生效。
export default http

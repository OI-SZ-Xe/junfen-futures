/**
 * 文件路径: frontend/src/utils/index.ts
 * 用途: 工具模块的统一出口。
 *
 * ⚠️ 为什么这里**不** `export *` 全部工具
 * ------------------------------------------------------------------
 *   1) 命名冲突：`storage.formatTime` 与 `format.formatTime` 之类同名函数一旦都在
 *      这里展开，barrel 会静默只保留后导入的那个 —— 用的时候才发现调错了实现。
 *   2) 副作用顺序：`request.ts` 在模块加载时就会 create axios 实例、
 *      读取环境变量。如果所有页面都从 '@/utils' 导入，即使是纯展示页
 *      也会把 axios 拉进首屏包，拖慢白屏时间。
 *   3) websocket.ts / request.ts 需要被「显式引入」，这样代码评审时
 *      一眼能看出哪个模块真的发了网络请求。
 *
 *   因此：只导出**纯函数、无副作用**的模块（format / constants）。
 *   request 与 websocket 请从具体路径导入：
 *     import { request } from '@/utils/request'
 *     import { WSClient } from '@/utils/websocket'
 *
 *   ⚠️ 关于 constants：它调用 `api/symbol.ts` 拉取 /api/symbols 的品种表，
 *      因此会（静地）把 request 层带进来 —— 这一点已在导入注释里写明。
 *      若某个页面只想拿「格式化函数」而不带任何网络代码，
 *      直接从 '@/utils/format' 导入即可。
 */

export * from './format'
export * from './constants'

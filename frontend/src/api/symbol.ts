/**
 * 文件路径: frontend/src/api/symbol.ts
 * 用途: 品种接口封装（GET /api/symbols）。
 *
 * 为什么只有这一个函数也要单独一个文件
 * ------------------------------------------------------------------
 *   1) **分层一致**：本项目约定「HTTP 调用都在 api/ 下」（见同目录的 auth.ts）。
 *      utils/ 是纯工具层，不应直接持有请求逻辑。
 *   2) **避开一个真实的构建警告**：品种表的加载入口
 *      （utils/constants.loadSymbols，负责「接口 → 缓存 → 兜底」的编排）
 *      原先用**动态 import** 拉 request，而 request 在别处是静态引入的，
 *      于是 Vite 每次构建都输出：
 *        「request.ts is dynamically imported by constants.ts but also
 *          statically imported by ...」
 *      这类「动静混用」警告刷在 CI 里会淹没真正的问题。
 *      把请求搬到这里（静态引入 request）后警告消失，分层也更正确。
 *   3) 本文件**不 import utils/constants**：那边的 normalize 依赖本文件的返回值，
 *      反向 import 会形成循环。因此这里只负责「发请求、返回原始响应」，
 *      规范化与回退全部由 constants.ts 处理 —— 单向依赖，无环。
 *
 * 对应后端：backend/app/api/symbols.py
 *   · **公开接口**，不需要认证（登录页就要用，见后端文件头说明）
 *   · 支持 ?type=subject|class 筛选；非法值由后端返回 422
 *   · 顺序固定为「8 个科目在前，3 个班级在后」
 */

import { request } from '@/utils/request'
import type { SymbolListResponse, SymbolQuery } from '@/types/api'

/**
 * 拉取品种列表。
 *
 * `_silent: true`：品种表是展示性数据，且可能在**登录页之前**就请求
 * （后端没起时必然失败）。此时弹一个全局红色错误只会吓到玩家，
 * 而正确的行为是静默降级到本地兜底表（由 constants.loadSymbols 处理）。
 *
 * @param query 可选筛选（type）
 */
export function fetchSymbols(query?: SymbolQuery): Promise<SymbolListResponse> {
  return request.get<SymbolListResponse>('/symbols', query, { _silent: true })
}

/** 只取科目（8 个） */
export function fetchSubjects(): Promise<SymbolListResponse> {
  return fetchSymbols({ type: 'subject' })
}

/** 只取班级（3 个） */
export function fetchClasses(): Promise<SymbolListResponse> {
  return fetchSymbols({ type: 'class' })
}

/** 品种接口集合 */
export const symbolApi = {
  fetchSymbols,
  fetchSubjects,
  fetchClasses,
}

export default symbolApi

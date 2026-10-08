/**
 * 文件路径: frontend/src/api/index.ts
 * 用途: 接口层的统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   目前只导出**已实现**的模块。
 *   ⚠️ 未落地的模块（channel / director 等空文件）**不导出** —— 见文件尾说明。
 *
 * ⚠️ 为什么品种接口不在本目录单独出 api/symbol.ts
 *   它**有**：见 `api/symbol.ts`（静态引入 request，遵循 HTTP 都归 api/ 的分层）。
 *   但品种表的**加载编排**（接口 → localStorage 缓存 → 本地兜底的三级回退）
 *   与缓存读写放在 `utils/constants.ts`，由 `stores/symbol.ts` 消费并做成响应式。
 *   这样「兜底数据」与「回退逻辑」挨在一起，改品种表时不必跨两个文件找。
 */

export * from './auth'
export * from './symbol'
export * from './position'
export * from './account'
export * from './loan'
export * from './achievement'
export * from './leaderboard'
export * from './channel'
export * from './director'
export * from './admin'

// ⚠️ 现在 api/ 下已无空文件（本轮 admin.ts 也落地了）（channel / director 本轮都落地了）。
//    今后新增模块时仍应遵循同一条纪律：**没实现就不要导出** ——
//    对空文件 `export *` 编译能过，但会给人「已可用」的假象，
//    而报错位置会指向 import 处而不是定义处。

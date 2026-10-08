/**
 * 文件路径: frontend/src/api/index.ts
 * 用途: 接口层的统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   目前只导出**已实现**的模块。
 *   脚手架里还有 trade / position / leaderboard / loan / channel / director /
 *   achievement 等空文件，它们对应的功能尚未实现 —— 这里刻意不导出：
 *   `export * from './trade'` 对空文件是合法的（编译能过），
 *   但会给人「这个接口模块已经可用」的假象，调用时才发现里面什么都没有，
 *   而报错位置指向 import 处、不指向定义处。
 *
 * ⚠️ 为什么品种接口不在本目录单独出 api/symbol.ts
 *   它**有**：见 `api/symbol.ts`（静态引入 request，遵循 HTTP 都归 api/ 的分层）。
 *   但品种表的**加载编排**（接口 → localStorage 缓存 → 本地兜底的三级回退）
 *   与缓存读写放在 `utils/constants.ts`，由 `stores/symbol.ts` 消费并做成响应式。
 *   这样「兜底数据」与「回退逻辑」挨在一起，改品种表时不必跨两个文件找。
 */

export * from './auth'
export * from './symbol'

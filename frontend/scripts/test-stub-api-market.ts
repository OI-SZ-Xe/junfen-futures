/**
 * 文件路径: frontend/scripts/test-stub-api-market.ts
 * 用途: 测试时替换 `@/api/market` —— 测试只关心「本地桶 / 历史合并」逻辑，
 *       不需要网络；把 axios 整套挡在外面，产物小、也不会因无网络而失败。
 *
 * ⚠️ 替身必须与真模块**导出面一致**：真模块 `api/market.ts` 多一个导出，这里
 *    就要补一个 —— 否则 esbuild 会在打包时报
 *    “No matching export … for import …”（不是运行时报错，而是**跑不起来**）。
 *    这正是 docs/09 **S24（替身比真模块少一块）**：测试替身与真模块漂移。
 *    ★ 2026-10-16 真实发生：上一轮给 api/market.ts 加了 `fetchSchedule`（事件倒计时），
 *      漏了这个替身 → `test:kline` 整个 runner 直接构建失败。
 *    ★ 为什么容易漏：替身是 **.ts 文件**，`vue-tsc --noEmit` 只检查被 import 的代码路径，
 *      而 build 不会去编译测试替身 → 只有真去跑对应测试时才暴露。
 */

export async function fetchKline(): Promise<{ bars: never[] }> {
  // 故意返回空：让 getHistoryBars 走**本地兜底**分支（A 段要测的就是它）
  return { bars: [] }
}

/**
 * 事件时刻（真模块 `fetchSchedule()` 的替身）。
 *
 * 本测试（K 线悬浮）**不关心**倒计时，所以返回一个“永远在 1 小时后”的空表即可：
 *   · 不能返回 null：那会让 market store 的 `setSchedule` 直接早退（实际上也安全），
 *     但返回一个合法形状更能模拟真实链路；
 *   · 不返回固定时间戳数组也行 —— 时间戳一律用当前时间+偏移，避免任何地方拿它算差值时出现负数。
 */
export async function fetchSchedule(): Promise<{
  quiz: number
  monthly: number
  final: number
  adaptive: number
}> {
  const base = Date.now() + 3600_000
  return { quiz: base, monthly: base, final: base, adaptive: base }
}

export default { fetchKline, fetchSchedule }

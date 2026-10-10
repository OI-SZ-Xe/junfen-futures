/**
 * 文件路径: frontend/scripts/test-stub-api-market.ts
 * 用途: 测试时替换 `@/api/market` —— 测试只关心「本地桶 / 历史合并」逻辑，
 *       不需要网络；把 axios 整套挡在外面，产物小、也不会因无网络而失败。
 */

export async function fetchKline(): Promise<{ bars: never[] }> {
  // 故意返回空：让 getHistoryBars 走**本地兜底**分支（A 段要测的就是它）
  return { bars: [] }
}

export default { fetchKline }

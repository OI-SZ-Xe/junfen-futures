/**
 * 文件路径: frontend/scripts/test-stub-api-symbol.ts
 * 用途: 测试时替换 `@/api/symbol` —— utils/constants.ts 会 import 它（三级回退的接口层），
 *       而它一路引到 axios。测试只关心 K 线，不需要真实品种接口。
 */

export async function fetchSymbols(): Promise<never[]> {
  return []
}

export default { fetchSymbols }

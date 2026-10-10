/**
 * 文件路径: frontend/scripts/run-test-kline-hover.mjs
 * 用途: 把 scripts/test-kline-hover.ts 用 esbuild 打包（解析 `@/` 别名）后执行。
 *
 * 为什么需要它：测试要 import **真实产品代码**（stores/market、utils/klineHover），
 * 它们是 TypeScript 且用了 `@/` 路径别名；Node 不能直接跑 TS。
 * 项目里已经有 esbuild（Vite 的依赖），所以这里直接用它，不引入新依赖。
 *
 * 用法: node scripts/run-test-kline-hover.mjs
 */

import { build } from 'esbuild'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'

const here = dirname(fileURLToPath(import.meta.url))
const root = join(here, '..')

// 打包到临时目录（不进仓库、不污染 dist）
const outDir = mkdtempSync(join(tmpdir(), 'kline-hover-test-'))
const outFile = join(outDir, 'bundle.mjs')

const result = await build({
  entryPoints: [join(here, 'test-kline-hover.ts')],
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node18',
  outfile: outFile,
  // `@/` → src/（与 vite.config.ts 的 alias 一致）
  // ★ 更具体的条目必须写在前面：esbuild 的 alias 是**在插件之前**应用的，
  //   所以用 alias（而不是插件）才能把 api 层换成桩 ——
  //   否则 axios 会被打进来，在 Node ESM 下因「Dynamic require of "util"」报错。
  alias: {
    '@/api/market': join(here, 'test-stub-api-market.ts'),
    // utils/constants.ts → @/api/symbol → @/utils/request → axios，一并换成桩
    '@/api/symbol': join(here, 'test-stub-api-symbol.ts'),
    '@': join(root, 'src'),
  },
  // ★ 全部打包，不设 external：
  //   dayjs 的子路径插件（dayjs/plugin/duration）在 Node 的 ESM 解析器下
  //   会被要求写 `.js` 扩展名（ERR_MODULE_NOT_FOUND），
  //   交给 esbuild 解析就没有这个问题；代价是产物大一点（测试脚本，无所谓）。
  external: [],
  logLevel: 'warning',
  metafile: true,
})

const bytes = Object.values(result.metafile.outputs)[0]?.bytes ?? 0
console.log(`（已打包测试入口：${(bytes / 1024).toFixed(1)} kB → 临时文件）`)

// 全部打包后不依赖 node_modules 解析，直接跑临时产物即可
await import(pathToFileURL(outFile).href)

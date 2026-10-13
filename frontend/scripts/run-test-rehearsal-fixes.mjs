/**
 * 文件路径: frontend/scripts/run-test-rehearsal-fixes.mjs
 * 用途: 打包并运行 scripts/test-rehearsal-fixes.ts（彩排发现的 P0-1 / P1-2 / P0-2 回归测试）。
 *
 * ★ 替身只有 `element-plus` 与 `@/utils/request`。
 *   ⚠️ 但 A 段要测的是 **真实 request.ts 的拦截器** ——
 *   所以那里**不用** request 替身，而是给它装一个**假 axios adapter**
 *   （拦截器、令牌读写、会话失效钩子全是真的）。
 *
 * 用法: node scripts/run-test-rehearsal-fixes.mjs
 */

import { build } from 'esbuild'
import { compileScript, parse } from '@vue/compiler-sfc'
import { createHash } from 'node:crypto'
import { mkdtempSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { installDom } from './dom-shim.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const root = join(here, '..')

function vuePlugin() {
  let styleSkipped = 0
  return {
    name: 'vue-sfc-minimal',
    setup(buildApi) {
      buildApi.onLoad({ filter: /\.vue$/ }, (args) => {
        const source = readFileSync(args.path, 'utf8')
        const { descriptor, errors } = parse(source, { filename: args.path })
        if (errors.length > 0) {
          return { errors: errors.map((e) => ({ text: `SFC 解析失败：${e.message}` })) }
        }
        if (descriptor.styles.length > 0) styleSkipped += descriptor.styles.length
        const id = createHash('md5').update(args.path).digest('hex').slice(0, 8)
        const script = compileScript(descriptor, {
          id,
          inlineTemplate: true,
          templateOptions: { compilerOptions: { mode: 'module', hoistStatic: false } },
        })
        return { contents: script.content, loader: 'ts', resolveDir: dirname(args.path) }
      })
      buildApi.onEnd(() => {
        if (styleSkipped > 0) {
          console.log(`（提示：本次跳过 ${styleSkipped} 个 <style> 块 —— 行为测试不断言样式）`)
        }
      })
    },
  }
}

const outDir = mkdtempSync(join(tmpdir(), 'rehearsal-fixes-'))
const outFile = join(outDir, 'bundle.mjs')

await build({
  entryPoints: [join(here, 'test-rehearsal-fixes.ts')],
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node18',
  outfile: outFile,
  define: {
    __VUE_OPTIONS_API__: 'true',
    __VUE_PROD_DEVTOOLS__: 'false',
    __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: 'false',
    'process.env.NODE_ENV': '"test"',
    __PROJECT_ROOT__: JSON.stringify(root.replace(/\\/g, '/')),
    // ★ 本测试要 import **真实 request.ts**，而它读 `import.meta.env.VITE_API_BASE_URL`。
    //   esbuild 不会自己提供 import.meta.env（那是 Vite 注入的），必须显式 define。
    'import.meta.env': JSON.stringify({
      VITE_API_BASE_URL: '/api',
      MODE: 'test',
      DEV: false,
      PROD: true,
      SSR: false,
    }),
  },
  alias: {
    // ⚠️ 只替换 element-plus；**不**替换 @/utils/request（A 段要真实的拦截器）
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  // ★ A 段要用**真实 axios**（测真实拦截器），而 axios 的 Node 平台代码里有
  //   动态 `require('util')`（经由 form-data）。esbuild 的 ESM 产物默认不带 require
  //   → 报 “Dynamic require of \"util\" is not supported”。
  //   用 createRequire 提供一个真正的 require 即可（标准解法）。
  banner: {
    js: "import { createRequire as __createRequire } from 'node:module'; const require = __createRequire(import.meta.url);",
  },
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('彩排修复回归测试（P0-1 游客行情 / P1-2 贷款面板 / P0-2 vercel.json）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ② 再导入并运行
await import(pathToFileURL(outFile).href)

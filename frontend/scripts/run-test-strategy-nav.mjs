/**
 * 文件路径: frontend/scripts/run-test-strategy-nav.mjs
 * 用途: 打包并运行 scripts/test-strategy-nav.ts（策略页导航死锁的组件级回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   @vue/runtime-dom 在模块初始化时就把 `document` 抓进闭包。若先 import 再装 DOM，
 *   所有 createElement 都会在 null 上调用。因此这里：
 *     ① installDom()                     ← 先
 *     ② esbuild 打包（Vue / Pinia / 组件 / 真实 store 全打进去）
 *     ③ await import(打包产物)           ← 后（此刻 Vue 才初始化）
 *
 * ★ 两处替身（其余全是真实产品代码）
 *     · `@/api/strategy` → 数据来源（只给数据，不含任何判定逻辑）
 *     · `vue-router`     → 记录 push 调用（断言"点了会不会导航"）
 *   ★ 关键：**store 是真的**。`activeStrategyCode` 的推导就在真实 store 里，
 *     若连 store 一起替掉，测的就是替身、不是产品代码（docs/09 S23/S26）。
 *
 * ★ 本 runner 复用了 run-test-loan-form.mjs 的自清理约定（docs/08 A253 补记二）：
 *   临时目录约 4~5 MB，必须注册到 process.on('exit') ——
 *   测试脚本末尾会 process.exit()，写在 await import 之后的清理跑不到。
 *
 * 用法: node scripts/run-test-strategy-nav.mjs
 */

import { build } from 'esbuild'
import { compileScript, parse } from '@vue/compiler-sfc'
import { createHash } from 'node:crypto'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { installDom } from './dom-shim.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const root = join(here, '..')

/** 极简 SFC 插件（与其它 run-test-*.mjs 同一套做法） */
function vuePlugin() {
  return {
    name: 'vue-sfc-minimal',
    setup(buildApi) {
      buildApi.onLoad({ filter: /\.vue$/ }, (args) => {
        const source = readFileSync(args.path, 'utf8')
        const { descriptor, errors } = parse(source, { filename: args.path })
        if (errors.length > 0) {
          return { errors: errors.map((e) => ({ text: `SFC 解析失败：${e.message}` })) }
        }
        if (descriptor.styles.length > 0) {
          return {
            errors: [
              {
                text:
                  `测试用的 SFC 插件不支持 <style>（${args.path}）。` +
                  '样式在 Tailwind 类名里，不需要编译；若确实需要请扩展 vuePlugin()。',
              },
            ],
          }
        }
        const id = createHash('md5').update(args.path).digest('hex').slice(0, 8)
        const script = compileScript(descriptor, {
          id,
          inlineTemplate: true,
          templateOptions: {
            compilerOptions: {
              mode: 'module',
              // ★ DOM 桩不支持 insertStaticContent 所需的 HTML 解析，因此关掉静态提升。
              hoistStatic: false,
            },
          },
        })
        return { contents: script.content, loader: 'ts', resolveDir: dirname(args.path) }
      })
    },
  }
}

const outDir = mkdtempSync(join(tmpdir(), 'strategy-nav-test-'))
const outFile = join(outDir, 'bundle.mjs')

function cleanupOutDir() {
  try {
    rmSync(outDir, { recursive: true, force: true })
  } catch {
    // 忽略：清理失败不影响测试结论
  }
}
process.on('exit', cleanupOutDir)
for (const _sig of ['SIGINT', 'SIGTERM']) {
  process.on(_sig, () => {
    cleanupOutDir()
    process.exit(1)
  })
}

await build({
  entryPoints: [join(here, 'test-strategy-nav.ts')],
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
  },
  alias: {
    // 更具体的条目要写在 `@` 之前（esbuild 按顺序匹配）
    '@/api/strategy': join(here, 'test-stub-strategy-api.ts'),
    // ★ 必须替：`@/stores` 是个 barrel，会引出**所有** store（user/game/position…），
    //   它们都 import `@/utils/request` —— 而那个模块会拉进 axios
    //   （axios → form-data → combined-stream → `require('util')`），
    //   在 ESM 产物里直接 `Dynamic require of "util" is not supported`。
    //   替掉后只保留错误类/错误码（与 run-test-loan-form.mjs 同一做法）。
    '@/utils/request': join(here, 'test-stub-request.ts'),
    'vue-router': join(here, 'test-stub-vue-router.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('策略页导航（StrategyMarket / StrategyPanel）· 组件级回归测试')
console.log('（真实组件 + 真实 store + 真实 Pinia + 极简 DOM；只替 API 与 router）')

// ③ 再导入并运行
//   ⚠️ import 之后不要再写清理代码 —— 测试脚本会 process.exit()，
//      那一行永远执行不到（清理已注册到上面的 process.on('exit')）。
await import(pathToFileURL(outFile).href)

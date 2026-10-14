/**
 * 文件路径: frontend/scripts/run-test-kline-hover.mjs
 * 用途: 把 scripts/test-kline-hover.ts 用 esbuild 打包（解析 `@/` 别名 + .vue 单文件组件）后执行。
 *
 * 为什么需要它：
 *   测试要 import **真实产品代码**：
 *     · stores/market（TS）
 *     · utils/klineHover（TS）
 *     · components/KLine/KLineHoverLegend.vue（**SFC**）← 关键
 *   Node 既不能直接跑 TS，也不能直接跑 .vue。项目已经装了 esbuild（Vite 的依赖）
 *   与 @vue/compiler-sfc（Vue 的依赖），所以这里直接复用，**不引入任何新依赖**。
 *
 * 用法: node scripts/run-test-kline-hover.mjs
 */

import { build } from 'esbuild'
import { compileScript, parse } from '@vue/compiler-sfc'
import { createHash } from 'node:crypto'
import { readFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const root = join(here, '..')

/**
 * 极简「Vue 单文件组件」esbuild 插件（等价于 @vitejs/plugin-vue 的最小可用版）。
 *
 * ⚠️ 只支持测试需要的子集：
 *   · `<script setup lang="ts">` + `<template>`
 *   · **不支持 `<style>`**（本项目被测试的组件是无样式组件；
 *     样式在 Tailwind 的类名里，不需要编译）
 *   若将来要测带 <style> 的组件，需要在这里补 compileStyle；
 *   与其默默忽略，不如在这里大声写清楚。
 */
function vuePlugin() {
  return {
    name: 'vue-sfc-minimal',
    setup(buildApi) {
      buildApi.onLoad({ filter: /\.vue$/ }, (args) => {
        const source = readFileSync(args.path, 'utf8')
        const { descriptor, errors } = parse(source, { filename: args.path })
        if (errors.length > 0) {
          return {
            errors: errors.map((e) => ({ text: `SFC 解析失败：${e.message}` })),
          }
        }
        if (descriptor.styles.length > 0) {
          // 明确报错而不是静默忽略：否则“样式没生效”会被误判成组件 bug
          return {
            errors: [
              {
                text:
                  `测试用的 SFC 插件不支持 <style>（${args.path}）。` +
                  '请把样式留在 Tailwind 类名里，或扩展 vuePlugin() 支持 compileStyle。',
              },
            ],
          }
        }
        // id 用文件名哈希（编译结果里有作用域相关的东西，稳定即可）
        const id = createHash('md5').update(args.path).digest('hex').slice(0, 8)
        // inlineTemplate: true —— 把模板直接编译进 setup（与 plugin-vue 同款做法）
        const script = compileScript(descriptor, {
          id,
          inlineTemplate: true,
          // SSR 渲染时也需要模板编译；这里同时给出客户端/服务端两套都能用的默认选项
          templateOptions: { compilerOptions: { mode: 'module' } },
        })
        return { contents: script.content, loader: 'ts', resolveDir: dirname(args.path) }
      })
    },
  }
}

// 打包到临时目录（不进仓库、不污染 dist）
const outDir = mkdtempSync(join(tmpdir(), 'kline-hover-test-'))
const outFile = join(outDir, 'bundle.mjs')

// ★★ 临时目录自清理（2026-10-14 统一补上，见 docs/08 A253 补记二）
//
// 为什么必须注册到 process.on('exit')：
//   测试脚本末尾会调 process.exit(0) —— 它会**当场终结进程**，
//   写在 await import(...) 之后的清理代码根本执行不到（第一版就这么写，没生效）。
//   而 process.exit() **会触发** exit 处理器，所以两者可以共存。
//
// 实测覆盖（2026-10-14，五种退出方式）：
//   · process.exit(0) / process.exit(1)   → ✅ 清理（exit 处理器）
//   · 未捕获异常（throw）                 → ✅ 清理（exit 处理器）
//   · Ctrl+C（SIGINT）                    → ✅ 清理（下面的处理器）
//   ⚠️ Windows 上 process.kill(pid,'SIGTERM') 会**直接终止进程、不跑处理器**
//      （Node 文档：SIGTERM 在 Windows 不受支持）。这是平台限制，不是代码缺陷；
//      下面的 SIGTERM 处理器在 Linux/macOS 与 CI 上是有效的。
//
// 为什么需要：每个 runner 都在 os.tmpdir() 下 mkdtemp 一个目录（约 4~5 MB）
//   而从不清理；日积月累把磁盘写满
//   （2026-10-14 真实发生：一次性删掉 536 个历史目录、释放 1.48 GB）。
//   清理失败绝不影响测试结论（退出码已由测试脚本决定）。
function cleanupOutDir() {
  try {
    rmSync(outDir, { recursive: true, force: true })
  } catch {
    // 忽略：清理失败不影响结果
  }
}
process.on('exit', cleanupOutDir)
for (const _sig of ['SIGINT', 'SIGTERM']) {
  process.on(_sig, () => {
    cleanupOutDir()
    process.exit(1)
  })
}

const result = await build({
  entryPoints: [join(here, 'test-kline-hover.ts')],
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node18',
  outfile: outFile,
  // `@/` → src/（与 vite.config.ts 的 alias 一致）
  // ★ 更具体的条目必须写在前面：api 层换成桩，避免把 axios 打进来
  //   （axios 走 node 适配器时会触发 `Dynamic require of "util"` 在 ESM 下报错）
  alias: {
    '@/api/market': join(here, 'test-stub-api-market.ts'),
    // utils/constants.ts → @/api/symbol → @/utils/request → axios，一并换成桩
    '@/api/symbol': join(here, 'test-stub-api-symbol.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  // 全部打包，不设 external：dayjs 的子路径插件（dayjs/plugin/duration）
  // 在 Node 的 ESM 解析器下会要求写 `.js` 扩展名，交给 esbuild 解析就没这问题
  external: [],
  // ★ 把项目根目录烘进产物：测试文件本身会被打包到**临时目录**，
  //   用 import.meta.url 反推项目路径会指向 temp（ENOENT）。
  //   构建时定入绝对路径最稳。
  define: { __KLINE_TEST_ROOT__: JSON.stringify(root) },
  logLevel: 'warning',
  metafile: true,
})

const bytes = Object.values(result.metafile.outputs)[0]?.bytes ?? 0
console.log(`（已打包测试入口：${(bytes / 1024).toFixed(1)} kB → 临时文件）`)

await import(pathToFileURL(outFile).href)

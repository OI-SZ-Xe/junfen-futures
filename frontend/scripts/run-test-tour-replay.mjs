/**
 * 文件路径: frontend/scripts/run-test-tour-replay.mjs
 * 用途: 打包并运行 scripts/test-tour-replay.ts（新手引导重播回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   @vue/runtime-dom 在模块初始化时就把 `document` 抓进闭包。若先 import 再装 DOM，
 *   所有 createElement 都会在 null 上调用。因此：
 *     ① installDom()（并顺带 setRect，供引导测量目标包围盒）
 *     ② esbuild 打包（Vue / Pinia / 真实组件 / 真实 store 全打进去）
 *     ③ await import(打包产物)
 *
 * ★ 只有一处替身：`element-plus` → 记录 ElMessage / ElMessageBox 调用。
 *   组件、store、Vue 运行时、模板编译结果、DOM 桩**都是真的**。
 *
 * ★ 两点与 run-test-loan-form.mjs 的差异（都是本测试的需要，已注明原因）：
 *   1) **忽略 `<style>` 块**：AppTour.vue 带 `<style scoped>`。
 *      本测试验证的是行为（是否中止、是否落到结束页），样式不参与断言，
 *      所以直接跳过并保留告警，而不是像 loan 测试那样报错退出。
 *   2) **不替换任何 api 模块**：引导只依赖 store + DOM，没有网络调用。
 *
 * 用法: node scripts/run-test-tour-replay.mjs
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

/** 极简 SFC 插件（与 test-kline-hover / test-loan-form 同一套做法） */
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
        // ★ 见文件头说明 1)：忽略样式，但打印出来，避免「以为验过样式」
        if (descriptor.styles.length > 0) {
          styleSkipped += descriptor.styles.length
        }
        const id = createHash('md5').update(args.path).digest('hex').slice(0, 8)
        const script = compileScript(descriptor, {
          id,
          inlineTemplate: true,
          templateOptions: { compilerOptions: { mode: 'module' } },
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

const outDir = mkdtempSync(join(tmpdir(), 'tour-replay-test-'))
const outFile = join(outDir, 'bundle.mjs')

await build({
  entryPoints: [join(here, 'test-tour-replay.ts')],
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
    // ★ 注入项目根：测试里有几段「读源码做接线断言」，
    //   而打包产物在临时目录，用 import.meta.url 推出来的路径是错的。
    __PROJECT_ROOT__: JSON.stringify(root.replace(/\\/g, '/')),
  },
  alias: {
    // 更具体的条目要写在 `@` 之前（esbuild 按顺序匹配）
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('新手引导「重播跳到最好一步」回归测试（真实组件 + 真实 store + 极简 DOM）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

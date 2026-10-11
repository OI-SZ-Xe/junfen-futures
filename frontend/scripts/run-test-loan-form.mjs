/**
 * 文件路径: frontend/scripts/run-test-loan-form.mjs
 * 用途: 打包并运行 scripts/test-loan-form.ts（组件级测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   @vue/runtime-dom 在模块初始化时就把 `document` 抓进闭包。若先 import 再装 DOM，
 *   所有 createElement 都会在 null 上调用。因此这里：
 *     ① installDom()                     ← 先
 *     ② esbuild 打包（把 Vue / Pinia / 组件 / 产品 store 全打进去）
 *     ③ await import(打包产物)           ← 后（此刻 Vue 才初始化）
 *
 * ★ 两处替身（其余全是真实产品代码）
 *     · `@/api/loan`       → 记录请求 / 可注入后端错误
 *     · `element-plus`     → 记录 ElMessage / ElMessageBox 调用
 *     · `@/utils/request`  → 无 axios 版（只提供错误类与错误码）
 *   组件、store、Pinia、Vue 运行时、模板编译结果都是**真的**。
 *
 * 用法: node scripts/run-test-loan-form.mjs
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

/** 极简 SFC 插件（与 test-kline-hover 用的是同一套做法） */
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
          templateOptions: { compilerOptions: { mode: 'module' } },
        })
        return { contents: script.content, loader: 'ts', resolveDir: dirname(args.path) }
      })
    },
  }
}

const outDir = mkdtempSync(join(tmpdir(), 'loan-form-test-'))
const outFile = join(outDir, 'bundle.mjs')

await build({
  entryPoints: [join(here, 'test-loan-form.ts')],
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
    '@/utils/request': join(here, 'test-stub-request.ts'),
    '@/api/loan': join(here, 'test-stub-loan-api.ts'),
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('贷款表单组件级测试（真实组件 + 真实 store + 极简 DOM）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

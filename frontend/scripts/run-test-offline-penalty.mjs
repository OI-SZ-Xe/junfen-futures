/**
 * 文件路径: frontend/scripts/run-test-offline-penalty.mjs
 * 用途: 打包并运行 scripts/test-offline-penalty.ts（挂机惩罚规则展示的回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   与其它 run-test-*.mjs 同一个理由（@vue/runtime-dom 在初始化时就抓 document）。
 *
 * ★ 替身只有两个（其余全是真实产品代码）
 *     · `@/utils/request` → 可编程假 HTTP 层（只注册 /dividend/status）
 *     · `element-plus`     → 记录器
 *
 * ★ 注入 `__PROJECT_ROOT__`：E 段要「读源码做接线断言」，
 *   而产物在临时目录，用 import.meta.url 推路径是错的。
 *
 * 用法: node scripts/run-test-offline-penalty.mjs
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

/** 极简 SFC 插件（与其它 run-test-*.mjs 同一套做法） */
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
        if (descriptor.styles.length > 0) {
          styleSkipped += descriptor.styles.length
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
      buildApi.onEnd(() => {
        if (styleSkipped > 0) {
          console.log(`（提示：本次跳过 ${styleSkipped} 个 <style> 块 —— 行为测试不断言样式）`)
        }
      })
    },
  }
}

const outDir = mkdtempSync(join(tmpdir(), 'offline-penalty-'))
const outFile = join(outDir, 'bundle.mjs')

await build({
  entryPoints: [join(here, 'test-offline-penalty.ts')],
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
  },
  alias: {
    // 更具体的条目要写在 `@` 之前（esbuild 按顺序匹配）
    '@/utils/request': join(here, 'test-stub-request-routed.ts'),
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('挂机惩罚（离线收益 ×0.1）· 规则展示回归测试（真实组件）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

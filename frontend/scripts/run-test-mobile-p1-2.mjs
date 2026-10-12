/**
 * 文件路径: frontend/scripts/run-test-mobile-p1-2.mjs
 * 用途: 打包并运行 scripts/test-mobile-p1-2.ts（P1-2 频道页手机端 + 贷款 Sheet）。
 *
 * ★★ 关键顺序：先装 DOM，再 import 被测代码（@vue/runtime-dom 在模块初始化时抓 document）。
 *
 * ★ 替身（只两个叶子依赖，其余全是真实产品代码）
 *     · `@/components/KLine/KLineChart.vue` → 占位（真实图表需要 canvas）
 *     · `@/utils/websocket`                → 空实现（避免测试里真去连不存在地址）
 *   被测的是真实 `ChannelPlay.vue` / `LoanModal.vue` / `LoanForm.vue` / 全部 store。
 *
 * 用法: node scripts/run-test-mobile-p1-2.mjs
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

const outDir = mkdtempSync(join(tmpdir(), 'mobile-p1-2-test-'))
const outFile = join(outDir, 'bundle.mjs')

await build({
  entryPoints: [join(here, 'test-mobile-p1-2.ts')],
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
    // ★ Vite 的 import.meta.env 必须补齐（esbuild 不会自动提供）——
    //   game/channel store 的 WS 路径与调试开关会读它。
    'import.meta.env.DEV': 'false',
    'import.meta.env.PROD': 'true',
    'import.meta.env.MODE': '"test"',
    'import.meta.env.SSR': 'false',
    'import.meta.env.VITE_API_BASE_URL': '""',
    'import.meta.env.VITE_WS_URL': '""',
    __PROJECT_ROOT__: JSON.stringify(root.replace(/\\/g, '/')),
  },
  alias: {
    // ⚠️ 更具体的条目必须写在 `@` 之前（esbuild 按顺序匹配）
    '@/utils/request': join(here, 'test-stub-request-routed.ts'),
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@/utils/websocket': join(here, 'test-stub-websocket.ts'),
    '@/components/KLine/KLineChart.vue': join(here, 'test-stub-kline.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

process.env.__PROJECT_ROOT__ = root.replace(/\\/g, '/')

console.log('P1-2 行为测试：真实频道页 + 真实贷款弹窗（只替 K 线画布与 WS）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

await import(pathToFileURL(outFile).href)

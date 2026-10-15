#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/run-test-director-script.mjs
 * 用途: 运行「导演剧本库（一键加载剧情）」前端行为测试。
 *
 * 与其它 runner 一致：esbuild 打包 → 临时目录 → 导入执行。
 * 替身只换两样：网络（test-stub-request-routed）与 Element Plus。
 * api / store / 组件全部保持真实。
 *
 * 用法: npm run test:director-script
 */

import { build } from 'esbuild'
import { compileScript, parse } from '@vue/compiler-sfc'
import { createHash } from 'node:crypto'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { installDom } from './dom-shim.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '..')

/**
 * 极简 Vue SFC 插件（与其它 runner 同一实现）。
 *
 * ★ 必须要有：本测试挂载**真实的 .vue 组件**，而 esbuild 默认不认识 .vue。
 */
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

const outDir = mkdtempSync(join(tmpdir(), 'director-script-'))
const outFile = join(outDir, 'bundle.mjs')

// ★★ 临时目录自清理（项目纪律：runner 必须在退出时清理，否则会把磁盘写满）
//   必须注册到 process.on('exit')：测试脚本末尾会调 process.exit()，
//   它**会**触发 exit 处理器，而写在 await import(...) 之后的清理代码不会被执行。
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
  entryPoints: [join(here, 'test-director-script.ts')],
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
    // ★ Vite 的 import.meta.env 必须补齐（esbuild 不会自动提供）
    'import.meta.env.DEV': 'false',
    'import.meta.env.PROD': 'true',
    'import.meta.env.MODE': '"test"',
    'import.meta.env.SSR': 'false',
    'import.meta.env.VITE_API_BASE_URL': '""',
    'import.meta.env.VITE_WS_URL': '""',
    // 测试里有「读源码做接线断言」；产物在临时目录，用 import.meta.url 推路径是错的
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

console.log('导演剧本库（一键加载剧情）· 前端行为测试')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ② 再导入并运行
await import(pathToFileURL(outFile).href)

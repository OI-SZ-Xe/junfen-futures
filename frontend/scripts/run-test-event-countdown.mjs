/**
 * 文件路径: frontend/scripts/run-test-event-countdown.mjs
 * 用途: 打包并运行 scripts/test-event-countdown.ts（事件倒计时组件的回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   与其它 run-test-*.mjs 同一个理由（@vue/runtime-dom 在初始化时就抓 document）。
 *
 * ★ 本 runner 是全部 runner 里**替身最少**的一个：**一个替身都没有**
 *   · 被测组件 EventCountdown.vue 只吃 props，不请求接口、不建 WebSocket；
 *   · 因此不需要 `@/utils/request` 假 HTTP 层，也不需要 element-plus 记录器。
 *   替身越少，越不容易出现「桩失真导致假绿/假红」（docs/09 S20/S24）。
 *   ⚠️ 下面仍然保留 `@` 别名 —— G 段要 readFileSync 读源码做接线断言，
 *      而组件内部若有任何 `@/...` 导入，没有别名会打包失败。
 *
 * ★ 注入 `__PROJECT_ROOT__`：产物在临时目录，用 import.meta.url 推路径是错的
 *   （只有**裸标识符**才会被 esbuild 的 define 替换）。
 *
 * 用法: node scripts/run-test-event-countdown.mjs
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

const outDir = mkdtempSync(join(tmpdir(), 'event-countdown-'))
const outFile = join(outDir, 'bundle.mjs')

// ★★ 临时目录自清理：必须注册到 process.on('exit')，且**在 import 之前**。
//   为什么不能写在 import 之后：测试脚本末尾会 process.exit() ——
//   它会**当场终结进程**，写在 await import(...) 后面的清理代码根本执行不到。
//   而 process.exit() **会触发** exit 处理器，所以两者可以共存。
//   背景（2026-10-14 真实发生）：这批 runner 曾一次性留下 536 个临时目录、
//   占掉 1.48 GB。
function cleanupOutDir() {
  try {
    rmSync(outDir, { recursive: true, force: true })
  } catch {
    // 清理失败绝不影响测试结论（退出码已由测试脚本决定）
  }
}
// 另一道保险：注册到 process.on('exit') —— 只在**卸载后**才需要，但注册成本为零。
process.on('exit', cleanupOutDir)
for (const _sig of ['SIGINT', 'SIGTERM']) {
  process.on(_sig, () => {
    cleanupOutDir()
    process.exit(1)
  })
}

await build({
  entryPoints: [join(here, 'test-event-countdown.ts')],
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
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('事件倒计时（EventCountdown.vue）· 组件级回归测试')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
//   ⚠️ import 之后不要再写清理代码 —— 测试脚本会 process.exit()，
//      那一行永远执行不到（清理已注册到上面的 process.on('exit')）。
await import(pathToFileURL(outFile).href)

/**
 * 文件路径: frontend/scripts/run-test-channel-wallet.mjs
 * 用途: 打包并运行 scripts/test-channel-wallet.ts（频道资金独立 · 前端行为测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   @vue/runtime-dom 在模块初始化时就把 `document` 抓进闭包。若先 import 再装 DOM，
 *   所有 createElement 都会在 null 上调用。因此：
 *     ① installDom()
 *     ② esbuild 打包（Vue / Pinia / vue-router / 真实组件 / 真实 store / 真实 api 全打进去）
 *     ③ await import(打包产物)
 *
 * ★ 两处替身（其余全是真实产品代码）
 *     · `@/utils/request` → **可编程的假 HTTP 层**（见 test-stub-request-routed.ts）
 *     · `element-plus`     → 记录 ElMessage / ElMessageBox 调用
 *
 *   ⚠️ **不**替身 `@/api/*`：本轮要验的正是「api → store → 组件」这条链上
 *      参数有没有带上（channel_id），替掉 api 就等于把要验的东西一起替掉。
 *      因此测试断言的是 `calls`（实际发出去的请求）。
 *
 * ★ 忽略 `<style>` 块：本测试断言行为（发了什么请求、显示什么），样式不参与；
 *   打印出来避免「以为验过样式」。
 *
 * 用法: node scripts/run-test-channel-wallet.mjs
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

/** 极简 SFC 插件（与 test-kline-hover / test-loan-form / test-channel-reentry 同一套做法） */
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

const outDir = mkdtempSync(join(tmpdir(), 'channel-wallet-test-'))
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

await build({
  entryPoints: [join(here, 'test-channel-wallet.ts')],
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
    // 测试里有几段「读源码做接线断言」；产物在临时目录，用 import.meta.url 推路径是错的，
    // 因此把项目根注入成常量（与 run-test-channel-reentry 同一做法）。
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

// ★ 把项目根挂到 process.env：测试里读源码做接线断言要用它
//   （define 的 __PROJECT_ROOT__ 在测试文件里可用，但那需要测试自己能读；
//    两处都提供，哪条路径先到都能工作。）
process.env.__PROJECT_ROOT__ = root.replace(/\\/g, '/')

console.log('频道资金独立（前端）行为测试：真实组件 + 真实 store + 真实 api，只把网络换成假的')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

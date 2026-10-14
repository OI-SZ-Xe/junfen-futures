/**
 * 文件路径: frontend/scripts/run-test-market-circuit.mjs
 * 用途: 打包并运行 scripts/test-market-circuit.ts（行情熔断前端回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   与其它 run-test-*.mjs 同一理由（@vue/runtime-dom 初始化时就会抓 document）。
 *
 * ★ 替身只有两个（其余全是真实产品代码）
 *     · `@/utils/request` → 可编程假 HTTP 层
 *     · `element-plus`     → 记录器
 *   ★ **WS 也不需要替身**：测试直接用真实的 action
 *     `gameStore.ingestPrices(...)` / `gameStore.handleCircuitBreaker(...)`，
 *     它们就是 `ws.on('tick'|'snapshot'|'circuit_breaker', ...)` 的处理体。
 *
 * ★ 注入 `__PROJECT_ROOT__`：F 段要“读源码做接线断言”，
 *   而产物在临时目录，用 import.meta.url 推路径是错的（裸标识符才会被 define 替换）。
 *
 * 用法: node scripts/run-test-market-circuit.mjs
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

const outDir = mkdtempSync(join(tmpdir(), 'market-circuit-'))
const outFile = join(outDir, 'bundle.mjs')

// ★★ 临时目录清理：**必须在 import 之前注册到 process.on('exit')**。
//
// ★ 为什么不能写在 import 之后（我第一版就这么写，**没生效**）：
//   测试脚本末尾调了 process.exit(0) —— 它会**当场终结进程**，
//   写在 await import(...) 后面的代码根本执行不到。
//   而 process.on('exit') 的处理器在 process.exit() 时**也会执行**。
//
// ★ 为什么需要清理：本项目所有 run-test-*.mjs 都在 os.tmpdir() 下 mkdtemp
//   一个目录、每次约 4~5 MB，而**从不清理**；日积月累后 C 盘被写满
//   （2026-10-14 真实发生：一次性删掉 **536 个**历史目录、释放 **1.48 GB**）。
//   本 runner 是第一个带自清理的；其余 17 个已在同日按同一模式统一补上。
//
// 实测覆盖（2026-10-14，五种退出方式）：
//   · process.exit(0) / process.exit(1)   → ✅ 清理（exit 处理器）
//   · 未捕获异常（throw）                 → ✅ 清理（exit 处理器）
//   · Ctrl+C（SIGINT）                    → ✅ 清理（下面的处理器）
//   ⚠️ Windows 上 process.kill(pid,'SIGTERM') 会**直接终止进程、不跑处理器**
//      （Node 文档：SIGTERM 在 Windows 不受支持）。这是平台限制，不是代码缺陷；
//      下面的 SIGTERM 处理器在 Linux/macOS 与 CI 上是有效的。
function cleanupTemp() {
  try {
    rmSync(outDir, { recursive: true, force: true })
  } catch {
    // 清理失败绝不影响测试结论
  }
}
process.on('exit', cleanupTemp)
for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => {
    cleanupTemp()
    process.exit(1)
  })
}

await build({
  entryPoints: [join(here, 'test-market-circuit.ts')],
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

console.log('行情熔断前端回归测试（真实 store + 真实组件）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
//   ⚠️ import 之后不要再写清理代码 —— 测试脚本会 `process.exit()`，
//      那一行永远执行不到（清理已注册到上面 process.on('exit')）。
await import(pathToFileURL(outFile).href)

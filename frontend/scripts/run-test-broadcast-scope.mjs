#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/run-test-broadcast-scope.mjs
 * 用途: 运行「行情帧不跨域（插针后价格来回跳的修复）」前端行为测试。
 *
 * 做法与其它 runner 一致：esbuild 打包 → 临时目录 → 导入执行。
 * 唯一特殊之处：把 `@/utils/websocket` 换成**记录器替身**
 * （test-stub-ws-recorder.ts），这样测试能拿任意信封手动投递行情帧 ——
 * 这正是在测试里复现「同一个客户端收到两套行情」的关键。
 *
 * 用法: npm run test:broadcast-scope
 * 退出码 0 = 通过
 */

import { build } from 'esbuild'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { installDom } from './dom-shim.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '..')

const outDir = mkdtempSync(join(tmpdir(), 'broadcast-scope-'))
const outFile = join(outDir, 'bundle.mjs')

// ★★ 临时目录自清理（2026-10-14 统一补上，见 docs/08 A253 补记二）
//
// 为什么必须注册到 process.on('exit')：
//   测试脚本末尾会调 process.exit(0) —— 它会**当场终结进程**，
//   写在 await import(...) 之后的清理代码根本执行不到（第一版就这么写，没生效）。
//   而 process.exit() **会触发** exit 处理器，所以两者可以共存。
//
// 为什么需要：每个 runner 都在 os.tmpdir() 下 mkdtemp 一个目录（约 4~5 MB）
//   而从不清理；日积月累把磁盘写满
//   （2026-10-14 真实发生：一次性删掉 536 个历史目录、释放 1.48 GB）。
//   清理失败绝不影响测试结论（退出码已由测试脚本决定）。
//
// 实测覆盖（2026-10-14，五种退出方式）：
//   · process.exit(0) / process.exit(1)   → ✅ 清理（exit 处理器）
//   · 未捕获异常（throw）                 → ✅ 清理（exit 处理器）
//   · Ctrl+C（SIGINT）                    → ✅ 清理（下面的处理器）
//   ⚠️ Windows 上 process.kill(pid,'SIGTERM') 会**直接终止进程、不跑处理器**
//      （Node 文档：SIGTERM 在 Windows 不受支持）。这是平台限制，不是代码缺陷；
//      下面的 SIGTERM 处理器在 Linux/macOS 与 CI 上是有效的。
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
  entryPoints: [join(here, 'test-broadcast-scope.ts')],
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
    //   频道 store 里写的是 `debug: import.meta.env.DEV`，缺了会直接抛 TypeError。
    'import.meta.env.DEV': 'false',
    'import.meta.env.PROD': 'true',
    'import.meta.env.MODE': '"test"',
    'import.meta.env.SSR': 'false',
    'import.meta.env.VITE_API_BASE_URL': '""',
    'import.meta.env.VITE_WS_URL': '""',
    // 测试里有几段「读源码做接线断言」；产物在临时目录，用 import.meta.url 推路径是错的
    __PROJECT_ROOT__: JSON.stringify(root.replace(/\\/g, '/')),
  },
  alias: {
    // 更具体的条目要写在 `@` 之前（esbuild 按顺序匹配）
    // ★ 记录器替身：只把「建连接」变成空操作，并记录处理器（见 stub 文件头）
    '@/utils/websocket': join(here, 'test-stub-ws-recorder.ts'),
    '@/utils/request': join(here, 'test-stub-request-routed.ts'),
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [],
  external: [],
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('行情帧不跨域（插针后价格来回跳的修复）· 前端行为测试')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ② 再导入并运行
await import(pathToFileURL(outFile).href)

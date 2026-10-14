/**
 * 文件路径: frontend/scripts/run-test-admin-user-ops.mjs
 * 用途: 打包并运行 scripts/test-admin-user-ops.ts（P25：删用户/改余额/批量清理）。
 *
 * ★ 与其它 run-test-*.mjs 同一套路：
 *     ① runner 先装 DOM（**只装一次** —— 测试包里会再 import 一份 dom-shim，
 *        再装一次会造出第二个 document，Teleport 的内容就查不到了）；
 *     ② esbuild 打包测试入口（含 Vue SFC 编译）；
 *     ③ 动态 import 执行。
 *
 * ★ 本测试**不替换** `@/utils/request`：
 *   A 段要验证真实的 url / 方法 / 字段名，替换掉就变成“测替身”了。
 *   改用**在真实实例上装假 adapter**（彩排那轮踩过：给 `axios.defaults.adapter`
 *   赋值对内部 `axios.create()` 实例无效）。
 *
 * 用法: node scripts/run-test-admin-user-ops.mjs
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

function vuePlugin() {
  let styleSkipped = 0
  let teleportPatched = 0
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
        // Teleport 在 DOM 桩里没有 `<teleport>` 目标元素可依附时会告警；
        // 统计一下（不影响断言，只为把噪音显式化）。
        if (/Teleport|teleport/.test(script.content)) teleportPatched += 1
        return { contents: script.content, loader: 'ts', resolveDir: dirname(args.path) }
      })
      buildApi.onEnd(() => {
        if (styleSkipped > 0) {
          console.log(`（提示：本次跳过 ${styleSkipped} 个 <style> 块 —— 行为测试不断言样式）`)
        }
        if (teleportPatched > 0) {
          console.log(`（提示：${teleportPatched} 个组件使用 Teleport；DOM 桩会把它挂到 body）`)
        }
      })
    },
  }
}

const outDir = mkdtempSync(join(tmpdir(), 'admin-user-ops-'))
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
  entryPoints: [join(here, 'test-admin-user-ops.ts')],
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
    'import.meta.env': JSON.stringify({
      VITE_API_BASE_URL: '/api',
      MODE: 'test',
      DEV: false,
      PROD: true,
      SSR: false,
    }),
  },
  alias: {
    'element-plus': join(here, 'test-stub-element-plus.ts'),
    '@': join(root, 'src'),
  },
  plugins: [vuePlugin()],
  external: [],
  banner: {
    js: "import { createRequire as __createRequire } from 'node:module'; const require = __createRequire(import.meta.url);",
  },
  logLevel: 'warning',
})

// ① 先装 DOM（必须在 import Vue 之前）
installDom()

console.log('P25 回归测试（删用户 / 改余额 / 批量清理）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ② 再导入并运行
await import(pathToFileURL(outFile).href)

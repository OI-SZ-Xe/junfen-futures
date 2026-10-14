/**
 * 文件路径: frontend/scripts/run-test-mobile-p1.mjs
 * 用途: 打包并运行 scripts/test-mobile-p1.ts（P1 补丁行为测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**（@vue/runtime-dom 在模块初始化时
 *   就把 document 抓进闭包）。因此：① installDom() → ② esbuild 打包 → ③ import 产物。
 *
 * ★ 与 P0 测试的**唯一区别**：这里额外替了两个“与断言无关”的叶子/外部依赖：
 *     · `@/utils/websocket` → 空实现（避免真的去 new WebSocket(不存在地址)
 *       然后触发重连定时器，留下异步噪音）
 *     · `@/components/KLine/KLineChart.vue` → 占位组件（lightweight-charts 需要
 *       真实画布；而本轮断言的锚点在 Home.vue 自己身上）
 *   其余**全是真实产品代码**（Home.vue / AppDrawer / MobileOrderPanel /
 *   MobilePositionList / MarketList / MobileBottomNav / AppHeader / AppSidebar /
 *   MobileMenuSheet / AppTour / 全部 store 与 utils）。
 *
 * 用法: node scripts/run-test-mobile-p1.mjs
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

const outDir = mkdtempSync(join(tmpdir(), 'mobile-p1-test-'))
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
  entryPoints: [join(here, 'test-mobile-p1.ts')],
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
    // ★★ `import.meta.env` 必须一并定义（否则运行时报
    //   `Cannot read properties of undefined (reading 'DEV')`）。
    //   本测试会挂载真实 Home.vue → gameStore.connect() 里读了
    //   `import.meta.env.DEV`（决定 WS 调试日志）。
    //   esbuild 不会自动提供 Vite 的这套常量 —— 其它测试没挂 Home 所以一直没暴露。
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

// ★ 项目根：测试里读源码做接线断言要用它
process.env.__PROJECT_ROOT__ = root.replace(/\\/g, '/')

console.log('P1 补丁行为测试：真实组件 + 真实 store（只替网络 / WS / K 线画布）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

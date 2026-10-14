/**
 * 文件路径: frontend/scripts/run-test-director-apply-entry.mjs
 * 用途: 打包并运行 scripts/test-director-apply-entry.ts（「申请成为导演」入口回归测试）。
 *
 * ★★ 关键顺序：**先装 DOM，再 import 被测代码**
 *   @vue/runtime-dom 在模块初始化时就把 `document` 抓进闭包。若先 import 再装 DOM，
 *   所有 createElement 都会在 null 上调用。因此：
 *     ① installDom()
 *     ② esbuild 打包（Vue / Pinia / vue-router / 真实组件 / 真实路由表全打进去）
 *     ③ await import(打包产物)
 *
 * ★ 两处替身（其余全是真实产品代码）
 *     · `@/utils/request` → **可编程的假 HTTP 层**（登录/注册页挂载要拉 /symbols）
 *     · `element-plus`     → 记录 ElMessage/ElMessageBox + 提供 el-slider 等全局组件桩
 *
 *   ⚠️ **不**替身 `@/router/routes`：本测试的基准就是**真实路由表**
 *      （路径、名字、requiresAuth 全从产品取）。替掉它等于把要验的东西一起替掉，
 *      测试会变成「在验我自己的假路由表」。
 *
 * ★ 忽略 `<style>` 块：本测试断言「有没有入口 / 点了跳到哪」，样式不参与；
 *   打印出来避免「以为验过样式」。
 *
 * 用法: node scripts/run-test-director-apply-entry.mjs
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

/**
 * 极简 SFC 插件（与其它 run-test-*.mjs 同一套做法）。
 *
 * ★★ 与其它 runner 的**唯一差别：`hoistStatic: false`**（必须说明，否则看起来像随手加的）
 *
 *   背景：帮助页（HelpView.vue）的模板里有 **多个大块纯静态子树**，编译器会把它们
 *   **字符串化**成 `_createStaticVNode("<div>…</div>")`（实测 8 处），而运行时
 *   `createStaticVNode` 走的是 `insertStaticContent()` —— 它需要
 *   `document.createElement('template').content` **并真的解析那段 HTML**。
 *
 *   而本项目的 DOM 桩明确声明「innerHTML 只记录字符串、不解析成节点树」
 *   （见 dom-shim.mjs 文件头的边界说明）。两者相遇的后果是：
 *     `TypeError: Cannot read properties of undefined (reading 'firstChild')`
 *     at insertStaticContent —— 挂在“挂载帮助页”这一步，与业务逻辑无关。
 *
 *   两种修法：
 *     ① 给桩写一个 HTML 解析器 —— **拒绝**。手写解析器正是本项目反复踩到的
 *        「结果错了但看起来是绿的」那类风险（解析不准 ⇒ DOM 不对 ⇒ 断言假绿/假红）。
 *     ② 在**测试**编译时关掉静态提升 —— **采用**。
 *        它只影响编译期优化，Vue 保证渲染结果等价（同一棵 vnode 树，只是不缓存）；
 *        生产构建（vite）**不受影响**（那里的 hoistStatic 仍是默认值）。
 *        代价：测试里的模板比生产多一层“普通 vnode”，但这恰恰是桩已经支持的那一层。
 *
 *   ⚠️ 若将来另一个 runner 也挂载了「含大块静态子树」的页面，它也会遇到同一个崩溃 ——
 *      修法就是把这行 `hoistStatic: false` 抄过去。崩溃是**响亮**的（TypeError），
 *      不会静默变绿，所以这个坑不会藏很久。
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
              // ★ 见上方长注释：DOM 桩不支持 insertStaticContent 所需的 HTML 解析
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

const outDir = mkdtempSync(join(tmpdir(), 'director-apply-entry-'))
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
  entryPoints: [join(here, 'test-director-apply-entry.ts')],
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
    // E 段要「读源码做接线断言」；产物在临时目录，用 import.meta.url 推路径是错的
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

console.log('「申请成为导演」入口回归测试（真实组件 + 真实路由表）')
console.log(`（打包入口 → 临时文件，${outDir}）`)

// ③ 再导入并运行
await import(pathToFileURL(outFile).href)

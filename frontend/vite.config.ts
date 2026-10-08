// 文件路径: frontend/vite.config.ts
// 用途: Vite 构建与开发服务器配置。
//
// 设计说明
// ------------------------------------------------------------------
// 【@ 别名】
//   指向 src。tsconfig.json 里的 paths 也必须同步声明，否则编辑器/类型检查
//   认不出 @/xxx（构建能过、IDE 报红，属于最常见的「两边不一致」问题）。
//   路径用 fileURLToPath(new URL(...)) 而不是 __dirname：
//   本文件是 ESM（package.json 里有 "type": "module"），__dirname 不存在。
//
// 【dev server 代理】
//   /api → localhost:8000（后端 REST），/ws → localhost:8000（WebSocket）
//   为什么要代理而不是直接写死后端地址：
//     · 浏览器同源策略下，前端 localhost:5173 调后端 localhost:8000 属于跨域，
//       后端虽已配 CORS，但 Cookie / 预检 / 重定向都会变复杂；
//     · WebSocket 走代理后，前端代码里连的是 ws://localhost:5173/ws/game，
//       与生产（同域）完全一致 —— 一份代码两边都能跑。
//   ⚠️ /ws 必须显式写 ws: true，否则代理只处理 HTTP，WebSocket 握手会被 400 拒绝。
//
// 【Element Plus 按需引入】
//   两个插件分工不同，缺一不可：
//     · unplugin-vue-components + ElementPlusResolver
//         → 模板里出现的 <el-button> 等**组件**自动注册并按需引入其样式；
//     · unplugin-element-plus
//         → script 里显式 import 的 **JS API**（ElMessage / ElMessageBox 等）
//           自动补上样式（这类 API 不经过模板，Components 插件管不到）。
//   刻意**不启用** unplugin-auto-import 自动导入 vue / vue-router 的 API：
//   那样会让 ref / computed 变成「凭空出现」的全局变量，必须依赖生成出来的
//   auto-imports.d.ts 才不报类型错 —— 生成文件缺失时（如刚 clone 的项目、
//   CI 里只跑 typecheck）会满屏 undefined。显式 import 更稳、也更好读。

import { fileURLToPath, URL } from 'node:url'

import vue from '@vitejs/plugin-vue'
import ElementPlus from 'unplugin-element-plus/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'
import Components from 'unplugin-vue-components/vite'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => {
  // loadEnv 读取 .env / .env.[mode] 里的变量（第三个参数传 '' 表示不限定 VITE_ 前缀，
  // 但这里只用到 VITE_ 开头的，故传 'VITE_' 更明确）
  const env = loadEnv(mode, process.cwd(), 'VITE_')

  // 后端地址：默认 localhost:8000；部署时可用 VITE_PROXY_TARGET 指向真实后端
  const proxyTarget = env.VITE_PROXY_TARGET || 'http://localhost:8000'
  // ws:// 与 http:// 的协议要对应，否则代理转发 WebSocket 时会失败
  const wsTarget = proxyTarget.replace(/^http/, 'ws')

  return {
    plugins: [
      vue(),

      // JS API（ElMessage 等）的按需样式
      ElementPlus({ useSource: false }),

      // 模板组件的按需注册 + 按需样式
      Components({
        resolvers: [ElementPlusResolver()],
        // dts 路径与脚手架里已有的空文件保持一致（首次 dev/build 时自动生成）
        dts: 'components.d.ts',
        // 自己的组件也自动注册（src/components/ 下的组件在模板里可直接用）
        dirs: ['src/components'],
        extensions: ['vue'],
        deep: true,
      }),
    ],

    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },

    server: {
      host: true, // 允许局域网访问（手机端调试 / 拍摄时用手机打开）
      port: 5173,
      strictPort: false,
      proxy: {
        '/api': {
          target: proxyTarget,
          changeOrigin: true,
          // 不 rewrite：后端路由本身就带 /api 前缀（settings.API_PREFIX）
        },
        '/ws': {
          target: wsTarget,
          ws: true, // ★ 必须：否则 WebSocket 升级请求不会被代理
          changeOrigin: true,
        },
      },
    },

    build: {
      outDir: 'dist',
      sourcemap: mode !== 'production', // 生产不打 sourcemap（体积 + 源码外泄）
      chunkSizeWarningLimit: 1200, // ECharts / Element Plus 体积本就较大
      rollupOptions: {
        output: {
          /**
           * 手动分包（函数式）：只把少量「体积大、不常变」的库单独拆出来。
           *
           * ★★ 绝对不要在这里给 element-plus 归组（实测数据）★★
           *   本步实测发现：无论是对象写法 `{ element: ['element-plus'] }` 还是函数式
           *   按路径归组，**只要 element-plus 被指定到一个具名 chunk，它的整包就会被拉进产物**。
           *
           *   实测（同一份源码，只改 manualChunks）：
           *     manualChunks: undefined                 → JS 合计 537 kB（无 element chunk）
           *     把 element-plus 归组到 'element'        → JS 合计 1309 kB（element chunk 938 kB）
           *   938 kB 里可以搜到 el-upload / el-carousel / el-tree / ElDatePicker ——
           *   全是本项目从未使用的组件。
           *
           *   根因：element-plus 的入口 `es/index.mjs` 是个 barrel（重新导出全部组件）。
           *   不手动分包时，Rollup 能跨模块 tree-shake 掉 barrel 里用不到的部分；
           *   一旦把它归入具名 chunk，那个 chunk 的模块集合就被提前固定，
           *   barrel 的未使用分支保不住 —— 于是“按需引入”被静默架空，
           *   而构建日志一条警告都没有。
           *
           *   不手动分包时，Rollup 的自动分包已经把 element 的部件拆得不错了
           *   （构建产物里能看到 el-alert-xxxx.js 这类独立 chunk），因此什么都不用做。
           *
           * 保留 vue 与 charts 两组：它们没有上述 barrel 问题（实测不影响体积），
           * 拆出来能让主包更小、缓存命中率更高。
           *
           * ⚠️ 正则带 node_modules 前缀并同时处理两种分隔符：
           *    只匹配包名开头会把 `some-lib/vue/xxx` 这类同名子目录误判。
           */
          manualChunks(id: string) {
            if (!id.includes('node_modules')) {
              return undefined
            }

            // 图表：按**库**拆开，**不要**把它们归到同一个 chunk。
            //
            // ★★ 实测（本步发现）：把 lightweight-charts 与 echarts 归到同一个 'charts'
            //    chunk 会让**首页因为要画 K 线，而顺带下载 ECharts**。
            //
            //    原因：manualChunks 归组后，两者的模块被放进**同一个文件**。
            //    首页的 K 线图 import lightweight-charts → 浏览器必须下载整个 charts chunk
            //    → 里面有 485 kB 的 ECharts（首页根本用不到）。
            //    而 ECharts 只用在 /game/positions（资金曲线），那是个懒加载路由。
            //    归组把这个懒加载优势彻底抹掉了。
            //
            //    实测证据（dist 产物里的 chunk 依赖图）：
            //      归组前：Home 可达 chunk 含 charts-DPFTkArG.js（647 kB）
            //      按库拆开后：Home 只到 charts（lightweight-charts），
            //                  ECharts 只在进入 /game/positions 时下载
            //
            //    这与 F8（不要给 element-plus 归组）是**同一类问题**的不同表现：
            //      · element-plus 那次：归组打断了 barrel 的 tree-shaking（体积变大）
            //      · 这次：归组让两个不同页面的依赖强制同行（下载变多）
            //    结论：归组的粒度应该是「**同一个页面会一起用到的库**」，
            //         而不是「都是图形库」这种表面分类。
            if (/[\\/]node_modules[\\/](lightweight-charts)[\\/]/.test(id)) {
              return 'charts'
            }

            // ECharts 与它的渲染层 zrender（只被资金曲线用，懒加载路由）
            if (/[\\/]node_modules[\\/](echarts|zrender)[\\/]/.test(id)) {
              return 'echarts'
            }

            // Vue 全家桶
            if (/[\\/]node_modules[\\/](vue|vue-router|pinia|@vue)[\\/]/.test(id)) {
              return 'vue'
            }

            return undefined
          },
        },
      },
    },

    // 明确预构建依赖，避免首次 dev 时因动态引入而反复重新预构建（页面刷新）
    optimizeDeps: {
      include: ['vue', 'vue-router', 'pinia', 'axios', 'dayjs', 'element-plus'],
    },
  }
})

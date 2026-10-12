// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-director-apply-entry.ts
 * 用途: 【组件级 + 真实路由表】「申请成为导演」入口的回归测试。
 *
 * ★★ 被修的缺口（用户报告）
 *   「对于普通账户，怎么申请导演？我没看到申请部分」
 *
 *   实测结论：**功能三层齐备，唯独没有任何入口链接** ——
 *     · 后端  `POST /api/admin/director/apply`（公开接口，无需登录）    ✅
 *     · 页面  views/Auth/DirectorApply.vue（257 行，表单完整）          ✅
 *     · 路由  /director/apply（requiresAuth: false）                   ✅
 *     · 全站 指向它的 <router-link> / <a>                              ❌ **0 个**
 *   → 「任何人可申请成为导演」这条规则在界面里**完全不可达**，只能手输网址。
 *     属于本项目记录过的「数据在写、只缺出口」(docs/09 S2) 一类缺口。
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 Login.vue / Register.vue / HelpView.vue（真的挂载、真的渲染）
 *   · 真实 router/routes.ts 的**路由表**（只把 component 换成占位，避免拉进 echarts）
 *   唯一替身：`@/utils/request` → 可编程假 HTTP 层（登录页挂载要拉 /symbols）
 *
 *   ⚠️ 为什么不「读源码断言模板里有这个字符串」：
 *      那样只能证明**源码里写了**，证明不了「点了真的会跳」。
 *      本测试真的把组件挂起来、真的点那个链接、真的检查 router 当前路由。
 *
 * ★ 分段
 *   A 真实路由表：路径 / 名字 / 免登录（这是所有断言的基准）
 *   B 登录页：入口存在、指向正确、点击真的跳转
 *   C 注册页：同上
 *   D 帮助页：入口存在、指向正确、目录项与锚点对得上
 *   E 源码接线：用**路由名**而不是路径字面量（防路径漂移）
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

import Login from '../src/views/Auth/Login.vue'
import Register from '../src/views/Auth/Register.vue'
import HelpView from '../src/views/Help/HelpView.vue'
import { routes as REAL_ROUTES } from '../src/router/routes'
import { resetRoutes, setRoute } from './test-stub-request-routed'
import { registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

const CHECKS: Array<{ ok: boolean; label: string; extra?: string }> = []

function check(ok: boolean, label: string, extra = ''): void {
  CHECKS.push({ ok, label, extra })
  console.log(`  ${ok ? '✅' : '❌'} ${label}${extra ? ' — ' + extra : ''}`)
}

function section(title: string): void {
  console.log()
  console.log('='.repeat(88))
  console.log(title)
  console.log('='.repeat(88))
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/** 占位组件：不渲染任何业务内容，避免把 12 个页面（含 echarts）全拉进测试包 */
const Placeholder = { template: '<div />' }

/**
 * 用**真实路由表**建测试路由，但把每个 component 换成占位组件。
 *
 * ★ 为什么不手写一份迷你路由表：手写会与 router/routes.ts 漂移。
 *   比如产品的 director-apply 路径改了，测试却还按旧路径跑，永远绿。
 *   用真实表则路径/名字永远与产品一致（A 段还额外断言具体值）。
 *
 * ⚠️ 保留 `meta`：`meta.layout = 'blank'` 等字段被 App.vue 读，测试里不读，
 *    但保留成本为零，且能让「按 meta 做守卫」的断言（如果有）成立。
 */
const testRoutes = REAL_ROUTES.map((record) => ({
  path: record.path,
  name: record.name,
  meta: record.meta,
  component: Placeholder,
}))

/**
 * 挂载一个组件（真实 router + 真实 pinia）。
 *
 * :param options.loggedIn false 表示未登录（登录/注册页就是这种状态）
 */
async function mount(component: any, initialPath = '/', options: { stubElement?: boolean } = {}) {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const router = createRouter({ history: createMemoryHistory(), routes: testRoutes })
  const app = createApp(component)
  app.use(pinia)
  app.use(router)
  // el-slider / el-input-number 在真实构建里由 unplugin 全局注册，测试里要手动挂
  if (options.stubElement !== false) registerElementPlusStubs(app)

  await router.push(initialPath)
  // ⚠️ 注意：createMemoryHistory 下 router.push 之后 isReady() 会 resolve；
  //    但若 initialPath 匹配不到任何路由，`router.isReady()` 会**永远不 resolve**
  //    （本项目此前踩过：整段测试卡死、退出码 13，标题打印了但断言一条没跑）。
  //    这里 initialPath 全部用 '/' 或产品真实路径，均能匹配。
  await router.isReady()
  app.mount(container)

  return {
    container,
    app,
    router,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 收集页面里所有「申请导演」入口元素（用属性标记，不靠文案猜） */
function entriesOf(root: any) {
  return root.querySelectorAll('[data-director-apply-entry]')
}

/** 模拟点击（本项目 DOM 桩的 dispatchEvent 会沿 parentNode 冒泡） */
async function click(node: any): Promise<void> {
  node.dispatchEvent({ type: 'click' })
  await sleep(10)
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 真实路由表（所有断言的基准）')
  {
    const record = REAL_ROUTES.find((r) => r.name === 'director-apply')
    check(!!record, 'A1 路由表里有 director-apply')
    check(
      record?.path === '/director/apply',
      'A1 路径为 /director/apply',
      record?.path,
    )
    check(
      record?.meta?.requiresAuth !== true,
      'A2 该路由**不要求登录**（申请人此刻还没有账号 —— 加 requiresAuth 会让守卫把人踢到登录页，功能直接不可用）',
      String(record?.meta?.requiresAuth),
    )
    check(
      record?.meta?.layout === 'blank',
      'A2 使用 blank 布局（与登录页同级）',
      String(record?.meta?.layout),
    )

    // ★ 目标页面必须真的能加载（组件文件存在且能被 import）
    const applyModule = await import('../src/views/Auth/DirectorApply.vue')
    check(!!applyModule.default, 'A3 DirectorApply.vue 可加载（不是空文件）')

    // 路由表里没有重复的 director-apply（重复会让后者覆盖前者，静默改变行为）
    const dup = REAL_ROUTES.filter((r) => r.name === 'director-apply')
    check(dup.length === 1, 'A4 director-apply 在路由表里只出现一次（无重复定义）', String(dup.length))
  }

  // =====================================================================
  section('B 段 · 登录页入口')
  {
    resetRoutes()
    resetElementStub()
    // Login.vue 的 onMounted 会拉品种表（公开接口）→ 登记为良性响应。
    // ⚠️ 形状必须是 { symbols, total }（后端 SymbolListResponse）——
    //    写成 { items } 会被 loadSymbols 判为格式不合法、静默退到本地兜底表，
    //    测试仍然绿，但证明的就不是真实接口路径了。
    // ⚠️ 给**非空**品种表：返回空数组会被 loadSymbols 判为“格式不合法/为空”，
    //    静默退到本地兜底表并在 stderr 打一条 [symbol] 警告 ——
    //    虽然不影响本测试的断言，但**噪音会掩盖真正的失败**，所以这里给真实形状。
    setRoute('GET', '/symbols', () => ({
      symbols: [
        { code: 'MAT', name: '数学', type: 'subject', initial: 8, sigma: 0.001 },
        { code: 'CHN', name: '语文', type: 'subject', initial: 8, sigma: 0.001 },
        { code: 'CLS1', name: '素养班', type: 'class', initial: 80, sigma: 0.0005 },
      ],
      total: 3,
      type: null,
    }))

    const b = await mount(Login, '/login')
    const entries = entriesOf(b.container)
    check(entries.length === 1, 'B1 登录页有且仅有 1 个「申请导演」入口', `实际 ${entries.length}`)
    const link = entries[0]
    check(!!link, 'B1 入口元素存在')
    check(
      link?.getAttribute('href') === '/director/apply',
      'B1 链接指向 /director/apply',
      link?.getAttribute('href'),
    )
    check(
      link?.getAttribute('data-director-apply-entry') === 'login',
      'B2 入口带来源标记 login（便于排查「用户从哪进来的」）',
    )
    // 文案：用户提的是「想当导演？申请入口」
    const loginText = b.container.textContent
    check(loginText.includes('想当导演'), 'B3 页面文案含「想当导演」')
    check(loginText.includes('申请入口'), 'B3 页面文案含「申请入口」')

    // ★★ 真的点一下，看路由有没有变（这是本测试最重要的一条）
    await click(link)
    check(
      b.router.currentRoute.value.name === 'director-apply',
      'B4 ★ 点击后真的跳到 director-apply 路由',
      String(b.router.currentRoute.value.name),
    )
    check(
      b.router.currentRoute.value.path === '/director/apply',
      'B4 ★ 且路径为 /director/apply',
      b.router.currentRoute.value.path,
    )

    b.unmount()
  }

  // =====================================================================
  section('C 段 · 注册页入口')
  {
    resetRoutes()
    resetElementStub()
    setRoute('GET', '/symbols', () => ({
      symbols: [
        { code: 'MAT', name: '数学', type: 'subject', initial: 8, sigma: 0.001 },
        { code: 'CHN', name: '语文', type: 'subject', initial: 8, sigma: 0.001 },
        { code: 'CLS1', name: '素养班', type: 'class', initial: 80, sigma: 0.0005 },
      ],
      total: 3,
      type: null,
    }))

    const c = await mount(Register, '/register')
    const entries = entriesOf(c.container)
    check(entries.length === 1, 'C1 注册页有且仅有 1 个「申请导演」入口', `实际 ${entries.length}`)
    const link = entries[0]
    check(
      link?.getAttribute('href') === '/director/apply',
      'C1 链接指向 /director/apply',
      link?.getAttribute('href'),
    )
    check(
      link?.getAttribute('data-director-apply-entry') === 'register',
      'C2 入口带来源标记 register',
    )
    check(c.container.textContent.includes('想当导演'), 'C3 页面文案含「想当导演」')

    // ★ 注册页必须讲清「导演不是注册选项、也不能用现有用户名」
    //    —— 否则申请人会以为填完就生效 / 反复试已有用户名
    check(
      c.container.textContent.includes('另申请一个导演账号'),
      'C4 注册页文案说明「另申请一个导演账号」（而不是“升级为导演”）',
    )

    await click(link)
    check(
      c.router.currentRoute.value.name === 'director-apply',
      'C5 ★ 点击后真的跳到 director-apply 路由',
      String(c.router.currentRoute.value.name),
    )

    c.unmount()
  }

  // =====================================================================
  section('D 段 · 帮助页入口')
  {
    resetRoutes()
    resetElementStub()

    const d = await mount(HelpView, '/help')
    const entries = entriesOf(d.container)
    check(entries.length === 1, 'D1 帮助页有且仅有 1 个「申请导演」入口', `实际 ${entries.length}`)
    const link = entries[0]
    check(
      link?.getAttribute('href') === '/director/apply',
      'D1 链接指向 /director/apply',
      link?.getAttribute('href'),
    )
    check(
      link?.getAttribute('data-director-apply-entry') === 'help',
      'D2 入口带来源标记 help',
    )
    check(d.container.textContent.includes('成为导演'), 'D3 页面含「成为导演」标题')

    // 目录（chapters）里必须有 director 项，且正文有对应锚点 ——
    // 否则点了目录什么也不会发生（本项目此前有过「有入口但目标不存在」的教训）
    const tocButton = d.container
      .find('button')
      .find((btn: any) => btn.textContent.includes('成为导演'))
    check(!!tocButton, 'D4 左侧/顶部目录里有「成为导演」章节按钮')
    const anchor = d.container.querySelector('#help-director')
    check(!!anchor, 'D4 正文存在锚点 #help-director（保证目录可跳转）')

    // ★ FAQ 里要有一条回答「已有账号能不能直接变导演」——
    //    这正是用户实际问的那个问题，答案是“不能，只能另申请一个号”
    const faqText = d.container.textContent
    check(
      faqText.includes('我已经有账号了，能直接变成导演吗'),
      'D5 FAQ 含「已有账号能否直接变导演」一条（对应用户实际困惑）',
    )

    await click(link)
    check(
      d.router.currentRoute.value.name === 'director-apply',
      'D6 ★ 点击后真的跳到 director-apply 路由',
      String(d.router.currentRoute.value.name),
    )

    d.unmount()
  }

  // =====================================================================
  section('E 段 · 源码接线（用路由名，不写路径字面量 → 防漂移）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const files: Array<[string, string]> = [
      ['登录页', 'src/views/Auth/Login.vue'],
      ['注册页', 'src/views/Auth/Register.vue'],
      ['帮助页', 'src/views/Help/HelpView.vue'],
    ]

    for (const [label, rel] of files) {
      const src: string = readFileSync(join(root, rel), 'utf8')
      /**
       * 剥掉注释后的源码（HTML 注释 / 块注释 / 行注释）。
       *
       * ★★ 为什么 E1、E2 都必须基于剥完的结果（这是我真实踩到的坑）
       *   我第一版的 E1 是 `src.includes("name: 'director-apply'")`。
       *   而**本文件的说明注释里就写了**这个片段（“为什么用路由名”那一段）——
       *   于是把代码改成路径字面量后，注释里的那行仍然让 E1 保持**绿**。
       *   注入验证当场拆穿：注入②后只有 E2 变红，E1 纹丝不动。
       *   → 断言必须作用在**会执行的代码**上，不能把注释也算进去。
       *   （注意：
       *     · HTML 注释 `<!-- -->` 要剥；
       *     · JS 块注释 / 行注释要剥；
       *     · 但**不能**剥 `//` 开头的 URL 之类的“假注释”—— 本项目模板里没有这种写法，
       *       按行首 `//` 判已经够用。
       *   ）
       */
      const stripped = src
        .replace(/<!--[\s\S]*?-->/g, '')
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .replace(/^\s*\/\/.*$/gm, '')

      // ★ 必须用路由名 —— 这样路径改了也不会静默失效（基于剥完注释的代码）
      check(
        stripped.includes("name: 'director-apply'"),
        `E1 ${label}：跳转目标用**路由名** director-apply（不是路径）`,
      )
      // ★ 反向红线：三个页面里都**不许出现**该路径（那会形成第二个真源）。
      //   ★★ 这是收紧后的版本（原来只查「被引号包住的字面量」，太松）：
      //      宽松版会放过「写进用户可见文案里的路径」——那种同样会静默过时。
      //      实测：我曾在帮助页 FAQ 里写了「也可以直接打开页面地址 /director/apply」，
      //      产物级校验（在 dist 里搜该路径）把它抓了出来，现已删除该文案。
      //   ⚠️ 基于**剥完注释**的结果：源码注释里提到这个路径是允许的（讨论用）。
      check(
        !stripped.includes('/director/apply'),
        `E2 ${label}：代码与文案里都不出现 /director/apply（路由表是唯一真源）`,
      )
      // data-* 标记必须是真属性（不在注释里）——同理基于剥完的结果
      check(
        stripped.includes('data-director-apply-entry'),
        `E3 ${label}：入口带 data-director-apply-entry 标记（可被测试与排查工具定位）`,
      )
    }

    // 三处标记各不相同 —— 万一有人复制粘贴时忘记改来源标记，这条会红
    const markers = files.map(([, rel]) => {
      const src: string = readFileSync(join(root, rel), 'utf8')
      return (src.match(/data-director-apply-entry="([a-z]+)"/) || [])[1]
    })
    check(
      new Set(markers).size === 3 && markers.every(Boolean),
      'E4 三个页面的来源标记互不相同',
      markers.join(' / '),
    )
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  console.log(`结论：${CHECKS.length - failed.length}/${CHECKS.length} 项通过`)
  for (const c of failed) {
    console.log(`  ❌ ${c.label}${c.extra ? ' — ' + c.extra : ''}`)
  }
  console.log('='.repeat(88))
  if (failed.length > 0) process.exitCode = 1
}

await main()

// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-tour-replay.ts
 * 用途: 【组件级 + 纯逻辑测试】新手引导「重播直接跳到最好一步」的回归测试。
 *
 * ★★ 被修的 bug
 *   点「重播新手引导」（在帮助页 /help）→ 一路跳到最后的「开始吧」结束页。
 *   根因**不是** index 没重置、也不是 localStorage 完成标记，而是：
 *   引导每一步都要高亮一个 DOM 元素，而**帮助页一个引导目标都没有** ——
 *   原实现「找不到目标就 next()」（本意是兼容手机端抽屉布局），
 *   于是从欢迎页点一下「下一步」后，就连续跳过所有步骤、落到结束页。
 *
 * ★ 测试分三层（缺一层就测不出这个 bug）
 *   · 纯逻辑层：`decideMissingTarget` 的判定表（穷举输入组合）
 *   · 状态层：store 的重播重置 / 中止语义（连续重播两次都从第 1 步开始）
 *   · 组件层：把**真实 AppTour.vue** 挂起来，在「整页没有目标」的页面上点「下一步」，
 *     断言它**中止**而不是落到结束页，并且**玩家看到了提示**
 *
 * ★ 第 J 段是「注入复现」：把旧行为（一律 next）重演一遍，
 *   断言它**确实**会落到最后一步 —— 证明这套测试抓得住这个 bug，而不是碰巧全绿。
 */

import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import AppTour from '../src/components/Tour/AppTour.vue'
import { TOUR_STEPS } from '../src/components/Tour/steps'
import {
  TOUR_ABORT_REASON,
  decideMissingTarget,
  domTargetProbe,
  hasAnyVisibleTourTarget,
  queryVisibleBox,
  waitForAnyTourTarget,
  type TargetProbe,
} from '../src/components/Tour/guard'
import { useTourStore } from '../src/stores/tour'
import { STORAGE_KEYS, setItem } from '../src/utils/storage'
import { messages, resetElementStub } from './test-stub-element-plus'
import { setRect } from './dom-shim.mjs'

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

/**
 * 模拟「上次已经看完引导」。
 *
 * ★★ 必须走与**生产同一条写入路径**（项目既有纪律）
 *   store 里写的是 `setItem(TOUR_DONE, '1')`，而 setItem 会 `JSON.stringify` ——
 *   落到 localStorage 里的实际内容是带引号的 `"1"`，读取时再 `JSON.parse` 回来。
 *   测试若直接 `localStorage.setItem('jf:tour_done', '1')`（裸字符串），
 *   读出来会被 JSON.parse 成**数字 1**，于是 `=== '1'` 不成立、isDone() 永远是 false。
 *   （本测试第一版就踩了这个 —— 它自身就是这个纪律的反面教材。）
 */
function markDone(): void {
  setItem(STORAGE_KEYS.TOUR_DONE, '1')
}

/** 清除完成标记（同样走生产路径：store 的 clearDone 写的是空字符串） */
function clearDone(): void {
  setItem(STORAGE_KEYS.TOUR_DONE, '')
}

/** 造一个全新的 store（独立 pinia，避免用例之间互相污染） */
function freshStore() {
  const pinia = createPinia()
  setActivePinia(pinia)
  return { pinia, store: useTourStore() }
}

/**
 * 挂载**真实 AppTour.vue**。
 *
 * ★ 为什么必须挂真组件：这个 bug 的现场是「点击按钮 → 连续跳过 → 落到结束页」，
 *   纯逻辑测试测不出「是否落到了结束页」这个**组件行为**。
 */
async function mountTour() {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)
  const app = createApp(AppTour)
  app.use(pinia)
  app.mount(container)

  const store = useTourStore()

  return {
    container,
    store,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 在（Teleport 到 body 的）引导卡片里找按钮 */
function findButton(text: string) {
  return document.body.find('button').find((b: any) => b.textContent.includes(text)) ?? null
}

/** 模拟真实点击 */
async function click(node: any): Promise<void> {
  node.dispatchEvent({ type: 'click', target: node })
  await nextTick()
  await nextTick()
  await sleep(5)
}

/** 清掉所有引导目标元素（模拟「不在交易大厅」） */
function clearTargets(): void {
  for (const el of document.body.querySelectorAll('[data-tour]')) {
    el.parentNode?.removeChild(el)
  }
}

/** 造一个可见的引导目标（有尺寸且在视口内） */
function addVisibleTarget(name: string, rect = { top: 120, left: 120, width: 300, height: 200 }) {
  const el = document.createElement('div')
  el.setAttribute('data-tour', name)
  document.body.appendChild(el)
  setRect(el, rect)
  return el
}

// ===========================================================================
async function main(): Promise<void> {
  const total = TOUR_STEPS.length
  const targetStepCount = TOUR_STEPS.filter((s) => s.target !== null).length

  // =====================================================================
  section('A 段 · 连续重播两次 —— 都必须从第 1 步开始（用户点名要的那条）')
  {
    markDone()
    const { store } = freshStore()
    check(store.isDone() === true, '前置：完成标记已存在（模拟「看过一遍了」）')

    // ---- 第一次重播 ----
    store.start(true)
    check(store.index === 0, '第一次重播：index 重置为 0', `index=${store.index}`)
    check(store.progress === `1 / ${total}`, `第一次重播：进度显示「1 / ${total}」`, store.progress)
    check(store.isFirst === true, '第一次重播：处于第 1 步')

    // 模拟「上一次走完停在最后一步」的残留状态
    store.goTo(total - 1)
    check(store.index === total - 1, '中途走到最后一步（制造残留状态）')

    // ---- 第二次重播 ----
    store.start(true)
    check(store.index === 0, '★ 第二次重播：**仍然**从第 1 步开始', `index=${store.index}`)
    check(store.progress === `1 / ${total}`, `★ 进度回到「1 / ${total}」`, store.progress)
    check(store.missingSkips === 0, '自动跳过计数被清零')
    check(store.abortReason === null, '中止原因被清零')
  }

  // =====================================================================
  section('B 段 · 引导还开着时再点一次重播 —— 也应回到第 1 步')
  {
    const { store } = freshStore()
    store.start(true)
    store.goTo(4)
    check(store.index === 4, '先把引导停在中间步骤')
    const started = store.start(true)
    check(started === true, '重播返回 true（旧实现这里会因为 active 而 return false → 点了没反应）')
    check(store.index === 0, 'index 回到 0')
  }

  // =====================================================================
  section('C 段 · 中止 ≠ 完成（否则首登引导会永久失效）')
  {
    clearDone()
    const { store } = freshStore()
    store.start(true)
    store.abort(TOUR_ABORT_REASON.wrongPage)

    check(store.active === false, '中止后引导关闭')
    check(store.abortReason === TOUR_ABORT_REASON.wrongPage, '中止原因被记录下来（给玩家看）')
    check(store.isDone() === false, '★ 中止**不写**完成标记 —— 否则回到大厅再也不会有首登引导')
  }

  // =====================================================================
  section('D 段 · 自动跳过一步：不结束引导、不写完成标记')
  {
    clearDone()
    const { store } = freshStore()
    store.start(true)
    store.skipMissingStep()
    check(store.missingSkips === 1, '跳过计数 +1')
    check(store.index === 1, '下标前进 1 步')
    check(store.active === true, '引导仍在进行（跳过一步 ≠ 结束）')
    check(store.isDone() === false, '★ 没写完成标记（手机端跳 2 步不代表看完了）')

    // 下标夹取：即使在最后一步继续调用，也不能意外触发 finish()
    store.goTo(total - 1)
    store.skipMissingStep()
    check(store.index === total - 1, '最后一步继续跳过时下标被夹住')
    check(store.active === true && store.isDone() === false, '最后一步跳过也不会误触发 finish()')
  }

  // =====================================================================
  section('E 段 · decideMissingTarget 判定表（穷举 —— 这条最容易静默出错）')
  {
    const base = { targetVisible: false, anyTargetVisible: true, skippedCount: 1, targetStepCount: 6 }

    check(decideMissingTarget({ ...base, targetVisible: true }).action === 'show', '目标可见 → show')

    // ★ 核心：整页一个目标都没有 = 走错页面 → 必须中止（帮助页 bug 的根因）
    const wrongPage = decideMissingTarget({ ...base, anyTargetVisible: false })
    check(wrongPage.action === 'abort', '★ 整页无目标 → abort（旧实现在这里 skip → 一路跳到结束页）')
    check(wrongPage.reason === TOUR_ABORT_REASON.wrongPage, 'abort 带原因文案（绝不静默）')

    check(
      decideMissingTarget({ ...base, skippedCount: 2 }).action === 'skip',
      '部分目标缺失（手机端抽屉）→ skip',
    )
    const allSkipped = decideMissingTarget({ ...base, skippedCount: 6 })
    check(allSkipped.action === 'abort', '所有目标步骤都被跳过 → abort（而不是落到结束页）')
    check(allSkipped.reason === TOUR_ABORT_REASON.allSkipped, '第二种中止原因文案正确')
    check(
      decideMissingTarget({ ...base, skippedCount: 7 }).action === 'abort',
      '跳过数超过目标步数 → 仍然 abort（不越界、不静默）',
    )

    // 穷举所有组合并打印分布，确认没有「漏网」的输入
    const seen: Record<string, number> = {}
    for (const targetVisible of [true, false]) {
      for (const anyTargetVisible of [true, false]) {
        for (const skippedCount of [0, 1, 5, 6, 99]) {
          const { action } = decideMissingTarget({
            targetVisible,
            anyTargetVisible,
            skippedCount,
            targetStepCount: 6,
          })
          seen[action] = (seen[action] ?? 0) + 1
        }
      }
    }
    console.log(`    穷举 20 组输入 → 结果分布 ${JSON.stringify(seen)}`)
    check(
      seen.abort >= 1 && seen.skip >= 1 && seen.show >= 1,
      '三种动作都被覆盖到（判定表不是「只会返回一种」）',
    )
    check(
      Object.values(seen).reduce((a, b) => a + b, 0) === 20,
      '穷举覆盖 20 组输入，无遗漏',
    )
  }

  // =====================================================================
  section('F 段 · 探针与等待（DOM 可见性判定）')
  {
    clearTargets()

    // 不存在 → 不可见
    check(queryVisibleBox('[data-tour="nope"]') === null, '元素不存在 → 不可见')
    check(domTargetProbe('[data-tour="nope"]') === false, 'domTargetProbe：不存在 → false')

    // 存在但零尺寸（= 手机端抽屉里 v-show 隐藏的元素）→ 不可见
    const hidden = document.createElement('div')
    hidden.setAttribute('data-tour', 'hidden')
    document.body.appendChild(hidden)
    check(queryVisibleBox('[data-tour="hidden"]') === null, '存在但尺寸为 0（抽屉未打开）→ 不可见')
    hidden.parentNode?.removeChild(hidden)

    // 可见
    const visible = addVisibleTarget('market-list')
    check(domTargetProbe('[data-tour="market-list"]') === true, '有尺寸且在视口内 → 可见')
    check(hasAnyVisibleTourTarget() === true, '页面上存在可见引导目标 → true')

    // 完全落在视口外 → 不可见
    const offscreen = addVisibleTarget('kline', {
      top: window.innerHeight + 100,
      left: 0,
      width: 300,
      height: 200,
    })
    check(queryVisibleBox('[data-tour="kline"]') === null, '完全在视口下方 → 不可见')
    offscreen.parentNode?.removeChild(offscreen)
    visible.parentNode?.removeChild(visible)

    check(hasAnyVisibleTourTarget() === false, '目标被清空后 → false（帮助页场景）')

    // 注入探针（纯逻辑，不依赖 DOM）
    const flipAfter = (n: number): TargetProbe => {
      let calls = 0
      return () => {
        calls += 1
        return calls > n
      }
    }

    // ★ 探针是「按选择器询问」的：探针说 market-list 可见 → 就该返回 true。
    //   （本测试第一版把这条断言写反了：以为探针是「整体判定」而不是「逐选择器判定」。）
    check(
      hasAnyVisibleTourTarget((s) => s === '[data-tour="market-list"]') === true,
      '注入探针：只认 market-list → true（说明会对每个步骤的选择器逐个询问）',
    )
    check(
      hasAnyVisibleTourTarget((s) => s === '[data-tour="not-a-tour-target"]') === false,
      '注入探针：只认可一个**非引导目标**的选择器 → false',
    )
    check(hasAnyVisibleTourTarget(() => false) === false, '注入探针：全部不可见 → false')
    check(hasAnyVisibleTourTarget(() => true) === true, '注入探针：全部可见 → true')

    const t0 = Date.now()
    const timedOut = await waitForAnyTourTarget({ timeoutMs: 40, intervalMs: 5, probe: () => false })
    const elapsed = Date.now() - t0
    check(timedOut === false, '等待超时 → 返回 false（不抛异常、不卡死）')
    check(elapsed >= 30, `确实轮询到了超时（耗时 ${elapsed}ms）`)

    const okPoll = await waitForAnyTourTarget({ timeoutMs: 500, intervalMs: 5, probe: flipAfter(2) })
    check(okPoll === true, '目标稍后出现 → 等到 true（大厅渲染慢也能等到）')

    const immediate = await waitForAnyTourTarget({ timeoutMs: 50, intervalMs: 5, probe: () => true })
    check(immediate === true, '目标已存在 → 立即返回 true（不多等）')
  }

  // =====================================================================
  section('G 段 · 【组件级】在「整页没有引导目标」的页面上重播（帮助页现场）')
  {
    clearTargets()
    resetElementStub()
    markDone()

    const tour = await mountTour()
    // 本段开头调过 markDone()（模拟「上次已经看过 → 现在点重播」）
    const doneBefore = tour.store.isDone()
    check(doneBefore === true, '前置：完成标记存在（模拟「看过一遍再重播」）')

    tour.store.start(true) // = 点「重播新手引导」
    await nextTick()
    await nextTick()

    check(tour.store.active === true, '重播后引导已开始')
    check(tour.store.index === 0, '从欢迎页（第 1 步）开始')
    check(tour.store.current?.key === 'welcome', '当前是无目标的欢迎步')

    // 玩家点「下一步」—— 旧实现在这里开始连续跳过
    const nextBtn = findButton('下一步')
    check(nextBtn !== null, '找到「下一步」按钮')
    if (nextBtn) await click(nextBtn)

    check(tour.store.active === false, '★ 引导已中止（而不是停在结束页）')
    check(tour.store.abortReason === TOUR_ABORT_REASON.wrongPage, '中止原因是「需要在交易大厅进行」')
    check(
      tour.store.index === 1,
      '★ 停在**第 2 步**（触发中止的那一步），没有落到最后一步',
      `index=${tour.store.index}（最后一步是 ${total - 1}）`,
    )
    check(
      tour.store.isDone() === doneBefore,
      '中止没有改动完成标记（既不写、也不清）',
      `before=${doneBefore} after=${tour.store.isDone()}`,
    )
    check(
      messages.some((m) => m.text.includes('交易大厅')),
      '★ 玩家看到了可见提示（绝不静默消失）',
      messages.map((m) => `${m.kind}:${m.text}`).join(' | ') || '★ 一条提示都没有！',
    )

    // 重播第二次：仍然从第 1 步开始（用户点名要的断言，这里在组件层再验一次）
    tour.store.start(true)
    await nextTick()
    await nextTick()
    check(tour.store.index === 0, '★ 第二次重播：仍从第 1 步开始（组件层）')
    check(tour.store.abortReason === null, '重播时中止原因被清空')

    tour.unmount()
  }

  // =====================================================================
  section('H 段 · 【组件级】目标可见时应正常展示（不能因为加了守卫就误伤）')
  {
    clearTargets()
    resetElementStub()
    markDone()

    const tour = await mountTour()
    addVisibleTarget('market-list')
    check(hasAnyVisibleTourTarget() === true, '页面上有可见目标')

    tour.store.start(true)
    await nextTick()
    await nextTick()
    if (findButton('下一步')) await click(findButton('下一步')!)

    check(tour.store.active === true, '★ 目标可见 → 引导**没有**被误中止')
    check(tour.store.abortReason === null, '没有中止原因')
    check(tour.store.index === 1, '正常前进到第 2 步')
    check(tour.store.missingSkips === 0, '没有发生自动跳过')
    check(
      !messages.some((m) => m.text.includes('交易大厅')),
      '没有多余的提示（正常路径不该弹警告）',
    )

    tour.unmount()
    clearTargets()
  }

  // =====================================================================
  section('I 段 · 源码级接线：两处入口都必须「先回大厅再启动」')
  {
    // 说明：本段是**静态接线断言**。HelpView 的导航行为依赖 vue-router 与大厅渲染，
    //       在桩环境里挂整套路由得不偿失；守卫 + 等待的行为已由 E/F/G 段实测。
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')

    // ★ 不能从 import.meta.url 推项目根：本测试是**打包后**跑的，
    //   产物在临时目录里，`../src` 会指向不存在的路径（实测 ENOENT）。
    //   所以由 run-test-tour-replay.mjs 用 esbuild define 注入真实项目根。
    const root = __PROJECT_ROOT__

    const help: string = readFileSync(join(root, 'src/views/Help/HelpView.vue'), 'utf8')
    const tourSrc: string = readFileSync(
      join(root, 'src/components/Tour/AppTour.vue'),
      'utf8',
    )

    check(help.includes("route.path !== '/'"), 'HelpView：重播前判断「是否已在交易大厅」')
    check(help.includes("await router.push('/')"), 'HelpView：不在大厅时先跳转回大厅')
    check(help.includes('waitForAnyTourTarget'), 'HelpView：跳转后等目标真正可见再启动')
    check(help.includes('tourStore.start(true)'), 'HelpView：最后才启动引导')

    check(tourSrc.includes('decideMissingTarget'), 'AppTour：目标缺失走 guard 判定')
    check(tourSrc.includes('hasAnyVisibleTourTarget'), 'AppTour：判定用「整页是否有目标」')
    check(tourSrc.includes('tourStore.skipMissingStep()'), 'AppTour：可跳过时调 skipMissingStep')
    check(tourSrc.includes('tourStore.abort('), 'AppTour：该中止时调 abort')
    check(tourSrc.includes('ElMessage.warning(verdict.reason)'), 'AppTour：中止时把原因告知玩家')
    check(
      !/if \(!box\) \{\s*rect\.value = null\s*\n\s*tourStore\.next\(\)/.test(tourSrc),
      '★ AppTour：已不存在「找不到目标就无条件 next()」的旧写法',
    )
    check(
      queryVisibleBox.toString().includes('getBoundingClientRect'),
      'guard：可见性判定确实基于包围盒（不是只判存在）',
    )
    // ★ 本断言原来写死 `=== 6`，本轮加了「考试事件」一步（带 target）后变成 7。
    //   写死数字的问题是：**每次合法加一步都会假红**，而假红多了就会被人
    //   随手改成“与当前值一致”——那就再也守不住“有人把 target 删掉”这类真问题。
    //   改为相对判据：无目标的只有「欢迎页」与「结束页」这 2 步，其余都必须有 target。
    //   → 删掉任何一步的 target 仍会变红，而正常加步不会。
    check(
      targetStepCount === total - 2,
      `引导里除欢迎/结束外的每步都有 target（${targetStepCount} / 共 ${total}）`,
      `预期 ${total - 2}`,
    )
  }

  // =====================================================================
  section('J 段 · 【注入复现】把旧行为（一律 next）重演一遍 —— 必须确实落到最后一步')
  {
    // 目的：证明这套测试**抓得住**这个 bug，而不是「因为怎么改都绿」。
    // 手法：不动产品代码，在测试里按旧算法驱动 store（找不到目标就 next()）。
    clearTargets()
    markDone()
    const { store } = freshStore()
    store.start(true) // 重播
    check(store.index === 0, '重播后在第 1 步（欢迎页）')

    store.next() // 玩家点「下一步」

    let hops = 0
    // 旧算法：只要当前步有目标（且找不到，因为帮助页没有目标）就 next()
    while (store.active && store.current?.target !== null && hops < 30) {
      store.next()
      hops += 1
    }

    check(hops >= 5, `旧算法连续跳过了 ${hops} 步`)
    check(
      store.index === total - 1,
      '★ 旧算法确实落到**最后一步**（= 用户报的「重播直接跳到最好一步」）',
      `index=${store.index}`,
    )
    console.log(
      `    → 也就是说：如果去掉 guard，G 段会立刻变红。这就是 G 段断言「index === 1」的意义。`,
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

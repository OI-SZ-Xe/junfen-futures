// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-achievement-condition.ts
 * 用途: 【组件级】成就解锁条件（docs/08 A211）的回归测试。
 *
 * ★★ 被验的需求
 *   「成就页面现在只有成就名 + 固定描述，玩家想看到**怎么操作得到了这个成就**。」
 *   后端把 trigger 翻译成一句中文（condition_text）下发，前端在卡片上渲染一行
 *   「🔑 解锁条件：XXX」。三种状态必须都对：
 *     · 已解锁（含隐藏成就）→ 显示具体条件
 *     · 未解锁的**普通**成就 → **也显示**具体条件（这正是本需求的目的）
 *     · 未解锁的隐藏成就 → 「???」（后端 condition_text = null，前端不许猜）
 *
 * ★ 测试层次：只把**网络**换成假的，其余全部真实
 *   · 真实 `stores/achievement.ts`（真的解析响应、真的算进度）
 *   · 真实 `components/Achievement/AchievementList.vue`（真的挂载、真的渲染）
 *   唯一替身：
 *     · `@/utils/request` → 可编程假 HTTP 层（拦在请求层，让 api/store 保持真实）
 *     · `element-plus`     → 记录器（ElMessageBox.alert 的文案要能断言）
 *
 *   ⚠️ 为什么不「读源码断言模板里有『解锁条件』」：
 *      那只证明写了，证明不了「三种状态分别渲染成什么」。
 *      本测试真的挂载组件、真的读 DOM 文本、真的模拟点击看弹窗文案。
 *
 * ★ 分段
 *   A 已解锁成就：卡片与弹窗都显示具体条件
 *   B 未解锁的普通成就：**也**显示具体条件，但名称/描述仍打码
 *   C 未解锁的隐藏成就：条件显示为「???」（防御分支）
 *   D 已解锁的隐藏成就：显示具体条件
 *   E 占位格：隐藏成就数量 > 0 时，占位格也标注「解锁条件：???」
 *   F 降级：旧后端没有 condition_text 字段 → 「达成特定条件」（不编造）
 *   G 源码接线：前端真的读了 condition_text（剥注释后判定）
 */

import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import AchievementList from '../src/components/Achievement/AchievementList.vue'
import { useAchievementStore } from '../src/stores'
import { calls, resetRoutes, setRoute } from './test-stub-request-routed'
import { messages, registerElementPlusStubs, resetElementStub } from './test-stub-element-plus'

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

// ===========================================================================
// 假后端：三条成就，覆盖四种状态组合
// ---------------------------------------------------------------------------
// ★★ 关于「未解锁的隐藏成就」为什么出现在响应里，必须说清楚（否则会误导后来人）：
//   真实后端 `/achievement/list` **不会**返回未解锁的隐藏成就（只给一个数量）。
//   但组件里那条分支必须写对 —— 它现在由「占位格」承担展示，
//   将来若有人放开过滤（例如把隐藏成就也列出来），这条分支就是唯一的防线。
//   因此 C 段用**直接改写 store**（而不是假后端）来构造那个状态，
//   并在这里写明：真实链路走不到，这是防御性用例。
// ===========================================================================

/** 三条可见成就（真实后端形状：AchievementOut） */
const ITEMS = [
  {
    code: 'first_liquidation',
    name: '第一滴血',
    description: '你终于知道什么叫“胃痛”了。',
    hidden: false,
    unlocked: true,
    condition_text: '第一次爆仓时解锁',
  },
  {
    code: 'ten_wins',
    name: '十连胜',
    description: '你是庄家派来的卧底吧？',
    hidden: false,
    unlocked: false,
    condition_text: '连续盈利 10 次时解锁',
  },
  {
    code: 'director_son',
    name: '导演亲儿子',
    description: '导演：这是为你好。',
    hidden: true,
    unlocked: true,
    condition_text: '被导演强平 3 次时解锁',
  },
]

function installRoutes(items = ITEMS, lockedHiddenCount = 2): void {
  setRoute('GET', '/achievement/list', () => ({
    items,
    total: items.length,
    unlocked_count: items.filter((i) => i.unlocked).length,
    locked_hidden_count: lockedHiddenCount,
  }))
  setRoute('GET', '/achievement/unlocked', () =>
    items
      .filter((i) => i.unlocked)
      .map((i) => ({
        code: i.code,
        name: i.name,
        description: i.description,
        unlocked_at: '2026-10-12T10:00:00',
        condition_text: i.condition_text,
      })),
  )
}

// ===========================================================================
// 工具
// ===========================================================================
/** 收集元素（只看元素节点） */
function collect(root: any, out: any[] = []): any[] {
  for (const child of root.childNodes ?? []) {
    if (child.nodeType !== 1) continue
    out.push(child)
    collect(child, out)
  }
  return out
}

/** 全部「解锁条件」行（组件给每张卡片都打了 data-achievement-condition） */
function conditionRows(root: any): any[] {
  return root.querySelectorAll('[data-achievement-condition]')
}

/** 某张成就卡片（用 code 定位，不靠文案 —— 文案一改测试不该静默失效） */
function cardOf(root: any, code: string): any | null {
  return root.querySelector(`[data-achievement-code="${code}"]`)
}

/** 某张卡片的「解锁条件」行文本（找不到返回 null，而不是空串 —— 便于区分） */
function conditionTextOf(root: any, code: string): string | null {
  const card = cardOf(root, code)
  if (!card) return null
  const row = conditionRows(card)[0]
  return row ? row.textContent : null
}

/** 挂载 AchievementList（真实 pinia + 真实 store + 真实组件） */
async function mountList(items = ITEMS, lockedHiddenCount = 2) {
  resetRoutes()
  resetElementStub()
  installRoutes(items, lockedHiddenCount)

  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(AchievementList)
  app.use(pinia)
  registerElementPlusStubs(app)
  app.mount(container)
  // onMounted 里有两个 await 请求（list / unlocked），等它们落定
  await sleep(20)

  return {
    container,
    app,
    store: useAchievementStore(),
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 已解锁成就：卡片显示具体条件')
  {
    const a = await mountList()

    // A0：先确认组件真的挂起来了（否则后面全是假绿）
    check(conditionRows(a.container).length > 0, 'A0 组件已渲染（存在「解锁条件」行）')
    check(
      calls.some((c) => c.path === '/achievement/list'),
      'A0 真的请求了 /achievement/list（走真实 store → api → request 链路）',
    )

    const text = conditionTextOf(a.container, 'first_liquidation')
    check(
      text !== null && text.includes('解锁条件：第一次爆仓时解锁'),
      'A1 ★ 已解锁成就的条件行 = 「解锁条件：第一次爆仓时解锁」',
      String(text),
    )
    check(!!cardOf(a.container, 'first_liquidation'), 'A2 卡片用 code 打点（data-achievement-code）')

    // 点击 → 弹窗里也要有同一句（两处口径必须一致，docs/09 S8）
    const card = cardOf(a.container, 'first_liquidation')
    card.dispatchEvent({ type: 'click', target: card })
    await sleep(10)
    const alert = messages[messages.length - 1]
    check(
      !!alert && alert.text.includes('解锁条件：第一次爆仓时解锁'),
      'A3 ★ 点击弹窗里也有同一句条件（卡片与弹窗同一来源）',
      alert ? alert.text.replace(/\n/g, ' | ') : '（没有弹窗）',
    )
    check(
      !!alert && alert.text.includes('✅ 已解锁'),
      'A4 弹窗仍显示解锁状态',
    )

    a.unmount()
  }

  // =====================================================================
  section('B 段 · 未解锁的**普通**成就：也显示条件（本需求的核心）')
  {
    const b = await mountList()
    const text = conditionTextOf(b.container, 'ten_wins')

    check(
      text !== null && text.includes('解锁条件：连续盈利 10 次时解锁'),
      'B1 ★★ 未解锁的普通成就**也**显示具体条件（这正是「怎么得到这个成就」）',
      String(text),
    )
    // 但名称与描述仍然打码 —— 条件公开 ≠ 内容剧透
    const card = cardOf(b.container, 'ten_wins')
    check(
      card.textContent.includes('???'),
      'B2 未解锁成就的名称/描述仍打码为 ???（条件公开，内容不剧透）',
    )
    check(
      !card.textContent.includes('十连胜'),
      'B3 ★ 未解锁成就的名称**没有**泄露（卡片文本里不含「十连胜」）',
    )

    const alert = messages[messages.length - 1]
    const card2 = cardOf(b.container, 'ten_wins')
    card2.dispatchEvent({ type: 'click', target: card2 })
    await sleep(10)
    const dialog = messages[messages.length - 1]
    check(
      !!dialog && dialog.text.includes('解锁条件：连续盈利 10 次时解锁'),
      'B4 弹窗里也显示条件（未解锁时同样不写「条件不公开」）',
      dialog ? dialog.text.replace(/\n/g, ' | ') : '（没有弹窗）',
    )
    void alert

    b.unmount()
  }

  // =====================================================================
  section('C 段 · 未解锁的隐藏成就：条件显示为 ???（防御分支）')
  {
    const c = await mountList()
    // ★ 见文件头：真实后端不会返回未解锁的隐藏成就，因此这里**直接改写 store**
    //   构造那个状态（模拟“若有人放开过滤”）。
    const hiddenLocked = {
      code: 'insert_victim',
      name: '插针受害者',
      description: '那一针，扎心了。',
      hidden: true,
      unlocked: false,
      condition_text: null, // 后端对「未解锁的隐藏成就」返回 null
    }
    c.store.items = [...c.store.items, hiddenLocked]
    await sleep(10)

    const text = conditionTextOf(c.container, 'insert_victim')
    check(
      text !== null && text.includes('解锁条件：???'),
      'C1 ★★ 未解锁的隐藏成就 → 「解锁条件：???」',
      String(text),
    )
    check(
      !c.container.textContent.includes('被导演插针导致爆仓时解锁'),
      'C2 ★ 未解锁的隐藏成就的条件**没有被泄露**（DOM 里搜不到那句）',
    )
    check(
      c.container.textContent.includes('???'),
      'C3 隐藏成就在界面上以 ??? 呈现',
    )

    c.unmount()
  }

  // =====================================================================
  section('D 段 · 已解锁的隐藏成就：显示具体条件')
  {
    const d = await mountList()
    const text = conditionTextOf(d.container, 'director_son')
    check(
      text !== null && text.includes('解锁条件：被导演强平 3 次时解锁'),
      'D1 ★ 已解锁的隐藏成就显示具体条件（解锁后就能看到自己怎么拿到的）',
      String(text),
    )
    // 已解锁的隐藏成就名称应当可见（不再打码）
    check(
      cardOf(d.container, 'director_son').textContent.includes('导演亲儿子'),
      'D2 已解锁的隐藏成就名称可见',
    )
    d.unmount()
  }

  // =====================================================================
  section('E 段 · 隐藏成就占位格也标注条件')
  {
    const e = await mountList(ITEMS, 2)
    const placeholder = e.container.querySelector('[data-achievement-hidden-placeholder]')
    check(!!placeholder, 'E1 隐藏成就占位格存在（locked_hidden_count > 0）')
    check(
      placeholder?.textContent.includes('还有') && placeholder?.textContent.includes('2'),
      'E2 占位格显示剩余数量',
      placeholder ? placeholder.textContent.replace(/\s+/g, ' ').slice(0, 60) : '',
    )
    check(
      placeholder?.textContent.includes('解锁条件：???'),
      'E3 ★ 占位格也标注「解锁条件：???」（与真格子版式一致，不露出“藏了东西”的破绽）',
    )
    e.unmount()

    // 反例：没有未解锁隐藏成就时，不该出现占位格
    const none = await mountList(ITEMS, 0)
    check(
      none.container.querySelector('[data-achievement-hidden-placeholder]') === null,
      'E4 没有未解锁隐藏成就时不渲染占位格（数量为 0 就该消失）',
    )
    none.unmount()
  }

  // =====================================================================
  section('F 段 · 降级：旧后端没有 condition_text → 不编造')
  {
    // 模拟「前端已升级、后端还是旧的」：响应里没有 condition_text 字段
    const legacy = ITEMS.map(({ condition_text, ...rest }) => rest)
    const f = await mountList(legacy, 2)

    const unlocked = conditionTextOf(f.container, 'first_liquidation')
    const locked = conditionTextOf(f.container, 'ten_wins')
    check(
      unlocked !== null && unlocked.includes('解锁条件：达成特定条件'),
      'F1 旧后端 + 已解锁 → 「达成特定条件」（与后端兜底文案逐字相同，不编造）',
      String(unlocked),
    )
    check(
      locked !== null && locked.includes('解锁条件：达成特定条件'),
      'F2 旧后端 + 未解锁普通成就 → 同样兜底',
      String(locked),
    )

    // 旧后端 + 未解锁隐藏成就（hidden=true, unlocked=false）→ 仍然 ???（保密优先于兜底）
    const hiddenLockedLegacy = {
      code: 'news_victim',
      name: '新闻受害者',
      description: '新闻说涨，你买了，跌了。',
      hidden: true,
      unlocked: false,
    }
    f.store.items = [...f.store.items, hiddenLockedLegacy]
    await sleep(10)
    const hidden = conditionTextOf(f.container, 'news_victim')
    check(
      hidden !== null && hidden.includes('解锁条件：???'),
      'F3 ★ 旧后端 + 未解锁隐藏成就 → ???（保密优先，不降级成「达成特定条件」）',
      String(hidden),
    )
    f.unmount()
  }

  // =====================================================================
  section('G 段 · 源码接线（剥注释后判定，防「只加了类型没人读」）')
  {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__

    const raw: string = readFileSync(
      join(root, 'src/components/Achievement/AchievementList.vue'),
      'utf8',
    )
    // ★★ 必须剥掉 HTML 注释后再断言：本文件的说明注释里就写了「解锁条件」这几个字，
    //    不剥的话「模板被删掉」也测不出来（本项目反复踩过的假证）。
    const stripped = raw.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '')

    check(
      stripped.includes('condition_text'),
      'G1 组件真的读了 item.condition_text',
    )
    check(stripped.includes('解锁条件：'), 'G2 模板里渲染「解锁条件：」前缀')
    check(
      stripped.includes('data-achievement-condition'),
      'G3 条件行带 data-achievement-condition 标记（可被测试与排查工具定位）',
    )
    check(
      !stripped.includes('解锁条件不公开'),
      'G4 ★ 旧文案「解锁条件不公开」已被移除（撤销 A58 旧裁定的关键一步）',
    )
    // 同一个来源：卡片与弹窗都走 conditionOf（不许各写一套）
    const usesHelperCount = (stripped.match(/conditionOf\(/g) ?? []).length
    check(
      usesHelperCount >= 2,
      'G5 ★ 卡片与弹窗共用 conditionOf()（≥2 处调用，防「同一量两套口径」S8）',
      `实际 ${usesHelperCount} 处`,
    )

    // 类型声明：condition_text?: string | null
    const model: string = readFileSync(join(root, 'src/types/model.ts'), 'utf8')
    check(
      /condition_text\??:\s*string\s*\|\s*null/.test(model),
      'G6 前端类型声明了 condition_text?: string | null',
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

// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-event-countdown.ts
 * 用途: 【组件级】事件倒计时（EventCountdown.vue）的行为回归测试。
 *
 * ★★ 本测试真正要钉住的是三条**玩法级契约**（而不是“画面上有一行字”）★★
 *
 *   ① **黑天鹅不出现**。它是“每 600s 掷 1% 骰子”，一旦给出倒计时，
 *      一个靠突袭产生戏剧效果的随机事件就变成了可计算的开奖时间。
 *      证据在 G 段：故意往 props 里塞一个 `black_swan`，界面**必须不理它**。
 *
 *   ② **Mode C 不渲染**。Mode C 的事件由导演全手动触发，没有“下一次”，
 *      渲染出来只会是一个永远不动/永远过期的数字。
 *
 *   ③ **没有数据就不渲染**（schedule = null），且**绝不**退化成 4 个 00:00 ——
 *      那等于把“不知道”展示成“马上要来了”，比不显示更糟。
 *
 * ★ 测试层次：**全部真实**，一个替身都没有
 *   · 真实 `components/EventCountdown/EventCountdown.vue`（真的挂载、真的渲染）
 *   · 真实 Vue 运行时（@vue/runtime-dom）
 *   组件本身**不持任何网络/连接**（它只吃 props），所以不需要
 *   `@/utils/request` 或 element-plus 的替身 —— 这让本测试比其它
 *   run-test-*.mjs 更小，也更不容易因为替身失真而假绿（docs/09 S24）。
 *
 * ★ 分段
 *   A 正常态：4 项都在、格式 MM:SS、颜色为次要文字色
 *   B ★ 每秒递减（真等 1.1 秒，不 mock 时钟 —— 见下方说明）
 *   C 阈值着色：≤30s → text-warning；≤10s → text-danger + animate-pulse
 *   D 已过期 → “即将触发”（而不是一个乱跳的负数）
 *   E 格式：超过 1 小时 → H:MM:SS
 *   F 不渲染的三种情况：schedule=null / Mode C / 空对象
 *   G ★ 黑天鹅不显示（数据层面与源码层面各钉一次）
 *   H 窄屏可换行（flex-wrap）与卸载后定时器清理
 *   I ★ tooltip「每 X 分钟一次 · 影响 Y 个品种」
 *       —— 含“静态表与后端源码逐项比对”（防配置漂移）与“运行时反推覆盖”（自我纠正）
 */

import { createApp, h, ref } from 'vue'

import EventCountdown from '../src/components/EventCountdown/EventCountdown.vue'

// ★ esbuild 的 `define` 会在打包时把**裸标识符** __PROJECT_ROOT__ 换成字符串常量。
//   ⚠️ 不能写成 `globalThis.__PROJECT_ROOT__`（属性访问不会被 define 替换）。
declare const __PROJECT_ROOT__: string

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
// 挂载辅助
// ===========================================================================
interface Mounted {
  container: any
  unmount: () => void
}

/**
 * 挂载 EventCountdown。
 *
 * :param schedule    传给 props 的事件时刻表（null = 没有数据）
 * :param channelMode 频道模式（'A' / 'B' / 'C'）
 *
 * ★ 每次挂载都用**全新容器**：复用容器会让上一次次渲染的残留节点干扰断言
 *   （尤其是 B 段“不渲染”那几条：残留的旧节点会让它看起来渲染了）。
 */
function mountCountdown(schedule: any, channelMode?: 'A' | 'B' | 'C'): Mounted {
  const container = document.createElement('div')
  document.body.appendChild(container)

  const app = createApp(EventCountdown, { schedule, channelMode })
  app.mount(container)

  return {
    container,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

/** 根元素（找不到返回 null） */
function rootEl(container: any): any {
  return container.querySelector('[data-testid="event-countdown"]')
}

/** 所有倒计时项 */
function items(container: any): any[] {
  return container.querySelectorAll('[data-testid="countdown-item"]') as any[]
}

/** 某个事件的项（找不到返回 null） */
function itemOf(container: any, eventType: string): any {
  return container.querySelector(`[data-event-type="${eventType}"]`)
}

/** 元素上的 class 字符串（DOM 桩同时支持 className 与 getAttribute） */
function classesOf(el: any): string {
  if (!el) return ''
  return String(el.getAttribute?.('class') ?? el.className ?? '')
}

/** 元素文本（去掉首尾空白，不折叠内部空格） */
function textOf(el: any): string {
  return el ? String(el.textContent ?? '').trim() : ''
}

/** 构造一份“从现在起算”的时刻表（毫秒） */
function scheduleFromNow(offsets: Record<string, number>): Record<string, number> {
  const now = Date.now()
  const out: Record<string, number> = {}
  for (const [key, offset] of Object.entries(offsets)) {
    out[key] = now + offset
  }
  return out
}

// ===========================================================================
async function main(): Promise<void> {
  // =====================================================================
  section('A 段 · 正常态：4 项都在，格式 MM:SS')
  {
    const a = mountCountdown(
      scheduleFromNow({
        quiz: 83_000, // 01:23
        monthly: 255_000, // 04:15
        final: 702_000, // 11:42
        adaptive: 1_568_000, // 26:08
      }),
    )
    await sleep(20)

    check(rootEl(a.container) !== null, 'A0 组件真的渲染出来了')
    check(items(a.container).length === 4, 'A1 恰好 4 项', `实际 ${items(a.container).length}`)

    // 顺序与后端 SCHEDULE_EVENT_TYPES 一致（小测 / 月考 / 期末 / 适应）
    const order = items(a.container).map((el) => String(el.getAttribute('data-event-type')))
    check(
      JSON.stringify(order) === JSON.stringify(['quiz', 'monthly', 'final', 'adaptive']),
      'A2 展示顺序 = 小测 / 月考 / 期末 / 适应',
      order.join(','),
    )

    check(textOf(itemOf(a.container, 'quiz')).includes('小测'), 'A3 小测有中文标签')
    check(textOf(itemOf(a.container, 'quiz')).includes('01:23'), 'A4 小测显示 01:23', textOf(itemOf(a.container, 'quiz')))
    check(textOf(itemOf(a.container, 'adaptive')).includes('26:08'), 'A5 适应显示 26:08', textOf(itemOf(a.container, 'adaptive')))

    // 距离还远 → 次要文字色（不该抢眼）
    check(
      classesOf(itemOf(a.container, 'quiz')).includes('text-text-secondary'),
      'A6 远未到点时用次要文字色',
      classesOf(itemOf(a.container, 'quiz')),
    )
    a.unmount()
  }

  // =====================================================================
  section('B 段 · ★ 每秒递减')
  {
    // ★ 为什么真等 1.1 秒而不是 mock Date.now：
    //   mock 时钟要改全局 Date，而组件与 Vue 调度器都在用它 ——
    //   一旦 mock 得不干净，后面的用例会拿错时间（比“慢 1 秒”糟得多）。
    //   本段只等 1.1 秒（总耗时可接受），换来的是一条**真实**的递减证据。
    const b = mountCountdown(scheduleFromNow({ quiz: 65_000 }))
    await sleep(20)

    const firstText = textOf(itemOf(b.container, 'quiz'))
    const firstSeconds = Number(firstText.split(' ').pop()?.split(':')[1] ?? NaN)
    check(firstText.includes('01:05'), 'B0 起始显示 01:05', firstText)

    await sleep(1100)

    const secondText = textOf(itemOf(b.container, 'quiz'))
    const secondSeconds = Number(secondText.split(' ').pop()?.split(':')[1] ?? NaN)
    check(
      Number.isFinite(firstSeconds) && Number.isFinite(secondSeconds) && secondSeconds < firstSeconds,
      'B1 ★ 1.1 秒后秒数变小了（真的在走，不是静止画面）',
      `${firstText} → ${secondText}`,
    )
    check(secondText !== firstText, 'B2 文本确实变了（不是同一帧的重渲染）')
    b.unmount()
  }

  // =====================================================================
  section('C 段 · 阈值着色（30s 橙 / 10s 红+闪烁）')
  {
    const c = mountCountdown(
      scheduleFromNow({
        quiz: 25_000, // ≤30s → warn
        monthly: 5_000, // ≤10s → danger
        final: 120_000, // 正常
        adaptive: 600_000,
      }),
    )
    await sleep(20)

    const warnClasses = classesOf(itemOf(c.container, 'quiz'))
    check(warnClasses.includes('text-warning'), 'C1 ≤30 秒 → text-warning', warnClasses)
    check(!warnClasses.includes('text-danger'), 'C2 ≤30 秒还不到红色（10 秒才红）')

    const dangerClasses = classesOf(itemOf(c.container, 'monthly'))
    check(dangerClasses.includes('text-danger'), 'C3 ≤10 秒 → text-danger', dangerClasses)
    check(dangerClasses.includes('animate-pulse'), 'C4 ≤10 秒 → 闪烁动画 animate-pulse', dangerClasses)

    // 语义字段（比断言 class 稳：class 可以改，等级不该变）
    check(
      itemOf(c.container, 'quiz')?.getAttribute('data-level') === 'warn',
      'C5 小测的 data-level = warn',
    )
    check(
      itemOf(c.container, 'monthly')?.getAttribute('data-level') === 'danger',
      'C6 月考的 data-level = danger',
    )
    check(
      itemOf(c.container, 'final')?.getAttribute('data-level') === 'normal',
      'C7 期末的 data-level = normal',
    )
    c.unmount()
  }

  // =====================================================================
  section('D 段 · 已过期 → “即将触发”')
  {
    const d = mountCountdown(scheduleFromNow({ quiz: -3_000, monthly: 60_000 }))
    await sleep(20)

    const quizText = textOf(itemOf(d.container, 'quiz'))
    check(quizText.includes('即将触发'), 'D1 过期项显示“即将触发”', quizText)
    check(!quizText.includes('-'), 'D2 ★ 不显示负数（不能让玩家看到 -3 秒）', quizText)
    check(
      classesOf(itemOf(d.container, 'quiz')).includes('text-danger'),
      'D3 过期项为红色（它确实“马上/正在发生”）',
    )
    // 同一容器里的正常项不受影响
    check(textOf(itemOf(d.container, 'monthly')).includes('01:00') || textOf(itemOf(d.container, 'monthly')).includes('00:59'), 'D4 其它项照常倒计时', textOf(itemOf(d.container, 'monthly')))
    d.unmount()
  }

  // =====================================================================
  section('E 段 · 超过 1 小时用 H:MM:SS')
  {
    const e = mountCountdown(scheduleFromNow({ adaptive: 3_723_000 })) // 1:02:03
    await sleep(20)
    const text = textOf(itemOf(e.container, 'adaptive'))
    check(text.includes('1:02:03'), 'E1 3 723 000ms → 1:02:03', text)
    e.unmount()
  }

  // =====================================================================
  section('F 段 · 三种“不该渲染”的情况')
  {
    const f1 = mountCountdown(null)
    await sleep(20)
    check(rootEl(f1.container) === null, 'F1 schedule = null → 整体不渲染')
    check(
      String(f1.container.textContent ?? '').trim() === '',
      'F2 ★ 不留任何“00:00”占位（不能把“不知道”显示成“马上要来”）',
      String(f1.container.textContent ?? ''),
    )
    f1.unmount()

    const f2 = mountCountdown(scheduleFromNow({ quiz: 60_000 }), 'C')
    await sleep(20)
    check(rootEl(f2.container) === null, 'F3 ★ Mode C → 不渲染（导演手动触发，无“下一次”）')
    f2.unmount()

    const f3 = mountCountdown({})
    await sleep(20)
    check(rootEl(f3.container) === null, 'F4 空对象（一个有效时间戳都没有）→ 不渲染')
    f3.unmount()

    const f4 = mountCountdown(scheduleFromNow({ quiz: 60_000 }), 'B')
    await sleep(20)
    check(rootEl(f4.container) !== null, 'F5 Mode B → 有数据就正常渲染（不被 C 的规则误伤）')
    f4.unmount()

    const f5 = mountCountdown(scheduleFromNow({ quiz: 60_000 }))
    await sleep(20)
    check(rootEl(f5.container) !== null, 'F6 不传 channelMode 时按 Mode A 处理（渲染）')
    f5.unmount()
  }

  // =====================================================================
  section('G 段 · ★ 黑天鹅不显示（玩法契约）')
  {
    // ① 运行时：即使数据里混进了 black_swan，也不许出现在界面上
    const g = mountCountdown(
      scheduleFromNow({ quiz: 60_000, monthly: 120_000, final: 300_000, adaptive: 600_000, black_swan: 30_000 }),
    )
    await sleep(20)
    check(items(g.container).length === 4, 'G1 混入 black_swan 后仍只有 4 项', `实际 ${items(g.container).length}`)
    check(itemOf(g.container, 'black_swan') === null, 'G2 ★ 界面上没有 black_swan 这一项')
    check(
      !String(g.container.textContent ?? '').includes('黑天鹅'),
      'G3 ★ 界面上没有“黑天鹅”字样（它不该被预判）',
    )
    g.unmount()

    // ② 源码层面：组件的事件表里不许出现 black_swan（将来有人加回来会变红）
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const root = __PROJECT_ROOT__
    const raw = readFileSync(join(root, 'src/components/EventCountdown/EventCountdown.vue'), 'utf8')
    // 剥 HTML 注释与 JS 行注释：注释里**必须**解释“为什么不做黑天鹅”，不剥会假红
    const stripped = raw
      .replace(/<!--[\s\S]*?-->/g, '')
      .split('\n')
      .map((line: string) => line.replace(/\/\/.*$/, ''))
      .join('\n')
    const eventsBlock = stripped.match(/const EVENTS[^=]*=\s*\[([\s\S]*?)\]/)
    const eventsSource = eventsBlock ? eventsBlock[1] : ''
    check(eventsSource.length > 0, 'G4a 能定位到 EVENTS 定义（否则下面的断言是假绿）')
    check(
      eventsSource !== '' && !/black_swan/.test(eventsSource),
      'G4b ★ EVENTS 里没有 black_swan（源码层面也不许加回来）',
    )
    check(
      eventsSource !== '' && /quiz/.test(eventsSource) && /adaptive/.test(eventsSource),
      'G4c EVENTS 的键名与后端 SCHEDULE_EVENT_TYPES 对齐（quiz / adaptive）',
    )
  }

  // =====================================================================
  section('H 段 · 窄屏换行 + 卸载清理')
  {
    const h = mountCountdown(scheduleFromNow({ quiz: 60_000 }))
    await sleep(20)
    const rootClasses = classesOf(rootEl(h.container))
    check(rootClasses.includes('flex-wrap'), 'H1 ★ 容器有 flex-wrap（375px 下换行而不是溢出）', rootClasses)
    check(rootClasses.includes('shrink-0'), 'H2 容器不会被 flex 压扁（shrink-0）')
    h.unmount()

    // 卸载后定时器必须清掉：否则每次进出页面多一个 interval（越切越卡）
    // 判定方式：卸载前记下 activeHandles 里的 Timeout 数，卸载后应减少。
    const before = process.getActiveResourcesInfo?.().filter((x: string) => x === 'Timeout').length ?? 0
    const h2 = mountCountdown(scheduleFromNow({ quiz: 60_000 }))
    await sleep(50)
    const during = process.getActiveResourcesInfo?.().filter((x: string) => x === 'Timeout').length ?? 0
    h2.unmount()
    await sleep(50)
    const after = process.getActiveResourcesInfo?.().filter((x: string) => x === 'Timeout').length ?? 0
    check(during > before, 'H3 挂载期间确实存在定时器（否则 H4 是假绿）', `before=${before} during=${during}`)
    check(after <= before, 'H4 ★ 卸载后定时器被清掉（不泄漏 interval）', `during=${during} after=${after}`)
  }

  // =====================================================================
  section('I 段 · ★ tooltip「每 X 分钟一次 · 影响 Y 个品种」')
  {
    // ---- I1~I5：静态基线的文案（刚进页面就有，不依赖观测） ----
    const i1 = mountCountdown(
      scheduleFromNow({ quiz: 60_000, monthly: 120_000, final: 300_000, adaptive: 600_000 }),
    )
    await sleep(20)
    check(items(i1.container).length === 4, 'I1 四个条目都有 tooltip 的前提仍成立', `实际 ${items(i1.container).length}`)

    /** 从已挂载的界面里取 tooltip 文本（键 = 事件类型）。之后所有断言都用它，不 import 组件的私有常量。 */
    const titleOf = (box: any, key: string): string => {
      const el = itemOf(box, key)
      return el ? String(el.getAttribute('title') ?? '') : ''
    }

    const expected: Array<[string, string]> = [
      ['quiz', '每 3 分钟一次 · 影响 1~2 个品种'],
      ['monthly', '每 8 分钟一次 · 影响 2~4 个品种'],
      ['final', '每 15 分钟一次 · 影响全部 11 个品种'],
      ['adaptive', '每 30 分钟一次 · 影响全部 11 个品种'],
    ]
    const titles: Record<string, string> = {}
    for (let i = 0; i < expected.length; i += 1) {
      const [key, text] = expected[i]
      titles[key] = titleOf(i1.container, key)
      check(titles[key] === text, `I${i + 2} ${key} 的 tooltip = 「${text}」`, titles[key] || '（无 title）')
    }

    // ---- I6：不许出现「上次 / 前」这类需要 last_fire_at 的文案 ----
    const allTitles = items(i1.container).map((el: any) => String(el.getAttribute('title') ?? ''))
    check(
      allTitles.every((t: string) => t.length > 0 && !t.includes('上次') && !t.includes('前')),
      'I6 ★ tooltip 只说频率与范围，不说“上次触发于…前”（那要后端加 last_fire_at）',
      allTitles.join(' | '),
    )

    // ---- I7：黑天鹅没有 tooltip（它与倒计时一起被排除在外） ----
    check(
      itemOf(i1.container, 'black_swan') === null,
      'I7 ★ 黑天鹅没有 tooltip（压根没有那一条，不只是没有 title）',
    )
    i1.unmount()

    // ---- I8~I10：界面文案 ↔ 后端源码 逐项比对（防配置漂移） ----
    // ★ 为什么要读后端源码：这几个数字是"抄"过来的，抄错了不会报错，
    //   只会让 tooltip 一直说错话（S5/S8 同类）。让它在测试里红，而不是在玩家面前。
    const { readFileSync: readSrc } = await import('node:fs')
    const { join: joinPath } = await import('node:path')
    const rootDir = __PROJECT_ROOT__
    const eventsPy: string = readSrc(
      joinPath(rootDir, '../backend/app/services/engine/events.py'),
      'utf8',
    )
    const symbolsPy: string = readSrc(
      joinPath(rootDir, '../backend/app/services/engine/symbols.py'),
      'utf8',
    )

    // ① 间隔：EVENT_INTERVALS_S 里 "quiz": 150 → 按 60s 节拍向上取整 → 3 分钟
    const beatSeconds = 60
    for (const key of ['quiz', 'monthly', 'final', 'adaptive']) {
      const m = eventsPy.match(new RegExp(`"${key}"\\s*:\\s*(\\d+)`))
      const raw = m ? Number(m[1]) : NaN
      const alignedMin = Number.isFinite(raw) ? (Math.ceil(raw / beatSeconds) * beatSeconds) / 60 : NaN
      const shown = (titles[key].match(/每 (\d+) 分钟一次/) || [])[1]
      check(
        Number.isFinite(alignedMin) && shown !== undefined && Number(shown) === alignedMin,
        `I8-${key} 界面写“每 ${shown} 分钟”，后端 ${raw}s 对齐 60s 后 = ${alignedMin} 分钟`,
        `后端源码 ${raw}s`,
      )
    }

    // ② 影响范围：event_symbol_count 的 randint 区间 / pool_size
    const symbolCount = (symbolsPy.match(/^\s{4}"[A-Z]{2,4}\d?":\s*\{/gm) || []).length
    check(symbolCount > 0, 'I9a 能从 symbols.py 数出品种数（否则下面的断言是假绿）', `实际 ${symbolCount}`)

    const rangeOf = (key: string): string => {
      const block = eventsPy.match(
        new RegExp(`event_type == "${key}"[\\s\\S]{0,120}?random\\.randint\\((\\d+),\\s*(\\d+)\\)`),
      )
      return block ? `${block[1]}~${block[2]}` : ''
    }
    check(
      rangeOf('quiz') !== '' && titles.quiz.includes(rangeOf('quiz')),
      `I9b quiz 的影响范围与 event_symbol_count 一致（${rangeOf('quiz')}）`,
      titles.quiz,
    )
    check(
      rangeOf('monthly') !== '' && titles.monthly.includes(rangeOf('monthly')),
      `I9c monthly 的影响范围一致（${rangeOf('monthly')}）`,
      titles.monthly,
    )
    const allScope = /event_type in \("final", "adaptive"\)[\s\S]{0,80}?count = pool_size/
    check(allScope.test(eventsPy), 'I9d 后端里 final/adaptive 确实是“全量”（count = pool_size）')
    for (const key of ['final', 'adaptive']) {
      check(
        titles[key].includes(`全部 ${symbolCount} 个品种`),
        `I9e-${key} 界面写的是“全部 ${symbolCount} 个品种”（与 symbols.py 实际数量一致）`,
        titles[key],
      )
    }

    // ③ 黑天鹅不得进表（源码层面，将来有人加回来会红）
    const compSrc: string = readSrc(joinPath(rootDir, 'src/components/EventCountdown/EventCountdown.vue'), 'utf8')
    const metaBlock = compSrc.match(/const SCHEDULE_EVENT_META[^=]*=\s*\{([\s\S]*?)\n\}/)
    const metaSource = metaBlock ? metaBlock[1] : ''
    check(metaSource.length > 0, 'I10a 能定位到 SCHEDULE_EVENT_META 定义（否则 I10b 是假绿）')
    check(metaSource !== '' && !/black_swan/.test(metaSource), 'I10b ★ SCHEDULE_EVENT_META 里没有 black_swan')


    // ---- I11~I13：运行时反推（观测覆盖静态值） ----
    const base = scheduleFromNow({ quiz: 60_000, monthly: 120_000, final: 300_000, adaptive: 600_000 })
    const schedRef = ref<Record<string, number>>({ ...base })
    const Host = { setup: () => () => h(EventCountdown, { schedule: schedRef.value }) }
    const hostContainer = document.createElement('div')
    document.body.appendChild(hostContainer)
    const hostApp = createApp(Host)
    hostApp.mount(hostContainer)
    await sleep(20)

    const titleOfQuiz = (): string => {
      const el = itemOf(hostContainer, 'quiz')
      return el ? String(el.getAttribute('title') ?? '') : ''
    }
    check(titleOfQuiz().includes('每 3 分钟一次'), 'I11 初始（无观测时）用静态值：每 3 分钟一次', titleOfQuiz())

    // 模拟「小测实际按 5 分钟一轮」——静态表写的是 3，观测应该盖过它
    schedRef.value = { ...base, quiz: base.quiz + 5 * 60_000 }
    await sleep(20)
    check(
      titleOfQuiz().includes('每 5 分钟一次'),
      'I12 ★ 观测到 300s 间隔后，tooltip 自动纠正为“每 5 分钟一次”（静态值被盖过）',
      titleOfQuiz(),
    )

    // 任务迟到：差值是 300s + 17s（非整分钟）→ 必须被过滤，不能把 5 骂成 5 分钟
    schedRef.value = { ...base, quiz: base.quiz + 5 * 60_000 + 17_000 }
    await sleep(20)
    check(
      titleOfQuiz().includes('每 5 分钟一次'),
      'I13 ★ 非整分钟的差值被过滤（任务迟到不会把频率算歪）',
      titleOfQuiz(),
    )

    hostApp.unmount()
    hostContainer.parentNode?.removeChild(hostContainer)
  }

  // =====================================================================
  console.log()
  console.log('='.repeat(88))
  const failed = CHECKS.filter((c) => !c.ok)
  const passed = CHECKS.length - failed.length
  // ★ 结论行格式要与其它 runner 一致（`结论：N/M 项通过`）——
  //   run-all-tests.mjs 就是从这里抽数字填汇总表的。
  if (failed.length > 0) {
    console.log(`❌ 结论：${passed}/${CHECKS.length} 项通过`)
    for (const f of failed) console.log(`   · ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
    process.exitCode = 1
    return
  }
  console.log(`✅ 结论：${passed}/${CHECKS.length} 项通过`)
}

await main()

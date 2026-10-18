// @ts-nocheck —— 测试脚本，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-settlement-list.ts
 * 用途: 【组件级回归测试】结算单「数据行全是空白」的排查与守卫。
 *
 * ★★ 这个 bug 的症状与它的根因**完全不像**
 *   玩家报告：结算单页顶部汇总、右侧按钮、表头、底部「加载更多」**全都正常**，
 *   中间的数据行**一条都看不到**。
 *
 *   第一反应是"数据没取到"或"某个 null 字段把渲染炸了"。**两者都不是。**
 *   本测试用两组断言把这件事钉死：
 *
 *   A 组（渲染断言）—— 证明**数据和模板都是好的**
 *     · 给 50 条数据 → DOM 里真的出现 50 个 <li>
 *     · 含 null 字段（symbol/side/fee/reason 全是 null）的行走同样的路径，
 *       不抛异常、显示占位符「—」
 *     · 表头 / 「已加载 N 条」/「加载更多」/ 汇总 都在
 *     ⇒ 既然 50 个 <li> 确实进了 DOM，那"看不见"就只能是 **CSS 高度问题**。
 *
 *   B 组（高度链静态契约）—— 这才是真正坏掉的那一环
 *     · 滚动容器 `overflow-y-auto` 必须有确定高度来源；
 *     · 结算单 section 必须 `h-full`（填满父容器）+ `overflow-hidden`（裁剪圆角内溢出）；
 *     · 挂载点（GamePositions）必须给一个**最小高度**，否则四个区块一起挤时
 *       它会被 flex 压缩到 0 —— 而 0 高的 `overflow-y-auto` 会把内容**全部裁掉**，
 *       同时 header/footer 是 `shrink-0` 且父级 `overflow: visible`，
 *       于是它们**照常绘制出来**。
 *
 *   这就是"表头在、底部在、中间空白"的完整机制。
 *
 * ★ 为什么必须做静态断言（而不是只做渲染断言）
 *   本项目的 DOM 桩（scripts/dom-shim.mjs）**没有布局引擎** ——
 *   `clientHeight` / `offsetHeight` 永远是 0。
 *   所以"高度塌陷"这一类缺陷**在桩里根本观测不到**：
 *   50 个 <li> 在桩里完全正常，在真浏览器里却被裁掉。
 *   这类缺陷只能靠**读源码断言 class 契约**来守（与 docs/09 S9 的防护同路）。
 *
 * ★ 反证（B6/B7）
 *   把修复逐处撤回，确认这组断言真的会红 ——
 *   否则它就是"恒绿的空断言"，比没有更糟（docs/09 坑 17/19）。
 */

import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

import SettlementList from '../src/components/Settlement/SettlementList.vue'
import {
  resetPositionApiStub,
  setSettlements,
  settlementCalls,
} from './test-stub-position-api'
import { resetElementStub } from './test-stub-element-plus'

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

async function flush(): Promise<void> {
  await nextTick()
  await sleep(0)
  await nextTick()
  await sleep(0)
  await nextTick()
}

function textOf(node: any): string {
  return (node?.textContent ?? '').replace(/\s+/g, ' ').trim()
}

// ===========================================================================
// 造数据
// ===========================================================================
/** 一条正常结算单 */
function row(index: number) {
  return {
    id: index + 1,
    position_id: 1000 + index,
    channel_id: null,
    symbol: 'MAT',
    side: index % 2 === 0 ? 'long' : 'short',
    open_price: 8.1,
    close_price: 8.35,
    quantity: 10,
    pnl: 2.5,
    fee: 0.02,
    net_pnl: 2.48,
    reason: 'manual',
    settled_at: '2026-10-18T03:04:05',
  }
}

/**
 * 一条"什么都缺"的结算单。
 *
 * ★ 这是真实存在的形态：账号重置后 position_id / symbol 等会被置空
 *   （见 backend/app/schemas/settlement.py 的字段说明与
 *     components/Settlement/SettlementList.vue 文件头第 3 点）。
 *   如果模板里对 null 处理不当，整张表会在这一行上炸掉（而不是只让这一行难看）。
 */
function nullRow(index: number) {
  return {
    id: 9000 + index,
    position_id: null,
    channel_id: null,
    symbol: null,
    side: null,
    open_price: null,
    close_price: null,
    quantity: null,
    pnl: null,
    fee: null,
    net_pnl: null,
    reason: null,
    settled_at: null,
  }
}

async function mountList() {
  resetElementStub()
  const container = document.createElement('div')
  document.body.appendChild(container)

  const pinia = createPinia()
  setActivePinia(pinia)

  const app = createApp(SettlementList)
  app.use(pinia)
  app.mount(container)
  await flush()

  return {
    container,
    unmount: () => {
      app.unmount()
      container.parentNode?.removeChild(container)
    },
  }
}

// ===========================================================================
// 静态源码读取（高度链契约）
// ===========================================================================
// ★ 必须用**裸标识符** `__PROJECT_ROOT__`：esbuild 的 define 只替换裸标识符，
//   写成 globalThis.__PROJECT_ROOT__ 就不会被替换（结果 runtime 拿到 undefined）。
const ROOT = __PROJECT_ROOT__

function readSrc(rel: string): string {
  return readFileSync(join(ROOT, rel), 'utf8')
}

/** 取某个标签的 class 属性（第一个匹配；容忍 `<section` 与 `class=` 跨行） */
function classOf(source: string, tagPattern: RegExp): string {
  const m = source.match(tagPattern)
  return m?.[1] ?? ''
}

/**
 * 找「挂载 SettlementList 的那个容器 div」的 class。
 *
 * 做法：定位 `<SettlementList` 所在行，**向上**找最近的一个含 class 的 `<div`。
 * ★ 不用正则整文件匹配 —— 页面里有多个 div，正则无法表达"最近的上层"。
 */
function mountWrapperClass(source: string): string {
  const lines = source.split('\n')
  const idx = lines.findIndex((l) => l.includes('<SettlementList'))
  if (idx < 0) return ''
  for (let i = idx - 1; i >= 0; i--) {
    const m = lines[i].match(/<div[^>]*class="([^"]*)"/)
    if (m) return m[1]
  }
  return ''
}

/** class 字符串里是否含某个工具类（按 token 精确匹配，避免 h-full 命中 min-h-full） */
function hasClass(classAttr: string, token: string): boolean {
  return classAttr.split(/\s+/).includes(token)
}

/** 是否有"最小高度"类（min-h-0 不算，它恰恰是允许塌陷的那个） */
function hasMinHeight(classAttr: string): boolean {
  return classAttr
    .split(/\s+/)
    .some((c) => (/^min-h-\[/.test(c) || /^min-h-(\d|px|full|screen|svh|dvh)/.test(c)) && c !== 'min-h-0')
}

// ===========================================================================
async function main(): Promise<void> {
  // ==========================================================================
  section('A 组 · 渲染断言：数据与模板都是好的（把"没取到数据"这个猜测排除掉）')
  // ==========================================================================
  {
    resetPositionApiStub()
    // 50 条正常 + 3 条全 null，共 53 条（第一页 50）
    const rows = []
    for (let i = 0; i < 50; i++) rows.push(row(i))
    rows.push(nullRow(0), nullRow(1), nullRow(2))
    setSettlements(rows, {
      total_pnl: 555122626130.44,
      total_fee: 1.06,
      win_count: 100,
      loss_count: 106,
      win_rate: 0.49,
    })

    const { container, unmount } = await mountList()

    // ---- 数据链路：第一页应渲染出 50 行 ----
    const lis = container.querySelectorAll('li')
    check(lis.length === 50, 'A1 第一页 50 条数据 → DOM 里出现 50 个 <li>', `实际 ${lis.length}`)
    check(
      settlementCalls.length > 0 && settlementCalls[0].limit === 50 && settlementCalls[0].offset === 0,
      'A2 首次请求分页参数正确（limit=50, offset=0）',
      JSON.stringify(settlementCalls[0] ?? null),
    )

    // ★★ 关键：50 个 <li> 确实进了 DOM
    //    ⇒ "看不见"不是数据问题、也不是模板问题，只能是 CSS 高度问题。
    check(
      lis.length === 50,
      'A3 ★ 结论：数据行**已经渲染进 DOM**，空白只能由布局（高度）解释',
    )

    // ---- 表头 8 列 ----
    const headerText = textOf(container)
    const cols = ['时间', '合约', '方向', '数量', '开仓价', '平仓价', '盈亏', '原因']
    check(
      cols.every((c) => headerText.includes(c)),
      'A4 表头 8 列齐全',
      cols.filter((c) => !headerText.includes(c)).join(',') || '全部命中',
    )

    // ---- 头部汇总 / 已加载条数 ----
    check(headerText.includes('已加载') && headerText.includes('50'), 'A5 显示「已加载 50 条」')
    check(headerText.includes('胜率'), 'A6 显示胜率汇总')

    // ---- 底部「加载更多」：53 条 > 50，所以应出现 ----
    const loadMore = [...container.querySelectorAll('button')].find((b: any) =>
      textOf(b).includes('加载更多'),
    )
    check(loadMore !== undefined, 'A7 还有下一页 → 出现「加载更多」')

    unmount()
  }

  // --------------------------------------------------------------------------
  // 空值安全：全 null 的行必须能渲染（不炸、显示占位）
  // --------------------------------------------------------------------------
  {
    resetPositionApiStub()
    setSettlements([nullRow(0)], { win_rate: null })

    let thrown: unknown = null
    let container: any = null
    try {
      const mounted = await mountList()
      container = mounted.container
      // 占位符在模板里是 '—'（U+2014）
      const li = container.querySelectorAll('li')
      check(li.length === 1, 'A8 全 null 字段的行仍然渲染出 1 个 <li>')
      check(textOf(li[0]).includes('—'), 'A9 全 null 行显示占位符「—」而不是 undefined/空白')
      check(!textOf(container).includes('undefined'), 'A10 页面里不出现 "undefined"')
      check(!textOf(container).includes('null'), 'A11 页面里不出现 "null"')
      mounted.unmount()
    } catch (err) {
      thrown = err
    }
    check(thrown === null, 'A12 全 null 行**不抛渲染异常**', thrown ? String(thrown) : '')
    if (thrown) {
      // 渲染已经炸了，后面的断言没有意义
      console.log('  （渲染已抛异常，跳过后续）')
      return finish()
    }
  }

  // ==========================================================================
  section('B 组 · 高度链静态契约（这才是真正坏掉的那一环）')
  // ==========================================================================
  {
    const listSrc = readSrc('src/components/Settlement/SettlementList.vue')
    const pageSrc = readSrc('src/views/Game/GamePositions.vue')

    // ---- 滚动容器（列表本体）----
    const scrollClass = classOf(
      listSrc,
      /<div class="([^"]*overflow-y-auto[^"]*)"/,
    )
    check(scrollClass !== '', 'B1 找到列表的滚动容器（overflow-y-auto）')
    check(hasClass(scrollClass, 'min-h-0'), 'B2 滚动容器有 min-h-0（否则 flex 子项拒绝收缩）')
    check(hasClass(scrollClass, 'flex-1'), 'B3 滚动容器有 flex-1（吃掉剩余高度）')

    // ---- 结算单 section ----
    // ★ 正则用 `\s+` 而不是空格：`<section` 与 `class=` 可能跨行
    //   （本项目修完之后就是跨行的），写死空格会让断言对**正确代码**报假红。
    const sectionClass = classOf(listSrc, /<section\s+class="([^"]*)"/)
    check(
      hasClass(sectionClass, 'h-full'),
      'B4 结算单 section 有 h-full（★ S9 约定：填满父容器）',
      sectionClass,
    )
    check(
      hasClass(sectionClass, 'overflow-hidden'),
      'B5 结算单 section 有 overflow-hidden（★ S9 约定：裁剪，不靠父级裁）',
      sectionClass,
    )

    // ---- 挂载点必须给最小高度 ----
    const wrapperClass = mountWrapperClass(pageSrc)
    check(wrapperClass !== '', 'B6 找到 GamePositions 里挂载结算单的容器', wrapperClass)
    check(
      hasMinHeight(wrapperClass),
      'B7 ★ 挂载容器有**最小高度**（没有 → 四个区块并列时会被压到 0，内容全被裁掉）',
      wrapperClass,
    )
    check(
      hasClass(wrapperClass, 'flex-1'),
      'B8 挂载容器仍保留 flex-1（空间够时仍然自适应用满剩余）',
      wrapperClass,
    )
    check(
      !hasClass(wrapperClass, 'min-h-0'),
      'B9 ★ 挂载容器**不能**有 min-h-0（它正是"允许塌陷到 0"的那个类）',
      wrapperClass,
    )
  }

  // ==========================================================================
  // 反证：把修复逐处撤回，确认 B 组真的会红
  // ==========================================================================
  section('C 组 · 反证（证明 B 组不是恒绿的空断言）')
  {
    const listSrc = readSrc('src/components/Settlement/SettlementList.vue')
    const pageSrc = readSrc('src/views/Game/GamePositions.vue')

    // ① 撤掉 section 的 h-full
    const withoutHFull = listSrc.replace(
      /(<section\s+class=")([^"]*)(")/,
      (_m, a, cls, b) => a + cls.split(/\s+/).filter((c: string) => c !== 'h-full').join(' ') + b,
    )
    const sec1 = classOf(withoutHFull, /<section\s+class="([^"]*)"/)
    check(
      !hasClass(sec1, 'h-full'),
      'C1 注入①：删掉 h-full → B4 会红（注入生效）',
    )

    // ② 把挂载容器的 min-h 改回 min-h-0（还原旧写法）
    const wrapper = mountWrapperClass(pageSrc)
    const legacyWrapper = wrapper
      .split(/\s+/)
      .filter((c: string) => !/^min-h-\[/.test(c))
      .concat('min-h-0')
      .join(' ')
    check(
      !hasMinHeight(legacyWrapper) && hasClass(legacyWrapper, 'min-h-0'),
      'C2 注入②：把挂载容器改回 min-h-0 → B7/B9 会红（注入生效）',
      legacyWrapper,
    )

    // ③ 确认"当前源码"确实通过上述判据（即注入前是绿的）
    const secNow = classOf(listSrc, /<section\s+class="([^"]*)"/)
    check(
      hasClass(secNow, 'h-full') && hasMinHeight(mountWrapperClass(pageSrc)),
      'C3 当前源码同时满足 B4 与 B7（说明修复已落地）',
    )
  }

  finish()
}

function finish(): void {
  const failed = CHECKS.filter((c) => !c.ok)
  console.log()
  console.log('='.repeat(88))
  if (failed.length === 0) {
    console.log(`✅ 全部通过 · ${CHECKS.length}/${CHECKS.length}`)
  } else {
    console.log(`❌ 失败 ${failed.length} / ${CHECKS.length}`)
    for (const f of failed) console.log(`   ✗ ${f.label}${f.extra ? ' — ' + f.extra : ''}`)
  }
  console.log('='.repeat(88))
  process.exit(failed.length === 0 ? 0 : 1)
}

void main()

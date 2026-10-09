#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/check-format-percent.mjs
 * 用途: 守卫「百分比被乘了两次 100」这一类**不报错的数值错误**。
 *
 * 为什么需要这个脚本（真实 P0）
 * ------------------------------------------------------------------
 *   `utils/format.ts` 的 `formatPercent(value)` 约定输入是**小数比率**
 *   （0.5 → "50.00%"），函数内部已经 `value * 100`。
 *
 *   而现场代码在 11 处写成 `formatPercent(x * 100)` → 显示值大 100 倍
 *   （= 实际 ×10000）。现场数据（权益 82,226.23 / 保证金 781.78）：
 *     正确：(82226.23 − 781.78) / 781.78 = 104.178  → "10,417.76%"
 *     实际：104.178 × 100 × 100            = 1041776.32 → "1,041,776.32%"
 *
 *   这类错误**不崩溃、不报警、类型也对**（number 进 number 出），
 *   完全属于 docs/09 记的那类静默失效 —— 只能靠构建期守卫拦住。
 *
 * 检查什么
 * ------------------------------------------------------------------
 *   对 src 下所有 .vue / .ts：
 *     找到每个 `formatPercent(` 调用，取出**它的实参文本**（按括号配对，
 *     支持跨行与嵌套括号），若实参里出现 `* 100`，即判为错误。
 *
 *   为什么只查 `* 100`：只有「多乘一次 100」是我们要防的那个错，
 *   其它系数（如 `* 2`）是另一个问题，不做过度拦截以免误伤。
 *
 * 为什么必须先剥注释
 * ------------------------------------------------------------------
 *   修复这个 bug 的注释里**必然会写出那段错误代码**
 *   （例如「旧代码是 formatPercent(ratio * 100)」）。
 *   若把注释也当代码扫，就会把「正在解释问题的人」当成「问题本身」——
 *   结果是开发者只能二选一：要么删掉注释，要么关掉检查。
 *   两种结局都在反向推动「不要写清原因」，所以注释必须剥离。
 *   （同一个取舍见 scripts/check-css-vars.mjs。）
 *
 * 用法
 * ------------------------------------------------------------------
 *   npm run check:pct        # 人工排查
 *   npm run build            # 已串联：构建前自动跑
 *   node scripts/check-format-percent.mjs --selftest   # 自检扫描器本身
 *
 * 退出码：0 = 通过；1 = 发现双乘 100（阻断构建）
 */

import { readFileSync, readdirSync } from 'node:fs'
// ⚠️ `extname` 在 node:path 里，不在 node:fs ——
//    写错会直接 SyntaxError（守卫自己崩掉，而退出码同样是 1，
//    看起来与“成功拦下错误”一模一样，见 docs/09 附录 B 的坑 1）。
import { join, relative, dirname, extname } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = join(HERE, '..')

/** 被守卫的函数名 → 说明（都遵循「输入是小数比率」这一约定） */
const GUARDED = ['formatPercent']
/** 扫描后缀 */
const SCAN_EXT = new Set(['.vue', '.ts'])

/**
 * 剥离注释：**保留换行与行结构**（报告行号要与原文件对齐）。
 *
 * - `.vue`：额外剥离 HTML 注释（模板里处处都是）
 * - 全部：剥离 `/* *\/` 与 `//`
 *
 * 代价（可接受）：字符串里的 `//` 可能被误剥离 → 最坏是**漏报**，不会误报。
 */
export function stripComments(text, ext) {
  let s = text
  if (ext === '.vue') {
    s = s.replace(/<!--[\s\S]*?-->/g, (m) => m.replace(/[^\n]/g, ' '))
  }
  s = s.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '))
  s = s.replace(/(^|[^:'"`\\])\/\/.*$/gm, '$1')
  return s
}

/**
 * 找出所有 `name(` 调用并取出实参文本（括号配对，支持跨行/嵌套）。
 *
 * @param {string} text 已剥注释的源码
 * @param {string} name 函数名
 * @returns {{index:number, arg:string}[]}
 */
export function findCalls(text, name) {
  const results = []
  // (?<![\w$.]) 防止命中 `xxxformatPercent(` / `obj.formatPercent(` 之外的误配
  const re = new RegExp(`(?<![\\w$.])${name}\\s*\\(`, 'g')
  let m
  while ((m = re.exec(text)) !== null) {
    const open = m.index + m[0].length - 1
    let depth = 0
    let i = open
    for (; i < text.length; i += 1) {
      const ch = text[i]
      if (ch === '(') depth += 1
      else if (ch === ')') {
        depth -= 1
        if (depth === 0) break
      }
    }
    results.push({ index: m.index, arg: text.slice(open + 1, i) })
  }
  return results
}

/** 实参里是否写了「再乘一次 100」 */
export function hasTimesHundred(argText) {
  return /\*\s*100(?![\d.])/.test(argText) || /\*\s*1e2(?![\d.])/i.test(argText)
}

/** 由字符偏移求（1 起始的）行号 */
function lineOf(text, index) {
  let line = 1
  for (let i = 0; i < index && i < text.length; i += 1) {
    if (text[i] === '\n') line += 1
  }
  return line
}

/** 递归收集待扫描文件 */
function walk(dir, out = []) {
  let entries
  try {
    entries = readdirSync(dir, { withFileTypes: true })
  } catch {
    return out
  }
  for (const entry of entries) {
    if (['node_modules', 'dist', '.git'].includes(entry.name)) continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) walk(full, out)
    else if (SCAN_EXT.has(extname(entry.name))) out.push(full)
  }
  return out
}

// ===========================================================================
// 自检：确认扫描器「该抓的抓、该放的放」
// ===========================================================================
function selftest() {
  const cases = [
    // [源码, 期望发现数, 说明]
    ['const a = formatPercent(x * 100)', 1, '★ 双乘 100（应抓）'],
    ['const a = formatPercent((x ?? 0) * 100)', 1, '★ 括号 + 双乘（应抓）'],
    ['const a = formatPercent(\n  y * 100,\n)', 1, '★ 跨行实参（应抓）'],
    ['const a = formatPercent(x * 100, 0)', 1, '★ 带 digits（应抓）'],
    ['const a = formatPercent(x * 1e2)', 1, '★ 科学计数写法（应抓）'],
    ['const a = formatPercent(x)', 0, '正确写法（应放）'],
    ['const a = formatPercent(x, 0)', 0, '正确写法 + digits（应放）'],
    ['const a = formatPercent(rate / 100)', 0, '除以 100 是另一回事（应放）'],
    ['const a = formatPercent(x * 1000)', 0, '乘 1000 不在本守卫范围（应放）'],
    ['const a = formatSignedPercent(x * 100)', 0, '另一个函数（应放）'],
    ['const a = obj.formatPercent(x * 100)', 0, '成员调用不是本模块的函数（应放）'],
    ['// 旧代码曾写 formatPercent(x * 100)', 0, '注释里的示例（应放）'],
    ['/* formatPercent(x * 100) */', 0, '块注释里的示例（应放）'],
    ['<!-- formatPercent(x * 100) -->', 0, 'HTML 注释里的示例（应放，.vue）'],
  ]

  let failed = 0
  for (const [src, expected, label] of cases) {
    const ext = src.startsWith('<!--') ? '.vue' : '.ts'
    const clean = stripComments(src, ext)
    let found = 0
    for (const name of GUARDED) {
      for (const call of findCalls(clean, name)) {
        if (hasTimesHundred(call.arg)) found += 1
      }
    }
    const ok = found === expected
    if (!ok) failed += 1
    console.log(`  ${ok ? '✅' : '❌'} ${label}：期望 ${expected} 处，实际 ${found} 处`)
  }

  if (failed > 0) {
    console.error(`\n❌ 自检失败：${failed} 条用例与预期不符（扫描器本身有问题）\n`)
    process.exit(1)
  }
  console.log(`\n✅ 自检通过：${cases.length} 条用例全部符合预期\n`)
  process.exit(0)
}

if (process.argv.includes('--selftest')) {
  selftest()
}

// ===========================================================================
// 正式扫描
// ===========================================================================
const offenders = []
let scanned = 0
let calls = 0

for (const file of walk(join(ROOT, 'src'))) {
  const ext = extname(file)
  const raw = readFileSync(file, 'utf8')
  const clean = stripComments(raw, ext)
  const rawLines = raw.split(/\r?\n/)
  scanned += 1

  for (const name of GUARDED) {
    for (const call of findCalls(clean, name)) {
      calls += 1
      if (!hasTimesHundred(call.arg)) continue
      const line = lineOf(clean, call.index)
      offenders.push({
        file: relative(ROOT, file),
        line,
        text: (rawLines[line - 1] ?? '').trim(),
      })
    }
  }
}

if (offenders.length > 0) {
  console.error('\n❌ 发现「百分比被乘了两次 100」（显示值会大 100 倍，且不会报错）：\n')
  for (const o of offenders) {
    console.error(`  ${o.file}:${o.line}`)
    console.error(`     ${o.text.slice(0, 120)}`)
  }
  console.error(
    '\n修法：把实参里的 `* 100` 删掉 —— formatPercent / formatSignedPercent 的输入',
  )
  console.error('      就是**小数比率**，函数内部已经 ×100（后端比率字段同理：')
  console.error('      margin_ratio / roe / win_rate / fee_rate / maintenance_margin /')
  console.error('      interest_rate / dividend.rate 都是 0.005 这种量级）。')
  console.error('\n保证金率还应该用 formatMarginRatio(ratio)：它会把后端的 null')
  console.error('（无持仓 = Infinity）显示成「—」，而不是 0.00%。\n')
  process.exit(1)
}

console.log(
  `✅ 百分比口径检查通过：扫描 ${scanned} 个文件、${calls} 处 formatPercent 调用，未发现重复 ×100`,
)

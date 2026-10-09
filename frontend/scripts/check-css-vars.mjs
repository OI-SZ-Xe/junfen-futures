#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/check-css-vars.mjs
 * 用途: 检查所有 `var(--xxx)` 引用的 CSS 变量是否真实存在。
 *
 * 为什么需要这个脚本
 * ------------------------------------------------------------------
 *   CSS 自定义属性拼错**永远不会报错**：
 *     `background-color: var(--up)`   ← 项目里只有 --color-up
 *   浏览器会直接忽略这条声明，元素退回透明/继承色。
 *   构建、类型检查、单元测试全都不报 —— 属于 docs/09 记的那类静默失效。
 *
 *   真实事故（本脚本就是为了它写的）：
 *     OrderPanel 的买入/卖出按钮写成 `var(--up)` → 背景透明 + 白字 →
 *     **深色主题看着正常**（白字压在深面板上），
 *     **浅色主题按钮完全看不见**（白字压在浅面板上）。
 *     用户反馈「按钮不显示」，而 DOM、事件、tooltip 全都正常。
 *
 * 检查范围
 * ------------------------------------------------------------------
 *   · src/ 下所有 .vue / .ts / .css
 *   · tailwind.config.js（颜色令牌常在这里映射到 var(...)
 *   · index.html（主题内联脚本）
 *   · 定义来源：所有 .css 文件里的 `--x:` 声明
 *   · `--el-*` 豁免（Element Plus 运行时注入，源码里找不到定义）
 *
 * 用法
 * ------------------------------------------------------------------
 *   npm run check:css          # 人工排查
 *   npm run build              # 已串联：构建前自动跑（见 package.json）
 *
 * 退出码：0 = 通过；1 = 发现未定义变量（会阻断构建）
 */

import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative, extname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { dirname } from 'node:path'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = join(HERE, '..')

/** 扫描文件的后缀 */
const SCAN_EXT = new Set(['.vue', '.ts', '.css'])
/** 额外单独扫描的文件（不在 src 下） */
const EXTRA_FILES = ['tailwind.config.js', 'vite.config.ts', 'index.html']
/** 豁免前缀：Element Plus 在运行时注入，源码里必然找不到定义 */
const EXEMPT_PREFIXES = ['--el-']
/** 递归收集文件 */
function walk(dir, out = []) {
  let entries
  try {
    entries = readdirSync(dir, { withFileTypes: true })
  } catch {
    return out
  }
  for (const entry of entries) {
    if (entry.name === 'node_modules' || entry.name === 'dist' || entry.name === '.git') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) walk(full, out)
    else if (SCAN_EXT.has(extname(entry.name))) out.push(full)
  }
  return out
}

/**
 * 剥离注释（保留行结构，便于报告行号）。
 *
 * ★ 为什么必须剥离：
 *   解释这个 bug 的注释里**必然会引用那段错误代码**
 *   （例如「曾写成 style="background-color: var(--up)"」）。
 *   若把注释也当代码扫，就会把「正在说明问题的人」当成「问题本身」——
 *   结果是开发者只能二选一：要么删掉注释，要么关掉检查。
 *   两种结局都在反向推动「不要写下原因」，所以必须剥离。
 *
 * 代价（可接受）：`//` 与 `/*` 出现在字符串里时会被误剥离。
 *   对本脚本而言只可能造成**漏报**，不会造成误报 ——
 *   漏报由 `npm run build` 里的调用频率兵兵底。
 */
function stripComments(text, ext) {
  let s = text
  // HTML 注释（模板里常用）
  if (ext === '.vue' || ext === '.html') {
    s = s.replace(/<!--[\s\S]*?-->/g, (m) => m.replace(/[^\n]/g, ' '))
  }
  // 块注释
  s = s.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '))
  // 行注释：仅处理 .ts / .css / .vue（.html 不适用）
  s = s.replace(/(^|[^:'"`\\])\/\/.*$/gm, '$1')
  return s
}

// ---------------------------------------------------------------------------
// 1) 收集「已定义」的变量
// ---------------------------------------------------------------------------
const defined = new Set()
for (const file of walk(join(ROOT, 'src'))) {
  if (extname(file) !== '.css') continue
  // ⚠️ 定义来源也要剥注释：否则注释里举例的 `--xxx:` 会被当成已定义，
  //    进而**掩盖**真正的拼写错误（误报的反面：漏报）。
  const content = stripComments(readFileSync(file, 'utf8'), '.css')
  // 匹配 `--name:`（允许行首缩进）
  for (const m of content.matchAll(/^\s*(--[a-zA-Z0-9-]+)\s*:/gm)) defined.add(m[1])
}

// ---------------------------------------------------------------------------
// 2) 收集「被引用」的变量
// ---------------------------------------------------------------------------
const files = [...walk(join(ROOT, 'src'))]
for (const extra of EXTRA_FILES) {
  const full = join(ROOT, extra)
  try {
    statSync(full)
    files.push(full)
  } catch {
    /* 文件不存在则跳过 */
  }
}

/** @type {{file:string,line:number,name:string,text:string}[]} */
const usages = []
for (const file of files) {
  const ext = extname(file)
  // 行号要对齐原文件 → 用「剥注释但不改变行数」的文本
  const raw = readFileSync(file, 'utf8')
  const lines = stripComments(raw, ext).split(/\r?\n/)
  const rawLines = raw.split(/\r?\n/)
  lines.forEach((line, index) => {
    for (const m of line.matchAll(/var\(\s*(--[a-zA-Z0-9-]+)(\s*,\s*([^)]*))?/g)) {
      usages.push({
        file: relative(ROOT, file),
        line: index + 1,
        name: m[1],
        // 是否写了回退值（var(--x, fallback)）：有回退值不会「看不见」，
        // 但也意味着**永远不会跟随主题** —— 属于「不报错的错误用法」。
        hasFallback: m[3] !== undefined,
        // 报告时显示原行（含注释），便于定位
        text: (rawLines[index] ?? '').trim(),
      })
    }
  })
}

// ---------------------------------------------------------------------------
// 3) 比对
// ---------------------------------------------------------------------------
const bad = usages.filter(
  (u) => !EXEMPT_PREFIXES.some((p) => u.name.startsWith(p)) && !defined.has(u.name),
)

if (bad.length > 0) {
  console.error('\n❌ 发现引用了未定义的 CSS 变量（浏览器会静默忽略，不会报错）：\n')
  for (const b of bad) {
    console.error(`  ${b.name}${b.hasFallback ? '（写了回退值）' : ''}`)
    console.error(`     ${b.file}:${b.line}`)
    console.error(`     ${b.text.slice(0, 100)}`)
  }
  console.error(`\n共 ${bad.length} 处。已定义的变量：`)
  console.error(`  ${[...defined].sort().join('  ')}`)
  console.error(
    '\n说明：带回退值的 var(--x, y) 不会「看不见」，但它永远不跟随主题切换 ——',
  )
  console.error('      属于不报错的错误用法，同样应改用已定义的令牌。')
  console.error('\n提示：项目里的令牌都带 `color-` 前缀（--color-up / --color-warning ...），')
  console.error('      不存在 --up / --warning / --danger 这类短名；')
  console.error('      等宽字体请用全局类 .num-mono（没有 --font-mono 变量）。\n')
  process.exit(1)
}

console.log(`✅ CSS 变量检查通过：${usages.length} 处引用，全部已定义（共 ${defined.size} 个变量）`)

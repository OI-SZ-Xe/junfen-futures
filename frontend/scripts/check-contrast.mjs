#!/usr/bin/env node
/**
 * 文件路径: frontend/scripts/check-contrast.mjs
 * 用途: 【构建期守卫】浅色/深色主题下所有**文字令牌**的对比度必须达标（彩排 P2 #4）。
 *
 * ★★ 为什么必须有这个脚本（它守的是“看不见的文字”）
 *   彩排实测：浅色主题下 127 个文本节点采样，最低 **1.36:1**，远低于 WCAG AA。
 *   这类问题有两个特点：
 *     · **不报错**：颜色只在运行时生效，TypeScript 不看 CSS，构建零警告；
 *     · **只被人眼发现**：DOM 在、事件通、数值对 —— 就是看不清（同 docs/09 S17）。
 *   所以必须把判定**算出来**，而不是靠“我觉得这个灰够深”。
 *
 * ★ 判定规则（WCAG 2.1）
 *   · 正文文字  ≥ **4.5:1**（1.4.3 AA）
 *   · 非文字/图形（边框、图标）≥ **3:1**（1.4.11）
 *   · 对比度用**相对亮度**公式（sRGB 线性化），不做“肉眼估”
 *
 * ★ 约束面（为什么不是“所有令牌 × 所有令牌”）
 *   只对**真实会同时出现的组合**提要求：
 *     · 中和文字（primary/secondary/disabled）→ 必须过 3 个中性底色
 *       （bg-primary / bg-secondary / bg-tertiary）；
 *     · 彩色文字（涨/跌/强调/警告/危险）→ 除 3 个中性底色外，
 *       还要过**它自己的浅底色**（如 text-up 在 --color-up-bg 单元格上）。
 *   ⚠️ 不要求“涨色 vs 跌色底”这类组合 —— 界面上不存在那种单元格，
 *      强行要求会把颜色逼到荒谬的取值（这不是“更严格”，是脱离实际）。
 *
 * ★ 层次检查（避免“全部达标 = 看起来一样”）
 *   达标有一个副作用：把 disabled 提亮到 4.5 后可能和 secondary 撞色，
 *   于是“禁用/次要”的视觉层次消失。因此额外断言**亮度顺序**：
 *     text-primary 亮/深 > text-secondary > text-disabled
 *   （深色主题是“越亮越突出”，浅色主题是“越深越突出” —— 两个方向都检查。）
 *
 * 用法: npm run check:contrast   （已串联进 npm run build）
 * 退出码: 0 = 通过；1 = 有令牌不达标（会阻断构建）
 */

import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = join(HERE, '..')
const CSS_FILE = join(ROOT, 'src/assets/styles/global.css')

// ===========================================================================
// 颜色工具（WCAG 相对亮度）
// ===========================================================================
/** `#rrggbb` → [r,g,b]（0~255） */
function parseHex(hex) {
  const h = String(hex).trim().replace('#', '')
  if (!/^[0-9a-fA-F]{6}$/.test(h)) return null
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16))
}

/** sRGB 分量 → 线性值 */
function toLinear(channel) {
  const c = channel / 255
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

/** 相对亮度 */
function luminance(rgb) {
  const [r, g, b] = rgb.map(toLinear)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

/** 对比度（两色比值，结果 ≥1） */
function contrast(a, b) {
  const la = luminance(a)
  const lb = luminance(b)
  const [hi, lo] = la > lb ? [la, lb] : [lb, la]
  return (hi + 0.05) / (lo + 0.05)
}

// ===========================================================================
// 读 CSS 变量（**剥掉注释**：注释里必然写着旧色值与实测数字）
// ===========================================================================
const css = readFileSync(CSS_FILE, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')

function readTheme(theme) {
  const re = new RegExp(`:root\\[data-theme='${theme}'\\]\\s*\\{([\\s\\S]*?)\\n\\}`)
  const m = css.match(re)
  if (!m) return {}
  const out = {}
  for (const hit of m[1].matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) {
    out[hit[1]] = hit[2].trim()
  }
  return out
}

const THEMES = { dark: readTheme('dark'), light: readTheme('light') }

// ===========================================================================
// 检查表
// ===========================================================================
/** 三个中性底色（所有文字都要过） */
const NEUTRAL_SURFACES = ['--bg-primary', '--bg-secondary', '--bg-tertiary']

/**
 * 文字令牌 → 它还要额外过的“自己的浅底色”。
 * 空数组 = 只需过中性底色。
 */
const TEXT_TOKENS = [
  { token: '--text-primary', extra: [] },
  { token: '--text-secondary', extra: [] },
  { token: '--text-disabled', extra: [] },
  { token: '--color-up', extra: ['--color-up-bg'] },
  { token: '--color-down', extra: ['--color-down-bg'] },
  { token: '--color-accent', extra: [] },
  { token: '--color-warning', extra: [] },
  { token: '--color-danger', extra: [] },
]

/** 非文字令牌（≥3:1） */
const NON_TEXT_TOKENS = [
  { token: '--color-legend-border', surfaces: ['--bg-primary', '--bg-secondary', '--bg-tertiary'] },
]

const AA_TEXT = 4.5
const AA_NON_TEXT = 3

const problems = []
let checks = 0

function check(label, ok, detail) {
  checks += 1
  if (!ok) problems.push(`${label} — ${detail}`)
  return ok
}

console.log('对比度守卫（WCAG AA：文字 ≥4.5，非文字 ≥3）')
console.log(`读取：${CSS_FILE.replace(ROOT, 'frontend')}`)

for (const [theme, vars] of Object.entries(THEMES)) {
  console.log(`\n=== ${theme} ===`)
  if (!vars['--bg-primary']) {
    problems.push(`${theme} 主题块没读到（选择器变了？）`)
    continue
  }

  for (const { token, extra } of TEXT_TOKENS) {
    const fg = parseHex(vars[token] ?? '')
    if (!fg) {
      check(`${theme} ${token}`, false, `颜色读不出来（值=${vars[token]}）`)
      console.log(`  ❌ ${token.padEnd(20)} 值缺失/非法`)
      continue
    }
    const surfaces = [...NEUTRAL_SURFACES, ...extra]
    const results = surfaces.map((s) => {
      const bg = parseHex(vars[s] ?? '')
      return { surface: s, ratio: bg ? contrast(fg, bg) : 0, ok: Boolean(bg) }
    })
    const worst = results.reduce((a, b) => (a.ratio < b.ratio ? a : b))
    const ok = results.every((r) => r.ok && r.ratio >= AA_TEXT)
    check(`${theme} ${token}`, ok, `最低 ${worst.ratio.toFixed(2)}:1（${worst.surface}）`)
    console.log(
      `  ${ok ? '✅' : '❌'} ${token.padEnd(20)} ${vars[token]}  最低 ` +
        `${worst.ratio.toFixed(2)}:1 @ ${worst.surface}`,
    )
  }

  for (const { token, surfaces } of NON_TEXT_TOKENS) {
    const fg = parseHex(vars[token] ?? '')
    if (!fg) continue
    const results = surfaces.map((s) => contrast(fg, parseHex(vars[s] ?? '#000000')))
    const worst = Math.min(...results)
    const ok = worst >= AA_NON_TEXT
    check(`${theme} ${token}`, ok, `最低 ${worst.toFixed(2)}:1（需 ≥${AA_NON_TEXT}）`)
    console.log(
      `  ${ok ? '✅' : '❌'} ${token.padEnd(20)} ${vars[token]}  最低 ${worst.toFixed(2)}:1（非文字 ≥3）`,
    )
  }

  // ---- 层次：primary 比 secondary 突出，secondary 比 disabled 突出 ----
  //   深色主题“亮 = 突出”，浅色主题“深 = 突出”，因此用亮度差判断方向。
  const lum = (t) => {
    const rgb = parseHex(vars[t] ?? '')
    return rgb ? luminance(rgb) : -1
  }
  const [lp, ls, ld] = ['--text-primary', '--text-secondary', '--text-disabled'].map(lum)
  const moreProminent = theme === 'dark' ? (a, b) => a > b : (a, b) => a < b
  const okOrder = moreProminent(lp, ls) && moreProminent(ls, ld)
  check(`${theme} 文字层次顺序`, okOrder, `primary=${lp.toFixed(3)} secondary=${ls.toFixed(3)} disabled=${ld.toFixed(3)}`)
  console.log(
    `  ${okOrder ? '✅' : '❌'} 层次顺序 primary(${lp.toFixed(3)}) > secondary(${ls.toFixed(3)}) > disabled(${ld.toFixed(3)})` +
      (theme === 'light' ? '（浅色：数值越小越突出）' : ''),
  )
}

// ===========================================================================
// 反证：确认这些阈值**真的能失败**
// ===========================================================================
//   ★ 没有这一段，就无法排除“阈值只是碰巧都成立”。
//   用彩排实测的旧值代入，必须不达标：
//     浅色 text-disabled 旧值 #8c959f → 2.60:1
//     深色 text-disabled 旧值 #484f58 → 1.84:1
console.log('\n=== 反证（旧值必须不达标，否则说明阈值形同虚设）===')
const lightOld = parseHex('#8c959f')
const darkOld = parseHex('#484f58')
const backChecks = [
  ['浅色旧 text-disabled #8c959f vs bg-tertiary', contrast(lightOld, parseHex(THEMES.light['--bg-tertiary']))],
  ['深色旧 text-disabled #484f58 vs bg-tertiary', contrast(darkOld, parseHex(THEMES.dark['--bg-tertiary']))],
]
for (const [label, ratio] of backChecks) {
  const ok = ratio < AA_TEXT
  check(`反证 ${label}`, ok, `实际 ${ratio.toFixed(2)}:1（需 <4.5）`)
  console.log(`  ${ok ? '✅' : '❌'} ${label} = ${ratio.toFixed(2)}:1`)
}

// ===========================================================================
console.log('\n' + '='.repeat(70))
if (problems.length > 0) {
  console.log(`❌ 对比度守卫未通过：${checks - problems.length}/${checks} 项`)
  for (const p of problems) console.log(`   · ${p}`)
  process.exit(1)
}
console.log(`✅ 对比度守卫通过：${checks}/${checks} 项（两套主题 · 含反证）`)

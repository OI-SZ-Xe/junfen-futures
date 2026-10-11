/**
 * 文件路径: frontend/scripts/check-number-input.mjs
 * 用途: **构建期守卫** —— 禁止把「绑到 `type="number"` 的变量」当成字符串用。
 *
 * ★★★ 为什么要专门写一个守卫（这是一个真实缺陷留下的疤）
 *
 *   Vue 对 `<input type="number">` 上的 `v-model` 会**自动把值转成 number**：
 *     ref('')        → 用户手打 "100000" → 100000 （number）
 *     快捷按钮 String(x)                    → "100000"（string）
 *
 *   于是代码里的 `xxx.value.trim()` 在**用户手打一个字之后**就抛 TypeError。
 *   而异常抛在 computed / watcher / 点击处理器里 —— Vue 只打一条 warn，
 *   **界面上完全没有任何反应**（没有提示、没有 loading、没有请求）。
 *
 *   最阴的地方在于：
 *     · 所有**快捷按钮**（借满 / 最大 / 预填）都走 String(...) → 全部正常；
 *     · 于是「点按钮能用、手打不行」这种极不直观的现象会长期存在；
 *     · TypeScript 拦不住 —— `ref('')` 让 `.trim()` 在类型上完全合法，
 *       类型与运行期不一致（docs/09 S5 的同类问题：类型对 ≠ 运行期对）。
 *   本项目实测在 **5 个组件 / 6 个输入框**上同时存在这个缺陷
 *   （借款、下单数量、导演改价、导演事件幅度、导演改余额）。
 *
 * ★ 本守卫检查什么
 *   对每个 .vue / .ts：
 *     1) 找出所有 `<input ... type="number" ...>` 元素上的 `v-model="表达式"`，
 *        取出被绑定的**变量名**（支持 `form.x` / `a.b.c`，取最后一段）；
 *     2) 若该变量在文件里被施以**字符串方法**（trim / split / startsWith / endsWith /
 *        padStart / replace / toUpperCase ...）或与 `''` 做**严格相等**比较 → 报错。
 *
 * ⚠️ 两类允许的例外（否则会误报，见 docs/09 附录 B「检查工具的误报也是一种失效」）
 *   · `parseFloat/parseInt/Number(...)` 是**容忍 number** 的，不算违规；
 *   · DOM 事件取值（`(event.target as HTMLInputElement).value`）永远是 string，
 *     与本守卫无关（它不是 ref）。
 *
 * 退出码：0 = 通过；1 = 发现问题（构建应当失败）；2 = 守卫自身出错（也算失败！）
 */

import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const srcRoot = join(here, '..', 'src')

/** 会被调用但**容忍** number 的方法（不报错） */
const SAFE_METHODS = new Set(['parseFloat', 'parseInt', 'Number', 'String', 'isNaN', 'isFinite'])

/** 视为「字符串专用」的方法名（对 number 调用会崩或行为错误） */
const STRING_ONLY_METHODS = [
  'trim',
  'trimStart',
  'trimEnd',
  'split',
  'startsWith',
  'endsWith',
  'padStart',
  'padEnd',
  'toUpperCase',
  'toLowerCase',
  'includes',
  'indexOf',
  'lastIndexOf',
  'replace',
  'replaceAll',
  'match',
  'charAt',
  'slice',
  'substring',
]

const problems = []
const scanned = { files: 0, numberInputs: 0, boundVars: 0 }

/** 递归收集所有 ts / vue 文件 */
function walk(dir, out = []) {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) {
      if (entry === 'node_modules' || entry.startsWith('.')) continue
      walk(full, out)
    } else if (/\.(ts|vue)$/.test(entry)) {
      out.push(full)
    }
  }
  return out
}

/**
 * 找出「绑到 type="number" 输入框上的变量名」。
 *
 * 做法：先按 `<input ...>` 标签切块，只保留块内含 `type="number"` 的，
 * 再从块里取 `v-model="..."` 绑定的名字。
 * ⚠️ 刻意**不**用完整 HTML 解析：这些模板由本项目自己写，结构规整；
 *    用标签级切分足够，而且出错时更容易看懂（真正的解析器会让守卫本身变成维护负担）。
 */
function findBoundNames(source, file) {
  const names = new Map() // name → 行号（用于报错定位）
  // `<input` 到下一个 `>` 之间算一个标签块（模板里不会在其中出现 `>` 字符串）
  const tagRe = /<input\b[^>]*>/g
  let match
  while ((match = tagRe.exec(source)) !== null) {
    const tag = match[0]
    if (!/type\s*=\s*"number"/.test(tag)) continue
    scanned.numberInputs += 1
    const model = /v-model(?:\.\w+)*\s*=\s*"([^"]+)"/.exec(tag)
    if (!model) continue
    // `form.initialFund` → 取最后一段 `initialFund`；`a['b']` 这类取不到就跳过
    const expression = model[1].trim()
    const last = /([A-Za-z_$][\w$]*)\s*$/.exec(expression.replace(/\[[^\]]*\]/g, ''))
    if (!last) continue
    const line = source.slice(0, match.index).split('\n').length
    names.set(last[1], line)
    scanned.boundVars += 1
  }
  return names
}

/** 在源码里找出对该变量的字符串用法 */
function findStringMisuse(source, name, declaredLine) {
  const hits = []
  const lines = source.split('\n')
  for (const [index, line] of lines.entries()) {
    // 跳过注释行（注释里写 `.trim()` 是在解释这个 bug，不该被当成违规 —— 实测踩过）
    const trimmed = line.trim()
    if (trimmed.startsWith('//') || trimmed.startsWith('*') || trimmed.startsWith('/*')) continue
    for (const method of STRING_ONLY_METHODS) {
      // 形如 `xxx.value.trim(` 或 `xxx.trim(`（允许中间有空格）
      const re = new RegExp(`\\b${name}\\b(?:\\s*\\.\\s*value)?\\s*\\.\\s*${method}\\s*\\(`)
      if (re.test(line)) {
        // SAFE_METHODS 包裹的形式（如 String(x.trim())）不算 —— 实际极少，保持简单
        hits.push({ line: index + 1, text: trimmed, method })
      }
    }
    // 与空字符串做严格相等（手打后是 number，这个比较永远为 false）
    const strictEmpty = new RegExp(
      `\\b${name}\\b(?:\\s*\\.\\s*value)?\\s*===\\s*(''|"")\\s*\\|\\|\\s*\\b${name}\\b`,
    )
    if (strictEmpty.test(line)) {
      hits.push({ line: index + 1, text: trimmed, method: "=== ''" })
    }
    const strictEmpty2 = new RegExp(`\\b${name}\\b(?:\\s*\\.\\s*value)?\\s*===\\s*(''|"")`)
    if (strictEmpty2.test(line) && !/isBlankInput/.test(line)) {
      hits.push({ line: index + 1, text: trimmed, method: "=== ''" })
    }
  }
  return hits
}

function main() {
  const files = walk(srcRoot)
  scanned.files = files.length

  for (const file of files) {
    const source = readFileSync(file, 'utf8')
    const bound = findBoundNames(source, file)
    if (bound.size === 0) continue

    for (const [name, declaredLine] of bound) {
      const hits = findStringMisuse(source, name, declaredLine)
      for (const hit of hits) {
        problems.push({
          file: relative(join(here, '..'), file).replace(/\\/g, '/'),
          name,
          line: hit.line,
          declaredLine,
          method: hit.method,
          text: hit.text.slice(0, 110),
        })
      }
    }
  }

  console.log(
    `数字输入守卫：扫描 ${scanned.files} 个文件、` +
      `${scanned.numberInputs} 个 type="number" 输入框、${scanned.boundVars} 个绑定变量`,
  )

  if (problems.length > 0) {
    console.error('')
    console.error('❌ 发现「把 type="number" 的绑定变量当字符串用」的写法：')
    console.error('')
    for (const p of problems) {
      console.error(`  ${p.file}:${p.line}  [${p.name} → .${p.method}]`)
      console.error(`      ${p.text}`)
      console.error(
        `      ↳ v-model 绑到 type="number" 的输入框（第 ${p.declaredLine} 行）。` +
          '用户手打后该变量是 **number**，对它用字符串方法会抛 TypeError ——\n' +
          '        而异常抛在 computed/watcher/点击处理器里，界面上是「点了没反应」。\n' +
          '        改用 `parseNumberInput()` / `parsePositiveNumber()`（@/utils/numberInput）。',
      )
      console.error('')
    }
    console.error(
      `共 ${problems.length} 处。解法：取值统一走 @/utils/numberInput 的两个函数 ` +
        '（它们同时接受 string 与 number）。',
    )
    return 1
  }

  console.log('✅ 数字输入检查通过：没有把数字输入当字符串用')
  return 0
}

let code
try {
  code = main()
} catch (error) {
  // ★ 守卫自己崩掉也必须算失败（退出码与"检查失败"一致，便于 CI 兜住）
  console.error('❌ 数字输入守卫自身出错：', error)
  code = 2
}
process.exit(code)

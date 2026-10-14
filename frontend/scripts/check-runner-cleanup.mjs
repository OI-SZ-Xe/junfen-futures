/**
 * 文件路径: frontend/scripts/check-runner-cleanup.mjs
 * 用途: **构建期守卫** —— 保证每个「会建临时目录」的测试 runner 都注册了自清理。
 *
 * ★★★ 为什么要写这个守卫（这是把磁盘写满之后留下的疤）
 *
 *   本项目所有 `scripts/run-test-*.mjs` 都在 `os.tmpdir()` 下
 *   `mkdtempSync(...)` 一个目录（放 esbuild 产物，约 4~5 MB），
 *   但**从来不删**。日常跑一次 `verify:all` 就是 18~19 个目录，
 *   一天几十次、连着几个月 —— 2026-10-14 实测：
 *   一次性删掉 **536 个**历史目录、释放 **1.48 GB**，当时沙箱盘已经 **0 字节可用**
 *   （报 `ENOSPC`，连写一个证据文件都失败）。
 *
 *   为什么不能只靠「记得写」：
 *     · 新增一个 runner 是**复制粘贴**上一个的 —— 上游漏了，下游跟着漏；
 *     · 漏了**不会报错**：测试照样全绿，只有磁盘悄悄变少，
 *       而等到发现时现场已经积了几百个目录（找不到是谁留下的）。
 *   这与 `check:css` / `check:pct` / `check:number-input` 是同一类守卫：
 *   把「一次性的约定」变成「每次构建都强制检查」。
 *
 * ★ 本守卫检查什么
 *   对 `scripts/*.mjs` 里**每一个**调用了 `mkdtempSync(` 的文件：
 *     1) 必须从 `node:fs` 导入 `rmSync`（没有它根本删不掉）；
 *     2) 必须注册 `process.on('exit', ...)`。
 *   ★ 为什么必须是 `process.on('exit')` 而不是「在 `await import()` 之后写清理」：
 *     测试脚本末尾会调 `process.exit(0)`，它会**当场终结进程**，
 *     import 之后的代码**永远不会执行**（我第一版就这么写，实测**没生效**）。
 *     而 `process.exit()` 会触发 `exit` 处理器 —— 所以两者可以共存。
 *
 * ⚠️ 不检查「临时目录名是否唯一」这类无关项 —— 守卫只管一件事，误报率才低。
 *    （docs/09 附录 B：「检查工具的误报也是一种失效」。）
 *
 * 退出码：0 = 通过；1 = 发现问题（构建应当失败）
 */

import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const scriptsDir = here

/** 本守卫文件名 —— **必须排除自己**。
 *
 * ★ 为什么：本文件里会把 mkdtempSync( / rmSync( / process.on('exit', ...)
 *   这些字样写在**注释与错误提示文本**里，不排除的话它会“自己给自己打分”。
 *   （另有双保险：判据已改成只用剥掉注释/字符串后的代码，
 *     所以即使不排除也不会误判 —— 但排除掉更清楚。）
 */
const SELF = 'check-runner-cleanup.mjs'

/**
 * 建临时目录用的 API —— 真正的判据在下面循环里（已内联为正则）。
 *
 * ⚠️ 曾经是一个数组常量 `TEMP_MARKERS` + `some(re.test(code))`，
 *   现已内联，避免“定义了一组字符串、却忘了它也可能被注释满足”的歧义。
 *   保留这条注释是为了告诉后来者：**判据必须只看剥掉注释/字符串后的代码**。
 */

/**
 * 只剥**注释**（保留字符串字面量）。
 *
 * ★ 为什么需要两个版本：
 *   · 查 `process.on('exit', ...)` 必须**保留**那个 `'exit'` 字符串（剥了就变成 `''`）；
 *   · 查 `mkdtempSync(` / `rmSync(` 则必须**连字符串一起剥**，
 *     否则本文件把字写在提示文本里就会“自己给自己打分”。
 */
function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, ' ') // 块注释
    .replace(/(^|[^:])\/\/.*$/gm, '$1 ') // 行注释（避开 http:// 这类）
}

/**
 * 剥注释**和**字符串字面量（用于“这个 API 真的被调用了吗”这类判据）。
 *
 * ★★ 为什么必须剥（本守卫第一版就踩到的坑，与 docs/09 坑 17 同族）：
 *   第一版用 `source.includes('mkdtempSync(')` —— 于是
 *   **注释里提一句、或错误提示文本里写一句**，就会被当成“真的建了临时目录”，
 *   本文件（通篇在讲这些字）把自己判成了“合规的建临时目录者”。
 *   ⇒ 判据必须只看**代码**。
 *
 * ⚠️ 这是**近似**实现（正则剥串，不写完整词法器）：对本项目这种
 *   “每行一句、极少嵌套模板串”的脚本足够，且失效方向是**报红（偏保守）**。
 */
function stripCommentsAndStrings(source) {
  return stripComments(source)
    .replace(/'(?:[^'\\]|\\.)*'/g, "''") // 单引号串
    .replace(/"(?:[^"\\]|\\.)*"/g, '""') // 双引号串
    .replace(/`(?:[^`\\]|\\.)*`/g, '``') // 模板串
}

const problems = []
const stats = { scanned: 0, createsTemp: 0, ok: 0 }

const files = readdirSync(scriptsDir)
  .filter((name) => name.endsWith('.mjs'))
  .filter((name) => name !== SELF)
  .sort()

for (const file of files) {
  const raw = readFileSync(join(scriptsDir, file), 'utf8')
  const codeNoComments = stripComments(raw)
  const codeNoStrings = stripCommentsAndStrings(raw)
  stats.scanned += 1

  // ★ 用“无字符串”版本：要求是**真的调用** mkdtempSync(...)，不是注释/提示文本里提到
  const createsTemp = /\bmkdtempSync\s*\(/.test(codeNoStrings)
  if (!createsTemp) continue
  stats.createsTemp += 1

  const missing = []
  // ① 必须**调用** rmSync(...) —— 只 import 不算。
  //   ⚠️ 这条是反证逼出来的：把 `rmSync(outDir, ...)` 换成 `void outDir` 之后，
  //      旧判据 `\brmSync\b` 仍然为真（因为 import 那一行里还有 rmSync），
  //      于是“删不掉目录”这种真故障**不会被发现**。要求出现调用括号。
  if (!/\brmSync\s*\(/.test(codeNoComments)) {
    missing.push('未**调用** rmSync(...)（只 import 不算 —— 目录依旧删不掉）')
  }
  // ② 必须注册 exit 处理器。
  //   ★ 用**剥注释**版本查（保留 'exit' 字符串），否则注释里写一句
  //     `process.on('exit', ...)` 就能骗过守卫（反证③ 实测如此）。
  const hasExitHook = /process\.on\(\s*['"]exit['"]\s*,/.test(codeNoComments)
  if (!hasExitHook) {
    missing.push("未注册 process.on('exit', ...) 自清理")
  }
  // ③ 反查：清理写在 `await import(` 之后 = 失效写法
  const importIdx = codeNoComments.indexOf('await import(')
  if (importIdx >= 0 && !hasExitHook) {
    const afterImport = codeNoComments.slice(importIdx)
    if (/\brmSync\s*\(/.test(afterImport)) {
      missing.push('清理代码写在 await import() 之后 —— process.exit() 会让它永远执行不到')
    }
  }

  if (missing.length > 0) {
    problems.push({ file, missing })
  } else {
    stats.ok += 1
  }
}

if (problems.length > 0) {
  console.error('❌ runner 自清理守卫未通过：')
  for (const p of problems) {
    console.error(`   · ${p.file}`)
    for (const m of p.missing) console.error(`       - ${m}`)
  }
  console.error(
    '\n修法：在该 runner 里（`const outFile = ...` 之后）加上：\n' +
      "  function cleanupOutDir() { try { rmSync(outDir, { recursive: true, force: true }) } catch {} }\n" +
      "  process.on('exit', cleanupOutDir)\n" +
      '并确保从 node:fs 导入了 rmSync。\n' +
      '（理由见本文件头：漏了不会报错，只会把磁盘慢慢写满。）',
  )
  process.exit(1)
}

console.log(
  `✅ runner 自清理守卫通过（扫描 ${stats.scanned} 个脚本，` +
    `${stats.createsTemp} 个会建临时目录，全部已注册 process.on('exit') 自清理）`,
)
process.exit(0)

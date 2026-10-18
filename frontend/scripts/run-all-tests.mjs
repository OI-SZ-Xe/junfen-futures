/**
 * 文件路径: frontend/scripts/run-all-tests.mjs
 * 用途: **前端全部测试的一键跑法**（彩排前自检用）。
 *
 * ★★ 为什么不直接 `npm run a && npm run b && ...`
 *   链式 `&&` 是**快速失败**的：第一个失败就停，后面的**根本不会执行**。
 *   彩排前想要的恰恰相反 —— 一次跑完、看到**全部**结果（到底挂了几个、挂在哪个）。
 *   因此本脚本：**每个用例独立子进程、失败不中断、最后打一张汇总表**。
 *
 * ★★ 失败绝不放过
 *   只要有任一用例失败，进程退出码为 1（可用于 CI / 脚本门禁）。
 *   并且会把**失败用例的原始输出**贴出来（截尾），而不是只报一个数字 ——
 *   否则“变红了但不知道为什么”会让人去猜。
 *
 * ★★ 为什么读 npm scripts 而不是自己拼 node 命令
 *   单一真源：跑的就是 `npm run test:kline` 那一条，与人工执行**完全一致**。
 *   若这里另拼一份命令，某天 `package.json` 改了而这里没改 →
 *   汇总说“全绿”但实际没跑那个测试（本项目最忌讳的“假绿”）。
 *
 * 用法:
 *   node scripts/run-all-tests.mjs            # 跑全部（含构建与静态守卫）
 *   node scripts/run-all-tests.mjs --fast     # 跳过构建（只跑测试与守卫）
 *   node scripts/run-all-tests.mjs --only test:mobile-p1,test:mobile-p1-2
 */

import { spawnSync } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const root = join(here, '..')

const args = process.argv.slice(2)
const FAST = args.includes('--fast')
const onlyArg = args.find((a) => a.startsWith('--only'))
const ONLY = onlyArg
  ? (onlyArg.includes('=') ? onlyArg.split('=')[1] : args[args.indexOf(onlyArg) + 1] ?? '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
  : null

/**
 * 用例清单（**顺序有讲究**）。
 *
 * ★ 分组理由：
 *   1) 静态守卫 —— 毫秒级，先跑。它们拦的是「构建期就该发现」的错误类
 *      （CSS 变量名拼错 / 百分比重复 ×100 / 数字输入当字符串用）。
 *      先跑它们能在 3 秒内给出结论，不必等 10 分钟的测试。
 *   2) 构建 —— 类型检查 + 产物生成（产物级校验依赖 dist）。
 *   3) 行为测试 —— 逐个功能模块。
 *
 * ⚠️ 这里列的是 **npm script 名**，不是命令；缺少的脚本会在启动时大声报错，
 *    而不是静默跳过（“少跑一个却报全绿”是最危险的失败方式）。
 */
const STEPS = [
  // ---------- 1) 静态守卫（毫秒~秒级） ----------
  { script: 'check:css', label: 'CSS 变量守卫（防变量名拼错 → 浅色下按钮“消失”）' },
  { script: 'check:pct', label: '百分比口径守卫（防 formatPercent 重复 ×100）' },
  { script: 'check:number-input', label: '数字输入守卫（防把 number 当 string 用 .trim()）' },
  { script: 'check:pct:self', label: '百分比守卫的**自检**（防守卫自己坏了还报绿）' },

  // ---------- 2) 构建（类型检查 + 产物） ----------
  { script: 'build', label: '真构建（vue-tsc 类型检查 + vite 产物，零警告）', build: true },

  // ---------- 3) 行为测试 ----------
  { script: 'test:ws', label: 'WS 4009 互踢（连接语义）' },
  { script: 'test:kline', label: 'K 线悬浮 tooltip（历史可取数 + 渲染 + 数据链路）' },
  { script: 'test:loan', label: '贷款表单（非满额必须发请求 / 后端 4xx 必须提示）' },
  { script: 'test:tour', label: '新手引导重播（每次从第 1 步 / 缺目标不静默跳）' },
  { script: 'test:channel', label: '频道重进（侧边栏动态入口 + 加入页三支逻辑）' },
  { script: 'test:channel-wallet', label: '频道资金独立（两套钱包隔离 + 域传递）' },
  {
    script: 'test:director-apply',
    label: '申请成为导演入口（登录/注册/帮助页入口 + 点击真的跳转）',
  },
  {
    script: 'test:achievement-condition',
    label: '成就解锁条件（42 条翻译 + 三种状态 DOM + 不剧透隐藏成就）',
  },
  {
    script: 'test:mobile-back-home',
    label: '手机端「返回交易大厅」置顶项（4 个页面都能回大厅）',
  },
  {
    script: 'check:runner-cleanup',
    label: 'runner 自清理守卫（每个建临时目录的 runner 必须注册 process.on(exit)）',
  },
  {
    script: 'check:contrast',
    label: '对比度守卫（WCAG AA：文字 ≥4.5 / 非文字 ≥3，两套主题 + 反证）',
  },
  {
    script: 'test:admin-user-ops',
    label: '超管用户管理（删用户 / 改余额 / 批量清理）',
  },
  {
    script: 'test:ui-prefs',
    label: 'UI 偏好（余额格式 / 弹窗风格 / 倒计时每秒递减 / 震动可诊断）',
  },
  {
    script: 'test:rehearsal-fixes',
    label: '彩排修复（P0-1 游客 401 不断行情 / P1-2 贷款面板 / P0-2 vercel.json）',
  },
  {
    script: 'test:kline-legend',
    label: 'K 线图例（组件级：真实组件 + 真实 mousemove + 图例进 DOM）',
  },
  {
    script: 'test:score-system',
    label: '分数系统（均分是状态 + 考试后前端跟着变 + 平时不动）',
  },
  {
    script: 'test:offline-penalty',
    label: '挂机惩罚（离线收益 ×0.1：规则下发 + 面板展示 + 不写死数字）',
  },
  {
    script: 'test:director-script',
    label: '导演剧本库（一键加载剧情）',
  },
  {
    script: 'test:broadcast-scope',
    label: '行情帧不跨域（插针后价格来回跳）',
  },
  {
    script: 'test:market-circuit',
    label: '行情熔断（锁定三态 + 倒计时 + 列表/K线/下单面板三处 UI + 平仓不受影响）',
  },
  {
    script: 'test:event-countdown',
    label: '事件倒计时（每秒递减 + 30s/10s 阀值 + Mode C 隐藏 + 黑天鹅不显示）',
  },
  {
    script: 'test:settlement-list',
    label: '结算单列表（50 条渲染进 DOM / null 字段安全 / 高度链不塌陷）',
  },
  {
    script: 'test:strategy-panel',
    label: '策略面板（页面可滚 / 账单数字列纯数字 / 盈亏恒等式 + 差额警告）',
  },
  {
    script: 'test:strategy-nav',
    label: '策略页导航（活跃策略卡片可点 / 入金出金暂停停止可达 / 终态能取回余额）',
  },
  { script: 'test:mobile-p0', label: '手机端 P0（引导变体 / 下单面板 / 持仓卡片 / 震动）' },
  { script: 'test:mobile-p1', label: '手机端 P1 补丁（引导抽屉 + ☰ 菜单入口）' },
  { script: 'test:mobile-p1-2', label: '手机端 P1-2（频道页特化 + 贷款 Sheet）' },
]

const full = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8')).scripts

// ---------------------------------------------------------------------------
// 启动前校验：清单里每个 script 都必须真的存在
// ---------------------------------------------------------------------------
const missing = STEPS.filter((s) => !full[s.script]).map((s) => s.script)
if (missing.length > 0) {
  console.error('❌ package.json 里缺少这些脚本：' + missing.join(', '))
  console.error('   （不会静默跳过 —— “少跑一个却报全绿”是最危险的假绿）')
  process.exit(2)
}

const steps = STEPS.filter((s) => {
  if (ONLY) return ONLY.includes(s.script)
  if (FAST && s.build) return false
  return true
})

/**
 * ★★ 空清单必须报错退出，**不能报成功**（这是我第一版真实踩到的缺陷）
 *
 *   第一版的校验只查「STEPS 里的脚本在 package.json 里存不存在」——
 *   而没查「--only 过滤后还剩没剩东西」。
 *   于是 `--only test:not-exist`（名字打错）会跑 **0 项**、
 *   打出一张很干净的表、**退出码 0** —— 一封完美的假证。
 *   而“以为跑了但其实什么都没跑”正是本项目反复强调的最危险失败方式。
 *
 *   现在：没跑任何东西 → exit 2（与“测试失败”的 exit 1 区分开）。
 */
if (steps.length === 0) {
  console.error('❌ 过滤后**一个用例都没有**，什么也没跑。')
  if (ONLY) {
    const bad = ONLY.filter((name) => !full[name])
    if (bad.length > 0) {
      console.error(`   --only 里的这些名字不是 package.json 里的脚本：${bad.join(', ')}`)
    }
    console.error(`   可选：${STEPS.map((s) => s.script).join(', ')}`)
  }
  console.error('   （不会假装成功 —— “以为跑了但其实没跑”是最危险的假绿）')
  process.exit(2)
}

// ---------------------------------------------------------------------------
// 跑
// ---------------------------------------------------------------------------
/**
 * 执行一个 npm script。
 *
 * ★ 单条超时 15 分钟：正常最长的是构建（约 1 分钟）与 test:mobile-p1-2（约 20 秒）。
 *   给足余量，同时避免某条卡死时整个彩排自检无限挂住
 *   （本项目真实踩过“测试卡在 await 上不动”的坑）。
 */
function runScript(name, timeoutMs = 15 * 60 * 1000) {
  const started = Date.now()
  const result = spawnSync(
    process.platform === 'win32' ? 'npm.cmd' : 'npm',
    ['run', name],
    {
      cwd: root,
      shell: process.platform === 'win32',
      encoding: 'utf8',
      timeout: timeoutMs,
      maxBuffer: 64 * 1024 * 1024,
      // ★ 强制 UTF-8 输出：测试输出含 ✅/❌/★ 等非 ASCII，
      //   而 Windows 默认代码页是 GBK —— 不设会导致乱码，
      //   进而让“按 ❌ 统计失败数”得到 0（本项目真实踩过：乱码把失败变成了好消息）。
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', FORCE_COLOR: '0' },
    },
  )
  const out = `${result.stdout ?? ''}${result.stderr ?? ''}`
  return { ok: result.status === 0, code: result.status, out, ms: Date.now() - started }
}

/** 从输出里抽出「结论：12/12 项通过」或「pass 6」这类计数，用于汇总表 */
function extractCount(out) {
  const m1 = out.match(/结论：\s*(\d+)\/(\d+)\s*项通过/)
  if (m1) return `${m1[1]}/${m1[2]}`
  const m2 = out.match(/全部通过（共\s*(\d+)\s*项检查）/)
  if (m2) return `${m2[1]}/${m2[1]}`
  if (/ℹ pass (\d+)/.test(out)) {
    const n = out.match(/ℹ pass (\d+)/)[1]
    return `${n}/${n}`
  }
  if (/✅/.test(out)) return '✅'
  return ''
}

console.log('='.repeat(92))
console.log(`前端一键自检 · 共 ${steps.length} 项${FAST ? '（--fast：已跳过构建）' : ''}`)
console.log('='.repeat(92))
console.log()

const results = []
for (const step of steps) {
  process.stdout.write(`▶ ${step.script.padEnd(20)} ${step.label}\n`)
  const r = runScript(step.script)
  const count = extractCount(r.out)
  results.push({ ...step, ...r, count })
  const mark = r.ok ? '✅ 通过' : '❌ 失败'
  console.log(`   ${mark}${count ? ' · ' + count : ''}  (${(r.ms / 1000).toFixed(1)}s)`)
}

// ---------------------------------------------------------------------------
// 汇总
// ---------------------------------------------------------------------------
console.log()
console.log('='.repeat(92))
console.log('汇总')
console.log('='.repeat(92))
const width = Math.max(...results.map((r) => r.script.length)) + 2
for (const r of results) {
  console.log(
    `${r.ok ? '✅' : '❌'} ${r.script.padEnd(width)} ${r.count.padEnd(9)} ${(r.ms / 1000).toFixed(1)}s`,
  )
}

const failed = results.filter((r) => !r.ok)
console.log()
const totalMs = results.reduce((sum, r) => sum + r.ms, 0)
if (failed.length === 0) {
  console.log(`✅ 全部 ${results.length} 项通过（总耗时 ${(totalMs / 1000).toFixed(1)}s）`)
  console.log('   可以开始彩排。')
} else {
  console.log(`❌ ${failed.length}/${results.length} 项失败（总耗时 ${(totalMs / 1000).toFixed(1)}s）`)
  // ★ 贴出失败用例的原始输出（截尾 4000 字符）——
  //   只报一个数字会让人去猜“为什么红”。
  for (const r of failed) {
    console.log()
    console.log('─'.repeat(92))
    console.log(`❌ ${r.script} 退出码 ${r.code}`)
    console.log('─'.repeat(92))
    const lines = r.out.split('\n')
    const tail = lines.slice(-80).join('\n')
    console.log(tail.length > 4000 ? '…（前文省略）\n' + tail.slice(-4000) : tail)
  }
}

// dist 是否产出（产物级校验的依赖）—— 顺手确认，避免“构建跳过但没人注意”
if (!existsSync(join(root, 'dist'))) {
  console.log()
  console.log('⚠️ 未发现 dist/：产物级校验相关的证据脚本会缺少输入（先用完整模式跑一次，不带 --fast）')
}

process.exit(failed.length ? 1 : 0)

/**
 * 文件路径: frontend/src/utils/numberInput.ts
 * 用途: **数字输入框的取值解析**（唯一入口）—— 一次性解决「数字输入框静默失效」这一类缺陷。
 *
 * ★★★ 为什么必须有一个统一入口（这是一个真实踩过、且影响 5 个组件的缺陷）
 *
 *   Vue 对 `<input type="number">` 上的 `v-model` 会**自动把值转成 number**：
 *
 *     // @vue/runtime-dom 的 vModelText（源码）
 *     const castToNumber = number || (vnode.props && vnode.props.type === 'number')
 *     addEventListener(el, 'input', (e) => {
 *       let domValue = el.value
 *       if (castToNumber) domValue = looseToNumber(domValue)   // ← 这里变成 number
 *       el[assignKey](domValue)
 *     })
 *
 *   也就是说，**只要用户手打一个字**，绑定的 ref 就从字符串变成数字：
 *     ref('')            → 手打 "100000" → 100000   （number）
 *     快捷按钮赋值 String(x)  → 仍然是 "100000"      （string）
 *
 *   而代码里写的是 `raw.trim()` —— 对 number 调用 `.trim()` 直接抛 TypeError。
 *
 *   ★ 为什么这个缺陷**极难发现**：
 *     · 异常抛在 computed / watcher 里，Vue 只打一条 `[Vue warn]`，
 *       界面上**没有任何反应**（按钮点了没动静、没有提示、没有请求）；
 *     · 所有**快捷按钮**（借满 / 最大 / 预填）走的是 String(...)，全都正常 ——
 *       于是「点按钮能行、手打不行」这种极不直观的现象会长期存在；
 *     · TypeScript 也拦不住：ref 声明成 `ref('')` 时，`.trim()` 在类型上完全合法，
 *       只有**运行期**才炸（类型与运行期不一致，见 docs/09 S5/S14 的同类问题）。
 *
 *   ★ 解法有两条，本项目两条都做：
 *     1) 取值统一走 `parseNumberInput()`（本文件）—— 它同时接受 string 与 number；
 *     2) 构建期守卫 `npm run check:number-input`（见 scripts/check-number-input.mjs）——
 *        扫描「绑到 type="number" 的变量是否被当成字符串用」，写错就**构建失败**。
 *
 * ★ 语义约定（全项目一致）
 *   · 空 / 只有空白        → null（**不是 0**：0 会被下游当成"合法金额"）
 *   · 非数字 / NaN / Infinity → null
 *   · 允许负号             → 返回负数（调用方自己按业务判断正负，如"改资金"可为负）
 *   · 千分位逗号会被剔除   → "100,000" → 100000（而不是被 parseFloat 截成 100！）
 *   · 全角数字/负号/逗号会被归一 → "１０００" → 1000（中文输入法下很常见）
 */

/** 全角 → 半角 的映射（只覆盖数字、符号、常见空白；不碰字母） */
const FULLWIDTH_MAP: Record<string, string> = {
  '０': '0',
  '１': '1',
  '２': '2',
  '３': '3',
  '４': '4',
  '５': '5',
  '６': '6',
  '７': '7',
  '８': '8',
  '９': '9',
  '．': '.',
  '－': '-',
  '−': '-', // U+2212 减号（从别处复制价格时常见）
  '，': ',',
  '　': ' ', // 全角空格
}

/** 把全角字符归一成半角 */
function normalizeWidths(input: string): string {
  let out = ''
  for (const char of input) out += FULLWIDTH_MAP[char] ?? char
  return out
}

/**
 * 解析数字输入框的值。
 *
 * :param raw: 任意来源（string / number / null / undefined）
 * :return: 合法数字；无法解析时返回 null
 */
export function parseNumberInput(raw: unknown): number | null {
  // ---- number：直接判断是否可用 ----
  if (typeof raw === 'number') {
    return Number.isFinite(raw) ? raw : null
  }

  if (raw === null || raw === undefined) return null

  // ---- 其它类型：交给 String()（例如某些控件会传 {value} 对象，宁可返回 null 也不抛） ----
  if (typeof raw !== 'string') return null

  const normalized = normalizeWidths(raw).trim()
  if (!normalized) return null

  // ★ 先剔除千分位逗号与空格，**再** parseFloat。
  //   否则 "100,000" 会被 parseFloat 截成 100 —— 玩家借 10 万实际只借到 100，
  //   而界面上毫无异常（这是比"报错"更糟的一类缺陷）。
  const cleaned = normalized.replace(/[,\s]/g, '')

  // 用 Number 而不是 parseFloat：后者会把 "100abc" 当成 100（静默截断）
  const value = Number(cleaned)
  if (!Number.isFinite(value)) return null
  return value
}

/**
 * 输入是否为空（用于「空值不报错、只在提交时提示」这种交互）。
 * 空 = null / undefined / 空白串。
 */
export function isBlankInput(raw: unknown): boolean {
  if (raw === null || raw === undefined) return true
  if (typeof raw === 'number') return false
  if (typeof raw !== 'string') return true
  return normalizeWidths(raw).trim() === ''
}

/**
 * 解析并校验为**正数**（金额、数量、价格这类"必须为正"的输入）。
 *
 * :return: > 0 时才返回数字；0 / 负数 / 非法一律返回 null
 */
export function parsePositiveNumber(raw: unknown): number | null {
  const value = parseNumberInput(raw)
  if (value === null || value <= 0) return null
  return value
}

/** 数字输入框 ref 的推荐类型（供组件声明 ref 时标注，见文件头说明） */
export type NumberInputValue = string | number

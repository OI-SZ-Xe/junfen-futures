/**
 * 文件路径: frontend/src/utils/a11yAudit.ts
 * 用途: **运行时对比度审计** —— 在真实页面上把所有看不清的文字找出来（彩排 P2 #4）。
 *
 * ★★ 为什么需要它（构建期守卫管不到的部分）
 *   `check:contrast` 只能校验**令牌之间**的对比度（确定、可进 CI）。
 *   但真实页面上的失效往往来自令牌之外的组合：
 *     · `text-text-secondary/70`（透明度修饰）
 *     · `disabled:opacity-40`（控件禁用态整体变淡）
 *     · 元素叠在**图片/渐变/半透明面板**上
 *   彩排那份报告是“127 个文本节点采样、最低 1.36:1” —— 这种结论只能靠**遍历真实 DOM** 得到。
 *
 * ★ 用法（与 `__KLINE_DEBUG__` 同一套习惯：不刷新、粘一行就能跑）
 *     __A11Y_AUDIT__.report()
 *   输出按对比度升序列出问题节点（含选择器、文字、前景/背景、比值），
 *   并**单独列出被跳过的项**（禁用控件、透明文字）。
 *
 * ★★ 先读这一条，否则会误判结果
 *   · **禁用状态的控件不受 WCAG 对比度要求约束**（1.4.3 明确排除 inactive components）。
 *     本工具会把它们归入 `exempt` 而不是 `violations` ——
 *     但如果一个“看着像禁用”的元素其实是**正文提示**（本项目有这种用法），
 *     那就该算违规，请据报告里的选择器去判断。
 *   · 透明度会**累乘**（祖先 opacity × 自身颜色 alpha）。本工具做的是近似：
 *     只累计祖先的 `opacity` 与颜色的 alpha，不处理 `mix-blend-mode` / 滤镜。
 *   · 背景只向上找到**第一个不透明背景**；遇到渐变/图片会先记下来（`bgNote`）。
 *
 * ★ 为什么不用第三方库
 *   本项目零依赖原则（除既有那几个库）；而且这段逻辑只有百来行，
 *   引一个 a11y 测试框架会为了一个函数拉进整棵依赖树。
 */

/** 一个被审计的文本节点 */
export interface A11yFinding {
  /** 最简短可定位的选择器（tag + 关键类） */
  selector: string
  /** 文本片段（截断） */
  text: string
  /** 计算出的前景/背景（已含透明度混合的近似值） */
  color: string
  background: string
  /** 对比度 */
  ratio: number
  /** 字号与粗细（判断是否适用“大字号 3:1”标准） */
  fontSize: number
  bold: boolean
}

export interface A11yAuditResult {
  /** 真正需要修的（正文文字低于 4.5，或大字号低于 3） */
  violations: A11yFinding[]
  /** 豁免项（禁用控件 / 透明文字 / 无可见文字） */
  exempt: Array<A11yFinding & { reason: string }>
  /** 采样总数（用于说明“我到底看了多少”） */
  sampled: number
  /** 背景是渐变/图片而无法精确计算的节点数 */
  unknownBackground: number
}

// ===========================================================================
// 颜色解析与对比度
// ===========================================================================
/** `rgb(r, g, b)` / `rgba(r, g, b, a)` → [r,g,b,a] */
function parseRgb(input: string): [number, number, number, number] | null {
  const m = input.match(/rgba?\(([^)]+)\)/)
  if (!m) return null
  const parts = m[1].split(',').map((s) => Number(s.trim()))
  if (parts.length < 3 || parts.some((n) => Number.isNaN(n))) return null
  return [parts[0], parts[1], parts[2], parts.length >= 4 ? parts[3] : 1]
}

/** sRGB 分量 → 线性值 */
function toLinear(channel: number): number {
  const c = channel / 255
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function luminance([r, g, b]: [number, number, number, number]): number {
  const [lr, lg, lb] = [r, g, b].map(toLinear)
  return 0.2126 * lr + 0.7152 * lg + 0.0722 * lb
}

function contrastRatio(a: [number, number, number, number], b: [number, number, number, number]): number {
  const la = luminance(a)
  const lb = luminance(b)
  const [hi, lo] = la > lb ? [la, lb] : [lb, la]
  return (hi + 0.05) / (lo + 0.05)
}

/** 把带 alpha 的前景叠到背景上（近似的 alpha compositing） */
function composite(
  fg: [number, number, number, number],
  bg: [number, number, number, number],
): [number, number, number, number] {
  const a = fg[3]
  if (a >= 1) return fg
  return [
    fg[0] * a + bg[0] * (1 - a),
    fg[1] * a + bg[1] * (1 - a),
    fg[2] * a + bg[2] * (1 - a),
    1,
  ]
}

const toCss = (c: [number, number, number, number]): string =>
  `rgb(${c.slice(0, 3).map((v) => Math.round(v)).join(', ')})`

// ===========================================================================
// DOM 遍历
// ===========================================================================
/** 元素是否有可见文字（**只认直接文本子节点**，避免把整棵子树的文本重复统计） */
function ownText(el: Element): string {
  let out = ''
  for (const node of Array.from(el.childNodes)) {
    if (node.nodeType === 3) out += node.textContent ?? ''
  }
  return out.replace(/\s+/g, ' ').trim()
}

/** 最简短可定位的选择器 */
function describe(el: Element): string {
  const tag = el.tagName.toLowerCase()
  const cls = (el.getAttribute('class') ?? '')
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 3)
    .join('.')
  const testid = el.getAttribute('data-testid')
  return `${tag}${cls ? '.' + cls : ''}${testid ? `[data-testid=${testid}]` : ''}`
}

/** 是否处于禁用态（WCAG 豁免） */
function isDisabled(el: Element): boolean {
  let node: Element | null = el
  while (node) {
    if (node.hasAttribute?.('disabled') || node.getAttribute?.('aria-disabled') === 'true') return true
    node = node.parentElement
  }
  return false
}

/** 向上累计祖先 opacity */
function inheritedOpacity(el: Element, win: Window): number {
  let opacity = 1
  let node: Element | null = el
  while (node && node !== win.document.documentElement) {
    const value = Number(win.getComputedStyle(node).opacity)
    if (!Number.isNaN(value) && value < 1) opacity *= value
    node = node.parentElement
  }
  return opacity
}

/**
 * 向上找**第一个不透明背景**。
 * :return: [颜色, 是否遇到渐变/图片（不可靠）]
 */
function resolveBackground(
  el: Element,
  win: Window,
): { color: [number, number, number, number]; unreliable: boolean } {
  let unreliable = false
  let node: Element | null = el
  while (node) {
    const style = win.getComputedStyle(node)
    const image = style.backgroundImage
    if (image && image !== 'none') unreliable = true
    const parsed = parseRgb(style.backgroundColor || '')
    if (parsed && parsed[3] > 0) {
      // 半透明底：继续往上合成
      if (parsed[3] < 1 && node.parentElement) {
        const upper = resolveBackground(node.parentElement, win)
        return { color: composite(parsed, upper.color), unreliable: unreliable || upper.unreliable }
      }
      return { color: parsed, unreliable }
    }
    node = node.parentElement
  }
  // 都没找到 → 用白色兜底并标记不可靠（不能假装拿到了真值）
  return { color: [255, 255, 255, 1], unreliable: true }
}

// ===========================================================================
// 主函数
// ===========================================================================
/**
 * 审计当前页面上的文字对比度。
 *
 * :param root 从哪里开始（默认 document.body）
 */
export function auditContrast(root?: Element): A11yAuditResult {
  const result: A11yAuditResult = {
    violations: [],
    exempt: [],
    sampled: 0,
    unknownBackground: 0,
  }
  if (typeof window === 'undefined' || typeof document === 'undefined') return result

  const start = root ?? document.body
  const win = window
  const elements = Array.from(start.querySelectorAll<HTMLElement>('*')).concat(
    start instanceof HTMLElement ? [start] : [],
  )

  for (const el of elements) {
    const text = ownText(el)
    if (!text) continue

    const style = win.getComputedStyle(el)
    if (style.display === 'none' || style.visibility === 'hidden') continue

    // 隐藏辅助文本（如 sr-only）不参与视觉对比度
    if (el.getAttribute('aria-hidden') === 'true') continue

    result.sampled += 1

    const fgRaw = parseRgb(style.color || '')
    if (!fgRaw) continue

    // ---- 累计透明度（祖先 opacity × 自身颜色 alpha）----
    const opacity = inheritedOpacity(el, win)
    const fgWithAlpha: [number, number, number, number] = [fgRaw[0], fgRaw[1], fgRaw[2], fgRaw[3] * opacity]

    const bgInfo = resolveBackground(el, win)
    if (bgInfo.unreliable) result.unknownBackground += 1

    const fg = composite(fgWithAlpha, bgInfo.color)
    const ratio = contrastRatio(fg, bgInfo.color)

    const fontSize = Number.parseFloat(style.fontSize) || 16
    const weight = Number(style.fontWeight) || 400
    const bold = weight >= 700
    // WCAG 1.4.3：≥18.66px 粗体 或 ≥24px 视为“大字号”，门槛 3:1
    const isLargeText = fontSize >= 24 || (bold && fontSize >= 18.66)
    const threshold = isLargeText ? 3 : 4.5

    const finding: A11yFinding = {
      selector: describe(el),
      text: text.slice(0, 40),
      color: toCss(fg),
      background: toCss(bgInfo.color),
      ratio: Number(ratio.toFixed(2)),
      fontSize,
      bold,
    }

    // ---- 分类：豁免优先（否则会给禁用控件刷一堆噪音）----
    if (fgWithAlpha[3] === 0) {
      result.exempt.push({ ...finding, reason: '完全透明（opacity 链为 0）' })
    } else if (isDisabled(el)) {
      result.exempt.push({ ...finding, reason: '禁用控件（WCAG 1.4.3 豁免 inactive components）' })
    } else if (ratio < threshold) {
      result.violations.push(finding)
    }
  }

  result.violations.sort((a, b) => a.ratio - b.ratio)
  result.exempt.sort((a, b) => a.ratio - b.ratio)
  return result
}

/** 打印一份人话报告（`__A11Y_AUDIT__.report()`） */
export function reportContrast(): A11yAuditResult {
  const r = auditContrast()
  const lines: string[] = []
  lines.push('======== 对比度审计（WCAG AA）========')
  lines.push(`采样文本节点 : ${r.sampled}`)
  lines.push(`不达标       : ${r.violations.length}`)
  lines.push(`豁免         : ${r.exempt.length}（禁用控件 / 透明文字）`)
  if (r.unknownBackground > 0) {
    lines.push(`⚠️ 背景不可靠: ${r.unknownBackground} 个节点落在渐变/图片上（比值仅供参考）`)
  }

  if (r.violations.length > 0) {
    lines.push('')
    lines.push('---- 需要修（按对比度升序，前 20 条）----')
    for (const v of r.violations.slice(0, 20)) {
      lines.push(
        `  ${String(v.ratio).padStart(5)}:1  ${v.selector}\n` +
          `           文字「${v.text}」 ${v.color} on ${v.background}  ${v.fontSize}px${v.bold ? ' bold' : ''}`,
      )
    }
    if (r.violations.length > 20) lines.push(`  …还有 ${r.violations.length - 20} 条`)
  } else {
    lines.push('')
    lines.push('✅ 没有发现不达标的正文文字。')
  }

  if (r.exempt.length > 0) {
    lines.push('')
    lines.push('---- 已豁免（不是漏报，是 WCAG 明确不管）----')
    for (const e of r.exempt.slice(0, 10)) {
      lines.push(`  ${String(e.ratio).padStart(5)}:1  ${e.selector}  ← ${e.reason}`)
    }
    if (r.exempt.length > 10) lines.push(`  …还有 ${r.exempt.length - 10} 条`)
  }

  const text = lines.join('\n')
  // eslint-disable-next-line no-console
  console.info(text)
  return r
}

/**
 * 把审计工具挂到 `window.__A11Y_AUDIT__`（与 `__KLINE_DEBUG__` 同一套用法）。
 *
 * ★ 在 App.vue 挂载时调用一次：这样任何页面都能直接在 Console 里跑。
 */
export function attachA11yAudit(): void {
  if (typeof window === 'undefined') return
  const w = window as unknown as { __A11Y_AUDIT__?: unknown }
  if (!w.__A11Y_AUDIT__) {
    w.__A11Y_AUDIT__ = {
      report: reportContrast,
      audit: auditContrast,
      /** 两个主题都测一遍：切主题后重新调用即可 */
      hint: '用法：__A11Y_AUDIT__.report()；切换浅色/深色主题后各跑一次',
    }
  }
}

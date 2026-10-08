/**
 * 文件路径: frontend/src/utils/csv.ts
 * 用途: CSV 生成与下载（结算单导出、将来的其它导出共用）。
 *
 * ★ 为什么抽成公共工具（而不是各写一份）
 *   本项目已有两处需要导出 CSV（结算单列表、个人中心）。
 *   若各写一份，就会出现**两份必须同步维护的转义规则** ——
 *   改了一处忘了另一处，而这类问题是**静默的**：
 *   两处都能导出、都能打开，只是其中一份在「品种名里有逗号」时整行列错位。
 *   这与 docs/09 的 S5（两份真源）是同一类风险。
 *
 * ★★ 两个最容易出错的点（都踩过）
 *
 *   1) **BOM（\ufeff）是必须的**
 *      Excel（尤其中文版 Windows）打开没有 BOM 的 UTF-8 CSV 时会按 GBK 解码，
 *      中文全部变乱码。这是「导出 CSV 最常见的投诉来源」，且开发者在
 *      编辑器里预览时完全看不出来（编辑器会正确识别 UTF-8）。
 *
 *   2) **换行必须用 \r\n（CRLF）**
 *      RFC 4180 规定 CSV 用 CRLF。用 \n 时 Excel 也能打开，
 *      但某些旧版 Excel 与数据库导入工具会把整个文件当成一行。
 */

/** CSV 单元格转义（RFC 4180）。 */
export function csvCell(value: unknown): string {
  if (value === null || value === undefined) return ''
  const text = String(value)
  // 含逗号 / 双引号 / 换行的值必须用双引号包裹，内部双引号写成两个。
  // 不这么做：品种名里一个逗号就会让整行列错位，后面所有列全部对不上。
  if (/[",\n\r]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`
  }
  return text
}

/**
 * 由表头与行数据构造 CSV 文本（自动加 BOM 与 CRLF）。
 *
 * @param headers 表头（顺序即列顺序）
 * @param rows    行数据（每行长度应与表头一致；不一致也不会报错，只是列少了）
 */
export function buildCsv(
  headers: readonly string[],
  rows: ReadonlyArray<ReadonlyArray<unknown>>,
): string {
  const lines: string[] = []
  lines.push(headers.map(csvCell).join(','))
  for (const row of rows) {
    lines.push(row.map(csvCell).join(','))
  }
  // ★ \ufeff 见文件头说明 1；\r\n 见说明 2
  return `\ufeff${lines.join('\r\n')}`
}

/**
 * 触发浏览器下载。
 *
 * @param filename 建议带 .csv 后缀
 * @param content  buildCsv 的产物（或任意文本）
 */
export function downloadTextFile(filename: string, content: string): void {
  const blob = new Blob([content], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)

  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)

  // ★ 必须释放：不释放会一直占着内存直到页面关闭
  //   （每次导出泄漏一个 Blob，反复导出会明显吃内存）
  URL.revokeObjectURL(url)
}

/**
 * 文件名时间戳（如 `20261008_2035`）。
 *
 * ★ 用**本地时间**而不是 UTC：文件名是给人看的，
 *   玩家在晚上 8 点导出却看到 `12_35` 会以为导错了时间。
 */
export function fileStamp(now: Date = new Date()): string {
  const pad = (n: number): string => String(n).padStart(2, '0')
  return (
    `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}` +
    `_${pad(now.getHours())}${pad(now.getMinutes())}`
  )
}

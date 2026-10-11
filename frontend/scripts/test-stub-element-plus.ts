/**
 * 文件路径: frontend/scripts/test-stub-element-plus.ts
 * 用途: 测试替身 —— 把 Element Plus 的 `ElMessage` / `ElMessageBox` 换成**可断言**的记录器。
 *
 * ★★ 为什么要替换而不是真的渲染
 *   本测试要回答的问题是「点了借款之后，**用户能不能看到提示**」。
 *   真实 ElMessage 会往 document.body 里插一个节点、再启动一串动画定时器 ——
 *   在我们的极简 DOM 下既跑不全，也断言不了「动画结束后的可见态」。
 *   换成记录器后，断言变成直接读调用记录：
 *     · `messages` 里有没有一条 error/warning（= 用户能看到提示）
 *     · `confirmCalls` 里有没有出现（= 弹了二次确认框）
 *   这比“断言 DOM 里有个 div”更贴近“用户是否被通知到”这个真实意图。
 *
 * ⚠️ 这是测试替身，不是产品代码；product 代码仍然用真实的 element-plus。
 */

export interface RecordedMessage {
  kind: 'success' | 'warning' | 'error' | 'info'
  text: string
}

/** 全部已弹出的消息（按调用顺序） */
export const messages: RecordedMessage[] = []
/** 二次确认框的调用记录 */
export const confirmCalls: Array<{ message: string; title: string }> = []
/** 下一次 confirm 的结果：'confirm' 表示用户点了确认，'cancel' 表示取消 */
export let nextConfirmResult: 'confirm' | 'cancel' = 'confirm'

export function setNextConfirmResult(value: 'confirm' | 'cancel'): void {
  nextConfirmResult = value
}

export function resetElementStub(): void {
  messages.length = 0
  confirmCalls.length = 0
  nextConfirmResult = 'confirm'
}

function record(kind: RecordedMessage['kind']) {
  return (text: unknown): { close: () => void } => {
    messages.push({ kind, text: String(text ?? '') })
    return { close: () => {} }
  }
}

export const ElMessage = {
  success: record('success'),
  warning: record('warning'),
  error: record('error'),
  info: record('info'),
  closeAll: () => {},
}

export const ElMessageBox = {
  confirm: (message: unknown, title?: unknown): Promise<'confirm'> => {
    confirmCalls.push({ message: String(message ?? ''), title: String(title ?? '') })
    if (nextConfirmResult === 'cancel') {
      // 真实 ElMessageBox 取消时 reject('cancel')
      return Promise.reject('cancel')
    }
    return Promise.resolve('confirm')
  },
  alert: (message: unknown): Promise<'confirm'> => {
    messages.push({ kind: 'info', text: String(message ?? '') })
    return Promise.resolve('confirm')
  },
}

export default { ElMessage, ElMessageBox }

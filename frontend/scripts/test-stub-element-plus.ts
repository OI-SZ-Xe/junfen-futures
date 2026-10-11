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

/**
 * 全局组件桩（`el-slider` / `el-input-number`）。
 *
 * ★★ 为什么要这两个
 *   项目里 `<el-slider>` / `<el-input-number>` 是**全局注册**的（由
 *   unplugin-vue-components 在真实构建里自动解析，见 components.d.ts）。
 *   测试环境没有那个插件，Vue 就会报 `Failed to resolve component: el-slider`
 *   并把它当成普通未知标签渲染 —— 于是任何用到 LeverageSlider 的组件
 *   （含手机端下单面板）都跑不起来。
 *
 *   这里给出**最小可用桩**：渲染成一个原生 input，并把 v-model 接上，
 *   使「拖动杠杆 → 表单值变化 → 下单请求里的 leverage」这条链仍然可测。
 *
 * ⚠️ 只实现测试用得上的行为（change/input），不做样式、不做键盘、不做范围。
 *    测试替身的目标是“让真实产品逻辑跑起来”，不是复刻组件库。
 */
export const ElSlider = {
  name: 'ElSlider',
  props: ['modelValue', 'min', 'max', 'step', 'disabled'],
  emits: ['update:modelValue', 'input', 'change'],
  template: `
    <input
      type="range"
      class="el-slider-stub"
      :min="min ?? 0"
      :max="max ?? 100"
      :step="step ?? 1"
      :disabled="disabled"
      :value="modelValue"
      @input="$emit('update:modelValue', Number($event.target.value)); $emit('input', Number($event.target.value))"
      @change="$emit('change', Number($event.target.value))"
    />
  `,
}

export const ElInputNumber = {
  name: 'ElInputNumber',
  props: ['modelValue', 'min', 'max', 'step', 'disabled'],
  emits: ['update:modelValue', 'input', 'change'],
  template: `
    <input
      type="text"
      class="el-input-number-stub"
      :disabled="disabled"
      :value="modelValue"
      @input="$emit('update:modelValue', Number($event.target.value)); $emit('input', Number($event.target.value))"
    />
  `,
}

/** 供测试在挂载时注册到 app 上（与真实构建的全局注册对齐） */
export function registerElementPlusStubs(app: {
  component: (name: string, comp: unknown) => void
}): void {
  app.component('el-slider', ElSlider)
  app.component('el-input-number', ElInputNumber)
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

export default { ElMessage, ElMessageBox, ElSlider, ElInputNumber, registerElementPlusStubs }

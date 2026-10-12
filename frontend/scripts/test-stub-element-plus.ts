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

/*
 * ===========================================================================
 * 表单类组件桩（el-form / el-form-item / el-input / el-button / el-alert）
 * ===========================================================================
 *
 * ★★ 为什么以前没有、现在必须有
 *   这 5 个标签在全仓**只被两个页面使用**：`views/Auth/Login.vue` 与
 *   `views/Auth/Register.vue`。而在「申请成为导演入口」这个测试之前，
 *   **没有任何测试挂载过这两个页面** —— 所以它们从未被需要（实测：
 *   全部 9 个 runner 的 stderr 都是 0 行、0 条 Failed-to-resolve）。
 *   新增测试要真的挂载登录/注册页，于是它们必须被解析，否则 Vue 会对
 *   每个标签各报一条 `Failed to resolve component` —— 实测引入 **15 条**警告。
 *
 *   ⚠️ 这违反本项目的一条明确纪律：**噪音会掩盖真正的失败**
 *      （见 run-test-channel-reentry.mjs 里 allowMyAccount() 的长注释）。
 *      所以不能放着不管，也不能靠抑制警告来解决（那会把真警告一起吞掉）。
 *
 * ★ 风险核对（已做，结论：无风险）
 *   全仓 grep 确认这 5 个标签只出现在上述两个页面，而既有 9 个 runner 的
 *   stderr 全为 0 行 —— 说明**没有任何既有测试渲染过它们**。
 *   所以本处只做「新增」而不会改变任何既有测试的行为。
 *
 * ★ 能力边界（明确写出来，避免后来者误以为它能做更多）
 *   · el-form：**不实现** `validate()` / `rules` / `prop` 注册。
 *     真实 el-form-item 通过 provide/inject 把字段注册到 form 上；
 *     本桩不注册，因此 `formRef.validate()` 在本桩下**不可用**。
 *     需要测校验逻辑的用例，应该直接测那个校验函数，而不是靠挂表单。
 *   · el-form-item：渲染 label 与默认插槽，但不做布局、不接错误态。
 *   · el-input：渲染原生 <input> 并接上 v-model（使「输入→表单值变化」
 *     这条链在将来仍然可测），但不实现 clearable / show-password 的 UI。
 *   · el-alert：渲染 title 插槽与默认插槽。
 */
export const ElForm = {
  name: 'ElForm',
  props: ['model', 'rules', 'labelPosition', 'disabled'],
  template: '<form class="el-form-stub"><slot /></form>',
}

export const ElFormItem = {
  name: 'ElFormItem',
  props: ['prop', 'label'],
  template: `
    <div class="el-form-item-stub">
      <label class="el-form-item-label-stub"><slot name="label">{{ label }}</slot></label>
      <slot />
    </div>
  `,
}

export const ElInput = {
  name: 'ElInput',
  props: ['modelValue', 'type', 'placeholder', 'disabled', 'autocomplete', 'clearable', 'showPassword', 'size'],
  emits: ['update:modelValue', 'input', 'change'],
  template: `
    <input
      class="el-input-stub"
      :type="type === 'password' ? 'password' : 'text'"
      :placeholder="placeholder"
      :disabled="disabled"
      :value="modelValue"
      @input="$emit('update:modelValue', $event.target.value); $emit('input', $event.target.value)"
      @change="$emit('change', $event.target.value)"
    />
  `,
}

export const ElButton = {
  name: 'ElButton',
  props: ['type', 'size', 'loading', 'disabled'],
  emits: ['click'],
  template: '<button type="button" class="el-button-stub"><slot /></button>',
}

export const ElAlert = {
  name: 'ElAlert',
  props: ['type', 'closable', 'showIcon', 'title'],
  template: `
    <div class="el-alert-stub">
      <div class="el-alert-title-stub"><slot name="title">{{ title }}</slot></div>
      <div class="el-alert-body-stub"><slot /></div>
    </div>
  `,
}

/** 供测试在挂载时注册到 app 上（与真实构建的全局注册对齐） */
export function registerElementPlusStubs(app: {
  component: (name: string, comp: unknown) => void
}): void {
  app.component('el-slider', ElSlider)
  app.component('el-input-number', ElInputNumber)
  // ★ 表单类（登录 / 注册页用；见上方长注释）
  app.component('el-form', ElForm)
  app.component('el-form-item', ElFormItem)
  app.component('el-input', ElInput)
  app.component('el-button', ElButton)
  app.component('el-alert', ElAlert)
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

export default { ElMessage, ElMessageBox, ElSlider, ElInputNumber, ElForm, ElFormItem, ElInput, ElButton, ElAlert, registerElementPlusStubs }

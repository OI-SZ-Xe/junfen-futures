/**
 * 文件路径: frontend/src/components/Signal/index.ts
 * 用途: 信号通知组件的统一出口（barrel）。
 *
 * 两个组件必须**成对挂载**（都在 App.vue 里）：
 *   · SignalModal —— 全屏弹窗（期末/适应性/黑天鹅/插针/公告）
 *   · SignalToast —— 右上角 Toast（小测/月考/分红）
 * 它们共享 `stores/signal.ts` 的同一个队列（唯一消费者）。
 */

export { default as SignalModal } from './SignalModal.vue'
export { default as SignalToast } from './SignalToast.vue'

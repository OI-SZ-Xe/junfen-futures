/**
 * 文件路径: frontend/src/components/Ending/index.ts
 * 用途: 「本轮结局」组件的统一出口（barrel）。
 *
 * 为什么需要 barrel：本项目约定每个组件目录都有 index.ts，
 * 调用方从 '@/components/Ending' 导入，不写具体的 .vue 路径 ——
 * 以后把 EndingModal 拆成多个子组件时，调用方不用改。
 */

export { default as EndingModal } from './EndingModal.vue'

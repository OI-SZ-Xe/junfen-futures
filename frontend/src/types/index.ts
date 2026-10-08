/**
 * 文件路径: frontend/src/types/index.ts
 * 用途: 类型的统一出口（barrel）。
 *
 * 为什么要 barrel：页面与组件里常常同时用到 model / api / ws 三类类型，
 * 从 '@/types' 一次导入比写三行相对路径更好维护，也方便以后整体调整目录。
 *
 * ⚠️ 注意：本文件**只做类型再导出**（export * from 对纯类型文件是安全的）。
 *    如果以后往这里加了**运行时代码**（常量、函数），要留意循环依赖：
 *    utils/constants.ts 与 types/model.ts 就存在「常量 ↔ 类型」的双向使用，
 *    因此那两处刻意用 `import type` 单向引用，避免形成环。
 */

export * from './model'
export * from './api'
export * from './ws'

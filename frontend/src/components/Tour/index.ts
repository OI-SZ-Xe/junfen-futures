/**
 * 文件路径: frontend/src/components/Tour/index.ts
 * 用途: 新手引导组件的统一出口（barrel）。
 */

export { default as AppTour } from './AppTour.vue'
export { TOUR_STEPS, type TourStep } from './steps'
// 「目标缺失」判定 —— AppTour 与帮助页的重播入口共用，导出便于单测与复用
export {
  TOUR_ABORT_REASON,
  decideMissingTarget,
  domTargetProbe,
  hasAnyVisibleTourTarget,
  queryVisibleBox,
  waitForAnyTourTarget,
  type MissingTargetAction,
  type MissingTargetVerdict,
  type TargetProbe,
} from './guard'

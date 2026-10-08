/**
 * 文件路径: frontend/src/components/AssetChart/index.ts
 * 用途: 资金曲线组件的统一出口。
 */

export { default as AssetCurve } from './AssetCurve.vue'
export { default } from './AssetCurve.vue'

// 曲线推导的纯函数（调用方可能需要自绘或做二次加工）
export {
  ASSET_RANGE_MS,
  buildAssetCurve,
  netPnlOf,
  parseServerTime,
  profitRate,
  type AssetCurvePoint,
  type AssetCurveResult,
  type AssetRange,
} from '@/utils/assetCurve'

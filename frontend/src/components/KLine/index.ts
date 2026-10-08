/**
 * 文件路径: frontend/src/components/KLine/index.ts
 * 用途: K 线组件的统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   除默认导出组件外，还把常用类型再导出一次：
 *   调用方写 `import type { KLinePeriodKey } from '@/components/KLine'`
 *   比记「这个类型到底在 utils/constants 还是 types/api」更省事。
 */

export { default as KLineChart } from './KLineChart.vue'
export { default } from './KLineChart.vue'

// 周期档位（按钮组、外部想自己渲染切换器时用）
export { DEFAULT_KLINE_PERIOD, PERIODS, periodSpec } from '@/utils/constants'
export type { KLinePeriodKey, KLinePeriodSpec } from '@/utils/constants'

// K 线数据形状（time 是**秒**，见 types/api 的说明）
export type { KlineBar } from '@/types/api'

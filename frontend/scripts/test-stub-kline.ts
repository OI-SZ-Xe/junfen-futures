/**
 * 文件路径: frontend/scripts/test-stub-kline.ts
 * 用途: 测试替身 —— `@/components/KLine/KLineChart.vue` 的**占位组件**（P1 移动端测试专用）。
 *
 * ★★ 为什么替它（而不是替 App/Home）
 *   本轮要验的是「**手机端引导的每个 target 在手机 DOM 里真实存在**」。
 *   这些锚点全部写在 **Home.vue 自己**的模板里（`data-tour="mobile-kline"` 等），
 *   属于被测对象；而 KLineChart 内部是 lightweight-charts 的画布 ——
 *   它需要真实 canvas/测量能力，在测试桩里跑不起来，且**与本次断言无关**。
 *
 *   因此只替这**一个叶子组件**：Home.vue 的真实模板、真实抽屉、真实
 *   MobileOrderPanel / MobilePositionList / MarketList / MobileBottomNav **全部保留**。
 *   这比“替掉整个 Home”强得多 —— 后者会把要验的东西一起替掉。
 *
 * ⚠️ 用**渲染函数**而不是 `template:` 字符串：项目的 Vue 是 runtime-only 构建
 *    （`vue.runtime.esm-bundler`），字符串模板需要运行时编译器，会渲染出空内容。
 */

import { h } from 'vue'

/** 占位：一个带标记的 div，高度撑满（让父容器的 flex 布局行为与真实一致） */
export default {
  name: 'KLineChartStub',
  props: {
    symbol: { type: String, default: '' },
  },
  setup(props: { symbol: string }) {
    return () => h('div', { class: 'kline-stub h-full w-full', 'data-stub-symbol': props.symbol })
  },
}

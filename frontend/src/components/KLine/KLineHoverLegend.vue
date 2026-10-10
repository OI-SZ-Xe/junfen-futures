<!--
  文件路径: frontend/src/components/KLine/KLineHoverLegend.vue
  用途: K 线悬浮图例（十字光标处那根 K 线的 OHLC + 涨跌幅）。

  ★★ 为什么从 KLineChart.vue 里拆出来
    「tooltip 不显示」这种问题的三层原因里，有一层是**纯渲染**：
    state 更新了、但 DOM 没出现。要断言这一层，就必须能把它**单独渲染**。
    拆成「只吃 props」的展示组件后，`scripts/test-kline-hover.ts` 可以：
      · 用 @vue/server-renderer 渲染它 → 断言输出的 HTML 里**真的有** 开/高/低/收 与数字；
      · 传 null → 断言**什么都不输出**。
    这比“我认为应该能显示”强得多。

  ★★ 两条必须保留的细节（改坏了会静默出问题）
    1) `pointer-events-none`
       图例固定在左上角（不跟随鼠标，避免遮挡光标）。若允许它接收指针事件，
       鼠标滑到它上面时图表就收不到 mousemove → **十字光标会卡住**。
    2) `data-kline-legend`
       诊断锚点：现场排查时可以直接
       `document.querySelector('[data-kline-legend]')` 判断“DOM 里到底有没有它”。
       （`klineDebug.report()` 就是用它来区分「状态没更新」与「渲染没出来」。）
-->
<script setup lang="ts">
import { computed } from 'vue'

import { directionTextClass, formatPrice, formatSignedPercent } from '@/utils/format'

/** 展示的 OHLC（null = 不显示，组件整体不渲染） */
const props = defineProps<{
  /** 该根 K 线；null 时不渲染任何内容 */
  bar: { open: number; high: number; low: number; close: number } | null
  /** 时间文本（已按周期精度格式化） */
  timeText: string
  /** 相对前一根收盘的涨跌幅（小数比率；null 显示「—」） */
  changePct: number | null
  /** 该根自己的方向：1 涨 / -1 跌 / 0 平 */
  direction: 1 | -1 | 0
}>()

/** 涨跌幅文案（无前一根时显示「—」，不编数字） */
const changeText = computed(() =>
  props.changePct === null ? '—' : formatSignedPercent(props.changePct),
)

/** 四个价格各自的格式化结果（模板里直接用，避免模板里堆表达式） */
const prices = computed(() => {
  const b = props.bar
  if (!b) return null
  return {
    open: formatPrice(b.open),
    high: formatPrice(b.high),
    low: formatPrice(b.low),
    close: formatPrice(b.close),
  }
})
</script>

<template>
  <!--
    底色用不透明令牌（bg-bg-secondary）而不是半透明：
    半透明时浅色主题下会与白底 K 线糊在一起，数字看不清；
    深色主题下又会把柱体透出来。不透明 + 细边框，两套主题下都清晰。
  -->
  <div
    v-if="bar && prices"
    data-kline-legend
    class="pointer-events-none absolute left-2 top-2 rounded-card border border-border bg-bg-secondary px-2.5 py-1.5 text-[11px] shadow-low"
  >
    <!-- 时间 + 涨跌幅（需求要求“时间”与“涨跌幅”都要有） -->
    <div class="mb-1 flex items-center gap-2">
      <span class="num-mono text-text-secondary">{{ timeText }}</span>
      <span class="num-mono" :class="directionTextClass(direction)">{{ changeText }}</span>
    </div>

    <!-- 开 / 高 / 低 / 收：均按该根自己的方向着色（红涨绿跌） -->
    <div class="flex flex-wrap gap-x-2.5 gap-y-0.5">
      <span class="text-text-disabled">
        开 <span class="num-mono" :class="directionTextClass(direction)">{{ prices.open }}</span>
      </span>
      <span class="text-text-disabled">
        高 <span class="num-mono" :class="directionTextClass(direction)">{{ prices.high }}</span>
      </span>
      <span class="text-text-disabled">
        低 <span class="num-mono" :class="directionTextClass(direction)">{{ prices.low }}</span>
      </span>
      <span class="text-text-disabled">
        收 <span class="num-mono" :class="directionTextClass(direction)">{{ prices.close }}</span>
      </span>
    </div>
  </div>
</template>

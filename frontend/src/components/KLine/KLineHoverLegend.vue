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
       ⚠️ 正因为它是 `pointer-events-none`，`document.elementFromPoint` 会**跳过**它 ——
          `KLineChart` 的遮挡探测（hitTopInside）依赖这一点，否则会把
          “图例浮在图上”误报成“有遮挡物”（已踩过）。
    2) `data-kline-legend`
       诊断锚点：现场排查时可以直接
       `document.querySelector('[data-kline-legend]')` 判断“DOM 里到底有没有它”。
       （`klineDebug.report()` 就是用它来区分「状态没更新」与「渲染没出来」。）

  ★★ 2026-10-13：可见性修复（docs/08 A225）
    玩家反馈「功能正常（DOM 在、有 OHLC、事件也在），但**肉眼看不清楚**」。
    实测三条根因（都不是坐标/层级问题）：

      | 项 | 旧值 | 实测 | 问题 |
      |:--|:--|:--|:--|
      | 盒子底色 | `bg-bg-secondary` | **1.09:1**（深）/ **1.06:1**（浅）vs 画布 | ❌ 盒子几乎不可见 |
      | 标签 开/高/低/收 | `text-text-disabled` | **2.09:1** / **2.85:1** | ❌ 远低于 AA 4.5 |
      | 字号 | `text-[11px]` | 11px | ❌ 1080p 下偏小 |

    ⚠️ 根因一的关键：图例浮在 **canvas** 上，而 canvas 底色是
       `CHART_COLORS.{dark,light}.background`（#0d1117 / #ffffff），
       **不是** `--bg-primary` 的同伴色。拿「页面面板色」当浮层底 =
       **对比的参照物搞错了**（`docs/09` S17）。

    修法：改用 `--color-legend-bg` / `--color-legend-border` 两个专为
    「浮在画布上」设计的令牌（值都在 global.css 里，附实测对比度表）：
      · 边框 vs 画布 **4.12:1 / 4.55:1** → 盒子边界清楚（WCAG 1.4.11 要 ≥3:1）
      · 底色下所有文字 **≥4.5:1**（含红/绿数字）
      · 字号 11px → **14px**（= 设计系统 `text-body`），数字仍用 `num-mono` 等宽
      · 加 `z-10`：显式声明图层，不再依赖「DOM 里写在 canvas 后面」这一隐式事实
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

/**
 * 四个价格按固定顺序排成一个数组，供 `v-for` 渲染成两列。
 *
 * ★ 为什么用 v-for 而不是写四遍 span：
 *   上一版是四个手写的 span + `flex-wrap`，在窄图上会**不可预测地折行**
 *   （例如 3 个在一行、1 个掉到第二行），数字对不齐、很难扫读。
 *   改成两列网格后，永远是「开 高 / 低 收」两行两列，位置固定、扫一眼就能读。
 */
const cells = computed(() => {
  const p = prices.value
  if (!p) return []
  return [
    { label: '开', value: p.open },
    { label: '高', value: p.high },
    { label: '低', value: p.low },
    { label: '收', value: p.close },
  ]
})
</script>

<template>
  <!--
    底色用**不透明**令牌（不是半透明 rgba）：
      半透明时浅色主题下会与白底 K 线糊在一起，数字看不清；
      深色主题下又会把柱体透出来。
    不透明 + 可见边框，两套主题下都清晰。
  -->
  <div
    v-if="bar && prices"
    data-kline-legend
    data-testid="kline-legend"
    class="pointer-events-none absolute left-2 top-2 z-10 rounded-card border border-legend-border bg-legend-bg px-3 py-2 text-body shadow-mid"
  >
    <!-- 时间 + 涨跌幅（需求要求“时间”与“涨跌幅”都要有） -->
    <div class="mb-1.5 flex items-center gap-x-3 whitespace-nowrap">
      <span class="num-mono text-text-secondary">{{ timeText }}</span>
      <span class="num-mono font-medium" :class="directionTextClass(direction)">
        {{ changeText }}
      </span>
    </div>

    <!-- 开 / 高 / 低 / 收：两列网格（见 cells 的说明），均按该根自己的方向着色（红涨绿跌） -->
    <div class="grid grid-cols-2 gap-x-3 gap-y-1 whitespace-nowrap">
      <span v-for="cell in cells" :key="cell.label" class="text-text-secondary">
        {{ cell.label }}
        <span class="num-mono" :class="directionTextClass(direction)">{{ cell.value }}</span>
      </span>
    </div>
  </div>
</template>

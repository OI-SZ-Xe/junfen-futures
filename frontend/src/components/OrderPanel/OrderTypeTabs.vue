<!--
  文件路径: frontend/src/components/OrderPanel/OrderTypeTabs.vue
  用途: 市价单 / 限价单 切换。

  设计说明
  ------------------------------------------------------------------
   · 为什么不用 el-radio-group 或 el-tabs
     这个切换只有两个选项，且每个选项需要附带一行说明文字
     （「立即按当前价成交」/「挂单等价格，有效期 3 分钟」）。
     el-tabs 的标签是单行的，塞不下说明；el-radio 需要额外包一层布局。
     两个原生 button + 条件渲染说明文字，代码更短、样式更好控、也更容易主题自适应。
   · v-model 用 `type` 而不是 `modelValue`：调用方写
     `<OrderTypeTabs v-model="orderType" :ttl-seconds="180" />` 更直观。
   · ttlSeconds 由父组件传入（来自后端 rules.limit_order_ttl_s），
     本组件不写死 180 —— 万一后端把有效期改成 5 分钟，
     这里会自动跟着变，不会出现「界面说 3 分钟、后端其实 5 分钟」。

  ⚠️ 一个后端约束必须在这里提醒玩家
     后端 schema 明确：**市价单不允许带 price**（传了会 422，
     因为「不做滑点，成交价取当前行情」）。
     所以切到市价单时，父组件必须**清空价格输入框**。
     本组件通过 `update:modelValue` 通知父组件切换动作，
     清空价格的逻辑放在父组件（那里才知道价格字段的状态）。
-->

<script setup lang="ts">
import { computed } from 'vue'

import type { OrderType } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 当前订单类型（v-model） */
    modelValue: OrderType
    /** 限价单有效期（秒），用于说明文案；由父组件从后端 rules 传入 */
    ttlSeconds?: number
    /** 是否禁用（提交中） */
    disabled?: boolean
  }>(),
  {
    ttlSeconds: 180,
    disabled: false,
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: OrderType): void
}>()

/** 两个选项（含说明文字，让玩家理解差异而不只是看名字） */
const options = computed<
  { value: OrderType; label: string; hint: string }[]
>(() => [
  {
    value: 'market',
    label: '市价单',
    hint: '立即按当前行情成交（不做滑点）',
  },
  {
    value: 'limit',
    label: '限价单',
    hint: `按你指定的价格挂单，${Math.round(props.ttlSeconds / 60)} 分钟内有效`,
  },
])

function select(value: OrderType): void {
  if (props.disabled || value === props.modelValue) return
  emit('update:modelValue', value)
}
</script>

<template>
  <div class="flex flex-col gap-1">
    <!-- 分段控制器：两个按钮紧贴，选中态用强调色区分 -->
    <div class="flex overflow-hidden rounded-btn border border-border">
      <button
        v-for="option in options"
        :key="option.value"
        type="button"
        class="flex-1 px-2 py-1 text-caption transition-colors disabled:cursor-not-allowed"
        :class="
          modelValue === option.value
            ? 'bg-accent/15 font-medium text-accent'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :disabled="disabled"
        :title="option.hint"
        :aria-pressed="modelValue === option.value"
        @click="select(option.value)"
      >
        {{ option.label }}
      </button>
    </div>

    <!-- 选中项的说明：解释「这两种单子有什么不同」，而不只是给个名字 -->
    <p class="text-[11px] text-text-disabled">
      {{ options.find((option) => option.value === modelValue)?.hint }}
    </p>
  </div>
</template>

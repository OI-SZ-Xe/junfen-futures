<!--
  文件路径: frontend/src/views/Game/GameTrade.vue
  用途: 交易页 —— 把 Home.vue 的三栏布局复用到独立路由。

  ★ 为什么这个页面几乎是 Home 的复制
     本项目的交易界面（行情列表 + K 线 + 下单面板）与 Home.vue 是同一套东西。
     区别只在「进入方式」：Home 是根路径，本页是 /game/trade。
     与其把 Home.vue 重构成两种情况，不如让本页直接复用同一批组件 ——
     三个组件各自封装完整，谁引用都一样工作。

  ⚠️ 已知重复：本页与 Home.vue 的三栏布局代码基本一致。
     这是**有意**的取舍：抽成公共布局组件需要处理「K线/下单面板/持仓」
     在不同页面的组合差异（Home 有持仓区、本页更聚焦行情），
     抽早了反而会给两边都加上不必要的 props。
     若将来第三个页面也要用，再抽到 components/layout/ 下。
-->

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import KLineChart from '@/components/KLine/KLineChart.vue'
import OrderPanel from '@/components/OrderPanel/OrderPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
import {
  directionArrow,
  directionTextClass,
  formatPrice,
  formatSignedPercent,
} from '@/utils/format'
import { useGameStore, usePositionStore, useSymbolStore, useUserStore } from '@/stores'
import type { OrderResult } from '@/types/model'

const gameStore = useGameStore()
const userStore = useUserStore()
const symbolStore = useSymbolStore()
const positionStore = usePositionStore()

/** 当前选中品种（K 线与下单面板共用，见 Home.vue 的同名说明） */
const selectedSymbol = ref('MAT')

/** 行情列表行数据（与 Home.vue 一致的结构） */
const rows = computed(() =>
  symbolStore.items.map((item) => {
    const price = gameStore.priceOf(item.code)
    const direction = gameStore.directionOf(item.code)
    // ⚠️ changePctOf 需要两个参数（symbol, initial）—— 初始价来自品种表。
    //    少传 initial 会编译报错 TS2554（这是好事：它防住了「拿不到 initial 就算不出涨跌幅」）。
    const changePct = gameStore.changePctOf(item.code, item.initial)
    return {
      code: item.code,
      name: item.name,
      price,
      direction,
      changePct,
      hasPrice: price > 0,
    }
  }),
)

function selectSymbol(code: string): void {
  selectedSymbol.value = code
}

/** 下单成功后同步品种（防「看图下单看错品种」） */
function onOrdered(result: OrderResult): void {
  if (result.symbol && result.symbol !== selectedSymbol.value) {
    selectedSymbol.value = result.symbol
  }
}

onMounted(() => {
  void symbolStore.ensureLoaded()
  // 行情：匿名也连（后端 /ws/game 为可选鉴权）
  gameStore.connect()
  // 持仓与交易规则属于私有数据，未登录时不请求
  if (userStore.isLoggedIn) {
    void positionStore.fetchPositions()
  }
})
</script>

<template>
  <div class="flex h-full min-h-0">
    <!-- ---------- 左：行情列表 ---------- -->
    <aside class="flex w-market-list shrink-0 flex-col border-r border-border bg-bg-secondary">
      <header class="flex h-9 shrink-0 items-center border-b border-border px-3">
        <h2 class="text-title-sm text-text-primary">行情</h2>
      </header>

      <ul class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <li
          v-for="row in rows"
          :key="row.code"
          class="flex cursor-pointer items-center justify-between border-b border-border/50 px-3 py-2 transition-colors"
          :class="
            row.code === selectedSymbol
              ? 'bg-accent/10'
              : row.direction > 0
                ? 'bg-up-bg'
                : row.direction < 0
                  ? 'bg-down-bg'
                  : ''
          "
          @click="selectSymbol(row.code)"
        >
          <div class="min-w-0">
            <div class="truncate-1 text-caption text-text-primary">{{ row.name }}</div>
            <div class="text-[10px] text-text-disabled">{{ row.code }}</div>
          </div>
          <div class="text-right">
            <div class="num-mono text-num-sm" :class="directionTextClass(row.direction)">
              {{ row.hasPrice ? formatPrice(row.price) : '—' }}
            </div>
            <div class="num-mono text-[11px]" :class="directionTextClass(row.direction)">
              <template v-if="row.changePct !== null">
                {{ directionArrow(row.direction) }} {{ formatSignedPercent(row.changePct) }}
              </template>
              <template v-else>—</template>
            </div>
          </div>
        </li>
      </ul>
    </aside>

    <!-- ---------- 中：K 线 + 持仓 ---------- -->
    <section class="flex min-w-0 flex-1 flex-col bg-bg-primary">
      <div class="min-h-0 flex-1">
        <KLineChart :key="selectedSymbol" :symbol="selectedSymbol" />
      </div>
      <div class="h-[200px] shrink-0">
        <PositionList />
      </div>
    </section>

    <!-- ---------- 右：下单面板 ---------- -->
    <OrderPanel
      :default-symbol="selectedSymbol"
      class="hidden w-order-panel shrink-0 lg:flex"
      @update:symbol="selectedSymbol = $event"
      @ordered="onOrdered"
    />
  </div>
</template>

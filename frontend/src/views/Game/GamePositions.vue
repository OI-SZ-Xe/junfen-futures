<!--
  文件路径: frontend/src/views/Game/GamePositions.vue
  用途: 持仓与账目页 —— 资金曲线 + 持仓列表 + 结算单。

  为什么这三块放在同一页
  ------------------------------------------------------------------
   它们是同一个问题的三个视角：
     · 资金曲线 —— 长期趋势（我这一局走得怎么样）
     · 持仓列表 —— 当前敞口（我现在暴露在什么风险里）
     · 结算单   —— 逐笔明细（每一笔到底怎么赚/亏的）
   分成三个页面会让人在它们之间反复横跳，而放在一页可以一眼看全。

  ★ 布局
     上部：资金曲线（固定高度，约 320px）
     中部：持仓列表（固定高度，带内部滚动）
     下部：结算单（自适应剩余高度）
     整页滚动交给各区块内部（各自 overflow-y-auto），页面本身不滚动 ——
     这与 Home.vue 的做法一致，保证「顶栏/侧边栏固定、内容区自己滚」。
-->

<script setup lang="ts">
import { onMounted } from 'vue'

import AssetCurve from '@/components/AssetChart/AssetCurve.vue'
import PositionList from '@/components/Position/PositionList.vue'
import SettlementList from '@/components/Settlement/SettlementList.vue'
import { usePositionStore, useSymbolStore } from '@/stores'

const positionStore = usePositionStore()
const symbolStore = useSymbolStore()

onMounted(() => {
  // 品种表用于把代码翻译成中文名（幂等）
  void symbolStore.ensureLoaded()
  // 持仓与规则（结算单由 SettlementList 自己拉）
  void positionStore.fetchPositions()
})
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3 overflow-y-auto p-3">
    <!-- ================= 资金曲线 ================= -->
    <!--
      :initial-balance 用后端的初始资金常量（100000）。
      这里没有从 /trade/rules 取 —— 初始资金是**全系统固定**的常量
      （models/base.py 的 INITIAL_BALANCE），不随任何规则变化，
      因此作为默认值写在组件里与写在常量里等价。
    -->
    <AssetCurve class="shrink-0" :height="240" />

    <!-- ================= 持仓列表 ================= -->
    <!--
      固定高度而不是自适应：持仓笔数变化时若高度跟着变，
      下面的结算单会在你平仓时上下跳动，很难读。
      210px 约等于 5 行持仓，够用且稳定。
    -->
    <div class="h-[260px] shrink-0">
      <PositionList />
    </div>

    <!-- ================= 结算单 ================= -->
    <!-- flex-1 且 min-h-0：让它在剩余空间里自适应并能内部滚动 -->
    <div class="flex min-h-0 flex-1 flex-col">
      <SettlementList />
    </div>
  </div>
</template>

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
     次上：分红面板（本轮新增，账号维度的现金流入）
     中部：持仓列表（固定高度，带内部滚动）
     下部：结算单（自适应剩余高度）
     整页滚动交给各区块内部（各自 overflow-y-auto），页面本身不滚动 ——
     这与 Home.vue 的做法一致，保证「顶栏/侧边栏固定、内容区自己滚」。

  ★ 为什么把分红面板放在这一页（而不是单独的 /game/dividend）
     分红是**现金流入**，而本页的主题是「账目」：曲线看趋势、持仓看敞口、
     结算单看逐笔。分红同样是「钱去哪了」的一个答案，
     而且它是**唯一不会出现在结算单里的收入**（分红直接改余额，见
     components/Dividend/DividendPanel.vue 的说明）。
     单独开一页会让「为什么余额涨了但曲线没涨」变成一个需要跳页才能回答的问题。
-->

<script setup lang="ts">
import { onMounted } from 'vue'

import AssetCurve from '@/components/AssetChart/AssetCurve.vue'
import DividendPanel from '@/components/Dividend/DividendPanel.vue'
import PositionList from '@/components/Position/PositionList.vue'
import SettlementList from '@/components/Settlement/SettlementList.vue'
import { usePositionStore, useSymbolStore } from '@/stores'

const positionStore = usePositionStore()
const symbolStore = useSymbolStore()

onMounted(() => {
  // 品种表用于把代码翻译成中文名（幂等）
  void symbolStore.ensureLoaded()
  // 持仓与规则（结算单由 SettlementList 自己拉；分红面板自己拉 /dividend/status）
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

    <!-- ================= 分红（现金流入，不在结算单里） ================= -->
    <DividendPanel class="shrink-0" />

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
    <!--
      ★★★ 这里必须给**最小高度**（min-h-[360px]），不能写 min-h-0（2026-10-18，A300）

      【为什么】本页是四个区块的纵向 flex（前三个都是 shrink-0 固定高）：
          资金曲线（240 + 头部） / 分红面板 / 持仓 260 / 结算单（本块）
        当可视区不够高时，前三个因为 shrink-0 拒绝收缩，
        差额全部由最后一个 flex-1 **吸收** —— 而 min-h-0 允许它**吸到 0**。

      【后果】结算单容器高度 = 0 时：
        · 列表本体是 overflow-y-auto → 内容**全部被裁掉**（行看不见）；
        · 而 header / 表头 / footer 是 shrink-0 且父级 overflow 可见
          → 它们**照常绘制**（"合计/胜率/已加载 N 条/加载更多"都在）。
        于是看起来就是「除了数据行，其它一切正常」—— 极容易被误判为
        "数据没取到"或"某个 null 字段把渲染炸了"。
        （实际上 50 条数据早就渲染进 DOM 了，只是被裁掉。）

      【修法】用 min-h-[360px] 代替 min-h-0：
        · 空间够（> 360）→ flex-1 照旧吃掉全部剩余，保持"自适应"原设计；
        · 空间不够 → 结算单保留 360px（约 7 行），差额交给外层页面的
          overflow-y-auto 去滚。
        ★ 取舍：宁可**整页滚动**，也不能让内容**不可见**。
          隐藏内容比多一条滚动条严重得多，而且完全不报错。
    -->
    <div class="flex min-h-[360px] flex-1 flex-col">
      <SettlementList />
    </div>
  </div>
</template>

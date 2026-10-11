<!--
  文件路径: frontend/src/components/common/MobileBottomNav.vue
  用途: 手机端底部导航栏 —— 行情 / 图表 / 下单 / 持仓。

  需求对照
  ------------------------------------------------------------------
   · 底部导航栏：行情 / 图表 / 下单 / 持仓  → 四个 Tab
   · 点击切换显示 Drawer                  → 见「点击行为」

  ★★ 五个关键设计决定

  1) ★★ **为什么固定底部，但用 `position: fixed` 而不是 `sticky`**
     `sticky` 需要父容器可滚动，而本页布局是「内部各栏自己滚」（body 不滚）。
     在 body 不滚的布局下 `sticky bottom-0` 不会生效 —— 它会跟着内容走。
     因此用 `fixed`，并配合：
       · 内容区加 `mobile-nav-offset`（= 56px + 安全区），否则最后一项被盖住
       · `env(safe-area-inset-bottom)` 处理 iPhone 的虚拟 Home 条

  2) **点击「图表」= 关闭抽屉（而不是打开第 4 个抽屉）**
     图表是**背景内容**：手机端主体永远是 K 线图，
     行情/下单/持仓是覆盖在它上面的抽屉。
     因此点「图表」的语义是「回到图表」→ 关闭当前抽屉。
     若做成第 4 个抽屉，抽屉里再显示一个图表 ——
     不仅多一份图表实例（lightweight-charts 的内存开销），
     关闭后还要重建，且两个实例的价格更新会重复。

  3) **当前态高亮要区分「打开中的抽屉」与「背景图表」**
     抽屉打开时高亮对应项；抽屉关闭时高亮「图表」。
     这样任何时刻**恰好有一项**是高亮的 —— 玩家永远知道自己在哪里。

  4) **徽标：持仓笔数**
     与侧边栏一致（侧边栏也给「持仓」加了笔数徽标）。
     手机上玩家更需要它 —— 屏幕小，看不到侧边栏的汇总信息。

  5) **`type="button"` + 44px 最小宽度**
     触摸目标见 global.css 的说明（Apple HIG 推荐 44px）。
     这里用 `min-w-0 flex-1` 让 5 个 Tab 均分宽度（375px 屏幕每个约 75px，
     仍远超 44px 下限）。

  6) ★ **为什么加了「贷款」Tab（本轮）**
     贷款面板此前**只在侧边栏**，而侧边栏是 `hidden lg:flex` ——
     也就是说**手机端根本没有借款入口**（只能看余额变少，不知道为什么）。
     底部导航补上它之后，手机玩家也能借/还了。
     宽度账：5 个 Tab 在 375px 上每个 75px，图标+两字标签完全够。
     若以后再加第 6 个，需要重新评估（那时建议改成“更多”二级菜单）。

  7) ★ **`hideLoan`：频道页没有贷款这个 Tab（规则 D1）**
     频道内不支持贷款（后端服务层直接拒），因此频道页不应把入口摆出来 ——
     点下去才被告知“不支持”是最差的体验。
     ⚠️ 同时也修了一个真实的可达性问题：少了这个开关，
        频道页上“贷款”按钮点开的是一个**面向大厅钱包**的表单，
        而那个操作会被后端拒（400），玩家看到的是一个没有解释的错误。
     ★ 为什么用 prop 而不是让本组件自己去读 store：
       本组件是**纯展示**的导航栏，只负责“显示哪几个 Tab”；
       而“当前页属于哪个钱包”是页面的知识（ChannelPlay 知道，Home 不知道）。
       让它读 store 会把“位置”与“业务规则”绑在一起。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { usePositionStore } from '@/stores'

/** 手机端的面板标识 */
export type MobilePane = 'market' | 'chart' | 'order' | 'positions' | 'loan'

const props = withDefaults(
  defineProps<{
    /** 当前打开的抽屉（null 表示没有抽屉打开 = 正在看图表） */
    openPane: MobilePane | null
    /** 是否显示持仓徽标 */
    showPositionBadge?: boolean
    /** 是否禁用「下单」（观察者 / 频道未开始） */
    orderDisabled?: boolean
    /** 下单被禁用时的说明（title） */
    orderDisabledReason?: string
    /**
     * 是否隐藏「贷款」Tab（默认 false = 显示，与改造前一致）。
     *
     * ★ 频道页传 true：频道内不支持贷款（D1），入口不该摆出来。
     */
    hideLoan?: boolean
  }>(),
  {
    showPositionBadge: true,
    orderDisabled: false,
    orderDisabledReason: '',
    hideLoan: false,
  },
)

const emit = defineEmits<{
  /** 点击某个 Tab（'chart' 表示回到图表，调用方应关闭抽屉） */
  (event: 'select', pane: MobilePane): void
}>()

const positionStore = usePositionStore()

/** 持仓笔数徽标 */
const positionBadge = computed(() =>
  props.showPositionBadge && positionStore.positionCount > 0 ? positionStore.positionCount : null,
)

interface NavItem {
  key: MobilePane
  label: string
  icon: string
}

/** 全部 Tab（贷款是否出现由 hideLoan 决定，见下方 items） */
const ALL_ITEMS: NavItem[] = [
  { key: 'market', label: '行情', icon: '📊' },
  { key: 'chart', label: '图表', icon: '📈' },
  { key: 'order', label: '下单', icon: '💰' },
  { key: 'positions', label: '持仓', icon: '💼' },
  // 贷款：手机端此前没有入口（侧栏在小屏隐藏），见文件头说明 6
  { key: 'loan', label: '贷款', icon: '🏦' },
]

/**
 * 实际显示的 Tab（频道页去掉贷款，见文件头说明 7）。
 *
 * ⚠️ 用 computed + 过滤而不是在模板里 v-if：后者会在 DOM 里留一个空按钮位，
 *    把剩下 4 个 Tab 的平均宽度弄成不均匀（视觉上看得出）。
 */
const items = computed(() =>
  props.hideLoan ? ALL_ITEMS.filter((item) => item.key !== 'loan') : ALL_ITEMS,
)

/**
 * 某一项是否处于激活态。
 *
 * ★ 见文件头说明 3：
 *   抽屉打开 → 高亮那个抽屉对应的项；
 *   抽屉关闭 → 高亮「图表」（因为此时屏幕上确实是图表）。
 *
 * ★★ 必须经过 `paneValue` 过滤（见下方），否则在 hideLoan 生效期间
 *    若 openPane 停在 'loan' 上，会出现“没有任何 Tab 高亮”的幻觉 ——
 *    而本组件的契约是“任何时刻**恰好有一项**高亮”（文件头说明 3）。
 */
function isActive(key: MobilePane): boolean {
  const pane = paneValue.value
  if (pane === null) return key === 'chart'
  return pane === key
}

/**
 * 有效抽屉值：把「已隐藏的 Tab」归一成 null（= 没开抽屉 = 高亮图表）。
 *
 * ⚠️ 父组件的 openPane 是它自己的状态，本组件无权改写；
 *    因此只能在这里把无效值“淡化”掉，而不能去 emit 一个重置事件
 *    （那会造成父子双向改写的循环风险）。
 */
const paneValue = computed<MobilePane | null>(() => {
  const pane = props.openPane
  if (pane === null) return null
  if (props.hideLoan && pane === 'loan') return null
  return pane
})

function handleClick(item: NavItem): void {
  if (item.key === 'order' && props.orderDisabled) return
  emit('select', item.key)
}

/** 下单不可用时的提示 */
function titleOf(item: NavItem): string {
  if (item.key === 'order' && props.orderDisabled) {
    return props.orderDisabledReason || '当前不可下单'
  }
  return item.label
}
</script>

<template>
  <nav
    class="safe-bottom fixed inset-x-0 bottom-0 z-[800] flex border-t border-border bg-bg-secondary"
    role="navigation"
    data-tour="mobile-nav"
  >
    <button
      v-for="item in items"
      :key="item.key"
      type="button"
      class="relative flex min-w-0 flex-1 flex-col items-center justify-center gap-0.5 py-2 transition-colors"
      :class="[
        isActive(item.key) ? 'text-accent' : 'text-text-secondary',
        item.key === 'order' && orderDisabled ? 'opacity-40' : '',
      ]"
      :title="titleOf(item)"
      :disabled="item.key === 'order' && orderDisabled"
      @click="handleClick(item)"
    >
      <span class="text-title-sm leading-none">{{ item.icon }}</span>
      <span class="text-[10px] leading-none">{{ item.label }}</span>

      <!-- 持仓笔数徽标 -->
      <span
        v-if="item.key === 'positions' && positionBadge !== null"
        class="num-mono absolute right-[22%] top-1 rounded-tag border border-accent/50 bg-bg-primary px-1 text-[9px] text-accent"
      >
        {{ positionBadge }}
      </span>

      <!-- 激活指示条（比只改文字颜色更容易看到） -->
      <span
        v-if="isActive(item.key)"
        class="absolute inset-x-4 top-0 h-0.5 rounded-full bg-accent"
      />
    </button>
  </nav>
</template>

<!--
  文件路径: frontend/src/components/common/AppSidebar.vue
  用途: 全局左侧导航栏 —— 页面导航 + 贷款面板。

  为什么需要它（这是本轮新增的**必要**配套）
  ------------------------------------------------------------------
   本轮新增了四个页面（/game/positions、/game/achievements、
   /game/leaderboard），但原本**没有任何入口能到达它们** ——
   路由注册了、组件写好了，玩家却点不进去，等于没做。
   需求里写的「侧边栏挂载 LoanPanel」也要求存在一个侧边栏。
   因此新增本组件，同时解决这两件事：
     · 提供导航（nav）到全部 Mode A 页面
     · 在导航下方挂 LoanPanel（贷款是高频操作，放侧边栏常驻最方便）

  ★ 只在「已登录 + default 布局」下显示
     登录页/注册页用的是 blank 布局（全屏无导航），
     未登录时也没有余额与贷款可言 —— 都不该出现侧边栏。

  ★ 为什么宽度做成可收起的
     本页已有三栏（行情 240 + K线 + 下单 320），再加 200px 侧边栏，
     在 1366 宽的笔记本上 K 线只剩 600px 出头，勉强够用。
     窄屏（< 1280）默认收起为图标条，避免把行情区挤没。
     收起状态用 localStorage 记住 —— 玩家调过一次就一直是那个样子。

  ★ 导航用 router-link + 高亮当前项
     active 判定用 route.path，而不是精确匹配 name：
     将来 /game/positions/:id 这类子路由也会正确高亮父项。

  ★★ 频道入口是**动态**的（本步修的 bug）
     旧行为：导航里永远写着「加入频道」→ 已经在频道里的玩家点它，
     会看到「输入邀请码」界面，把码再输一遍才被告知「你已在该频道内」。
     现在：在频道内时显示「返回当前频道」并直接指向该频道。

     ⚠️ 同时保留一个「加入其它频道」入口：
        `channel_members` 的主键是 (channel_id, user_id)，**玩家可以属于多个频道**，
        而输入邀请码页是进入第二个频道的**唯一**入口。
        若只有「返回当前频道」，这个能力就被锁死了。

  ★★ 贷款面板在**频道页隐藏**（频道资金独立 / 规则 D1）
     频道内不支持贷款（后端服务层直接拒 → 400 `LOAN_NOT_AVAILABLE_IN_CHANNEL`）。
     而侧边栏是全局布局（频道页也带着它），所以必须在这里藏起来 ——
     否则玩家会看到一个能填能提交、但注定被拒的借款表单。

     ★ 判据用 `positionStore.isChannelWallet`（当前页面的**钱包域**），
       而不是 `channelStore.current`（玩家是否加入了某个频道）：
       玩家可以**加入了频道而人在交易大厅**——那时他应该能借款（大厅钱包）。
       两者混用会把大厅的借款入口也一起藏掉（那是真功能）。

     ⚠️ 顺带把「账户余额」（下方那块）也保留：它读的是 `userStore.balance`
       （大厅钱包）。在频道页显示大厅余额会不会误导？
       不会 —— 它的标题写的就是“账户余额”（大厅账户），
       而频道余额在频道页顶部有自己的位置（标注“频道余额”）。
       两者同时可见、各自带标签，比藏一个反而更清楚。
-->

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'

import LoanPanel from '@/components/Loan/LoanPanel.vue'
import { useAdminStore, useChannelStore, usePositionStore, useUserStore } from '@/stores'
import { useMobileLayout } from '@/composables/useMobileLayout'
import { formatBalance } from '@/utils/format'
// ★★ 导航项的**单一真源**（本轮从本文件抽到 utils/navItems.ts）：
//   手机端的 ☰ 菜单（MobileMenuSheet）消费同一份，两边不会再漂移。
//   ⚠️ 渲染结果逐字不变（标签/图标/顺序/高亮/权限条件全部保持）—— 有测试守住这一点。
import {
  ACCOUNT_NAV_ITEMS,
  CHANNEL_SWITCH_ITEM,
  DIRECTOR_NAV_ITEMS,
  HELP_NAV_ITEMS,
  MAIN_NAV_ITEMS,
  SUPER_DIRECTOR_NAV_ITEMS,
  buildChannelNavItem,
  isNavItemActive,
  type NavItem,
} from '@/utils/navItems'

const route = useRoute()
const userStore = useUserStore()
const positionStore = usePositionStore()
const channelStore = useChannelStore()
const adminStore = useAdminStore()

/** 本地存储键（记住收起状态） */
const COLLAPSE_KEY = 'sidebar:collapsed'

/** 是否收起（只显示图标） */
const collapsed = ref(false)

// ★ NavItem 类型已抽到 utils/navItems.ts（与手机端菜单共用同一形状）——
//   这里不再本地声明，否则会与 import 的 `type NavItem` 冲突（TS 会报重名）。

/** 频道导航项（动态）—— 由共享配置生成（见 utils/navItems.ts）。 */
const channelNavItem = computed<NavItem>(() => buildChannelNavItem(channelStore.current))

/** 主导航（最后一顶是动态的频道入口） */
const navItems = computed<NavItem[]>(() => [...MAIN_NAV_ITEMS, channelNavItem.value])

/** 「加入其它频道」入口（**仅在频道内时显示**，见共享配置里的长说明）。 */
const channelSwitchItem: NavItem = CHANNEL_SWITCH_ITEM

/** 账号类导航（所有登录用户可见） */
const accountNavItems: NavItem[] = ACCOUNT_NAV_ITEMS

/** 导演专属导航（仅导演/超管可见） */
const directorNavItems: NavItem[] = DIRECTOR_NAV_ITEMS

/** 超级导演专属导航（仅超管可见） */
const superDirectorNavItems: NavItem[] = SUPER_DIRECTOR_NAV_ITEMS

/** 帮助导航（所有登录用户可见，放最下面） */
const helpNavItems: NavItem[] = HELP_NAV_ITEMS

/**
 * 当前是否在某导航项下（高亮用）。
 *
 * ★ 规则本身在共享模块里（isNavItemActive）—— 手机端菜单用**同一套**判定，
 *   否则会出现「同一个页面，侧边栏说在、菜单说不在」这种不一致。
 */
function isActive(item: NavItem): boolean {
  return isNavItemActive(item, route.path)
}

/** 是否显示导演导航（导演与超管都算） */
const showDirectorNav = computed(() => userStore.isDirector)

/** 是否显示超级导演导航（仅超管，见上方说明） */
const showSuperDirectorNav = computed(() => userStore.isSuperDirector)

/**
 * 待审批的导演申请数量（角标）。
 *
 * ★ 这里是 AppSidebar 唯一会发请求的地方 —— 值不值得？
 *   值得：导演申请是后台里**唯一需要主动处理**的任务。
 *   没有角标的话，超级导演必须点进后台才知道有人申请了。
 *   ⚠️ 只在超管登录时才拉（普通玩家不会触发这个请求，因此不影响其他人）。
 */
const pendingApplications = computed(() => adminStore.pendingCount)

/** 侧边栏挂载后拉一次待审批数量 */
onMounted(() => {
  if (showSuperDirectorNav.value) {
    void adminStore.fetchPendingCount()
  }
})

/** 是否显示侧边栏（已登录 + 非 blank 布局 + **桌面宽度**） */
const visible = computed(
  () => userStore.isLoggedIn && route.meta.layout !== 'blank' && isDesktop.value,
)

/**
 * 手机端（< 1024px）隐藏侧边栏。
 *
 * ★ 为什么必须隐藏：
 *   375px 宽的屏幕上侧边栏（展开时约 200px）会占掉一半以上，
 *   剩下的内容区根本没法看行情/下单。
 *   导航改由底部导航栏（MobileBottomNav）与顶栏承担。
 *
 * ⚠️ 这是**纯布局切换**，不是权限：手机端用户仍然能通过底部导航
 *    与顶栏进入各个页面（路由与守卫完全不变）。
 */
const { isDesktop } = useMobileLayout()
/** 徽标：持仓笔数（给「持仓」项一个数字提示，比纯文字更有信息量） */
const positionBadge = computed(() =>
  positionStore.positionCount > 0 ? positionStore.positionCount : null,
)

function toggle(): void {
  collapsed.value = !collapsed.value
  try {
    localStorage.setItem(COLLAPSE_KEY, collapsed.value ? '1' : '0')
  } catch {
    // 隐私模式下 localStorage 可能不可用；不影响功能，忽略
  }
}

onMounted(() => {
  try {
    collapsed.value = localStorage.getItem(COLLAPSE_KEY) === '1'
  } catch {
    collapsed.value = false
  }
})

/**
 * 登录后才拉持仓笔数（用于徽标）。
 *
 * 注意：Home.vue 也会拉一次 fetchPositions —— 两边都会调用，
 * 但 store 的方法本身是幂等的查询（不会产生副作用），
 * 多一次请求换取「任意页面进入都能看到正确的徽标」，可以接受。
 * 若将来觉得浪费，可在 store 里加个「最近 N 秒内已拉过」的短路。
 */
watch(
  () => userStore.isLoggedIn,
  (loggedIn) => {
    if (loggedIn) {
      void positionStore.fetchPositions()
    }
  },
  { immediate: true },
)
</script>

<template>
  <aside
    v-if="visible"
    class="hidden shrink-0 flex-col border-r border-border bg-bg-secondary transition-all duration-200 lg:flex"
    :class="collapsed ? 'w-12' : 'w-sidebar'"
  >
    <!-- ================= 导航 ================= -->
    <nav class="flex flex-col gap-0.5 p-1.5">
      <router-link
        v-for="item in navItems"
        :key="item.name"
        :to="{ name: item.name, params: item.params, query: item.query }"
        :data-tour="item.tour"
        class="group flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption transition-colors"
        :class="
          isActive(item)
            ? 'bg-accent/15 font-medium text-accent'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :title="collapsed ? item.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ item.icon }}</span>
        <template v-if="!collapsed">
          <span class="truncate-1">{{ item.label }}</span>
          <span
            v-if="item.name === 'game-positions' && positionBadge"
            class="num-mono ml-auto rounded-tag border border-accent/40 px-1 text-[9px] text-accent"
          >
            {{ positionBadge }}
          </span>
          <!-- 在频道内时把频道名显示出来（旧实现是一个单独的“当前频道”块，已合并到本项） -->
          <span
            v-else-if="item.badge"
            class="num-mono ml-auto truncate-1 rounded-tag border border-accent/30 px-1 text-[9px] text-accent"
            :title="item.badge"
          >
            {{ item.badge }}
          </span>
        </template>
      </router-link>

      <!-- 加入其它频道（仅在频道内显示；见 channelSwitchItem 说明） -->
      <router-link
        v-if="channelStore.inChannel"
        :to="{ name: channelSwitchItem.name, query: channelSwitchItem.query }"
        class="flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        :title="collapsed ? channelSwitchItem.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ channelSwitchItem.icon }}</span>
        <span v-if="!collapsed" class="truncate-1">{{ channelSwitchItem.label }}</span>
      </router-link>
    </nav>

    <!-- ================= 账号导航 ================= -->
    <nav class="flex flex-col gap-0.5 px-1.5 pb-1.5">
      <router-link
        v-for="item in accountNavItems"
        :key="item.name"
        :to="{ name: item.name }"
        class="flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption transition-colors"
        :class="
          isActive(item)
            ? 'bg-bg-tertiary font-medium text-text-primary'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :title="collapsed ? item.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ item.icon }}</span>
        <span v-if="!collapsed" class="truncate-1">{{ item.label }}</span>
      </router-link>
    </nav>

    <!-- ================= 导演导航（仅导演可见） ================= -->
    <nav v-if="showDirectorNav" class="flex flex-col gap-0.5 px-1.5 pb-1.5">
      <div v-if="!collapsed" class="px-2 pb-0.5 pt-1.5 text-[10px] text-text-disabled">
        导演
      </div>
      <router-link
        v-for="item in directorNavItems"
        :key="item.name"
        :to="{ name: item.name }"
        class="flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption transition-colors"
        :class="
          isActive(item)
            ? 'bg-warning/15 font-medium text-warning'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :title="collapsed ? item.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ item.icon }}</span>
        <span v-if="!collapsed" class="truncate-1">{{ item.label }}</span>
      </router-link>
    </nav>

    <!-- ================= 超级导演导航（仅超管可见） ================= -->
    <nav v-if="showSuperDirectorNav" class="flex flex-col gap-0.5 px-1.5 pb-1.5">
      <div v-if="!collapsed" class="px-2 pb-0.5 pt-1.5 text-[10px] text-text-disabled">
        管理
      </div>
      <router-link
        v-for="item in superDirectorNavItems"
        :key="item.name"
        :to="{ name: item.name }"
        class="flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption transition-colors"
        :class="
          isActive(item)
            ? 'bg-danger/15 font-medium text-danger'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :title="collapsed ? item.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ item.icon }}</span>
        <span v-if="!collapsed" class="truncate-1">{{ item.label }}</span>
        <!-- 待审批角标：后台里唯一需要主动处理的任务 -->
        <span
          v-if="pendingApplications > 0"
          class="num-mono ml-auto rounded-tag border border-warning/50 px-1 text-[9px] text-warning"
          :title="`${pendingApplications} 个导演申请待审批`"
        >
          {{ pendingApplications }}
        </span>
      </router-link>
    </nav>

    <!-- 说明：原先这里另有一个「当前频道」块，与主导航项指向同一处；
         本步已合并进导航（在频道内时那顶变成「返回当前频道」+ 频道名徽标）。 -->

    <!-- ================= 帮助导航（说明书，放最下面） ================= -->
    <nav class="border-t border-border flex flex-col gap-0.5 p-1.5">
      <router-link
        v-for="item in helpNavItems"
        :key="item.name"
        :to="{ name: item.name }"
        class="flex items-center gap-2 rounded-btn px-2 py-1.5 text-caption transition-colors"
        :class="
          isActive(item)
            ? 'bg-bg-tertiary font-medium text-text-primary'
            : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        :title="collapsed ? item.label : undefined"
      >
        <span class="shrink-0 text-title-sm leading-none">{{ item.icon }}</span>
        <span v-if="!collapsed" class="truncate-1">{{ item.label }}</span>
      </router-link>
    </nav>

    <!-- ================= 账户速览（收起时不显示，信息量太大） ================= -->
    <div v-if="!collapsed" class="mx-1.5 rounded-btn border border-border bg-bg-primary/50 px-2 py-1.5">
      <div class="text-[10px] text-text-secondary">账户余额</div>
      <div
        class="num-mono text-num-sm"
        :class="userStore.balance < 0 ? 'text-danger' : 'text-text-primary'"
      >
        {{ formatBalance(userStore.balance) }}
      </div>
    </div>

    <!-- ================= 贷款面板（频道页隐藏，见文件头说明） ================= -->
    <div
      v-if="!collapsed && !positionStore.isChannelWallet"
      class="scrollbar-thin min-h-0 flex-1 overflow-y-auto p-1.5 pt-2"
    >
      <LoanPanel />
    </div>

    <!--
      频道页的占位：贷款面板被隐藏后，这里只剩一条说明 ——
      比“整块空白”好，玩家能看出“不是坏了，是这里没有贷款”。
    -->
    <div v-else-if="!collapsed" class="min-h-0 flex-1 p-1.5 pt-2">
      <div class="rounded-btn border border-border bg-bg-primary/50 px-2 py-1.5">
        <div class="text-[10px] leading-relaxed text-text-secondary">
          频道内不支持贷款
        </div>
        <div class="mt-0.5 text-[10px] leading-relaxed text-text-disabled">
          回交易大厅即可借款（两个账户的钱是分开的）。
        </div>
      </div>
    </div>

    <!-- ================= 收起/展开 ================= -->
    <button
      type="button"
      class="mt-auto flex h-8 shrink-0 items-center justify-center border-t border-border text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
      :title="collapsed ? '展开侧边栏' : '收起侧边栏'"
      @click="toggle"
    >
      <span class="text-[11px] leading-none">{{ collapsed ? '»' : '«' }}</span>
    </button>
  </aside>
</template>

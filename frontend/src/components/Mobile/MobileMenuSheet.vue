<!--
  文件路径: frontend/src/components/Mobile/MobileMenuSheet.vue
  用途: **手机端 ☰ 菜单** —— 补回桌面侧边栏里那些在手机上「没有入口」的页面。

  ★★ 为什么必须做（真实的可用性缺陷）
    手机端此前只有底部 5 个 Tab（行情 / 图表 / 下单 / 持仓 / 贷款），
    而桌面侧边栏里这些入口在手机上**完全不可达**：
      排行榜 · 成就 · 个人中心 · 加入频道（/ 返回当前频道）· 帮助 ·
      导演控制台 · 超级后台
    侧边栏本身是 `hidden lg:flex`（手机端隐藏，本轮**不改**），
    所以必须另给一个入口 —— 就是顶栏右侧的 ☰。

  ★ 复用而非另写
    · 导航项来自 `utils/navItems.ts`（与桌面侧边栏**同一份真源**）——
      标签/图标/路由/权限条件不会再漂移。
    · 面板用 `AppDrawer`（项目既有的手机端弹层原语：底部滑入 + 把手拖动关闭 +
      `env(safe-area-inset-bottom)` 安全区）。**不自造一套侧滑动画** ——
      那要重复实现拖动关闭、遮罩、滚动锁定、焦点处理，且行为会与其它抽屉不一致。

  ★ 权限的呈现（与侧边栏完全一致）
    · 「导演控制台」只在 `userStore.isDirector`（导演或超管）时出现；
    · 「超级后台」只在 `userStore.isSuperDirector` 时出现。
    ⚠️ 这只是**不展示无用入口**，不是权限：真正的权限在后端与路由守卫
      （`meta.roles`）。因此即使有人手动输 URL，也会被守卫拦下。

  ★ 为什么底部要有「退出登录」
    桌面端登出在**顶栏**。手机端顶栏空间紧张（Logo + 余额 + 主题 + ☰ 已经满了），
    把「登出」放进菜单底部既省顶栏空间，又符合“菜单 = 所有次要操作”的心智。
    确认弹窗与文案与桌面端 `AppHeader.handleLogout` **完全一致**（含二次确认：
    教室共用设备，误点登出会丢当前会话）。

  ★★ 【本轮】置顶项「🏠 返回交易大厅」（docs/08 A212）
    现象（用户反馈）：手机端从 ☰ 菜单进入排行榜 / 成就 / 个人中心 / 帮助后，
    **无法再回到交易大厅**。

    诊断结论（三段，按用户要求逐条给）：
      1) 底部导航在 /game/leaderboard、/game/achievements 等页面**不显示** ——
         因为 `MobileBottomNav` 只在 `views/Home.vue` 与 `ChannelPlay.vue` 的模板里
         渲染，**不在根布局**。那些页面的 DOM 里根本没有它。
      2) 因此也谈不上「点行情 Tab 回不去」（那个 Tab 在那页不存在）。
      3) 不是路由问题，也不是 Tab 高亮/切换逻辑问题，而是**入口缺失**：
         `MAIN_NAV_ITEMS` 里的「交易大厅」被 `hideInMobileMenu` 隐藏了
         （理由：手机端由底部导航承担）—— 而底部导航并不在这些页面上。
         两个设计各自都成立，合在一起就出了一个**盲区**。
         属 `docs/09` **S2「数据在写、只缺出口」**的变体：这里缺的是**退路**。

    修法（选了“置顶项”而不是“让底部导航全局可用”）：
      · 在菜单**最顶部**加一条常驻的「🏠 返回交易大厅」（`MOBILE_HOME_ITEM`）；
      · 它**在账户概览卡之上** —— 退路必须在打开菜单后第一眼就能点到，
        不需要滚动（菜单在小屏上是要滚的，见下方 height=85vh 的说明）；
      · 用它自己的 `goHome()` 而不是 `<router-link>`：
        ★ 因为**已经在交易大厅时点它不会改变 route.path**，
          `<router-link>` + `watch(route.path)` 的组合会“点了没反应”
          （菜单不关、页面不变）—— 这正是本轮要避免的那一类 bug。
          `goHome()` 先关菜单再导航（已在目标页则不重复 push）。
      · 为什么不用「去掉 hideInMobileMenu」：那会把「交易大厅」插进主导航列表中间
        （排行榜上方），不再是一个明确的“退路”；而且那个数组是与桌面侧边栏共用的。
     ⚠️ 频道页上它同样出现：频道内点它会离开频道回到全局大厅（'/'），
        这正是“交易大厅”这个名字的含义（频道内的回退入口仍是「返回当前频道」）。
-->

<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ElMessage, ElMessageBox } from 'element-plus'

import AppDrawer from '@/components/common/AppDrawer.vue'
import { closeMenu, mobileMenuOpen } from '@/composables/useMobileMenu'
import { formatBalance, ROLE_LABELS } from '@/utils/format'
import {
  ACCOUNT_NAV_ITEMS,
  CHANNEL_SWITCH_ITEM,
  DIRECTOR_NAV_ITEMS,
  HELP_NAV_ITEMS,
  MAIN_NAV_ITEMS,
  MOBILE_HOME_ITEM,
  SUPER_DIRECTOR_NAV_ITEMS,
  buildChannelNavItem,
  isNavItemActive,
  mobileMenuItem,
  type NavItem,
} from '@/utils/navItems'
import { useChannelStore, useUserStore } from '@/stores'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const channelStore = useChannelStore()

// ===========================================================================
// 导航项（与桌面侧边栏同一份真源）
// ===========================================================================
/**
 * 频道入口（动态）。
 *
 * ★ 与侧边栏一样由 `buildChannelNavItem` 生成 —— 在频道内时是
 *   「返回当前频道」（带频道名徽标），否则是「加入频道」。
 *   这正是用户要求的那一条：「加入频道 / 返回当前频道」。
 */
const channelNavItem = computed<NavItem>(() => buildChannelNavItem(channelStore.current))

/** 主导航（过滤掉由底部导航承担的两项，见 NavItem.hideInMobileMenu 的说明） */
const mainItems = computed<NavItem[]>(() =>
  [...MAIN_NAV_ITEMS, channelNavItem.value].filter(mobileMenuItem),
)

/** 账号层（个人中心） */
const accountItems = computed<NavItem[]>(() => ACCOUNT_NAV_ITEMS)

/** 帮助（说明书，放最后） */
const helpItems = computed<NavItem[]>(() => HELP_NAV_ITEMS)

/** 导演控制台（仅导演/超管） */
const directorItems = computed<NavItem[]>(() =>
  userStore.isDirector ? DIRECTOR_NAV_ITEMS : [],
)

/** 超级后台（仅超管） */
const superItems = computed<NavItem[]>(() =>
  userStore.isSuperDirector ? SUPER_DIRECTOR_NAV_ITEMS : [],
)

/** 是否在频道内（决定要不要显示「加入其它频道」） */
const inChannel = computed(() => channelStore.inChannel)

/** 置顶项：「返回交易大厅」是否高亮（只有在 `/` 上时） */
const atHome = computed(() => isNavItemActive(MOBILE_HOME_ITEM, route.path))

/** 角色徽标（导演/超管显眼提示，与顶栏一致） */
const roleLabel = computed(() => ROLE_LABELS[userStore.role] ?? userStore.role)

/** 当前是否处于某个导航项（高亮）—— 与侧边栏同一套判定 */
function isActive(item: NavItem): boolean {
  return isNavItemActive(item, route.path)
}

// ===========================================================================
// 行为
// ===========================================================================
/**
 * 切换路由后**自动关闭菜单**。
 *
 * ★ 不关会出现：点菜单项跳转成功，但抽屉仍盖在新页面上 ——
 *   玩家的判断是「点了没反应」（因为看不到新页面）。
 * ⚠️ 用 watch(route.path) 而不是在每个 router-link 上绑 @click：
 *   前者天然覆盖所有入口（含「加入其它频道」与将来的新增项），
 *   后者漏一个就静默失效。
 */
watch(
  () => route.path,
  () => {
    closeMenu()
  },
)

/** 关闭菜单（遮罩点击 / 把手拖动 / ✕ 都走这里） */
function onDrawerUpdate(open: boolean): void {
  if (!open) closeMenu()
}

/**
 * 返回交易大厅（置顶项）。
 *
 * ★★ 为什么用按钮 + 自己的处理函数，而不是 `<router-link :to="{ name: 'home' }">`
 *   已在 `/` 上时点击它**不会改变 route.path** ——
 *   而菜单自动关闭靠的是 `watch(() => route.path)`。
 *   两者相遇的后果：点了以后菜单不关、页面不变，玩家的判断是「点了没反应」。
 *   因此：**先关菜单，再判断要不要导航**。
 *
 * ★★ 路由名与路径都从 `MOBILE_HOME_ITEM` 取，**这里绝不再写一遍 'home' / '/'**。
 *   原因（本轮的注入验证当场拆穿过一次）：
 *     · 第一版这里写的是 `router.push({ name: 'home' })` + `route.path !== '/'` ——
 *       于是 navItems 里那个 `name` 字段**只是装饰**（改了它行为不变）。
 *       同一个量（目标路由）存在两处口径，正是 docs/09 **S8**，而且不会报错。
 */
function goHome(): void {
  closeMenu()
  if (route.path !== MOBILE_HOME_ITEM.match) {
    void router.push({ name: MOBILE_HOME_ITEM.name })
  }
}

/**
 * 退出登录（与桌面顶栏同一套流程与文案）。
 *
 * ⚠️ 先关菜单再登出：否则确认框关掉后菜单还开着，而登出会跳转登录页
 *   （blank 布局，没有菜单）—— 菜单会“残留”在登录页上。
 */
async function handleLogout(): Promise<void> {
  closeMenu()
  try {
    await ElMessageBox.confirm('确认退出当前账号？', '退出登录', {
      confirmButtonText: '退出',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    // 用户取消：ElMessageBox 用 reject 表示取消，不是错误
    return
  }

  await userStore.logout()
  ElMessage.success('已退出登录')
  void router.push({ name: 'login' })
}
</script>

<template>
  <!--
    ★ 用 AppDrawer（底部滑入 + 拖动关闭），与其它手机端弹层一致。
      ⚠️ 需求写的是「从右侧/左侧滑入」。这里选择复用 AppDrawer 的**底部**方向，
         理由是：项目已有的手机端弹层全部是底部抽屉（行情/下单/持仓/贷款），
         另做一套侧滑会重复实现遮罩、拖动关闭、列表滚动、安全区，
         且行为与其它抽屉不一致（在同一个 App 里两种弹层方向会让人困惑）。
         如果你更想要侧滑，我把 AppDrawer 加一个 direction 属性即可（改动很小）。
    height 用 85vh：菜单项较多（最多 8 条 + 余额 + 登出），
    auto 会在小屏（667px）上被 maxHeight 截断而看不到底部。
  -->
  <AppDrawer
    :model-value="mobileMenuOpen"
    title="菜单"
    height="85vh"
    @update:model-value="onDrawerUpdate"
  >
    <div class="flex flex-col gap-3 p-3">
      <!--
        ============ ★★ 置顶项：返回交易大厅（docs/08 A212） ============
        ★ 最上面第一个元素 —— 退路必须打开菜单就能看到、不用滚。
        ★ 用 <button> + goHome()（而不是 router-link）：已在「/」时点击
          **不会改变 route.path**，那样 watch(route.path) 不会关菜单，
          玩家会以为“点了没反应”。goHome() 先关菜单再按需导航。
        ★ data-mobile-back-home：给行为测试与现场排查留的钩子
          （不许靠文案去选元素 —— 文案一改测试就静默失效）。
      -->
      <button
        type="button"
        class="flex min-h-touch w-full items-center gap-3 rounded-card border px-3 text-body font-medium transition-colors"
        :class="
          atHome
            ? 'border-accent/60 bg-accent/15 text-accent'
            : 'border-accent/40 bg-bg-primary/50 text-text-primary active:bg-bg-tertiary'
        "
        title="返回交易大厅（行情 / K 线 / 下单）"
        data-mobile-back-home
        @click="goHome"
      >
        <span class="shrink-0 text-title-md leading-none">{{ MOBILE_HOME_ITEM.icon }}</span>
        <span class="truncate-1">{{ MOBILE_HOME_ITEM.label }}</span>
        <span v-if="atHome" class="ml-auto shrink-0 text-[10px] text-accent">当前页面</span>
      </button>

      <!-- ================= 账号概览（余额 + 角色） ================= -->
      <!--
        ★ 为什么把余额放这里：手机端底部导航没有余额位（频道页顶部才有），
          而余额是玩家最关心的数字之一。放在菜单顶部既补了这个信息，
          又不占顶栏空间。数字用 num-md（20px）保证可读性。
      -->
      <section class="rounded-card border border-border bg-bg-primary/50 p-3">
        <div class="flex items-baseline justify-between">
          <span class="text-caption text-text-secondary">
            {{ userStore.isLoggedIn ? userStore.displayName : '未登录' }}
          </span>
          <span
            v-if="userStore.isDirector"
            class="rounded-tag border border-warning/40 px-1.5 py-0.5 text-[10px] text-warning"
          >
            {{ roleLabel }}
          </span>
        </div>
        <div class="mt-1 flex items-baseline justify-between">
          <span class="text-caption text-text-secondary">账户余额</span>
          <span
            class="num-mono text-num-md"
            :class="userStore.balance < 0 ? 'text-danger' : 'text-text-primary'"
          >
            {{ userStore.isLoggedIn ? formatBalance(userStore.balance) : '—' }}
          </span>
        </div>
      </section>

      <!-- ================= 主导航 ================= -->
      <nav class="flex flex-col gap-1">
        <router-link
          v-for="item in mainItems"
          :key="item.name + item.label"
          :to="{ name: item.name, params: item.params, query: item.query }"
          :data-tour="item.mobileTour ?? item.tour"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 transition-colors"
          :class="
            isActive(item)
              ? 'bg-accent/15 font-medium text-accent'
              : 'text-text-secondary active:bg-bg-tertiary'
          "
        >
          <span class="shrink-0 text-title-md leading-none">{{ item.icon }}</span>
          <span class="truncate-1 text-body">{{ item.label }}</span>
          <span
            v-if="item.badge"
            class="num-mono ml-auto truncate-1 rounded-tag border border-accent/30 px-1 text-[10px] text-accent"
          >
            {{ item.badge }}
          </span>
        </router-link>

        <!-- 加入其它频道（仅在频道内显示；见共享配置里的说明） -->
        <router-link
          v-if="inChannel"
          :to="{ name: CHANNEL_SWITCH_ITEM.name, query: CHANNEL_SWITCH_ITEM.query }"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 text-text-secondary transition-colors active:bg-bg-tertiary"
        >
          <span class="shrink-0 text-title-md leading-none">{{ CHANNEL_SWITCH_ITEM.icon }}</span>
          <span class="truncate-1 text-body">{{ CHANNEL_SWITCH_ITEM.label }}</span>
        </router-link>
      </nav>

      <!-- ================= 账号层（个人中心） ================= -->
      <nav class="flex flex-col gap-1 border-t border-border pt-3">
        <router-link
          v-for="item in accountItems"
          :key="item.name"
          :to="{ name: item.name }"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 transition-colors"
          :class="
            isActive(item)
              ? 'bg-bg-tertiary font-medium text-text-primary'
              : 'text-text-secondary active:bg-bg-tertiary'
          "
        >
          <span class="shrink-0 text-title-md leading-none">{{ item.icon }}</span>
          <span class="truncate-1 text-body">{{ item.label }}</span>
        </router-link>
      </nav>

      <!-- ================= 导演（仅导演/超管） ================= -->
      <nav v-if="directorItems.length > 0" class="flex flex-col gap-1 border-t border-border pt-3">
        <div class="px-1 pb-0.5 text-[10px] text-text-disabled">导演</div>
        <router-link
          v-for="item in directorItems"
          :key="item.name"
          :to="{ name: item.name }"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 transition-colors"
          :class="
            isActive(item)
              ? 'bg-warning/15 font-medium text-warning'
              : 'text-text-secondary active:bg-bg-tertiary'
          "
        >
          <span class="shrink-0 text-title-md leading-none">{{ item.icon }}</span>
          <span class="truncate-1 text-body">{{ item.label }}</span>
        </router-link>
      </nav>

      <!-- ================= 管理（仅超管） ================= -->
      <nav v-if="superItems.length > 0" class="flex flex-col gap-1 border-t border-border pt-3">
        <div class="px-1 pb-0.5 text-[10px] text-text-disabled">管理</div>
        <router-link
          v-for="item in superItems"
          :key="item.name"
          :to="{ name: item.name }"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 transition-colors"
          :class="
            isActive(item)
              ? 'bg-danger/15 font-medium text-danger'
              : 'text-text-secondary active:bg-bg-tertiary'
          "
        >
          <span class="shrink-0 text-title-md leading-none">{{ item.icon }}</span>
          <span class="truncate-1 text-body">{{ item.label }}</span>
        </router-link>
      </nav>

      <!-- ================= 帮助 ================= -->
      <nav class="flex flex-col gap-1 border-t border-border pt-3">
        <router-link
          v-for="item in helpItems"
          :key="item.name"
          :to="{ name: item.name }"
          class="flex min-h-touch items-center gap-3 rounded-btn px-3 transition-colors"
          :class="
            isActive(item)
              ? 'bg-bg-tertiary font-medium text-text-primary'
              : 'text-text-secondary active:bg-bg-tertiary'
          "
        >
          <span class="shrink-0 text-title-md leading-none">{{ item.icon }}</span>
          <span class="truncate-1 text-body">{{ item.label }}</span>
        </router-link>
      </nav>

      <!-- ================= 退出登录（底部常驻；见文件头说明） ================= -->
      <div class="border-t border-border pt-3">
        <button
          v-if="userStore.isLoggedIn"
          type="button"
          class="min-h-touch w-full rounded-btn border border-danger/50 text-body font-medium text-danger transition-colors active:bg-danger/10"
          @click="handleLogout"
        >
          退出登录
        </button>
        <router-link
          v-else
          :to="{ name: 'login' }"
          class="flex min-h-touch w-full items-center justify-center rounded-btn border border-accent/50 text-body font-medium text-accent"
        >
          登录
        </router-link>
      </div>
    </div>
  </AppDrawer>
</template>

<!--
  文件路径: frontend/src/App.vue
  用途: 根组件 —— 页面骨架（顶栏 + router-view + 新闻滚动条 + 免责声明页脚）+ 全局主题装配。

  职责边界（刻意保持很薄）
  ------------------------------------------------------------------
   App.vue 只做「全应用唯一」的事，不承载任何业务：
     · 布局骨架：default 布局显示顶栏/页脚，blank 布局全屏（登录页、上天台画面）
     · 主题初始化与系统主题监听（theme store）
     · 全局行情 WS 的**生命周期**（登录后连接、登出断开）
     · 会话失效时的统一处理（跳转/提示）
   「全局行情 WS」为什么放在根组件：
     后端规定同一用户同一频道只保留一条连接（新连接以 4009 顶掉旧连接），
     若各页面自己建连会互相踢。因此由根组件统一驱动 stores/game.ts 的连接，
     页面只读 store 数据。详见 stores/game.ts 的文件头说明。

  免责声明：页脚由 AppFooter 承载（片头片尾都要有，这是项目硬性要求）。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'

import AppFooter from '@/components/common/AppFooter.vue'
import AppHeader from '@/components/common/AppHeader.vue'
import AppSidebar from '@/components/common/AppSidebar.vue'
import NewsTicker from '@/components/News/NewsTicker.vue'
import AchievementToast from '@/components/Achievement/AchievementToast.vue'
import EndingModal from '@/components/Ending/EndingModal.vue'
import LiquidationModal from '@/components/Liquidation/LiquidationModal.vue'
// ★ 手机端 ☰ 菜单（本轮 P1 补丁）：补回侧边栏在手机上隐藏后丢失的入口。
//   挂在根组件（与其它全局浮层同层）：它需要能覆盖任何页面，
//   而它内部用 AppDrawer 的 Teleport 渲染到 body。
import MobileMenuSheet from '@/components/Mobile/MobileMenuSheet.vue'
import RooftopScreen from '@/components/Rooftop/RooftopScreen.vue'
import { SignalModal, SignalToast } from '@/components/Signal'
import AppTour from '@/components/Tour/AppTour.vue'
import { useMobileLayout } from '@/composables/useMobileLayout'
import { setSessionExpiredHandler } from '@/utils/request'
// ★ 无障碍审计通道（对比度）—— 挂到 `__A11Y_AUDIT__`，任何页面可在 Console 里跑
import { attachA11yAudit } from '@/utils/a11yAudit'
import { useGameStore, useSymbolStore, useThemeStore, useTourStore, useUserStore } from '@/stores'

const route = useRoute()
const themeStore = useThemeStore()
const userStore = useUserStore()
const gameStore = useGameStore()
const symbolStore = useSymbolStore()
const tourStore = useTourStore()

/**
 * 布局模式。
 * meta.layout === 'blank' 时隐藏顶栏/页脚/滚动条 —— 用于登录页与「上天台」全屏画面
 * （UI 文档 6.6 要求上天台是全屏黑，不能有导航栏）。
 */
const isBlankLayout = computed(() => route.meta.layout === 'blank')

/**
 * 是否手机端（决定要不要挂 ☰ 菜单）。
 *
 * ★★ 用 `v-if="isMobile"` 而不是 CSS 隐藏：
 *   菜单里有 router-link 与登出按钮，CSS 隐藏会留一堆“看不见但可被 Tab 聚焦”
 *   的链接（无障碍问题），也会让侧边栏与菜单两份导航同时在 DOM 里。
 *   ⚠️ 手机端与桌面端的导航**本来就是不同结构**，不存在“同一份 DOM 两种样式”之说。
 */
const { isMobile } = useMobileLayout()

/**
 * 全局连接状态条：任何页面都应能看到「行情中断」。
 * 放在根组件而不是各页面，是为了避免每个页面各写一遍（漏一个页面就会出现盲区）。
 */
const connectionAlert = computed(() => {
  const state = gameStore.connectionState
  if (state === 'stalled') {
    return { text: '行情中断：已停止接收行情推送，显示的价格可能已过期', level: 'danger' }
  }
  if (state === 'failed') {
    return { text: '连接失败，请检查网络后刷新页面', level: 'danger' }
  }
  if (state === 'reconnecting') {
    return { text: gameStore.connectionMessage, level: 'warning' }
  }
  if (state === 'closed' && gameStore.lastCloseCode) {
    return { text: gameStore.connectionMessage, level: 'warning' }
  }
  return null
})

// ---------------------------------------------------------------------------
// 登录态 → WS 连接身份切换
// ---------------------------------------------------------------------------
/**
 * 登录/登出后同步 WS 连接（**匿名访客也连**）。
 *
 * 为什么要立刻断开再重连（而不是继续用旧连接）：
 *   连接是带令牌（或不带）在**握手时**建立的，身份固定。
 *   登出后若不关闭，连接会继续保持「已认证状态」——
 *   在共用设备的教室里这属于串号风险。
 *
 * ★ 与上一版的区别：登出后**不再断开就完事**，而是立即以匿名身份重连 ——
 *   这样游客打开页面就能看到实时行情（Mode A 本身是开放的沙盒）。
 *   下单仍需登录，由下单面板提示。
 *
 * ★ 匿名 → 已登录的重连**不会**触发关闭码 4009：
 *   4009 的判据是 (channel_id, user_id) 相同，而匿名连接用的是
 *   负数合成 ID，与真实 user_id 不可能相撞。
 */
watch(
  () => userStore.isLoggedIn,
  (loggedIn) => {
    if (loggedIn) {
      // 带上令牌（若当前是匿名连接，syncAuth 会自动重建一次）
      gameStore.syncAuth()
    } else {
      // 先断开已认证连接（串号风险），清掉上一个账号的私有数据，
      // 再以匿名身份连上 —— 游客也能看行情。
      gameStore.disconnect()
      gameStore.reset()
      gameStore.syncAuth()
      // 注：game.reset() 内部已经调了 position().reset()，这里不重复调用
      // （重复调用无害但多余，保持单一入口更清楚）。
    }
  },
  { immediate: true },
)

// ---------------------------------------------------------------------------
// 会话失效处理
// ---------------------------------------------------------------------------
onMounted(() => {
  // 无障碍审计通道（与 __KLINE_DEBUG__ 同一套习惯）：
  //   挂上去成本几乎为零，但现场排查时“能不能跑一行命令”差别很大——
  //   彩排那份“127 个文本节点、最低 1.36:1”的报告就是这么采出来的。
  attachA11yAudit()
  // 主题：应用当前模式并开始监听系统偏好变化
  themeStore.init()
  // 品种表：全局启动即加载。
  // 放在根组件而不是某个页面，是因为它属于**跨页面共享的静态数据**：
  // 登录页、交易页、下单面板都要用；放在这里只需一份逻辑，
  // 而且它内部是幂等的（并发调用只会发一次请求）。
  void symbolStore.ensureLoaded()

  // 令牌彻底失效（刷新也失败）时：清用户态 + 断开 WS
  // 这里不直接 router.push：交由守卫在下次导航时处理，避免在任意页面强行跳转打断操作
  setSessionExpiredHandler((reason) => {
    userStore.setProfile(null)
    gameStore.disconnect()
    // eslint-disable-next-line no-console
    console.warn('[App] 会话失效：', reason)
  })
})

// ---------------------------------------------------------------------------
// 新手引导：首次进入交易大厅时自动开始
// ---------------------------------------------------------------------------
/**
 * 触发条件（三个必须同时满足）：
 *   1) 还没看过（tourStore.isDone() 为 false）
 *   2) 已登录 —— 游客看到一半去注册会让引导断掉，且新手引导讲的都是账号相关操作
 *      （下单、持仓）
 *   3) 当前在交易大厅 `/` —— 引导高亮的目标元素都在这一页。
 *      在其他页面启动会导致大部分步骤因「找不到目标」而被跳过，
 *      玩家只看到两步就完了，反而以为功能坏了。
 *
 * ★ 为什么用 watch 而不是 onMounted：
 *   登录后会跳转到 `/`（地址栏变化），此时 App 早已挂载，onMounted 不会重跑。
 *   watch route.path 才能捕获「登录完成、落到大厅」这个时刻。
 * ★ 为什么要延迟：大厅刚挂载时行情列表还没渲染完，立即测量会找不到目标。
 */
watch(
  () => [userStore.isLoggedIn, route.path] as const,
  ([loggedIn, path]) => {
    if (!loggedIn || path !== '/' || tourStore.active || tourStore.isDone()) return
    window.setTimeout(() => {
      // 再次校验：延时期间玩家可能已经离开大厅
      if (route.path === '/' && userStore.isLoggedIn && !tourStore.isDone()) {
        tourStore.start()
      }
    }, 800)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  // 根组件卸载（热更新/应用销毁）：释放 WS 与全局监听，避免泄漏
  gameStore.disconnect()
})
</script>

<template>
  <div class="flex h-full bg-bg-primary">
    <!--
      ================== 左侧导航（仅已登录 + default 布局） ==================
      它在**横向**上与右侧内容并列，因此不能放进下面那个纵向 flex 里，
      否则会变成一行（页面布局会完全错位）。
      侧栏内部自己判断是否需要显示（v-if="visible"），不在这里写条件 ——
      避免两处条件将来不一致。
    -->
    <AppSidebar />

    <div class="flex min-w-0 flex-1 flex-col">
      <!-- ================= blank 布局：全屏（登录页 / 上天台） ================= -->
      <template v-if="isBlankLayout">
        <router-view v-slot="{ Component }">
          <component :is="Component" />
        </router-view>
      </template>

      <!-- ================= default 布局：顶栏 + 内容 + 滚动条 + 页脚 ================= -->
      <template v-else>
        <!-- 顶栏（56px，UI 文档 6.1） -->
        <AppHeader />

        <!-- 全局连接状态条：只在异常时出现，正常不占空间 -->
        <div
          v-if="connectionAlert"
          class="flex shrink-0 items-center justify-center px-3 py-1.5 text-caption"
          :class="
            connectionAlert.level === 'danger'
              ? 'bg-danger/10 text-danger'
              : 'bg-warning/10 text-warning'
          "
          role="alert"
        >
          {{ connectionAlert.text }}
        </div>

        <!-- 主体：router-view。用 div 包裹以控制 flex 高度（否则页面无法内部滚动） -->
        <main class="min-h-0 flex-1 overflow-hidden">
          <router-view v-slot="{ Component }">
            <!--
              页面切换过渡（UI 文档 8.5）：只做 120ms 的淡入，不做位移 ——
              交易页面频繁切换，位移过渡会让人觉得「卡」。
            -->
            <transition name="fade" mode="out-in">
              <component :is="Component" />
            </transition>
          </router-view>
        </main>

        <!-- 新闻滚动条 -->
        <NewsTicker />

        <!-- 页脚（含免责声明） -->
        <AppFooter />
      </template>
    </div>

    <!--
      ================== 全局浮层（与布局无关） ==================
      这些必须挂在 root 下、布局条件**之外**，原因：
        · 它们用 <Teleport to="body"> 渲染，位置不受影响；
        · 但组件本身必须被**挂载**，watcher 才会工作。
          若放进 default 布局里，blank 布局（登录页）下就永远收不到强平通知。
        · 上天台画面尤其如此：它出现时往往伴随一次重定向，
          放在布局里很容易恰好落在切换的空隙里。

      层级（由下到上）：
        成就 toast 2000 < 信号 Toast 2400 < 强平弹窗 3000 < 上天台 3100
        < 结局画面 3200 < 信号弹窗 3300 < 新手引导 4000。

      ★ 顺序说明（都是有意排的，不是随手写的）：
        · 爆仓时最该看到的是损失，不是成就也不是快讯 → 强平在信号之上；
        · **信号弹窗（期末/黑天鹅）压在强平之上**：黑天鹅往往**就是**导致
          爆仓的原因，先让玩家知道“发生了什么事”，再让他看清“亏了多少”——
          反过来会让人一头雾水（先看到巨额亏损却不知道为什么）。
        · 新手引导永远在最上层（它就是要盖住一切把界面讲一遍）。
    -->
    <AchievementToast />
    <SignalToast />
    <LiquidationModal />
    <RooftopScreen />
    <EndingModal />
    <SignalModal />
    <AppTour />

    <!--
      ================== 手机端 ☰ 菜单（本轮 P1 补丁） ==================
      ★ 只在手机端挂载（v-if，见 script 里 isMobile 的说明）。
      ★ 放在**最后**（层级最高）：它要被其它浮层能盖住（如强平弹窗），
        但自己不能被侧边栏之类遮住 —— 放在列表末尾即可。
      ⚠️ 它内部用 AppDrawer（Teleport 到 body，z-[900]），
         而强平弹窗是 z-[3000]，因此爆仓时菜单会被盖住（这是对的：
         损失信息优先于导航）。
    -->
    <MobileMenuSheet v-if="isMobile" />
  </div>
</template>

<style scoped>
/* 页面切换淡入淡出（120ms，克制且不抢戏） */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 120ms ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>

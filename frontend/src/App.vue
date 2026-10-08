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
import LiquidationModal from '@/components/Liquidation/LiquidationModal.vue'
import RooftopScreen from '@/components/Rooftop/RooftopScreen.vue'
import { setSessionExpiredHandler } from '@/utils/request'
import { useGameStore, useSymbolStore, useThemeStore, useUserStore } from '@/stores'

const route = useRoute()
const themeStore = useThemeStore()
const userStore = useUserStore()
const gameStore = useGameStore()
const symbolStore = useSymbolStore()

/**
 * 布局模式。
 * meta.layout === 'blank' 时隐藏顶栏/页脚/滚动条 —— 用于登录页与「上天台」全屏画面
 * （UI 文档 6.6 要求上天台是全屏黑，不能有导航栏）。
 */
const isBlankLayout = computed(() => route.meta.layout === 'blank')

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
// 登录态 → WS 连接生命周期
// ---------------------------------------------------------------------------
/**
 * 登录后自动连接，登出后立即断开。
 *
 * 为什么要立刻断开：连接是带令牌建立的，登出后若不关闭，
 * 连接会继续保持「已认证状态」——在共用设备的教室里这属于串号风险。
 */
watch(
  () => userStore.isLoggedIn,
  (loggedIn) => {
    if (loggedIn) {
      gameStore.connect()
    } else {
      gameStore.disconnect()
      gameStore.reset()
      // 持仓/订单/规则是**上一个账号的私有数据**，一并清掉。
      // game.reset() 内部已经调了 position().reset()，这里不重复调用
      // （重复调用无害但多余，保持单一入口更清楚）。
    }
  },
  { immediate: true },
)

// ---------------------------------------------------------------------------
// 会话失效处理
// ---------------------------------------------------------------------------
onMounted(() => {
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
      层级（由下到上）：成就 toast 2000 < 强平弹窗 3000 < 上天台 3100。
      顺序刻意如此：爆仓时最该看到的是损失，不是成就。
    -->
    <AchievementToast />
    <LiquidationModal />
    <RooftopScreen />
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

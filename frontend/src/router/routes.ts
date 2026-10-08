/**
 * 文件路径: frontend/src/router/routes.ts
 * 用途: 路由表定义。
 *
 * 设计说明
 * ------------------------------------------------------------------
 * 【为什么本步只注册两条路由】
 *   前端要「完整可运行」，注册的每个路由都必须指向**真实存在的组件**。
 *   脚手架里已有 Auth / Game / Channel / Director / Admin 等页面的空文件，
 *   但它们目前是 0 字节 —— 空 .vue 编译后没有模板，运行时会告警
 *   「Component is missing template or render function」，页面一片空白。
 *   与其把一堆空页面挂上去让人以为「点了没反应」，不如只挂已实现的页面，
 *   并把后续路由以注释形式列在下方（下面那段就是下一步的施工图）。
 *
 * 【meta 约定】
 *   requiresAuth  需要登录（由 router/guards.ts 检查）
 *   title         页面标题（写进 document.title，方便拍摄时看清是哪个页面）
 *   layout        'blank' 表示不带顶栏/页脚（登陆页、上天台全屏画面用）
 *   roles         允许访问的角色（后续导演控制台/后台用）
 */

import type { RouteRecordRaw } from 'vue-router'

export const routes: RouteRecordRaw[] = [
  // -------------------------------------------------------------------------
  // 认证（layout: 'blank' → 全屏无顶栏/页脚，但页面内自带免责声明）
  // -------------------------------------------------------------------------
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/Auth/Login.vue'),
    meta: { title: '登录', layout: 'blank' },
  },
  {
    path: '/register',
    name: 'register',
    component: () => import('@/views/Auth/Register.vue'),
    meta: { title: '注册', layout: 'blank' },
  },

  // -------------------------------------------------------------------------
  // 首页：Mode A 交易主界面（当前为骨架，具备真实行情）
  // -------------------------------------------------------------------------
  {
    path: '/',
    name: 'home',
    component: () => import('@/views/Home.vue'),
    meta: { title: '交易大厅', layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // 404：必须放在最后（pathMatch 是通配）
  // -------------------------------------------------------------------------
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFound.vue'),
    meta: { title: '页面不存在', layout: 'default' },
  },
]

/**
 * 下一步的施工图（组件已在脚手架中就位，落地时取消注释并填内容即可）。
 *
 * ⚠️ 提前列出是为了让「还缺什么」一目了然，**不要**直接取消注释 ——
 *    那些 .vue 目前是空文件，挂上去会渲染空白页。
 *
 * Mode A 游戏内（均需登录）：
 *   { path: '/game/trade',        name: 'game-trade',        component: () => import('@/views/Game/GameTrade.vue'),        meta: { title: '交易', requiresAuth: true } },
 *   { path: '/game/positions',    name: 'game-positions',    component: () => import('@/views/Game/GamePositions.vue'),    meta: { title: '持仓', requiresAuth: true } },
 *   { path: '/game/leaderboard',  name: 'game-leaderboard',  component: () => import('@/views/Game/GameLeaderboard.vue'),  meta: { title: '排行榜', requiresAuth: true } },
 *   { path: '/game/achievements', name: 'game-achievements', component: () => import('@/views/Game/GameAchievements.vue'), meta: { title: '成就', requiresAuth: true } },
 *
 * 个人中心（components/Auth/Profile 还是空文件，等有内容再加）：
 *   { path: '/profile', name: 'profile', component: () => import('@/views/Auth/Profile.vue'), meta: { title: '个人中心', requiresAuth: true } },
 *
 * 广播频道（Mode B / C）：
 *   { path: '/channel/join',        name: 'channel-join',        component: () => import('@/views/Channel/ChannelJoin.vue'),        meta: { title: '加入频道', requiresAuth: true } },
 *   { path: '/channel/:id/play',    name: 'channel-play',        component: () => import('@/views/Channel/ChannelPlay.vue'),        meta: { title: '频道交易', requiresAuth: true } },
 *   { path: '/channel/:id/news',    name: 'channel-news',        component: () => import('@/views/Channel/ChannelNews.vue'),        meta: { title: '频道新闻', requiresAuth: true } },
 *   { path: '/channel/:id/ranking', name: 'channel-leaderboard', component: () => import('@/views/Channel/ChannelLeaderboard.vue'), meta: { title: '频道排行', requiresAuth: true } },
 *
 * 导演控制台（roles: ['director', 'super_director']）：
 *   /director/login、/director/home、/director/:id/channel、/director/:id/price、
 *   /director/:id/events、/director/:id/players、/director/:id/script、/director/:id/settings
 *
 * 超级导演后台（roles: ['super_director']）：
 *   /admin
 */

// ===========================================================================
// vue-router 的 meta 类型增强
// ===========================================================================
// 不加这段的话，`route.meta.requiresAuth` 是 unknown 类型，守卫里每次都要断言。
declare module 'vue-router' {
  interface RouteMeta {
    /** 是否需要登录 */
    requiresAuth?: boolean
    /** 页面标题 */
    title?: string
    /** 布局：default 带顶栏/页脚；blank 为全屏（登录、上天台） */
    layout?: 'default' | 'blank'
    /** 允许访问的角色；不填表示所有登录用户 */
    roles?: string[]
  }
}

/**
 * 文件路径: frontend/src/router/routes.ts
 * 用途: 路由表定义。
 *
 * 设计说明
 * ------------------------------------------------------------------
 * 【为什么每个路由都必须指向真实存在的组件】
 *   前端要「完整可运行」，注册的每个路由都必须指向**真实存在的组件**。
 *   空 .vue（0 字节）编译后没有模板，运行时会告警
 *   「Component is missing template or render function」，页面一片空白。
 *   因此本项目只挂**已实现**的页面：早期只注册了极少数几条，
 *   随功能落地再逐条把「施工图」里的注释变成真实路由（现已基本登记完毕）。
 *   ✅ 截至本轮，src/views/ 下已无 0 字节空壳文件（最后一个 GameView.vue 已删除）。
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
  // 首页：Mode A 交易主界面（三栏布局：行情 / K 线 / 下单，含实时行情）
  // -------------------------------------------------------------------------
  {
    path: '/',
    name: 'home',
    component: () => import('@/views/Home.vue'),
    meta: { title: '交易大厅', layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // Mode A 游戏内（均需登录）
  //
  // 为什么现在可以注册了：这四个页面以前是 0 字节的空文件，
  // 挂上去会渲染空白并告警「Component is missing template or render function」。
  // 本轮已实现，因此从下面的「施工图」移到真实路由表。
  // -------------------------------------------------------------------------
  {
    path: '/game/trade',
    name: 'game-trade',
    component: () => import('@/views/Game/GameTrade.vue'),
    meta: { title: '交易', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/game/positions',
    name: 'game-positions',
    component: () => import('@/views/Game/GamePositions.vue'),
    meta: { title: '持仓与账目', requiresAuth: true, layout: 'default' },
  },
  {
    // ⚠️ 排行榜**不需要登录**（后端用 OptionalUser）。
    //    校园大屏/旁观场景要能直接看榜，因此刻意**不加** requiresAuth。
    //    未登录时后端不返回 me（自己的名次），页面上会有提示。
    path: '/game/leaderboard',
    name: 'game-leaderboard',
    component: () => import('@/views/Game/GameLeaderboard.vue'),
    meta: { title: '排行榜', layout: 'default' },
  },
  {
    path: '/game/achievements',
    name: 'game-achievements',
    component: () => import('@/views/Game/GameAchievements.vue'),
    meta: { title: '成就', requiresAuth: true, layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // AI 量化策略（2026-10-16）
  //
  // ★ 三个页面**都要登录**：策略是「我的」资产（池子里的钱、我的策略实例），
  //   未登录时它们全部为空，而空白页很容易被当成 bug。
  //
  // ★ 为什么配置页用 query（?code=）而不是路径参数：
  //   配置页在**创建之前**就存在，那时还没有 strategy_id；
  //   用 code 也符合直觉——地址里看到的就是玩家在买哪个策略。
  //   面板页反过来，用的是路径参数 /strategy/:id（有实体 ID，可分享/回退）。
  //
  // ⚠️ /strategy/:id/config 这个路径**不用**，要求原文写的
  //   “/strategy/:id/config”与它自己的流程矛盾（创建前没有 id）。
  //   已改成 /strategy/config?code=xxx，并在交付说明里如实报告。
  // -------------------------------------------------------------------------
  {
    path: '/strategy',
    name: 'strategy',
    component: () => import('@/views/Strategy/StrategyMarket.vue'),
    meta: { title: 'AI 策略', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/strategy/config',
    name: 'strategy-config',
    component: () => import('@/views/Strategy/StrategyConfig.vue'),
    meta: { title: '策略配置', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/strategy/:id(\\d+)',
    name: 'strategy-panel',
    component: () => import('@/views/Strategy/StrategyPanel.vue'),
    meta: { title: '策略面板', requiresAuth: true, layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // 个人中心（需登录）
  //
  // ★ 路径放在 /profile 而不是 /game/profile：
  //   它属于**账号层**（改密码、导出数据、重置账号），不是游戏内页面。
  //   与 /director/apply 同一层级的考虑：按语义分组，不按菜单位置分组。
  // ⚠️ requiresAuth 必须为 true：页面内容全是「我的」数据，
  //   未登录时会一片空白（而不是报错），很容易被当成 bug。
  // -------------------------------------------------------------------------
  {
    path: '/profile',
    name: 'profile',
    component: () => import('@/views/Auth/Profile.vue'),
    meta: { title: '个人中心', requiresAuth: true, layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // 帮助页
  //
  // ★ 为什么 requiresAuth **为 false**（与其他需要登录的页面不同）：
  //   帮助页是「规则说明书」，最需要它的人恰恰是刚注册、还没搞懂怎么下单的新人。
  //   把它锁在登录后，就会出现「看不懂 → 又不敢乱点 → 退出」的环路。
  //   页面内容全是静态规则文字，不泄露任何账号数据，公开无风险。
  // ⚠️ 但它仍然放在 default 布局（带顶栏与页脚）—— 页脚承载免责声明。
  // -------------------------------------------------------------------------
  {
    path: '/help',
    name: 'help',
    component: () => import('@/views/Help/HelpView.vue'),
    meta: { title: '帮助', layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // 广播频道（Mode B / C）
  //
  // ★ 为什么 /channel/:id/leaderboard 与 /channel/:id/news 也是
  //   `channel-play` 的子视图（而不是独立顶级页）：
  //   它们的入口都在频道页内部（底部排行榜「查看完整排行」、新闻入口），
  //   且加载后**必须保持频道 WS 连接**（排行榜每 5 秒靠 player_update 刷新、
  //   新闻靠 WS 推新）。若做成独立顶级页，跳过去会卸载频道页 → 连接被断
  //   → 回来要重连、K 线重新累积，体验割裂且浪费。
  // -------------------------------------------------------------------------
  {
    path: '/channel/join',
    name: 'channel-join',
    component: () => import('@/views/Channel/ChannelJoin.vue'),
    meta: { title: '加入频道', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/channel/:id/play',
    name: 'channel-play',
    component: () => import('@/views/Channel/ChannelPlay.vue'),
    meta: { title: '频道交易', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/channel/:id/leaderboard',
    name: 'channel-leaderboard',
    component: () => import('@/views/Channel/ChannelLeaderboard.vue'),
    meta: { title: '频道排行', requiresAuth: true, layout: 'default' },
  },
  {
    path: '/channel/:id/news',
    name: 'channel-news',
    component: () => import('@/views/Channel/ChannelNews.vue'),
    meta: { title: '频道新闻', requiresAuth: true, layout: 'default' },
  },

  // -------------------------------------------------------------------------
  // 导演控制台（仅有导演/超管身份可进）
  //
  // ⚠️ 导演控制台虽然内容偏全屏，但最终仍采用 layout: 'default'（带顶栏/侧边栏）——
  //    这样导演可以直接切回交易大厅。控制台功能现已完成，此布局即为最终形态
  //    （不再另做独立的全屏化外壳）。
  // -------------------------------------------------------------------------
  {
    path: '/director',
    name: 'director-home',
    component: () => import('@/views/Director/DirectorHome.vue'),
    meta: {
      title: '导演控制台',
      requiresAuth: true,
      layout: 'default',
      roles: ['director', 'super_director'],
    },
  },
  {
    path: '/director/:id/channel',
    name: 'director-channel',
    component: () => import('@/views/Director/DirectorChannel.vue'),
    meta: {
      title: '频道控制台',
      requiresAuth: true,
      layout: 'default',
      roles: ['director', 'super_director'],
    },
  },

  // -------------------------------------------------------------------------
  // 超级导演后台（仅 super_director）
  //
  // ⚠️ 路由守卫（guards.ts 的角色校验）会拦下非超管 ——
  //    但组件内部**仍然**再判一次角色（AdminPanel.vue 开头），原因是：
  //    直接敲 /admin 时守卫要先 `await restore()` 拿用户信息（异步），
  //    理论上存在极短的未判定窗口。多一道判断的成本极低，
  //    而「非超管看到管理界面」是不可接受的。
  // -------------------------------------------------------------------------
  {
    path: '/admin',
    name: 'admin',
    component: () => import('@/views/Admin/AdminPanel.vue'),
    meta: {
      title: '超级导演后台',
      requiresAuth: true,
      layout: 'default',
      roles: ['super_director'],
    },
  },

  // -------------------------------------------------------------------------
  // 申请成为导演（**公开页面**：申请人还没有账号）
  //
  // ⚠️ `requiresAuth: false` 是必须的：申请人此时没有账号，
  //    而提交的是「未来的账号名 + 密码」（账号要审批通过才创建）。
  //    若加 requiresAuth，这个页面将被守卫跳到登录页，功能直接不可用。
  // -------------------------------------------------------------------------
  {
    path: '/director/apply',
    name: 'director-apply',
    component: () => import('@/views/Auth/DirectorApply.vue'),
    meta: { title: '申请成为导演', layout: 'blank' },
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
 * 施工图状态（已基本登记完毕）。
 *
 * ⚠️ 早期这里以注释形式列出「还没做的路由」，是脚手架阶段的过渡产物。
 *    现在绝大多数页面都已实现并登记为真实路由，仅剩下面明确的缺口。
 *
 * 已完成（原先列在本施工图里，现已登记为真实路由，见上方对应区块）：
 *   · 个人中心       /profile —— views/Auth/Profile.vue（已实现）
 *   · 超级导演后台   /admin   —— views/Admin/AdminPanel.vue（已实现）
 *   · 频道 / 导演路由           —— 见上方各自区块
 *
 * ⚠️ 导演控制台采用「单页 + 组件」结构（见上方 director-channel）：
 *   views/Director/DirectorChannel.vue 单个页面 + components/Director/* 子组件，
 *   已完整覆盖价格控制 / 事件 / 玩家 / 剧本 / 设置等全部功能。
 *   原计划的六个子页 DirectorPriceControl / DirectorEvents / DirectorPlayers /
 *   DirectorScript / DirectorSettings / DirectorLogin 已确认**不再需要**，
 *   对应的 0 字节空壳文件已删除，无需再建。
 *
 * ✅ 空壳清理已收尾：原 views/Game/GameView.vue（0 字节、从未实现、从未注册路由）
 *   已删除。Mode A 的实际入口是 `/`（views/Home.vue）。
 *   至此 src/views/ 下不再有任何 0 字节 .vue 文件。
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

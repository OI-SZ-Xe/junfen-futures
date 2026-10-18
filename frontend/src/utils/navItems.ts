/**
 * 文件路径: frontend/src/utils/navItems.ts
 * 用途: **导航项的单一真源** —— 桌面侧边栏（AppSidebar）与手机端菜单（MobileMenuSheet）共用。
 *
 * ★★ 为什么要抽出来（本轮 P1 补丁的直接原因）
 *   手机端此前只有底部 5 个 Tab，**排行榜 / 成就 / 个人中心 / 加入频道 / 帮助 /
 *   导演控制台 / 超级后台全部没有入口** —— 玩家在手机上根本到不了这些页面。
 *   补法是加一个 ☰ 菜单，而这些入口的**标签、图标、路由名、权限条件**必须与
 *   桌面侧边栏**完全一致**。
 *
 *   若各写一份，必然漂移：改了侧边栏的文案/路由名，手机菜单还是旧的，
 *   而这种漂移**不报错**（两个入口都"能用"，只是不一致）。
 *   因此抽成本模块 —— 一处定义，两处消费。
 *
 * ⚠️ 这是一次**纯数据抽取**：AppSidebar 的渲染结果逐字不变
 *    （标签 / 图标 / 顺序 / 高亮规则 / 权限条件全部保持）。
 *    本轮测试里有一条断言专门守住这一点（PC 侧边栏的入口集合不变）。
 */

import { CHANNEL_SWITCH_QUERY, CHANNEL_SWITCH_QUERY_ON } from '@/utils/constants'

/** 导航项 */
export interface NavItem {
  /** 路由名（router-link 用 `{ name }` 跳转，不用路径字符串 —— 路径改动不会漏改） */
  name: string
  label: string
  icon: string
  /**
   * 用于判定高亮的路径前缀。
   * 空字符串 = **不高亮**（用于「入口类」项，如「加入其它频道」——
   * 它不该在停留于本页时说自己“是当前页面”）。
   */
  match: string
  /** 路由参数（如 channel-play 需要 id） */
  params?: Record<string, string>
  /** 查询参数（如「加入其它频道」需要 ?switch=1） */
  query?: Record<string, string>
  /** 次要信息（如频道名），显示在标签右侧 */
  badge?: string
  /**
   * 新手引导的高亮属性（`data-tour` 的值）—— **仅桌面侧边栏**。
   *
   * ★ 为什么写成数据字段而不在模板里按名字分支：
   *   引导的 target 选择器必须与导航项的**同一个真源**里定义，
   *   否则“改了路由名而忘了改引导选择器”会让那一步静默跳过
   *   （“找不到目标就跳过”是引导的既定行为，**不会报错**）。
   */
  tour?: string
  /** 手机端菜单里用的 data-tour（不传则沿用 tour） */
  mobileTour?: string
  /**
   * 在**手机端 ☰ 菜单**里隐藏（桌面侧边栏仍然显示）。
   *
   * ★ 唯一的用处：交易大厅与持仓在手机端由**底部导航**承担
   *   （「图表」= 回大厅、底部「持仓」= 抽屉），菜单里再来一条是冗余 ——
   *   而冗余的导航在窄屏上会挤占空间，且让玩家疑惑"这两个是不是不一样"。
   * ⚠️ 这是**展示层**的取舍，不是权限：桌面端该看到的一条不少。
   */
  hideInMobileMenu?: boolean
}

/**
 * 主导航（最后一顶是**动态**的频道入口）。
 *
 * ★ 频道入口用 `buildChannelNavItem()` 生成 —— 它依赖运行时状态（是否在频道内），
 *   因此不能写成静态数组。
 */
export const MAIN_NAV_ITEMS: NavItem[] = [
  // 交易大厅 / 持仓：手机端由底部导航承担（见 hideInMobileMenu 的说明）
  { name: 'home', label: '交易大厅', icon: '📈', match: '/', hideInMobileMenu: true },
  {
    name: 'game-positions',
    label: '持仓与账目',
    icon: '💼',
    match: '/game/positions',
    hideInMobileMenu: true,
  },
  { name: 'game-leaderboard', label: '排行榜', icon: '🏅', match: '/game/leaderboard' },
  { name: 'game-achievements', label: '成就', icon: '🏆', match: '/game/achievements' },
  // ★ AI 量化策略（2026-10-16）。
  //   PC 与手机用**不同**的 data-tour：两套引导是分别播放的（侧边栏 vs ☰ 菜单），
  //   共用同一个值会让其中一个的“找不到目标就跳过”判定把另一步顶掉。
  {
    name: 'strategy',
    label: 'AI 策略',
    icon: '🤖',
    match: '/strategy',
    tour: 'strategy-entry',
    mobileTour: 'm-strategy-entry',
  },
]

/**
 * 频道导航项（**动态**）。
 *
 * ★ 两种情况必须分开：
 *   在频道内 → 「返回当前频道」，指向 channel-play（并把频道名当作 badge）
 *   不在频道 → 「加入频道」，指向输入邀请码页
 *
 * ★ match 为什么写成 `/channel/5/` 而不是 `/channel/5`：
 *   否则频道 5 会命中频道 50（`'/channel/50/play'.startsWith('/channel/5')` 为真）。
 *   带上结尾斜杠后，`/channel/50/play` 不再匹配 `/channel/5/`。
 */
export function buildChannelNavItem(
  channel: { id: number; name: string } | null,
): NavItem {
  if (channel) {
    return {
      name: 'channel-play',
      params: { id: String(channel.id) },
      label: '返回当前频道',
      icon: '📡',
      match: `/channel/${channel.id}/`,
      badge: channel.name,
    }
  }
  return { name: 'channel-join', label: '加入频道', icon: '🎫', match: '/channel/join' }
}

/**
 * 「加入其它频道」入口（**仅在频道内时显示**）。
 *
 * ★ 为什么必须有它：
 *   加入页在「已在频道内」时会跳回当前频道（防止重复输码），
 *   而玩家确实需要能进入第二个频道 —— 带上 `?switch=1` 告诉那一页
 *   「这次是来换频道的，请把输入框给我」。
 *   `channel_members` 主键是 (channel_id, user_id)，**玩家可以属于多个频道**。
 */
export const CHANNEL_SWITCH_ITEM: NavItem = {
  name: 'channel-join',
  label: '加入其它频道',
  icon: '🔀',
  // 不高亮：它是一个动作入口，不是“当前所在页面”
  match: '',
  query: { [CHANNEL_SWITCH_QUERY]: CHANNEL_SWITCH_QUERY_ON },
}

/**
 * 账号类导航（所有登录用户可见）。
 *
 * ⚠️ 与主导航分开一组：这一组是「账号层」而不是「游戏内」（改密码、导出数据、重置）。
 *    混在一起会让「个人中心」看起来跟「持仓」同级 ——
 *    而它实际上是一个很少进、但进去就要办事的页面。
 */
export const ACCOUNT_NAV_ITEMS: NavItem[] = [
  { name: 'profile', label: '个人中心', icon: '👤', match: '/profile' },
]

/**
 * 导演专属导航（仅导演/超管可见）。
 *
 * ⚠️ 前端藏起来只是「不让玩家看到无用的入口」，**不是权限**：
 *    真正的权限在后端（/api/channel/create 校验角色）与路由守卫（meta.roles）两处。
 */
export const DIRECTOR_NAV_ITEMS: NavItem[] = [
  { name: 'director-home', label: '导演控制台', icon: '🎬', match: '/director' },
]

/**
 * 超级导演专属导航（仅超管可见）。
 *
 * ⚠️ 与导演导航分开，因为**权限要求不同**：
 *    `/director` → roles: ['director', 'super_director']
 *    `/admin`    → roles: ['super_director']
 * 导演**不能**进后台（后台能封禁任意账号、审批导演申请）。
 * 若合成一组，普通导演会看到一个点进去就被守卫退回首页的入口。
 */
export const SUPER_DIRECTOR_NAV_ITEMS: NavItem[] = [
  { name: 'admin', label: '超级后台', icon: '🛡️', match: '/admin' },
]

/**
 * 帮助导航（所有登录用户可见）。
 *
 * ★ 为什么单独一组、且在**最下面**：
 *   它不是「游戏内」也不是「账号层」，而是**说明书**。
 *   放最下面既不会干扰日常操作的视觉动线，又总能在需要时找到。
 *
 * ⚠️ 与 /help 路由的 requiresAuth=false 不矛盾：
 *   侧边栏只在登录后才显示，但路由本身是公开的。
 */
export const HELP_NAV_ITEMS: NavItem[] = [
  { name: 'help', label: '帮助', icon: '❓', match: '/help' },
]

/**
 * ★★ 手机端 ☰ 菜单的**置顶项**：「返回交易大厅」（docs/08 A212）
 *
 * 【为什么必须是单独一项，而不能靠底部导航的「行情」Tab】
 *   实测（诊断结论）：底部导航 `MobileBottomNav` 只在 `views/Home.vue` 与
 *   `views/Channel/ChannelPlay.vue` 的模板里渲染，**不在根布局里** ——
 *   也就是说在 /game/leaderboard、/game/achievements、/profile、/help、
 *   /director、/admin 这些页面上，底部导航**压根不存在**，自然也没有「行情」Tab。
 *   因此“让行情 Tab 任何页面都可用”意味着把该组件提升到全局布局，
 *   而它的 `select` 事件语义是「开关**本页**的抽屉」（抽屉状态属于页面）——
 *   提升会引入全局/页面两份状态，改动面大且破坏现有设计。
 *   → 选**置顶项**方案（最小改动、与现有导航完全一致的路由名跳转）。
 *
 * 【为什么不在 MAIN_NAV_ITEMS 里把「交易大厅」的 hideInMobileMenu 去掉】
 *   那样虽然也能回去，但会把它混进主导航列表的中间（在「排行榜」上方），
 *   不再是一个“退路”入口；且 MAIN_NAV_ITEMS 是与桌面侧边栏共用的，
 *   在那边多加一个语义不同的项会弄乱侧边栏。
 *
 * ⚠️ `match: '/'` 与 `isNavItemActive` 的精确匹配规则一致：
 *    只有在**正好在交易大厅**时才高亮（否则 `startsWith('/')` 会让所有页面都高亮）。
 */
export const MOBILE_HOME_ITEM: NavItem = {
  name: 'home',
  label: '返回交易大厅',
  icon: '🏠',
  match: '/',
}

/**
 * 判断某个导航项是否处于「当前页面」。
 *
 * ★ match 为空 = 纯入口项（如「加入其它频道」），不高亮任何页面。
 * ★ 交易大厅用**精确匹配**，否则所有路径都会命中 '/'。
 * ★ 其余用 startsWith：将来 `/game/positions/:id` 这类子路由也会正确高亮父项。
 */
export function isNavItemActive(item: NavItem, path: string): boolean {
  if (!item.match) return false
  if (item.match === '/') return path === '/'
  return path.startsWith(item.match)
}

/** 手机端 ☰ 菜单要展示的项（过滤掉由底部导航承担的） */
export function mobileMenuItem(item: NavItem): boolean {
  return item.hideInMobileMenu !== true
}

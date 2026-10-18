/**
 * 文件路径: frontend/src/stores/index.ts
 * 用途: Pinia store 的统一出口。
 *
 * 说明
 * ------------------------------------------------------------------
 *   只导出**已实现**的 store（theme / user / game / symbol / market / position / loan /
 *   achievement / channel / director / admin / ending / tour）。
 *   ⚠️ 未落地的 store **不导出** —— 见文件尾说明。
 *
 *   为什么：`export * from './market'` 对空文件是合法的（编译能过），
 *   但会给人「这个 store 已经可用」的假象，用到时才发现没有任何导出，
 *   而报错位置指向 import 处、不指向定义处。等对应模块落地时在这里补一行即可。
 *
 *   附带好处：本文件相当于一份「哪些业务状态已就绪」的实时清单。
 */

export { useThemeStore } from './theme'
export type { ResolvedTheme, ThemeMode } from './theme'

export { useUserStore } from './user'

export { useGameStore } from './game'
export type {
  AchievementNotice,
  ActiveEvent,
  LiquidationNotice,
  NewsItem,
} from './game'

// 品种表（/api/symbols 的响应式封装，含缓存与兜底）
export { useSymbolStore } from './symbol'

// 行情（K 线历史缓存 + 实时分桶 + 客户端聚合兜底）
export { useMarketStore } from './market'
export { aggregateBars, type KLineStatus } from './market'

// 持仓与订单（含交易规则 / 杠杆上限）
export { usePositionStore } from './position'
export type { LiquidationEvent } from './position'

// 贷款（含大额到期倒计时）
export { useLoanStore } from './loan'

// 成就（含**唯一的** toast 队列，见 stores/achievement.ts 文件头）
export { useAchievementStore } from './achievement'
export type { AchievementToastItem } from './achievement'

// 频道（Mode B / C：频道信息 + 玩家 + 新闻 + **频道 WS 连接**）
// 它同时负责「全局行情源的让出/交还」，见 stores/channel.ts 文件头说明。
export { useChannelStore } from './channel'
export type { ChannelNewsItem } from './channel'

// 导演控制台（价格 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态 / 踢人 / 日志）
// ★ 它持有「敏感操作密码窗口」（10 分钟、内存态），见 stores/director.ts 文件头。
export { useDirectorStore, PASSWORD_WINDOW_MS } from './director'

// 超级导演后台（导演申请审批 / 用户管理 / 审计日志 / 频道总览）
// ⚠️ 它的用户列表**状态筛选是前端筛选**，局限见 stores/admin.ts 文件头。
export { useAdminStore } from './admin'
export type { UserStatusFilter } from './admin'

// 本轮结局（结局画面：留在实验 / 去布吉 / 上天台）
// ★ 结局由**后端**判定（GET /api/account/outcome），本 store 只负责展示与重置入口。
export { useEndingStore } from './ending'

// 新手引导（首登自动开始；侧边栏/帮助页可重播）
export { useTourStore } from './tour'

// AI 量化策略（策略市场 / 解锁 / 创建 / 入金出金 / 状态流转）
// ★ 密码只作为参数传入、**不存 state**（Pinia devtools 会完整打印 state）。
export { useStrategyStore } from './strategy'

// 信号通知（新闻按信号强度分级：Toast / 全屏弹窗）
// ★ 它是 news 消息的**唯一消费者** —— 别在其它地方再 watch 一次，
//   否则会出现「同一条弹两次」或「谁先注册谁先消费」的时序竞争（见 docs/08 F11）。
export { useSignalStore } from './signal'
export type { SignalLevel, SignalNotice, SignalSymbol } from './signal'

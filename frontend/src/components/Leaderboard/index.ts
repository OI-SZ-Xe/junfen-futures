/**
 * 文件路径: frontend/src/components/Leaderboard/index.ts
 * 用途: 排行榜组件的统一出口。
 */

export { default as Leaderboard } from './Leaderboard.vue'
export { default } from './Leaderboard.vue'

export type { LeaderboardEntry, Leaderboard as LeaderboardPayload } from '@/types/model'
export type { LeaderboardScope } from '@/api/leaderboard'
export { getLeaderboard } from '@/api/leaderboard'

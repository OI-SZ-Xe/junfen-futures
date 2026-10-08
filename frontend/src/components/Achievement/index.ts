/**
 * 文件路径: frontend/src/components/Achievement/index.ts
 * 用途: 成就组件的统一出口。
 */

export { default as AchievementList } from './AchievementList.vue'
export { default as AchievementToast } from './AchievementToast.vue'
export { default } from './AchievementList.vue'

export type { Achievement, AchievementList as AchievementListPayload, UnlockedAchievement } from '@/types/model'
export type { AchievementToastItem } from '@/stores/achievement'

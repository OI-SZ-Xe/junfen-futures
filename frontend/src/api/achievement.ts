/**
 * 文件路径: frontend/src/api/achievement.ts
 * 用途: 成就接口封装 —— 全部成就、已解锁成就。
 *
 * 对应后端：backend/app/api/achievement.py
 *   GET /api/achievement/list     → AchievementList
 *   GET /api/achievement/unlocked → UnlockedAchievement[]（注意是**裸数组**）
 *
 * ★ 三条必须知道的后端契约
 *
 *   1) **隐藏成就在未解锁时根本不会出现在 list 里**（不是「出现但 description 为空」）。
 *      后端只返回 `locked_hidden_count`（未解锁的隐藏成就**数量**），
 *      让前端显示「还有 N 个隐藏成就」的占位。因此 UI 不要试图去渲染「已隐藏但存在」的格子 ——
 *      那些数据前端永远拿不到。
 *      ⚠️ 也别把 locked_hidden_count 当成「有 N 个格子的详情可点」——
 *      后端不提供它们的内容，点了只能显示自己的编造文案。
 *
 *   2) **响应里没有 trigger**（触发条件）。这是后端刻意的设计：
 *      下发 trigger 会剧透玩梗成就，也可能让前端误把它当成规则来源。
 *      → 因此「怎么解锁」的说明**前端不许编**（编了就是假的）。界面上只说
 *      「未解锁」与「解锁时间」，不猜条件。
 *
 *   3) `unlocked` 返回的是**裸数组**（不是 {items:[...]}），因为后端
 *      `response_model=List[UnlockedAchievementOut]`。这一点与 list 不同，
 *      很容易顺手写成 `.items` 而拿到 undefined。
 */

import { request } from '@/utils/request'
import type { AchievementList, UnlockedAchievement } from '@/types/model'

/**
 * 成就列表（含解锁状态）。
 *
 * 返回 `items` / `total` / `unlocked_count` / `locked_hidden_count`。
 * `total` 是**可见**成就数（不含未解锁的隐藏成就）。
 */
export function getAchievements(): Promise<AchievementList> {
  return request.get<AchievementList>('/achievement/list', undefined, { _silent: true })
}

/**
 * 已解锁成就（按解锁时间倒序）。
 *
 * ⚠️ 后端返回的是**裸数组**，不是分页对象（见文件头说明 3）。
 */
export function getUnlockedAchievements(): Promise<UnlockedAchievement[]> {
  return request.get<UnlockedAchievement[]>('/achievement/unlocked', undefined, {
    _silent: true,
  })
}

/** 成就接口集合 */
export const achievementApi = {
  getAchievements,
  getUnlockedAchievements,
}

export default achievementApi

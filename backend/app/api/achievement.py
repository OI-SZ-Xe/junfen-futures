# 文件路径: backend/app/api/achievement.py
# 用途: 成就路由 —— 全部成就、已解锁成就。
#
# ⚠️ 当前状态：查询已实现，解锁判定未实现
# ------------------------------------------------------------------
# · GET /api/achievement/list     → 已实现（查询 achievements + 标注当前用户是否解锁）
# · GET /api/achievement/unlocked → 已实现（join user_achievements）
#
# 未实现的部分（等待 services/achievement.py 落地，见文件末尾 TODO 清单）：
#   成就的**解锁判定与发放**。也就是「什么时候给玩家点亮某个成就」。
#   那属于事件驱动逻辑，需要在平仓、爆仓、借款、重置等多个写路径里挂钩子，
#   不适合塞进读接口里 —— 因此这里不做，也不假装能做。
#
# 【隐藏成就的处理（已按设计文档实现）】
#   设计文档 5.2.12：hidden 表示「未解锁前不在列表中展示」。
#   因此 list 接口的过滤规则是：显示「所有非隐藏成就」+「自己已解锁的隐藏成就」。
#   注意不能反过来写成「隐藏且已解锁」，那样隐藏成就在解锁后才第一次出现，
#   玩家会以为自己触发了 bug。
#
# 【trigger 不下发】
#   成就的触发条件不下发给前端（理由见 schemas/achievement.py）：避免剧透 + 避免
#   前端把 trigger 当规则来源。因此响应里没有 trigger 字段。

from __future__ import annotations

import logging
from typing import List, Set

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession
from app.models.achievement import Achievement, UserAchievement
from app.schemas.achievement import (
    AchievementListResponse,
    AchievementOut,
    UnlockedAchievementOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/achievement", tags=["成就"])


# ===========================================================================
# 全部成就（标注解锁状态）
# ===========================================================================
@router.get(
    "/list",
    response_model=AchievementListResponse,
    summary="成就列表",
    description=(
        "返回成就定义并标注当前用户是否已解锁。"
        "未解锁的隐藏成就不会出现在列表中（只统计数量），避免剧透。"
    ),
)
async def list_achievements(
    user: CurrentUser,
    session: DbSession,
) -> AchievementListResponse:
    """成就列表。

    一次查询取全部成就 + 一次查询取自己的解锁记录，然后在内存里合并 ——
    比「每个成就查一次解锁状态」少 N-1 次往返。
    """
    achievements: List[Achievement] = list(
        (await session.execute(select(Achievement).order_by(Achievement.id.asc()))).scalars().all()
    )
    unlocked_rows = list(
        (
            await session.execute(
                select(UserAchievement).where(UserAchievement.user_id == user.id)
            )
        ).scalars().all()
    )
    unlocked_ids: Set[int] = {row.achievement_id for row in unlocked_rows}

    items: List[AchievementOut] = []
    locked_hidden = 0

    for achievement in achievements:
        is_unlocked = achievement.id in unlocked_ids
        # 未解锁的隐藏成就不展示，只计数（见文件头说明）
        if achievement.hidden and not is_unlocked:
            locked_hidden += 1
            continue
        items.append(
            AchievementOut(
                code=achievement.code,
                name=achievement.name,
                description=achievement.description,
                hidden=achievement.hidden,
                unlocked=is_unlocked,
            )
        )

    return AchievementListResponse(
        items=items,
        total=len(items),
        unlocked_count=len(unlocked_ids),
        locked_hidden_count=locked_hidden,
    )


# ===========================================================================
# 已解锁成就
# ===========================================================================
@router.get(
    "/unlocked",
    response_model=List[UnlockedAchievementOut],
    summary="已解锁成就",
    description="按解锁时间倒序返回当前用户已解锁的成就。",
)
async def list_unlocked(
    user: CurrentUser,
    session: DbSession,
) -> List[UnlockedAchievementOut]:
    """已解锁成就列表（含解锁时间，按时间倒序）。"""
    stmt = (
        select(UserAchievement, Achievement)
        .join(Achievement, Achievement.id == UserAchievement.achievement_id)
        .where(UserAchievement.user_id == user.id)
        .order_by(UserAchievement.unlocked_at.desc(), UserAchievement.achievement_id.desc())
    )
    rows = (await session.execute(stmt)).all()

    return [
        UnlockedAchievementOut(
            code=achievement.code,
            name=achievement.name,
            description=achievement.description,
            unlocked_at=link.unlocked_at,
        )
        for link, achievement in rows
    ]


# ===========================================================================
# TODO（实现 services/achievement.py 时落地）
# ---------------------------------------------------------------------------
# [ ] 成就定义灌库脚本：scripts/seed_data.py 从设计文档 5.3.2 导入全部成就
# [ ] unlock(session, user_id, code) —— 幂等解锁（复合主键天然防重复）
# [ ] check_after_settlement()  —— 平仓/爆仓后判定：liquidation、loss_pct、
#       win_streak、loss_streak、leverage_loss、stable_loss_10 等
# [ ] check_after_loan()        —— 借款/还款后判定：loan、loan_repay_within、
#       interest_over_principal
# [ ] check_after_reset()       —— 重置后判定：reset、reset_3_* 系列
# [ ] check_balance()           —— 余额触发：balance_double、balance_zero、negative
# [ ] rooftop 相关              —— liquidate 后由 liquidation.finalize_liquidation 挂钩
# [ ] 解锁后广播（WebSocket）+ 前端成就 toast
# ===========================================================================

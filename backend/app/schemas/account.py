# 文件路径: backend/app/schemas/account.py
# 用途: 账号重置（「重新开始」）的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么把明细也返回（清除持仓数 / 结清贷款数 / 免掉多少钱）】
#   「重新开始」是玩家情绪最强的时刻（刚上天台）。只回一句「已重置」
#   会让人不知道自己到底被清掉了什么。把这些数字都给出，
#   前端才能做出「你被免掉了 200,000 欠款，第 1 次重开」这种有交代的画面。
#
# 【balance_before 可能是负数】
#   重置的前提就是「资不抵债」，所以这个值通常是负的。
#   前端可以用它显示「你带着 -200,000 走上天台，现在一切归零」。
#   不要把它当作正数处理。

from __future__ import annotations

from typing import List

from pydantic import Field

from app.schemas.common import Money, OrmModel

__all__ = ["ResetUnlockedAchievement", "AccountResetResponse"]


class ResetUnlockedAchievement(OrmModel):
    """重置时顺带解锁的成就（成就系统对 reset 事件的产出）。"""

    code: str = Field(description="成就代码")
    name: str = Field(description="成就名称")
    description: str | None = Field(default=None, description="成就描述")


class AccountResetResponse(OrmModel):
    """账号重置结果（POST /api/account/reset）。"""

    user_id: int = Field(description="用户 ID")
    balance_before: Money = Field(
        description="重置前余额。⚠️ 通常为**负数**（重置的前提是资不抵债）"
    )
    balance_after: Money = Field(description="重置后余额（= 初始资金 100000）")
    reset_count: int = Field(description="这是第几次重置（累加后的值，供成就统计）")

    # ---- 清理明细（前端「你被清掉了什么」面板）----
    closed_positions: int = Field(description="被清除的未平仓持仓数")
    cancelled_orders: int = Field(description="被取消的挂单（限价单）数")
    cleared_loans: int = Field(description="被结清的贷款笔数")
    waived_debt: Money = Field(description="被免掉的欠款合计（本金 + 利息）")

    unlocked: List[ResetUnlockedAchievement] = Field(
        default_factory=list, description="本次解锁的成就（可空）"
    )

    message: str = Field(default="已重新开始", description="提示文案")

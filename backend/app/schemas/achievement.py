# 文件路径: backend/app/schemas/achievement.py
# 用途: 成就定义与已解锁成就的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【trigger 不下发给前端】
#   成就的触发条件是「服务端判定逻辑」，下发到前端只会有两个坏处：
#     1) 玩家可以直接看到解锁条件，玩梗成就会被提前剧透；
#     2) 前端可能误把它当成规则来源，与后端判定不一致时产生争议。
#   因此 AchievementOut 里**不含** trigger 字段。
#
# 【hidden 与已解锁的关系】
#   隐藏成就在未解锁时**不应该出现在列表里**（否则「隐藏」就没意义）。
#   过滤逻辑放在 API 层（见 api/achievement.py），schema 只如实返回 hidden 标记。

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import Field

from app.schemas.common import OrmModel

__all__ = ["AchievementOut", "UnlockedAchievementOut", "AchievementListResponse"]


class AchievementOut(OrmModel):
    """成就定义（含当前用户的解锁状态）。"""

    code: str = Field(description="成就代号（前端按 code 分支，不要依赖 name 文案）")
    name: str = Field(description="成就名称")
    description: Optional[str] = Field(default=None, description="成就描述（玩梗文案）")
    hidden: bool = Field(description="是否隐藏成就")
    unlocked: bool = Field(default=False, description="当前用户是否已解锁")


class UnlockedAchievementOut(OrmModel):
    """已解锁成就（含解锁时间）。"""

    code: str
    name: str
    description: Optional[str] = None
    unlocked_at: datetime = Field(description="解锁时间")


class AchievementListResponse(OrmModel):
    """成就列表 + 进度统计。"""

    items: List[AchievementOut] = Field(default_factory=list, description="成就列表")
    total: int = Field(description="可见成就总数（不含未解锁的隐藏成就）")
    unlocked_count: int = Field(description="已解锁数量")
    locked_hidden_count: int = Field(description="尚未解锁的隐藏成就数量（前端可显示「?」占位）")

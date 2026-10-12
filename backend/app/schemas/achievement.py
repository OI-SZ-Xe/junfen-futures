# 文件路径: backend/app/schemas/achievement.py
# 用途: 成就定义与已解锁成就的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【trigger 不下发给前端，但**下发翻译好的中文条件**（docs/08 A211，撤销 A58 旧裁定）】
#   旧裁定（A58）：连「解锁条件」文案都不给显示，理由是前端拿不到 trigger，
#   写出来只能是编的。新需求：玩家要看到「怎么操作得到了这个成就」。
#   现在的做法：**原始 trigger 仍然不下发**（它会把玩梗成就剧透光，也容易被前端
#   误当成规则来源），改为下发一个后端翻译好的人类可读字段 `condition_text`。
#     1) 文案只有后端一个真源（services/achievement_condition.py）；
#     2) 前端只做展示，不参与判定；
#     3) 未解锁的隐藏成就该字段为 None（前端显示「???」）。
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
    condition_text: Optional[str] = Field(
        default=None,
        description=(
            "解锁条件（后端翻译好的中文，如「第一次爆仓时解锁」）。"
            "未解锁的隐藏成就为 null —— 前端应显示「???」。"
            "⚠️ 原始 trigger **不下发**：下发翻译结果是为了只留一个文案真源。"
        ),
    )


class UnlockedAchievementOut(OrmModel):
    """已解锁成就（含解锁时间）。"""

    code: str
    name: str
    description: Optional[str] = None
    unlocked_at: datetime = Field(description="解锁时间")
    condition_text: Optional[str] = Field(
        default=None,
        description="解锁条件（后端翻译好的中文）。已解锁成就**必定**有值（含隐藏成就）",
    )


class AchievementListResponse(OrmModel):
    """成就列表 + 进度统计。"""

    items: List[AchievementOut] = Field(default_factory=list, description="成就列表")
    total: int = Field(description="可见成就总数（不含未解锁的隐藏成就）")
    unlocked_count: int = Field(description="已解锁数量")
    locked_hidden_count: int = Field(description="尚未解锁的隐藏成就数量（前端可显示「?」占位）")

# 文件路径: backend/app/schemas/leaderboard.py
# 用途: 排行榜响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【匿名玩家的显示名】
#   匿名玩家没有用户名，直接返回 null 会让前端显示空白。
#   因此额外提供 display_name：有用户名用用户名，否则「匿名玩家」。
#   ⚠️ 这里**不暴露**匿名玩家的任何标识信息（IP、存档指纹等），
#      只给一个统一的占位名，避免匿名性被排行榜击穿。
# 【自己是否上榜】
#   is_me 由服务层按当前登录用户标注，前端可高亮自己那一行，
#   不必再把 user_id 与本地用户比较（前端拿不到别人的 id 也没关系）。

from __future__ import annotations

from typing import List, Optional

from pydantic import Field

from app.models.base import UserRole
from app.schemas.common import Money, OrmModel

__all__ = ["LeaderboardEntry", "LeaderboardResponse"]


class LeaderboardEntry(OrmModel):
    """排行榜的一行。"""

    rank: int = Field(description="名次，从 1 开始")
    user_id: int = Field(description="用户 ID")
    username: Optional[str] = Field(default=None, description="登录名；匿名玩家为 null")
    display_name: str = Field(description="展示名（匿名玩家统一显示为「匿名玩家」）")
    role: UserRole = Field(description="角色")
    value: Money = Field(description="该项排行所依据的数值（余额 / 盈利）")
    is_me: bool = Field(default=False, description="是否为当前登录用户")


class LeaderboardResponse(OrmModel):
    """排行榜响应。"""

    scope: str = Field(description="排行维度：balance 资金 / profit 盈利")
    items: List[LeaderboardEntry] = Field(default_factory=list, description="榜单（按名次升序）")
    count: int = Field(description="本次返回人数")
    me: Optional[LeaderboardEntry] = Field(
        default=None, description="当前用户自己的名次；未上榜或未登录为 null"
    )
    updated_at_ms: Optional[int] = Field(default=None, description="统计时刻（epoch 毫秒）")

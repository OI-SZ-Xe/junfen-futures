# 文件路径: backend/app/schemas/user.py
# 用途: 用户相关的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【绝不出网的后端字段】
#   password_hash 一律不出现在任何响应模型里（UserPublic 里根本没有这个字段）。
#   这样即使某处误写 model_validate(user)，也不会泄露密码哈希。
#
# 【role 用枚举而不是 str】
#   模型层的 UserRole 是 (str, Enum)，若在 schema 里声明为 str，
#   pydantic 会用 str(UserRole.PLAYER) 得到 "UserRole.PLAYER"（错误的字符串）。
#   声明为枚举类型，pydantic 会序列化为其 value（"player"），这正是前端要的。
#   tests/test_api_auth.py 里有断言把这个行为钉住。

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import Field

from app.models.base import UserRole
from app.schemas.common import Money, OrmModel

__all__ = ["UserPublic", "UserSummary", "UserProfile"]


class UserPublic(OrmModel):
    """用户公开信息（其他玩家可见的部分）。"""

    id: int = Field(description="用户 ID")
    username: Optional[str] = Field(default=None, description="登录名；匿名玩家为 null")
    role: UserRole = Field(description="角色：player / director / super_director")
    email: Optional[str] = Field(default=None, description="邮箱，可选")
    balance: Money = Field(description="账户余额（虚拟币）")
    frozen: bool = Field(description="是否离线（断线超 30 秒由 WS 自动置位、重连即清；仅展示，不禁止交易）")
    created_at: datetime = Field(description="注册时间")


class UserProfile(UserPublic):
    """GET /api/auth/me 的返回：在公开信息之上叠加个人信息。"""

    last_login: Optional[datetime] = Field(default=None, description="最后登录时间")
    last_ip: Optional[str] = Field(default=None, description="最后登录 IP")
    reset_count: int = Field(description="账号重置次数（供成就系统统计）")

    # 统计起点：最近一次账号重置的时间；None = 从未重置。
    #
    # 为什么要下发给前端：
    #   重置后「盈利榜」会归零（后端按这一列过滤，见 services/leaderboard），
    #   而**盈利榜之外的同类展示也要一致** —— 最典型的是资金曲线：
    #   它由结算单推导（初始资金 + 累计净盈亏）。若不过滤，
    #   玩家会看到「盈利榜是 0、资金曲线却还在往上爬」这种自相矛盾的画面。
    #   结算单本身不能删（成就与战绩统计需要它），所以把这条**基准线**告诉前端，
    #   让前端自己筛出本轮结算 —— 与后端排行榜用同一个判据。
    stats_reset_at: Optional[datetime] = Field(
        default=None,
        description="统计起点（最近一次重置时间）；null = 从未重置。前端用它过滤「本轮」结算",
    )

    # 运营封禁标志（超级导演手动设置）。
    # ★ 只放在 UserProfile（本人视角）而不放在 UserPublic：
    #   「谁被封了」属于管理信息，不应在排行榜等公开接口上暴露给其他玩家。
    #   与 frozen 的区别：frozen 是断线自动冻结（重连即解），
    #   banned 需人工解封，前端提示文案也应不同。
    banned: bool = Field(default=False, description="是否被封禁（超级导演手动设置）")

    # 便捷标记，供前端决定是否显示「导演控制台」入口
    is_director: bool = Field(default=False, description="是否为导演或超级导演")
    is_super_director: bool = Field(default=False, description="是否为超级导演")
    is_anonymous: bool = Field(default=False, description="是否为匿名玩家")

    @classmethod
    def from_user(cls, user: object) -> "UserProfile":
        """从 ORM 用户对象构造，并补齐几个计算属性。

        这几个属性在模型上是 @property（不落库），model_validate 也能读到，
        但显式构造更直观，也避免依赖 from_attributes 的隐式行为。
        """
        profile = cls.model_validate(user)
        profile.is_director = bool(getattr(user, "is_director", False))
        profile.is_super_director = bool(getattr(user, "is_super_director", False))
        profile.is_anonymous = bool(getattr(user, "is_anonymous", False))
        return profile


class UserSummary(OrmModel):
    """排行榜等场景下的极简用户信息。"""

    id: int
    username: Optional[str] = None
    role: UserRole

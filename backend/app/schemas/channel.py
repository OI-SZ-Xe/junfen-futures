# 文件路径: backend/app/schemas/channel.py
# 用途: 频道的请求与响应模型（创建 / 加入 / 详情 / 玩家列表 / 离开）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么 initial_fund 允许为空】
#   设计文档 16.5 的请求体是 `{name, mode, initial_fund}`，但频道初始资金在
#   模型里有默认值（= 系统初始资金 100000）。若这里设成必填，前端每次创建都得
#   把「默认 100000」再传一遍；留成可选则由服务端填默认，前端可以省略。
#
# 【invite_code 的长度】
#   模型列是 VARCHAR(8)（照设计文档 DDL）。本次按用户要求生成 **6 位**邀请码，
#   6 位完全放得下，因此不需要迁移；若日后要加长到 8 位，也无需改列。
#   校验只做「非空 + 去空格 + 转大写」，具体存在性与状态由服务层判断
#   —— 邀请码是**业务键**，格式校验放得太严只会把「输错一位」报成参数错误，
#      反而不如让服务层回一个明确的「邀请码不存在」。
#
# 【不下发 invite_code 给玩家】
#   ChannelOut 里 invite_code 只在「创建者（导演）」视角返回；
#   玩家加入后拿到的是频道基本信息，不该再看到邀请码（否则可以转发给任意人）。
#   因此单独拆一个 ChannelPlayOut（玩家视角，无 invite_code）。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import Field, field_validator

from app.models.base import ChannelMemberRole, ChannelMode, ChannelStatus
from app.schemas.common import Money, OrmModel

__all__ = [
    "ChannelCreateRequest",
    "ChannelJoinRequest",
    "ChannelOut",
    "ChannelPlayOut",
    "ChannelPlayerOut",
    "ChannelPlayersResponse",
    "ChannelListResponse",
    "ChannelLeaveResponse",
]


# 邀请码长度（用户确认：6 位，大小写不敏感）
INVITE_CODE_LENGTH: int = 6


class ChannelCreateRequest(OrmModel):
    """POST /api/channel/create 请求体。"""

    name: str = Field(min_length=1, max_length=64, description="频道名称")
    mode: ChannelMode = Field(description="模式：B 半自动（导演控趋势）/ C 全手动")
    initial_fund: Optional[Decimal] = Field(
        default=None, gt=0, description="频道初始资金；不传则用系统默认 100000"
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("频道名称不能为空")
        return stripped

    @field_validator("mode")
    @classmethod
    def _reject_mode_a(cls, value: ChannelMode) -> ChannelMode:
        """Mode A 不能建频道。

        Mode A 是**全局开放式沙盒**（所有人共享一条行情、无需邀请码），
        它不是一个「频道」。若允许创建 Mode A 频道，就会出现
        「一个频道里的 Mode A 行情」与「全局 Mode A 行情」两个真相。
        """
        if value == ChannelMode.A:
            raise ValueError("Mode A 是全局沙盒，不需要创建频道（只支持 B / C）")
        return value


class ChannelJoinRequest(OrmModel):
    """POST /api/channel/join 请求体。"""

    invite_code: str = Field(
        min_length=1, max_length=8, description="邀请码（6 位，大小写不敏感）"
    )
    role: Optional[ChannelMemberRole] = Field(
        default=None,
        description=(
            "加入身份：trader 交易者（默认）/ spectator 观察者。"
            "设计文档 11.7 定义了两种角色：观察者只能看行情与排行榜、不能交易。"
        ),
    )

    @field_validator("invite_code")
    @classmethod
    def _normalize(cls, value: str) -> str:
        """去空格并转大写：邀请码大小写不敏感（用户确认规则）。

        统一转大写去匹配，意味着库里存的始终是大写，
        玩家输入 `ab12cd` / `AB12CD` / `AB 12CD` 都能进。
        """
        normalized = value.strip().upper().replace(" ", "").replace("-", "")
        if not normalized:
            raise ValueError("邀请码不能为空")
        return normalized


class ChannelOut(OrmModel):
    """频道信息（**导演视角**，含邀请码）。"""

    id: int
    name: str
    mode: ChannelMode
    status: ChannelStatus
    invite_code: str = Field(description="邀请码（仅导演可见）")
    director_id: Optional[int] = Field(default=None, description="导演用户 ID")
    initial_fund: Money = Field(description="频道初始资金")
    player_count: int = Field(default=0, description="已加入的玩家数")
    online_count: int = Field(default=0, description="当前在线玩家数（WS 连接数）")
    created_at: datetime
    ended_at: Optional[datetime] = None


class ChannelPlayOut(OrmModel):
    """频道信息（**玩家视角**，不含邀请码）。"""

    id: int
    name: str
    mode: ChannelMode
    status: ChannelStatus
    initial_fund: Money
    player_count: int = Field(default=0, description="已加入的玩家数")
    online_count: int = Field(default=0, description="当前在线玩家数")
    can_trade: bool = Field(description="当前是否允许交易（status=running）")
    member_role: Optional[ChannelMemberRole] = Field(
        default=None, description="我在本频道的角色；非成员为 null"
    )
    created_at: datetime
    ended_at: Optional[datetime] = None


class ChannelPlayerOut(OrmModel):
    """频道内的一个玩家（导演看的玩家列表）。"""

    user_id: int
    username: Optional[str] = None
    role: ChannelMemberRole = Field(description="trader 交易者 / spectator 观察者")
    balance: Money = Field(description="账户余额")
    equity: Money = Field(description="账户权益 = 余额 + 浮动盈亏")
    unrealized_pnl: Money = Field(description="未平仓浮动盈亏合计")
    margin_used: Money = Field(description="占用保证金合计")
    position_count: int = Field(description="未平仓持仓数")
    is_online: bool = Field(description="当前是否有 WebSocket 连接")
    frozen: bool = Field(description="是否离线（断线超 30 秒自动置位、重连即清；仅展示，不禁止交易）")
    joined_at: datetime


class ChannelPlayersResponse(OrmModel):
    """GET /api/channel/:id/players 的返回。"""
    channel_id: int
    players: List[ChannelPlayerOut] = Field(default_factory=list)
    total: int = Field(description="玩家总数（含离线）")
    online_count: int = Field(description="在线玩家数")


class ChannelAccountOut(OrmModel):
    """GET /api/channel/:id/my_account 的返回。

    = 当前用户在该频道钱包 + 该频道持仓汇总。

    ★★ 与 `/api/position/list`（大厅账户汇总）的关键区别：
      两个接口的字段名很像，但读的是**两个完全不同的钱包**（D3）：
        · /api/position/list       → users.balance + Mode A 持仓
        · /api/channel/{id}/my_account → channel_accounts.balance + 本频道持仓
      前端在频道页必须用后者；用前者会显示大厅的余额（而玩家明明在频道里）。
      `channel_id` 字段就是为了让前端能校验“这个数字确实是这个频道的”（防串）。
    """

    channel_id: int = Field(description="频道 ID（用于前端校验响应与当前频道一致）")
    balance: Money = Field(description="频道内可用余额（初始值 = 频道初始资金）")
    frozen: bool = Field(
        description="频道账户是否冻结（仅展示/会话状态，不禁止交易；当前无写入方）"
    )
    equity: Money = Field(description="频道内账户权益 = 频道余额 + 占用保证金 + 浮动盈亏")
    margin_used: Money = Field(description="本频道占用保证金合计")
    unrealized_pnl: Money = Field(description="本频道未平仓浮动盈亏合计")
    position_count: int = Field(description="本频道未平仓持仓数")
    margin_ratio: Optional[float] = Field(
        default=None,
        description="本频道保证金率；无持仓时为 null（后端把 Infinity 转成了 null）",
    )
    initial_fund: Money = Field(description="频道初始资金（参考值，用于展示“本场起点”）")


class ChannelListResponse(OrmModel):
    """GET /api/channel/mine 的返回（导演的全部频道 / 玩家所在的频道）。"""

    channels: List[ChannelOut] = Field(default_factory=list)
    total: int = 0


class ChannelLeaveResponse(OrmModel):
    """离开频道的返回。

    离开会把该玩家在**本频道**的持仓全部平掉（设计文档 11.5），
    因此需要告知前端平了几笔、盈亏多少 —— 否则玩家会以为钱凭空变了。
    """

    ok: bool = True
    channel_id: int
    closed_count: int = Field(description="被平掉的持仓笔数")
    total_pnl: Money = Field(description="平仓累计已实现盈亏")
    total_fee: Money = Field(description="平仓累计手续费")
    balance_after: Money = Field(description="平仓后余额")
    message: str = Field(default="")

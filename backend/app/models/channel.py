# 文件路径: backend/app/models/channel.py
# 用途: channels 表（频道）+ channel_members 表（频道成员）。
#
# 设计说明
# ------------------------------------------------------------------
# - 频道是 Mode B / Mode C 的广播单元：一个导演带若干玩家。
# - channel_members 使用**复合主键** (channel_id, user_id)：
#   同一个人在同一频道内只会有一条成员记录，天然防重复加入。
#   因此它**不继承** IdMixin（复合主键表没有单列自增 id）。
# - channel_members.role 只有 trader / spectator（设计文档 11.7），
#   导演身份记在 channels.director_id，不作为成员记录。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Numeric, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    INITIAL_BALANCE,
    Base,
    ChannelMemberRole,
    ChannelMode,
    ChannelStatus,
    CreatedAtMixin,
    IdMixin,
    string_enum,
)


class Channel(IdMixin, CreatedAtMixin, Base):
    """频道表（设计文档 5.2.2 / 11.1 频道模型）。"""

    __tablename__ = "channels"
    __table_args__ = {"comment": "频道表（Mode B / Mode C 广播单元）"}

    # 导演：删除导演账号时保留频道历史，故用 SET NULL 而不是 CASCADE
    director_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属导演用户 ID",
    )

    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="频道名称",
    )

    # A / B / C（DDL 为 CHAR(1)）
    mode: Mapped[ChannelMode] = mapped_column(
        string_enum(ChannelMode, length=1, name="channel_mode"),
        nullable=False,
        comment="模式：A 随机 / B 半自动 / C 全手动",
    )

    # 邀请码：玩家凭此加入频道（设计文档 11.3），8 位、全局唯一
    invite_code: Mapped[str] = mapped_column(
        String(8),
        nullable=False,
        unique=True,
        index=True,
        comment="邀请码（玩家凭此加入）",
    )

    # waiting / running / paused / ended（设计文档 11.4）
    status: Mapped[ChannelStatus] = mapped_column(
        string_enum(ChannelStatus, length=16, name="channel_status"),
        nullable=False,
        default=ChannelStatus.WAITING,
        server_default=text("'waiting'"),
        index=True,
        comment="状态：waiting / running / paused / ended",
    )

    # 频道初始资金：新进玩家按此金额发钱（设计与用户初始资金同为 100000）
    initial_fund: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=INITIAL_BALANCE,
        server_default=text("100000"),
        comment="频道初始资金",
    )

    # 导演脚本时间轴（设计文档 12.6 脚本时间轴），自由结构，故用 JSONB。
    # ⚠️ JSONB 不会追踪「原地修改」：要改内容请整体重新赋值，
    #    例如 channel.script = {...}，而不是 channel.script["k"] = v。
    script: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="导演脚本时间轴（JSON）",
    )

    ended_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="频道结束时间",
    )


class ChannelMember(Base):
    """频道成员表（设计文档 5.2.3 / 11.7 玩家权限）。

    复合主键 (channel_id, user_id)：同一玩家在同一频道内只有一条记录。
    复合主键本身已对 channel_id 建立索引（主键索引最左列），
    因此只需为 user_id 额外建索引（对应 DDL 的 idx_channel_members_user）。
    """

    __tablename__ = "channel_members"
    __table_args__ = {"comment": "频道成员表（复合主键）"}

    channel_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="CASCADE"),
        primary_key=True,
        comment="频道 ID（主键之一）",
    )

    # 玩家的成员记录会随账号删除而清理；频道删除时同样级联清理
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="用户 ID（主键之一）",
    )

    # trader / spectator（设计文档 11.7：交易者与观察者两种角色）
    role: Mapped[ChannelMemberRole] = mapped_column(
        string_enum(ChannelMemberRole, length=16, name="channel_member_role"),
        nullable=False,
        default=ChannelMemberRole.TRADER,
        server_default=text("'trader'"),
        comment="成员角色：trader 交易者 / spectator 观察者",
    )

    joined_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="加入时间",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def can_trade(self) -> bool:
        """观察者不可交易（设计文档 11.7）。"""
        return self.role == ChannelMemberRole.TRADER

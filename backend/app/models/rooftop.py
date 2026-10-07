# 文件路径: backend/app/models/rooftop.py
# 用途: rooftop_records 表 —— 「上天台」结局记录。
#
# 设计说明（设计文档 7.5 爆仓后处理 / 8.6 上天台 / 9.2 爆仓后处理）
# ------------------------------------------------------------------
# 爆仓后按「资产 vs 欠款」得到三种去向：
#   - buji  ：离开鹏城实验，前往布吉中学
#   - stay  ：留在深圳实验
#   - rooftop：上天台
# 本表只记录最坏的那一种（上天台），同时把当时的资产与负债快照存下来，
# 一方面供「天台见 / 上天台（进阶）」成就统计，一方面便于复盘与拍摄。
# ⚠️ 三种去向中只有 rooftop 落库；buji / stay 由接口实时返回，不建表
#    （设计文档未给出对应表，故不擅自新增）。

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, ForeignKey, Numeric
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin, RooftopReason, string_enum


class RooftopRecord(IdMixin, CreatedAtMixin, Base):
    """上天台记录表（设计文档 5.2.14）。"""

    __tablename__ = "rooftop_records"
    __table_args__ = {"comment": "上天台记录表"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="用户 ID",
    )

    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        comment="所属频道 ID（Mode A 为 NULL）",
    )

    # 事件发生时的总欠款 = 剩余本金 + 未付利息
    total_debt: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="总欠款（剩余本金 + 利息）",
    )

    # 事件发生时的总资产（= 用户余额）
    total_assets: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="总资产（用户余额）",
    )

    # 目前仅确认 liquidation_insufficient（爆仓后仍资不抵债），长度 32
    reason: Mapped[Optional[RooftopReason]] = mapped_column(
        string_enum(RooftopReason, length=32, name="rooftop_reason"),
        nullable=True,
        comment="原因（如 liquidation_insufficient）",
    )

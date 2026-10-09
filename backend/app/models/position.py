# 文件路径: backend/app/models/position.py
# 用途: positions 表 —— 持仓（开仓后持有的头寸）。
#
# 设计说明
# ------------------------------------------------------------------
# - 持仓方向用 long / short（设计文档 9.1 持仓计算），
#   与订单的 buy / sell 是两套语义，务必不要混用。
# - margin = 开仓时占用的保证金 = 价格 × 数量 ÷ 杠杆（设计文档 8.1）。
# - 盈亏与保证金率都是**实时计算**的，不落库：
#     pnl            = (当前价 - 开仓价) × 数量   （long）
#     account_equity = 余额 + Σ 占用保证金 + Σ 浮动盈亏   ← **净值**
#     margin_ratio   = (account_equity - Σ margin) ÷ Σ margin
#   爆仓条件：margin_ratio ≤ 0.5%（settings.MAINTENANCE_MARGIN）。
#
# ⚠️ account_equity 里的「+ Σ 占用保证金」不是多余的：开仓时保证金
#    已被从余额里扣掉（见 services/trade.place_order），所以
#    `balance` 是**可用资金**、不是总资产。若漏加这一项，公式就变成
#    “减两次保证金”→ 一开仓就爆仓（本项目历史上发生过的 P0）。
#    详见 services/position.account_equity 的长注释。
# - 本表没有 created_at，只有 opened_at（与 DDL 一致），故不继承 CreatedAtMixin。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Numeric, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    Base,
    IdMixin,
    PositionSide,
    PositionStatus,
    string_enum,
)


class Position(IdMixin, Base):
    """持仓表（设计文档 5.2.6 / 7.1 持仓生命周期）。"""

    __tablename__ = "positions"
    __table_args__ = {"comment": "持仓表"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="持仓用户 ID",
    )

    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属频道 ID（Mode A 为 NULL）",
    )

    symbol: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="品种代码",
    )

    # long / short（设计文档 9.1）
    side: Mapped[PositionSide] = mapped_column(
        string_enum(PositionSide, length=8, name="position_side"),
        nullable=False,
        comment="方向：long 多头 / short 空头",
    )

    # 剩余数量：部分平仓后递减；减到 0 时 status 置为 closed
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="持仓数量（部分平仓后递减）",
    )

    entry_price: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="开仓均价",
    )

    leverage: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="杠杆倍数（0–1000）",
    )

    # 占用保证金：开仓时 价格 × 数量 ÷ 杠杆；部分平仓时按比例释放
    margin: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="占用保证金",
    )

    # open / closed（爆仓强平后同样为 closed）
    status: Mapped[PositionStatus] = mapped_column(
        string_enum(PositionStatus, length=16, name="position_status"),
        nullable=False,
        default=PositionStatus.OPEN,
        server_default=text("'open'"),
        index=True,
        comment="状态：open 持仓中 / closed 已平仓",
    )

    opened_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="开仓时间",
    )

    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="平仓时间",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_open(self) -> bool:
        """是否仍在持仓中。"""
        return self.status == PositionStatus.OPEN

    def unrealized_pnl(self, current_price: Decimal) -> Decimal:
        """按给定价格计算浮动盈亏（设计文档 9.1 持仓计算）。

        把当前价作为参数传入，而不是在模型里读 Redis/行情，
        好处：模型层保持纯粹、可直接单元测试，行情获取交给 service 层。
        """
        if self.side == PositionSide.LONG:
            return (current_price - self.entry_price) * self.quantity
        return (self.entry_price - current_price) * self.quantity

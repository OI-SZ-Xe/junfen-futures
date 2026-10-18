# 文件路径: backend/app/models/trade.py
# 用途: trades 表 —— 成交明细（一次撮合一条记录）。
#
# 设计说明
# ------------------------------------------------------------------
# - 订单与成交是一对一（本系统无部分成交、无滑点，成交价即委托价/当前价），
#   但依旧拆成两张表：orders 记录「委托意图」，trades 记录「实际成交」，
#   便于后续扩展部分成交与统计口径分离。
# - order_id 可空 + SET NULL：即使订单被清理，成交历史也必须保留（对账依据）。
# - 本表需要按时间检索成交记录（DDL: idx_trades_created），
#   因此**未复用 CreatedAtMixin**，而是单独声明 created_at 并加索引。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Numeric, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrderSide, string_enum


class Trade(IdMixin, Base):
    """成交表（设计文档 5.2.5）。"""

    __tablename__ = "trades"
    __table_args__ = {"comment": "成交明细表"}

    # 关联订单：订单删除后成交仍需保留，故 SET NULL
    order_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
        comment="关联订单 ID",
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="成交用户 ID",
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

    # ★ AI 策略标识（2026-10-16）：NULL = 手动成交；非 NULL = 策略自动成交。
    #   与 orders.strategy_id 同一语义（两处都要写，否则“订单有主、成交无主”）。
    strategy_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("strategies.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属 AI 策略（NULL = 手动成交）",
    )

    # 成交方向：buy / sell（与订单一致）
    side: Mapped[OrderSide] = mapped_column(
        string_enum(OrderSide, length=8, name="trade_side"),
        nullable=False,
        comment="成交方向：buy / sell",
    )

    price: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="成交价",
    )

    quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="成交数量",
    )

    # 手续费：成交金额 × 0.01%，开平各收一次（设计文档 6.2）
    fee: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="手续费（成交金额 × 0.01%）",
    )

    # 单独声明（不复用 CreatedAtMixin），原因见文件头部说明：本列需要索引
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        index=True,
        comment="成交时间",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def amount(self) -> Decimal:
        """成交金额 = 成交价 × 数量（手续费的计算基数）。"""
        return self.price * self.quantity

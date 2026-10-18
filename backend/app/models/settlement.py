# 文件路径: backend/app/models/settlement.py
# 用途: settlements 表 —— 结算单（每次平仓/强平产生一条，玩家可查历史战绩）。
#
# 设计说明
# ------------------------------------------------------------------
# - side 记录的是**持仓方向** long / short（设计文档 8.2 平仓伪代码：
#   Settlement(side=position.side)），不是订单的 buy / sell。
# - 结算单是流水快照：把开仓价、平仓价、数量、盈亏、手续费全部固化，
#   之后即使持仓/订单被清理，战绩依然可完整回溯。
# - position_id 可空 + SET NULL：重置账号时会删除持仓，但结算单要留着。
# - settled_at 需要按时间检索（DDL: idx_settlements_settled），单独声明并加索引。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    Base,
    IdMixin,
    PositionSide,
    SettlementReason,
    string_enum,
)


class Settlement(IdMixin, Base):
    """结算表（设计文档 5.2.7 / 7.7 结算单）。"""

    __tablename__ = "settlements"
    __table_args__ = {"comment": "结算单表（平仓/强平流水）"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="用户 ID",
    )

    # 关联持仓：重置账号会删除持仓，故 SET NULL 以保留结算历史
    position_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("positions.id", ondelete="SET NULL"),
        nullable=True,
        comment="关联持仓 ID",
    )

    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        comment="所属频道 ID（Mode A 为 NULL）",
    )

    symbol: Mapped[Optional[str]] = mapped_column(
        String(16),
        nullable=True,
        comment="品种代码",
    )

    # ★ AI 策略标识（2026-10-16）：NULL = 手动仓的结算；非 NULL = 策略仓的结算。
    # 【为何结算单也需要它】
    #   “累计交易盈亏”的累计口径必须只算策略自己的单：
    #   否则策略面板上的盈亏会把玩家手动交易的盈亏算进去（反之亦然）。
    #   ⚠️ 不能靠“时间范围”推 —— 玩家完全可能一边手动交易一边跑策略。
    strategy_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("strategies.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属 AI 策略（NULL = 手动仓结算）",
    )

    # long / short（持仓方向，非 buy/sell）
    side: Mapped[Optional[PositionSide]] = mapped_column(
        string_enum(PositionSide, length=8, name="settlement_side"),
        nullable=True,
        comment="方向：long / short",
    )

    open_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="开仓价",
    )

    close_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="平仓价",
    )

    quantity: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="平仓数量",
    )

    # 已实现盈亏：可正可负
    pnl: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="已实现盈亏",
    )

    fee: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="平仓手续费",
    )

    # manual / liquidated（设计文档 8.2 / 8.3）
    reason: Mapped[Optional[SettlementReason]] = mapped_column(
        string_enum(SettlementReason, length=16, name="settlement_reason"),
        nullable=True,
        comment="原因：manual 手动平仓 / liquidated 爆仓强平",
    )

    # 单独声明（不复用 CreatedAtMixin），原因见文件头部说明：本列需要索引
    settled_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        index=True,
        comment="结算时间",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_profit(self) -> bool:
        """是否为盈利单（供前端上色：涨绿跌红见设计文档 13.2）。"""
        return self.pnl is not None and self.pnl > 0

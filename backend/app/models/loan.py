# 文件路径: backend/app/models/loan.py
# 用途: loans 表 —— 贷款记录。
#
# 设计说明（设计文档 8 贷款系统 / 10 贷款系统）
# ------------------------------------------------------------------
# - 最高借款 200000（settings.LOAN_MAX）
# - 每 30 秒计一次息，5% 单利（LOAN_INTEREST_INTERVAL_S / LOAN_INTEREST_RATE）
# - 先还本金：remaining 递减到 0 之后利息冻结，不再增长
#   → 因此 interest 单独一列，还本金期间保持不变
# - 借款 > 100000（LOAN_DUE_THRESHOLD）时，due_at = 借款时间 + 1 小时
#   （LOAN_DUE_SECONDS），逾期则强制平仓（LOAN_OVERDUE）
# - 同一用户同一时刻最多一笔未还清贷款（status='active'），由 service 层保证
#
# ⚠️ 单利计算说明：每期利息 = 当前 principal × 5%？
#    设计文档 10.2 仅写明「30 秒 5% 单利」，具体计息基数在实现 loan service 时确认。
#    本表已把 principal（原始本金）与 remaining（剩余本金）分开存储，
#    两种口径都能算，不需要改表结构。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Numeric, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, LoanStatus, string_enum


class Loan(IdMixin, Base):
    """贷款表（设计文档 5.2.8）。"""

    __tablename__ = "loans"
    __table_args__ = {"comment": "贷款表"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="借款用户 ID",
    )

    # 原始本金：借款时确定，之后不变（用于统计与成就判定，如「花呗少年（进阶）」）
    principal: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="原始本金",
    )

    # 剩余未还本金：还款先扣这里，扣到 0 后利息冻结（设计文档 8.3 还款规则）
    remaining: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="剩余未还本金",
    )

    # 累计未付利息：与本金分开，先还本金期间不变
    interest: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="累计未付利息",
    )

    borrowed_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="借款时间",
    )

    # 大额借款（>100000）必须 1 小时内还清，故写入 due_at；小额借款为 NULL
    due_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="应还期限（大额借款为借款时间 + 1 小时）",
    )

    repaid_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="还清时间",
    )

    # active / repaid（设计文档 10.3）
    status: Mapped[LoanStatus] = mapped_column(
        string_enum(LoanStatus, length=16, name="loan_status"),
        nullable=False,
        default=LoanStatus.ACTIVE,
        server_default=text("'active'"),
        index=True,
        comment="状态：active 未还清 / repaid 已还清",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def total_debt(self) -> Decimal:
        """总欠款 = 剩余本金 + 未付利息（爆仓后判定去留时使用，设计文档 9.2）。"""
        return self.remaining + self.interest

    def is_overdue(self, now: datetime) -> bool:
        """在给定时刻是否已逾期（需与 status 一起判断）。"""
        return self.due_at is not None and now > self.due_at

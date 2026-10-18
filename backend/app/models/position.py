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
#   爆仓条件：margin_ratio ≤ **该持仓开仓时锁定的维持保证金率**
#     · 该门槛按**开仓时的杠杆**分档（1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%），
#       存在本表的 maintenance_margin_rate 列里，详见 services.position。
#     · 旧持仓（该列为 NULL）一律按旧规则 0.5% ——
#       「已有持仓不因新规则变化」（避免中途改规则把已持仓玩家直接爆掉）。
#     · 聚合到账户层面：只要**任意一笔**自身门槛被击穿，该用户即进入强平流程。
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

    # ★ 开仓时**锁定**的维持保证金率（爆仓线）—— A145 分档改制新增。
    #
    # 【为什么必须存在持仓上，而不是每次按当前规则算】
    #   规则会变（本轮就从固定 0.5% 改成按杠杆分档）。若强平时按“当前规则”算，
    #   那么一次规则调整就会让**已持仓玩家**的门槛突然抬高 → 直接被爆 ——
    #   而玩家的风险是在开仓那一刻就确定了的。因此门槛在开仓时锁定、跟随这一笔一辈子。
    #
    # 【NULL 的语义】
    #   NULL = 本轮改制**之前**开的仓（或测试直造的持仓），按旧规则 0.5% 处理。
    #   迁移脚本已把存量行回填为 0.005，因此生产库里正常不会出现 NULL；
    #   保留这个兼容分支是为了：存量数据未被回填 / 手工造数据 / 降级演练时也能算对。
    maintenance_margin_rate: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(8, 6),
        nullable=True,
        comment="开仓时锁定的维持保证金率（爆仓线）；NULL=改制前旧持仓，按 0.5% 处理",
    )

    # ★ AI 策略仓标识（2026-10-16）：NULL = 玩家手动仓；非 NULL = 某条策略开的仓。
    #
    # 【为什么这个字段是「资金隔离」的关键】
    #   策略池（strategies.margin_pool）与 users.balance 是两套钱。
    #   而这两套钱对应的**持仓**混在同一张表里 —— 如果不加标记，
    #   下面这些地方就会拿别人的钱去算你的风险（而且**不会报错**）：
    #     · 账户权益 = 余额 + Σ保证金 + Σ浮盈 —— 策略仓的保证金不是从余额扣的，
    #       把它算进去等于凭空多出一笔钱 → 玩家的保证金率被抬高 → 该爆的不爆；
    #     · 爆仓巡检遍历用户全部持仓 → 策略仓会被用 users.balance 判死，
    #       而且平仓的钱会回到**主账户**而不是池子（钱凭空转移）；
    #     · 持仓页把策略仓当手动仓，玩家可以手动平掉 AI 的仓。
    #   三处都必须按 strategy_id 分流。
    #
    # 【为什么是 SET NULL 而不是 CASCADE】
    #   需求：策略删除后历史记录保留，视作“手动仓”的归档。
    #   CASCADE 会把玩家的历史持仓一起删掉 —— 那是数据丢失，不是归档。
    strategy_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("strategies.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属 AI 策略（NULL = 手动仓）",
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

# 文件路径: backend/app/models/order.py
# 用途: orders 表 —— 委托单（市价单 / 限价单）。
#
# 设计说明
# ------------------------------------------------------------------
# - 市价单：创建时 status 直接为 filled，同时写入 trades 与 positions。
# - 限价单：status=pending，记录 expires_at（创建时间 + 3 分钟），
#   到期未成交则由定时任务置为 expired。
# - channel_id 可空：Mode A（开放式沙盒）不归属任何频道。
# - 字段名 type 是设计文档 5.2.4 DDL 里确定的列名，SQL 中完全合法，
#   Python 侧作为类属性会遮蔽内置 type，仅在该类方法内需注意，不影响 ORM。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    Base,
    CreatedAtMixin,
    IdMixin,
    OrderSide,
    OrderStatus,
    OrderType,
    string_enum,
)


class Order(IdMixin, CreatedAtMixin, Base):
    """委托订单表（设计文档 5.2.4 / 6.5 订单类型）。"""

    __tablename__ = "orders"
    __table_args__ = {"comment": "委托订单表（市价单 / 限价单）"}

    # 下单用户：账号删除则订单随之清理
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="下单用户 ID",
    )

    # 频道：Mode A 为 NULL；频道删除时保留订单历史，故 SET NULL
    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属频道 ID（Mode A 为 NULL）",
    )

    # 品种代码：CHN/MAT/ENG/POL/HIS/PHY/CHE/PE/CLS1/CLS5/CLS8
    symbol: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        index=True,
        comment="品种代码",
    )

    # buy / sell（设计文档 8.1）
    side: Mapped[OrderSide] = mapped_column(
        string_enum(OrderSide, length=8, name="order_side"),
        nullable=False,
        comment="方向：buy 买入 / sell 卖出",
    )

    # market / limit（DDL 列名为 type）
    type: Mapped[OrderType] = mapped_column(
        string_enum(OrderType, length=8, name="order_type"),
        nullable=False,
        comment="类型：market 市价 / limit 限价",
    )

    # ★ AI 策略单标识（2026-10-16）：NULL = 玩家手动下单；非 NULL = 策略自动下单。
    #   用途：① 排查「这单是谁下的」；② 删除策略后保留成交历史（SET NULL）；
    #         ③ 前端在订单/成交列表上区分显示（策略单不可手动撤单）。
    strategy_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("strategies.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属 AI 策略（NULL = 手动单）",
    )

    # 委托价：限价单必填；市价单为 NULL（成交价以成交瞬间行情为准）
    price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(18, 4),
        nullable=True,
        comment="委托价（市价单为 NULL）",
    )

    # 数量：1 手 = 1 币，最小 1 手，大于 1 手允许小数
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="数量（手，最小 1，可带小数）",
    )

    # 杠杆：0–1000 倍，按纯资金分级，最终上限由 trade 服务二次校验
    leverage: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="杠杆倍数（0–1000，按纯资金分级）",
    )

    # pending / filled / cancelled / expired
    status: Mapped[OrderStatus] = mapped_column(
        string_enum(OrderStatus, length=16, name="order_status"),
        nullable=False,
        default=OrderStatus.PENDING,
        server_default=text("'pending'"),
        index=True,
        comment="状态：pending / filled / cancelled / expired",
    )

    filled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="成交时间（市价单下单即成交）",
    )

    cancelled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="撤单时间",
    )

    # 限价单有效期 3 分钟：创建时间 + 180s
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="限价单过期时间（创建 + 3 分钟）",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_open(self) -> bool:
        """是否仍是未完结的挂单（只有 pending 限价单可撤）。"""
        return self.status == OrderStatus.PENDING

    @property
    def notional(self) -> Optional[Decimal]:
        """名义价值 = 价格 × 数量；市价单未定价时返回 None。"""
        if self.price is None:
            return None
        return self.price * self.quantity

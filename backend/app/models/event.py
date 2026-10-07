# 文件路径: backend/app/models/event.py
# 用途: channel_events 表 —— 频道内触发的事件记录（小测/月考/期末/适应性/黑天鹅）。
#
# 设计说明
# ------------------------------------------------------------------
# - 事件既可由引擎按间隔自动触发（Mode A / B），也可由导演手动触发（Mode C）。
# - symbols 用 JSONB 存「受影响品种列表」，因为一次事件可能同时作用于多个品种，
#   例如 [{"symbol":"MAT","pct":-0.03}, ...] 这类自由结构，
#   用 JSONB 比另开一张关联表更贴合「一次事件一份完整描述」的读取模式。
#   ⚠️ JSONB 不追踪原地修改，改内容请整体重新赋值。
# - magnitude 是幅度（百分比小数，如 0.0075 表示 0.75%），
#   属于非货币数值，故用 Numeric(8,4) 而非金额用的 Numeric(18,4)。
# - ts 为 BIGINT 毫秒时间戳（与 DDL 一致）。

from __future__ import annotations

from decimal import Decimal
from typing import Any, List, Optional, Union

from sqlalchemy import BigInteger, ForeignKey, Numeric, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, EventType, IdMixin, string_enum


class ChannelEvent(IdMixin, Base):
    """频道事件表（设计文档 5.2.11）。"""

    __tablename__ = "channel_events"
    __table_args__ = {"comment": "频道事件记录表"}

    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属频道 ID（Mode A 可为 NULL）",
    )

    # quiz / monthly / final / adaptive / black_swan（设计文档 7.6）长度 32
    event_type: Mapped[EventType] = mapped_column(
        string_enum(EventType, length=32, name="channel_event_type"),
        nullable=False,
        comment="事件类型：quiz / monthly / final / adaptive / black_swan",
    )

    # 受影响品种列表。既允许 ["MAT","PHY"] 这类简单数组，
    # 也允许 [{"symbol":"MAT","pct":-0.03}] 这类带幅度的对象数组。
    symbols: Mapped[Optional[Union[List[str], List[Any]]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="受影响品种列表（JSON 数组）",
    )

    # 事件幅度：百分比小数（0.0075 = 0.75%）
    magnitude: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(8, 4),
        nullable=True,
        comment="幅度（百分比小数，如 0.0075 表示 0.75%）",
    )

    description: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="事件描述（用于生成新闻文案）",
    )

    ts: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        index=True,
        comment="时间戳（epoch 毫秒）",
    )

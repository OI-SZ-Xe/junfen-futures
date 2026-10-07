# 文件路径: backend/app/models/tick.py
# 用途: ticks 表 —— 行情 tick 历史（K 线数据源）。
#
# 设计说明
# ------------------------------------------------------------------
# - 这是全系统写入最频繁的表：每 500ms 每个品种一条
#   （11 品种 × 2 条/秒 ≈ 22 行/秒）。因此做了三处针对性取舍：
#     1) 不继承 CreatedAtMixin —— 时间已由 ts（epoch 毫秒）表达，避免冗余列；
#     2) channel_id **不加外键约束** —— 与设计文档 5.2.9 DDL 一致
#        （DDL 中 ticks.channel_id 确实没有 REFERENCES），
#        原因是高频写入下每次插入都做约束检查不划算，
#        且频道结束后行情历史仍需长期保留，不应受频道生命周期影响；
#     3) 使用 (symbol, ts) 复合索引而非两个单列索引 —— 查询永远是
#        「某品种某时间区间」，复合索引可同时满足过滤与排序。
# - 注意 ts 是 BIGINT 毫秒时间戳，不是 DateTime（与 DDL 一致）。

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, ChannelMode, IdMixin, string_enum


class Tick(IdMixin, Base):
    """行情 tick 表（设计文档 5.2.9）。"""

    __tablename__ = "ticks"
    __table_args__ = (
        # 对应 DDL：CREATE INDEX idx_ticks_symbol_ts ON ticks(symbol, ts);
        Index("ix_ticks_symbol_ts", "symbol", "ts"),
        {"comment": "行情 tick 历史表（高频写入，无外键）"},
    )

    symbol: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="品种代码",
    )

    # 价格 = 均分 ÷ 10（设计文档 5.1 品种定义）
    price: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="价格（均分 ÷ 10）",
    )

    # epoch 毫秒时间戳。用整数而非 DateTime：省存储、免时区歧义、便于区间查询
    ts: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="时间戳（epoch 毫秒）",
    )

    # A / B / C：该 tick 由哪种模式产生
    mode: Mapped[Optional[ChannelMode]] = mapped_column(
        string_enum(ChannelMode, length=1, name="tick_mode"),
        nullable=True,
        comment="产生该 tick 的模式：A / B / C",
    )

    # 无外键（见文件头部说明）。仅存 ID 便于按频道回放行情
    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
        index=True,
        comment="所属频道 ID（无外键约束，Mode A 为 NULL）",
    )

    # 事件标签：该 tick 若受事件影响，记录事件类型（如 "quiz" / "black_swan"）
    event_tag: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        comment="事件标签（如 quiz / monthly / black_swan）",
    )

# 文件路径: backend/app/models/news.py
# 用途: news 表 —— 新闻 / 公告（前端新闻滚动条的数据源）。
#
# 设计说明
# ------------------------------------------------------------------
# - 新闻由事件与行情生成（设计文档 5.4 / 7.7 新闻生成），
#   也支持导演手动发布公告。
# - ts 为 BIGINT 毫秒时间戳（与 DDL 一致），前端按 ts 倒序滚动展示。
# - content 用 TEXT：新闻文案可能较长，不设长度上限。
# - 本表没有 created_at（时间由 ts 表达），故不继承 CreatedAtMixin。

from __future__ import annotations

from typing import Optional

from sqlalchemy import BigInteger, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class News(IdMixin, Base):
    """新闻表（设计文档 5.2.10）。"""

    __tablename__ = "news"
    __table_args__ = {"comment": "新闻/公告表"}

    # 频道新闻：Mode A 为 NULL（全局新闻）；频道删除后新闻保留，故 SET NULL
    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属频道 ID（Mode A 为 NULL）",
    )

    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="新闻内容",
    )

    # 关联品种：与某个品种相关的新闻（如「数学月考崩盘」）。公告类可为 NULL
    symbol: Mapped[Optional[str]] = mapped_column(
        String(16),
        nullable=True,
        comment="关联品种代码（公告类可为 NULL）",
    )

    # 来源：system（系统生成）/ event（事件触发）/ director（导演公告）等，自由文本
    source: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="来源（system / event / director 等自由文本）",
    )

    # epoch 毫秒时间戳，索引用于「取最近 N 条」
    ts: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        index=True,
        comment="时间戳（epoch 毫秒）",
    )

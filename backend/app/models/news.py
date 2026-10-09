# 文件路径: backend/app/models/news.py
# 用途: news 表 —— 新闻 / 公告（前端新闻滚动条与事件弹窗的数据源）。
#
# 设计说明
# ------------------------------------------------------------------
# - 新闻由事件与行情生成（设计文档 5.4 / 7.7 新闻生成），
#   也支持导演手动发布公告。
# - ts 为 BIGINT 毫秒时间戳（与 DDL 一致），前端按 ts 倒序滚动展示。
# - content 用 TEXT：新闻文案可能较长，不设长度上限。
# - 本表没有 created_at（时间由 ts 表达），故不继承 CreatedAtMixin。
#
# 【kind：新闻的「信号强度」分级】（本轮新增）
#   同一张表同时存两类东西，前端需要据此决定**用什么方式呈现**：
#
#     signal —— 影响判断的消息（事件、插针、公告、分红）
#               前端走 **Toast / 全屏弹窗**，因为玩家必须看到它
#     flavor —— 纯氛围消息（校园花边、财经腔的无关新闻）
#               前端走 **底部滚动条**，滚动播报，错过也无所谓
#
#   ⚠️ **默认值与未知值一律按 'signal' 处理**，不按 'flavor'。
#      理由：把信号误当氛围（滚过去没看见）会让玩家在不知情的状态下持仓，
#      代价远大于“多看一个弹窗”。误判的方向必须选安全的那一侧。
#      这条取向也写在后端 schemas 与前端 stores/signal.ts 里。

from __future__ import annotations

from typing import Optional

from sqlalchemy import BigInteger, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin

#: 新闻类型（与前端 `NewsKind` 保持一致）
#: 用模块级常量而不是 Enum：本列是**展示分层**，以后可能增删，
#: 用原生枚举会带来无意义的迁移成本（参见 source 列同样用自由文本）。
NEWS_KIND_SIGNAL: str = "signal"
NEWS_KIND_FLAVOR: str = "flavor"
NEWS_KINDS: tuple[str, ...] = (NEWS_KIND_SIGNAL, NEWS_KIND_FLAVOR)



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

    # 信号强度分级：signal（影响判断 → 弹窗/Toast）/ flavor（纯氛围 → 滚动条）
    # 说明见文件头【kind】一节。
    # ⚠️ 用 server_default 而不只是 default：已有行在迁移后必须拿到 'signal'，
    #    否则老数据会是 NULL，而 NULL 在“未知”判定上又多一种分支。
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=NEWS_KIND_SIGNAL,
        server_default=NEWS_KIND_SIGNAL,
        comment="信号分级：signal（重要）/ flavor（氛围）",
    )

    # epoch 毫秒时间戳，索引用于「取最近 N 条」
    ts: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        index=True,
        comment="时间戳（epoch 毫秒）",
    )

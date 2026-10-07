# 文件路径: backend/app/models/director_log.py
# 用途: director_logs 表 —— 导演操作日志（设计文档 13 导演控制台 / 15.2 操作日志）。
#
# 设计说明
# ------------------------------------------------------------------
# - 记录导演的每一次干预：set_price、trigger_event、liquidate、kick 等，
#   用于事后复盘「这一针到底是谁插的」。
# - action 用 String(32) 而非枚举：导演操作会随控制台迭代不断增加，
#   做成枚举意味着每次加功能都要写迁移，不划算。
# - director_id / channel_id 都可空 + SET NULL：
#   日志必须独立于账号与频道的生命周期，才能作为审计凭证。
# - 本表没有 updated_at，继承 CreatedAtMixin 即可。

from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin


class DirectorLog(IdMixin, CreatedAtMixin, Base):
    """导演操作日志表（设计文档 5.2.15）。"""

    __tablename__ = "director_logs"
    __table_args__ = {"comment": "导演操作日志表"}

    # 导演删除后仍需保留日志，故 SET NULL
    director_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="导演用户 ID",
    )

    # 频道删除后仍保留日志，故 SET NULL
    channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="目标频道 ID",
    )

    # 动作标识：set_price / trigger_event / liquidate / kick / pause / resume / end 等
    action: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        comment="动作标识（如 set_price / trigger_event / liquidate）",
    )

    # 动作参数快照，例如 {"symbol":"MAT","value":"8.50"}
    detail: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="动作参数（JSON）",
    )

    # IPv6 最长 45 字符
    ip: Mapped[Optional[str]] = mapped_column(
        String(45),
        nullable=True,
        comment="操作来源 IP",
    )

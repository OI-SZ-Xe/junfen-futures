# 文件路径: backend/app/models/audit.py
# 用途: audit_logs 表 —— 通用操作审计日志（设计文档 15.2 操作日志）。
#
# 设计说明
# ------------------------------------------------------------------
# - 记录登录、下单、贷款、重置等关键动作，用于排查与复盘。
# - user_id **刻意不加外键约束**（与设计文档 5.2.13 DDL 一致）：
#   审计日志要求「不可被级联修改/删除」，一旦加上 ON DELETE 规则，
#   删除用户就会连带改动日志内容，审计链就断了；
#   同时系统自身动作（无人触发）也需要留痕，user_id 可为 NULL。
# - detail 用 JSONB 存上下文，例如 {"symbol":"MAT","side":"buy","qty":"2"}。
#   ⚠️ JSONB 不追踪原地修改，改内容请整体重新赋值。
# - 本表需要按时间检索（DDL: idx_audit_created），
#   故**未复用 CreatedAtMixin**，单独声明 created_at 并加索引。

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class AuditLog(IdMixin, Base):
    """操作审计日志表（设计文档 5.2.13）。"""

    __tablename__ = "audit_logs"
    __table_args__ = {"comment": "操作审计日志表（无外键，不可级联）"}

    # 无外键：见文件头部说明。可为 NULL（系统动作）
    user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
        index=True,
        comment="操作用户 ID（无外键；系统动作为 NULL）",
    )

    # 动作名：登录 login / 下单 place_order / 借款 borrow / 重置 reset 等，长度 32
    action: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        index=True,
        comment="动作标识（如 login / place_order / borrow / reset）",
    )

    detail: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="动作上下文（JSON）",
    )

    # IPv6 最长 45 字符
    ip: Mapped[Optional[str]] = mapped_column(
        String(45),
        nullable=True,
        comment="来源 IP",
    )

    # 单独声明（不复用 CreatedAtMixin），原因见文件头部说明：本列需要索引
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        index=True,
        comment="记录时间",
    )

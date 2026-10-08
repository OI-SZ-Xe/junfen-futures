# 文件路径: backend/app/models/director_application.py
# 用途: director_applications 表 —— 导演注册申请与审批历史（待确认项 P24）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么单独建表，而不是给 users.role 加一个 'director_pending' 取值】
#   1) users.role 是 VARCHAR + CHECK 约束（见 string_enum / UserRole）。
#      多一个取值就要写一条改 CHECK 约束的迁移，而「待审批」并不是一种
#      长期角色 —— 审批结束它就不该再存在，把它塞进角色枚举会让
#      「角色」这个概念同时承担两种语义。
#   2) 审批必须留痕：要记住申请理由、审批人、审批时间、拒绝理由。
#      这些字段放进 users 表会污染用户表，且对匿名玩家全是 NULL 噪声。
#   3) 「被拒绝后允许重新申请」意味着同一用户名可能对应多条申请记录，
#      本质是**一对多**，只有独立表表达得出来。
#   4) 审批通过才真正创建 users 行，因此申请阶段没有任何 users 记录 ——
#      不会出现「库里有账号但登不进去」的半成品状态。
#
# 【为什么 username 不建唯一约束】
#   见上第 3 点：拒绝后允许重新申请，同一用户名会留下多条历史记录。
#   「同一用户名只能有一条待审批（或已通过）的申请」由 API 层在事务内校验
#   （api/admin.py 的 _ensure_no_active_application），而不是靠数据库唯一约束。
#   已知取舍：并发双击「申请」按钮理论上可能写入两条 pending 记录
#   （单副本 + 校园场景，发生概率极低）。若日后要彻底杜绝，
#   可加一条 partial unique index（WHERE status = 'pending'）。
#
# 【password_hash 为什么要暂存在这里】
#   申请时就要提供用户名与密码（设计文档：导演是独立注册的账号）。
#   但账号要等超级导演批准才创建，所以密码哈希必须先寄存在申请记录上。
#   ⚠️ 该字段**绝不出现在任何响应模型里**（见 schemas/admin.py，
#      对应的 Out 模型里根本没有这个字段，从结构上杜绝泄露）。
#
# 【reviewed_by / created_user_id 用 SET NULL 而不是 CASCADE】
#   审批人与被创建的导演账号都可能被删除，但审批历史必须永久保留，
#   才能回答「这个导演是谁批的」。CASCADE 会把审计链一起删掉。
#   也因此两者都必须是 nullable。

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    Base,
    CreatedAtMixin,
    DirectorApplicationStatus,
    IdMixin,
    string_enum,
)


class DirectorApplication(IdMixin, CreatedAtMixin, Base):
    """导演申请表（P24：导演注册与审批）。

    生命周期：
        申请（pending） → 超级导演批准（approved，并创建 director 账号）
                        → 或拒绝（rejected，带拒绝理由）
    """

    __tablename__ = "director_applications"
    __table_args__ = {"comment": "导演申请表（含审批历史）"}

    # 申请的登录名。**不唯一**：拒绝后允许用同一用户名重新申请（见文件头说明）。
    # 长度与 users.username 的 VARCHAR(32) 对齐，审批通过后直接沿用。
    username: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
        comment="申请的登录名（与 users.username 同长；不唯一，允许被拒后重申）",
    )

    # 密码哈希（bcrypt）。审批通过时直接复制到 users.password_hash。
    # 长度与 users.password_hash 的 VARCHAR(128) 对齐。
    password_hash: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="密码哈希（bcrypt）；审批通过后复制到 users.password_hash",
    )

    # 申请理由：让超级导演有判断依据。可空（不强制自述）。
    reason: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
        comment="申请理由（玩家自述）",
    )

    # pending / approved / rejected（默认 pending）
    status: Mapped[DirectorApplicationStatus] = mapped_column(
        string_enum(DirectorApplicationStatus, length=16, name="director_application_status"),
        nullable=False,
        default=DirectorApplicationStatus.PENDING,
        server_default=text("'pending'"),
        index=True,
        comment="审批状态：pending 待审批 / approved 已通过 / rejected 已拒绝",
    )

    # 审批人（超级导演）。审批人账号被删除后仍保留申请历史，故 SET NULL。
    reviewed_by: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="审批人用户 ID（超级导演）；未审批为 NULL",
    )

    # 审批时间（批准或拒绝的时刻）。未审批为 NULL。
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="审批时间；未审批为 NULL",
    )

    # 拒绝理由（仅 rejected 时有值）。审批人也应说明「为什么不让当导演」。
    reject_reason: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
        comment="拒绝理由（仅 status=rejected 时有值）",
    )

    # 审批通过时创建的导演账号 ID。方便从申请记录直达账号，也便于审计。
    # 账号被删除后置 NULL（历史仍保留），故 SET NULL。
    created_user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="批准后创建的导演账号 ID；未通过为 NULL",
    )

    # 申请来源 IP（IPv6 最长 45 字符）。用于排查「同一个 IP 批量申请」这类滥用。
    applied_ip: Mapped[Optional[str]] = mapped_column(
        String(45),
        nullable=True,
        comment="申请来源 IP",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_pending(self) -> bool:
        """是否仍待审批。"""
        return self.status == DirectorApplicationStatus.PENDING

    @property
    def is_approved(self) -> bool:
        """是否已批准。"""
        return self.status == DirectorApplicationStatus.APPROVED

# 文件路径: backend/app/models/user.py
# 用途: users 表 —— 注册用户与匿名玩家共用一张表。
#
# 设计说明
# ------------------------------------------------------------------
# 匿名玩家没有用户名与密码（username / password_hash 均为 NULL），
# 仅靠前端本地加密存档识别（见前端 utils/crypto.ts）；
# 注册用户才有登录名与 bcrypt 哈希（见 core/security.hash_password）。
# 因此 username 与 password_hash 都是可空的，唯一约束对 NULL 不生效
# （PostgreSQL 允许多行 NULL），正好满足「多个匿名玩家并存」的需求。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    INITIAL_BALANCE,
    Base,
    CreatedAtMixin,
    IdMixin,
    UserRole,
    string_enum,
)


class User(IdMixin, CreatedAtMixin, Base):
    """用户表。

    ⚠️ 本表未使用 TimestampMixin（即没有 updated_at），与设计文档 5.2.1 的 DDL 一致。
       若需要知道「余额最后一次变动时间」，把基类改成
       class User(IdMixin, TimestampMixin, Base) 即可，无需改其他代码。
    """

    __tablename__ = "users"
    __table_args__ = {"comment": "用户表（注册用户 + 匿名玩家）"}

    # 登录名，最长 32 字符；匿名玩家为 NULL。
    # unique=True + index=True 只生成一个唯一索引（避免 UNIQUE 约束与索引重复），
    # 等价于 DDL 里的 `username VARCHAR(32) UNIQUE` + `CREATE INDEX idx_users_username`。
    username: Mapped[Optional[str]] = mapped_column(
        String(32),
        unique=True,
        index=True,
        nullable=True,
        comment="登录名；匿名玩家为 NULL",
    )

    # bcrypt 哈希（60 字符，留 128 余量以便未来更换算法）；匿名玩家为 NULL。
    password_hash: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
        comment="密码哈希（bcrypt），匿名玩家为 NULL",
    )

    # 角色：player / director / super_director（见 UserRole）
    role: Mapped[UserRole] = mapped_column(
        string_enum(UserRole, length=16, name="user_role"),
        nullable=False,
        default=UserRole.PLAYER,
        server_default=text("'player'"),
        index=True,
        comment="角色：player / director / super_director",
    )

    email: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
        comment="邮箱，可选",
    )

    # 余额：统一用 Numeric(18,4)，避免浮点误差。
    # 默认 100000 虚拟币（server_default 由数据库生成，Python 侧 default 便于对象创建后立即可读）
    balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=INITIAL_BALANCE,
        server_default=text("100000"),
        comment="账户余额（虚拟币）",
    )

    # 断线超过 30 秒冻结资金、禁止交易（设计文档 11.6 断线处理），重连后解冻
    frozen: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="是否冻结（断线超 30 秒冻结，禁止交易）",
    )

    last_login: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="最后登录时间",
    )

    # IPv6 最长 45 字符，IPv4 最长 15 字符
    last_ip: Mapped[Optional[str]] = mapped_column(
        String(45),
        nullable=True,
        comment="最后登录 IP",
    )

    # 重置次数：用于「卸载又装」「实验之路春常在」等成就的计数（设计文档 10.6）
    reset_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="账号重置次数（供成就系统统计）",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_anonymous(self) -> bool:
        """是否为匿名玩家：无用户名即视为匿名。"""
        return self.username is None

    @property
    def is_director(self) -> bool:
        """是否为导演或超级导演。"""
        return self.role in (UserRole.DIRECTOR, UserRole.SUPER_DIRECTOR)

    @property
    def is_super_director(self) -> bool:
        """是否为超级导演（全系统唯一）。"""
        return self.role == UserRole.SUPER_DIRECTOR

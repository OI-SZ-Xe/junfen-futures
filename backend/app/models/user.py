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
#
# 【为什么「冻结」要拆成 frozen / banned 两个字段（关键，勿合并）】
#   frozen ：**断线自动冻结**，由 ws/manager.enforce_offline_policy 写入。
#            离线超过 WS_OFFLINE_FREEZE_S(30s) 置 True，重连后自动置回 False。
#   banned ：**运营封禁**，由超级导演在后台手动写入（api/admin.py），
#            只有同一个人手动解封才会恢复。
#   合并成一个字段会产生一个隐蔽且严重的 bug：
#     ws/manager 在巡检时看到 `user.frozen is True` 会把它认领为「自己冻的」
#     （frozen_by_us = True，以便重连时解冻）。于是被封禁的账号只要断线一次
#     再重连，封禁就被静默解除 —— 玩家完全不需要做任何事就能绕开封禁。
#   拆开后：WS 只碰 frozen，后台只碰 banned，两边互不干扰。
#   禁止交易等门槛必须**同时**检查两者（见 services/trade.place_order）。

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

    # 运营封禁（超级导演在 /api/admin/users/:id/freeze 手动设置）。
    # ⚠️ 与 frozen 刻意分开，原因见文件头「为什么冻结要拆成两个字段」。
    banned: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="是否被封禁（超级导演手动设置，不受断线巡检影响）",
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

    # 统计起点：最近一次账号重置的时刻。NULL 表示从未重置过。
    #
    # ★★ 为什么需要这一列（真实缺口，本步补上）★★
    #   用户需求：「重置会清空排行榜和资金和负债，但不会清除成就」。
    #   但重置**刻意保留结算单**（成就「卸载又装」系列与历史战绩统计都需要它们），
    #   而盈利榜的口径恰恰是 Σ(结算单盈亏 − 手续费)（见 services/leaderboard.py）。
    #   于是出现一个玩家一眼就能看出的矛盾：
    #     · 资金榜：余额回到 100000 → 名次自然洗牌 ✅ 真的清空了
    #     · 盈利榜：结算单还在 → **纹丝不动** ❌ 玩家会问「我重开了怎么榜上还有我」
    #
    #   解决方案就是这一列：保留结算单（历史不丢），但记录一条**统计基准线**，
    #   盈利榜只统计 `stats_reset_at` **之后**的结算单。
    #   效果：重置前赚的 500 不再计入盈利榜 → 重置后显示 0；
    #         而结算单本身仍在，成就判定与「结算记录」页面完全不受影响。
    #
    # ⚠️ 与 reset_count 的区别：
    #     reset_count  回答「重置过几次」（成就用，只增不改）
    #     stats_reset_at 回答「从什么时候开始算」（排行榜用，每次重置覆盖）
    #   两者不可相互推导：reset_count=1 也可能是三个月前重置的。
    stats_reset_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="统计起点（最近一次重置时间）；NULL = 从未重置",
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

    @property
    def can_trade(self) -> bool:
        """当前是否可以交易。

        同时检查两个冻结位：
          · frozen —— 断线超 30 秒（WS 自动）
          · banned —— 运营封禁（超级导演手动）
        任一为真都不允许交易。新增冻结原因时**只能**加到这里，
        不要在业务代码里各写各的判断，否则必然漏掉某一处。
        """
        return not (self.frozen or self.banned)

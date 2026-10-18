# 文件路径: backend/app/models/achievement.py
# 用途: achievements 表（成就定义）+ user_achievements 表（玩家解锁记录）。
#
# 设计说明
# ------------------------------------------------------------------
# - achievements 是**配置表**，由 scripts/seed_data.py 从设计文档 5.3.2 一次性灌入，
#   玩家相关数据只写 user_achievements。
# - trigger 用 JSONB 存触发条件，例如：
#       {"type": "liquidation", "count": 1}
#       {"type": "loss_pct", "value": 0.5}
#       {"type": "leverage", "value": 1000}
#   已确认的 type 取值（设计文档 5.3.2 全部成就 + 2026-10-18 A303 的 8 个量化 type）：
#     liquidation, loan, negative, rooftop, loss_pct, balance_double, profit_pct,
#     balance_zero, daily_profit_pct, daily_loss_pct, win_streak, loss_streak,
#     loss_pct_continue, reopen_within, reset_3_no_buji_no_rooftop, reset_3_all_buji,
#     reset_3_all_rooftop, leverage, leverage_win, leverage_loss, loan_repay_within,
#     interest_over_principal, sell_lowest_3, buy_highest_3, stable_loss_10,
#     no_trade_1h, trade_4h, trade_2_5am, reset, liquidation_within,
#     director_liquidate, insert_liquidation, news_loss, news_reverse_win,
#     # ---- AI 量化（A303，2026-10-18）----
#     strategy_ai_cost_vs_pnl, strategy_status, strategy_running_hours,
#     strategy_all_tiers, strategy_deposit_large, strategy_profit_after_ruin,
#     strategy_hedge_both_losing, strategy_pause_before_black_swan
#   共 42 个（原 34 + 新增 8）。
#   ⚠️ 上面的清单是**注释**，不是真源 —— 真源是 constants.ACHIEVEMENT_TRIGGER_TYPES，
#      且导入期会与下列三张表做一致性自检（不同步直接报错，不会静默）。
#   这些取值属于配置数据、未来还会扩充，故**不做成数据库枚举**，
#   只在 app/constants.py 里维护常量集合，避免每次加成就都要写迁移。
# - user_achievements 使用复合主键 (user_id, achievement_id)：
#   同一成就只会解锁一次，天然幂等，重复发放不会产生脏数据。

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin


class Achievement(IdMixin, CreatedAtMixin, Base):
    """成就定义表（设计文档 5.2.12）。"""

    __tablename__ = "achievements"
    __table_args__ = {"comment": "成就定义表（配置数据）"}

    # 成就代号：全局唯一，业务代码用 code 判断，不要用可变的 name
    code: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
        comment="成就代号（唯一，如 first_liquidation）",
    )

    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="成就名称（展示用，如「第一滴血」）",
    )

    description: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="成就描述文案",
    )

    # 触发条件（JSONB），结构见文件头部说明
    trigger: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="触发条件（JSON，如 {\"type\":\"liquidation\",\"count\":1}）",
    )

    # 隐藏成就：未解锁前不在列表中展示（如「导演亲儿子」）
    hidden: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="是否隐藏成就",
    )


class UserAchievement(Base):
    """玩家成就解锁记录（设计文档 5.2.12）。

    复合主键 (user_id, achievement_id)：
    同一玩家同一成就只可能有一条记录，重复解锁会被主键冲突挡下（幂等）。
    复合主键已对 user_id 建立索引（主键索引最左列），无需再单独建。
    """

    __tablename__ = "user_achievements"
    __table_args__ = {"comment": "玩家成就解锁记录表（复合主键）"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,  # 对应 DDL: idx_user_achievements_user
        comment="用户 ID（主键之一）",
    )

    achievement_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("achievements.id", ondelete="CASCADE"),
        primary_key=True,
        comment="成就 ID（主键之一）",
    )

    unlocked_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="解锁时间",
    )

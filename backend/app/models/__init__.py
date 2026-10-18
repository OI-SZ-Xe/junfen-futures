# 文件路径: backend/app/models/__init__.py
# 用途: 模型包出口。集中导入全部模型类，确保任一入口（Alembic / main.py / 测试）
#       只要 import 本包，所有表都会注册到 Base.metadata 上。
#
# ⚠️ 极其重要：Alembic autogenerate 只会检测「已经导入过」的模型。
#    如果新增模型文件却没在这里导入，alembic revision --autogenerate
#    会生成一个空迁移，而且不会报错——这是最常见的踩坑点。
#    因此 alembic/env.py 里应写 `import app.models  # noqa: F401`，
#    而不是逐个导入具体模块。
#
# 表清单（18 张，对应设计文档 5.2 的 15 个 DDL 小节 + 成就关联表 + 导演申请表 + 频道账户表）
# ------------------------------------------------------------------
#   users                 用户
#   channels              频道
#   channel_members       频道成员（复合主键）
#   channel_accounts      频道账户（频道内独立钱包，与 users.balance 并行）
#   orders                订单
#   trades                成交
#   positions             持仓
#   settlements           结算单
#   loans                 贷款
#   ticks                 行情 tick（高频，无外键）
#   news                  新闻/公告
#   channel_events        频道事件
#   achievements          成就定义
#   user_achievements     玩家成就（复合主键）
#   audit_logs            操作审计日志（无外键）
#   rooftop_records       上天台记录
#   director_logs         导演操作日志
#   director_applications 导演申请与审批历史（P24）

from __future__ import annotations

# 基类与公共工具（Base 从 core/database.py 转出，全局唯一）
from app.models.base import (
    INITIAL_BALANCE,
    Base,
    ChannelMemberRole,
    ChannelMode,
    ChannelStatus,
    CreatedAtMixin,
    DirectorApplicationStatus,
    EventType,
    IdMixin,
    LoanStatus,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    PositionStatus,
    RooftopReason,
    SettlementReason,
    StrategyLogKind,
    StrategyStatus,
    TimestampMixin,
    UpdatedAtMixin,
    UserRole,
    string_enum,
)
from app.models.achievement import Achievement, UserAchievement
from app.models.audit import AuditLog
from app.models.channel import Channel, ChannelAccount, ChannelMember
from app.models.director_application import DirectorApplication
from app.models.director_log import DirectorLog
from app.models.event import ChannelEvent
from app.models.loan import Loan
from app.models.news import News
from app.models.order import Order
from app.models.position import Position
from app.models.rooftop import RooftopRecord
from app.models.settlement import Settlement
from app.models.strategy import Strategy, StrategyLog, StrategyUnlock
from app.models.tick import Tick
from app.models.trade import Trade
from app.models.user import User

__all__ = [
    # ---- 基础设施 ----
    "Base",
    "IdMixin",
    "CreatedAtMixin",
    "UpdatedAtMixin",
    "TimestampMixin",
    "string_enum",
    "INITIAL_BALANCE",
    # ---- 枚举 ----
    "UserRole",
    "ChannelMode",
    "ChannelStatus",
    "ChannelMemberRole",
    "OrderSide",
    "OrderType",
    "OrderStatus",
    "PositionSide",
    "PositionStatus",
    "LoanStatus",
    "SettlementReason",
    "EventType",
    "RooftopReason",
    "DirectorApplicationStatus",
    "StrategyStatus",
    "StrategyLogKind",
    # ---- 数据表 ----
    "User",
    "Channel",
    "ChannelAccount",
    "ChannelMember",
    "Order",
    "Trade",
    "Position",
    "Settlement",
    "Loan",
    "Tick",
    "News",
    "ChannelEvent",
    "Achievement",
    "UserAchievement",
    "AuditLog",
    "RooftopRecord",
    "DirectorLog",
    "DirectorApplication",
    # ---- AI 量化策略（2026-10-16）----
    "Strategy",
    "StrategyUnlock",
    "StrategyLog",
]

# 文件路径: backend/app/models/base.py
# 用途: ORM 基类出口、公共字段 Mixin、共享枚举与列类型工厂。
#
# 设计要点（重要，勿随意改动）
# ------------------------------------------------------------------
# 1) Base 复用 app/core/database.py 中的 DeclarativeBase，**不重复定义**。
#    全项目只能有一个 Base.metadata，否则 Alembic autogenerate 会漏表：
#    它只会扫描自己拿到的那一份 metadata。
#
# 2) Mixin 拆成三块，而不是单一 TimestampMixin：
#    - 设计文档 5.2 的 DDL 里，绝大多数表只有 created_at（没有 updated_at）；
#    - 高频写入表（ticks / news）连 created_at 都没有，只有 epoch 毫秒的 ts；
#    - 需要 id + created_at + updated_at 三件套时，直接
#      class Foo(IdMixin, TimestampMixin, Base) 即可。
#    这样既满足「公共字段 Mixin」的需求，又不会给每张表都硬塞无用的列。
#
# 3) 枚举一律以 VARCHAR + CHECK 约束存字符串（native_enum=False），
#    不使用 PostgreSQL 原生 ENUM 类型：
#    原生 ENUM 增删枚举值需要 ALTER TYPE，迁移麻烦且不能在事务里随意改；
#    VARCHAR + CHECK 与设计文档 DDL 的 VARCHAR/CHAR 类型也完全一致。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum as PyEnum
from typing import Final, Type

from sqlalchemy import BigInteger, DateTime, Enum, func
from sqlalchemy.orm import Mapped, mapped_column

# 唯一的声明式基类（含命名规范约定，见 core/database.py）
from app.core.database import Base

__all__ = [
    # 基类与 Mixin
    "Base",
    "IdMixin",
    "CreatedAtMixin",
    "UpdatedAtMixin",
    "TimestampMixin",
    # 工具
    "string_enum",
    "INITIAL_BALANCE",
    # 枚举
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
]


# ===========================================================================
# 公共常量
# ===========================================================================
# 初始资金 100000 虚拟币。
# 与设计文档 5.2 的 DDL DEFAULT 100000、以及 settings.INITIAL_BALANCE 保持一致。
# 注意：这里的 server_default 必须是字面量，否则 Alembic 生成的迁移脚本会依赖运行环境。
INITIAL_BALANCE: Final[Decimal] = Decimal("100000")


# ===========================================================================
# 列类型工厂
# ===========================================================================
def string_enum(enum_cls: Type[PyEnum], *, length: int, name: str) -> Enum:
    """构造「以字符串存储」的枚举列类型（VARCHAR(length) + CHECK 约束）。

    :param enum_cls: Python 枚举类（必须继承 str 与 Enum）
    :param length:   VARCHAR 长度，取设计文档 DDL 中该列的长度
    :param name:     CHECK 约束名（配合 naming_convention 生成 ck_<表名>_<name>）

    两个关键参数：
    - native_enum=False：不在 PG 里创建原生 ENUM 类型，改用 VARCHAR + CHECK。
    - values_callable：让数据库存 "buy" 这类**小写值**，而不是 Python 成员名 "BUY"。
      不加这一项，SQLAlchemy 默认存的是成员名，会与设计文档 DDL 的取值对不上。
    """
    return Enum(
        enum_cls,
        native_enum=False,
        length=length,
        name=name,
        create_constraint=True,
        validate_strings=True,
        values_callable=lambda cls: [member.value for member in cls],
    )


# ===========================================================================
# 公共字段 Mixin
# ===========================================================================
class IdMixin:
    """BIGSERIAL 自增主键。

    对应设计文档 DDL 的 `id BIGSERIAL PRIMARY KEY`：
    BigInteger + primary_key + autoincrement，PostgreSQL 会生成 BIGSERIAL。

    ⚠️ 复合主键的表（channel_members、user_achievements）**不要**继承本 Mixin，
       它们的 id 由多列组合而成，没有单独的自增主键。
    """

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
        comment="主键",
    )


class CreatedAtMixin:
    """创建时间：DATETIME NOT NULL DEFAULT NOW()。

    server_default=func.now() 让默认值由数据库生成，
    即使业务代码漏传、或直接用 SQL 插入，时间也不会为 NULL。
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )


class UpdatedAtMixin:
    """更新时间：DATETIME NOT NULL DEFAULT NOW()，行更新时自动刷新。

    - server_default：插入时的初值
    - onupdate：ORM 通过 UPDATE 语句修改该行时自动写入当前时间
    """

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class TimestampMixin(CreatedAtMixin, UpdatedAtMixin):
    """常用组合：created_at + updated_at。

    设计文档 5.2 的多数表并没有 updated_at，所以默认不启用；
    需要审计「最后一改是什么时候」的表（如 users 的余额变化）可显式继承本 Mixin：

        class User(IdMixin, TimestampMixin, Base):
            __tablename__ = "users"
            # 其余字段照常声明，id / created_at / updated_at 由 Mixin 提供
    """


# ===========================================================================
# 共享枚举
# 取值全部来自设计文档已确认的规则，未使用任何臆测值。
# ===========================================================================
class UserRole(str, PyEnum):
    """用户角色（设计文档 4.2 权限矩阵）。

    文档原文：| player | 交易 | / | director | 管理频道 | / | super_director | 管理所有 |
    """

    PLAYER = "player"
    DIRECTOR = "director"
    SUPER_DIRECTOR = "super_director"


class ChannelMode(str, PyEnum):
    """频道模式（设计文档 3 / 5.2.2，DDL 为 CHAR(1)）。"""

    A = "A"  # 纯随机模拟器，开放式沙盒
    B = "B"  # 导演控制趋势 + 随机扰动
    C = "C"  # 导演全手动控制价格


class ChannelStatus(str, PyEnum):
    """频道状态（设计文档 11.4 频道状态切换）。

    流转：waiting → running → paused ⇄ running → ended
    DDL 默认值为 'waiting'。
    """

    WAITING = "waiting"  # 等待中（已创建，未开始）
    RUNNING = "running"  # 进行中
    PAUSED = "paused"    # 已暂停
    ENDED = "ended"      # 已结束


class ChannelMemberRole(str, PyEnum):
    """频道内成员角色（设计文档 11.7 玩家权限）。

    文档原文：「频道内有交易者和观察者两种角色」。
    注意：导演不属于频道成员，其身份记在 channels.director_id。
    """

    TRADER = "trader"        # 交易者：可交易
    SPECTATOR = "spectator"  # 观察者：只看行情与排行榜，不可交易


class OrderSide(str, PyEnum):
    """订单 / 成交方向（设计文档 8.1 下单）。

    文档伪代码：side=side，市价单成交后 Position.side = "long" if side == "buy" else "short"。
    即：订单与成交用 buy/sell，持仓与结算用 long/short。
    """

    BUY = "buy"
    SELL = "sell"


class OrderType(str, PyEnum):
    """订单类型（设计文档 6.5 订单类型）。"""

    MARKET = "market"  # 市价单：立即按当前价成交
    LIMIT = "limit"    # 限价单：挂单，有效期 3 分钟


class OrderStatus(str, PyEnum):
    """订单状态（设计文档 8.1，DDL 默认 'pending'）。

    - market 单在下单瞬间即置为 filled
    - limit 单先为 pending，3 分钟未成交则置为 expired
    """

    PENDING = "pending"      # 待成交（限价单挂单中）
    FILLED = "filled"        # 已成交
    CANCELLED = "cancelled"  # 用户主动撤单
    EXPIRED = "expired"      # 限价单超时（3 分钟）


class PositionSide(str, PyEnum):
    """持仓方向（设计文档 9.1 持仓计算）。

    文档伪代码：if position.side == "long": pnl = (current - entry) * qty
                else: pnl = (entry - current) * qty
    """

    LONG = "long"    # 多头（买入开仓）
    SHORT = "short"  # 空头（卖出开仓）


class PositionStatus(str, PyEnum):
    """持仓状态（设计文档 9.1，DDL 默认 'open'）。"""

    OPEN = "open"      # 持仓中
    CLOSED = "closed"  # 已平仓（含爆仓强平）


class LoanStatus(str, PyEnum):
    """贷款状态（设计文档 10.3 还款，DDL 默认 'active'）。

    文档伪代码：loan.status = "repaid"（还清时）。
    逾期不单独设状态：靠 due_at + status='active' 判定（见 10.4 逾期检查）。
    """

    ACTIVE = "active"  # 未还清
    REPAID = "repaid"  # 已还清


class SettlementReason(str, PyEnum):
    """结算原因（设计文档 8.2 平仓）。

    文档伪代码：close_position(..., reason="manual") 与 reason="liquidated"。
    """

    MANUAL = "manual"          # 用户手动平仓
    LIQUIDATED = "liquidated"  # 爆仓 / 导演强制平仓


class EventType(str, PyEnum):
    """事件类型（设计文档 5.3 事件触发、7.6）。

    文档原文：EVENT_TYPES = ["quiz", "monthly", "final", "adaptive", "black_swan"]
    注意是 black_swan（带下划线），不是 blackswan。
    """

    QUIZ = "quiz"            # 小测
    MONTHLY = "monthly"      # 月考
    FINAL = "final"          # 期末
    ADAPTIVE = "adaptive"    # 适应性考试
    BLACK_SWAN = "black_swan"  # 黑天鹅


class RooftopReason(str, PyEnum):
    """上天台原因（设计文档 8.3 强平）。

    文档伪代码：trigger_rooftop(db, user, reason="liquidation_insufficient")
    目前仅确认这一个取值；后续贷款逾期等路径如需新增，在此补充即可。
    """

    LIQUIDATION_INSUFFICIENT = "liquidation_insufficient"  # 爆仓后仍资不抵债


class DirectorApplicationStatus(str, PyEnum):
    """导演申请审批状态（待确认项 P24：导演注册与审批）。

    设计文档只说「导演是独立注册的账号，需要管理员审批」，未定义状态取值。
    这里按最经典的三态审批流实现，不额外发明「撤回」等状态：

        pending（待审批） ──批准──> approved（已通过）
                 └────拒绝──> rejected（已拒绝）

    ⚠️ 被拒绝后允许用**同一用户名**重新申请，因此该列（或 username 列）
       都不能建唯一约束 —— 「同一用户名只能有一条待审批申请」这条规则
       由 API 层在事务内校验（见 api/admin.py 的 _ensure_no_active_application）。
    """

    PENDING = "pending"    # 待审批
    APPROVED = "approved"  # 已通过（已据此创建导演账号）
    REJECTED = "rejected"  # 已拒绝


class StrategyStatus(str, PyEnum):
    """AI 策略实例状态（AI 量化策略，2026-10-16）。

    状态机（**只允许下面这些迁移**，API 层按它做前置校验）：

        idle         创建后的初始态（池子已有钱，但 AI 还没开始跑）
          │ start
          ▼
        running ⇄ paused         pause / resume
          │           │
          │           └─ stop ──┐
          ├─ stop ─────────────► stopped（终态，持仓清空后才能进）
          │
          ├─ 算力耗尽 ────────► insufficient_funds（**可从它 resume**）
          │
          └─ 策略仓爆仓 ──────► liquidated（终态，池子归零）

    ★★ `insufficient_funds` 与 `paused` 为什么**不能合并**：
      两者对玩家的**下一步动作**完全不同 ——
        · paused    = 玩家自己按的暂停，按「恢复」就能继续；
        · insufficient_funds = 钱烧完了，按「恢复」也没用，**必须先入金**。
      合并成一个状态的话，前端只能统一显示「已暂停」，
      玩家点恢复 → 后端拒绝 → 他会以为是自己没权限或者系统坏了。
      分开之后前端可以只给一个「入金」按钮，把该做的事直接摆在脸上。

    ★★ `liquidated` 为什么是终态而不回到 idle：
      爆仓意味着**池子归零**，AI 在这轮里已经被证明是亏的；
      让它回到 idle 会让玩家反复点「启动」看它再爆一次，
      把一次失败的决策变成一台老虎机。
    """

    IDLE = "idle"                                  # 已创建，未启动
    RUNNING = "running"                            # AI 正在每分钟分析
    PAUSED = "paused"                              # 玩家手动暂停 / 离线自动暂停
    STOPPED = "stopped"                            # 已停止（终态，不可再启动）
    LIQUIDATED = "liquidated"                      # 策略仓爆仓（终态）
    INSUFFICIENT_FUNDS = "insufficient_funds"      # 算力耗尽（可入金后 resume）


class StrategyLogKind(str, PyEnum):
    """策略运行日志的分类（对应 strategy_logs.kind）。

    ★ 为什么要分类而不是一律写 message：
      运行面板要按类别上图标 / 过滤，而「AI 说了什么」（signal）、
      「实际做了什么」（order）、「出错了」（error）、「系统干预」（system）
      这四类在界面上**必须能分开看**：
      把 error 混进 signal 流里，玩家会以为自己看到的每条都是 AI 的判断，
      从而高估 AI 的可靠性 —— 而这套玩法的教育目标恰恰是「AI 不是必胜的」。
    """

    SIGNAL = "signal"  # AI 的每一次判断（含 hold）
    ORDER = "order"    # 实际下单 / 平仓
    ERROR = "error"    # 单次运行异常（不影响其他策略）
    SYSTEM = "system"  # 系统干预（离线暂停 / 算力耗尽 / 爆仓）


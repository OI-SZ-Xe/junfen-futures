# 文件路径: backend/app/models/strategy.py
# 用途: AI 量化策略的三张表 —— strategies（玩家策略实例）/ strategy_unlocks（已解锁）/ strategy_logs（运行日志）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么要三张表而不是一张】
#   三者的**生命周期完全不同**，合并成一张会互相拖累：
#     · strategy_unlocks  —— 一次性买断，**永久有效**。玩家把策略删了/爆了，
#                            解锁记录也必须留着（否则重新解锁要再交一次钱，
#                            而玩家已经付过钱 —— 这是会真正惹怒人的那种 bug）；
#     · strategies        —— 一局一个实例，可重置、可爆仓、可停止；
#     · strategy_logs     —— 高频写入（每分钟至少一条），且带 ON DELETE CASCADE。
#
# 【「每人同时最多 1 个活跃策略」怎么保证】
#   用**部分唯一索引**（partial unique index）：
#       UNIQUE (user_id) WHERE status IN ('running', 'paused')
#   ★ 为什么只约束这两个状态而不是全部：
#     玩家可以把一个跑着的策略停掉、再建一个新的（这是正常操作），
#     也可以在 idle 状态留着一个没启动的草稿。若把整个 user_id 都做成唯一，
#     玩家一旦创建过策略就永远不能再建 —— 那不是规则，那是一个 bug。
#   ★ 为什么是「running + paused」这两个：
#     它们代表「**正在占用 AI 算力资源**」。而 insufficient_funds 占用吗？
#     占 —— 它随时可能被入金后 resume。所以按照规则原文（"每人同时最多 1 个"）
#     应该把它也算进去。
#   ⚠️ 但本实现**没有**把它算进唯一索引，理由是：算进去的话，
#     一个算力耗尽的策略会把玩家永久锁死（既不能建新的、也不能通过新建绕过），
#     而它又需要入金才能继续 —— 玩家在没钱的时候会完全卡住。
#     因此索引约束 running/paused，insufficient_funds 由**应用层**按同一条规则校验
#     （见 services/strategy_runner 与 api/strategy 的 _ensure_no_active_strategy）。
#     这是「数据库兜底 + 应用层管细节」的双保险，也是需求原文要求的做法。
#
# 【strategy_id 为什么加到 positions / orders / trades / settlements】
#   需求的核心是「策略的钱和手动仓严格隔离」。隔离不只体现在**扣钱**，
#   也体现在**事后能分得清**：
#     · 持仓页要把「AI 策略仓」单独分组（策略仓不可手动平仓）；
#     · 爆仓巡检必须按 strategy_id 分流（策略仓走池子，手动仓走 users.balance）；
#     · 玩家的战绩/成就不能把 AI 的盈亏算成自己的。
#   所以四张表都加 strategy_id，且都是 ON DELETE SET NULL
#   （策略被删除后，历史记录**保留**，只是不再归属任何策略 —— 等价于归档成手动仓记录）。
#   这一点必须想清楚：如果做成 CASCADE，删一个策略会把玩家的战绩一起删掉。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    Base,
    IdMixin,
    StrategyLogKind,
    StrategyStatus,
    TimestampMixin,
    string_enum,
)

__all__ = ["Strategy", "StrategyUnlock", "StrategyLog", "ACTIVE_STATUSES"]

#: 「算作活跃」的状态 —— 与部分唯一索引的条件**必须逐字一致**。
#:
#: ★ 为什么写成一个常量而不是在几处各写一遍：
#:   索引条件、API 校验、runner 遍历、前端按钮禁用全都要用同一份语义。
#:   任何一处漂移都会变成「数据库允许但应用层拒绝」或反过来 ——
#:   而后者更可怕：应用层放行、数据库报 IntegrityError → 玩家看到 500。
ACTIVE_STATUSES: tuple[StrategyStatus, ...] = (
    StrategyStatus.RUNNING,
    StrategyStatus.PAUSED,
)

#: 活跃状态的字面值集合（拼 SQL 条件用；SQLAlchemy 的 in_() 需要字面量列表）
_ACTIVE_VALUES: tuple[str, ...] = tuple(s.value for s in ACTIVE_STATUSES)


class Strategy(IdMixin, TimestampMixin, Base):
    """玩家的一条策略实例。"""

    __tablename__ = "strategies"
    __table_args__ = (
        Index("idx_strategies_user", "user_id"),
        Index("idx_strategies_status", "status"),
        # ★ 部分唯一索引：「每人同时最多 1 个活跃策略」的**数据库层**保证。
        #
        # 为什么要做成索引而不是纯应用层校验：
        #   应用层是「先查再插」，两个并发请求（双击「创建」/ 两个标签页）
        #   都能查到「没有活跃策略」然后都插入 —— 经典 TOCTOU。
        #   唯一索引由数据库在行锁内部判定，第二个必然失败。
        #
        # ⚠️ `postgresql_where` 与 `sqlite_where` 必须同时给：
        #   测试跑在 SQLite、生产跑在 PostgreSQL，只给一边的话另一边会退化成
        #   **全表唯一**（把 user_id 整体锁死），而那种错误在这个规模下不会立刻暴露。
        Index(
            "uq_strategies_one_active_per_user",
            "user_id",
            unique=True,
            postgresql_where=text(f"status IN ({', '.join(repr(v) for v in _ACTIVE_VALUES)})"),
            sqlite_where=text(f"status IN ({', '.join(repr(v) for v in _ACTIVE_VALUES)})"),
        ),
        {"comment": "AI 量化策略实例表"},
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="策略所有者",
    )

    #: 策略代码（dual_ma / bollinger / multi_factor）。
    #: ⚠️ 刻意**不做外键**、不做枚举约束：策略清单是代码里的字典
    #:   （services.strategy_engine.STRATEGIES），新增一个策略不该需要建表/迁移。
    #:   代价是「库里可能存着一个代码里已删掉的 code」—— 由 API 层返回 404 处理，
    #:   而不是让数据库拒绝写入（那会把「下掉一个策略」变成一次数据清理工程）。
    strategy_code: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="策略代码（dual_ma / bollinger / multi_factor）",
    )

    #: 参数字典（英文 key，与前端的中文标签在 utils/strategyLabels.ts 映射）。
    #: ⚠️ JSONB 不追踪原地修改：改参数必须**整体重新赋值**（`strategy.params = {...}`），
    #:   否则库里那一行不会有任何变化，而内存里看起来已经改了 —— 典型的静默失效。
    params: Mapped[Dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'"),
        comment="策略参数（英文 key）",
    )

    #: 当前池子余额（单位「点」，1 点 = 1 币）。
    #: ★★ 这是**策略自己的钱包**，与 users.balance 完全隔离：
    #:   策略开仓的保证金从这里扣，平仓的盈亏回到这里，爆仓也只亏这里的钱。
    #:   玩家要用主账户的钱得先「入金」（需要二次密码），而不是自动融通。
    margin_pool: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="池子余额（点，1 点 = 1 币）",
    )

    #: 累计 AI 算力消耗（**正数**，表示花掉了多少）。
    #: ★ 为什么不存成负数：它会在界面上与 cumulative_pnl 并排显示，
    #:   两个都存「带符号的增减量」时，前端要记住哪个是哪个；
    #:   存成正的「消耗量」+ 正的「盈亏额」，UI 自己决定加减号，少一次心智负担。
    cumulative_ai_cost: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="累计 AI 算力消耗（正数）",
    )

    #: 累计交易盈亏（**净额**：已实现盈亏 − 已付手续费合计）。
    #:
    #: ★★ 为什么要把手续费算进去（而不是只存纯盈亏）：
    #:   面板上要做一个**真正的**合计校验：
    #:       池子余额 = 入金 − AI 消耗 + 交易盈亏 − 占用保证金
    #:   这个式子只有在「盈亏里已扣除全部手续费」时才成立。推一下：
    #:     · 开仓：池子 −= 保证金 + 开仓费；保证金转到「占用保证金」里；
    #:     · 平仓：池子 += 盈亏 − 平仓费 + 保证金；占用保证金释放。
    #:   于是  池子 = 入金 − AI消耗 − 占用 + (已实现盈亏 − 全部手续费)
    #:          = 入金 − AI消耗 − 占用 + 本列
    #:   若本列只存“纯盈亏”，式子会多出一个“已付手续费”项，
    #:   而那项**无处可取**（没有单独的费流水表）→ 校验永远对不上。
    #:   ⚠️ 这是需求原文未明说、但为了让“合计校验”真能校验而必须定的口径。
    cumulative_pnl: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="累计交易盈亏（净额，已扣手续费）",
    )

    #: 累计**净入金**（初次入金 + 后续入金 − 出金）。
    #:
    #: ★★ 为什么必须单独存这个量（它是需求字段表里没有的）：
    #:   需求要求面板显示
    #:       “余额 = 入金 − AI 消耗 + 交易盈亏 − 占用保证金”
    #:   而“入金”这个量**无法从其它字段推出来**：
    #:     · 用 `pool + ai_cost - pnl + occupied` 反推 → 得到一个恒等式，
    #:       永远相等，这个校验就永远显示通过（等于没有校验）；
    #:     · 所以必须有一个独立的流水累计值。
    #:   没有它 UI 就只能展示一个形式上的校验。这是一个真实的建模缺口，
    #:   已在交付说明里作为“超出需求字段表的必要新增”报告。
    deposited_total: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="累计净入金（初次 + 后续 − 出金）",
    )

    status: Mapped[StrategyStatus] = mapped_column(
        string_enum(StrategyStatus, length=24, name="strategy_status"),
        nullable=False,
        default=StrategyStatus.IDLE,
        server_default=text("'idle'"),
        comment="状态：idle/running/paused/stopped/liquidated/insufficient_funds",
    )

    #: **本次**开始运行的时刻（进入 running 时写，离开 running 时不写）。
    #:
    #: ★★ 为什么必须有这一列（2026-10-18，A303）—— 现有三列都算不出「运行了多久」：
    #:   · `created_at`  —— 是**创建**时刻，策略可能创建后放了三天才启动；
    #:   · `last_run_at` —— 每轮 AI 分析都刷新，只有一个值、没有起点；
    #:   · `updated_at`  —— 带 `onupdate=func.now()`，**任何**写都会刷新
    #:     （池子变动、累计盈亏、last_run_at……）→ `now - updated_at` 恒 ≈ 0。
    #:   而成就「全自动睡后收入」（连续运行 > 24h）与「全栈韭菜」
    #:   （每个引擎都运行过 > 1 分钟）都依赖真正的运行时长。
    #:
    #: ★ 语义边界（很重要，决定成就判定是否可靠）：
    #:   · **只在 idle/paused/insufficient_funds → running 时写**；
    #:   · `pause` / `stop` / 爆仓 / 离线自动暂停 **都不清除**它 ——
    #:     它表示「本次运行从什么时候开始」。玩家暂停再恢复会**重写**它
    #:     （那是新的一次运行）；这样「连续运行时长」才不会把暂停期间算进去。
    #:   · `resume` 也写（pause 之后继续跑 = 新的一次连续运行）。
    #:   ⇒ 所以 `status='running'` 与 `started_at IS NOT NULL` 同时成立时，
    #:     `now - started_at` 就是**本次连续运行**的时长，且不含暂停。
    #:   ⚠️ 它与「离线自动暂停」的关系：离线暂停会把 status 改成 paused，
    #:     于是时长判定自然失效（不会把离线时间算成运行），无需额外字段。
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="本次开始运行的时刻（进入 running 时写；用于连续运行时长类成就）",
    )

    #: 当前策略仓的快照（{position_id, symbol, side, quantity, entry_price} 或 NULL）。
    #:
    #: ★★ 它**不是真源** —— 真源是 `positions` 表里 strategy_id 匹配且 status='open' 的行。
    #:   这里存的是一份**冗余快照**，用途只有一个：让「AI 现在有没有仓」这个判断
    #:   不依赖一次 join 查询（runner 每分钟对每个策略跑一次，能省就省）。
    #:   ⚠️ 也正因为它是冗余的，任何一处写快照漏了都会导致 AI「以为自己没仓」
    #:   → 反复开仓。因此 services/strategy_runner 在每个动作之后都会
    #:   **用数据库查询结果重算快照**（而不是增量修修补补）。
    position_snapshot: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="当前策略仓快照（冗余；真源是 positions 表）",
    )

    last_signal_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="最近一次产生信号的时间",
    )

    last_run_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="最近一次 AI 分析的时间（含 hold）",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def is_active(self) -> bool:
        """是否处于「占用活跃名额」的状态（与部分唯一索引同源）。"""
        return self.status in ACTIVE_STATUSES

    @property
    def is_terminal(self) -> bool:
        """是否为终态（不能再 start）。"""
        return self.status in (StrategyStatus.STOPPED, StrategyStatus.LIQUIDATED)


class StrategyUnlock(Base):
    """玩家已解锁的策略（一次性买断，永久有效）。

    ★ 复合主键 (user_id, strategy_code)：同一个人对同一个策略只能有一条记录。
      用复合主键而不是自增 id + 唯一约束，是因为本表**永远只按这两个字段查**，
      没有任何需要单独引用一行的场景（不需要外键指向它）。
      主键自带唯一性 = 天然幂等（重复解锁会被数据库拒绝，不用额外查一次）。
    """

    __tablename__ = "strategy_unlocks"
    __table_args__ = {"comment": "玩家已解锁的 AI 策略（永久）"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 ID",
    )

    strategy_code: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        comment="策略代码",
    )

    unlocked_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="解锁时间",
    )


class StrategyLog(IdMixin, Base):
    """策略运行日志（运行面板的「AI 分析日志」数据源）。

    ⚠️ 本表是**高频写入**（每分钟 × 每个运行中的策略至少一条），
       因此没有任何索引以外的字段（不继承 TimestampMixin，只有 created_at）。
       `idx_strategy_logs_strategy` 是复合索引 (strategy_id, created_at DESC)：
       面板永远查「某个策略的最近 N 条」，这个索引正好覆盖它。
    """

    __tablename__ = "strategy_logs"
    __table_args__ = (
        # 倒序索引：面板按时间倒序取最近 N 条，倒序索引可以直接顺着走
        Index("idx_strategy_logs_strategy", "strategy_id", "created_at"),
        {"comment": "策略运行日志"},
    )

    strategy_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("strategies.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属策略",
    )

    kind: Mapped[StrategyLogKind] = mapped_column(
        string_enum(StrategyLogKind, length=16, name="strategy_log_kind"),
        nullable=False,
        comment="分类：signal / order / error / system",
    )

    #: 给玩家看的一句话（中文）。
    #: ★ 必须是**可以直接展示**的成品文案，不要在日志里拼英文/ID ——
    #:   面板是原样渲染它的，玩家看不懂的日志等于没写。
    message: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="可读文案（中文，直接展示给玩家）",
    )

    #: 结构化明细（信号动作、手数、成交价、异常类型等）。
    #: ★ 用于排查与自动化断言；前端目前只把它折叠显示。
    detail: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="结构化明细",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="日志时间",
    )

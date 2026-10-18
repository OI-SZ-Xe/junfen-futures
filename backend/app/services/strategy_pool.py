# 文件路径: backend/app/services/strategy_pool.py
# 用途: **策略池钱包**（strategies.margin_pool）的唯一读写入口 —— 与 services/wallet.py 平行的第二套钱包。
#
# 为什么需要单独一个钱包层（而不是复用 wallet.py）
# ------------------------------------------------------------------
#   services/wallet.py 管理的是「用户 + 频道」两个域：
#       channel_id=None → users.balance
#       channel_id=数字 → channel_accounts.balance
#   而策略池是**第三种钱**：它属于某条策略，不属于某个频道，也不等于用户余额。
#
#   硬要把它塞进 wallet.py 会得到一个 `wallet(strategy_id=...)` 的分支，
#   而 wallet.py 里每个函数的第一句都是「你在哪个域」——
#   三个域混在两套概念里，最容易出的错是**钱进错了口袋**，
#   而两边的数字都是合法的，**不会报错**。
#
#   因此这里单独一个文件，规则只有一条：
#       「策略的钱只能按 strategy_id 走」
#
# 并发安全（与 wallet.py 完全同一套思路，理由也一样，不再重复长篇论证）
# ------------------------------------------------------------------
#   · `add_pool`    —— 原子 `SET margin_pool = margin_pool + :delta`（修 lost update）
#   · `deduct_pool` —— 原子 + 守卫 `WHERE margin_pool >= :amt`（修 TOCTOU 超扣）
#   · `lock_pool_row` —— SELECT ... FOR UPDATE（PG 生效，SQLite 静默忽略）
#
#   ★ 为什么策略也需要这一套：runner 是每分钟一次，看起来“不会并发”。
#     但同一个策略的**入金 / 出金 / 手动停止**都是玩家点的 HTTP 请求，
#     完全可能与 runner 的那一分钟撞上。而撞上的后果是钱算错 ——
#     这类 bug 不会稳定复现，只会表现成「我那 100 点去哪了」。
#
# 【只 flush，不 commit】
#   与 services/trade、position 一致：事务边界由调用方（API / 调度任务）掌握。

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ErrorCode
from app.models.strategy import Strategy
from app.services.position import money

__all__ = [
    "InsufficientPoolError",
    "get_pool_balance",
    "add_pool",
    "deduct_pool",
    "lock_pool_row",
]


class InsufficientPoolError(AppException):
    """策略池余额不足。

    ★ 为什么不复用 `InsufficientBalanceError`（对外码 INSUFFICIENT_BALANCE）：
      那是「你主账户的钱不够」，前端会提示玩家去充值/还款；
      而这里不够的是**策略池**，玩家的正确动作是「给策略入金」。
      两者提示完全不同 —— 混用会让玩家往主账户里充钱，然后发现还是不行。
    """

    code: str = ErrorCode.STRATEGY_POOL_INSUFFICIENT
    message: str = "策略池余额不足"
    status_code: int = 400

    def __init__(
        self,
        message: str = "策略池余额不足",
        *,
        strategy_id: Optional[int] = None,
        available: Optional[float] = None,
        required: Optional[float] = None,
    ) -> None:
        super().__init__(
            message,
            detail={
                "strategy_id": strategy_id,
                "available": available,
                "required": required,
            },
        )


async def get_pool_balance(session: AsyncSession, strategy: Strategy) -> Decimal:
    """读策略池余额（从数据库读，不信 ORM 对象上的旧值）。

    ★ 为什么要重新读而不是直接 `strategy.margin_pool`：
      `update(...).execution_options(synchronize_session=False)` 不会同步 ORM 对象
      （见 wallet._apply_delta 的说明）。若本函数返回 ORM 属性，
      在「刚扣过款」之后拿到的会是扣款前的值 —— 看起来完全正常，只是数字是旧的。
    """
    value = (
        await session.execute(
            select(Strategy.margin_pool).where(Strategy.id == strategy.id)
        )
    ).scalar_one_or_none()
    if value is None:
        raise AppException(
            "策略不存在，无法读取池子余额（数据不一致）",
            code=ErrorCode.STRATEGY_NOT_FOUND,
            status_code=404,
            detail={"strategy_id": strategy.id},
        )
    # 同步回 ORM 对象（调用方后续可能直接读属性）
    strategy.margin_pool = money(value)
    return money(value)


async def add_pool(
    session: AsyncSession,
    strategy: Strategy,
    amount: Decimal,
) -> Decimal:
    """增减池子余额（`amount` 可为负），返回**新余额**。

    ★ 为什么返回新余额：与 wallet.add_balance 同一理由 ——
      写完之后去读 ORM 属性会拿到旧值（synchronize_session=False），
      而那个值看起来完全合法，只是错的。让调用方没有机会读错。
    """
    delta = money(amount)
    new_value = await _apply_pool_delta(session, strategy, delta, guard=None)
    if new_value is None:  # pragma: no cover - 只可能是策略被删除
        raise AppException(
            "策略不存在，无法变更池子余额（数据不一致）",
            code=ErrorCode.STRATEGY_NOT_FOUND,
            status_code=404,
            detail={"strategy_id": strategy.id},
        )
    return new_value


async def deduct_pool(
    session: AsyncSession,
    strategy: Strategy,
    amount: Decimal,
) -> Decimal:
    """**带守卫的原子扣款**：池子不够则一分不扣并抛 InsufficientPoolError。

    :raises ValueError:             amount 不是正数（编程错误）
    :raises InsufficientPoolError:  池子余额不足
    """
    value = money(amount)
    if value <= 0:
        raise ValueError(
            f"deduct_pool 的金额必须为正，收到 {value}（需要加钱请用 add_pool）"
        )

    new_value = await _apply_pool_delta(session, strategy, -value, guard=value)
    if new_value is None:
        current = await get_pool_balance(session, strategy)
        raise InsufficientPoolError(
            f"策略池余额不足：需要 {value}，当前 {current}",
            strategy_id=strategy.id,
            available=float(current),
            required=float(value),
        )
    return new_value


async def _apply_pool_delta(
    session: AsyncSession,
    strategy: Strategy,
    delta: Decimal,
    *,
    guard: Optional[Decimal],
) -> Optional[Decimal]:
    """内部：单条原子 UPDATE 改 margin_pool，返回新余额（None = 未命中）。

    ★ 为什么是「一条 UPDATE」而不是 Python 里的读写：
      与 wallet._apply_delta 完全同一件事（lost update），不再重复论证。
    ★ 为什么更新后还要一条 SELECT：
      要返回新余额，而 UPDATE 不告诉结果值。同事务内能读到自己的写。
      （不用 RETURNING 是为了 SQLite 兼容 —— 与 wallet.py 一致。）
    """
    # autoflush=False：不先 flush，新增的策略行还没落库，UPDATE 会命中 0 行
    await session.flush()

    stmt = (
        update(Strategy)
        .where(Strategy.id == strategy.id)
        .values(margin_pool=Strategy.margin_pool + delta)
        .execution_options(synchronize_session=False)
    )
    if guard is not None:
        stmt = stmt.where(Strategy.margin_pool >= guard)

    result = await session.execute(stmt)
    rowcount = result.rowcount
    # ⚠️ 某些驱动返回 None / -1（未知）。对扣款而言「未知」必须当成失败 ——
    #    当成成功就可能超扣；对入账而言当成失败会报错。两边都取失败是唯一安全方向。
    if rowcount is None or int(rowcount) <= 0:
        return None

    new_value = (
        await session.execute(
            select(Strategy.margin_pool).where(Strategy.id == strategy.id)
        )
    ).scalar_one()
    strategy.margin_pool = money(new_value)
    return money(new_value)


async def lock_pool_row(session: AsyncSession, strategy: Strategy) -> None:
    """锁住策略行，把「读池子 → 判断 → 扣款」串行化。

    :raises AppException: 策略不存在（数据不一致）

    ★ 为什么需要它（deduct_pool 的守卫不是已经够了吗）：
      守卫能保证「不会超扣」，但**拦不住基于旧余额做的判断**。
      典型场景：runner 判断「池子 ≥ 单次算力」→ 扣款，
      同一瞬间玩家点了「出金」把池子掏空 ——
      两个事务都按旧余额判断，最后扣成负数（守卫会拦住，
      但那一分钟的 AI 分析就白跑了，还记了一条“算力不足”的假日志）。
      行锁让二者串行，第二个请求看到的是已扣的余额。
    ★ 锁顺序：本项目只有这一个策略级锁，不存在与 wallet 的交叉顺序问题
      （策略操作从不先锁 users 行）。
    ★ SQLite 上 `with_for_update()` 被静默忽略 —— 靠 deduct_pool 的守卫兜底。
    """
    # 先 flush：autoflush=False，且 populate_existing 会把未落库的改动洗掉
    # （这个坑与 wallet.lock_wallet_row 完全相同，那边写了详细说明）
    await session.flush()

    stmt = (
        select(Strategy)
        .where(Strategy.id == strategy.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked = (await session.execute(stmt)).scalars().first()
    if locked is None:
        raise AppException(
            "策略不存在（数据不一致）",
            code=ErrorCode.STRATEGY_NOT_FOUND,
            status_code=404,
            detail={"strategy_id": strategy.id},
        )
    if locked is not strategy:
        # 跨会话调用时同步关键字段（与 wallet.lock_wallet_row 同一做法）
        strategy.margin_pool = money(locked.margin_pool)
        strategy.status = locked.status

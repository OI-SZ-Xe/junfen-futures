# 文件路径: backend/tests/test_concurrent.py
# 用途: 并发资金安全 —— 「两个标签页同时下单导致超扣」的回归测试。
#
# 背景（真实缺陷）
# ------------------------------------------------------------------
#   旧实现 `wallet.add_balance` 做的是 Python 层的读—算—写：
#       user.balance = money(user.balance + delta)
#   而 `place_order` / `repay` 是「**读余额 → 判断够不够 → 扣款**」：
#       两个并发请求都读到 100000 → 都需要 60000 → 都判定“够”
#       → 都扣 60000 → 余额 **-20000**（超扣）
#   即使把写改成原子算术，这个窗口仍然存在 —— 因为判断用的是**同一个旧余额**。
#   正确做法是把「够不够」变成扣款语句自己的条件：
#       UPDATE ... SET balance = balance - :amt WHERE id = ? AND balance >= :amt
#
# ★★ 本文件里最值得看的两件事
#   1) `TestGuardIsWhatProtectsUs` —— **把守卫拿掉**，同一套并发测试必须变红
#      （证明断言有区分能力；同时说明为什么不能用读—算—写做反证）；
#   2) `TestRealConcurrency` —— 真并发（asyncio.gather + 各自独立连接），
#      断言「只扣一次、余额绝不为负」这个**不变量**。
#
# ⚠️ 关于 SQLite 的一个必须知道的事实
#   SQLite **不支持** `SELECT ... FOR UPDATE`，而 SQLAlchemy 会**静默**把
#   `with_for_update()` 去掉（不报错）。所以：
#     · 开发/测试环境里，防超扣靠的是 `deduct_balance` 的**条件 UPDATE**
#       （本条与数据库无关，两种库都成立）；
#     · 行锁只在 PostgreSQL（生产）上真正起作用 ——
#       因此它由 `TestRowLock` 用**编译期断言**验证，而不是靠跑起来观察。
#   不要因为「SQLite 上跑过了」就认为行锁也验证过了 —— 那是两件事。

from __future__ import annotations

import asyncio
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.exceptions import ErrorCode, InsufficientMarginError
from app.models.base import UserRole
from app.models.user import User
from app.services.wallet import (
    InsufficientWalletBalanceError,
    add_balance,
    deduct_balance,
    get_balance,
    lock_wallet_row,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
START = Decimal("100000")


# ===========================================================================
# 文件型 SQLite 引擎 —— **真并发**必须用它
# ===========================================================================
# 为什么不能用 conftest 的内存 SQLite（StaticPool）：
#   那种配置下所有会话**共用同一条连接**，两个“并发”事务其实在一条连接上
#   交错执行 —— 既不是真并发，也不能证明任何并发问题。
#   换成文件型 + NullPool 后，每个会话拿到**独立连接**，才是真正的并发。
@pytest_asyncio.fixture
async def file_engine(tmp_path):
    path = tmp_path / "concurrent.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path.as_posix()}",
        poolclass=NullPool,
        # 写锁等待：SQLite 是库级写锁，并发写会短暂互相等待。
        # 给它一个超时（而不是立刻报 database is locked）才能观察到真实行为。
        connect_args={"timeout": 10},
    )
    from app.core.database import Base

    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[User.__table__])
        )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def file_factory(file_engine):
    return async_sessionmaker(
        bind=file_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )


async def seed_user(factory, *, username: str = "conc", balance: Any = START) -> int:
    async with factory() as s:
        u = User(
            username=username,
            role=UserRole.PLAYER,
            balance=Decimal(str(balance)),
            frozen=False,
            banned=False,
            reset_count=0,
        )
        s.add(u)
        await s.commit()
        return int(u.id)


async def read_balance(factory, user_id: int) -> Decimal:
    async with factory() as s:
        return Decimal(str((await s.execute(select(User.balance).where(User.id == user_id))).scalar_one()))


# ===========================================================================
# A · 条件扣款的基本语义
# ===========================================================================
class TestDeductBalance:
    @pytest.mark.asyncio
    async def test_deduct_success_and_returns_new_balance(self, file_factory):
        uid = await seed_user(file_factory)
        async with file_factory() as s:
            user = await s.get(User, uid)
            new_balance = await deduct_balance(s, user, Decimal("60000"))
            await s.commit()
        assert new_balance == Decimal("40000.0000")
        assert await read_balance(file_factory, uid) == Decimal("40000.0000")

    @pytest.mark.asyncio
    async def test_deduct_insufficient_raises_and_changes_nothing(self, file_factory):
        uid = await seed_user(file_factory, balance="100")
        async with file_factory() as s:
            user = await s.get(User, uid)
            with pytest.raises(InsufficientWalletBalanceError) as exc:
                await deduct_balance(s, user, Decimal("200"))
            await s.rollback()
        assert exc.value.detail["available"] == 100.0
        assert exc.value.detail["required"] == 200.0
        # ★ 关键：一分钱都没动
        assert await read_balance(file_factory, uid) == Decimal("100.0000")

    @pytest.mark.asyncio
    async def test_deduct_exact_balance_is_allowed(self, file_factory):
        """恰好等于余额 → 允许（边界：守卫是 `>=`，不是 `>`）。"""
        uid = await seed_user(file_factory, balance="100")
        async with file_factory() as s:
            user = await s.get(User, uid)
            assert await deduct_balance(s, user, Decimal("100")) == Decimal("0.0000")
            await s.commit()
        assert await read_balance(file_factory, uid) == Decimal("0.0000")

    @pytest.mark.asyncio
    async def test_deduct_rejects_non_positive_amount(self, file_factory):
        """金额必须为正 —— 传负数应**当场报错**，而不是变成“加钱”。

        （这是防一类很隐蔽的写错：把 `-required` 传进来，结果余额越扣越多。）
        """
        uid = await seed_user(file_factory)
        async with file_factory() as s:
            user = await s.get(User, uid)
            with pytest.raises(ValueError):
                await deduct_balance(s, user, Decimal("-100"))
            with pytest.raises(ValueError):
                await deduct_balance(s, user, Decimal("0"))

    @pytest.mark.asyncio
    async def test_orm_attribute_is_synced_after_deduct(self, file_factory):
        """★★ 扣款后身份映射里的 `user.balance` 必须同步。

        为什么这条重要（这是一个很容易漏的坑）：
          API 层在业务完成后会调 `get_balance()` 生成响应里的 `balance_after`，
          而 Mode A 分支返回的正是 `user.balance`。
          若原子 UPDATE 之后不同步 ORM 属性，接口会返回**扣款前**的余额 ——
          不报错、数字看起来也完全正常，只是错的。
        """
        uid = await seed_user(file_factory)
        async with file_factory() as s:
            user = await s.get(User, uid)
            await deduct_balance(s, user, Decimal("60000"))
            # 同一个对象上读
            assert user.balance == Decimal("40000.0000"), "ORM 属性没同步！"
            # 走 get_balance（内部 Mode A 就是读 user.balance）
            assert await get_balance(s, user, None) == Decimal("40000.0000")
            await s.commit()

    @pytest.mark.asyncio
    async def test_add_balance_is_atomic_and_syncs(self, file_factory):
        """入账（加钱）同样要同步身份映射，且算术在数据库里做。"""
        uid = await seed_user(file_factory, balance="1000")
        async with file_factory() as s:
            user = await s.get(User, uid)
            assert await add_balance(s, user, Decimal("500")) == Decimal("1500.0000")
            assert user.balance == Decimal("1500.0000")
            assert await add_balance(s, user, Decimal("-300")) == Decimal("1200.0000")
            await s.commit()
        assert await read_balance(file_factory, uid) == Decimal("1200.0000")


# ===========================================================================
# B ★ 反证：去掉守卫后确实会超扣（证明本文件的断言有区分能力）
# ===========================================================================
class TestGuardIsWhatProtectsUs:
    """用「去掉守卫」证明断言不是永远绿。

    ★★ 为什么用「去掉守卫」而不是「旧读—算—写」做反证（这是一个真实教训）：
      我第一版写的是「两个协程各自读—算—写，断言丢一笔」—— **它失败了**：
      SQLite 的写锁会把两个事务排队，第二个读到的是已提交的新值，
      于是它自己就拒绝了。换句话说：
        · 「lost update」（两个事务读到**同一个**旧值、各自覆盖）是
          **PostgreSQL MVCC** 的现象 —— PG 允许两个事务同时读同一行；
        · SQLite 用的是**库级写锁**，两个写事务根本不会同时进行，
          所以在这种交错下它"意外地"安全。
      ⇒ 结论：**不能在 SQLite 上用读—算—写复现这类 bug，也就验证不了它**。
        能验证的是「机制」—— 把守卫拿掉后，同一套并发测试必须变红。
        这正是下面两条断言在做的。
    """

    @pytest.mark.asyncio
    async def test_without_guard_concurrent_deductions_overdraw(self, file_factory):
        """★ 没有守卫时：两笔并发各扣 60000 → 余额 **-20000**（超扣）。

        这说明「单条 UPDATE 原子」**并不能**保证不超扣 ——
        算术原子只保证不丢更新，拦不住“两笔加起来超过了余额”这个事实。
        真正拦住它的是 `WHERE balance >= :amt` 这个**条件**。
        """
        uid = await seed_user(file_factory)

        async def unguarded_deduct() -> int:
            async with file_factory() as s:
                await s.flush()
                stmt = (
                    update(User)
                    .where(User.id == uid)
                    .values(balance=User.balance - Decimal("60000"))
                    .execution_options(synchronize_session=False)
                )  # ⚠️ 故意不写 WHERE balance >= ...
                result = await s.execute(stmt)
                await s.commit()
                return int(result.rowcount or 0)

        counts = await asyncio.gather(unguarded_deduct(), unguarded_deduct())
        final = await read_balance(file_factory, uid)

        assert sorted(counts) == [1, 1], f"无守卫时两笔都“成功”，实际 {counts}"
        assert final == Decimal("-20000.0000"), (
            f"无守卫时应超扣到 -20000，实际 {final} —— "
            "如果这里变成了 40000，说明环境变了（例如 SQLite 版本/隔离级别变了），"
            "请重新评估本文件的假设"
        )
        assert final < 0, "这就是超扣"

    @pytest.mark.asyncio
    async def test_with_guard_the_same_scenario_is_safe(self, file_factory):
        """有守卫：同一场景 —— 一笔成功、一笔被拦，余额非负。"""
        uid = await seed_user(file_factory)

        async def guarded_deduct() -> int:
            async with file_factory() as s:
                user = await s.get(User, uid)
                try:
                    await deduct_balance(s, user, Decimal("60000"))
                    await s.commit()
                    return 1
                except InsufficientWalletBalanceError:
                    await s.rollback()
                    return 0

        counts = await asyncio.gather(guarded_deduct(), guarded_deduct())
        final = await read_balance(file_factory, uid)
        assert sorted(counts) == [0, 1], f"应恰好一笔成功，实际 {counts}"
        assert final == Decimal("40000.0000")
        assert final >= 0


# ===========================================================================
# C ★ 真并发（asyncio.gather + 独立连接）
# ===========================================================================
class TestRealConcurrency:
    @pytest.mark.asyncio
    async def test_two_orders_cannot_both_succeed(self, file_factory):
        """★★ 用户任务 2.4 的核心要求：两笔并发下单，只有一笔成功，
        且最终余额只被扣一次。"""
        uid = await seed_user(file_factory)

        async def order(tag: str) -> Tuple[str, Optional[Decimal]]:
            async with file_factory() as s:
                user = await s.get(User, uid)
                try:
                    balance = await deduct_balance(s, user, Decimal("60000"))
                    await s.commit()
                    return (tag, balance)
                except InsufficientWalletBalanceError:
                    await s.rollback()
                    return (tag, None)

        results = await asyncio.gather(order("A"), order("B"))
        succeeded = [r for r in results if r[1] is not None]
        failed = [r for r in results if r[1] is None]

        assert len(succeeded) == 1, f"应当只有一笔成功，实际 {results}"
        assert len(failed) == 1, f"另一笔必须失败（余额不足），实际 {results}"
        assert await read_balance(file_factory, uid) == Decimal("40000.0000")

    @pytest.mark.asyncio
    async def test_many_concurrent_orders_never_overdraw(self, file_factory):
        """12 笔并发、每笔 10000，余额 100000 → 恰好 10 笔成功、余额 0。

        ★ 断言的是**不变量**（成功的笔数 × 单价 = 总扣款、余额非负），
          而不是“哪几笔成功” —— 那是调度决定的。
        """
        uid = await seed_user(file_factory)
        N = 12
        AMOUNT = Decimal("10000")

        async def order() -> bool:
            async with file_factory() as s:
                user = await s.get(User, uid)
                try:
                    await deduct_balance(s, user, AMOUNT)
                    await s.commit()
                    return True
                except InsufficientWalletBalanceError:
                    await s.rollback()
                    return False

        outcomes = await asyncio.gather(*(order() for _ in range(N)))
        ok = sum(1 for o in outcomes if o)
        final = await read_balance(file_factory, uid)

        assert final >= 0, "余额绝不能为负（这就是超扣）"
        assert final == START - AMOUNT * ok, "扣款笔数必须与成功笔数一致"
        assert ok == 10, f"100000 / 10000 应恰好成功 10 笔，实际 {ok}"
        assert final == Decimal("0.0000")

    @pytest.mark.asyncio
    async def test_concurrent_credits_do_not_lose_money(self, file_factory):
        """并发**入账**也不能丢（旧写法同样会丢：两笔各加 1000 → 只加了一笔）。"""
        uid = await seed_user(file_factory, balance="0")

        async def credit() -> None:
            async with file_factory() as s:
                user = await s.get(User, uid)
                await add_balance(s, user, Decimal("1000"))
                await s.commit()

        await asyncio.gather(*(credit() for _ in range(10)))
        assert await read_balance(file_factory, uid) == Decimal("10000.0000")


# ===========================================================================
# D ★ 行锁（只能靠编译期断言验证 —— SQLite 不支持它）
# ===========================================================================
class TestRowLock:
    def test_for_update_is_emitted_on_postgres(self):
        """★ PG（生产）上 `SELECT ... FOR UPDATE` 必须真的出现。"""
        stmt = select(User).where(User.id == 1).with_for_update()
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE" in sql.upper(), sql

    def test_for_update_is_silently_dropped_on_sqlite(self):
        """★ SQLite **静默丢弃** FOR UPDATE —— 这是必须被记录下来的事实。

        它意味着：开发/测试环境里行锁**根本没生效**，
        而 SQLAlchemy 不会报任何错。
        ⇒ 所以“不超扣”必须另外有机制（`deduct_balance` 的条件 UPDATE），
          不能只靠行锁。这条断言把该事实固化下来，
          将来若有人以为“SQLite 上也加了锁”，这里是第一手证据。
        """
        stmt = select(User).where(User.id == 1).with_for_update()
        sql = str(stmt.compile(dialect=sqlite.dialect()))
        assert "FOR UPDATE" not in sql.upper(), sql

    @pytest.mark.asyncio
    async def test_lock_runs_on_sqlite_without_error(self, file_factory):
        """SQLite 上调用 `lock_wallet_row` 必须**不报错**（只是没有锁的效果）。

        为什么值得测：如果它抛异常，那么所有走锁的流程
        （下单/平仓/借款/还款/强平）在开发环境会**全部失败** ——
        而生产（PG）却是好的，这类“只在测试里挂”的问题很难查。
        """
        uid = await seed_user(file_factory)
        async with file_factory() as s:
            user = await s.get(User, uid)
            await lock_wallet_row(s, user, None)  # 不抛异常即可
            await s.rollback()

    @pytest.mark.asyncio
    async def test_lock_refreshes_value_changed_by_another_session(self, file_factory):
        """★ 锁会把**别的事务刚提交**的值刷回对象（防“用旧余额做判断”）。

        ★ 为什么必须刷新：请求进来时 `user` 是鉴权阶段读的，
          拿到锁之前可能已经被别人的事务改过。不刷新的话，
          杠杆档位、纯资金、开仓即爆预检全都按**过期的余额**算 ——
          而锁本身就白加了。

        ⚠️ 第一版这个用例写错了（也是一个值得记的教训）：
          它先在**同一个会话里**手改 `u2.balance = 999999` 当作“陈旧值”，
          再断言锁把它刷回数据库的 5000。加了“先 flush 再锁”之后，
          那句手改会**先被 flush 落库**（这是正确行为：调用方的意图被保留），
          于是断言失败 ——但**产品没错，是测例的假设错了**：
          “同一会话里的待写”不是陈旧值，而是还没提交的修改；
          真正的“陈旧”只能来自**另一个事务**。
          因此改成下面这个形状：先由另一个会话提交修改，再在本会话上锁。
        """
        uid = await seed_user(file_factory)

        async with file_factory() as s2:
            u2 = await s2.get(User, uid)
            assert u2.balance == Decimal("100000.0000")  # 本会话读到的是旧值

            # 另一个会话提交一笔修改（模拟“并发请求刚刚改过余额”）
            async with file_factory() as s1:
                u1 = await s1.get(User, uid)
                u1.balance = Decimal("5000")
                await s1.commit()

            assert u2.balance == Decimal("100000.0000"), "还没锁，对象仍是旧值"
            await lock_wallet_row(s2, u2, None)
            assert u2.balance == Decimal("5000.0000"), "锁必须刷新为数据库当前值"
            await s2.rollback()

    @pytest.mark.asyncio
    async def test_lock_preserves_pending_write(self, file_factory):
        """★ 锁**不会吞掉**会话里待写（未 flush）的余额。

        这是“先 flush 再锁”要保证的事，也是真踩过的坑：
          第一版没有 flush，直接 `populate_existing` 重读数据库，
          结果把调用方刚设的余额静默盖回旧值 ——
          表现是 `test_trade.py` 里三个用例变红
          （它们写 `user.balance = 10` 然后期待“余额不足”，而下单却拿到了 100000）。
          当时很容易误判成“业务逻辑坏了”而却改错地方。
        """
        uid = await seed_user(file_factory)
        async with file_factory() as s:
            user = await s.get(User, uid)
            user.balance = Decimal("123")  # 待写（未 flush/commit）
            await lock_wallet_row(s, user, None)
            assert user.balance == Decimal("123.0000"), "待写被锁吞掉了！"
            # 而且数据库里也得是 123（flush 已将其落库，同一事务内可读）
            assert await get_balance(s, user, None) == Decimal("123.0000")
            await s.rollback()


# ===========================================================================
# E · 调用点接线（防止有人把锁或守卫删掉）
# ===========================================================================
class TestCallSiteWiring:
    """静态断言：五个资金流程都必须上锁，且扣款必须走 `deduct_balance`。

    ★ 为什么用源码断言而不是行为测试：
      行锁在 SQLite 上**看不到效果**（见 TestRowLock），
      所以“有没有加锁”只能从代码上看。这类断言很脆（改动就红），
      但它是这类“静默失效”唯一能守住的防线 ——
      删掉一行 `await lock_wallet_row(...)` 在 SQLite 上不会有任何症状。
    """

    @pytest.mark.parametrize(
        "rel_path,fn_name",
        [
            ("app/services/trade.py", "async def place_order("),
            ("app/services/trade.py", "async def fill_limit_order("),
            ("app/services/position.py", "async def close_position("),
            ("app/services/loan.py", "async def borrow("),
            ("app/services/loan.py", "async def repay("),
            ("app/services/liquidation.py", "async def liquidate("),
        ],
    )
    def test_flow_locks_wallet_row(self, rel_path: str, fn_name: str):
        src = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
        idx = src.find(fn_name)
        assert idx >= 0, f"找不到 {fn_name}"
        # 取函数起点到下一个顶层 def 之间
        body = src[idx:]
        nxt = body.find("\n\n\nasync def ")
        nxt2 = body.find("\n\n\n# ===")
        end = min([x for x in (nxt, nxt2) if x > 0] or [len(body)])
        body = body[:end]
        assert "lock_wallet_row(" in body, (
            f"{rel_path} 的 {fn_name} 没有加钱包行锁 —— "
            "SQLite 上不会报错，但生产（PG）会丢掉“读—校验—写”的串行化"
        )

    def test_no_read_then_write_deduction_left(self):
        """★ 旧的「先 get_balance 判断、再 add_balance(-x) 扣款」写法必须**已清除**。

        这种写法在并发下会超扣（判断用的是旧余额）。允许出现的例外：
          · `dividend` 的扣款是**批量分摊**，金额由上游算好、不依赖当前余额；
          · `user_admin` 的 subtract 是超管的“覆盖式微调”（语义就是改一个量）。
        因此只对**五个资金流程**做断言。
        """
        offenders: List[str] = []
        for rel in (
            "app/services/trade.py",
            "app/services/position.py",
            "app/services/loan.py",
            "app/services/liquidation.py",
        ):
            src = (BACKEND_ROOT / rel).read_text(encoding="utf-8")
            assert "add_balance(session, user, -" not in src, (
                f"{rel} 仍在用 add_balance(负数) 做扣款 —— 应改为 deduct_balance"
            )
            assert "add_balance(session, user, -required" not in src
            if "add_balance(session, user, -" in src:  # pragma: no cover
                offenders.append(rel)
        assert offenders == []

    def test_deduct_balance_is_used_in_the_two_guarded_flows(self):
        trade_src = (BACKEND_ROOT / "app/services/trade.py").read_text(encoding="utf-8")
        loan_src = (BACKEND_ROOT / "app/services/loan.py").read_text(encoding="utf-8")
        assert "deduct_balance(" in trade_src, "下单/撮合必须走条件扣款"
        assert "deduct_balance(" in loan_src, "还款必须走条件扣款"


# ===========================================================================
# F · API 层：错误码不变（并发被拒时前端看到的仍是“保证金不足”）
# ===========================================================================
class TestApiErrorContract:
    @pytest.mark.asyncio
    async def test_race_window_maps_to_insufficient_margin(self, session, monkeypatch):
        """★ 竞态窗口被关上时，对外错误必须是 **InsufficientMarginError**。

        场景（就是并发下单的真实顺序）：
          1) 第 8 步预检时余额还够（这里是本次模拟的“那一瞬间”）；
          2) 扣款前，钱被并发请求用掉了；
          3) 条件扣款影响 0 行 → 币包报 InsufficientWalletBalanceError。

        断言的重点是**错误码不变**：前端拿到的是它认识的
        `INSUFFICIENT_MARGIN`，而不是一个陌生的错误码（那样前端只能弹“未知错误”）。

        ★ 怎么做到确定性地模拟这个窗口：
          把 `_resolve_balance`（**预检**用的）打桩成“总返回 100000”，
          而数据库里的真实余额只有 100 —— 于是预检必过、扣款必败。
          这比“真的开两个并发请求”更可控：真并发下“哪个请求输”由调度决定，
          很难稳定地卡在“预检刚过”这一瞬。
        """
        from decimal import Decimal as D

        from app.services import trade as trade_module
        from app.services.position import set_current_price

        player = User(username="api_race", role=UserRole.PLAYER, balance=D("100"))
        session.add(player)
        # ★ 先 commit：本用例后面要 rollback（模拟 API 层的异常分支），
        #   而 rollback 会把**未提交的用户行一起撤销** —— 那样用户就消失了，
        #   断言会以 NoResultFound 的形式报出来（与“余额没变”完全无关）。
        await session.commit()
        set_current_price("MAT", "10")

        # 预检看到 100000（那一瞬间钱还在），真实余额只有 100
        async def _optimistic_balance(*_a: Any, **_k: Any) -> D:
            return D("100000")

        monkeypatch.setattr(trade_module, "_resolve_balance", _optimistic_balance)

        # 价格 10、10 倍杠杆、100 手 → 保证金 100 + 手续费 0.1 = 100.1 > 真实余额 100
        with pytest.raises(InsufficientMarginError) as exc:
            await trade_module.place_order(session, player, "MAT", "buy", "100", 10)

        assert exc.value.code == ErrorCode.INSUFFICIENT_MARGIN
        # ⚠️ required / available 存在 `detail` 里（异常类本身不暴露属性）——
        #    这是 `AppException` 的统一约定，先看清楚再断言。
        assert exc.value.detail["required"] == pytest.approx(100.1, abs=0.01)
        assert exc.value.detail["available"] == pytest.approx(100.0, abs=0.01)

    @pytest.mark.asyncio
    async def test_balance_unchanged_when_race_rejects(self, session, monkeypatch):
        """★ 被并发拦下时，**一分钱都不能扣**，也不能留下订单/持仓。

        为什么必须验这条：条件扣款失败后我们**抛异常**，而异常发生在
        “订单已 add、trade 已 add”之后。靠的是事务回滚（API 层）——
        如果将来有人在这里吞掉异常并继续，就会留下“有仓无钱”的脏数据。
        """
        from decimal import Decimal as D

        from app.models.order import Order
        from app.models.position import Position
        from app.services import trade as trade_module
        from app.services.position import set_current_price

        player = User(username="api_race2", role=UserRole.PLAYER, balance=D("100"))
        session.add(player)
        await session.commit()  # 同上：后面要 rollback，先把用户落库
        set_current_price("MAT", "10")

        async def _optimistic_balance(*_a: Any, **_k: Any) -> D:
            return D("100000")

        monkeypatch.setattr(trade_module, "_resolve_balance", _optimistic_balance)

        # ★ 先把 id 存到局部变量：rollback 会让 player **过期**，
        #   之后再读 `player.id` 会触发一次惰性刷新（同步 IO）——
        #   在 async 上下文里那会报 MissingGreenlet，看起来像数据库问题，
        #   其实只是“访问了一个过期属性”。
        player_id = int(player.id)

        with pytest.raises(InsufficientMarginError):
            await trade_module.place_order(session, player, "MAT", "buy", "100", 10)

        await session.rollback()  # API 层会做（get_db 的异常分支）

        balance = (
            await session.execute(select(User.balance).where(User.id == player_id))
        ).scalar_one()
        orders = (
            (await session.execute(select(Order).where(Order.user_id == player_id))).scalars().all()
        )
        positions = (
            (await session.execute(select(Position).where(Position.user_id == player_id)))
            .scalars()
            .all()
        )
        assert Decimal(str(balance)) == Decimal("100.0000"), "余额不该变"
        assert orders == [], "不该留下订单"
        assert positions == [], "不该留下持仓"

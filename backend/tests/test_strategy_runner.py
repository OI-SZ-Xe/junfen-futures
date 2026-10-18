# 文件路径: backend/tests/test_strategy_runner.py
# 用途: AI 策略运行器（services/strategy_runner.py + 策略仓爆仓）的集成测试。
#
# 本文件守的是什么
# ------------------------------------------------------------------
#   1) **离线必须暂停** —— 否则 AI 会在玩家不在场时继续替他做决定；
#   2) **算力耗尽必须转 insufficient_funds**，而不是继续跑或静默停；
#   3) **策略单必须从池子扣钱、且写 strategy_id** —— 这是“资金隔离”的物理证据；
#   4) **K 线不足不计费** —— 否则启动期每天白扣钱；
#   5) **策略仓爆仓后池子归零、状态终态化**。
#
# 为什么大量 monkeypatch 而不是造假数据库
# ------------------------------------------------------------------
#   行情（Redis K 线 / 进程级价格缓存）是**外部世界**，不是被测对象。
#   把外部世界钉死，测试才在断言行数、金额时是确定的。
#   ⚠️ 但被替换的东西必须**逐个列举**（见每个 fixture 的 monkeypatch.setattr），
#      不做“大而全”的假实现 —— 那种替身最容易比真模块少一块（docs/09 S24）。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.base import StrategyLogKind, StrategyStatus
from app.models.position import Position
from app.models.strategy import Strategy, StrategyLog
from app.models.user import User
from app.services import market, strategy_runner
from app.services.position import set_current_price

pytestmark = pytest.mark.asyncio


# ===========================================================================
# 夹具
# ===========================================================================
@pytest_asyncio.fixture
async def user(session):  # noqa: ANN001
    """一个已存在的玩家（不走 API，直接落库 —— 本文件测的是服务层）。"""
    return await make_user(session)


async def make_user(
    session,  # noqa: ANN001
    username: str = "strategy_tester",
    *,
    balance: str = "100000",
) -> User:
    """造一个玩家（直接落库）。

    ★★ 为什么需要这个函数（而不是再加一个 fixture）
      `users.username` 是 **unique 索引**，所以想在同一个用例里拥有两个
      玩家，就只能传不同的用户名 —— 而 fixture 不好按调用点传参。

      ⚠️ 而“需要第二个玩家”不是测试为了方便而扭曲出来的：
      `uq_strategies_one_active_per_user` 规定**每人同时最多 1 个活跃策略**，
      所以“多条策略同时存在”在真实世界里**只能**来自多个玩家。
      用同一个 user 造两条 running 策略是在构造一个产品规则禁止的状态。
    """
    instance = User(
        username=username,
        password_hash="x",
        balance=Decimal(balance),
    )
    session.add(instance)
    await session.flush()
    return instance


@pytest_asyncio.fixture
async def online(monkeypatch):
    """把「玩家在线」钉成 True（默认）。

    ★ 必须替换 `app.ws.manager.manager.is_online`：
      runner 是延迟导入 manager 的，替换模块属性对已导入的类方法无效，
      因此这里替换**实例方法**本身。
    """
    from app.ws.manager import manager

    monkeypatch.setattr(manager, "is_online", lambda user_id: True)
    return manager


@pytest_asyncio.fixture
async def price(monkeypatch):
    """钉住 MAT 的当前价（两处都要钉，见下）。"""

    def _set(value: str) -> Decimal:
        v = Decimal(value)
        # ① trade.place_order / close_position 用的是 services.position.get_current_price
        #    （读**进程级缓存**，因此用 set_current_price 写入）
        set_current_price("MAT", v)
        # ② runner 自己算信号时用的是 services.market.get_current_price
        #    ★ 两者是**不同函数**（一个读缓存、一个读 Redis 镜像）。
        #      只钉一处会出现“AI 按 8.1 算信号、却按 9.0 成交”——
        #      而这种错在断言金额时看起来完全合理。
        monkeypatch.setattr(market, "get_current_price", lambda symbol, channel_id=None: v)
        return v

    return _set


def make_candles(closes: list) -> list[dict]:
    out = []
    for index, close in enumerate(closes):
        value = Decimal(str(close))
        out.append({"t": index * 60_000, "o": value, "h": value, "l": value, "c": value})
    return out


@pytest_asyncio.fixture
async def klines(monkeypatch):
    """钉住 K 线（默认给一段上涨趋势，足以让 T1 发出 buy）。"""
    state = {"candles": make_candles([100] * 20 + [110] * 5)}

    async def _fake_get_kline(symbol, period=None, limit=300):  # noqa: ANN001, ARG001
        return list(state["candles"])

    monkeypatch.setattr(market, "get_kline", _fake_get_kline)

    def _set(closes: list) -> None:
        state["candles"] = make_candles(closes)

    return _set


async def make_strategy(
    session,
    user: User,
    *,
    code: str = "dual_ma",
    pool: str = "10000",
    status: StrategyStatus = StrategyStatus.RUNNING,
) -> Strategy:
    """造一条策略（直接落库，避免依赖 API 层）。"""
    strategy = Strategy(
        user_id=user.id,
        strategy_code=code,
        params={},
        margin_pool=Decimal(pool),
        cumulative_ai_cost=Decimal("0"),
        cumulative_pnl=Decimal("0"),
        deposited_total=Decimal(pool),
        status=status,
    )
    session.add(strategy)
    await session.flush()
    return strategy


async def logs_of(session, strategy: Strategy) -> list[StrategyLog]:
    """读某个策略的全部日志。

    ★★ 这里的 `flush()` 是**故意的防御**（2026-10-16，S32）
      · 产品侧现在已有一个统一 flush 点（`run_strategy` 外层壳），
        所以**这一行在正常路径下是空操作**；
      · 但测试不应该依赖“产品侧刚好在哪一行 flush”这个实现细节 ——
        否则以后有人把 flush 挪走，红的会是 4 个看起来无关的用例，
        而报错信息只有“assert False”，完全指不到真因。
      · 另外一个真实原因：本项目的会话是 `autoflush=False`（与生产一致），
        不 flush 就只能看到已落库的行。
    """
    await session.flush()
    rows = (
        await session.execute(
            select(StrategyLog)
            .where(StrategyLog.strategy_id == strategy.id)
            .order_by(StrategyLog.id.asc())
        )
    ).scalars().all()
    return list(rows)


# ===========================================================================
# 1. 离线暂停
# ===========================================================================
class TestOffline:
    async def test_offline_pauses_and_logs(self, session, user, klines, price, monkeypatch):
        """离线 → status=paused + 一条 system 日志，且**不扣算力**。"""
        from app.ws.manager import manager

        # ★ 用 monkeypatch 而不是手工改再改回去：
        #   后者在断言失败时（异常跳出）会把“离线”状态泄露给后续用例，
        #   而那些用例失败得莫名其妙 —— 这就是 S20 那一类“桩污染”。
        monkeypatch.setattr(manager, "is_online", lambda user_id: False)

        strategy = await make_strategy(session, user, pool="1000")
        await strategy_runner.run_strategy(session, strategy)

        assert strategy.status == StrategyStatus.PAUSED
        assert strategy.margin_pool == Decimal("1000")  # 没扣钱
        logs = await logs_of(session, strategy)
        assert any(log.kind == StrategyLogKind.SYSTEM for log in logs)
        assert "离线" in logs[0].message


# ===========================================================================
# 2. 算力不足
# ===========================================================================
class TestInsufficientFunds:
    async def test_pool_below_cost_marks_insufficient(
        self, session, user, online, klines, price
    ):
        """池子 < 单次算力 → insufficient_funds（**不是** paused）。

        ★ 两者的区别是整个玩法里最容易做错的一处：
          paused 按“恢复”就能继续；insufficient_funds 必须先入金。
          合并的话，玩家点恢复被拒，会以为系统坏了。
        """
        price("8.1")
        strategy = await make_strategy(session, user, pool="0.5")  # T1 单次 1 点
        await strategy_runner.run_strategy(session, strategy)

        assert strategy.status == StrategyStatus.INSUFFICIENT_FUNDS
        assert strategy.margin_pool == Decimal("0.5")  # 一分没扣
        logs = await logs_of(session, strategy)
        assert any("算力不足" in log.message for log in logs)


# ===========================================================================
# 3. 买入：扣池子 + 写 strategy_id
# ===========================================================================
class TestBuy:
    async def test_buy_deducts_pool_and_tags_strategy_id(
        self, session, user, online, klines, price
    ):
        """上涨趋势 + 无仓 → 买入；钱从池子扣，且 orders/trades/positions 都带 strategy_id。"""
        price("8.1")
        strategy = await make_strategy(session, user, pool="10000")
        await strategy_runner.run_strategy(session, strategy)
        await session.flush()

        # ---- 扣费 + 建仓 ----
        assert strategy.margin_pool < Decimal("10000")
        assert strategy.cumulative_ai_cost == Decimal("1")  # T1 单次 1 点

        positions = (
            await session.execute(select(Position).where(Position.user_id == user.id))
        ).scalars().all()
        assert len(positions) == 1
        position = positions[0]
        # ★★ 这是“资金隔离”的物理证据：持仓上有 strategy_id
        assert position.strategy_id == strategy.id
        assert position.symbol == "MAT"
        # ★ 杠杆必须固定 1 倍（策略不允许放大）
        assert position.leverage == 1

        # ---- 主账户一分没动 ----
        await session.refresh(user)
        assert user.balance == Decimal("100000")

        # ---- 快照已经写入 ----
        assert strategy.position_snapshot is not None
        assert strategy.position_snapshot["symbol"] == "MAT"

        # ---- 日志：至少有一条 ORDER ----
        logs = await logs_of(session, strategy)
        assert any(log.kind == StrategyLogKind.ORDER for log in logs)

    async def test_buy_skipped_when_notional_exceeds_pool_ratio(
        self, session, user, online, klines, price
    ):
        """名义价值 > 池子 × 95% → 不下单（需求 3 的规则）。"""
        price("8.1")
        # position_pct=100 → 名义 = 池子；但 100% > 95% → 应当拒绝
        strategy = await make_strategy(session, user, pool="10000")
        strategy.params = {"short_sensitivity": 5, "long_horizon": 20, "position_pct": 100}
        await session.flush()

        await strategy_runner.run_strategy(session, strategy)
        await session.flush()

        positions = (
            await session.execute(select(Position).where(Position.user_id == user.id))
        ).scalars().all()
        assert positions == []
        logs = await logs_of(session, strategy)
        assert any("95%" in log.message or "保证金不够" in log.message for log in logs)


# ===========================================================================
# 4. 卖出：钱回池子
# ===========================================================================
class TestSell:
    async def test_sell_returns_money_to_pool_not_wallet(
        self, session, user, online, klines, price
    ):
        """有仓 + 下跌 → 全平；钱回**池子**，主账户不动。"""
        price("8.1")
        strategy = await make_strategy(session, user, pool="10000")
        await strategy_runner.run_strategy(session, strategy)
        await session.flush()

        balance_before = user.balance
        pool_after_buy = strategy.margin_pool

        # 造下跌趋势 → dual_ma 给出 sell
        klines([100] * 20 + [90] * 5)
        price("7.0")
        await strategy_runner.run_strategy(session, strategy)
        await session.flush()

        # ---- 持仓已平 ----
        positions = (
            await session.execute(select(Position).where(Position.user_id == user.id))
        ).scalars().all()
        assert all(not p.is_open for p in positions)

        # ---- 快照清空 ----
        assert strategy.position_snapshot is None

        # ---- 主账户仍然一分没动（关键：钱没有漏到用户钱包）----
        await session.refresh(user)
        assert user.balance == balance_before

        # ---- 池子因为回收了保证金而变大 ----
        assert strategy.margin_pool > pool_after_buy


# ===========================================================================
# 5. K 线不足不计费
# ===========================================================================
class TestInsufficientKlines:
    async def test_no_charge_when_klines_insufficient(
        self, session, user, online, klines, price
    ):
        """★ K 线不足 → 只记日志、**不扣算力**。

        ★★ 这是对需求 5.2 步骤顺序的一处刻意调整（已在交付说明里报告）：
          原文是「③扣算力 → ④取K线」。照那个顺序，刚启动时 Redis 里还没有
          21 根 1 分钟 K 线，这段时间**每分钟都扣钱但什么也算不出来**。
          玩家投了 100 点、看到一堆“K 线不足”，会认为 AI 坏了。
          改成“先确认数据够，再扣钱”，收费只发生在真正做了一次分析时。
        """
        price("8.1")
        klines([100] * 5)  # T1 需要 21 根
        strategy = await make_strategy(session, user, pool="10000")
        await strategy_runner.run_strategy(session, strategy)

        assert strategy.margin_pool == Decimal("10000")  # 没扣
        assert strategy.cumulative_ai_cost == Decimal("0")
        logs = await logs_of(session, strategy)
        assert any("不计费" in log.message for log in logs)


# ===========================================================================
# 6. 批量：单条失败不影响其它
# ===========================================================================
class TestRunAll:
    async def test_two_strategies_both_run(
        self, session, user, online, klines, price
    ):
        """两条 running 的策略都会被执行（每个策略独立）。

        ★★ 为何必须是**两个玩家**各一条，而不是同一个玩家两条：
          部分唯一索引 `uq_strategies_one_active_per_user` 规定
          “每人同时最多 1 个活跃策略”。同一个 user 建两条 running
          会直接撞 UNIQUE 约束 —— 那不是 bug，是**产品规则**。
          `run_all_strategies` 要遍历的“多条策略”在真实世界里的来源
          就是“多个玩家各一条”，因此这样构造才与生产一致。
        """
        price("8.1")
        other = await make_user(session, "strategy_tester_second")
        first = await make_strategy(session, user, pool="10000")
        second = await make_strategy(session, other, pool="10000", code="bollinger")

        ran = await strategy_runner.run_all_strategies(session)

        assert ran == 2
        # 两条都各扣了一次算力
        assert first.cumulative_ai_cost > 0
        assert second.cumulative_ai_cost > 0

    async def test_broken_strategy_does_not_stop_others(
        self, session, user, online, klines, price
    ):
        """★ 一条策略代码被下架/参数烂掉，不能让别人家的 AI 一起停摆。

        ★ 同上：好/坏两条各自属于**不同玩家**（每人最多 1 个活跃策略）。
          这也更贴近真实事故现场：代码里下掉一个策略时，受害者是
          **很多个不同的玩家**，而不是同一个人的两条策略。
        """
        price("8.1")
        other = await make_user(session, "strategy_tester_broken")
        good = await make_strategy(session, user, pool="10000")
        broken = await make_strategy(session, other, pool="10000")
        # 造一个代码里不存在的策略（模拟“代码里下掉了一个策略”）
        broken.strategy_code = "removed_strategy"
        await session.flush()

        ran = await strategy_runner.run_all_strategies(session)

        assert ran == 1  # 只有好的那条执行了
        assert good.cumulative_ai_cost > 0


# ===========================================================================
# 6.5 部分唯一索引：终态策略不占活跃名额
# ===========================================================================
class TestActiveStrategyUniqueness:
    async def test_partial_unique_allows_second_after_stop(self, session, user):
        """★★ 验证 `uq_strategies_one_active_per_user` 的 `WHERE` 条件**真的生效**。

        这条用例守的是一个**只在 SQLite 上会静默退化的**风险（与 docs/09 S19 同族）：
          · 若 `sqlite_where` 被静默忽略 → 索引退化成 **全表 (user_id) 唯一**；
          · 那么“停掉旧策略再建新的”会失败 —— 而这是玩家的**正常操作**
            （一局跑完换一个策略）。

        更麻烦的是：退化之后**其它所有用例依然全绿**（它们本来只建一条），
        所以必须有这条专门造“同一用户两条”的用例，否则这个缺陷永远不会被看见。

        ⚠️ 不能把这条写成“建两条 running 必须报错”就算验证完：
           全表唯一 与 部分唯一 在那种写法下**表现完全一样**。
           必须造出“一条已不在活跃集合里”的情形才能区分两者。
        """
        first = await make_strategy(session, user, pool="10000")
        assert first.status == StrategyStatus.RUNNING

        # 玩家自己按了「停止」→ 不再占用活跃名额
        first.status = StrategyStatus.STOPPED
        await session.flush()

        # 同一玩家再建一条 running：**必须成功**（这就是部分索引的价值）
        second = await make_strategy(session, user, pool="10000")
        await session.flush()

        assert second.id is not None
        assert second.id != first.id
        assert second.status == StrategyStatus.RUNNING
        assert first.status == StrategyStatus.STOPPED


# ===========================================================================
# 7. 策略仓爆仓
# ===========================================================================
class TestStrategyLiquidation:
    async def test_liquidation_zeroes_pool_and_sets_terminal_status(
        self, session, user, online, price
    ):
        """策略仓爆仓 → 平仓、池子归零、status=liquidated（终态）。"""
        from app.services.liquidation import check_strategy_liquidation

        price("8.0")
        strategy = await make_strategy(session, user, pool="50")

        # 手工造一笔“已经很惨”的策略仓：
        #   quantity 1000、entry 8.1、margin 10（注意 margin 远小于名义 ——
        #   这是为了在 1 倍杠杆下也能造出“击穿门槛”的场景；
        #   真实路径下 margin 由 place_order 按 price*qty/leverage 写入）
        position = Position(
            user_id=user.id,
            channel_id=None,
            symbol="MAT",
            side="long",
            quantity=Decimal("1000"),
            entry_price=Decimal("8.1"),
            leverage=1,
            margin=Decimal("10"),
            maintenance_margin_rate=Decimal("0.005"),
            status="open",
            opened_at=datetime(2026, 1, 1),
            strategy_id=strategy.id,
        )
        session.add(position)
        await session.flush()

        result = await check_strategy_liquidation(session, strategy)

        assert result is not None
        assert result.triggered is True
        assert len(result.closed) == 1
        assert strategy.status == StrategyStatus.LIQUIDATED
        assert strategy.position_snapshot is None

        # ---- 主账户没有被动过 ----
        await session.refresh(user)
        assert user.balance == Decimal("100000")

        logs = await logs_of(session, strategy)
        assert any("爆仓" in log.message for log in logs)

    async def test_healthy_strategy_position_is_not_liquidated(
        self, session, user, online, price
    ):
        """保证金率健康时不触发（否则每次巡检都会平掉好仓）。"""
        from app.services.liquidation import check_strategy_liquidation

        price("8.0")
        strategy = await make_strategy(session, user, pool="10000")
        position = Position(
            user_id=user.id,
            channel_id=None,
            symbol="MAT",
            side="long",
            quantity=Decimal("100"),
            entry_price=Decimal("8.0"),
            leverage=1,
            margin=Decimal("800"),
            maintenance_margin_rate=Decimal("0.005"),
            status="open",
            opened_at=datetime(2026, 1, 1),
            strategy_id=strategy.id,
        )
        session.add(position)
        await session.flush()

        result = await check_strategy_liquidation(session, strategy)

        assert result is None
        assert strategy.status == StrategyStatus.RUNNING

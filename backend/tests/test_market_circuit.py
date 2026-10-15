# 文件路径: backend/tests/test_market_circuit.py
# 用途: 行情熔断（单品种滚动窗口涨跌幅 ≥ 15% → 暂停该品种新开仓 N 秒）的 pytest 用例。
#
# ⚠️ 本轮**没有执行** pytest（用户要求：这一轮不跑 pytest）。
#    行为已被 scripts/verify_market_circuit.py（186 项）与
#    _verify/71_injection_market_circuit.mjs（37 条注入）真实验证过；
#    本文件把这些事实固化成仓库里可长期跑的用例，供 CI 使用。
#
# 与独立脚本的关系：**两边断言同一批事实**。
#   独立脚本的优势是可以真起应用、真发请求、真跑广播；
#   pytest 的优势是能被 CI 自动收集、失败定位到用例名。
#   因此这里覆盖「纯逻辑 + 服务层 + 源码接线」，API 级权限用例见
#   tests/test_api_director.py / test_api_admin_unlock.py（同一批事实）。

from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.exceptions import ErrorCode, SymbolLockedError
from app.services import market_circuit
from app.services.engine import now_ms
from app.services.engine.symbols import SYMBOLS

# 时间基准
# ------------------------------------------------------------------
# ⚠️ 下面的 T0 是**导入期**快照，只适合那些**显式把 now 传进去**的用例
#    （本文件绝大多数用例都是这么写的：observe(..., now=T0) / is_locked(..., T0)），
#    它们与真实时钟无关 → 完全确定性。
#
# ★★ 但**需要“锁对真实时钟仍然有效”**的用例（如下面 TestTradeGate 里那条真跑
#    place_order 的）**不能**用 T0 —— 因为：
#      · pytest 会先**导入（收集）全部测试模块**，再开始执行；
#      · 于是 T0 与用例真正执行的时刻可以相差**几分钟**（全量跑时尤其明显）；
#      · 而 market_circuit 的一部分路径（is_locked / place_order 的门）用的是**真实时钟**，
#        锁定只有 CIRCUIT_BREAKER_LOCK_S（默认 300s）——
#        超过 300s 就变成“锁一创建就已经过期”（这正是 T0 原来那条注释担心的事，
#        只是当时没想到全量跑也会触发）。
#    实测：全量跑到 72% 时正好越过 300s → “单跑绿、全量红”的偶发失败。
#    ⇒ 这类用例请在用例内部用 `now_ms()` **现场取时**（见 fresh_now() 的说明）。
T0 = now_ms()


def fresh_now() -> int:
    """取**当前**真实时间（毫秒）。

    给「需要锁对真实时钟有效」的用例用：锁定 300s 内若用例已执行完，
    place_order 内部的真实时钟判定就能看到锁。

    ⚠️ 不要用它去替换上面那些**显式传 now** 的用例 —— 那些必须保持确定性。
    """
    return now_ms()


@pytest.fixture(autouse=True)
def _isolate_circuit():
    """每个用例前后重置熔断状态与参数（防止用例间互相污染）。"""
    market_circuit.reset_state()
    market_circuit.configure_circuit_breaker(pct="0.15", window_s=300, lock_s=300)
    yield
    market_circuit.reset_state()
    market_circuit.configure_circuit_breaker(pct="0.15", window_s=300, lock_s=300)


# ===========================================================================
# 一、作用域与参数
# ===========================================================================
class TestScope:
    def test_scope_mapping(self) -> None:
        assert market_circuit.scope_of(None) == "global"
        assert market_circuit.scope_of(0) == "global"  # 0 与 None 都是 Mode A
        assert market_circuit.scope_of(12) == "ch:12"

    def test_scope_inverse(self) -> None:
        assert market_circuit.channel_id_of_scope("global") is None
        assert market_circuit.channel_id_of_scope("ch:7") == 7
        # ⚠️ 0 与 None 归一到同一个作用域，逆运算只能回 None
        assert market_circuit.channel_id_of_scope(market_circuit.scope_of(0)) is None

    def test_two_scopes_never_collide(self) -> None:
        """★ 不同作用域的键必须不同（否则频道锁会串到大厅）。"""
        assert market_circuit.scope_of(1) != market_circuit.scope_of(2)
        assert market_circuit.scope_of(None) != market_circuit.scope_of(1)


class TestParams:
    def test_defaults(self) -> None:
        params = market_circuit.current_params()
        assert params.pct == Decimal("0.15")
        assert params.window_s == 300
        assert params.lock_s == 300

    @pytest.mark.parametrize(
        "bad",
        [
            {"pct": "0"},
            {"pct": "1.5"},
            {"window_s": 0},
            {"lock_s": 0},
        ],
    )
    def test_invalid_params_rejected(self, bad) -> None:
        with pytest.raises(ValueError):
            market_circuit.configure_circuit_breaker(**bad)


# ===========================================================================
# 二、触发口径（滚动窗口 + 含等于）
# ===========================================================================
class TestTrigger:
    def test_exactly_fifteen_percent_triggers(self) -> None:
        """★ 恰好 15% 必须触发（用 >=）。"""
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("8.5")}, now=T0 + 299_000)
        assert len(events) == 1
        assert events[0].pct == Decimal("-0.15")

    def test_below_threshold_does_not_trigger(self) -> None:
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("8.501")}, now=T0 + 299_000)
        assert events == []

    def test_upward_move_also_triggers(self) -> None:
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("11.5")}, now=T0 + 1000)
        assert len(events) == 1
        assert events[0].pct == Decimal("0.15") and events[0].is_up

    def test_stale_point_outside_window_is_ignored(self) -> None:
        """★ 基准是**窗口内最早**的价，不是全局最早。"""
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)  # 会被剪掉
        mid = market_circuit.observe("global", {"MAT": Decimal("12")}, now=T0 + 310_000)
        assert mid == []  # 剪枝后只剩 1 个点
        events = market_circuit.observe("global", {"MAT": Decimal("10.2")}, now=T0 + 320_000)
        assert len(events) == 1
        assert events[0].oldest_price == Decimal("12")

    def test_single_point_does_not_trigger(self) -> None:
        assert market_circuit.observe("global", {"MAT": Decimal("1")}, now=T0) == []

    def test_lock_until_is_now_plus_lock_s(self) -> None:
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)
        assert events[0].locked_until == T0 + 1000 + 300_000

    def test_unknown_symbol_and_bad_price_are_ignored(self) -> None:
        assert market_circuit.observe("global", {"NOPE": Decimal("1")}, now=T0) == []
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        assert market_circuit.observe("global", {"MAT": "not-a-number"}, now=T0 + 1000) == []


# ===========================================================================
# 三、锁定期间
# ===========================================================================
class TestLockedBehaviour:
    def _lock(self, scope: str = "global", symbol: str = "MAT") -> None:
        market_circuit.observe(scope, {symbol: Decimal("10")}, now=T0)
        market_circuit.observe(scope, {symbol: Decimal("8")}, now=T0)

    def test_no_repeat_trigger_while_locked(self) -> None:
        self._lock()
        assert market_circuit.observe("global", {"MAT": Decimal("7")}, now=T0 + 500) == []

    def test_history_keeps_recording_while_locked(self) -> None:
        """★ 需求明确：锁定期间仍要记录历史（解锁后不必空等两个 tick）。"""
        self._lock()
        before = len(market_circuit.history_snapshot("global", "MAT"))
        for step in range(1, 6):
            market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + step * 500)
        assert len(market_circuit.history_snapshot("global", "MAT")) == before + 5

    def test_other_symbols_unaffected(self) -> None:
        market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("10")}, now=T0)
        assert market_circuit.is_locked("global", "MAT", T0)
        assert not market_circuit.is_locked("global", "ENG", T0)

    def test_auto_unlock_at_expiry(self) -> None:
        self._lock()
        end = T0 + 300_000
        assert market_circuit.is_locked("global", "MAT", end - 1)
        assert not market_circuit.is_locked("global", "MAT", end)
        assert market_circuit.remaining_seconds("global", "MAT", end) == 0

    def test_remaining_seconds_rounds_up(self) -> None:
        self._lock()
        assert market_circuit.remaining_seconds("global", "MAT", T0) == 300
        # 剩 0.4 秒 → 显示 1（避免“显示 0 却还禁用”）
        assert market_circuit.remaining_seconds("global", "MAT", T0 + 299_600) == 1
        assert market_circuit.remaining_seconds("global", "MAT", T0 + 298_500) == 2

    def test_locked_map_is_scoped(self) -> None:
        """★★ 一个作用域的锁不能出现在另一个作用域（频道独立）。"""
        self._lock("ch:3")
        assert sorted(market_circuit.locked_map("ch:3", T0).keys()) == ["MAT"]
        assert market_circuit.locked_map("global", T0) == {}
        assert market_circuit.locked_map("ch:4", T0) == {}

    def test_fuzz_lock_set_never_exceeds_symbols(self) -> None:
        """不变量：锁定键集 ⊆ 品种表。"""
        import random

        rng = random.Random(20261014)
        prices = {s: Decimal("10") for s in ("MAT", "ENG", "POL")}
        for step in range(600):
            for s in prices:
                drift = Decimal(str(rng.uniform(-0.03, 0.03)))
                prices[s] = max(Decimal("0.01"), prices[s] * (Decimal("1") + drift))
            market_circuit.observe("global", prices, now=T0 + step * 500)
        locked = market_circuit.locked_map("global", T0 + 600 * 500)
        assert set(locked).issubset(set(SYMBOLS))
        assert len(locked) >= 1  # 600 步 ±3% 的游走必然触发过


# ===========================================================================
# 四、手动解锁（窗口重置语义）
# ===========================================================================
class TestUnlock:
    def test_only_unlocks_locked_symbols(self) -> None:
        market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("10")}, now=T0)
        assert market_circuit.unlock("global", ["MAT", "ENG"], now=T0) == ["MAT"]

    def test_unlock_does_not_immediately_relock(self) -> None:
        """★★ 手动解锁不得下一 tick 就重锁（否则解锁按钮形同虚设）。"""
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)
        market_circuit.unlock("global", ["MAT"], now=T0 + 1500)
        # 价格仍停在 8（相对旧基准 10 仍偏离 -20%）
        assert market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 2000) == []
        assert not market_circuit.is_locked("global", "MAT", T0 + 2000)

    def test_can_trigger_again_after_unlock(self) -> None:
        """★★ 解锁后新的一段 15% 波动仍能触发（功能没被永久关掉）。"""
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
        market_circuit.unlock("global", ["MAT"], now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("5")}, now=T0 + 10_000)
        assert len(events) == 1

    def test_unlocking_unlocked_symbol_does_not_touch_history(self) -> None:
        """★★ 解锁“本来没锁”的品种不许动它的历史（否则熔断静默失效一个窗口）。"""
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("9")}, now=T0 + 1000)
        before = len(market_circuit.history_snapshot("global", "MAT"))
        assert market_circuit.unlock("global", ["MAT"], now=T0 + 1000) == []
        assert len(market_circuit.history_snapshot("global", "MAT")) == before

    def test_unlock_all_covers_every_channel(self) -> None:
        for scope in ("ch:1", "ch:2"):
            market_circuit.observe(scope, {"MAT": Decimal("10")}, now=T0)
            market_circuit.observe(scope, {"MAT": Decimal("8")}, now=T0)
        released = market_circuit.unlock_all(now=T0)
        assert sorted(released.keys()) == ["ch:1", "ch:2"]
        assert market_circuit.locked_map("ch:1", T0) == {}
        assert market_circuit.locked_map("ch:2", T0) == {}


# ===========================================================================
# 五、交易拦截（只拦开仓）
# ===========================================================================
class TestTradeGate:
    def test_error_code_and_status(self) -> None:
        """SYMBOL_LOCKED 是 400（不是 403：熔断与“谁在交易”无关）。"""
        assert ErrorCode.SYMBOL_LOCKED == "SYMBOL_LOCKED"
        assert SymbolLockedError.status_code == 400

    async def test_place_order_blocked_when_locked(self, session) -> None:
        """★ 熔断中开仓被拒（业务层真跑一次 place_order）。

        ⚠️ 必须是 `async def`：本项目的 pytest 用 pytest-asyncio，
           `session` 是异步夹具；漏了 async 会因为“夹具是 async generator”而报错
           （而这里内部还要 await place_order）。

        ★★ 【2026-10-16 修正】不再用 `make_user` 造人 —— 那是 **API 注册** 夹具。
        它有两个不兼容的地方（旧写法 `await make_user(balance="1000000")` 直接报
        `unexpected keyword argument 'balance'`）：
          · 它的签名是 `(username, password=...)`，**不接受 balance** ——
            而且注册接口本身也不接受余额（初始资金由配置决定），
            想“注册出一个有指定余额的账号”本来就做不到；
          · 它返回的是 **(用户信息 dict, headers)**，而 `place_order` 需要的是
            **User ORM 实例**；传 dict 进去只会在后面报 AttributeError。
        ⇒ 服务层用例应像 test_trade.py 那样**直接造 ORM 对象**（同一个 `session`），
          这也正是本文件其它用例的形态（纯逻辑 + 服务层）。

        ★ 时间基准必须**在本用例内现场取**（见文件头 fresh_now 的说明）：
          本用例要让锁对**真实时钟**有效，因为 `place_order` 内部的熔断门
          （`market_circuit.is_locked`）用的是 `now_ms()`，而这个检查点**没有**
          可注入的 now 参数。用模块级 T0 会因 导入→执行 的时间差（全量跑可达几分钟）
          超过 300s 锁定时长而失败（实测：单跑绿、全量跑到 72% 红）。
        """
        from sqlalchemy import select

        from app.models.base import UserRole
        from app.models.user import User
        from app.services import market
        from app.services.engine.symbols import get_initial
        from app.services.trade import place_order

        market.set_prices_local({code: get_initial(code) for code in SYMBOLS})

        # 直接建 ORM 用户（与 test_trade.py 的 user 夹具同一做法）
        holder = User(username="circuit_gate", role=UserRole.PLAYER, balance=Decimal("1000000"))
        session.add(holder)
        await session.flush()

        price = market.get_current_price("MAT")
        t = fresh_now()  # ★ 现场取时（见 docstring）

        market_circuit.observe("global", {"MAT": price}, now=t)
        market_circuit.observe("global", {"MAT": price * Decimal("0.8")}, now=t)
        # 显式传 t：与 post 出去的锁同一基准，断言不受执行耗时影响
        assert market_circuit.is_locked("global", "MAT", t)

        with pytest.raises(SymbolLockedError) as excinfo:
            await place_order(session, holder, "MAT", "buy", 1, 1)
        assert excinfo.value.code == ErrorCode.SYMBOL_LOCKED
        assert excinfo.value.status_code == 400


# ===========================================================================
# 六、源码接线（剥注释）
# ===========================================================================
class TestWiring:
    def _src(self, rel: str) -> str:
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        return (root / rel).read_text(encoding="utf-8")

    def test_tick_task_observes(self) -> None:
        src = self._src("app/tasks/tick_task.py")
        assert "market_circuit.observe" in src
        assert "locked_map" in src

    def test_channel_tick_observes_by_scope(self) -> None:
        src = self._src("app/tasks/channel_tick_task.py")
        assert "market_circuit.observe" in src
        assert "scope_of" in src

    def test_close_path_does_not_check_circuit(self) -> None:
        """★★ 平仓路径**完全不含**熔断判定（Q2：只拦开仓）。"""
        src = self._src("app/services/position.py")
        assert "market_circuit" not in src
        assert "is_locked" not in src

    def test_engine_package_does_not_depend_on_circuit(self) -> None:
        """引擎包保持纯计算（不依赖 services/market_circuit）。"""
        from pathlib import Path

        engine_dir = Path(__file__).resolve().parents[1] / "app" / "services" / "engine"
        for path in engine_dir.glob("*.py"):
            assert "market_circuit" not in path.read_text(encoding="utf-8"), path.name

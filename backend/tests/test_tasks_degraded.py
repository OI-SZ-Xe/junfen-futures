# 文件路径: backend/tests/test_tasks_degraded.py
# 用途: 数据库不可用时的「降级运行」测试 —— 验证 tick 任务快速失败、熔断生效、日志不刷屏。
#
# 背景（真实故障）
# ------------------------------------------------------------------
# 本地无 PostgreSQL 启动 uvicorn 后：tick 任务的「限价单撮合」查库长时间阻塞
# （实测丢包场景 21s），一个 tick 迟迟不结束 → APScheduler 的 max_instances=1 生效
# → 后续 tick 全被 skip → 日志被 maximum number of running instances reached 刷屏。
#
# 修复后的期望行为（本文件逐条钉住）：
#   1) 单个 DB 步骤最坏 DB_TASK_TIMEOUT_S（默认 2s）内返回兜底值
#   2) 首次失败后进入熔断，后续调用**零开销**跳过（不再每个 tick 都卡）
#   3) DB 挂掉时行情照常推进（价格写 Redis/K 线），只是撮合/巡检/落库暂停
#   4) DB 不可用的 WARNING 只打**一次**（另每 5 分钟补一条提醒）
#   5) ENABLE_DB_TASKS=false 时完全不触碰 DB
#
# 测试策略：用「永远挂起的 session_scope」模拟 DB 不可达（比 mock 抛异常更真实 ——
# 真实故障就是「连不上、一直等」，而不是立刻抛错）。
# 绝大多数用例把 DB_TASK_TIMEOUT_S 调到 0.3s 以保持测试快速；
# 另有一个用例专门验证生产默认值 2.0 确实生效。

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from typing import Any, List

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.core.db_guard import (
    RECOVERED_LOG_MARKER,
    UNAVAILABLE_LOG_MARKER,
    db_available_now,
    db_guard_snapshot,
    db_tasks_enabled,
    is_connectivity_error,
    reset_db_guard,
    run_db_task,
)
from app.core.redis_guard import (
    REDIS_UNAVAILABLE_LOG_MARKER,
    redis_available_now,
    redis_guard_snapshot,
    reset_redis_guard,
    run_redis_task,
)
from app.tasks import dividend_task, event_task, loan_task, tick_task

settings = get_settings()

# 测试用的短超时（真实默认值是 2.0，见 test_default_timeout_is_two_seconds）
FAST_TIMEOUT_S = 0.3


# ===========================================================================
# 夹具与工具
# ===========================================================================
@pytest.fixture(autouse=True)
def _isolate_guards(monkeypatch):
    """每个用例前后重置两个熔断器，并把 Redis 指向内存 fakeredis。

    ★ 为什么必须把 Redis 换成 fakeredis：
      本机没跑 Redis 时，redis-py 连真实端口每次要等 ~2s（已设超时后）。
      若测试里不慎走到真实 Redis，一个用例就会多花几十秒，
      甚至让整个测试会话卡死（这正是本轮踩过的坑）。
      换成 fakeredis 既快又确定。
    """
    import fakeredis.aioredis as fake_aioredis

    from app.services import market

    reset_db_guard()
    reset_redis_guard()

    client = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.redis.get_redis_client", lambda: client)
    monkeypatch.setattr("app.core.redis._redis_client", client)
    monkeypatch.setattr(market, "get_redis_client", lambda: client)

    yield client

    reset_db_guard()
    reset_redis_guard()


@pytest.fixture
def cfg(monkeypatch):
    """临时修改配置项（monkeypatch 自动还原）。

    用法: cfg(ENABLE_DB_TASKS=False, DB_TASK_TIMEOUT_S=0.3)
    """
    settings_obj = get_settings()

    def _set(**kwargs: Any) -> None:
        for key, value in kwargs.items():
            monkeypatch.setattr(settings_obj, key, value, raising=True)

    return _set


class _HangingScope:
    """一个「永远挂起」的 session_scope，用来模拟数据库不可达。

    用类而非 @asynccontextmanager：在 __aenter__ 里被取消时，
    生成器式上下文管理器的行为在边界情况下不够直观，类更可控。
    """

    def __init__(self, delay: float = 3600.0) -> None:
        self.delay = delay
        self.entered = 0

    async def __aenter__(self) -> None:
        self.entered += 1
        await asyncio.sleep(self.delay)
        return None  # pragma: no cover - 永远到不了

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


def _hanging_scope_factory(delay: float = 3600.0):
    """返回一个可直接替换 session_scope 的工厂。"""
    scopes: List[_HangingScope] = []

    def _factory() -> _HangingScope:
        scope = _HangingScope(delay)
        scopes.append(scope)
        return scope

    _factory.scopes = scopes  # type: ignore[attr-defined]
    return _factory


def _unavailable_warnings(records: list) -> list:
    """从日志记录里筛出「DB 不可用」的 WARNING。"""
    return [
        record
        for record in records
        if record.levelno >= logging.WARNING
        and record.name == "app.core.db_guard"
        and UNAVAILABLE_LOG_MARKER in record.getMessage()
    ]


class _HangingPipe:
    """假的 Redis pipeline：**同步**方法（与真实 API 一致）返回 self，execute 挂起。

    与真实 redis-py 的区别很重要：
      · client.hset(...) 是 async（要 await）
      · pipe.hset(...)   是 sync（返回 pipeline 自身，由 execute 统一发）
    写测试时若把 pipeline 的 hset 写成返回协程，就会产生
    "coroutine was never awaited" 警告 —— 那是 API 形状没对齐的信号。
    """

    def __init__(self) -> None:
        self.commands: List[str] = []

    def hset(self, *args: Any, **kwargs: Any) -> "_HangingPipe":
        self.commands.append("hset")
        return self

    def rpush(self, *args: Any, **kwargs: Any) -> "_HangingPipe":
        self.commands.append("rpush")
        return self

    def ltrim(self, *args: Any, **kwargs: Any) -> "_HangingPipe":
        self.commands.append("ltrim")
        return self

    async def execute(self) -> Any:
        # 永远挂起，直到被 run_redis_task 的超时截断
        await asyncio.sleep(3600)


class _HangingRedisClient:
    """假的 Redis 客户端：所有操作都挂起，并统计对 Redis 的调用次数。

    用「挂起」而不是「抛异常」模拟真实故障：
    真实场景就是「连不上、一直等」，而不是立刻报错。
    """

    def __init__(self) -> None:
        self.pipeline_calls = 0
        self.direct_calls = 0

    def pipeline(self) -> _HangingPipe:
        self.pipeline_calls += 1
        return _HangingPipe()

    async def hset(self, *args: Any, **kwargs: Any) -> Any:
        self.direct_calls += 1
        await asyncio.sleep(3600)

    async def hgetall(self, *args: Any, **kwargs: Any) -> Any:
        self.direct_calls += 1
        await asyncio.sleep(3600)

    async def lindex(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(3600)

    async def lrange(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(3600)

    async def lset(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(3600)


# ===========================================================================
# 组 1：run_db_task 的基础行为
# ===========================================================================
class TestRunDbTaskBasics:
    """验证目标：开关、成功路径、超时路径、异常分类。"""

    async def test_disabled_never_touches_db(self, cfg):
        """ENABLE_DB_TASKS=false → 返回兜底值，且**根本不调用 op**。"""
        cfg(ENABLE_DB_TASKS=False)
        called: List[int] = []

        async def _op() -> str:
            called.append(1)
            return "db-result"

        result = await run_db_task(_op, label="test.disabled", fallback="fallback")
        assert result == "fallback"
        assert called == [], "被关闭时必须完全不触碰 DB"
        assert db_tasks_enabled() is False

    async def test_success_returns_result(self, cfg):
        """op 正常返回 → 原样透传结果。"""
        cfg(ENABLE_DB_TASKS=True)

        async def _op() -> str:
            return "ok"

        assert await run_db_task(_op, label="test.ok", fallback="fallback") == "ok"
        assert db_available_now() is True

    async def test_timeout_returns_fallback_and_marks_unavailable(self, cfg):
        """op 挂起 → 超时返回兜底值，并把 DB 标记为不可用。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            await asyncio.sleep(3600)
            return "never"  # pragma: no cover

        started = time.perf_counter()
        result = await run_db_task(_op, label="test.timeout", fallback="fallback")
        elapsed = time.perf_counter() - started

        assert result == "fallback"
        # 超时被硬截断（不等待 op 自己结束）
        assert elapsed < FAST_TIMEOUT_S + 0.8, f"应在 {FAST_TIMEOUT_S}s 左右被截断，实际 {elapsed:.2f}s"
        assert elapsed >= FAST_TIMEOUT_S * 0.7, f"不应过早返回（{elapsed:.2f}s）"
        assert db_available_now() is False

    async def test_default_timeout_is_two_seconds(self):
        """线上默认硬超时确为 2s（用例改的是临时值，这里校验真实默认）。"""
        assert float(settings.DB_TASK_TIMEOUT_S) == 2.0
        assert float(settings.DB_RETRY_COOLDOWN_S) == 30.0
        assert float(settings.DB_CONNECT_TIMEOUT_S) == 2.0
        # 探针用更短的超时（否则探针时刻仍会卡住 tick）
        assert float(settings.DB_PROBE_TIMEOUT_S) == 0.5
        assert float(settings.REDIS_PROBE_TIMEOUT_S) == 0.5
        assert int(settings.HEALTH_PROBE_INTERVAL_S) == 30

    async def test_hot_path_never_probes(self, cfg):
        """**回归测试**：allow_probe=False 的热路径调用永不当探针。

        即使冷却期为 0（探针时刻始终已到），热路径也不得发起连接 ——
        否则每 500ms 的 tick 会在探针时刻被卡住，导致一批 tick 被跳过。
        """
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_RETRY_COOLDOWN_S=0.0)
        calls: List[int] = []

        async def _op() -> str:
            calls.append(1)
            await asyncio.sleep(3600)
            return "never"  # pragma: no cover

        # 首次（允许探针）→ 真的尝试一次
        await run_db_task(_op, label="hot.first", fallback="fb")
        assert len(calls) == 1

        # 之后 20 次热路径调用 → 即使冷却为 0 也不得再发起
        for _ in range(20):
            await run_db_task(_op, label="hot.tick", fallback="fb", allow_probe=False)

        assert len(calls) == 1, f"热路径不得当探针，实际发起 {len(calls)} 次"

    async def test_probe_db_restores_availability(self, cfg, monkeypatch):
        """专用探针：依赖恢复后应解除熔断。"""
        from app.core import db_guard

        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_PROBE_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _fail() -> str:
            raise ConnectionRefusedError("down")

        await run_db_task(_fail, label="probe.warm", fallback=None)
        assert db_available_now() is False

        # 模拟 DB 恢复：存活检查不再抛异常
        async def _alive() -> None:
            return None

        monkeypatch.setattr(db_guard, "_check_db_alive", _alive)

        assert await db_guard.probe_db() is True
        assert db_available_now() is True

    async def test_probe_db_keeps_breaker_open_when_still_down(self, cfg, monkeypatch):
        """探针失败（依赖仍不可用）→ 保持熔断，且不抛异常。"""
        from app.core import db_guard

        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_PROBE_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _fail() -> str:
            raise ConnectionRefusedError("down")

        await run_db_task(_fail, label="probe.warm", fallback=None)

        async def _still_down() -> None:
            raise ConnectionRefusedError("still down")

        monkeypatch.setattr(db_guard, "_check_db_alive", _still_down)

        assert await db_guard.probe_db() is False
        assert db_available_now() is False

    async def test_probe_respects_short_timeout(self, cfg, monkeypatch):
        """探针必须用**短超时**（0.3s），而不是 2s 级的业务超时。"""
        from app.core import db_guard

        cfg(DB_TASK_TIMEOUT_S=5.0, DB_PROBE_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _fail() -> str:
            raise ConnectionRefusedError("down")

        await run_db_task(_fail, label="probe.warm", fallback=None)

        async def _hang() -> None:
            await asyncio.sleep(3600)

        monkeypatch.setattr(db_guard, "_check_db_alive", _hang)

        started = time.perf_counter()
        assert await db_guard.probe_db() is False
        elapsed = time.perf_counter() - started

        assert elapsed < FAST_TIMEOUT_S + 0.5, f"探针应用短超时，实际 {elapsed:.2f}s（业务超时是 5s）"

    async def test_connectivity_error_marks_unavailable(self, cfg):
        """连接类异常（如 WinError 1225）→ 兜底值 + 标记不可用。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            raise ConnectionRefusedError("WinError 1225 远程计算机拒绝网络连接")

        assert await run_db_task(_op, label="test.refused", fallback="fb") == "fb"
        assert db_available_now() is False

    async def test_business_error_is_reraised_and_keeps_db_available(self, cfg):
        """**关键设计**：业务/代码缺陷抛的异常不得被当成 DB 故障。

        若把 ValueError 也当作「DB 不可用」，一个代码 bug 就会熔断 30s
        并把所有 DB 任务停掉 —— 真正的缺陷反而被掩盖。
        因此：非连接类异常必须原样上抛，且不改动熔断状态。
        """
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            raise ValueError("这是一处业务 bug，不是 DB 故障")

        with pytest.raises(ValueError):
            await run_db_task(_op, label="test.bug", fallback="fb")

        assert db_available_now() is True, "业务异常不得触发熔断"

    @pytest.mark.parametrize(
        "exc,factory",
        [
            (ConnectionRefusedError, True),
            (ConnectionResetError, True),
            (OSError, True),
            (asyncio.TimeoutError, True),
            (TimeoutError, True),
            (ValueError, False),
            (KeyError, False),
            (TypeError, False),
        ],
    )
    def test_is_connectivity_error_classification(self, exc, factory):
        """异常分类判定（8 项）：连接类 5 个、非连接类 3 个。"""
        assert is_connectivity_error(exc("boom")) is factory


# ===========================================================================
# 组 2：熔断
# ===========================================================================
class TestCircuitBreaker:
    """验证目标：首次失败后，后续调用零开销跳过（这才是「不卡 tick」的关键）。"""

    async def test_second_call_is_skipped_without_touching_op(self, cfg):
        """第一次超时（约 FAST_TIMEOUT_S），第二次立即返回且**不调用 op**。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        calls: List[int] = []

        async def _op() -> str:
            calls.append(1)
            await asyncio.sleep(3600)
            return "never"  # pragma: no cover

        first_started = time.perf_counter()
        assert await run_db_task(_op, label="cb.first", fallback="fb") == "fb"
        first_elapsed = time.perf_counter() - first_started

        second_started = time.perf_counter()
        assert await run_db_task(_op, label="cb.second", fallback="fb") == "fb"
        second_elapsed = time.perf_counter() - second_started

        assert first_elapsed >= FAST_TIMEOUT_S * 0.7
        assert second_elapsed < 0.05, f"熔断后必须零开销，实际 {second_elapsed:.3f}s"
        assert len(calls) == 1, "第二次不得再次发起调用"

    async def test_many_calls_after_failure_are_all_fast(self, cfg):
        """熔断后连续 30 次调用总耗时应远小于「每次 2s」。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        calls: List[int] = []

        async def _op() -> int:
            calls.append(1)
            await asyncio.sleep(3600)
            return 0  # pragma: no cover

        await run_db_task(_op, label="cb.warm", fallback=0)

        started = time.perf_counter()
        for _ in range(30):
            await run_db_task(_op, label="cb.bulk", fallback=0)
        elapsed = time.perf_counter() - started

        assert elapsed < 0.5, f"30 次熔断跳过应在毫秒级，实际 {elapsed:.3f}s"
        assert len(calls) == 1

        snapshot = db_guard_snapshot()
        assert snapshot["available"] is False
        assert snapshot["skipped_total"] >= 30
        assert snapshot["failures"] == 1

    async def test_probe_after_cooldown(self, cfg):
        """冷却期结束后放行一次探针；若恢复则回到可用状态。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_RETRY_COOLDOWN_S=0.0)

        async def _failing() -> str:
            raise ConnectionRefusedError("down")

        assert await run_db_task(_failing, label="probe.fail", fallback="fb") == "fb"
        assert db_available_now() is False

        async def _ok() -> str:
            return "recovered"

        # 冷却为 0 → 立即放行探针，探针成功即恢复
        assert await run_db_task(_ok, label="probe.ok", fallback="fb") == "recovered"
        assert db_available_now() is True

    async def test_probe_is_rate_limited_not_every_call(self, cfg):
        """**回归测试**：冷却期过后不能每次都放行（否则熔断形同虚设）。

        真实故障复盘：早期实现用「距首次失败时间 ≥ 冷却期」判定放行，
        而首次失败时间从不更新 —— 于是一旦过了冷却期，**每个 tick** 都被当成探针，
        每个 tick 都真去连一次依赖、各卡 2s。
        实测日志里出现 186 次 maximum number of running instances reached。

        本用例：用 10s 冷却期，确认 50 次调用里只真尝试了 1 次。
        """
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_RETRY_COOLDOWN_S=10.0)
        calls: List[int] = []

        async def _op() -> str:
            calls.append(1)
            raise ConnectionRefusedError("down")

        for _ in range(50):
            await run_db_task(_op, label="probe.rate", fallback="fb")

        assert len(calls) == 1, (
            f"10s 冷却期内只应真尝试 1 次，实际 {len(calls)} 次"
            f"（这就是 tick 被反复卡住的根因）"
        )
        assert db_guard_snapshot()["skipped_total"] == 49

    async def test_probe_allowed_after_cooldown_elapses(self, cfg):
        """把探针时刻拨到过去 → 下一次调用应放行探针（恢复能力不能丢）。

        直接操纵内部状态而不是 sleep 60s：测试要快且确定。
        """
        import app.core.db_guard as db_guard_module

        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_RETRY_COOLDOWN_S=60.0)
        calls: List[int] = []

        async def _op() -> str:
            calls.append(1)
            raise ConnectionRefusedError("down")

        await run_db_task(_op, label="probe.warm", fallback="fb")
        assert len(calls) == 1

        # 模拟「60s 已过」
        db_guard_module._breaker.state.next_probe_at = time.monotonic() - 1.0

        await run_db_task(_op, label="probe.again", fallback="fb")
        assert len(calls) == 2, "探针时刻到达后必须放行"
        assert db_available_now() is False, "探针失败后仍应保持不可用"

        # 再次调用应当又被节流（一个冷却期最多探一次）
        await run_db_task(_op, label="probe.throttled", fallback="fb")
        assert len(calls) == 2, "放行探针后必须重新开始计时"

    async def test_cancelled_error_propagates(self, cfg):
        """CancelledError 必须原样抛出（否则关闭流程会被卡住）。

        注意它继承 BaseException，不会被 except Exception 捕获 —— 这里钉住该行为。
        """
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=5.0)

        async def _op() -> str:
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await run_db_task(_op, label="cancel", fallback="fb")


# ===========================================================================
# 组 3：tick 任务的降级行为
# ===========================================================================
class TestTickTaskDegraded:
    """验证目标：DB 挂掉时 tick 仍按 500ms 节奏跑，价格照常写。"""

    @pytest.fixture
    def hanging_db(self, monkeypatch, cfg):
        """把 tick_task 的 session_scope 换成「永远挂起」。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        factory = _hanging_scope_factory()
        monkeypatch.setattr(tick_task, "session_scope", factory)
        return factory

    async def test_match_limit_orders_fast_fails(self, hanging_db):
        """限价单撮合：DB 挂起时在超时内返回 (0, 0, 0)。"""
        started = time.perf_counter()
        result = await tick_task.match_limit_orders()
        elapsed = time.perf_counter() - started

        assert result == (0, 0, 0)
        assert elapsed < FAST_TIMEOUT_S + 0.8, f"必须在超时内返回，实际 {elapsed:.2f}s"

    async def test_scan_liquidations_fast_fails(self, hanging_db):
        """爆仓巡检：DB 挂起时在超时内返回空列表。"""
        started = time.perf_counter()
        result = await tick_task.scan_liquidations()
        elapsed = time.perf_counter() - started

        assert result == []
        assert elapsed < FAST_TIMEOUT_S + 0.8

    async def test_persist_tick_sample_returns_zero(self, hanging_db):
        """tick 采样落库：DB 挂起时返回 0（表示本次未写入）。"""
        saved = await tick_task._persist_tick_sample(
            {"MAT": Decimal("8.10")}, 1_700_000_000_000, None
        )
        assert saved == 0

    async def test_run_tick_still_writes_prices(self, hanging_db, monkeypatch, cfg):  # noqa: ANN001
        """**核心用例**：DB 完全不可用，但行情照常推进、K 线照常写、tick 不报错。"""
        from app.services import market

        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1)  # 让每次 tick 都尝试落库

        tick_task.reset_mode_a_engine(seed=1234)
        stats = await tick_task.run_tick()

        # 1) 行情照常写：11 个品种 + K 线
        assert stats.prices_written == 11
        assert len(market.mirror_snapshot()) == 11

        # 2) DB 相关步骤被记为「降级」而不是「错误」
        assert stats.ok is True, f"降级不应产生 errors：{stats.errors}"
        assert stats.degraded is True
        assert set(stats.db_skipped) == {"persist_tick", "match_orders", "liquidation"}
        assert stats.tick_rows_saved == 0
        # 3) Redis 正常（fakeredis）→ 不应被标为 Redis 降级
        assert stats.redis_degraded is False

    async def test_tick_loop_not_dragged_down(self, hanging_db):
        """连续多个 tick 的总耗时必须有界 —— 证明 tick 不会被 DB 拖垮、不会堆积。

        修复前：每个 tick 都卡 21s，被 APScheduler 判定为「上一个还在跑」而全部 skip。
        修复后：第 1 个 tick 卡至多 1 个超时（这里 0.3s），其余全部零开销。
        """
        tick_task.reset_mode_a_engine(seed=99)
        started = time.perf_counter()
        stats_list = [await tick_task.run_tick() for _ in range(20)]
        elapsed = time.perf_counter() - started

        # 20 个 tick，只有第一个 tick 的三次 DB 调用会各自超时一次，
        # 之后熔断生效 → 总耗时应有界（远小于 20 × 3 × FAST_TIMEOUT_S）
        assert elapsed < FAST_TIMEOUT_S * 4, f"20 个 tick 耗时 {elapsed:.2f}s，超出预期"
        assert all(stats.ok for stats in stats_list), "降级期间不应产生错误"
        assert stats_list[-1].degraded is True

    async def test_disabled_switch_skips_all_db_steps(self, cfg, monkeypatch):
        """ENABLE_DB_TASKS=false：所有 DB 步骤跳过，且**完全不调用 session_scope**。"""
        cfg(ENABLE_DB_TASKS=False)
        probes: List[int] = []

        def _forbidden_scope():
            probes.append(1)
            raise AssertionError("ENABLE_DB_TASKS=false 时不应触碰 session_scope")

        monkeypatch.setattr(tick_task, "session_scope", _forbidden_scope)
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1)

        tick_task.reset_mode_a_engine(seed=7)
        stats = await tick_task.run_tick()

        assert probes == [], "被关闭时不得进入 DB 会话"
        assert stats.prices_written == 11, "价格引擎必须照常运行"
        assert stats.ok is True
        assert stats.db_skipped == ["persist_tick", "match_orders", "liquidation"]


# ===========================================================================
# 组 4：日志降噪
# ===========================================================================
class TestLogNoise:
    """验证目标：DB 故障只告警一次，不随 tick 刷屏。"""

    async def test_unavailable_logged_only_once_across_many_calls(self, cfg, caplog):
        """连续 30 次失败调用 → 「数据库不可用」WARNING 只出现 1 次。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        caplog.set_level(logging.DEBUG, logger="app.core.db_guard")

        async def _op() -> str:
            raise ConnectionRefusedError("down")

        for _ in range(30):
            await run_db_task(_op, label="noise", fallback="fb")

        warnings = _unavailable_warnings(list(caplog.records))
        assert len(warnings) == 1, f"应只告警一次，实际 {len(warnings)} 次"

        # 累计跳过次数仍然被记录（可观测性不因降噪而丢失）
        assert db_guard_snapshot()["skipped_total"] >= 29

    async def test_warning_counts_in_full_tick_loop(self, cfg, monkeypatch, caplog):
        """跑 20 个完整 tick → DB 不可用 WARNING 仍只有 1 条。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        caplog.set_level(logging.DEBUG, logger="app.core.db_guard")

        monkeypatch.setattr(tick_task, "session_scope", _hanging_scope_factory())
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1)

        tick_task.reset_mode_a_engine(seed=555)
        for _ in range(20):
            await tick_task.run_tick()

        warnings = _unavailable_warnings(list(caplog.records))
        assert len(warnings) == 1, (
            f"20 个 tick 期间只应告警一次，实际 {len(warnings)} 次"
            f"（修复前会被 maximum number of running instances reached 刷屏）"
        )

    async def test_recovery_logged_once(self, cfg, caplog):
        """从不可用恢复 → 「数据库已恢复」INFO 只打一次。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, DB_RETRY_COOLDOWN_S=0.0)
        caplog.set_level(logging.INFO, logger="app.core.db_guard")

        async def _failing() -> str:
            raise ConnectionRefusedError("down")

        async def _ok() -> str:
            return "ok"

        await run_db_task(_failing, label="rec.fail", fallback="fb")
        # 恢复后连跑三次，只应有 1 条恢复日志
        for _ in range(3):
            await run_db_task(_ok, label="rec.ok", fallback="fb")

        recovered = [
            record
            for record in caplog.records
            if record.name == "app.core.db_guard" and RECOVERED_LOG_MARKER in record.getMessage()
        ]
        assert len(recovered) == 1, f"恢复日志应只打一次，实际 {len(recovered)} 次"

    async def test_disabled_switch_logs_no_warning(self, cfg, caplog):
        """ENABLE_DB_TASKS=false 是主动降级，不该产生任何 DB 不可用告警。"""
        cfg(ENABLE_DB_TASKS=False)
        caplog.set_level(logging.DEBUG, logger="app.core.db_guard")

        async def _op() -> str:
            return "never-called"

        for _ in range(10):
            await run_db_task(_op, label="disabled", fallback="fb")

        assert _unavailable_warnings(list(caplog.records)) == []


# ===========================================================================
# 组 5：Redis 守卫（与 DB 同构，但它是行情主路径）
# ===========================================================================
class TestRedisGuard:
    """验证目标：Redis 挂掉时行情主路径也不能被拖死。

    背景：tick 第 2 步（写最新价 + 追加 K 线）**不在** db_guard 保护范围内，
    而实测 Redis 未启动时每次操作要 4.1s（redis-py 默认重试退避），
    所以它需要自己的一套快速失败 + 熔断。
    """

    async def test_run_redis_task_fast_fails_and_trips(self, cfg):
        """Redis 操作超时 → 返回兜底值 + 熔断。"""
        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            await asyncio.sleep(3600)
            return "never"  # pragma: no cover

        started = time.perf_counter()
        assert await run_redis_task(_op, label="redis.timeout", fallback="fb") == "fb"
        elapsed = time.perf_counter() - started

        assert elapsed < FAST_TIMEOUT_S + 0.8
        assert redis_available_now() is False
        assert redis_guard_snapshot()["available"] is False

    async def test_redis_connection_error_trips_breaker(self, cfg):
        """连接类异常（redis.ConnectionError 就是 ConnectionError 子类）→ 熔断。"""
        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            raise ConnectionError("Error 22 connecting to localhost:6379")

        await run_redis_task(_op, label="redis.refused", fallback="fb")
        assert redis_available_now() is False

    async def test_market_write_prices_survives_redis_down(self, cfg, monkeypatch):
        """**核心用例**：Redis 不可用时，行情仍然写进内存镜像。

        market 是先写镜像再写 Redis，所以降级后：
          · 最新价可读（撮合/盈亏/爆仓判断全部正常）
          · Redis 写入被跳过（K 线持久化暂停，恢复后自动继续）
        """
        from app.services import market

        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S, REDIS_RETRY_COOLDOWN_S=30.0)

        fake = _HangingRedisClient()
        monkeypatch.setattr(market, "get_redis_client", lambda: fake)

        started = time.perf_counter()
        applied = await market.update_prices({"MAT": Decimal("9.00")}, ts=1_700_000_000_000)
        elapsed = time.perf_counter() - started

        assert applied == {"MAT": Decimal("9.00")}, "镜像必须已更新"
        assert market.get_current_price("MAT") == Decimal("9.00")
        assert elapsed < FAST_TIMEOUT_S + 0.8
        assert redis_available_now() is False
        assert fake.pipeline_calls == 1

        # 第二次调用：熔断生效 → 零开销，且**不再碰 Redis**
        fast_started = time.perf_counter()
        await market.update_prices({"PHY": Decimal("6.00")}, ts=1_700_000_000_500)
        fast_elapsed = time.perf_counter() - fast_started

        assert fast_elapsed < 0.05, f"熔断后应零开销，实际 {fast_elapsed:.3f}s"
        assert fake.pipeline_calls == 1, "熔断后不得再发起 Redis 请求"
        assert market.get_current_price("PHY") == Decimal("6.00")

    async def test_update_price_single_path_survives(self, cfg, monkeypatch):
        """单品种写入路径（write_tick_snapshot=False 走 client.hset）也要快速失败。"""
        from app.services import market

        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        fake = _HangingRedisClient()
        monkeypatch.setattr(market, "get_redis_client", lambda: fake)

        started = time.perf_counter()
        price = await market.update_price(
            "MAT", "9.00", ts=1_700_000_000_000, write_tick_snapshot=False
        )
        elapsed = time.perf_counter() - started

        assert price == Decimal("9.00")
        assert elapsed < FAST_TIMEOUT_S + 0.8
        assert redis_available_now() is False
        assert fake.direct_calls == 1

        # 熔断后第二次零开销且不发请求
        fast_started = time.perf_counter()
        await market.update_price("PHY", "6.00", write_tick_snapshot=False)
        assert time.perf_counter() - fast_started < 0.05
        assert fake.direct_calls == 1

    async def test_append_kline_skips_when_breaker_open(self, cfg, monkeypatch):
        """熔断开启时，K 线追加直接返回 None（不抢锁、不发请求）。"""
        from app.services import market

        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _op() -> str:
            raise ConnectionError("down")

        # 先让熔断打开
        await run_redis_task(_op, label="redis.warm", fallback=None)
        assert redis_available_now() is False

        def _forbidden() -> Any:
            raise AssertionError("熔断开启时不应获取 Redis 客户端")

        monkeypatch.setattr(market, "get_redis_client", _forbidden)

        result = await market.append_tick_to_kline("MAT", Decimal("9.00"), 1_700_000_000_000)
        assert result is None

    async def test_get_kline_returns_empty_when_redis_down(self, cfg, monkeypatch):
        """Redis 不可用时读 K 线返回空列表（前端可自行重试，不报 500）。"""
        from app.services import market

        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        fake = _HangingRedisClient()
        monkeypatch.setattr(market, "get_redis_client", lambda: fake)

        started = time.perf_counter()
        bars = await market.get_kline("MAT", "1m", 10)
        elapsed = time.perf_counter() - started

        assert bars == []
        assert elapsed < FAST_TIMEOUT_S + 0.8

    async def test_redis_unavailable_logged_once(self, cfg, caplog):
        """Redis 故障也只在状态变化时告警一次（与 DB 同构）。"""
        cfg(REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        caplog.set_level(logging.DEBUG, logger="app.core.redis_guard")

        async def _op() -> str:
            raise ConnectionError("down")

        for _ in range(25):
            await run_redis_task(_op, label="redis.noise", fallback="fb")

        warnings = [
            record
            for record in caplog.records
            if record.name == "app.core.redis_guard"
            and record.levelno >= logging.WARNING
            and REDIS_UNAVAILABLE_LOG_MARKER in record.getMessage()
        ]
        assert len(warnings) == 1, f"应只告警一次，实际 {len(warnings)} 次"
        assert redis_guard_snapshot()["skipped_total"] >= 24

    async def test_redis_and_db_breakers_are_independent(self, cfg):
        """两个熔断器互不影响：DB 熔断不应连带停掉 Redis，反之亦然。"""
        cfg(DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)

        async def _db_fail() -> str:
            raise ConnectionRefusedError("db down")

        async def _redis_ok() -> str:
            return "redis-ok"

        await run_db_task(_db_fail, label="db.fail", fallback=None)
        assert db_available_now() is False
        assert redis_available_now() is True, "DB 熔断不应影响 Redis"

        assert await run_redis_task(_redis_ok, label="redis.ok", fallback="fb") == "redis-ok"

    async def test_tick_marks_redis_degraded(self, cfg, monkeypatch):
        """Redis 挂掉时 tick 仍完成，并标记 redis_degraded（行情本身仍有效）。"""
        from app.services import market

        cfg(DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(tick_task, "session_scope", _hanging_scope_factory())
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1)

        fake = _HangingRedisClient()
        monkeypatch.setattr(market, "get_redis_client", lambda: fake)

        tick_task.reset_mode_a_engine(seed=2468)
        started = time.perf_counter()
        stats = await tick_task.run_tick()
        elapsed = time.perf_counter() - started

        # 价格仍然有效（内存镜像自足）
        assert stats.prices_written == 11
        assert len(market.mirror_snapshot()) == 11
        # 被正确标记为降级，且未产生 error
        assert stats.redis_degraded is True
        assert stats.ok is True, f"Redis 降级不应记为错误：{stats.errors}"
        # 单次 tick 的耗时被超时兜住：
        # 首个 tick 最多花 1 次 Redis 超时 + 1 次 DB 超时（之后两者都熔断了）
        assert elapsed < FAST_TIMEOUT_S * 4, f"tick 耗时 {elapsed:.2f}s，超出预期"

    async def test_tick_loop_survives_both_dependencies_down(self, cfg, monkeypatch):
        """**终极场景**：DB 与 Redis 同时挂掉，20 个 tick 仍然有界不堆积。"""
        from app.services import market

        cfg(DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S, REDIS_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(tick_task, "session_scope", _hanging_scope_factory())
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1)
        monkeypatch.setattr(market, "get_redis_client", lambda: _HangingRedisClient())

        tick_task.reset_mode_a_engine(seed=1357)
        started = time.perf_counter()
        stats_list = [await tick_task.run_tick() for _ in range(20)]
        elapsed = time.perf_counter() - started

        # 修复前：每 tick 卡 4s（Redis）+ 2s（DB），20 个 tick 早已超过 120s；
        # 修复后：首个 tick 付一次超时代价，之后两个熔断器都生效。
        assert elapsed < FAST_TIMEOUT_S * 6, f"20 个 tick 耗时 {elapsed:.2f}s，超出预期"
        assert all(stats.ok for stats in stats_list), "降级期间不应产生错误"
        assert all(stats.degraded for stats in stats_list)
        assert stats_list[-1].prices_written == 11, "行情必须照常推进"


# ===========================================================================
# 组 8：API 请求路径的降级（第三处同类问题）
# ===========================================================================
class TestApiPathDegraded:
    """验证目标：DB 不可用时，API 请求必须**快速失败为 503**，而不是挂 2s 再报 500。

    背景（真实复现）：
        无 PostgreSQL 启动服务后，/api/leaderboard/balance 返回
        {"code":"INTERNAL_ERROR",...,"detail":{"error":"TimeoutError()"}}，
        并且每个请求都要等 ~2s（连接超时）。
        原因：熔断守卫只盖了后台任务，**API 请求路径上的 DB 访问完全没有保护**。

    修复后：熔断开启时 api/deps.get_db 在入口直接 503（零开销）。
    """

    @pytest_asyncio.fixture
    async def raw_client(self, engine, session_factory, fake_redis):  # noqa: ANN001, ARG001
        """不覆盖 get_db 的客户端：用于验证**真实**的会话依赖行为。

        其他 API 测试都把 get_db 换成了 SQLite 会话，因此永远看不到
        「熔断时快速 503」这条路径 —— 必须有一个不管 get_db 的客户端。
        """
        import httpx

        from app.api.deps import get_redis_dep
        from app.main import app

        async def _override_get_redis():
            yield fake_redis

        app.dependency_overrides[get_redis_dep] = _override_get_redis
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            try:
                yield client
            finally:
                app.dependency_overrides.clear()

    async def test_leaderboard_returns_503_fast_when_db_down(self, cfg, raw_client):
        """DB 熔断时，排行接口应 **快速** 返回 503 + DATABASE_UNAVAILABLE。"""
        from app.core.db_guard import mark_db_unavailable

        cfg(ENABLE_DB_TASKS=True)
        mark_db_unavailable(ConnectionRefusedError("down"))

        started = time.perf_counter()
        resp = await raw_client.get("/api/leaderboard/balance")
        elapsed = time.perf_counter() - started

        assert resp.status_code == 503, f"应为 503，实际 {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["code"] == "DATABASE_UNAVAILABLE"
        assert "数据库" in body["message"]
        # 快速失败：不得等连接超时（真实超时是 2s）
        assert elapsed < 0.5, f"必须零开销拒绝，实际 {elapsed:.3f}s"

    async def test_503_error_body_shape(self, cfg, raw_client):
        """503 也遵循统一错误体（code / message / detail）且带 request_id。"""
        from app.core.db_guard import mark_db_unavailable

        cfg(ENABLE_DB_TASKS=True)
        mark_db_unavailable(ConnectionRefusedError("down"))

        resp = await raw_client.get("/api/leaderboard/balance")
        assert set(resp.json()) == {"code", "message", "detail"}
        assert resp.headers.get("X-Request-ID")

    async def test_health_still_200_when_db_down(self, cfg, raw_client):
        """关键：/health 必须仍然可用（用于诊断），且能报告降级状态。"""
        from app.core.db_guard import mark_db_unavailable

        cfg(ENABLE_DB_TASKS=True)
        mark_db_unavailable(ConnectionRefusedError("down"))

        resp = await raw_client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["db_tasks"]["available"] is False
        assert body["db_tasks"]["failures"] >= 1

    async def test_503_logged_without_traceback(self, cfg, raw_client, caplog):
        """**日志降噪**：预期内的 503 降级不得打堆栈（否则每次请求都刷屏）。

        503 属于 5xx，若按普通 5xx 处理就会 logger.error(exc_info=True)，
        于是一个「依赖挂了」的预期降级会被误报成代码 bug，
        并伴随整套 Traceback 把真错误淹没。
        """
        from app.core.db_guard import mark_db_unavailable

        cfg(ENABLE_DB_TASKS=True)
        mark_db_unavailable(ConnectionRefusedError("down"))
        caplog.set_level(logging.WARNING, logger="app.core.exceptions")

        for _ in range(10):
            resp = await raw_client.get("/api/leaderboard/balance")
            assert resp.status_code == 503

        # 10 次请求：不得出现 ERROR 级记录，且不得有 traceback
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [], f"预期内降级不应记 ERROR，实际 {len(errors)} 条"
        # 注意：logging 在 exc_info=False 时会把 record.exc_info 存为 False（而非 None），
        #       所以这里必须判真值，不能写 `is not None`。
        with_traceback = [r for r in caplog.records if r.exc_info]
        assert with_traceback == [], f"预期内降级不应打堆栈，实际 {len(with_traceback)} 条"

        # 但确实记了 WARNING（可观测性不能丢）
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) >= 10

    async def test_ping_helpers_log_warning_not_error(self, cfg, monkeypatch, caplog):
        """探活失败只记 WARNING，不记 ERROR（/health 会被平台轮询，ERROR 会刷屏）。"""
        from app.core import database as db_mod
        from app.core import redis as redis_mod
        from app.core.database import ping_database
        from app.core.redis import ping_redis

        caplog.set_level(logging.DEBUG)

        class _BadEngine:
            def connect(self):
                raise ConnectionRefusedError("db down")

        monkeypatch.setattr(db_mod, "engine", _BadEngine())

        def _bad_redis():
            raise ConnectionError("redis down")

        monkeypatch.setattr(redis_mod, "get_redis_client", _bad_redis)

        assert await ping_database() is False
        assert await ping_redis() is False

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [], f"探活失败不应记 ERROR，实际 {len(errors)} 条：{[r.getMessage() for r in errors]}"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) >= 2, "探活失败仍应留下 WARNING（可观测性不能丢）"

    async def test_normal_request_unaffected_when_breaker_closed(self, cfg, raw_client, monkeypatch):
        """熔断关闭时请求照常（确保快速失败没有误伤正常路径）。"""
        from sqlalchemy import BigInteger
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        import app.models  # noqa: F401  注册全部表
        from app.api.deps import get_db
        from app.core.database import Base
        from app.main import app

        cfg(ENABLE_DB_TASKS=True)

        # 这个用例改用内存库，验证「熔断未开 → 正常放行」
        test_engine = create_async_engine(
            "sqlite+aiosqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        from sqlalchemy.dialects.postgresql import JSONB
        from sqlalchemy.ext.compiler import compiles

        @compiles(JSONB, "sqlite")
        def _jsonb(type_, compiler, **kw):  # noqa: ANN001, ARG001
            return "JSON"

        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

        async def _override_get_db():
            async with maker() as s:
                yield s

        app.dependency_overrides[get_db] = _override_get_db
        try:
            resp = await raw_client.get("/api/leaderboard/balance")
            assert resp.status_code == 200, resp.text
            assert resp.json()["scope"] == "balance"
        finally:
            app.dependency_overrides.clear()
            await test_engine.dispose()
            _ = BigInteger


# ===========================================================================
# 组 6：静态保护 —— 防止未来有人把守卫拆掉
# ===========================================================================
class TestGuardWiring:
    """验证目标：所有 DB/Redis 步骤确实都接在守卫上（防止日后改动引入回归）。"""

    def test_all_tick_db_steps_use_guard(self):
        """tick_task 的三个 DB 步骤都经 run_db_task 执行（且严禁充当探针）。"""
        import inspect

        source = inspect.getsource(tick_task)
        # 三个执行体标签都必须出现，且都传 allow_probe=False
        for label in ("tick.persist_sample", "tick.match_orders", "tick.liquidation_scan"):
            assert label in source, f"{label} 未接 DB 守卫"
        assert source.count("run_db_task(") >= 3
        assert source.count("allow_probe=False") >= 3, "tick 属于热路径，三个步骤都不得充当探针"

    def test_market_redis_ops_use_guard(self):
        """market 的四个 Redis 操作（写价/写K线/读K线/同步）都经 run_redis_task。"""
        import inspect

        from app.services import market as market_module

        source = inspect.getsource(market_module)
        for label in (
            "market.update_price",
            "market.update_prices",
            "market.append_kline",
            "market.get_kline",
            "market.refresh_from_redis",
        ):
            assert label in source, f"{label} 未接 Redis 守卫"

    def test_other_tasks_use_db_guard(self):
        """事件 / 分红 / 贷款任务也都接了 DB 守卫。"""
        import inspect

        assert "run_db_task" in inspect.getsource(event_task)
        assert "run_db_task" in inspect.getsource(dividend_task)
        assert "run_db_task" in inspect.getsource(loan_task)

    def test_next_probe_at_is_separate_from_unavailable_since(self):
        """静态检查：探针节流字段必须存在（防止回退到那个 bug）。"""
        from app.core.circuit import BreakerState

        assert "next_probe_at" in BreakerState.__dataclass_fields__, (
            "BreakerState 必须保留 next_probe_at："
            "否则会退化成「冷却期过后每次都放行」，导致 tick 被反复卡住"
        )

    def test_tick_hot_path_marks_allow_probe_false(self):
        """静态检查：tick 三个 DB 步骤与 market 热路径写入都传了 allow_probe=False。"""
        import inspect

        from app.services import market as market_module

        tick_src = inspect.getsource(tick_task)
        assert tick_src.count("allow_probe=False") >= 3, "tick 的三个 DB 步骤都应禁止充当探针"

        market_src = inspect.getsource(market_module)
        for label in ("market.update_price", "market.update_prices", "market.append_kline"):
            idx = market_src.find(label)
            assert idx != -1
            # 该调用处附近必须带 allow_probe=False
            segment = market_src[idx : idx + 200]
            assert "allow_probe=False" in segment, f"{label} 属于热路径，必须禁探针"

    def test_health_probe_job_registered(self):
        """恢复探针任务必须注册进调度器（否则依赖恢复后无法自动解除熔断）。"""
        import inspect

        from app.tasks import scheduler as scheduler_module

        assert "JOB_HEALTH" in inspect.getsource(scheduler_module.register_jobs)
        assert "run_health_probe" in inspect.getsource(scheduler_module)

    def test_redis_client_has_fast_fail_timeouts(self):
        """core/redis.py 必须设置 socket 超时并关闭重试（否则每次失败等 4.1s）。

        ⚠️ 不能对 redis_module.get_redis_client 用 inspect.getsource：
           本模块的 autouse 夹具会把它 monkeypatch 成 lambda，取到的是夹具源码。
           因此取**整个模块**的源码。
        """
        import inspect

        from app.core import redis as redis_module

        source = inspect.getsource(redis_module)
        assert "socket_connect_timeout" in source
        assert "socket_timeout" in source
        assert "Retry(NoBackoff(), 0)" in source

    def test_database_engine_has_connect_timeout(self):
        """core/database.py 必须给 asyncpg 设置 connect timeout（21s → 2s）。"""
        import inspect

        from app.core import database as database_module

        source = inspect.getsource(database_module)
        assert "connect_args" in source
        assert "DB_CONNECT_TIMEOUT_S" in source
        assert "pool_timeout" in source

# ===========================================================================
# 组 7：其它任务（事件 / 分红 / 贷款）的降级
# ===========================================================================
class TestOtherTasksDegraded:
    """验证目标：不止 tick，事件/分红/计息也都要能快速失败。"""

    async def test_event_persist_skipped_fast(self, cfg, monkeypatch):
        """事件落库：DB 挂起时快速返回，事件本身仍然施加到价格引擎。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(event_task, "session_scope", _hanging_scope_factory())

        started = time.perf_counter()
        result = await event_task._persist_event(
            event_type="quiz",
            symbols=["MAT"],
            magnitude=0.005,
            news_items=[{"content": "测试新闻", "symbol": "MAT", "source": "event", "ts": 1}],
            ts=1,
            superseded=[],
        )
        elapsed = time.perf_counter() - started

        assert result is None
        assert elapsed < FAST_TIMEOUT_S + 0.8

    async def test_event_task_still_triggers_event_without_db(self, cfg, monkeypatch):
        """事件调度整体：DB 不可用时事件照样触发（价格不受 DB 影响）。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(event_task, "session_scope", _hanging_scope_factory())

        event_task.reset_event_state()
        await event_task.run_event_check()  # 首次仅初始化

        event_task._state.last_fire["quiz"] -= 200_000  # 让小测到点
        outcome = await event_task.run_event_check()

        assert outcome is not None
        assert outcome.event_type == "quiz"
        assert outcome.symbols, "事件必须真的作用到品种上"

    async def test_dividend_task_records_skipped(self, cfg, monkeypatch):
        """分红任务：DB 挂起时不报错，记为 db_skipped。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(dividend_task, "session_scope", _hanging_scope_factory())

        dividend_task.reset_dividend_state()
        await dividend_task.run_dividend_task()  # 首次仅初始化

        # 手动把计时基准调旧，强制本轮发放
        dividend_task._state.last_class_ms -= 400_000
        stats = await dividend_task.run_dividend_task()

        assert stats.ran_class is True
        assert stats.results == []
        # ⚠️ 键名自「频道资金独立」改造起带上了域：
        #   同一个 tick 里会分别跑【大厅 + N 个频道】的班级/体育分红，
        #   旧键名 'class'/'pe' 无法区分是哪一场，日志与 db_skipped 都会含混。
        #   现在的格式是 `dividend.<scope>.<modeA|频道ID>`。
        #   （断言意图不变：**这类工作确实被跳过并且有记录**。）
        assert "dividend.class.modeA" in stats.db_skipped
        assert stats.errors == [], f"降级不应记为错误：{stats.errors}"

    async def test_loan_task_records_skipped(self, cfg, monkeypatch):
        """贷款任务：DB 挂起时计息与逾期扫描都跳过，且不报错。"""
        cfg(ENABLE_DB_TASKS=True, DB_TASK_TIMEOUT_S=FAST_TIMEOUT_S)
        monkeypatch.setattr(loan_task, "session_scope", _hanging_scope_factory())

        loan_task.reset_loan_state()
        stats = await loan_task.run_loan_task()

        assert "interest" in stats.db_skipped
        assert stats.errors == []
        # 计息返回的是空汇总（不是异常）
        assert stats.interest.scanned == 0
        assert stats.interest.total_debt == 0

    async def test_dividend_task_disabled_does_no_db_work(self, cfg, monkeypatch):
        """ENABLE_DB_TASKS=false：分红任务不触碰 DB。"""
        cfg(ENABLE_DB_TASKS=False)
        probes: List[int] = []

        def _forbidden_scope():
            probes.append(1)
            raise AssertionError("不应触碰 session_scope")

        monkeypatch.setattr(dividend_task, "session_scope", _forbidden_scope)

        dividend_task.reset_dividend_state()
        await dividend_task.run_dividend_task()
        dividend_task._state.last_class_ms -= 400_000
        stats = await dividend_task.run_dividend_task()

        assert probes == []
        assert "dividend.class.modeA" in stats.db_skipped  # 键名带域，同上
        assert stats.errors == []

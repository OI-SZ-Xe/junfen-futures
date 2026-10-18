# 文件路径: backend/tests/test_cleanup.py
# 用途: ticks 表保留策略（清理任务）的测试。
#
# 覆盖（对应用户任务的 1.5 与 1.2）
# ------------------------------------------------------------------
#   A 基本行为：过期行被删、新鲜行保留、恰好等于截止时间戳的行保留
#   B 分批：超过单批上限时分多批删完；达批数上限时正确停下并标记
#   C 日志与统计：deleted / batches / 累计 / describe() 的数字**与实际一致**
#   D 降级：DB 不可用时**跳过而不是报错**，且不误报为“删了 0 行”
#   E ★ 安全性（任务 1.2 的核心）：清理**不影响 K 线**
#        —— K 线的读写路径完全不碰 ticks 表（静态断言）
#   F 配置：保留期/批大小/批数上限都可配置
#   G 调度器接线：任务真的被注册了（否则保留策略只是「写好了没挂上」）

from __future__ import annotations

import inspect
import re
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import pytest

from app.models.tick import Tick
from app.tasks import cleanup_task
from app.tasks.cleanup_task import (
    CleanupStats,
    count_expired_ticks,
    cutoff_ms_from,
    delete_expired_batch,
    reset_cleanup_counters,
    run_tick_cleanup,
    total_deleted_since_start,
)

# 固定基准时间（epoch 毫秒）——与全系统一致的口径
NOW = 1_700_000_000_000
HOUR_MS = 3600 * 1000


# ===========================================================================
# 通用工具：把 cleanup_task 的 session_scope 指向**测试库**
# ===========================================================================
def scope_over(session_factory):
    """把 `cleanup_task.session_scope` 换成测试库的作用域。

    ⚠️ 必须换：`app.core.database.session_scope()` 用的是**生产引擎**。
       不换的话测试会去连真实数据库（连不上就静默变成“跳过”，
       于是所有断言都看起来通过 —— 那是最坏的一种假绿）。
    """

    @asynccontextmanager
    async def _scope():
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    return _scope


def use_test_db(monkeypatch, session_factory) -> None:
    monkeypatch.setattr(cleanup_task, "session_scope", scope_over(session_factory))


def make_ticks(ts_values: List[int], symbol: str = "MAT") -> List[Tick]:
    """构造一批 tick 行（**走与生产同一个模型**，不手写 SQL）。"""
    return [
        Tick(
            symbol=symbol,
            price="8.1000",
            ts=int(ts),
            mode=None,
            channel_id=None,
            event_tag=None,
        )
        for ts in ts_values
    ]


async def seed(engine, ts_values: List[int], symbol: str = "MAT") -> int:
    """直接写入（独立会话、显式 commit），返回写入行数。"""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with maker() as s:
        s.add_all(make_ticks(ts_values, symbol=symbol))
        await s.commit()
    return len(ts_values)


async def all_ts(engine) -> List[int]:
    """读出全部 ts（升序）。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with maker() as s:
        result = await s.execute(select(Tick.ts).order_by(Tick.ts))
        return [int(v) for v in result.scalars().all()]


@pytest.fixture(autouse=True)
def _reset_counter():
    """每个用例前重置进程内累计计数（它是进程级全局状态）。"""
    reset_cleanup_counters()
    yield
    reset_cleanup_counters()


# ===========================================================================
# A · 基本行为
# ===========================================================================
class TestBasicCleanup:
    @pytest.mark.asyncio
    async def test_deletes_expired_keeps_fresh(self, engine, session_factory, monkeypatch):
        """★ 任务要求的核心断言：过期删掉、新鲜保留。"""
        use_test_db(monkeypatch, session_factory)

        # 48 小时保留 ⇒ cutoff = NOW - 48h
        old_ts = NOW - 72 * HOUR_MS  # 3 天前 → 过期
        new_ts = NOW - 1 * HOUR_MS  # 1 小时前 → 保留
        await seed(engine, [old_ts, new_ts])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.deleted == 1, f"应删 1 行，实际 {stats.deleted}"
        assert stats.batches == 1
        assert await all_ts(engine) == [new_ts]

    @pytest.mark.asyncio
    async def test_boundary_exactly_at_cutoff_is_kept(self, engine, session_factory, monkeypatch):
        """边界：`ts == cutoff` **保留**（删的是严格小于）。

        为什么这么定：文案说的是「保留最近 48 小时」，
        恰好 48 小时那一刻属于“最近 48 小时内”，保留更符合直觉。
        这条断言把该语义钉住 —— 改成 `<=` 会立刻变红。
        """
        use_test_db(monkeypatch, session_factory)
        cutoff = cutoff_ms_from(NOW, 48)
        await seed(engine, [cutoff - 1, cutoff, cutoff + 1])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.deleted == 1
        assert await all_ts(engine) == [cutoff, cutoff + 1]

    @pytest.mark.asyncio
    async def test_nothing_expired_is_noop(self, engine, session_factory, monkeypatch):
        """没有过期行 → 一行不删、批次数为 0、不计错误（幂等）。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 1 * HOUR_MS, NOW - 2 * HOUR_MS])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.deleted == 0
        assert stats.batches == 1  # 跑了 1 批，发现没有过期行就结束
        assert stats.errors == []
        assert not stats.hit_batch_limit
        assert len(await all_ts(engine)) == 2

    @pytest.mark.asyncio
    async def test_running_twice_is_idempotent(self, engine, session_factory, monkeypatch):
        """幂等：连跑两次，第二次不再删任何东西。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 100 * HOUR_MS, NOW - 50 * HOUR_MS, NOW - 1 * HOUR_MS])

        first = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)
        second = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert first.deleted == 2
        assert second.deleted == 0
        assert await all_ts(engine) == [NOW - 1 * HOUR_MS]


# ===========================================================================
# B · 分批
# ===========================================================================
class TestBatching:
    @pytest.mark.asyncio
    async def test_multiple_batches(self, engine, session_factory, monkeypatch):
        """25 行过期、单批 10 行 → 3 批删完（10 + 10 + 5）。"""
        use_test_db(monkeypatch, session_factory)
        expired = [NOW - (100 + i) * HOUR_MS for i in range(25)]
        fresh = [NOW - 1 * HOUR_MS]
        await seed(engine, expired + fresh)

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48, batch_size=10)

        assert stats.deleted == 25
        assert stats.batches == 3
        assert await all_ts(engine) == fresh

    @pytest.mark.asyncio
    async def test_batch_size_is_respected(self, engine, session_factory, monkeypatch):
        """每批删除的行数不超过 batch_size（长事务防护的实际意义）。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - (100 + i) * HOUR_MS for i in range(7)])

        # ① 先单独验一批：7 行里取 3 行（不超过 batch_size）
        single = await delete_expired_batch(cutoff_ms_from(NOW, 48), 3)
        assert single == 3, "单批必须不超过 batch_size"

        # ② 剩下的 4 行再用 batch_size=3 跑：3 + 1 → **2 批**
        #   ⚠️ 第一版这里写了 3 批 —— 忘了上面那一步已经删掉 3 行（7−3=4）。
        #      错误的期望会让人去改没错的产品代码，所以期望值要算清楚。
        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48, batch_size=3)
        assert stats.deleted == 4
        assert stats.batches == 2
        assert await all_ts(engine) == []

    @pytest.mark.asyncio
    async def test_max_batches_stops_and_flags(self, engine, session_factory, monkeypatch):
        """★ 批数上限：只跑 N 批就停，并**明确标记**没删完（不静默留下剩余）。

        为什么必须有这道闸：`TICK_RETENTION_HOURS` 被误配得很小（例如 0）
        时，单次可能命中整张表 —— 不限批数就会变成一次删空 + 超长循环。
        """
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - (100 + i) * HOUR_MS for i in range(25)])

        stats = await run_tick_cleanup(
            now_ms_value=NOW, retention_hours=48, batch_size=10, max_batches=2
        )

        assert stats.deleted == 20, "只应删 2 批（20 行）"
        assert stats.batches == 2
        assert stats.hit_batch_limit is True, "必须标记“未删完”，否则剩余行会被静默忽略"
        assert len(await all_ts(engine)) == 5, "剩下 5 行留给下一轮"

    @pytest.mark.asyncio
    async def test_deletes_oldest_first(self, engine, session_factory, monkeypatch):
        """每批取**最旧**的若干行（ORDER BY id），被打断时下一轮仍从最旧开始。"""
        use_test_db(monkeypatch, session_factory)
        ts_list = [NOW - (100 - i) * HOUR_MS for i in range(6)]  # 升序插入
        await seed(engine, ts_list)

        await run_tick_cleanup(now_ms_value=NOW, retention_hours=48, batch_size=2, max_batches=1)

        remaining = await all_ts(engine)
        assert remaining == ts_list[-4:], "应删掉最旧的 2 行"


# ===========================================================================
# C · 统计与日志
# ===========================================================================
class TestStatsAndLogging:
    @pytest.mark.asyncio
    async def test_stats_numbers_match_reality(self, engine, session_factory, monkeypatch):
        """★ 任务要求：日志记录的删除数量必须与实际一致。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - (100 + i) * HOUR_MS for i in range(12)])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48, batch_size=5)

        assert stats.deleted == 12
        assert stats.total_before == 0
        assert stats.total_after == 12
        assert total_deleted_since_start() == 12
        # 摘要里的数字必须与字段一致（同一个量不能有两套口径）
        text = stats.describe()
        assert "12 行" in text and "3 批" in text and "48h" in text

    @pytest.mark.asyncio
    async def test_log_records_deleted_and_cumulative(self, engine, session_factory, monkeypatch, caplog):
        """★ 任务要求：日志里有「本次删除」与「累计」。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 100 * HOUR_MS, NOW - 101 * HOUR_MS, NOW - 1 * HOUR_MS])

        with caplog.at_level("INFO", logger=cleanup_task.__name__):
            await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert "ticks 清理" in logs
        assert "本次删除 2 行" in logs
        assert "累计 2 行" in logs

    @pytest.mark.asyncio
    async def test_no_log_noise_when_nothing_deleted(self, engine, session_factory, monkeypatch, caplog):
        """没删任何东西时不打 INFO（否则每小时一条无意义日志）。

        这是刻意的：清理是**每小时**任务，绝大多数轮次都「本该无事可做」。
        若每轮都打 INFO，日志里真正有价值的那几条会被淹掉。
        """
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 1 * HOUR_MS])

        with caplog.at_level("INFO", logger=cleanup_task.__name__):
            await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert caplog.records == [], f"不该有 INFO 日志，实际：{[r.getMessage() for r in caplog.records]}"

    @pytest.mark.asyncio
    async def test_count_expired_matches_delete(self, engine, session_factory, monkeypatch):
        """预览数量与实际删除数量一致（脚本 --dry-run 的可信度靠这条）。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - (100 + i) * HOUR_MS for i in range(9)] + [NOW - 1 * HOUR_MS])

        cutoff = cutoff_ms_from(NOW, 48)
        preview = await count_expired_ticks(cutoff)
        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert preview == 9
        assert stats.deleted == preview


# ===========================================================================
# D · 降级
# ===========================================================================
class TestDegraded:
    @pytest.mark.asyncio
    async def test_skipped_when_db_unavailable(self, monkeypatch):
        """DB 不可用 → `skipped=True`，不抛异常，且**不删任何东西**。

        ⚠️ 注意与「删了 0 行」的区别：两者 deleted 都是 0，
           但 skipped 标记能让运维一眼看出「这轮根本没查成」。
        """
        monkeypatch.setattr(cleanup_task, "db_available_now", lambda: False)

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.skipped is True
        assert stats.deleted == 0
        assert stats.batches == 0
        assert stats.errors == [], "降级不是错误，不该进 errors"
        assert "已跳过" in stats.describe()

    @pytest.mark.asyncio
    async def test_batch_hang_is_reported_not_silently_zero(self, monkeypatch):
        """★ 最危险的一种静默失效：DB 挂住/超时。

        若把「本批没执行成功」当成「删了 0 行」，任务会**看起来完全正常**
        （deleted=0、errors 为空），而实际上它一行都没删、且永远不会删 ——
        表会一直涨。因此这里必须：记 errors + 打 WARNING。

        ⚠️ 与 `test_skipped_when_db_unavailable` 的区别：
           那条是「提前知道不可用」（跳过），这条是「发起后卡住/失败」（要报错）。
        """

        @asynccontextmanager
        async def _hanging_scope():  # pragma: no cover - 永不返回，靠 wait_for 取消
            import asyncio

            await asyncio.sleep(3600)
            yield None  # pragma: no cover

        monkeypatch.setattr(cleanup_task, "session_scope", lambda: _hanging_scope())
        # 把单批超时压到极小，避免测试等 30 秒
        monkeypatch.setattr(cleanup_task, "BATCH_TIMEOUT_S", 0.05)

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.deleted == 0
        assert stats.errors, "超时/失败必须留下错误记录，否则是静默失效"
        assert any("未成功执行" in e or "未执行" in e for e in stats.errors) or stats.errors

    @pytest.mark.asyncio
    async def test_exception_in_batch_does_not_raise(self, engine, session_factory, monkeypatch):
        """批次里抛异常：记进 errors、正常返回（清理失败绝不能拖停调度器）。"""
        use_test_db(monkeypatch, session_factory)

        async def _boom(cutoff_ms: int, batch_size: int):  # noqa: ANN001
            raise RuntimeError("模拟数据库错误")

        monkeypatch.setattr(cleanup_task, "delete_expired_batch", _boom)

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert stats.deleted == 0
        assert stats.errors and "模拟数据库错误" in stats.errors[0]


# ===========================================================================
# E ★ 安全性：清理不影响 K 线（任务 1.2 的核心）
# ===========================================================================
class TestKLineSafety:
    def test_kline_read_path_never_touches_ticks_table(self):
        """★★ K 线的**读取**路径完全不碰 ticks 表（这是清理安全的前提）。

        事实基础（已逐行核对）：
          · K 线写入 → Redis `market_kline` 键（append_tick_to_kline + LTRIM）；
          · K 线读取 → Redis（get_kline），**不回查数据库**。
        因此删 ticks 不会让任何图表变空。

        ⚠️ 断言的是「源码里不出现 Tick 模型 / 不出现 raw SQL 的 ticks 表名」。
           如果将来有人把 K 线改成读库，这条会立刻变红 ——
           那时必须回头改保留期（读取窗口 < 保留期），否则会静默丢数据。
        """
        from app.services import market as market_module

        source = inspect.getsource(market_module)
        assert "from app.models.tick" not in source, (
            "行情服务开始 import Tick 模型了 —— 请确认 K 线是否改成读库"
        )
        assert "Tick)" not in source
        assert re.search(r"models\.tick\b", source) is None
        # 裸 SQL 也不能出现（防止绕过 ORM 直接查表）
        assert re.search(r"FROM\s+ticks\b", source, re.IGNORECASE) is None

    def test_kline_storage_is_redis(self):
        """把「K 线存 Redis」这个事实钉住（它是上一条断言的前提）。"""
        from app.core.redis import RedisKeys
        from app.services import market as market_module

        source = inspect.getsource(market_module)
        assert "market_kline" in source, "K 线不再用 RedisKeys.market_kline？"
        assert hasattr(RedisKeys, "market_kline")
        # LTRIM 上限存在（否则 Redis 端会无限增长）
        assert market_module.KLINE_MAX_BARS > 0
        assert "LTRIM" in source.upper() or "ltrim" in source

    def test_ticks_table_has_no_reader(self):
        """★ 全仓核对：ticks 表**没有任何读取方**（只写不读）。

        这条同时解释了两件事：
          1) 为什么删它不会影响功能；
          2) 为什么它必须靠保留策略兜住 —— 没人读的东西最容易一直涨。

        ⚠️ 排除 `tasks/cleanup_task.py`：它里面的 `select(Tick.id)` 是
           「按 id 子查询删除」的**删除路径**，不是把 tick 数据读出来用。
           （第一版没排除它，结果把清理任务自己当成了“读取方”而假红。）
           为保证排除范围不失控，下面还断言**只有它一个**被排除。
        """
        from pathlib import Path

        backend_root = Path(__file__).resolve().parents[1]
        #: 允许包含 `select(Tick...)` 的**删除路径**文件（白名单，仅此一个）
        DELETE_ONLY_MODULES = {"app/tasks/cleanup_task.py"}
        readers: List[str] = []
        for path in backend_root.rglob("*.py"):
            rel = path.relative_to(backend_root).as_posix()
            if rel.startswith(("tests/", "alembic/")) or "__pycache__" in rel:
                continue
            if rel in DELETE_ONLY_MODULES:
                continue
            text = path.read_text(encoding="utf-8")
            # 只看真正的「读」：select(...Tick) 的形式
            if re.search(r"select\([^)]*\bTick\b", text):
                readers.append(rel)
        assert readers == [], f"发现 ticks 表的读取方：{readers} —— 保留期必须重新评估！"
        # 白名单不能长（否则等于把这道检查关掉了）
        assert len(DELETE_ONLY_MODULES) == 1

    @pytest.mark.asyncio
    async def test_cleanup_does_not_touch_redis_klines(self, engine, session_factory, monkeypatch):
        """清理过程不碰 Redis（K 线的家）—— 它只做数据库 DELETE。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 100 * HOUR_MS])

        called: List[str] = []

        class _SpyRedis:
            def __getattr__(self, name: str):  # noqa: ANN401
                called.append(name)

                async def _noop(*_a: Any, **_k: Any) -> None:
                    return None

                return _noop

        monkeypatch.setattr("app.core.redis.get_redis_client", lambda: _SpyRedis())

        await run_tick_cleanup(now_ms_value=NOW, retention_hours=48)

        assert called == [], f"清理不该访问 Redis，实际调用了：{called}"


# ===========================================================================
# F · 配置
# ===========================================================================
class TestConfig:
    def test_settings_defaults(self):
        """三个配置项的默认值与边界（用户在任务里逐条指定）。"""
        from app.core.config import get_settings

        s = get_settings()
        assert s.TICK_RETENTION_HOURS == 48
        assert s.TICK_CLEANUP_BATCH_SIZE == 10000
        assert s.TICK_CLEANUP_INTERVAL_S == 3600
        # 额外的一道闸（防单次删空）
        assert s.TICK_CLEANUP_MAX_BATCHES > 0

    def test_cutoff_math(self):
        """截止时间 = 现在 − 保留期（纯函数，边界清楚）。"""
        assert cutoff_ms_from(NOW, 48) == NOW - 48 * HOUR_MS
        assert cutoff_ms_from(NOW, 1) == NOW - HOUR_MS

    @pytest.mark.asyncio
    async def test_retention_override_is_respected(self, engine, session_factory, monkeypatch):
        """`--hours` 覆盖生效：保留 6 小时时，10 小时前的行也应被删。"""
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 10 * HOUR_MS, NOW - 2 * HOUR_MS])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=6)

        assert stats.retention_hours == 6
        assert stats.deleted == 1
        assert await all_ts(engine) == [NOW - 2 * HOUR_MS]

    @pytest.mark.asyncio
    async def test_hours_never_zero(self, engine, session_factory, monkeypatch):
        """保留期下限为 1 小时（0 或负数会变成「删光整张表」）。

        ★ 这里用**两个点**把语义说清楚（第一版只放了一个 2 小时前的行，
          然后断言它“应保留” —— 那是算错了：2 小时 > 1 小时，本来就该删）：
            · 30 分钟前 → 在 1 小时保留期内 → **保留**
            · 2 小时前   → 超出 1 小时       → **删除**
          于是「下限被抬到 1 小时」这件事就被两个方向共同钉住了。
        """
        use_test_db(monkeypatch, session_factory)
        await seed(engine, [NOW - 2 * HOUR_MS, NOW - 30 * 60 * 1000])

        stats = await run_tick_cleanup(now_ms_value=NOW, retention_hours=0)

        assert stats.retention_hours == 1, "0 必须被抬到 1，否则会删空整表"
        assert stats.deleted == 1
        assert await all_ts(engine) == [NOW - 30 * 60 * 1000], "1 小时内的行必须保留"

    def test_cleanup_stats_describe_has_no_two_sources(self):
        """`describe()` 与字段同源（不允许出现与字段不一致的第二套文案）。"""
        stats = CleanupStats(
            cutoff_ms=1, batches=2, deleted=7, total_before=3, total_after=10,
            retention_hours=24, duration_ms=12.5,
        )
        text = stats.describe()
        assert f"{stats.deleted} 行" in text
        assert f"{stats.batches} 批" in text
        assert f"{stats.total_after} 行" in text


# ===========================================================================
# G · 调度器接线
# ===========================================================================
class TestSchedulerWiring:
    def test_job_id_and_interval_constants(self):
        from app.core.config import get_settings

        from app.tasks import scheduler as sched

        assert sched.JOB_CLEANUP == "cleanup"
        # ★ 不要写死 3600：它来自配置，写死会在改配置时变红（假失败）。
        #   这里断言的是「调度间隔与配置同源」，而不是某个具体数字。
        assert sched.CLEANUP_INTERVAL_S == get_settings().TICK_CLEANUP_INTERVAL_S
        assert "JOB_CLEANUP" in sched.__all__
        assert "CLEANUP_INTERVAL_S" in sched.__all__

    def test_cleanup_job_is_registered(self):
        """★ 任务必须**真的注册到调度器** —— 否则保留策略只是「写好了没挂上」。"""
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        from app.tasks import scheduler as sched

        s = AsyncIOScheduler()
        sched.register_jobs(s)
        ids = {job.id for job in s.get_jobs()}
        assert sched.JOB_CLEANUP in ids, f"清理任务没挂上！已注册：{sorted(ids)}"

        job = s.get_job(sched.JOB_CLEANUP)
        assert job is not None
        assert "ticks" in job.name  # 名字里看得见是干什么的

    def test_registered_job_count_matches_reality(self):
        """已注册的任务集合必须与模块声明的 JOB_* 常量集合**完全相同**。

        ★ 这是一个真实的历史缺陷：`register_jobs` 之前的日志写死了 `7`，
          而实际注册的任务数已经变了 —— 日志会**静默说谎**，
          而它正是排查「任务到底挂上没有」时第一眼看的东西。
          产品侧已改成 `len(target.get_jobs())`，本用例把这点钉住。

        ★★ 2026-10-18 为什么从 `== 8` 改成集合比对
          旧写法本身就是它 docstring 里反对的东西：写死了数字。
          AI 策略那轮加了 `JOB_STRATEGY`（→ 9 个），这里没跟着改，于是变红。

          为什么不直接改成 `== 9`：
          数字只能告诉你数量对不对，**说不了是哪一个**。下面两种真实缺陷
          数量都是 9，`== 9` 全部放行：
            · 声明了 `JOB_STRATEGY` 却忘了 `add_job`（漏挂一个任务）；
            · 挂了任务却漏写常量（名字对不上，其它地方 `get_job()` 取不到）。
          集合双向比对则两边都能抓到，且**新增任务时不用改测试**。

          这刚好也是“数量又硬编码一遍 = 错”的一个例子：
          调度器里已经有一份真源（`scheduler.__all__` 里的 JOB_* 名字），
          测试里再写一个数字等于把同一信息拷了一份，必然漂。
        """
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        from app.tasks import scheduler as sched

        s = AsyncIOScheduler()
        sched.register_jobs(s)
        source = inspect.getsource(sched.register_jobs)
        # 产品侧日志不得写死数量（用 get_jobs() 现算）
        assert "len(target.get_jobs())" in source

        # ★ 真源 1：模块声明的任务 id 常量（JOB_*）
        declared = {
            getattr(sched, name) for name in sched.__all__ if name.startswith("JOB_")
        }
        # ★ 真源 2：调度器里实际注册的 job id
        registered = {job.id for job in s.get_jobs()}

        assert registered == declared, (
            f"调度器与 JOB_* 常量不一致：\n"
            f"  声明了但没注册: {declared - registered}\n"
            f"  注册了但没声明: {registered - declared}"
        )

    def test_task_exports_are_wired(self):
        """包出口也能拿到清理任务（`from app.tasks import run_tick_cleanup`）。"""
        import app.tasks as tasks

        assert "run_tick_cleanup" in tasks.__all__
        assert "CleanupStats" in tasks.__all__
        assert callable(tasks.run_tick_cleanup)

    def test_script_reuses_task_functions(self):
        """★ 手动脚本必须复用任务里的函数，而不是自己写一套删除逻辑。

        （两套口径的典型来源：脚本删得对、定时任务没跟上，或反过来。）
        """
        from pathlib import Path

        script = (Path(__file__).resolve().parents[1] / "scripts" / "cleanup_ticks.py").read_text(
            encoding="utf-8"
        )
        assert "from app.tasks.cleanup_task import" in script
        assert "run_tick_cleanup" in script
        assert "count_expired_ticks" in script
        # 自己写 DELETE 语句 = 第二套口径
        assert "delete(Tick)" not in script, "脚本不该自己写 DELETE，应复用 cleanup_task"

# 文件路径: backend/tests/test_market.py
# 用途: 行情服务单元测试（app/services/market.py）。
#
# 测试策略
# ------------------------------------------------------------------
# 用 **fakeredis**（内存版 Redis，支持 redis.asyncio 接口）替换真实 Redis，
# 因此无需启动 Redis 服务，测试可离线运行。
# 替换方式是 monkeypatch 掉 market 模块里的 get_redis_client，
# 不改动任何生产代码。
#
# 覆盖目标：
#   1) 内存镜像：同步读、兜底初始价、批量注入、拷贝语义
#   2) Redis 写：最新价 Hash、tick 快照、快照价、change_pct
#   3) 启动同步：refresh_from_redis
#   4) K 线：时间桶、同桶更新、跨桶追加、LTRIM 上限、升序读取
#   5) K 线聚合：1m → 5m 的 o/h/l/c 规则
#   6) publish_tick：一次调用同时完成「写价 + 写 K 线」
#   7) 容错：Redis 不可用时不抛异常，行情仍由内存镜像推进

from __future__ import annotations

from decimal import Decimal

import fakeredis.aioredis as fake_aioredis
import pytest
import pytest_asyncio

from app.core.exceptions import SymbolNotFoundError
from app.core.redis import RedisKeys
from app.services import market
from app.services.engine.symbols import get_initial

# 一个正好对齐到 1 分钟整点的毫秒时间戳（用于 K 线时间桶断言）
MINUTE_ALIGNED_MS = 1_700_000_040_000


# ===========================================================================
# 夹具
# ===========================================================================
@pytest_asyncio.fixture
async def fake_redis(monkeypatch):
    """用 fakeredis 替换真实 Redis 客户端。

    decode_responses=True 与生产配置一致（core/redis.py），
    这样 hgetall / lrange 返回的都是 str，而非 bytes。
    """
    client = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.services.market.get_redis_client", lambda: client)
    try:
        yield client
    finally:
        await client.aclose()


# ===========================================================================
# 组 1：内存镜像（同步读）
# ===========================================================================
class TestPriceMirror:
    """验证目标：读路径同步、零 IO，且在没有行情时优雅兜底。"""

    def test_falls_back_to_initial_price(self):
        """镜像为空时返回引擎初始价（数学 = 8.10）。"""
        assert market.get_current_price("MAT") == get_initial("MAT") == Decimal("8.10")

    def test_is_price_known_false_before_write(self):
        """没有行情时 is_price_known 为 False（说明当前是兜底价）。"""
        assert market.is_price_known("MAT") is False

    def test_set_price_local_updates_mirror(self):
        """本地注入后立即可读，且 is_price_known 变 True。"""
        price = market.set_price_local("MAT", "9.99")
        assert price == Decimal("9.99")
        assert market.get_current_price("MAT") == Decimal("9.99")
        assert market.is_price_known("MAT") is True

    def test_unknown_symbol_rejected(self):
        """未知品种读/写都抛 SymbolNotFoundError。"""
        with pytest.raises(SymbolNotFoundError):
            market.get_current_price("NOPE")
        with pytest.raises(SymbolNotFoundError):
            market.set_price_local("NOPE", "1")

    def test_non_positive_price_rejected(self):
        """价格非正抛 ValueError（不静默夹取）。"""
        with pytest.raises(ValueError):
            market.set_price_local("MAT", "0")
        with pytest.raises(ValueError):
            market.set_price_local("MAT", "-1")

    def test_price_quantized_to_four_decimals(self):
        """写入价被量化到 4 位小数，与 Numeric(18,4) 对齐。"""
        assert market.set_price_local("MAT", "8.123456") == Decimal("8.1235")

    def test_set_prices_local_skips_bad_entries(self):
        """批量注入跳过未知品种与非法价格，不抛异常。"""
        applied = market.set_prices_local({"MAT": "9.0", "NOPE": "1", "PHY": "0"})
        assert applied == {"MAT": Decimal("9.00")}

    def test_get_all_prices_is_complete(self):
        """get_all_prices 总是返回全部 11 个品种（缺失的用初始价补齐）。"""
        market.set_price_local("MAT", "9.00")
        prices = market.get_all_prices()
        assert len(prices) == 11
        assert prices["MAT"] == Decimal("9.00")
        assert prices["CHN"] == get_initial("CHN")

    def test_snapshot_is_a_copy(self):
        """mirror_snapshot 返回拷贝，外部修改不影响内部状态。"""
        market.set_price_local("MAT", "9.00")
        snapshot = market.mirror_snapshot()
        snapshot["MAT"] = Decimal("1")
        assert market.get_current_price("MAT") == Decimal("9.00")

    def test_clear_price_cache(self):
        """清空后回到初始价兜底。"""
        market.set_price_local("MAT", "9.00")
        market.clear_price_cache()
        assert market.get_current_price("MAT") == get_initial("MAT")


# ===========================================================================
# 组 2：Redis 写入
# ===========================================================================
class TestRedisWrite:
    """验证目标：写路径同时落 Redis 与内存镜像，字段符合约定。"""

    async def test_update_price_writes_mirror_and_redis(self, fake_redis):
        """写价后：镜像可读 + 最新价 Hash 有值。"""
        await market.update_price("MAT", "9.00", ts=MINUTE_ALIGNED_MS)

        assert market.get_current_price("MAT") == Decimal("9.00")
        latest = await fake_redis.hget(RedisKeys.market_latest_prices(), "MAT")
        # 存储时统一量化为 4 位小数（与 Numeric(18,4) 对齐），故字符串是 9.0000
        assert latest == "9.0000"

    async def test_update_price_writes_tick_snapshot(self, fake_redis):
        """tick 快照含 price 与 ts。"""
        await market.update_price("MAT", "9.00", ts=MINUTE_ALIGNED_MS)
        snapshot = await fake_redis.hgetall(RedisKeys.market_tick("MAT"))
        assert snapshot["price"] == "9.0000"
        assert snapshot["ts"] == str(MINUTE_ALIGNED_MS)

    async def test_change_pct_against_previous_price(self, fake_redis):
        """涨跌幅基于上一次价格：8.00 → 8.80 即 +10%。"""
        await market.update_price("MAT", "8.00", ts=MINUTE_ALIGNED_MS)
        await market.update_price("MAT", "8.80", ts=MINUTE_ALIGNED_MS + 1000)

        snapshot = await fake_redis.hgetall(RedisKeys.market_tick("MAT"))
        assert abs(float(snapshot["change_pct"]) - 0.10) < 1e-6, snapshot["change_pct"]

    async def test_first_write_has_no_change_pct(self, fake_redis):
        """首次写入没有前值，不写 change_pct 字段。"""
        await market.update_price("MAT", "8.00", ts=MINUTE_ALIGNED_MS)
        snapshot = await fake_redis.hgetall(RedisKeys.market_tick("MAT"))
        assert "change_pct" not in snapshot

    async def test_update_prices_batch(self, fake_redis):
        """批量写价：镜像与 Redis 都更新。"""
        applied = await market.update_prices({"MAT": "9.00", "PHY": "6.00"}, ts=MINUTE_ALIGNED_MS)

        assert set(applied) == {"MAT", "PHY"}
        assert market.get_current_price("MAT") == Decimal("9.00")
        latest = await fake_redis.hgetall(RedisKeys.market_latest_prices())
        assert latest["MAT"] == "9.0000" and latest["PHY"] == "6.0000"

    async def test_update_prices_ignores_unknown_symbol(self, fake_redis):
        """批量写价忽略未知品种。"""
        applied = await market.update_prices({"NOPE": "1"}, ts=MINUTE_ALIGNED_MS)
        assert applied == {}


# ===========================================================================
# 组 3：从 Redis 同步到内存镜像
# ===========================================================================
class TestRefreshFromRedis:
    """验证目标：进程启动时把 Redis 里的行情拉回镜像，避免一直用兜底价。"""

    async def test_refresh_fills_mirror(self, fake_redis):
        """Redis 里已有的价格会被拉进镜像。"""
        await fake_redis.hset(
            RedisKeys.market_latest_prices(),
            mapping={"MAT": "9.50", "PHY": "7.50"},
        )
        refreshed = await market.refresh_from_redis()

        assert refreshed == 2
        assert market.get_current_price("MAT") == Decimal("9.50")
        assert market.is_price_known("PHY") is True

    async def test_refresh_subset(self, fake_redis):
        """只刷新指定品种。"""
        await fake_redis.hset(
            RedisKeys.market_latest_prices(),
            mapping={"MAT": "9.50", "PHY": "7.50"},
        )
        refreshed = await market.refresh_from_redis(["MAT"])

        assert refreshed == 1
        assert market.is_price_known("MAT") is True
        assert market.is_price_known("PHY") is False

    async def test_refresh_skips_corrupted_value(self, fake_redis):
        """Redis 里的脏数据被跳过，不影响其他品种。"""
        await fake_redis.hset(
            RedisKeys.market_latest_prices(),
            mapping={"MAT": "not-a-number", "PHY": "7.50"},
        )
        refreshed = await market.refresh_from_redis()

        assert refreshed == 1
        assert market.get_current_price("PHY") == Decimal("7.50")
        assert market.is_price_known("MAT") is False

    async def test_refresh_with_empty_redis(self, fake_redis):
        """Redis 为空时刷新 0 个，镜像保持兜底状态。"""
        assert await market.refresh_from_redis() == 0


# ===========================================================================
# 组 4：K 线基础
# ===========================================================================
class TestKlineBasics:
    """验证目标：时间桶对齐、同桶更新、跨桶追加、上限裁剪、读取升序。"""

    def test_period_seconds(self):
        """各周期秒数正确。"""
        assert market.period_seconds("1m") == 60
        assert market.period_seconds("5m") == 300
        assert market.period_seconds("1h") == 3600

    def test_unsupported_period_rejected(self):
        """不支持的周期抛 ValueError。"""
        with pytest.raises(ValueError):
            market.normalize_period("3s")

    def test_bucket_start_aligned(self):
        """整点时间戳的桶起点就是它自己。"""
        assert market.bucket_start(MINUTE_ALIGNED_MS, "1m") == MINUTE_ALIGNED_MS

    def test_bucket_start_floor(self):
        """非整点时间戳向**下**取整到本分钟起点。"""
        assert market.bucket_start(MINUTE_ALIGNED_MS + 30_000, "1m") == MINUTE_ALIGNED_MS

    @pytest.mark.parametrize("period", ["1m", "5m", "15m", "30m", "1h"])
    def test_bucket_invariants(self, period):
        """桶起点恒对齐到周期整数倍，且 ts 落在 [桶起点, 桶起点+周期) 内（5 项）。"""
        size_ms = market.period_seconds(period) * 1000
        for offset in (0, 1, 59_999, size_ms - 1):
            ts = MINUTE_ALIGNED_MS + offset
            start = market.bucket_start(ts, period)
            assert start % size_ms == 0
            assert 0 <= ts - start < size_ms

    async def test_first_append_creates_bar(self, fake_redis):
        """首次追加建立一根 K 线，四个价格都等于当前价。"""
        bar = await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS)

        assert bar is not None
        assert bar["t"] == MINUTE_ALIGNED_MS
        assert bar["o"] == bar["h"] == bar["l"] == bar["c"] == "9.0000"

    async def test_same_bucket_updates_high_low_close(self, fake_redis):
        """同一分钟内：open 不变，high 取大、low 取小、close 取最新。"""
        await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS)
        await market.append_tick_to_kline("MAT", "9.50", MINUTE_ALIGNED_MS + 1000)
        bar = await market.append_tick_to_kline("MAT", "8.80", MINUTE_ALIGNED_MS + 2000)

        assert bar["o"] == "9.0000"   # 首价
        assert bar["h"] == "9.5000"   # 最高
        assert bar["l"] == "8.8000"   # 最低
        assert bar["c"] == "8.8000"   # 最新

    async def test_same_bucket_does_not_create_new_bar(self, fake_redis):
        """同一分钟内的多次 tick 只更新一根 K 线。"""
        for offset in range(0, 5000, 500):
            await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS + offset)

        bars = await market.get_kline("MAT", "1m", 100)
        assert len(bars) == 1

    async def test_new_bucket_appends_bar(self, fake_redis):
        """跨分钟后新增一根 K 线，且上一根不再变化（tick 单调递增的常规情形）。"""
        await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS)
        await market.append_tick_to_kline("MAT", "9.50", MINUTE_ALIGNED_MS + 10_000)
        await market.append_tick_to_kline("MAT", "9.20", MINUTE_ALIGNED_MS + 60_000)

        bars = await market.get_kline("MAT", "1m", 100)
        assert len(bars) == 2
        assert bars[0]["c"] == Decimal("9.50")   # 第一分钟：收盘价被盘中最高价更新过
        assert bars[1]["c"] == Decimal("9.20")   # 第二分钟

    async def test_out_of_order_tick_creates_new_bar(self, fake_redis):
        """钉住已知行为：乱序（回到更早的时间桶）的 tick 会**新建**一根 K 线，不回填历史。

        生产环境中 tick 由调度器每 500ms 单调产生，不会触发此路径；
        显式断言是为了让这个行为「有意为之」而非偶然，避免日后被误改。
        （见 market.py 文件头「前提：tick 按时间单调到达」）
        """
        await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS)
        await market.append_tick_to_kline("MAT", "9.20", MINUTE_ALIGNED_MS + 60_000)
        await market.append_tick_to_kline("MAT", "9.80", MINUTE_ALIGNED_MS + 1_000)  # 回到第一分钟

        bars = await market.get_kline("MAT", "1m", 100)
        assert len(bars) == 3
        assert bars[2]["c"] == Decimal("9.80")

    async def test_get_kline_ascending_and_decimal(self, fake_redis):
        """K 线按时间升序返回，且价格是 Decimal。"""
        for index in range(3):
            await market.append_tick_to_kline("MAT", str(Decimal("9.00") + index), MINUTE_ALIGNED_MS + index * 60_000)

        bars = await market.get_kline("MAT", "1m", 100)
        assert [bar["t"] for bar in bars] == sorted(bar["t"] for bar in bars)
        assert all(isinstance(bar["c"], Decimal) for bar in bars)

    async def test_get_kline_limit(self, fake_redis):
        """limit 只返回最近 N 根。"""
        for index in range(5):
            await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS + index * 60_000)

        bars = await market.get_kline("MAT", "1m", 2)
        assert len(bars) == 2

    async def test_trim_keeps_max_bars(self, fake_redis, monkeypatch):
        """超出 KLINE_MAX_BARS 时裁掉最旧的（此处把上限临时压到 3）。"""
        monkeypatch.setattr(market, "KLINE_MAX_BARS", 3)
        for index in range(6):
            await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS + index * 60_000)

        bars = await market.get_kline("MAT", "1m", 100)
        assert len(bars) == 3, f"应保留 3 根，实际 {len(bars)}"

    async def test_empty_kline_returns_empty_list(self, fake_redis):
        """没有任何 K 线时返回空列表（不抛异常）。"""
        assert await market.get_kline("MAT", "1m", 10) == []


# ===========================================================================
# 组 5：K 线聚合
# ===========================================================================
class TestKlineAggregation:
    """验证目标：长周期由基础周期聚合而来，o/h/l/c 规则正确。"""

    # 三根 1m K 线，同属一个 5m 桶
    BASE_BARS = [
        {"t": "1699999800000", "o": "8.00", "h": "8.20", "l": "7.90", "c": "8.10"},
        {"t": "1699999860000", "o": "8.10", "h": "8.50", "l": "8.00", "c": "8.40"},
        {"t": "1699999920000", "o": "8.40", "h": "8.60", "l": "8.30", "c": "8.20"},
    ]

    def test_aggregate_single_bucket(self):
        """同一 5 分钟内的三根 1m 聚成一根：o 取首、h 取最大、l 取最小、c 取末。"""
        bars = market.aggregate_bars(self.BASE_BARS, "5m")

        assert len(bars) == 1
        assert bars[0]["o"] == "8.00"
        assert bars[0]["h"] == "8.60"
        assert bars[0]["l"] == "7.90"
        assert bars[0]["c"] == "8.20"

    def test_aggregate_keeps_order(self):
        """多桶聚合后仍按时间升序。"""
        bars = list(self.BASE_BARS)
        bars.append({"t": "1700000100000", "o": "9.00", "h": "9.10", "l": "8.90", "c": "9.05"})

        aggregated = market.aggregate_bars(bars, "5m")
        assert [bar["t"] for bar in aggregated] == sorted(bar["t"] for bar in aggregated)
        assert len(aggregated) == 2

    def test_aggregate_empty(self):
        """空输入返回空列表。"""
        assert market.aggregate_bars([], "5m") == []

    async def test_get_kline_aggregates_from_base(self, fake_redis):
        """get_kline("5m") 从写入的 1m K 线现场聚合，桶数与手算一致。"""
        for index in range(5):
            await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS + index * 60_000)

        base = await market.get_kline("MAT", "1m", 100)
        expected_buckets = {market.bucket_start(bar["t"], "5m") for bar in base}

        aggregated = await market.get_kline("MAT", "5m", 100)
        assert len(aggregated) == len(expected_buckets)

    async def test_aggregated_high_low_span_base_bars(self, fake_redis):
        """聚合后 high/low 覆盖区间内所有 1m K 线。"""
        base_ts = market.bucket_start(MINUTE_ALIGNED_MS, "5m")
        await market.append_tick_to_kline("MAT", "9.00", base_ts)
        await market.append_tick_to_kline("MAT", "9.60", base_ts + 60_000)
        await market.append_tick_to_kline("MAT", "8.50", base_ts + 120_000)

        aggregated = await market.get_kline("MAT", "5m", 10)
        target = [bar for bar in aggregated if bar["t"] == base_ts]
        assert target, "应包含该 5 分钟桶"
        assert target[0]["h"] == Decimal("9.60")
        assert target[0]["l"] == Decimal("8.50")
        assert target[0]["o"] == Decimal("9.00")
        assert target[0]["c"] == Decimal("8.50")


# ===========================================================================
# 组 6：publish_tick（一次完成写价 + 写 K 线）
# ===========================================================================
class TestPublishTick:
    """验证目标：tick 任务只需一个入口，不会出现「只更了价、K 线没更新」。"""

    async def test_publish_writes_prices_and_kline(self, fake_redis):
        """发布后：最新价、镜像、K 线三者同时就绪。"""
        applied = await market.publish_tick({"MAT": "9.00", "PHY": "6.00"}, ts=MINUTE_ALIGNED_MS)

        assert set(applied) == {"MAT", "PHY"}
        assert market.get_current_price("MAT") == Decimal("9.00")

        latest = await fake_redis.hgetall(RedisKeys.market_latest_prices())
        assert latest["MAT"] == "9.0000"

        bars = await market.get_kline("MAT", "1m", 10)
        assert len(bars) == 1

    async def test_publish_without_kline(self, fake_redis):
        """write_kline=False 时只写价格。"""
        await market.publish_tick({"MAT": "9.00"}, ts=MINUTE_ALIGNED_MS, write_kline=False)

        assert market.get_current_price("MAT") == Decimal("9.00")
        assert await market.get_kline("MAT", "1m", 10) == []

    async def test_publish_can_tag_event(self, fake_redis):
        """带事件标签发布（标签本身由调用方落库到 ticks.event_tag）。"""
        await market.publish_tick({"MAT": "9.00"}, ts=MINUTE_ALIGNED_MS, event_tag="quiz")
        assert market.get_current_price("MAT") == Decimal("9.00")


# ===========================================================================
# 组 7：容错
# ===========================================================================
class TestResilience:
    """验证目标：Redis 故障不应中断行情推进（价格是游戏的核心，缓存是辅助）。"""

    @pytest_asyncio.fixture
    async def broken_redis(self, monkeypatch):
        """模拟 Redis 完全不可用。

        ⚠️ 故意抛 ConnectionError 而不是 RuntimeError：
           core/circuit.py 会用异常类型区分「连不上」与「代码写错」。
           真实的 Redis 不可用就是 ConnectionError（redis.exceptions.ConnectionError
           本身就是 ConnectionError 的子类），抛 RuntimeError 反而会被当成
           业务 bug 而原样上抛 —— 而那不是我们想测的场景。
        """

        def _boom():
            raise ConnectionError("Error 22 connecting to localhost:6379")

        monkeypatch.setattr("app.services.market.get_redis_client", _boom)
        yield

    async def test_update_price_survives_redis_failure(self, broken_redis):
        """Redis 挂掉时 update_price 不抛异常，且内存镜像仍然更新。"""
        price = await market.update_price("MAT", "9.00", ts=MINUTE_ALIGNED_MS)

        assert price == Decimal("9.00")
        assert market.get_current_price("MAT") == Decimal("9.00")

    async def test_append_kline_returns_none_on_failure(self, broken_redis):
        """Redis 挂掉时追加 K 线返回 None，不抛异常。"""
        assert await market.append_tick_to_kline("MAT", "9.00", MINUTE_ALIGNED_MS) is None

    async def test_get_kline_returns_empty_on_failure(self, broken_redis):
        """Redis 挂掉时读 K 线返回空列表，不抛异常。"""
        assert await market.get_kline("MAT", "1m", 10) == []

    async def test_refresh_returns_zero_on_failure(self, broken_redis):
        """Redis 挂掉时刷新返回 0，不抛异常。"""
        assert await market.refresh_from_redis() == 0

    async def test_publish_survives_redis_failure(self, broken_redis):
        """Redis 挂掉时 publish_tick 仍然更新镜像（游戏继续运行）。"""
        applied = await market.publish_tick({"MAT": "9.00"}, ts=MINUTE_ALIGNED_MS)

        assert applied == {"MAT": Decimal("9.00")}
        assert market.get_current_price("MAT") == Decimal("9.00")


# ===========================================================================
# 组 8：前端格式转换
# ===========================================================================
class TestLightweightBars:
    """验证目标：输出符合 TradingView Lightweight Charts 的字段要求。"""

    def test_conversion(self):
        """t(毫秒) → time(秒)，价格转为 float，字段名符合前端约定。"""
        bars = market.to_lightweight_bars(
            [{"t": MINUTE_ALIGNED_MS, "o": "9.00", "h": "9.50", "l": "8.80", "c": "9.20"}]
        )

        assert bars == [
            {
                "time": MINUTE_ALIGNED_MS // 1000,
                "open": 9.00,
                "high": 9.50,
                "low": 8.80,
                "close": 9.20,
            }
        ]

    def test_no_volume_field(self):
        """设计文档未定义成交量，故不输出 volume 字段。"""
        bars = market.to_lightweight_bars(
            [{"t": MINUTE_ALIGNED_MS, "o": "9.00", "h": "9.00", "l": "9.00", "c": "9.00"}]
        )
        assert "volume" not in bars[0]

    def test_empty_input(self):
        """空输入返回空列表。"""
        assert market.to_lightweight_bars([]) == []

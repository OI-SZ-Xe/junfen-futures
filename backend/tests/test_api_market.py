# 文件路径: backend/tests/test_api_market.py
# 用途: 行情（K 线）接口的接口级测试 —— GET /api/market/klines。
#
# 为什么这个文件值得单独存在
# ------------------------------------------------------------------
#   services/market.py 的 K 线逻辑早已被 tests/test_market.py 覆盖得很完整
#   （含聚合与 Lightweight 转换的单测）。但**接口层**此前完全不存在，
#   于是有一整类问题无人看守 —— 它们只在「把服务层结果真的发出去」时才暴露：
#     · time 到底是秒还是毫秒（服务层用毫秒，Lightweight Charts 要秒）
#     · 价格是数字还是字符串（Lightweight Charts 只吃 number）
#     · 升序保证（图表对乱序数据会画错且**不报错**，是典型的静默错误）
#     · 非法周期返回 422 还是 500
#     · 未知品种返回 404 而不是空数组
#   本文件专门测这些「出口契约」。
#
# ⚠️ 一条最容易漏的断言：time 必须是**秒**。
#    毫秒值（如 1_700_000_000_000）也能通过 int 校验，图表会把它画到公元 5 万年，
#    而接口测试如果只断言「是正整数」就完全看不出来。因此这里断言
#    time == ts_ms // 1000，并与一个「合理的时间范围」做区间校验。

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List

import pytest

from app.services import market
from app.services.market import KLINE_BASE_PERIOD, KLINE_PERIODS, MAX_KLINE_LIMIT

ENDPOINT = "/api/market/klines"

#: 一个对齐到整分钟的时间戳（毫秒），避免测试跨桶导致偶发失败。
#: 取 2026-01-01 00:00:00 UTC —— 对齐、够大、且远离现在（不会与真实数据混）。
BASE_TS_MS = 1_767_225_600_000

#: 合法品种（数学）
SYMBOL = "MAT"


# ===========================================================================
# 工具
# ===========================================================================
async def seed_klines(count: int, *, symbol: str = SYMBOL, start_ms: int = BASE_TS_MS) -> None:
    """通过服务层写入 count 根 1m K 线（每根的价格依次递增 0.01）。"""
    for index in range(count):
        # 每次价格略有不同，便于校验 open/close 的顺序关系
        price = Decimal("9.00") + Decimal(index) * Decimal("0.01")
        await market.append_tick_to_kline(symbol, str(price), start_ms + index * 60_000)


def bar_shape_ok(bar: Dict[str, Any]) -> bool:
    """单根 K 线是否满足「字段齐全 + 全为数字 + high/low 包住 open/close」。"""
    if set(bar.keys()) != {"time", "open", "high", "low", "close"}:
        return False
    if not all(isinstance(bar[key], (int, float)) for key in bar):
        return False
    return (
        bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]
    )


# ===========================================================================
# 组 1：基本返回与形状
# ===========================================================================
class TestBasicShape:
    """验证目标：能取到数据，且形状正是 Lightweight Charts 需要的。"""

    async def test_returns_bars(self, client, fake_redis):
        """写入 5 根 → 取回 5 根。"""
        await seed_klines(5)

        resp = await client.get(ENDPOINT, params={"symbol": SYMBOL})
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["symbol"] == SYMBOL
        assert body["period"] == "1m"
        assert body["total"] == 5
        assert len(body["bars"]) == 5

    async def test_bar_fields_exact(self, client, fake_redis):
        """每根 K 线恰好 5 个字段，**没有 volume**（设计文档未定义成交量）。"""
        await seed_klines(3)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]

        for bar in bars:
            assert set(bar.keys()) == {"time", "open", "high", "low", "close"}, bar
            assert "volume" not in bar

    async def test_all_values_are_json_numbers(self, client, fake_redis):
        """**价格必须是数字，不能是字符串**。

        服务层的价格是 Decimal，而 schemas/common 的 Money 会把 Decimal 序列化成
        float。若这里误用 str 或忘了序列化器，前端图表会拿到 "9.0000" 而画不出线。
        """
        await seed_klines(2)
        resp = await client.get(ENDPOINT, params={"symbol": SYMBOL})
        bars = resp.json()["bars"]

        for bar in bars:
            for key in ("open", "high", "low", "close"):
                assert isinstance(bar[key], (int, float)), f"{key} 不是数字：{bar[key]!r}"
                assert not isinstance(bar[key], bool)

        # 再看原始文本，确认没有引号包着数字
        assert not __import__("re").search(r'"(open|high|low|close)":\s*"', resp.text)

    async def test_shape_invariants(self, client, fake_redis):
        """low ≤ min(open, close) ≤ max(open, close) ≤ high。"""
        await seed_klines(4)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]
        for bar in bars:
            assert bar_shape_ok(bar), bar

    async def test_empty_when_no_data(self, client, fake_redis):
        """没有任何 tick 时返回**空数组 + 200**，而不是 404 或 500。

        为什么要求 200：前端刚开盘（或 Redis 刚清空）时必然拿到空数据，
        这是正常状态而不是错误；返回 404 会让前端弹出「品种不存在」这种错误提示。
        """
        resp = await client.get(ENDPOINT, params={"symbol": SYMBOL})
        assert resp.status_code == 200
        body = resp.json()
        assert body["bars"] == []
        assert body["total"] == 0

    async def test_base_period_echoed(self, client, fake_redis):
        """回显基础周期，供前端说明「长周期是现场聚合的」。"""
        body = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()
        assert body["base_period"] == KLINE_BASE_PERIOD


# ===========================================================================
# 组 2：time 单位（★ 本文件最重要的断言）
# ===========================================================================
class TestTimeUnit:
    """验证目标：time 是**秒**级 UTC。

    这是全系统唯一的「秒」边界：ticks 表、WS 信封、引擎 now_ms 全是毫秒。
    单位写错不会报错，只会让图表画到 5 万年后 —— 必须测试钉住。
    """

    async def test_time_is_seconds_not_milliseconds(self, client, fake_redis):
        """第 n 根 K 线的 time == (起始毫秒 + n 分钟) // 1000。"""
        await seed_klines(3)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]

        for index, bar in enumerate(bars):
            expected_seconds = (BASE_TS_MS + index * 60_000) // 1000
            assert bar["time"] == expected_seconds, (
                f"第 {index} 根 time={bar['time']}，期望 {expected_seconds}（秒）。"
                "若这里是 13 位数，说明返回了毫秒"
            )

    async def test_time_in_sane_range(self, client, fake_redis):
        """time 落在「2020-01-01 ~ 2100-01-01」之间。

        区间校验能抓住两类错误：返回毫秒（超出上界 1000 倍）、
        或用了本地时区偏移（偏移量级远小于区间，但配合下面的一致性检查可发现）。
        """
        await seed_klines(2)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]

        lower = 1_577_836_800  # 2020-01-01 UTC（秒）
        upper = 4_102_444_800  # 2100-01-01 UTC（秒）

        for bar in bars:
            assert lower <= bar["time"] <= upper, f"time={bar['time']} 不在合理区间（很可能是毫秒）"

    async def test_time_aligned_to_minute_buckets(self, client, fake_redis):
        """1m 周期下 time 是 60 的整数倍（桶对齐）。"""
        await seed_klines(4)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]
        for bar in bars:
            assert bar["time"] % 60 == 0, bar["time"]

    async def test_time_strictly_ascending(self, client, fake_redis):
        """时间严格升序。

        ★ 图表对乱序数据**不会报错**，只会画错（可能整段消失）。
        这是最典型的静默错误，必须断言。
        """
        await seed_klines(6)
        bars = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()["bars"]

        times = [bar["time"] for bar in bars]
        assert times == sorted(times)
        assert len(times) == len(set(times)), "存在重复时间桶"


# ===========================================================================
# 组 3：limit
# ===========================================================================
class TestLimit:
    """验证目标：根数上限生效、边界正确、非法值被拒。"""

    async def test_default_limit(self, client, fake_redis):
        """不传 limit 时用默认值（200）；数据只有 3 根时返回 3 根。"""
        await seed_klines(3)
        body = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()
        assert body["total"] == 3

    async def test_limit_takes_most_recent(self, client, fake_redis):
        """limit 取**最近**的 N 根（而不是最旧的）。

        行情图的语义是「给我最近的行情」，取错了会显示历史最老的一段。
        """
        await seed_klines(10)
        bars = (
            await client.get(ENDPOINT, params={"symbol": SYMBOL, "limit": 3})
        ).json()["bars"]

        assert len(bars) == 3
        # 最后 3 根对应 index 7/8/9，价格 = 9.00 + index*0.01
        assert bars[-1]["close"] == pytest.approx(9.09)
        assert bars[0]["open"] == pytest.approx(9.07)

    @pytest.mark.parametrize("bad_limit", [0, -1, MAX_KLINE_LIMIT + 1, 99999])
    async def test_invalid_limit_rejected(self, client, fake_redis, bad_limit):
        """limit 越界返回 422（由 FastAPI 的 ge/le 拦截）。"""
        resp = await client.get(
            ENDPOINT, params={"symbol": SYMBOL, "limit": bad_limit}
        )
        assert resp.status_code == 422, f"limit={bad_limit} 应被拒绝"

    async def test_limit_max_allowed(self, client, fake_redis):
        """limit = 上限时正常（不 422）。"""
        resp = await client.get(
            ENDPOINT, params={"symbol": SYMBOL, "limit": MAX_KLINE_LIMIT}
        )
        assert resp.status_code == 200


# ===========================================================================
# 组 4：周期与聚合
# ===========================================================================
class TestPeriod:
    """验证目标：周期合法值可用、聚合正确、非法值 422。"""

    async def test_base_period_explicit(self, client, fake_redis):
        """显式传 1m 与不传一致。"""
        await seed_klines(3)
        explicit = (await client.get(ENDPOINT, params={"symbol": SYMBOL, "period": "1m"})).json()
        implicit = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()
        assert explicit["bars"] == implicit["bars"]

    async def test_longer_period_is_aggregated(self, client, fake_redis):
        """5m 由 1m 现场聚合：6 根 1m → 2 根 5m（桶数由桶对齐决定）。"""
        await seed_klines(6)
        bars = (
            await client.get(ENDPOINT, params={"symbol": SYMBOL, "period": "5m"})
        ).json()["bars"]

        assert len(bars) == 2
        # 5m 桶的时间戳同样是 300 秒的整数倍，且必须是**秒**（不是毫秒）
        for bar in bars:
            assert bar["time"] % 300 == 0

    async def test_aggregated_prices_span_base_bars(self, client, fake_redis):
        """聚合后的 high/low 覆盖桶内所有 1m 高低点，open/close 取首末。"""
        await market.append_tick_to_kline(SYMBOL, "9.00", BASE_TS_MS)
        await market.append_tick_to_kline(SYMBOL, "9.60", BASE_TS_MS + 60_000)
        await market.append_tick_to_kline(SYMBOL, "8.50", BASE_TS_MS + 120_000)

        bar = (
            await client.get(ENDPOINT, params={"symbol": SYMBOL, "period": "5m"})
        ).json()["bars"][0]

        assert bar["open"] == pytest.approx(9.00)   # 首根的开盘
        assert bar["high"] == pytest.approx(9.60)   # 桶内最大
        assert bar["low"] == pytest.approx(8.50)    # 桶内最小
        assert bar["close"] == pytest.approx(8.50)  # 末根的收盘

    async def test_all_documented_periods_accepted(self, client, fake_redis):
        """KLINE_PERIODS 里的每个周期都要能正常请求（防止 Literal 漏项）。"""
        await seed_klines(3)
        for period in KLINE_PERIODS:
            resp = await client.get(
                ENDPOINT, params={"symbol": SYMBOL, "period": period}
            )
            assert resp.status_code == 200, f"周期 {period} 被拒：{resp.status_code} {resp.text}"
            assert resp.json()["period"] == period

    @pytest.mark.parametrize("bad_period", ["2m", "1M", "1MIN", "60s", "", "1w", "day"])
    async def test_invalid_period_rejected(self, client, fake_redis, bad_period):
        """非法周期 422。

        ⚠️ 特意包含 "1M"（大写）与 "1MIN"：证明**大小写敏感、不做模糊匹配**。
           "2m" 则证明「合法的数值 + 不支持的周期」也会被拒，不是只看格式。
        """
        resp = await client.get(
            ENDPOINT, params={"symbol": SYMBOL, "period": bad_period}
        )
        assert resp.status_code == 422, f"period={bad_period!r} 应被拒绝"

    def test_period_literal_matches_service(self):
        """★ Literal 的取值必须与 services.market.KLINE_PERIODS 的键**完全一致**。

        这是防「两份清单漂移」的断言：如果后端给引擎新增了 2h 周期
        （KLINE_PERIODS 里加了键）却忘了改 schemas 的 Literal，
        接口就会静默拒绝一个服务层其实支持的周期。有了这条断言，CI 会先失败。
        """
        from typing import get_args

        from app.schemas.market import KlinePeriod

        assert set(get_args(KlinePeriod)) == set(KLINE_PERIODS.keys())


# ===========================================================================
# 组 5：品种校验
# ===========================================================================
class TestSymbol:
    """验证目标：未知品种 404、缺失参数 422、全部 11 个品种都可用。"""

    async def test_unknown_symbol_returns_404(self, client, fake_redis):
        """未知品种 → 404（由服务层 SymbolNotFoundError 映射）。

        为什么要求 404 而不是空数组：空数组意味着「这个品种暂时没行情」，
        而未知品种是「你问了一个不存在的品种」，两者前端处理完全不同。
        """
        resp = await client.get(ENDPOINT, params={"symbol": "NOPE"})
        assert resp.status_code == 404
        assert resp.json()["code"] == "SYMBOL_NOT_FOUND"

    async def test_missing_symbol_returns_422(self, client, fake_redis):
        """symbol 是必填参数。"""
        resp = await client.get(ENDPOINT)
        assert resp.status_code == 422

    async def test_all_symbols_accepted(self, client, fake_redis):
        """11 个品种（8 科目 + 3 班级）都应有正常响应（哪怕数据为空）。"""
        from app.services.engine.symbols import get_all_symbols

        for symbol in get_all_symbols():
            resp = await client.get(ENDPOINT, params={"symbol": symbol})
            assert resp.status_code == 200, f"{symbol} 失败：{resp.status_code}"

    async def test_per_symbol_isolation(self, client, fake_redis):
        """一个品种的 K 线不会混进另一个品种的数据。"""
        await seed_klines(3, symbol="MAT")
        await seed_klines(5, symbol="CHN")

        mat = (await client.get(ENDPOINT, params={"symbol": "MAT"})).json()
        chn = (await client.get(ENDPOINT, params={"symbol": "CHN"})).json()

        assert mat["total"] == 3
        assert chn["total"] == 5


# ===========================================================================
# 组 6：公开性
# ===========================================================================
class TestPublicAccess:
    """验证目标：无需认证，且不看令牌（含无效令牌）。"""

    async def test_no_auth_required(self, client, fake_redis):
        await seed_klines(2)
        resp = await client.get(ENDPOINT, params={"symbol": SYMBOL})
        assert resp.status_code == 200

    async def test_garbage_token_still_works(self, client, fake_redis):
        """带无效令牌也不应失败：本接口**不解析令牌**（也就不查数据库）。

        反例：若给它挂了 OptionalUser，一个过期令牌会让行情图拉不到数据 ——
        而这与登录状态毫无关系。
        """
        await seed_klines(2)
        resp = await client.get(
            ENDPOINT,
            params={"symbol": SYMBOL},
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert resp.status_code == 200, resp.text

    async def test_consistent_with_or_without_token(self, client, fake_redis):
        await seed_klines(2)
        without = (await client.get(ENDPOINT, params={"symbol": SYMBOL})).json()
        with_token = (
            await client.get(
                ENDPOINT,
                params={"symbol": SYMBOL},
                headers={"Authorization": "Bearer x.y.z"},
            )
        ).json()
        assert without == with_token


# ===========================================================================
# 组 7：降级（Redis 不可用）
# ===========================================================================
class TestResilience:
    """验证目标：Redis 挂了返回空数组 + 200，而不是 5xx。

    理由（与 services/market.get_kline 的约定一致）：K 线拿不到是**降级**不是故障。
    前端拿到空图会显示「暂无行情」并稍后重试；若返回 503，
    前端会弹「服务不可用」并可能触发熔断逻辑，把一个只影响图表的局部问题放大。
    """

    async def test_redis_failure_returns_empty(self, client, monkeypatch):
        """让 K 线读取抛错 → 仍应 200 + 空数组。"""

        async def _boom() -> List[str]:
            raise ConnectionError("redis down")

        # 让 run_redis_task 内部的读取失败：直接让 get_kline 走 fallback 路径。
        # 这里替换的是「读列表」的入口，模拟连接断开。
        import app.services.market as market_module

        def _broken_client() -> Any:
            class _Broken:
                async def lrange(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise ConnectionError("redis down")

                async def lindex(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise ConnectionError("redis down")

            return _Broken()

        monkeypatch.setattr(market_module, "get_redis_client", _broken_client)

        resp = await client.get(ENDPOINT, params={"symbol": SYMBOL})
        assert resp.status_code == 200
        assert resp.json()["bars"] == []


# ===========================================================================
# 组 8：路由装配与文档
# ===========================================================================
class TestRouteWiring:
    """验证目标：路由真的挂在 /api/market/klines 上，且已出现在 OpenAPI 里。"""

    def test_route_registered(self):
        """用 app.openapi() 取路径表（遍历 app.routes 会丢 include_router 的 prefix）。"""
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert ENDPOINT in paths, sorted(paths.keys())
        assert "get" in paths[ENDPOINT]

    def test_response_schema_exposed(self):
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "KlineListResponse" in schemas
        assert "KlineBarOut" in schemas

        props = schemas["KlineListResponse"]["properties"]
        assert set(props.keys()) >= {"symbol", "period", "bars", "total", "base_period"}

        bar_props = schemas["KlineBarOut"]["properties"]
        assert set(bar_props.keys()) == {"time", "open", "high", "low", "close"}

    def test_query_params_documented(self):
        from app.main import app

        operation = app.openapi()["paths"][ENDPOINT]["get"]
        names = {p["name"] for p in operation.get("parameters", [])}
        assert {"symbol", "period", "limit"} <= names, names

    def test_period_enum_in_openapi(self):
        """period 在 OpenAPI 里应是枚举（前端可据此生成下拉框，不必手抄清单）。"""
        from app.main import app

        operation = app.openapi()["paths"][ENDPOINT]["get"]
        period_param = next(p for p in operation["parameters"] if p["name"] == "period")
        # FastAPI 对 Literal 会生成 enum（可能在外层或用 anyOf 包装）
        text = str(period_param.get("schema", {}))
        assert "enum" in text, period_param

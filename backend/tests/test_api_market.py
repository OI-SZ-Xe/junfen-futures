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


# ===========================================================================
# 组 9：事件倒计时（GET /api/market/schedule）
# ===========================================================================
SCHEDULE_ENDPOINT = "/api/market/schedule"

#: 对外暴露倒计时的 4 种事件（**不含 black_swan**）
SCHEDULE_KEYS = {"quiz", "monthly", "final", "adaptive"}


class _NullSession:
    """只吞掉 `add()` 的假会话（用于替掉落库副作用）。"""

    def add(self, _obj: Any) -> None:  # noqa: D401 - 无返回值
        return None


class _NullScope:
    """`async with session_scope() as session` 的假上下文。"""

    async def __aenter__(self) -> _NullSession:
        return _NullSession()

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _null_session_scope() -> _NullScope:
    """替掉 `event_task.session_scope`（见 TestEventSchedule 的 docstring）。"""
    return _NullScope()


class TestEventSchedule:
    """验证目标：前端「下一次事件倒计时」的数据源。

    ★★ 本组真正守的两个契约（都不是“接口能返回 200”这种）★★

      ① **黑天鹅必须不在里面**。它一旦漏进去，玩家就能预判黑天鹅 ——
         一个本来靠“突然炸一下”产生戏剧效果的事件，会变成可计算的开奖时间。
         而这个 bug **不会报错**：多一个键而已，前端若按固定四行渲染
         甚至根本看不到它（数据在发、只是没人用，正是 S2 那一类）。

      ② **值必须是“下一次”而不是“上一次”**。若有人把 `last_fire` 直接返回，
         倒计时会变成个越来越大的负数，前端一直显示“即将触发”。
         所以这里断言 `>= now`；事件触发后还会断言**计时基准真的被重新写入**。
         ⚠️ 但不能断言“时间戳严格变大”：那测的是墙上时钟有没有走满 1ms，
            与业务无关（详见用例内的长注释）。

    ★ 为什么要替掉 `session_scope`（只在“真的触发事件”那条用例里）：
      `_run_event_check` 的第 7 步会落库，而 `session_scope` 用的是**全局**会话工厂
      （conftest 只用 dependency_overrides 替换了 `get_db`，改不到它）——
      不去替就会去连一个不存在的数据库，白白等几百毫秒甚至超时。
      本组断言的是**时刻表**，不关心落库（落库已有它自己的用例）。
      ⚠️ 刻意**不**用 monkeypatch 把 assert 掉的那部分“假装成功” ——
         替掉的只是**持久化这个副作用**，事件本身（引擎施加 + 时刻表推进）是真的跑了。
    """

    @pytest.fixture(autouse=True)
    def _isolate_event_state(self):
        """每个用例前后重置事件调度状态（进程级单例）。

        ★ 为什么放在本文件（消费方自保），而不是去改别的文件：
          测试隔离的原则是「不依赖别人是否干净」。本组用例会主动把
          `_state.last_fire["quiz"]` 往前拨 200s，跑完不复原的话，
          它会把自己的时间基准留给后面的用例（`test_runtime_config` /
          `test_tasks_degraded` 也读这张表）。

        ★ 顺带补一个真实缺口：conftest.py 已经为四个**进程级单例**
          （价格缓存 / 熔断器 / 成就告警 / 频道引擎）加了 autouse 隔离，
          但漏了 `tasks/event_task._state` —— 它是同一种东西。
          本夹具先补在本文件（目前只有本文件弄脏它）；
          若以后有别的文件也开始动它，应上移到 conftest。
        """
        from app.tasks import event_task

        event_task.reset_event_state()
        yield
        event_task.reset_event_state()

    async def test_schedule_endpoint_returns_all_4_events(self, client):
        """返回恰好 4 个键，全是正整数毫秒时间戳，且都在未来。"""
        from app.tasks import event_task

        event_task.reset_event_state()

        before = int(__import__("time").time() * 1000)
        resp = await client.get(SCHEDULE_ENDPOINT)

        assert resp.status_code == 200, resp.text
        body = resp.json()

        # ① 键集精确相等（多一个或少一个都不行）
        assert set(body.keys()) == SCHEDULE_KEYS, f"键集不对：{sorted(body.keys())}"
        assert "black_swan" not in body, "黑天鹅绝不能被预判（倒计时不能包含它）"

        # ② 类型与范围：毫秒级整数，且在**未来**
        for key, value in body.items():
            assert isinstance(value, int) and not isinstance(value, bool), f"{key} 不是整数：{value!r}"
            # 毫秒级：一个真实的毫秒时间戳在 1e12 量级（秒级只有 1e9）
            assert value > 10**12, f"{key}={value} 不像毫秒时间戳（是不是当成秒了？）"
            assert value >= before, f"{key}={value} 早于现在 —— 返回的很可能是 last_fire"

        # ③ 四个值不应该全等（那是“同一个间隔”的露馅）
        assert len(set(body.values())) >= 2, f"四个时刻完全一样，像是没按各自间隔算：{body}"

        # ④ 与引擎声明的间隔键集一致（防止以后新增事件类型却漏加）
        from app.services.engine import EVENT_INTERVALS_S

        assert SCHEDULE_KEYS <= set(EVENT_INTERVALS_S)

    async def test_schedule_updates_after_event_fires(self, client, monkeypatch):
        """事件真的触发后，计时基准必须被**重新写成本轮时刻**，时刻表随之前移。

        ⚠️ 不写成“时间戳必须变大”：那测的是墙上时钟有没有走满 1ms。
           详见本次改动里的长注释（2026-10-18 的时序竞争修复）。
        """
        from app.tasks import event_task

        # 替掉落库副作用（见类 docstring 的说明），其余全部真实执行
        monkeypatch.setattr(event_task, "session_scope", _null_session_scope)

        event_task.reset_event_state()
        # 首次调用只做初始化（把 last_fire 对齐到现在），不触发事件
        await event_task.run_event_check()

        first = (await client.get(SCHEDULE_ENDPOINT)).json()
        quiz_before = first["quiz"]

        # 把小测的计时基准往前拨 200s（间隔 150s → 立刻到点），再检查一轮
        event_task._state.last_fire["quiz"] -= 200_000  # noqa: SLF001 - 测试直接摆弄调度状态
        armed_base = event_task._state.last_fire["quiz"]

        outcome = await event_task.run_event_check()
        assert outcome is not None and outcome.event_type == "quiz", (
            f"本应触发小测，实际：{outcome and outcome.event_type}"
        )
        fired_base = event_task._state.last_fire["quiz"]

        # ================================================================
        # ★★ 为什么这里**不能**断言 `second["quiz"] > quiz_before`（2026-10-18）
        #
        #   旧写法就是这么写的，而它实际测的不是「有没有重新计时」，
        #   而是「墙上时钟有没有走满 1 毫秒」—— 后者与业务无关。
        #
        #   失效链条（已用算术复刻验证，输出与线上报错逐位一致：
        #   1792311605375 → 1792311605375）：
        #     · next_fire_at(base) = base + 180000（150s 向上对齐到 60s 节拍）
        #     · before = next_fire_at(初始化时刻 T_init)
        #     · 触发后 last_fire["quiz"] = 触发时刻 T_fire
        #     · second = next_fire_at(T_fire)
        #     ⇒ 两次**完全相同** ⟺ T_init == T_fire
        #
        #   而 T_init 与 T_fire 之间只隔了“一次初始化 + 一次 HTTP 请求”。
        #   本机实测 int(time.time()*1000) 分辨率就是 1ms：跨约 0.3ms 的工作
        #   有约 48% 概率不跳变，跨 3ms 才稳定跳变。于是：
        #     · 单跑本文件（冷启动、慢）→ 两次不同 → 绿
        #     · 全量跑（已跑过 10 个文件、热缓存、快）→ 落在同一毫秒 → 红
        #
        #   ⚠️ 这也解释了“为什么看起来像顺序污染”：同样是绿/红，
        #      但根因与状态无关 ——
        #        · 全量里排在它之前的 10 个文件没有任何一个碰过 event_task；
        #        · 本轮改动的 3 个测试文件按字母序排在它**之后**（第 20/24/30 位
        #          vs 第 11 位），不可能影响它。
        #      所以这是**时间片竞争**，不是污染。
        # ================================================================

        # ① 与时钟粒度无关的精确判据：计时基准必须被重新写成本轮时刻。
        #    若事件没有重新计时，它会仍等于我们刚拨过去的 armed_base → 这里直接红。
        assert fired_base > armed_base, (
            f"小测触发后没有重新计时：last_fire['quiz'] 停在 {armed_base}（未被改写为 {fired_base}）"
        )

        second = (await client.get(SCHEDULE_ENDPOINT)).json()

        # ② 对外时刻表不得倒退。允许相等（同一毫秒内 T_fire == T_init，见上）。
        #    ★ 这条并不因此变弱：若真的没有重新计时，second 会比 quiz_before
        #      **落后整整 200s**（基准停在 T_init−200s），照样红。
        assert second["quiz"] >= quiz_before, (
            f"小测触发后 next_fire_at 倒退了：{quiz_before} → {second['quiz']}"
        )

        # ★ 未被触发的事件**不该**跟着跳（每个事件独立计时，冲突规则不影响）
        assert second["adaptive"] == first["adaptive"], "适应性计时被小测连带改动"

        # ★ 而且新时刻应当落在“现在 + 180s”附近（对齐到 60s 节拍后，
        #   小测的第 3 个节拍），而不是 `+150s`（那是没对齐的写法）。
        #   ★ 这条也是“没有重新计时”的**第二道独立防线**：
        #     那种情况下这里会算出约 −20s，必然红。
        now = int(__import__("time").time() * 1000)
        delta_s = (second["quiz"] - now) / 1000
        assert 175 <= delta_s <= 185, f"小测新时刻应在约 180s 后，实际 {delta_s:.1f}s"

    async def test_schedule_route_registered(self):
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert SCHEDULE_ENDPOINT in paths, sorted(paths.keys())
        props = app.openapi()["components"]["schemas"]["EventScheduleResponse"]["properties"]
        assert set(props.keys()) == SCHEDULE_KEYS

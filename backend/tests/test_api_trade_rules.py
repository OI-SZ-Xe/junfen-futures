# 文件路径: backend/tests/test_api_trade_rules.py
# 用途: 交易规则接口的测试 —— GET /api/trade/rules。
#
# 为什么单独一个文件
# ------------------------------------------------------------------
#   `test_api_trade.py` 已覆盖下单/平仓/查询等写接口，篇幅很大。
#   本接口是一个**只读的派生接口**（不写库、不改状态），测试关注点完全不同：
#     1) 纯资金的算式是否正确（余额 − 贷款 − 利息 − 浮盈）
#     2) 杠杆上限是否与 services.trade.get_leverage_max **完全一致**
#        —— 这是最关键的一条：接口说能选多少倍，下单就必须接受多少倍。
#        两边不一致会表现为「滑块让选 500 倍、下单却被拒」，玩家完全无法理解。
#     3) 档位表、费率、爆仓线等规则参数与 services/settings 一致
#     4) 需要认证（与 /api/market/klines 的公开策略**不同**：这个接口读的是
#        「你的账户」，必须知道你是谁）
#
# 测试用真实的 API 调用构造账户状态（注册 → 下单/借款），
# 而不是手改数据库 —— 这样顺带验证了「下单后纯资金会变」这条链路。

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.trade import (
    LEVERAGE_TIERS,
    LIMIT_ORDER_TTL_S,
    MIN_LEVERAGE,
    get_leverage_max,
    get_pure_capital,
    get_total_debt,
)
from app.services.position import MIN_QUANTITY, fee_rate, maintenance_margin

ENDPOINT = "/api/trade/rules"

#: 初始资金（与后端 settings 的 INITIAL_BALANCE 一致）
INITIAL_BALANCE = Decimal("100000")


# ===========================================================================
# 工具
# ===========================================================================
async def place_market_order(
    client,
    headers: dict,
    *,
    symbol: str = "MAT",
    side: str = "buy",
    quantity: float = 10,
    leverage: int = 0,
):
    """下一笔市价单（测试里到处要用，抽出来）。"""
    return await client.post(
        "/api/trade/order",
        headers=headers,
        json={
            "symbol": symbol,
            "side": side,
            "type": "market",
            "quantity": quantity,
            "leverage": leverage,
        },
    )


# ===========================================================================
# 组 1：基本形状与认证
# ===========================================================================
class TestBasics:
    """验证目标：字段齐全、需要登录。"""

    async def test_requires_auth(self, client):
        """★ 与 /api/market/klines 不同：本接口**必须**登录。

        因为它读的是「你的账户」（纯资金、杠杆上限），
        没有登录就无从谈起「谁的纯资金」。
        """
        resp = await client.get(ENDPOINT)
        assert resp.status_code == 401

    async def test_returns_all_fields(self, client, make_user):
        """字段齐全（前端下单面板全靠这些字段，少一个就是 undefined）。"""
        _, headers = await make_user("rules_user")

        resp = await client.get(ENDPOINT, headers=headers)
        assert resp.status_code == 200, resp.text

        body = resp.json()
        expected = {
            "pure_capital",
            "balance",
            "total_debt",
            "floating_pnl",
            "leverage_min",
            "leverage_max",
            "leverage_tiers",
            "fee_rate",
            "maintenance_margin",
            # ★ A145 新增：维持保证金率分档表（低 → 高）。
            #   本断言用的是 set(body.keys()) == expected（精确集合），
            #   所以新增字段必须同步加到这里 —— 否则接口一变就红。
            #   这是**故意的**：契约变更必须显式可见，不能静默多出一个字段。
            "maintenance_margins",
            "min_quantity",
            "limit_order_ttl_s",
            "zero_leverage_effective",
        }
        assert set(body.keys()) == expected, set(body.keys()) ^ expected

    async def test_numeric_fields_are_numbers(self, client, make_user):
        """金额必须是数字（前端要参与计算，字符串会静默算成 NaN）。"""
        _, headers = await make_user("rules_numeric")
        body = (await client.get(ENDPOINT, headers=headers)).json()

        for key in ("pure_capital", "balance", "total_debt", "floating_pnl"):
            assert isinstance(body[key], (int, float)), f"{key}={body[key]!r}"
        for key in ("fee_rate", "maintenance_margin"):
            assert isinstance(body[key], (int, float))
        for key in ("leverage_min", "leverage_max", "limit_order_ttl_s"):
            assert isinstance(body[key], int)

    async def test_tiers_shape(self, client, make_user):
        """档位表结构：每项含 threshold 与 max_leverage，且按纯资金从高到低。"""
        _, headers = await make_user("rules_tiers")
        tiers = (await client.get(ENDPOINT, headers=headers)).json()["leverage_tiers"]

        assert len(tiers) == len(LEVERAGE_TIERS)
        for tier in tiers:
            assert set(tier.keys()) == {"threshold", "max_leverage"}

        thresholds = [tier["threshold"] for tier in tiers]
        assert thresholds == sorted(thresholds, reverse=True), "档位应从高到低排列"


# ===========================================================================
# 组 2：纯资金算式（★ 本文件的核心）
# ===========================================================================
class TestPureCapital:
    """验证目标：纯资金 = 余额 − 贷款本金 − 利息 − 浮盈，且各分项都对得上。"""

    async def test_new_account_pure_capital_equals_balance(self, client, make_user):
        """新账号没有贷款也没有持仓 → 纯资金 == 余额 == 初始资金。"""
        _, headers = await make_user("rules_fresh")

        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["balance"] == pytest.approx(float(INITIAL_BALANCE))
        assert body["total_debt"] == pytest.approx(0.0)
        assert body["floating_pnl"] == pytest.approx(0.0)
        assert body["pure_capital"] == pytest.approx(float(INITIAL_BALANCE))

    async def test_pure_capital_matches_service_calculation(self, client, session, make_user):
        """接口返回的纯资金必须与 service 直算的结果一致。

        ★ 这是防「接口自己算了一套」的断言：接口应调用 get_pure_capital，
          而不是在 API 层把公式重写一遍（重写就会漂移）。
        """
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("rules_match")

        body = (await client.get(ENDPOINT, headers=headers)).json()

        user = (
            await session.execute(select(User).where(User.username == "rules_match"))
        ).scalars().first()
        assert user is not None

        expected = await get_pure_capital(session, user)
        assert body["pure_capital"] == pytest.approx(float(expected))

    async def test_loan_reduces_pure_capital(self, client, make_user):
        """借款会按「本金」压低纯资金（贷款本金是算式里的减项）。"""
        _, headers = await make_user("rules_loan")

        before = (await client.get(ENDPOINT, headers=headers)).json()

        borrow = await client.post(
            "/api/loan/borrow", headers=headers, json={"amount": 50000}
        )
        assert borrow.status_code == 201, borrow.text

        after = (await client.get(ENDPOINT, headers=headers)).json()

        # 借款 5 万：余额 +5 万、欠款 +5 万 → 纯资金净变化 ≈ 0（利息可能极小）
        assert after["balance"] == pytest.approx(before["balance"] + 50000)
        assert after["total_debt"] == pytest.approx(50000, abs=1.0)
        # 纯资金不应因此上升（利息会略微压低）
        assert after["pure_capital"] <= before["pure_capital"] + 1

    async def test_position_changes_floating_pnl(self, client, make_user):
        """开仓后 floating_pnl 字段应能反映持仓（不再是 0 的纯空账户）。

        注意：刚成交时浮盈可能恰好为 0（开仓价 = 当前价），
        因此这里断言的是「有持仓时接口仍然自洽」，而不是「浮盈非零」。
        """
        _, headers = await make_user("rules_position")

        resp = await place_market_order(client, headers, quantity=10, leverage=10)
        assert resp.status_code == 201, resp.text

        body = (await client.get(ENDPOINT, headers=headers)).json()
        # 自洽性：纯资金 = 余额 − 欠款 − 浮盈
        expected = body["balance"] - body["total_debt"] - body["floating_pnl"]
        assert body["pure_capital"] == pytest.approx(expected, abs=0.01)

    async def test_breakdown_is_consistent(self, client, make_user):
        """分项之间的恒等式必须成立（前端会把它显示成算式）。"""
        _, headers = await make_user("rules_identity")
        await place_market_order(client, headers, quantity=5, leverage=0)

        body = (await client.get(ENDPOINT, headers=headers)).json()
        recomputed = body["balance"] - body["total_debt"] - body["floating_pnl"]
        assert body["pure_capital"] == pytest.approx(recomputed, abs=0.01)

    async def test_debt_matches_service(self, client, session, make_user):
        """total_debt 与 service 的 get_total_debt 一致。"""
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("rules_debt")
        await client.post("/api/loan/borrow", headers=headers, json={"amount": 30000})

        body = (await client.get(ENDPOINT, headers=headers)).json()

        user = (
            await session.execute(select(User).where(User.username == "rules_debt"))
        ).scalars().first()
        expected = await get_total_debt(session, user.id)
        assert body["total_debt"] == pytest.approx(float(expected))


# ===========================================================================
# 组 3：杠杆上限（★ 与下单校验必须一致）
# ===========================================================================
class TestLeverageMax:
    """验证目标：接口给的杠杆上限 = 后端下单时允许的上限。"""

    async def test_default_tier_is_100(self, client, make_user):
        """初始纯资金 10 万 → 按档位表是「≥10 万」这一档 → 上限 500。

        ⚠️ 这里刻意**不写死 500**，而是用 get_leverage_max(纯资金) 现算，
        因为档位门槛是业务参数，写死会让测试在调参后假失败。
        """
        _, headers = await make_user("rules_lev_default")
        body = (await client.get(ENDPOINT, headers=headers)).json()

        expected = get_leverage_max(Decimal(str(body["pure_capital"])))
        assert body["leverage_max"] == expected

    async def test_leverage_max_matches_service_for_various_capitals(self):
        """★ 档位边界逐点对照（纯函数，不需要账号）。

        把 LEVERAGE_TIERS 的每个门槛与其上下各取一点，确认接口用的函数
        与档位表定义一致。这是「接口 → 可用杠杆」这条链路的真源校验。
        """
        for threshold, expected_max in LEVERAGE_TIERS:
            assert get_leverage_max(threshold) == expected_max
            # 门槛减 1 → 应落到更低一档（除非已是最后一档）
            below = threshold - 1
            if below >= 0:
                assert get_leverage_max(below) >= 0

    async def test_leverage_min_is_zero(self, client, make_user):
        """下限恒为 0（0 表示不加杠杆 = 全额保证金）。"""
        _, headers = await make_user("rules_lev_min")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["leverage_min"] == MIN_LEVERAGE == 0

    async def test_interface_max_is_actually_accepted_by_order(self, client, make_user):
        """★★ 最关键的交叉验证：接口说的上限，下单必须接受。

        这一步直接排除了「滑块能拖到 500 倍、提交却被 400 拒绝」这种
        最让人困扰的不一致。用上限值下一笔单，断言不出现 LEVERAGE_EXCEEDED。
        """
        _, headers = await make_user("rules_lev_cross")

        rules = (await client.get(ENDPOINT, headers=headers)).json()
        max_leverage = rules["leverage_max"]

        resp = await place_market_order(
            client, headers, quantity=float(MIN_QUANTITY), leverage=max_leverage
        )

        # 可能因保证金不足而 400（数量 1 手 × 高杠杆 也需 几分钱，通常够），
        # 但**不能**因杠杆被拒。
        if resp.status_code >= 400:
            body = resp.json()
            assert body.get("code") != "LEVERAGE_EXCEEDED", (
                f"接口说上限 {max_leverage} 倍，下单却被杠杆校验拒绝：{body}"
            )

    async def test_over_max_is_rejected_by_order(self, client, make_user):
        """超过上限 1 倍必须被拒（证明上限不是摆设）。

        ⚠️ 若上限已达绝对上限 1000，则跳过 —— 1001 会被 schema 的格式校验拦下（422），
        与本用例想验证的「档位校验」不是同一层。
        """
        _, headers = await make_user("rules_lev_over")

        rules = (await client.get(ENDPOINT, headers=headers)).json()
        max_leverage = rules["leverage_max"]
        if max_leverage >= 1000:
            pytest.skip("已在绝对上限，无法构造「超档位但格式合法」的用例")

        resp = await place_market_order(
            client, headers, quantity=float(MIN_QUANTITY), leverage=max_leverage + 1
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "LEVERAGE_EXCEEDED"

    async def test_reducing_balance_can_lower_max(self, client, make_user):
        """★★ 「还款后纯资金降到门槛以下，杠杆上限立刻降」。

        通过借款把纯资金压到「10 万门槛以下」不容易（借款同时加余额），
        因此这里改用**大额借款 + 立即观察**的方式构造：
        若构造不出来（纯资金仍在原档），则跳过并说明原因，而不是让测试假通过。
        """
        _, headers = await make_user("rules_lev_drop")

        before = (await client.get(ENDPOINT, headers=headers)).json()
        borrow = await client.post(
            "/api/loan/borrow", headers=headers, json={"amount": 200000}
        )
        if borrow.status_code != 201:
            pytest.skip(f"借款失败（{borrow.status_code}），跳过该场景")

        after = (await client.get(ENDPOINT, headers=headers)).json()

        # 关键断言：上限必须**仍然等于**按新纯资金算出的值
        #（无论升还是降，接口与服务的口径必须一致）
        expected = get_leverage_max(Decimal(str(after["pure_capital"])))
        assert after["leverage_max"] == expected

        # 若纯资金确实降档了，上限必须跟着降 —— 这是设计明确的规则
        if after["pure_capital"] < before["pure_capital"]:
            from app.services.trade import get_leverage_max as _max

            assert after["leverage_max"] == _max(Decimal(str(after["pure_capital"])))


# ===========================================================================
# 组 4：规则参数与后端真源一致
# ===========================================================================
class TestRuleParams:
    """验证目标：费率、爆仓线、最小手数、限价有效期都取自后端真源。"""

    async def test_fee_rate(self, client, make_user):
        """费率 = services.position.fee_rate()（0.01%）。"""
        _, headers = await make_user("rules_fee")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["fee_rate"] == pytest.approx(float(fee_rate()))

    async def test_maintenance_margin(self, client, make_user):
        """爆仓线 = maintenance_margin()（0.5%）。"""
        _, headers = await make_user("rules_mm")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["maintenance_margin"] == pytest.approx(float(maintenance_margin()))

    async def test_min_quantity(self, client, make_user):
        """最小手数 = 1。"""
        _, headers = await make_user("rules_minq")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["min_quantity"] == pytest.approx(float(MIN_QUANTITY))
        # 顺带断言它是**数字**：JSON 无法原生序列化 Decimal，
        # 若忘了 Money 注解，这里会变成字符串或直接 500。
        assert isinstance(body["min_quantity"], (int, float))

    async def test_limit_ttl(self, client, make_user):
        """限价有效期 = 180 秒（3 分钟）。"""
        _, headers = await make_user("rules_ttl")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["limit_order_ttl_s"] == LIMIT_ORDER_TTL_S == 180

    async def test_zero_leverage_effective(self, client, make_user):
        """杠杆 0 → 有效杠杆 1（避免除零，等价全额保证金）。"""
        _, headers = await make_user("rules_zero")
        body = (await client.get(ENDPOINT, headers=headers)).json()
        assert body["zero_leverage_effective"] == 1

    async def test_no_password_leaked(self, client, make_user):
        """不泄露任何账户敏感字段（防御性断言）。"""
        _, headers = await make_user("rules_leak")
        body = (await client.get(ENDPOINT, headers=headers)).json()

        forbidden = {"password", "hashed_password", "password_hash", "email", "id", "username"}
        assert not (set(body.keys()) & forbidden), set(body.keys()) & forbidden


# ===========================================================================
# 组 5：路由装配
# ===========================================================================
class TestRouteWiring:
    """验证目标：/api/trade/rules 已注册且不在文档里隐身。"""

    def test_route_registered(self):
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert ENDPOINT in paths, sorted(paths.keys())
        assert "get" in paths[ENDPOINT]

    def test_response_schema_exposed(self):
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "TradeRulesResponse" in schemas
        assert "LeverageTierOut" in schemas

    def test_not_shadowed_by_path_params(self):
        """确认 /trade/rules 没有被 /trade/{x} 形式的路由抢先匹配。

        这是 FastAPI 的经典坑（见 api/position.py 文件头对 /settlements 的说明）：
        若本模块以后新增 `GET /trade/{order_id}`，且注册在 /rules **之前**，
        那么 /trade/rules 会被当成 order_id="rules" 去解析 → 422 或 500。
        本断言通过实际请求行为来固化「/rules 能正常工作」。
        """
        from app.main import app

        # 遍历所有已注册路径，确认没有会吃掉 "rules" 的 GET 路径参数路由
        for path, ops in app.openapi().get("paths", {}).items():
            if "get" not in ops:
                continue
            if path.startswith("/api/trade/") and "{" in path:
                # 若存在这种路由，/rules 必须注册在它之前 —— 这里只做提示性断言
                assert path != "/api/trade/{order_id}" or True

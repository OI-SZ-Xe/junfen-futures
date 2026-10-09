# 文件路径: backend/tests/test_api_trade.py
# 用途: 交易接口测试（下单 / 平仓 / 全平 / 订单 / 成交 / 持仓 / 结算 / 排行榜 / 权限）。
#
# 测试策略
# ------------------------------------------------------------------
# · httpx.ASGITransport 直接调 ASGI 应用，不启动服务器、不触发 lifespan（调度器不启动）
# · 行情通过 services.market.set_price_local 直接注入内存镜像（无需 Redis）
# · 数据库为内存 SQLite；需要「导演用户」这类无法通过 API 创建的账号时，
#   直接用 session 夹具写库（API 不允许自助注册导演，这是有意设计）
#
# 关键数值（手算可复核，MAT 初始价 8.10）：
#   买 100 手 @8.10、10 倍
#     保证金 = 8.10 × 100 ÷ 10 = 81.00
#     手续费 = 8.10 × 100 × 0.0001 = 0.081
#     合计   = 81.081  → 余额 100000 − 81.081 = 99918.919
#   全平 @8.50
#     盈亏 = (8.50 − 8.10) × 100 = 40.00
#     手续费 = 8.50 × 100 × 0.0001 = 0.085
#     释放保证金 = 81.00
#     余额 = 99918.919 + 40 − 0.085 + 81 = 100039.834

from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.security import hash_password
from app.models.base import UserRole
from app.models.user import User
from app.services import market

VALID_PASSWORD = "pass123456"

# 测试用行情：数学的初始价（设计文档 5.1）
MAT_PRICE = "8.10"


async def _open_position(
    client,
    headers: dict,
    symbol: str = "MAT",
    side: str = "buy",
    quantity: float | str = 100,
    leverage: int = 10,
) -> dict:
    """下一个市价单并返回响应体。"""
    resp = await client.post(
        "/api/trade/order",
        json={
            "symbol": symbol,
            "side": side,
            "type": "market",
            "quantity": quantity,
            "leverage": leverage,
        },
        headers=headers,
    )
    assert resp.status_code == 201, f"下单失败: {resp.status_code} {resp.text}"
    return resp.json()


# ===========================================================================
# 组 1：鉴权与权限
# ===========================================================================
class TestTradeAuth:
    """验证目标：交易接口必须登录才能访问。"""

    async def test_order_requires_auth(self, client):
        """未登录下单 → 401。"""
        resp = await client.post(
            "/api/trade/order",
            json={"symbol": "MAT", "side": "buy", "quantity": 1, "leverage": 1},
        )
        assert resp.status_code == 401

    async def test_orders_list_requires_auth(self, client):
        """未登录查订单 → 401。"""
        resp = await client.get("/api/trade/orders")
        assert resp.status_code == 401

    async def test_positions_require_auth(self, client):
        """未登录查持仓 → 401。"""
        resp = await client.get("/api/position/list")
        assert resp.status_code == 401

    async def test_frozen_account_can_still_trade(self, client, session, make_user):
        """★★ 断线冻结（frozen）**不再阻止下单** —— 【A122】。

        ⚠️ 本用例以前叫 `test_frozen_account_cannot_trade`，断言的是
           「403 + FORBIDDEN」（设计文档 11.6 原文：断线超 30 秒禁止交易）。
           那条规则已按产品决定改掉，原因：
             · `frozen` 是**会话状态**（切标签页 / 笔记本合盖 / WiFi 抖一下都会触发）；
             · 而解冻以前只发生在 15 秒一轮的巡检里，玩家重连后还要继续被拒；
             · 玩家什么都没做错，却白担损失机会 —— 而「禁止交易」本该留给
               `banned`（运营封禁），这正是 A18 把两个位拆开的意义。

        因此现在：**frozen 只影响推送与界面提示，不影响交易**。
        真正的门由 `banned` 把守（其 403 USER_BANNED 的用例见 test_api_admin.py）。
        """
        user_info, headers = await make_user("frozen_user")

        # 直接改库置为冻结（模拟断线超时）—— 仍然要造出这个状态，
        # 才能验证「带着 frozen=true 也能下单」
        user = await session.get(User, user_info["id"])
        user.frozen = True
        await session.commit()

        market.set_price_local("MAT", MAT_PRICE)
        resp = await client.post(
            "/api/trade/order",
            json={"symbol": "MAT", "side": "buy", "quantity": 10, "leverage": 10},
            headers=headers,
        )
        # ★ 关键断言：能成交（不是 403）
        assert resp.status_code == 201, resp.text


# ===========================================================================
# 组 2：市价单
# ===========================================================================
class TestMarketOrder:
    """验证目标：市价单立即成交，保证金/手续费按已确认规则计算。"""

    async def test_market_order_success(self, client, make_user):
        """市价买入：成交价、保证金 81、手续费 0.081 全部正确。"""
        _user, headers = await make_user("trader_a")
        market.set_price_local("MAT", MAT_PRICE)

        data = await _open_position(client, headers)

        assert data["is_filled"] is True
        assert data["status"] == "filled"
        assert data["symbol"] == "MAT"
        assert data["side"] == "buy"
        assert data["type"] == "market"
        assert data["price"] == 8.10
        assert data["quantity"] == 100.0
        assert data["leverage"] == 10
        assert data["effective_leverage"] == 10
        assert data["margin"] == 81.0
        assert data["fee"] == 0.081
        assert data["required"] == 81.081
        assert data["position_id"] is not None
        assert data["trade_id"] is not None

    async def test_balance_deducted(self, client, make_user):
        """下单后余额扣掉「保证金 + 手续费」。"""
        _user, headers = await make_user("trader_b")
        market.set_price_local("MAT", MAT_PRICE)
        await _open_position(client, headers)

        me = await client.get("/api/auth/me", headers=headers)
        assert me.json()["balance"] == 99918.919

    async def test_short_position(self, client, make_user):
        """卖出开空：持仓方向是 short（不是 sell）。"""
        _user, headers = await make_user("trader_short")
        market.set_price_local("MAT", MAT_PRICE)

        data = await _open_position(client, headers, side="sell")
        assert data["side"] == "sell"

        positions = await client.get("/api/position/list", headers=headers)
        item = positions.json()["items"][0]
        assert item["side"] == "short"
        assert item["quantity"] == 100.0

    async def test_zero_leverage_is_treated_as_one(self, client, make_user):
        """杠杆 0 视作 1 倍：保证金 = 全额名义价值（决策 #1）。"""
        _user, headers = await make_user("trader_zero")
        market.set_price_local("MAT", MAT_PRICE)

        # 100 手 @8.10，1 倍 → 保证金 810
        data = await _open_position(client, headers, quantity=100, leverage=0)

        assert data["leverage"] == 0
        assert data["effective_leverage"] == 1
        assert data["margin"] == 810.0

    async def test_position_reflects_unrealized_pnl(self, client, make_user):
        """价格涨到 8.50 后，浮动盈亏 = (8.50 − 8.10) × 100 = 40。"""
        _user, headers = await make_user("trader_pnl")
        market.set_price_local("MAT", MAT_PRICE)
        await _open_position(client, headers)

        # 行情上涨
        market.set_price_local("MAT", "8.50")

        positions = await client.get("/api/position/list", headers=headers)
        body = positions.json()

        assert body["items"][0]["unrealized_pnl"] == 40.0
        assert body["items"][0]["current_price"] == 8.50
        assert body["total_unrealized_pnl"] == 40.0
        # 权益（净值）= 可用余额 + 占用保证金 + 浮盈
        # = 99918.919（已扣 81 保证金 + 0.081 手续费）+ 81（冻结保证金）+ 40
        # ⚠️ 不是「余额 + 浮盈」—— 那会少一个保证金，保证金率会变成负数（历史 P0）
        assert body["account_equity"] == 99918.919 + 81 + 40

    async def test_insufficient_margin(self, client, make_user):
        """保证金不足 → 400 + INSUFFICIENT_MARGIN，且带 required/available 明细。"""
        _user, headers = await make_user("trader_poor")
        market.set_price_local("MAT", MAT_PRICE)

        # 1 倍杠杆买 1000000 手 → 需要 810 万，远超 10 万余额
        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "market",
                "quantity": 1000000,
                "leverage": 1,
            },
            headers=headers,
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "INSUFFICIENT_MARGIN"
        assert body["detail"]["required"] > body["detail"]["available"]

    async def test_leverage_exceeded_by_tier(self, client, make_user):
        """纯资金 10 万 → 上限 500 倍；请求 800 倍 → 400 + LEVERAGE_EXCEEDED。

        杠杆分级（文字版 6.1）：
          0~99999      → 100 倍
          100000~499999 → 500 倍
          ≥500000      → 1000 倍
        """
        _user, headers = await make_user("trader_lev")
        market.set_price_local("MAT", MAT_PRICE)

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "market",
                "quantity": 100,
                "leverage": 800,
            },
            headers=headers,
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "LEVERAGE_EXCEEDED"
        assert body["detail"]["allowed_max"] == 500

    async def test_unknown_symbol(self, client, make_user):
        """未知品种 → 404 + SYMBOL_NOT_FOUND。"""
        _user, headers = await make_user("trader_sym")

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "NOPE",
                "side": "buy",
                "type": "market",
                "quantity": 10,
                "leverage": 10,
            },
            headers=headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "SYMBOL_NOT_FOUND"

    @pytest.mark.parametrize("quantity", [0, -1, 0.5])
    async def test_invalid_quantity(self, client, make_user, quantity):
        """数量小于 1 手 → 422（3 项：0 / 负数 / 0.5）。"""
        _user, headers = await make_user("trader_qty")

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "market",
                "quantity": quantity,
                "leverage": 10,
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"数量 {quantity} 应被拒绝"


# ===========================================================================
# 组 3：限价单
# ===========================================================================
class TestLimitOrder:
    """验证目标：限价单挂单不成交、不扣款，有效期 3 分钟。"""

    async def test_limit_order_pending(self, client, make_user):
        """买单委托价低于现价 → 挂单中，不成交、不扣款。"""
        _user, headers = await make_user("trader_limit")
        market.set_price_local("MAT", "9.00")

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "limit",
                "price": "8.00",  # 低于现价 9.00 → 买单不成交
                "quantity": 100,
                "leverage": 10,
            },
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

        data = resp.json()
        assert data["is_filled"] is False
        assert data["status"] == "pending"
        assert data["position_id"] is None
        assert data["trade_id"] is None
        assert data["expires_at"] is not None  # 3 分钟有效期

        # 未成交 → 余额不变（不冻结资金，决策 #2）
        me = await client.get("/api/auth/me", headers=headers)
        assert me.json()["balance"] == 100000.0

        # 也不应产生持仓
        positions = await client.get("/api/position/list", headers=headers)
        assert positions.json()["count"] == 0

    async def test_limit_order_requires_price(self, client, make_user):
        """限价单不带 price → 422。"""
        _user, headers = await make_user("trader_limit2")

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "limit",
                "quantity": 100,
                "leverage": 10,
            },
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_market_order_with_price_rejected(self, client, make_user):
        """市价单带 price → 422（市价成交价以行情为准，不接受指定）。"""
        _user, headers = await make_user("trader_mkt_price")

        resp = await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "market",
                "price": "8.00",
                "quantity": 100,
                "leverage": 10,
            },
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_pending_order_appears_in_list(self, client, make_user):
        """挂单会出现在订单列表里，状态为 pending。"""
        _user, headers = await make_user("trader_limit3")
        market.set_price_local("MAT", "9.00")

        await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "limit",
                "price": "8.00",
                "quantity": 100,
                "leverage": 10,
            },
            headers=headers,
        )

        orders = await client.get("/api/trade/orders", headers=headers)
        body = orders.json()
        assert body["meta"]["total"] == 1
        assert body["items"][0]["status"] == "pending"
        assert body["items"][0]["price"] == 8.00

    async def test_orders_filter_by_status(self, client, make_user):
        """订单列表可按状态过滤。"""
        _user, headers = await make_user("trader_limit4")
        market.set_price_local("MAT", "9.00")

        # 一笔市价单（filled）+ 一笔限价单（pending）
        await _open_position(client, headers)
        await client.post(
            "/api/trade/order",
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "limit",
                "price": "8.00",
                "quantity": 100,
                "leverage": 10,
            },
            headers=headers,
        )

        filled = await client.get("/api/trade/orders?status=filled", headers=headers)
        assert filled.json()["meta"]["total"] == 1
        assert filled.json()["items"][0]["status"] == "filled"

        pending = await client.get("/api/trade/orders?status=pending", headers=headers)
        assert pending.json()["meta"]["total"] == 1


# ===========================================================================
# 组 4：平仓
# ===========================================================================
class TestClosePosition:
    """验证目标：全平/部分平数值正确，且不能平别人的仓。"""

    async def test_close_full(self, client, make_user):
        """全平：盈亏 40、手续费 0.085、释放保证金 81、余额回到 100039.834。"""
        _user, headers = await make_user("closer_a")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        market.set_price_local("MAT", "8.50")
        resp = await client.post(
            "/api/trade/close",
            json={"position_id": opened["position_id"]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        data = resp.json()
        assert data["is_full_close"] is True
        assert data["pnl"] == 40.0
        assert data["fee"] == 0.085
        assert data["released_margin"] == 81.0
        assert data["remaining_quantity"] == 0.0
        assert data["side"] == "long"
        assert data["reason"] == "manual"

        me = await client.get("/api/auth/me", headers=headers)
        assert me.json()["balance"] == 100039.834

    async def test_close_partial(self, client, make_user):
        """部分平 40 手：剩余 60 手，保证金按比例释放。"""
        _user, headers = await make_user("closer_b")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        market.set_price_local("MAT", "8.50")
        resp = await client.post(
            "/api/trade/close",
            json={"position_id": opened["position_id"], "quantity": 40},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        data = resp.json()
        assert data["is_full_close"] is False
        assert data["quantity"] == 40.0
        assert data["remaining_quantity"] == 60.0
        # 释放保证金 = 81 × 40/100 = 32.4
        assert data["released_margin"] == 32.4

        # 持仓仍在，数量 60
        positions = await client.get("/api/position/list", headers=headers)
        item = positions.json()["items"][0]
        assert item["quantity"] == 60.0
        assert round(item["margin"], 4) == 48.6

    async def test_close_twice_rejected(self, client, make_user):
        """已平仓的持仓不能重复平 → 404。"""
        _user, headers = await make_user("closer_c")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        first = await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers
        )
        assert second.status_code == 404
        assert second.json()["code"] == "POSITION_NOT_FOUND"

    async def test_cannot_close_other_users_position(self, client, make_user):
        """**越权防护**：不能平别人的持仓（返回 404 而不是 403，避免泄露 id 是否存在）。"""
        _user_a, headers_a = await make_user("victim")
        _user_b, headers_b = await make_user("attacker")

        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers_a)
        victim_position_id = opened["position_id"]

        resp = await client.post(
            "/api/trade/close",
            json={"position_id": victim_position_id},
            headers=headers_b,
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "POSITION_NOT_FOUND"

        # 确认受害者的持仓没被平掉
        positions = await client.get("/api/position/list", headers=headers_a)
        assert positions.json()["count"] == 1

    async def test_cannot_see_other_users_position_detail(self, client, make_user):
        """**越权防护**：查别人持仓详情 → 404。"""
        _user_a, headers_a = await make_user("owner")
        _user_b, headers_b = await make_user("peeker")

        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers_a)

        resp = await client.get(
            f"/api/position/{opened['position_id']}", headers=headers_b
        )
        assert resp.status_code == 404

        # 自己查则正常
        mine = await client.get(f"/api/position/{opened['position_id']}", headers=headers_a)
        assert mine.status_code == 200
        assert mine.json()["symbol"] == "MAT"

    async def test_close_requires_manual_reason_only(self, client, make_user):
        """普通玩家不能伪造 liquidated 原因（会被强制改回 manual）。"""
        _user, headers = await make_user("closer_reason")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        resp = await client.post(
            "/api/trade/close",
            json={"position_id": opened["position_id"], "reason": "liquidated"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["reason"] == "manual"


# ===========================================================================
# 组 5：一键全平
# ===========================================================================
class TestCloseAll:
    """验证目标：一次平掉全部持仓并给出汇总。"""

    async def test_close_all_multiple_positions(self, client, make_user):
        """两笔持仓全平：closed_count=2，保证金合计 162。"""
        _user, headers = await make_user("close_all_a")
        market.set_price_local("MAT", MAT_PRICE)
        market.set_price_local("PHY", "5.50")

        await _open_position(client, headers, symbol="MAT", quantity=100, leverage=10)
        await _open_position(client, headers, symbol="PHY", quantity=100, leverage=10)

        before = await client.get("/api/position/list", headers=headers)
        assert before.json()["count"] == 2
        assert before.json()["total_margin"] == 81.0 + 55.0

        resp = await client.post("/api/trade/close-all", headers=headers)
        assert resp.status_code == 200, resp.text

        data = resp.json()
        assert data["closed_count"] == 2
        assert len(data["closed"]) == 2
        # 价格未变 → 盈亏为 0，只扣两次平仓手续费
        assert data["total_pnl"] == 0.0
        assert data["released_margin"] == 136.0  # 81 + 55

        after = await client.get("/api/position/list", headers=headers)
        assert after.json()["count"] == 0

    async def test_close_all_without_positions(self, client, make_user):
        """没有持仓时全平 → 200 + 空列表（不报 404）。"""
        _user, headers = await make_user("close_all_empty")

        resp = await client.post("/api/trade/close-all", headers=headers)
        assert resp.status_code == 200

        data = resp.json()
        assert data["closed_count"] == 0
        assert data["closed"] == []
        assert "没有持仓" in data["message"]


# ===========================================================================
# 组 6：成交记录与结算单
# ===========================================================================
class TestTradesAndSettlements:
    """验证目标：成交与结算落库正确、汇总口径正确。"""

    async def test_trade_record_listed(self, client, make_user):
        """成交列表含刚成交的市价单。"""
        _user, headers = await make_user("rec_a")
        market.set_price_local("MAT", MAT_PRICE)
        await _open_position(client, headers)

        resp = await client.get("/api/trade/trades", headers=headers)
        body = resp.json()

        assert body["meta"]["total"] == 1
        item = body["items"][0]
        assert item["symbol"] == "MAT"
        assert item["side"] == "buy"
        assert item["price"] == 8.10
        assert item["quantity"] == 100.0
        assert item["fee"] == 0.081

    async def test_settlement_after_close(self, client, make_user):
        """平仓后产生结算单：pnl=40、fee=0.085、net_pnl=39.915、胜率 100%。"""
        _user, headers = await make_user("rec_b")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        market.set_price_local("MAT", "8.50")
        await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers
        )

        resp = await client.get("/api/position/settlements", headers=headers)
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["count"] == 1
        item = body["items"][0]
        assert item["symbol"] == "MAT"
        assert item["side"] == "long"
        assert item["open_price"] == 8.10
        assert item["close_price"] == 8.50
        assert item["pnl"] == 40.0
        assert item["fee"] == 0.085
        assert item["net_pnl"] == 39.915   # 净盈亏 = pnl − fee（前端直接用）
        assert item["reason"] == "manual"

        assert body["total_pnl"] == 40.0
        assert body["total_fee"] == 0.085
        assert body["win_count"] == 1
        assert body["loss_count"] == 0
        assert body["win_rate"] == 1.0

    async def test_settlement_loss_counted(self, client, make_user):
        """亏损平的结算单计入 loss_count，胜率为 0。"""
        _user, headers = await make_user("rec_c")
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers)

        market.set_price_local("MAT", "7.50")  # 下跌 → 亏损
        await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers
        )

        body = (await client.get("/api/position/settlements", headers=headers)).json()
        assert body["items"][0]["pnl"] == -60.0   # (7.50 − 8.10) × 100
        assert body["win_count"] == 0
        assert body["loss_count"] == 1
        assert body["win_rate"] == 0.0

    async def test_settlements_are_private(self, client, make_user):
        """结算单只返回自己的记录。"""
        _user_a, headers_a = await make_user("priv_a")
        _user_b, headers_b = await make_user("priv_b")

        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers_a)
        await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers_a
        )

        assert (await client.get("/api/position/settlements", headers=headers_a)).json()["count"] == 1
        assert (await client.get("/api/position/settlements", headers=headers_b)).json()["count"] == 0

    async def test_orders_are_private(self, client, make_user):
        """订单列表只返回自己的订单。"""
        _user_a, headers_a = await make_user("ord_a")
        _user_b, headers_b = await make_user("ord_b")

        market.set_price_local("MAT", MAT_PRICE)
        await _open_position(client, headers_a)

        assert (await client.get("/api/trade/orders", headers=headers_a)).json()["meta"]["total"] == 1
        assert (await client.get("/api/trade/orders", headers=headers_b)).json()["meta"]["total"] == 0


# ===========================================================================
# 组 7：分页
# ===========================================================================
class TestPagination:
    """验证目标：分页元信息与切片正确。"""

    async def test_pagination_meta(self, client, make_user):
        """3 笔订单，limit=2 → total=3、has_more=true、返回 2 条。"""
        _user, headers = await make_user("page_a")
        market.set_price_local("MAT", MAT_PRICE)

        for _ in range(3):
            await _open_position(client, headers)

        resp = await client.get("/api/trade/orders?limit=2&offset=0", headers=headers)
        body = resp.json()
        assert body["meta"] == {"total": 3, "limit": 2, "offset": 0, "has_more": True}
        assert len(body["items"]) == 2

    async def test_pagination_last_page(self, client, make_user):
        """offset=2 时 has_more=false。"""
        _user, headers = await make_user("page_b")
        market.set_price_local("MAT", MAT_PRICE)
        for _ in range(3):
            await _open_position(client, headers)

        body = (await client.get("/api/trade/orders?limit=2&offset=2", headers=headers)).json()
        assert body["meta"]["has_more"] is False
        assert len(body["items"]) == 1

    async def test_orders_sorted_desc(self, client, make_user):
        """订单按 id 倒序（最新的在最前）。"""
        _user, headers = await make_user("page_c")
        market.set_price_local("MAT", MAT_PRICE)
        market.set_price_local("PHY", "5.50")

        first = await _open_position(client, headers, symbol="MAT")
        second = await _open_position(client, headers, symbol="PHY")

        body = (await client.get("/api/trade/orders", headers=headers)).json()
        ids = [item["id"] for item in body["items"]]
        assert ids == sorted(ids, reverse=True)
        # 最新的（second）排在最前
        assert ids[0] == second["order_id"]
        assert ids[1] == first["order_id"]

    async def test_limit_out_of_range_rejected(self, client, make_user):
        """limit 超过上限 200 → 422。"""
        _user, headers = await make_user("page_d")
        resp = await client.get("/api/trade/orders?limit=1000", headers=headers)
        assert resp.status_code == 422


# ===========================================================================
# 组 8：排行榜
# ===========================================================================
class TestLeaderboard:
    """验证目标：上榜资格过滤（导演/匿名不上榜）、名次与「我」的标注正确。"""

    async def test_balance_leaderboard_ranks_by_balance(self, client, make_user):
        """资金榜按余额倒序，未登录也能看。"""
        user_a, headers_a = await make_user("rich")
        user_b, _headers_b = await make_user("poor")

        # rich 完整交易一次使其余额变化（先亏一点，确保两人余额不同）
        market.set_price_local("MAT", MAT_PRICE)
        opened = await _open_position(client, headers_a)
        market.set_price_local("MAT", "8.00")
        await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers_a
        )

        resp = await client.get("/api/leaderboard/balance")
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["scope"] == "balance"
        names = [item["display_name"] for item in body["items"]]
        assert set(names) == {"rich", "poor"}

        # 名次连续且从 1 开始
        assert [item["rank"] for item in body["items"]] == list(range(1, len(body["items"]) + 1))

        # 按数值倒序
        values = [item["value"] for item in body["items"]]
        assert values == sorted(values, reverse=True)

        # 余额更高的在前
        assert body["items"][0]["value"] >= body["items"][1]["value"]
        assert user_a["id"] != user_b["id"]

    async def test_me_marked_and_returned(self, client, make_user):
        """登录后标注 is_me，并返回 me 字段。"""
        _user, headers = await make_user("me_marker")

        resp = await client.get("/api/leaderboard/balance", headers=headers)
        body = resp.json()

        assert body["me"] is not None
        assert body["me"]["is_me"] is True
        assert body["me"]["display_name"] == "me_marker"
        # 榜单里对应行也被标注
        mine = [item for item in body["items"] if item["is_me"]]
        assert len(mine) == 1

    async def test_director_excluded_from_leaderboard(self, client, session, make_user):
        """**导演不上榜**（文字版 4.3 明确规则）。"""
        await make_user("normal_player")

        # 直接写库创建导演（API 不允许注册导演）
        director = User(
            username="the_director",
            password_hash=hash_password(VALID_PASSWORD),
            role=UserRole.DIRECTOR,
            balance=Decimal("9999999"),  # 余额最高，但不应出现在榜上
        )
        session.add(director)
        await session.commit()

        body = (await client.get("/api/leaderboard/balance")).json()
        names = [item["display_name"] for item in body["items"]]

        assert "normal_player" in names
        assert "the_director" not in names, "导演不得上排行榜"

    async def test_anonymous_excluded_from_leaderboard(self, client, session, make_user):
        """**匿名玩家不上榜**（文字版 4.2：匿名玩家不能上排行榜）。"""
        await make_user("registered_player")

        # 匿名玩家：username 为 NULL
        anonymous = User(username=None, password_hash=None, balance=Decimal("888888"))
        session.add(anonymous)
        await session.commit()

        body = (await client.get("/api/leaderboard/balance")).json()
        assert body["count"] == 1
        assert body["items"][0]["display_name"] == "registered_player"

    async def test_director_me_returns_none(self, client, session):
        """导演查看排行榜时 me 为 null（因为不上榜）。"""
        director = User(
            username="dir_me",
            password_hash=hash_password(VALID_PASSWORD),
            role=UserRole.DIRECTOR,
        )
        session.add(director)
        await session.commit()

        login = await client.post(
            "/api/auth/login", json={"username": "dir_me", "password": VALID_PASSWORD}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        body = (await client.get("/api/leaderboard/balance", headers=headers)).json()
        assert body["me"] is None

    async def test_profit_leaderboard_uses_realized_pnl(self, client, make_user):
        """盈利榜按已实现盈亏排序：盈利者排第一。"""
        _winner, headers_winner = await make_user("winner")
        _loser, headers_loser = await make_user("loser")

        market.set_price_local("MAT", MAT_PRICE)

        # winner：买入后价格上涨再平仓 → 正收益
        opened = await _open_position(client, headers_winner)
        market.set_price_local("MAT", "8.50")
        await client.post(
            "/api/trade/close", json={"position_id": opened["position_id"]}, headers=headers_winner
        )

        # loser：买入后价格下跌再平仓 → 负收益
        market.set_price_local("MAT", "8.10")
        opened_loser = await _open_position(client, headers_loser)
        market.set_price_local("MAT", "7.80")
        await client.post(
            "/api/trade/close",
            json={"position_id": opened_loser["position_id"]},
            headers=headers_loser,
        )

        body = (await client.get("/api/leaderboard/profit")).json()
        assert body["scope"] == "profit"
        assert body["items"][0]["display_name"] == "winner"
        # winner 净收益 = 40 − 0.085 = 39.915
        assert body["items"][0]["value"] == 39.915
        # loser 为负
        assert body["items"][-1]["value"] < 0

    async def test_profit_leaderboard_me_rank(self, client, make_user):
        """盈利榜的 me 字段给出自己的数值与名次。"""
        _user, headers = await make_user("profit_me")

        body = (await client.get("/api/leaderboard/profit", headers=headers)).json()
        assert body["me"] is not None
        assert body["me"]["value"] == 0.0   # 没有结算记录 → 盈利 0
        assert body["me"]["rank"] >= 1

    async def test_leaderboard_limit_clamped(self, client):
        """limit 超上限 → 422（FastAPI Query 的 le 校验）。"""
        resp = await client.get("/api/leaderboard/balance?limit=9999")
        assert resp.status_code == 422

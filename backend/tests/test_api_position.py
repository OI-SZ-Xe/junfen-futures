# 文件路径: backend/tests/test_api_position.py
# 用途: 持仓路由（api/position.py）的接口测试 —— 重点是**当前价的「行情域」口径**。
#
# 本文件守护什么（这就是它存在的理由）
# ------------------------------------------------------------------
#   Mode B/C 的行情是**每个频道独立**的（导演控自己频道的价），
#   而账户里可能同时存在 Mode A 的仓（channel_id = NULL）与频道仓。
#
#   `/api/position/list` 的响应里有**两处**用到当前价：
#     · 明细：items[i].current_price / unrealized_pnl（由本路由取价后传入）
#     · 汇总：total_unrealized_pnl / account_equity / margin_ratio
#       （走 services.position.unrealized_pnl —— 它**带了 channel_id**）
#   旧实现里明细用的是 `market.get_all_prices()`（不传 channel_id = Mode A 全局价），
#   于是**同一个响应内两处口径不一致**：明细按全局价、汇总按频道价。
#   它不会报错，只会让频道玩家的持仓行显示一个与合计对不上的数
#   —— 属于 docs/09 那类静默失效，只能用测试钉死。
#
# 测试策略
# ------------------------------------------------------------------
#   · 全部通过 REST 接口打真实路由（httpx.AsyncClient + ASGITransport）
#   · 数据库：内存 SQLite（见 conftest）；行情：直接注入内存镜像（无需 Redis）
#   · 持仓用**直接写库**的方式构造：本文件测的是「读接口怎么取价」，
#     走下单接口反而会把注意力引到撮合上（下单路径已有 test_api_trade.py 覆盖）
#   · 频道用真实接口创建（保证 channel_id 是一个真实的频道 ID）
#
# 手算数值（MAT：全局价 8.00、频道价 8.50；数量 10、杠杆 10 → 保证金 = 8.00）
#   频道仓浮盈 = (8.50 − 8.00) × 10 = +5.00
#   权益（净值）= 可用余额 100000 + 占用保证金 8.00 + 浮盈 5.00 = 100013.00
#   保证金率     = (100013.00 − 8.00) ÷ 8.00 = 12500.625

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio

from app.core.security import hash_password
from app.models.base import PositionSide, PositionStatus, UserRole
from app.models.position import Position
from app.models.user import User
from app.services import market
from app.services.position import set_current_price

PASSWORD = "pass123456"

# 测试用行情（设计文档 5.1：数学初始价 8.10；这里用 8.00 / 8.50 便于心算）
GLOBAL_PRICE = "8.00"
CHANNEL_PRICE = "8.50"


# ===========================================================================
# 夹具
# ===========================================================================
async def _login(client, username: str, password: str = PASSWORD) -> dict:  # noqa: ANN001
    """登录并返回带令牌的请求头。"""
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def make_trader(client, make_user):  # noqa: ANN001
    """注册一个普通玩家，返回 (user_id, headers)。"""

    async def _make(username: str = "pos_player") -> tuple[int, dict]:
        user, headers = await make_user(username, PASSWORD)
        return int(user["id"]), headers

    return _make


@pytest_asyncio.fixture
async def make_channel(client, session):  # noqa: ANN001
    """建一个频道，返回 channel_id。

    导演账号直接写库（系统不提供「注册成导演」的公开接口，这是有意设计），
    但令牌走真实登录接口，因此创建频道的请求仍然是完整鉴权链路。
    """

    async def _make(name: str = "一班", mode: str = "C", director_name: str = "pos_dir") -> int:
        director = User(
            username=director_name,
            password_hash=hash_password(PASSWORD),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(director)
        await session.flush()
        await session.commit()
        headers = await _login(client, director_name)

        resp = await client.post(
            "/api/channel/create", json={"name": name, "mode": mode}, headers=headers
        )
        assert resp.status_code == 201, f"创建频道失败: {resp.status_code} {resp.text}"
        return int(resp.json()["id"])

    return _make


@pytest_asyncio.fixture
async def add_position(session):  # noqa: ANN001
    """直接写一笔持仓（见文件头的「测试策略」第 3 条）。"""

    async def _add(
        user_id: int,
        *,
        symbol: str = "MAT",
        channel_id: int | None = None,
        side: PositionSide = PositionSide.LONG,
        quantity: str = "10",
        entry_price: str = GLOBAL_PRICE,
        leverage: int = 10,
        margin: str | None = None,
    ) -> int:
        position = Position(
            user_id=user_id,
            channel_id=channel_id,
            symbol=symbol,
            side=side,
            quantity=Decimal(quantity),
            entry_price=Decimal(entry_price),
            leverage=leverage,
            # 保证金 = 价格 × 数量 ÷ 杠杆（设计文档 8.1）；默认按 10 倍算好代入
            margin=Decimal(margin) if margin is not None else Decimal("8.00"),
            status=PositionStatus.OPEN,
        )
        session.add(position)
        await session.flush()
        await session.commit()
        return int(position.id)

    return _add


# ===========================================================================
# 组 1：Mode A（回归 —— 改动前行为必须完全不变）
# ===========================================================================
class TestModeAPrices:
    """Mode A 持仓（channel_id 为 NULL）用全局行情。"""

    async def test_mode_a_uses_global_price(self, client, make_trader, add_position):
        """全局价 7.50 → 明细按全局价算浮盈。"""
        uid, headers = await make_trader("mode_a_holder")
        await add_position(uid)  # 多单 10 手，开仓价 8.00

        set_current_price("MAT", "7.50")
        market.clear_channel_prices()  # 确保没有任何频道价干扰（进程级状态）

        body = (await client.get("/api/position/list", headers=headers)).json()
        item = body["items"][0]

        assert item["channel_id"] is None
        assert item["current_price"] == 7.50
        # (7.50 − 8.00) × 10 = −5.00
        assert item["unrealized_pnl"] == -5.0
        # 汇总与明细必须同源（这正是本文件要守护的不变式）
        assert body["total_unrealized_pnl"] == -5.0
        assert body["total_margin"] == 8.0
        # 权益 = 100000 + 8 + (−5) = 100003
        assert body["account_equity"] == 100003.0


# ===========================================================================
# 组 2：频道（Mode B / C）
# ===========================================================================
class TestChannelPrices:
    """频道持仓必须用**它自己频道**的行情。"""

    async def test_channel_position_uses_channel_price(
        self, client, make_trader, make_channel, add_position
    ):
        """★ 核心回归：全局 8.00、频道 8.50 → 明细必须取 8.50。"""
        uid, headers = await make_trader("channel_holder")
        channel_id = await make_channel()
        await add_position(uid, channel_id=channel_id)

        set_current_price("MAT", GLOBAL_PRICE)          # Mode A 的价
        market.set_channel_prices_local(channel_id, {"MAT": CHANNEL_PRICE})  # 频道的价

        body = (await client.get("/api/position/list", headers=headers)).json()
        item = body["items"][0]

        assert item["channel_id"] == channel_id
        assert item["current_price"] == 8.50, "频道仓必须用频道价，而不是 Mode A 的全局价"
        # (8.50 − 8.00) × 10 = +5.00
        assert item["unrealized_pnl"] == 5.0
        assert body["total_unrealized_pnl"] == 5.0, "★ 汇总与明细必须同一口径"
        assert body["total_margin"] == 8.0
        assert body["account_equity"] == 100013.0

    async def test_single_position_detail_uses_channel_price(
        self, client, make_trader, make_channel, add_position
    ):
        """单笔详情接口同样按频道取价（两个出口不能一个对一个错）。"""
        uid, headers = await make_trader("channel_detail")
        channel_id = await make_channel(name="二班", director_name="pos_dir_2")
        position_id = await add_position(uid, channel_id=channel_id)

        set_current_price("MAT", GLOBAL_PRICE)
        market.set_channel_prices_local(channel_id, {"MAT": CHANNEL_PRICE})

        body = (
            await client.get(f"/api/position/{position_id}", headers=headers)
        ).json()

        assert body["current_price"] == 8.50
        assert body["unrealized_pnl"] == 5.0

    async def test_mixed_domains_each_use_own_price(
        self, client, make_trader, make_channel, add_position
    ):
        """★ 混合持仓：Mode A 的仓用全局价、频道仓用频道价，互不串味。

        这是最容易写错的一种情形 —— 用「一张价表套所有仓」时，
        必然有一半的仓是错的（而且两半都对不上合计）。

        手算（两笔都是 MAT 多单 10 手、开仓价 8.00、保证金 8.00）：
          全局 7.50 → Mode A 仓浮盈 = (7.50 − 8.00) × 10 = −5.00
          频道 9.00 → 频道仓浮盈   = (9.00 − 8.00) × 10 = +10.00
          合计浮盈 = +5.00；合计保证金 = 16.00
          权益 = 100000 + 16 + 5 = 100021.00
        """
        uid, headers = await make_trader("mixed_holder")
        channel_id = await make_channel(name="三班", director_name="pos_dir_3")
        await add_position(uid, channel_id=None)          # Mode A 的仓
        await add_position(uid, channel_id=channel_id)    # 频道的仓

        set_current_price("MAT", "7.50")
        market.set_channel_prices_local(channel_id, {"MAT": "9.00"})

        body = (await client.get("/api/position/list", headers=headers)).json()
        items = body["items"]
        assert len(items) == 2

        by_scope = {item["channel_id"]: item for item in items}
        mode_a = by_scope[None]
        channel = by_scope[channel_id]

        assert mode_a["current_price"] == 7.50
        assert mode_a["unrealized_pnl"] == -5.0
        assert channel["current_price"] == 9.00
        assert channel["unrealized_pnl"] == 10.0

        assert body["total_unrealized_pnl"] == 5.0
        assert body["total_margin"] == 16.0
        assert body["account_equity"] == 100021.0
        # 保证金率 = (权益 − 保证金) ÷ 保证金 = (100021 − 16) ÷ 16
        assert body["margin_ratio"] == pytest.approx((100021.0 - 16.0) / 16.0)

    async def test_channel_position_without_channel_price_falls_back_to_global(
        self, client, make_trader, make_channel, add_position
    ):
        """频道还没设过价 → 回退全局价（与 market.get_current_price 的回退规则一致）。

        为什么这条值得测：回退规则写错的话，频道刚开、导演还没改价时，
        玩家会看到一堆「初始价」而不是与全局一致的行情 —— 看起来像行情坏了。
        """
        uid, headers = await make_trader("fallback_holder")
        channel_id = await make_channel(name="四班", director_name="pos_dir_4")
        await add_position(uid, channel_id=channel_id)

        set_current_price("MAT", "8.30")
        market.clear_channel_prices(channel_id)  # 该频道没有任何价位

        body = (await client.get("/api/position/list", headers=headers)).json()
        assert body["items"][0]["current_price"] == 8.30
        assert body["items"][0]["unrealized_pnl"] == pytest.approx((8.30 - 8.00) * 10)

    async def test_closed_positions_are_not_listed(
        self, client, make_trader, session
    ):
        """已平仓的仓不参与列表与汇总（它已不占保证金、也没有浮盈）。"""
        uid, headers = await make_trader("closed_only")

        session.add(
            Position(
                user_id=uid,
                channel_id=None,
                symbol="MAT",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("8.00"),
                leverage=10,
                margin=Decimal("8.00"),
                status=PositionStatus.CLOSED,
            )
        )
        await session.commit()
        set_current_price("MAT", "9.00")

        body = (await client.get("/api/position/list", headers=headers)).json()
        assert body["count"] == 0
        assert body["total_margin"] == 0.0
        assert body["total_unrealized_pnl"] == 0.0
        # 无持仓 → 保证金率为 null（后端把 Infinity 转成 null，前端据此显示「无持仓」）
        assert body["margin_ratio"] is None

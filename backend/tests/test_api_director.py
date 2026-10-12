# 文件路径: backend/tests/test_api_director.py
# 用途: 导演控制台接口测试 —— 改价 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态 / 踢人 / 日志。
#
# 测试策略
# ------------------------------------------------------------------
#   全部走 **REST 接口**（httpx.AsyncClient + ASGITransport），内存 SQLite，无需真实服务器。
#   导演账号直接写库创建 + 真实登录换令牌（系统没有「注册成导演」的公开接口）。
#
# 【本文件的重点：权限与隔离】
#   导演是互相隔离的租户。最严重的 bug 不是「功能不对」，而是
#   「A 导演能改 B 导演频道的价」「玩家能强平别人」这类越权。
#   因此每个接口组都至少有一条**越权用例**：
#     · 非导演（玩家）→ 403
#     · 别的频道的导演 → 403
#     · super_director → 放行
#
# 【本文件的第二个重点：敏感操作的二次验证】
#   强平 / 改资金必须再输一次密码。用例覆盖：
#     正确密码 → 生效；错误密码 → 403 且**状态完全没变**（这条最关键，
#     只断言 403 不够 —— 万一实现是「先改钱再验密码」呢）。
#
# 【频道价格与全局价格是两套】
#   本文件多次验证「导演改的价只影响本频道，Mode A 全局行情不受影响」。
#   这是最容易写错、也最难事后发现的一类 bug。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  权限矩阵
#   组 2  改价
#   组 3  触发事件
#   组 4  插针（含「插针受害者」成就）
#   组 5  强平（含二次验证 + 导演强平成就）
#   组 6  改资金（含二次验证）
#   组 7  公告
#   组 8  频道状态切换（start/pause/resume/end）
#   组 9  踢人（WS 广播对接）
#   组 10 导演日志
#   组 11 频道价格与全局行情隔离
#   组 12 频道当前价 GET /prices（本步新增的只读出口，见组 12 说明）

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.security import hash_password
from app.models.base import (
    ChannelStatus,
    PositionSide,
    PositionStatus,
    UserRole,
)
from app.models.achievement import Achievement, UserAchievement
from app.models.channel import Channel, ChannelAccount, ChannelMember
from app.models.director_log import DirectorLog
from app.models.position import Position
from app.models.user import User
# ★ 钱包抽象层：导演端“改资金”现在改的是**频道钱包**（A209），
#   断言必须走同一个抽象层去读，不能直接读 user.balance。
from app.services.wallet import get_balance as get_wallet_balance
from app.services import channel_engine, market
from app.services.position import set_current_price

PASSWORD = "pass123456"


# ===========================================================================
# 夹具
# ===========================================================================
async def _login(client, username: str, password: str = PASSWORD) -> dict:  # noqa: ANN001
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def make_director(session, client):  # noqa: ANN001
    """创建导演并返回 (user_id, headers)。"""

    async def _make(username: str = "dir") -> tuple[int, dict]:
        director = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(director)
        await session.flush()
        await session.commit()
        return director.id, await _login(client, username)

    return _make


@pytest_asyncio.fixture
async def make_super_director(session, client):  # noqa: ANN001
    """创建超级导演并返回 (user_id, headers)。"""

    async def _make(username: str = "superdir") -> tuple[int, dict]:
        user = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.SUPER_DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        return user.id, await _login(client, username)

    return _make


@pytest_asyncio.fixture
async def channel_env(client, session, make_director, make_user):  # noqa: ANN001
    """建一个 Mode C 频道 + 一个已加入的玩家。

    :return: dict(channel_id, director_headers, player_id, player_headers, invite_code)
    """

    async def _make(
        *,
        mode: str = "C",
        director_name: str = "dir",
        player_name: str = "player",
        start: bool = True,
    ) -> dict:
        _director_id, director_headers = await make_director(director_name)

        resp = await client.post(
            "/api/channel/create",
            json={"name": "测试班", "mode": mode},
            headers=director_headers,
        )
        assert resp.status_code == 201, resp.text
        channel_payload = resp.json()
        cid = channel_payload["id"]

        player, player_headers = await make_user(player_name, PASSWORD)
        join = await client.post(
            "/api/channel/join",
            json={"invite_code": channel_payload["invite_code"]},
            headers=player_headers,
        )
        assert join.status_code == 200, join.text

        if start:
            started = await client.post(
                "/api/director/start", json={"channel_id": cid}, headers=director_headers
            )
            assert started.status_code == 200, started.text

        return {
            "channel_id": cid,
            "invite_code": channel_payload["invite_code"],
            "director_headers": director_headers,
            "player_id": int(player["id"]),
            "player_headers": player_headers,
        }

    return _make


async def _add_position(
    session,  # noqa: ANN001
    *,
    user_id: int,
    channel_id: int | None,
    symbol: str = "MAT",
    side: PositionSide = PositionSide.LONG,
    quantity: str = "10",
    entry_price: str = "8.00",
    leverage: int = 10,
    margin: str = "8.00",
) -> Position:
    """直接落一条未平仓持仓（免去走下单接口的前置条件）。"""
    position = Position(
        user_id=user_id,
        channel_id=channel_id,
        symbol=symbol,
        side=side,
        quantity=Decimal(quantity),
        entry_price=Decimal(entry_price),
        leverage=leverage,
        margin=Decimal(margin),
        status=PositionStatus.OPEN,
    )
    session.add(position)
    await session.flush()
    await session.commit()
    return position


async def _seed_achievements(session) -> None:  # noqa: ANN001
    """灌入成就定义（否则成就判定会因「未灌库」而静默跳过）。"""
    from app.constants import ACHIEVEMENTS

    for spec in ACHIEVEMENTS:
        session.add(
            Achievement(
                code=spec.code,
                name=spec.name,
                description=spec.description,
                trigger=dict(spec.trigger),
                hidden=spec.hidden,
            )
        )
    await session.flush()
    await session.commit()


async def _unlocked_codes(session, user_id: int) -> set[str]:  # noqa: ANN001
    rows = (
        await session.execute(
            select(Achievement.code)
            .join(UserAchievement, UserAchievement.achievement_id == Achievement.id)
            .where(UserAchievement.user_id == user_id)
        )
    ).scalars().all()
    return set(rows)


# ===========================================================================
# 组 1：权限矩阵
# ===========================================================================
class TestPermissionMatrix:
    """验证目标：导演只能操作自己的频道；玩家一律被拒。"""

    @pytest.mark.parametrize(
        "path,body_builder",
        [
            ("/api/director/price", lambda cid: {"channel_id": cid, "symbol": "MAT", "value": 9}),
            ("/api/director/event", lambda cid: {"channel_id": cid, "event_type": "quiz"}),
            ("/api/director/pin", lambda cid: {"channel_id": cid, "symbol": "MAT", "pct": 0.05}),
            ("/api/director/announce", lambda cid: {"channel_id": cid, "content": "hi"}),
            ("/api/director/start", lambda cid: {"channel_id": cid}),
            ("/api/director/pause", lambda cid: {"channel_id": cid}),
            ("/api/director/resume", lambda cid: {"channel_id": cid}),
            ("/api/director/end", lambda cid: {"channel_id": cid}),
            (
                "/api/director/kick",
                lambda cid: {"channel_id": cid, "user_id": 1},
            ),
        ],
    )
    async def test_player_rejected_403(self, client, channel_env, path, body_builder):
        """★ 玩家调用任意导演接口 → 403。"""
        env = await channel_env()

        resp = await client.post(
            path, json=body_builder(env["channel_id"]), headers=env["player_headers"]
        )

        assert resp.status_code == 403, f"{path} 应 403，实际 {resp.status_code}: {resp.text}"
        assert resp.json()["code"] == "FORBIDDEN"

    async def test_other_director_rejected_403(self, client, channel_env, make_director):
        """★ 别的频道的导演 → 403（导演之间互相隔离）。"""
        env = await channel_env(director_name="owner_d")

        _intruder_id, intruder_headers = await make_director("intruder_d")
        resp = await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "value": 9},
            headers=intruder_headers,
        )

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "FORBIDDEN"

    async def test_super_director_allowed(self, client, channel_env, make_super_director):
        """★ 超级导演可操作任意频道。"""
        env = await channel_env()
        _super_id, super_headers = await make_super_director("boss")

        resp = await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "value": 9},
            headers=super_headers,
        )

        assert resp.status_code == 200, resp.text

    async def test_anonymous_rejected_401(self, client, channel_env):
        """未登录 → 401。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "value": 9},
        )
        assert resp.status_code == 401, resp.text

    async def test_missing_channel_404(self, client, make_director):
        """频道不存在 → 404。"""
        _uid, headers = await make_director("no_ch_dir")
        resp = await client.post(
            "/api/director/price",
            json={"channel_id": 999999, "symbol": "MAT", "value": 9},
            headers=headers,
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "CHANNEL_NOT_FOUND"


# ===========================================================================
# 组 2：改价
# ===========================================================================
class TestSetPrice:
    """验证目标：改价写入频道行情、广播、写日志；非法输入被拒。"""

    async def test_set_price_success(self, client, channel_env):
        """改价成功：返回旧价与新价，且频道行情已更新。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/price",
            json={"channel_id": cid, "symbol": "MAT", "value": 3.5},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["symbol"] == "MAT"
        assert Decimal(str(data["old_price"])) == Decimal("8.10"), "初始价应来自引擎"
        assert Decimal(str(data["new_price"])) == Decimal("3.5")
        assert data["delivered"] == 0, "没有 WebSocket 连接时投递数为 0"

        assert market.get_channel_price(cid, "MAT") == Decimal("3.5000")
        assert market.get_current_price("MAT", cid) == Decimal("3.5000")

    async def test_symbol_case_insensitive(self, client, channel_env):
        """品种代码小写也能改（schema 统一转大写）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "mat", "value": 9},
            headers=env["director_headers"],
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["symbol"] == "MAT"

    async def test_unknown_symbol_404(self, client, channel_env):
        """未知品种 → 404。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "NOPE", "value": 9},
            headers=env["director_headers"],
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "SYMBOL_NOT_FOUND"

    async def test_non_positive_price_422(self, client, channel_env):
        """价格必须为正（schema 层拦住）。"""
        env = await channel_env()
        for bad in (0, -1):
            resp = await client.post(
                "/api/director/price",
                json={"channel_id": env["channel_id"], "symbol": "MAT", "value": bad},
                headers=env["director_headers"],
            )
            assert resp.status_code == 422, resp.text

    async def test_writes_director_log(self, client, channel_env, session):
        """★ 改价写 director_logs（含 IP 字段，测试里为 None）。"""
        env = await channel_env()
        await client.post(
            "/api/director/price",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "value": 7},
            headers=env["director_headers"],
        )

        log = (
            await session.execute(
                select(DirectorLog)
                .where(DirectorLog.action == "set_price")
                .order_by(DirectorLog.id.desc())
            )
        ).scalars().first()

        assert log is not None, "应写入导演日志"
        assert log.channel_id == env["channel_id"]
        assert log.detail["symbol"] == "MAT"
        assert log.detail["new"] == 7.0


# ===========================================================================
# 组 3：触发事件
# ===========================================================================
class TestTriggerEvent:
    """验证目标：5 种事件都能触发；幅度可指定或随机；会生成新闻。"""

    @pytest.mark.parametrize("event_type", ["quiz", "monthly", "final", "adaptive", "black_swan"])
    async def test_all_event_types(self, client, channel_env, event_type):
        """★ 5 种事件类型逐个触发。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/event",
            json={"channel_id": env["channel_id"], "event_type": event_type, "magnitude": -0.05},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, f"{event_type}: {resp.text}"
        assert resp.json()["event_type"] == event_type

    async def test_invalid_event_type_422(self, client, channel_env):
        """未知事件类型 → 422（白名单在 schema 层）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/event",
            json={"channel_id": env["channel_id"], "event_type": "earthquake"},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text
        assert "quiz" in resp.text, "错误信息应列出可选值"

    async def test_custom_symbols_and_magnitude(self, client, channel_env):
        """自定义事件：只影响指定品种，幅度按指定值生效。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/event",
            json={
                "channel_id": cid,
                "event_type": "quiz",
                "symbols": ["MAT"],
                "magnitude": -0.10,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["symbols"] == ["MAT"]

        # 其他品种价格不变（只动了 MAT）
        assert market.get_channel_price(cid, "CHN") == Decimal("8.00")

    async def test_random_magnitude_when_omitted(self, client, channel_env):
        """不传幅度 → 按概率分布随机抽取（返回值非空）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/event",
            json={"channel_id": env["channel_id"], "event_type": "quiz"},
            headers=env["director_headers"],
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["magnitude"] is not None

    async def test_news_generated_and_persisted(self, client, channel_env, session):
        """★ 事件会生成新闻：广播 + 落库。"""
        from app.models.news import News

        env = await channel_env()
        resp = await client.post(
            "/api/director/event",
            json={
                "channel_id": env["channel_id"],
                "event_type": "monthly",
                "symbols": ["MAT", "CHN", "PHY"],
                "magnitude": 0.02,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["delivered_news"] == 0, "无连接时投递数为 0"

        rows = (await session.execute(select(News))).scalars().all()
        assert len(rows) >= 1, "应至少落库 1 条新闻"
        assert all(row.channel_id == env["channel_id"] for row in rows)
        assert all(row.content for row in rows)

    async def test_news_contains_no_numbers(self, client, channel_env, session):
        """★ 新闻不暴露具体数字（文字版 5.3 的硬性要求）。"""
        from app.models.news import News

        env = await channel_env()
        for _ in range(5):
            await client.post(
                "/api/director/event",
                json={
                    "channel_id": env["channel_id"],
                    "event_type": "quiz",
                    "symbols": ["MAT", "CHN"],
                    "magnitude": 0.01,
                },
                headers=env["director_headers"],
            )

        rows = (await session.execute(select(News))).scalars().all()
        assert rows, "应有新闻"
        for row in rows:
            assert not any(ch.isdigit() for ch in row.content), f"新闻含数字：{row.content}"

    async def test_empty_symbols_list_422(self, client, channel_env):
        """空 symbols 列表 → 422（不传表示全部，但传空列表是搞错了）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/event",
            json={"channel_id": env["channel_id"], "event_type": "quiz", "symbols": []},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text


# ===========================================================================
# 组 4：插针
# ===========================================================================
class TestManualPin:
    """验证目标：插针改变频道价、shift_path 生效、可对全部品种、触发成就。"""

    async def test_pin_down(self, client, channel_env):
        """向下插针：价格按比例下降。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": cid, "symbol": "MAT", "pct": -0.10},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        # 8.10 × (1 − 0.10) = 7.29
        assert market.get_channel_price(cid, "MAT") == Decimal("7.29")

    async def test_pin_up(self, client, channel_env):
        """向上插针。"""
        env = await channel_env()
        cid = env["channel_id"]

        await client.post(
            "/api/director/pin",
            json={"channel_id": cid, "symbol": "MAT", "pct": 0.20},
            headers=env["director_headers"],
        )

        # 8.10 × 1.20 = 9.72
        assert market.get_channel_price(cid, "MAT") == Decimal("9.72")

    async def test_pin_all_symbols(self, client, channel_env):
        """symbol 不传 → 对全部品种插针。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": cid, "pct": -0.05},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["detail"]["symbol"] == "*"

        # 每个品种都跌了 5%（价格统一量化到 4 位小数）
        assert market.get_channel_price(cid, "MAT") == Decimal("7.6950")  # 8.10 × 0.95
        assert market.get_channel_price(cid, "PE") == Decimal("4.6550")   # 4.90 × 0.95

    async def test_zero_pct_rejected(self, client, channel_env):
        """幅度为 0 → 422（没有意义）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "pct": 0},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text

    async def test_over_100_pct_rejected(self, client, channel_env):
        """★ |幅度| > 100% → 422（避免把价格变成非正数 / 导演手滑输入 50）。"""
        env = await channel_env()
        for bad in (1.5, -1.0, -2.0, 50):
            resp = await client.post(
                "/api/director/pin",
                json={"channel_id": env["channel_id"], "symbol": "MAT", "pct": bad},
                headers=env["director_headers"],
            )
            assert resp.status_code == 422, f"pct={bad} 应被拒：{resp.text}"

    async def test_shift_path_flag_recorded(self, client, channel_env):
        """shift_path 会写进日志（决策 #2 的默认值 True）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "pct": 0.05},
            headers=env["director_headers"],
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["detail"]["shift_path"] is True

    async def test_pin_generates_news(self, client, channel_env, session):
        """★ 插针会生成一条新闻并落库（文字版 5.5）。"""
        from app.models.news import News

        env = await channel_env()
        await client.post(
            "/api/director/pin",
            json={"channel_id": env["channel_id"], "symbol": "PHY", "pct": -0.08},
            headers=env["director_headers"],
        )

        rows = (await session.execute(select(News))).scalars().all()
        assert len(rows) == 1
        assert rows[0].symbol == "PHY"

    async def test_pin_liquidates_and_unlocks_achievement(
        self, client, channel_env, session
    ):
        """★★ 插针把人打爆 → 解锁「插针受害者」（insert_liquidation）。

        这是 P19 里「等着有人喂数据」那部分成就的唯一数据来源，
        因此必须验证到底：不只是「返回 200」，而是「成就真的解锁了」。
        """
        env = await channel_env()
        cid = env["channel_id"]
        await _seed_achievements(session)

        # 玩家开一个会被打爆的多头仓：
        # 高杠杆 + 大数量，保证金很小 → 小幅下跌就击穿
        await _add_position(
            session,
            user_id=env["player_id"],
            channel_id=cid,
            symbol="MAT",
            side=PositionSide.LONG,
            quantity="100000",
            entry_price="8.00",
            leverage=500,
            margin="1600",
        )
        market.set_channel_prices_local(cid, {"MAT": "8.00"})

        # 砸低 20%
        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": cid, "symbol": "MAT", "pct": -0.20},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        victims = resp.json()["detail"]["liquidated_user_ids"]
        assert env["player_id"] in victims, f"应有人被击穿，实际 {victims}"

        codes = await _unlocked_codes(session, env["player_id"])
        assert "insert_victim" in codes, f"应解锁「插针受害者」，实际 {sorted(codes)}"

    async def test_pin_without_positions_no_victims(self, client, channel_env, session):
        """没持仓的频道插针不会击穿任何人。"""
        env = await channel_env()
        await _seed_achievements(session)

        resp = await client.post(
            "/api/director/pin",
            json={"channel_id": env["channel_id"], "symbol": "MAT", "pct": -0.50},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["detail"]["liquidated_user_ids"] == []


# ===========================================================================
# 组 5：强平（敏感操作）
# ===========================================================================
class TestForceLiquidate:
    """验证目标：二次验证有效、强平生效、越权被拒、写日志与成就。"""

    async def test_liquidate_requires_password(self, client, channel_env):
        """★ 缺 confirm_password → 422（schema 必填）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/liquidate",
            json={"channel_id": env["channel_id"], "user_id": env["player_id"]},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text

    async def test_liquidate_wrong_password_403_and_no_change(
        self, client, channel_env, session
    ):
        """★★ 错误密码 → 403，且**持仓与余额完全不变**。

        只断言 403 不够：万一实现是「先平仓再验密码」，403 也会返回，
        但玩家已经被平了 —— 这类 bug 只在真跑时才暴露。
        """
        env = await channel_env()
        await _add_position(
            session, user_id=env["player_id"], channel_id=env["channel_id"]
        )

        player = await session.get(User, env["player_id"])
        balance_before = player.balance

        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "confirm_password": "definitely-wrong",
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 403, resp.text
        assert "密码" in resp.json()["message"]

        positions = (
            await session.execute(
                select(Position).where(Position.user_id == env["player_id"])
            )
        ).scalars().all()
        assert all(item.is_open for item in positions), "★ 验证失败时持仓必须原封不动"

        await session.refresh(player)
        assert player.balance == balance_before, "★ 验证失败时余额必须原封不动"

    async def test_liquidate_success(self, client, channel_env, session):
        """正确密码 → 强平生效：持仓平掉、余额变化、去向判定返回。"""
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(
            session,
            user_id=env["player_id"],
            channel_id=cid,
            quantity="10",
            entry_price="8.00",
            leverage=10,
            margin="8.00",
        )
        market.set_channel_prices_local(cid, {"MAT": "8.50"})

        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": cid,
                "user_id": env["player_id"],
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["closed_count"] == 1
        # 平仓价 8.50（频道价）：pnl = (8.50−8.00)×10 = 5.00
        assert Decimal(str(data["total_pnl"])) == Decimal("5.00")
        # 余额 = 100000 + 5.00 − 0.0085 + 8.00
        assert Decimal(str(data["balance_after"])) == Decimal("100012.9915")
        # ★ 频道内强平**不判去向**（用户拍板：结局只属 Mode A 主线，D2/A157）。
        #   旧断言 `in ("buji", "stay")` 是改造前的行为（那时不分局）。
        #   断言意图保留（要证明的是“**不该上天台**”）——None 比 buji/stay 更强：
        #   频道域根本不会产生任何去向。
        assert data["action_code"] is None, "频道内强平不判去向（绝不上天台）"
        assert data["action_label"] is None

        positions = (
            await session.execute(
                select(Position).where(Position.user_id == env["player_id"])
            )
        ).scalars().all()
        assert all(not item.is_open for item in positions)

    async def test_liquidate_no_positions_ok(self, client, channel_env):
        """没有持仓时强平：返回成功但平仓数为 0（导演确实点了按钮，要留痕）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["closed_count"] == 0

    async def test_liquidate_non_member_400(self, client, channel_env, session, make_user):
        """目标玩家不在频道内 → 400。"""
        env = await channel_env()
        outsider, _outsider_headers = await make_user("outsider_x", PASSWORD)

        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": env["channel_id"],
                "user_id": int(outsider["id"]),
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 400, resp.text
        assert "不在频道" in resp.json()["message"]

    async def test_liquidate_missing_user_404(self, client, channel_env):
        """目标玩家不存在 → 404。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": env["channel_id"],
                "user_id": 999999,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )
        # 先经过「是否频道成员」校验 → 400；若实现顺序不同则为 404。
        # 这里断言「明确拒绝」即可，不锁死具体码以免与实现顺序耦合。
        assert resp.status_code in (400, 404), resp.text

    async def test_liquidate_only_touches_this_channel(self, client, channel_env, session):
        """★ 只平本频道的仓，别的频道的仓不动。"""
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(session, user_id=env["player_id"], channel_id=cid)
        await _add_position(session, user_id=env["player_id"], channel_id=None)

        resp = await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": cid,
                "user_id": env["player_id"],
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.json()["closed_count"] == 1

        others = (
            await session.execute(
                select(Position).where(
                    Position.user_id == env["player_id"], Position.channel_id.is_(None)
                )
            )
        ).scalars().all()
        assert others and others[0].is_open, "别的频道的仓不该被动"

    async def test_liquidate_writes_log_with_user_id(self, client, channel_env, session):
        """★ 强平日志必须带 user_id —— 成就「被导演强平 N 次」靠它统计。"""
        env = await channel_env()

        await client.post(
            "/api/director/liquidate",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        log = (
            await session.execute(
                select(DirectorLog)
                .where(DirectorLog.action == "liquidate")
                .order_by(DirectorLog.id.desc())
            )
        ).scalars().first()

        assert log is not None
        assert log.detail["user_id"] == env["player_id"]

    async def test_director_liquidate_achievement(self, client, channel_env, session):
        """★★ 被导演强平 3 次 → 解锁「导演亲儿子」（director_son）。

        验证的是「计数器从 director_logs 里读」这条链路真的通：
        连续强平 3 次，第 3 次应解锁。
        """
        env = await channel_env()
        cid = env["channel_id"]
        await _seed_achievements(session)

        # ★ 每次都先造一个持仓再强平。
        #   原因：成就统计会过滤「closed_count = 0 的空操作」——
        #   导演连点 3 次空强平不应该刷出成就（这是本用例抓出来的真实缺陷）。
        for _ in range(3):
            await _add_position(session, user_id=env["player_id"], channel_id=cid)
            resp = await client.post(
                "/api/director/liquidate",
                json={
                    "channel_id": cid,
                    "user_id": env["player_id"],
                    "confirm_password": PASSWORD,
                },
                headers=env["director_headers"],
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["closed_count"] == 1, "每次都应有 1 笔被平"

        codes = await _unlocked_codes(session, env["player_id"])
        assert "director_son" in codes, f"强平 3 次应解锁「导演亲儿子」，实际 {sorted(codes)}"
        assert "director_abandoned" not in codes, "3 次还不够 10 次"

    async def test_empty_liquidations_do_not_count_toward_achievement(
        self, client, channel_env, session
    ):
        """★★ 空强平（没有持仓可平）**不**计入「被导演强平次数」。

        这是实现中发现的真实缺陷：导演连点 3 次「强平」而玩家没有持仓时，
        旧实现会因为每次都写一条 director_logs 而凑够 3 次，刷出「导演亲儿子」。
        现在统计会过滤掉 closed_count = 0 的记录。
        """
        env = await channel_env()
        await _seed_achievements(session)

        for _ in range(5):
            resp = await client.post(
                "/api/director/liquidate",
                json={
                    "channel_id": env["channel_id"],
                    "user_id": env["player_id"],
                    "confirm_password": PASSWORD,
                },
                headers=env["director_headers"],
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["closed_count"] == 0

        codes = await _unlocked_codes(session, env["player_id"])
        assert "director_son" not in codes, (
            f"★ 空强平不该凑数解锁成就，实际解锁了 {sorted(codes)}"
        )


# ===========================================================================
# 组 6：改资金（敏感操作）
# ===========================================================================
class TestAdjustBalance:
    """验证目标：二次验证、加/减钱、幂等边界、日志与成就。"""

    async def test_requires_password(self, client, channel_env):
        """缺 confirm_password → 422。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/balance",
            json={"channel_id": env["channel_id"], "user_id": env["player_id"], "amount": 1000},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text

    async def test_wrong_password_no_change(self, client, channel_env, session):
        """★★ 错误密码 → 403 且余额不变。

        ★ 断言目标改为**频道钱包**（A209）：导演“改资金”改的是
          `channel_accounts.balance`（本频道），不是大厅。
          同时**额外断言大厅余额也没被动** —— 那是本项要修的 bug 的正向证据。
        """
        env = await channel_env()
        cid = env["channel_id"]
        player = await session.get(User, env["player_id"])
        before_channel = await get_wallet_balance(session, player, cid)
        before_lobby = player.balance

        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": 50000,
                "confirm_password": "nope",
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 403, resp.text
        session.expire_all()
        # ⚠️ expire_all() 后必须重取 ORM 对象：否则访问属性会触发惰性刷新，
        #    在异步会话下直接抛 MissingGreenlet（同类问题见 test_channel_account）
        player = await session.get(User, env["player_id"])
        assert await get_wallet_balance(session, player, cid) == before_channel, (
            "★ 验证失败时频道钱包余额必须原封不动"
        )
        assert player.balance == before_lobby, "★ 验证失败时大厅余额也必须原封不动"

    async def test_add_balance(self, client, channel_env, session):
        """加钱生效 —— ★ 加进的是**频道钱包**，大厅余额一行不动（A209）。

        ★ 数值预期不变（100000 → 150000）：因为加入频道时发放的初始资金
          正好是 100000（频道未指定 initial_fund → settings.INITIAL_BALANCE）。
          变的是**这笔钱落在哪个钱包**。
        """
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": 50000,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert Decimal(str(data["balance_before"])) == Decimal("100000")
        assert Decimal(str(data["balance_after"])) == Decimal("150000")

        session.expire_all()
        player = await session.get(User, env["player_id"])
        # ★★ 核心断言：钱进了**频道钱包**
        assert await get_wallet_balance(session, player, cid) == Decimal("150000.0000")
        # ★★ 且大厅余额**一分未动**（旧实现会把它也改成 150000 —— 那就是本项要修的 bug）
        assert player.balance == Decimal("100000.0000"), (
            "导演在频道里加钱不该改大厅余额（A209）"
        )

    async def test_subtract_balance(self, client, channel_env, session):
        """扣钱生效（负数金额）—— ★ 同样扣的是频道钱包。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": -30000,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert Decimal(str(resp.json()["balance_after"])) == Decimal("70000")

        session.expire_all()
        player = await session.get(User, env["player_id"])
        assert await get_wallet_balance(session, player, cid) == Decimal("70000.0000")
        assert player.balance == Decimal("100000.0000"), "★ 大厅余额不该被扣"

    async def test_zero_amount_rejected(self, client, channel_env):
        """金额为 0 → 400。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": 0,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )
        assert resp.status_code == 400, resp.text

    async def test_writes_both_logs(self, client, channel_env, session):
        """★ 同时写 director_logs（谁干的）与 audit_logs（资产流水）。"""
        from app.models.audit import AuditLog

        env = await channel_env()
        await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": 1234,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        director_log = (
            await session.execute(
                select(DirectorLog).where(DirectorLog.action == "balance")
            )
        ).scalars().first()
        audit_log = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "director_balance")
            )
        ).scalars().first()

        assert director_log is not None, "应写导演日志"
        assert audit_log is not None, "应写审计日志"
        assert audit_log.user_id == env["player_id"]

    async def test_password_not_logged(self, client, channel_env, session):
        """★★ 密码**绝不能**出现在日志里（日志会被导出排查）。"""
        env = await channel_env()
        await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": 100,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        logs = (await session.execute(select(DirectorLog))).scalars().all()
        for log in logs:
            payload = str(log.detail or {})
            assert PASSWORD not in payload, "★ 日志里出现了密码"
            assert "confirm_password" not in payload

    async def test_negative_balance_unlocks_achievement(self, client, channel_env, session):
        """★ 把玩家在**频道钱包**里扣成负数 → 解锁「负翁」。

        ★ A209 后余额类成就看的是**频道钱包**（玩家在本频道的处境），
          与强平 / 插针两条路径同一口径。数值预期不变（100000 − 150000 = -50000）。
        """
        env = await channel_env()
        await _seed_achievements(session)

        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "amount": -150000,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert Decimal(str(resp.json()["balance_after"])) == Decimal("-50000")

        codes = await _unlocked_codes(session, env["player_id"])
        assert "first_negative" in codes, f"应解锁「负翁」，实际 {sorted(codes)}"

    async def test_balance_works_for_old_member_without_wallet(
        self, client, channel_env, session
    ):
        """★★ 老成员（没有 channel_accounts 行）也能被改资金 —— 不能报 409。

        ★ 这是真实部署场景，不是假设：
          `channel_accounts` 是「频道资金独立」改造新加的表；
          **改造之前**就已加入频道的成员在库里没有钱包行
          （清库脚本刻意不删 channel_members，因为成员关系不是交易数据）。
          对这些成员直接 get/add 会抛 CHANNEL_ACCOUNT_NOT_FOUND（409）——
          导演想给一个老玩家加点钱却收到 409，界面上无法解释。

        ★ 修法：与 join_channel / 频道 WS 连接处**同一条路径**（ensure，幂等），
          首次以频道的 initial_fund 建钱包。
        """
        env = await channel_env()
        cid = env["channel_id"]

        # 造出“老成员”状态：删掉钱包行，但保留成员关系
        account = (
            await session.execute(
                select(ChannelAccount).where(
                    ChannelAccount.user_id == env["player_id"],
                    ChannelAccount.channel_id == cid,
                )
            )
        ).scalars().first()
        assert account is not None, "前置条件：加入频道时应已建好钱包"
        await session.delete(account)
        await session.commit()

        resp = await client.post(
            "/api/director/balance",
            json={
                "channel_id": cid,
                "user_id": env["player_id"],
                "amount": 500,
                "confirm_password": PASSWORD,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        # 钱包被自动补建：initial_fund 100000 + 500
        assert Decimal(str(data["balance_before"])) == Decimal("100000")
        assert Decimal(str(data["balance_after"])) == Decimal("100500")

        session.expire_all()
        player = await session.get(User, env["player_id"])
        assert await get_wallet_balance(session, player, cid) == Decimal("100500.0000")
        assert player.balance == Decimal("100000.0000"), "大厅余额不该被动"


# ===========================================================================
# 组 7：公告
# ===========================================================================
class TestAnnounce:
    """验证目标：公告下发、写日志、空内容被拒。"""

    async def test_announce_success(self, client, channel_env):
        """公告成功（无连接时投递 0）。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/announce",
            json={"channel_id": env["channel_id"], "content": "全体注意：考试提前"},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["action"] == "announce"
        assert resp.json()["detail"]["delivered"] == 0

    async def test_empty_content_422(self, client, channel_env):
        """空内容 / 纯空格 → 422。"""
        env = await channel_env()
        for content in ("", "   "):
            resp = await client.post(
                "/api/director/announce",
                json={"channel_id": env["channel_id"], "content": content},
                headers=env["director_headers"],
            )
            assert resp.status_code == 422, resp.text

    async def test_too_long_422(self, client, channel_env):
        """超过 500 字 → 422。"""
        env = await channel_env()
        resp = await client.post(
            "/api/director/announce",
            json={"channel_id": env["channel_id"], "content": "阿" * 501},
            headers=env["director_headers"],
        )
        assert resp.status_code == 422, resp.text


# ===========================================================================
# 组 8：频道状态切换
# ===========================================================================
class TestChannelStatus:
    """验证目标：状态流转正确（waiting→running→paused⇄running→ended），非法流转被拒。"""

    async def test_start_pause_resume_end_flow(self, client, channel_env):
        """完整流转：start → pause → resume → end。"""
        env = await channel_env(start=False)
        cid = env["channel_id"]
        headers = env["director_headers"]

        started = await client.post("/api/director/start", json={"channel_id": cid}, headers=headers)
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "running"
        assert started.json()["can_trade"] is True

        paused = await client.post("/api/director/pause", json={"channel_id": cid}, headers=headers)
        assert paused.status_code == 200, paused.text
        assert paused.json()["can_trade"] is False

        resumed = await client.post("/api/director/resume", json={"channel_id": cid}, headers=headers)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "running"

        ended = await client.post("/api/director/end", json={"channel_id": cid}, headers=headers)
        assert ended.status_code == 200, ended.text
        assert ended.json()["status"] == "ended"

    async def test_start_twice_409(self, client, channel_env):
        """★ 已 running 再 start → 409（非法流转）。"""
        env = await channel_env(start=True)
        resp = await client.post(
            "/api/director/start",
            json={"channel_id": env["channel_id"]},
            headers=env["director_headers"],
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "CONFLICT"

    async def test_pause_when_waiting_409(self, client, channel_env):
        """★ waiting 状态直接 pause → 409。"""
        env = await channel_env(start=False)
        resp = await client.post(
            "/api/director/pause",
            json={"channel_id": env["channel_id"]},
            headers=env["director_headers"],
        )
        assert resp.status_code == 409, resp.text

    async def test_resume_when_running_409(self, client, channel_env):
        """★ running 状态 resume → 409。"""
        env = await channel_env(start=True)
        resp = await client.post(
            "/api/director/resume",
            json={"channel_id": env["channel_id"]},
            headers=env["director_headers"],
        )
        assert resp.status_code == 409, resp.text

    async def test_end_sets_ended_at_and_drops_engine(self, client, channel_env, session):
        """★ 结束时写入 ended_at 并销毁引擎（回收内存）。"""
        env = await channel_env()
        cid = env["channel_id"]
        assert channel_engine.get_engine(cid) is not None

        resp = await client.post(
            "/api/director/end", json={"channel_id": cid}, headers=env["director_headers"]
        )
        assert resp.status_code == 200, resp.text

        channel = await session.get(Channel, cid)
        await session.refresh(channel)
        assert channel.ended_at is not None
        assert channel.status == ChannelStatus.ENDED

        assert channel_engine.get_engine(cid) is None, "结束后应销毁引擎"
        assert market.get_channel_price(cid, "MAT") is None, "结束后应清掉频道行情"

    async def test_paused_channel_can_end(self, client, channel_env):
        """paused 状态可以结束频道。"""
        env = await channel_env(start=True)
        cid = env["channel_id"]
        headers = env["director_headers"]

        await client.post("/api/director/pause", json={"channel_id": cid}, headers=headers)
        resp = await client.post("/api/director/end", json={"channel_id": cid}, headers=headers)
        assert resp.status_code == 200, resp.text


# ===========================================================================
# 组 9：踢人
# ===========================================================================
class TestKickPlayer:
    """验证目标：删成员记录、平仓、断开连接、被踢者不能再操作。"""

    async def test_kick_removes_member(self, client, channel_env, session):
        """★ 踢人后成员记录被删除。"""
        env = await channel_env()
        cid = env["channel_id"]

        resp = await client.post(
            "/api/director/kick",
            json={"channel_id": cid, "user_id": env["player_id"]},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True

        members = (
            await session.execute(
                select(ChannelMember).where(
                    ChannelMember.channel_id == cid,
                    ChannelMember.user_id == env["player_id"],
                )
            )
        ).scalars().all()
        assert members == [], "成员记录应被删除"

    async def test_kick_closes_positions(self, client, channel_env, session):
        """★ 踢人默认平掉本频道持仓（避免幽灵仓位）。"""
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(session, user_id=env["player_id"], channel_id=cid)
        market.set_channel_prices_local(cid, {"MAT": "8.00"})

        resp = await client.post(
            "/api/director/kick",
            json={"channel_id": cid, "user_id": env["player_id"]},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["closed_count"] == 1

        positions = (
            await session.execute(
                select(Position).where(Position.user_id == env["player_id"])
            )
        ).scalars().all()
        assert all(not item.is_open for item in positions)

    async def test_kick_reports_channel_wallet_balance(self, client, channel_env, session):
        """★★ 踢人平仓的钱回到**频道钱包**，上报的 balance_after 也必须是频道钱包的数。

        ★ 为什么要测（真实缺陷）：
          `close_position` 按 `position.channel_id` 把钱写回**频道钱包**（这一层是对的），
          但旧实现在上报 `balance_after` 与 WS 推送时读的是 `target.balance`（大厅）——
          导演看到的“平仓后余额”与钱的实际去向对不上。

        手算（开仓价 8.00、频道价 8.00、数量 10、杠杆 10）：
          保证金 8.00；平仓盈亏 0；平仓手续费 = 8.00×10×0.0001 = 0.0080
          余额 = 100000 + 0（盈亏）− 0.0080（平仓费）+ 8.00（释放保证金）= **100007.9920**
        """
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(session, user_id=env["player_id"], channel_id=cid)
        market.set_channel_prices_local(cid, {"MAT": "8.00"})

        resp = await client.post(
            "/api/director/kick",
            json={"channel_id": cid, "user_id": env["player_id"]},
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["closed_count"] == 1

        session.expire_all()
        player = await session.get(User, env["player_id"])
        wallet = await get_wallet_balance(session, player, cid)

        # ★★ 核心断言：上报值 == 频道钱包实际值（不是大厅的那个数）
        assert Decimal(str(resp.json()["balance_after"])) == wallet
        assert wallet == Decimal("100007.9920")
        # ★★ 大厅余额一分未动
        assert player.balance == Decimal("100000.0000"), "★ 踢人平仓不该动大厅的钱"

    async def test_kick_without_closing(self, client, channel_env, session):
        """close_positions=False 时保留持仓。"""
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(session, user_id=env["player_id"], channel_id=cid)

        resp = await client.post(
            "/api/director/kick",
            json={
                "channel_id": cid,
                "user_id": env["player_id"],
                "close_positions": False,
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["closed_count"] == 0

        positions = (
            await session.execute(
                select(Position).where(Position.user_id == env["player_id"])
            )
        ).scalars().all()
        assert positions[0].is_open, "显式要求保留持仓时不应平仓"

    async def test_kicked_player_loses_access(self, client, channel_env):
        """★ 被踢后不能再查看频道（403）。"""
        env = await channel_env()
        cid = env["channel_id"]

        await client.post(
            "/api/director/kick",
            json={"channel_id": cid, "user_id": env["player_id"]},
            headers=env["director_headers"],
        )

        resp = await client.get(f"/api/channel/{cid}", headers=env["player_headers"])
        assert resp.status_code == 403, resp.text

    async def test_kick_non_member_400(self, client, channel_env, make_user):
        """踢不在频道内的人 → 400。"""
        env = await channel_env()
        outsider, _h = await make_user("kick_outsider", PASSWORD)

        resp = await client.post(
            "/api/director/kick",
            json={"channel_id": env["channel_id"], "user_id": int(outsider["id"])},
            headers=env["director_headers"],
        )
        assert resp.status_code == 400, resp.text

    async def test_kick_disconnects_websocket(self, client, channel_env, monkeypatch):
        """★ 踢人会调用 manager.kick_user 断开 WebSocket（这里用桩验证调用）。"""
        env = await channel_env()

        calls: list[tuple] = []

        async def _fake_kick(channel_id: int, user_id: int, *, reason: str = "") -> int:
            calls.append((channel_id, user_id, reason))
            return 1

        # 直接替换**单例实例**上的方法：端点里调的是 manager.kick_user(...)，
        # 打在实例上最稳（打在类上理论上也生效，但一旦某处换过单例就会静默失效，
        # 而失效的表现是「disconnected == 0」——不报错，只数字不对）。
        from app.ws.manager import manager as manager_instance

        monkeypatch.setattr(manager_instance, "kick_user", _fake_kick)

        resp = await client.post(
            "/api/director/kick",
            json={
                "channel_id": env["channel_id"],
                "user_id": env["player_id"],
                "reason": "捣乱",
            },
            headers=env["director_headers"],
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["disconnected"] == 1
        assert calls == [(env["channel_id"], env["player_id"], "捣乱")]

    async def test_kick_writes_log(self, client, channel_env, session):
        """踢人写导演日志。"""
        env = await channel_env()
        await client.post(
            "/api/director/kick",
            json={"channel_id": env["channel_id"], "user_id": env["player_id"]},
            headers=env["director_headers"],
        )

        log = (
            await session.execute(
                select(DirectorLog).where(DirectorLog.action == "kick")
            )
        ).scalars().first()
        assert log is not None
        assert log.detail["user_id"] == env["player_id"]


# ===========================================================================
# 组 10：导演日志
# ===========================================================================
class TestDirectorLogs:
    """验证目标：日志接口可读、按时间倒序、权限受限。"""

    async def test_logs_listed_newest_first(self, client, channel_env):
        """★ 多次操作后日志按时间倒序返回。"""
        env = await channel_env()
        cid = env["channel_id"]
        headers = env["director_headers"]

        await client.post(
            "/api/director/price", json={"channel_id": cid, "symbol": "MAT", "value": 9}, headers=headers
        )
        await client.post(
            "/api/director/announce", json={"channel_id": cid, "content": "第一"}, headers=headers
        )

        resp = await client.get(f"/api/director/logs?channel_id={cid}", headers=headers)
        assert resp.status_code == 200, resp.text
        logs = resp.json()["logs"]

        actions = [item["action"] for item in logs]
        # 最新的是 announce（后发生），其后是 start（channel_env 里调过）与 set_price
        assert actions[0] == "announce", f"应按时间倒序，实际 {actions}"
        assert "set_price" in actions
        assert "start" in actions

    async def test_logs_require_director(self, client, channel_env):
        """★ 玩家不能看导演日志（403）。"""
        env = await channel_env()
        resp = await client.get(
            f"/api/director/logs?channel_id={env['channel_id']}", headers=env["player_headers"]
        )
        assert resp.status_code == 403, resp.text

    async def test_logs_limit(self, client, channel_env):
        """limit 生效。"""
        env = await channel_env()
        cid = env["channel_id"]
        headers = env["director_headers"]

        for value in (9.0, 9.1, 9.2):
            await client.post(
                "/api/director/price",
                json={"channel_id": cid, "symbol": "MAT", "value": value},
                headers=headers,
            )

        resp = await client.get(f"/api/director/logs?channel_id={cid}&limit=2", headers=headers)
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["logs"]) == 2


# ===========================================================================
# 组 11：频道价格与全局行情隔离（最容易写错的一类 bug）
# ===========================================================================
class TestPriceIsolation:
    """验证目标：频道价只影响本频道，Mode A 全局行情不受影响。"""

    async def test_director_price_does_not_touch_global(self, client, channel_env):
        """★★ 导演改价只影响本频道，全局行情不变。"""
        env = await channel_env()
        cid = env["channel_id"]

        global_before = market.get_current_price("MAT")  # Mode A 全局价

        await client.post(
            "/api/director/price",
            json={"channel_id": cid, "symbol": "MAT", "value": 1.0},
            headers=env["director_headers"],
        )

        assert market.get_current_price("MAT", cid) == Decimal("1.0000"), "频道内应生效"
        assert market.get_current_price("MAT") == global_before, "★ 全局行情不该被改动"

    async def test_two_channels_have_independent_prices(self, client, session, make_director, make_user):
        """★★ 两个频道各自独立定价，互不影响。"""
        _d1, h1 = await make_director("iso_d1")
        _d2, h2 = await make_director("iso_d2")

        r1 = await client.post(
            "/api/channel/create", json={"name": "甲班", "mode": "C"}, headers=h1
        )
        r2 = await client.post(
            "/api/channel/create", json={"name": "乙班", "mode": "C"}, headers=h2
        )
        cid1, cid2 = r1.json()["id"], r2.json()["id"]

        await client.post(
            "/api/director/price",
            json={"channel_id": cid1, "symbol": "MAT", "value": 1.0},
            headers=h1,
        )
        await client.post(
            "/api/director/price",
            json={"channel_id": cid2, "symbol": "MAT", "value": 99.0},
            headers=h2,
        )

        assert market.get_current_price("MAT", cid1) == Decimal("1.0000")
        assert market.get_current_price("MAT", cid2) == Decimal("99.0000")
        assert market.get_current_price("MAT", cid1) != market.get_current_price("MAT", cid2)

    async def test_channel_price_used_for_pnl(self, client, channel_env, session):
        """★★ 频道玩家的浮动盈亏按**频道价**计算（不是全局价）。"""
        env = await channel_env()
        cid = env["channel_id"]

        await _add_position(
            session,
            user_id=env["player_id"],
            channel_id=cid,
            quantity="10",
            entry_price="8.00",
            margin="8.00",
        )

        # 全局价设成 8.00（不动），频道价设成 9.00
        set_current_price("MAT", "8.00")
        market.set_channel_prices_local(cid, {"MAT": "9.00"})

        resp = await client.get(
            f"/api/channel/{cid}/players", headers=env["director_headers"]
        )
        item = resp.json()["players"][0]

        # (9.00 − 8.00) × 10 = 10.00（若错用全局价 8.00 则为 0）
        assert Decimal(str(item["unrealized_pnl"])) == Decimal("10.00"), (
            "★ 应按频道价计算盈亏"
        )

    async def test_unpriced_symbol_falls_back_to_global(self, client, channel_env):
        """频道未设过的品种回退到全局价。

        ⚠️ 注意：创建频道时会**发布整张价格表**（导演创建后要能立刻看到行情），
        所以「已建好的频道里某个品种没有价格」实际上不会出现。
        这里用一个**从未被发布过**的频道 ID，直接验证 market 层的回退规则。
        """
        env = await channel_env()
        cid = 987654  # 从未创建 / 发布过行情

        set_current_price("MAT", "8.00")  # 全局（Mode A）价

        assert market.get_channel_price(cid, "MAT") is None, "该频道本身没有价格"
        assert market.get_current_price("MAT", cid) == Decimal("8.00"), "应回退全局价"

        # 而真实频道（创建时已发布整表）读到的就是自己的价，不回退
        assert market.get_channel_price(env["channel_id"], "MAT") is not None


# ===========================================================================
# 组 12：频道当前价（GET /api/director/prices）
# ===========================================================================
class TestDirectorPrices:
    """验证目标：导演能读到本频道的当前价（改价与插针的基准价）。

    为什么这个接口是被「补」出来的（第 5 例「数据在内存、只缺出口」）：
      `channel_engine.sorted_row_prices()` 一直存在，但**只被内部调用** ——
      全仓核对后确认**没有任何 REST 接口**能读到频道当前价，
      唯一的出口是 WS `/ws/director/{id}` 的 snapshot，而导演端 WS 本轮不接。
      没有它，导演改价只能盲填一个数、插针算不出「这一针会打到多少」。
    """

    async def test_prices_have_all_symbols(self, client, channel_env):
        """★ 返回该频道全部品种的当前价（不是空表）。"""
        env = await channel_env()
        resp = await client.get(
            f"/api/director/prices?channel_id={env['channel_id']}",
            headers=env["director_headers"],
        )
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["ok"] is True
        assert body["channel_id"] == env["channel_id"]

        symbols = [item["symbol"] for item in body["prices"]]
        # 11 个品种（8 科目 + 3 班级），与 /api/symbols 一致
        assert len(symbols) == 11, symbols
        assert "MAT" in symbols
        # 顺序固定（便于前端与品种表对齐），不应出现重复
        assert len(set(symbols)) == 11

    async def test_price_reflects_director_change(self, client, channel_env):
        """★★ 改价后接口立刻反映新价（这是它作为「基准价」的核心价值）。"""
        env = await channel_env()
        cid = env["channel_id"]

        await client.post(
            "/api/director/price",
            json={"channel_id": cid, "symbol": "MAT", "value": 3.5},
            headers=env["director_headers"],
        )

        body = (
            await client.get(f"/api/director/prices?channel_id={cid}", headers=env["director_headers"])
        ).json()
        price = next(item["price"] for item in body["prices"] if item["symbol"] == "MAT")
        assert price == pytest.approx(3.5)

    async def test_returns_channel_price_not_global(self, client, channel_env, session):
        """★★ 返回的是**频道价**，不是 Mode A 全局价。

        这是最容易写错的一处：若实现里误用 `market.get_all_prices()`（不带 channel_id），
        导演会看到全局价，于是「我明明把数学改成了 1 块，界面显示还是 8 块10」，
        然后他会继续改、越改越乱 —— 而且不报任何错。
        """
        env = await channel_env()
        cid = env["channel_id"]

        set_current_price("MAT", "8.00")  # Mode A 全局价
        await client.post(
            "/api/director/price",
            json={"channel_id": cid, "symbol": "MAT", "value": 1.25},
            headers=env["director_headers"],
        )

        body = (
            await client.get(f"/api/director/prices?channel_id={cid}", headers=env["director_headers"])
        ).json()
        price = next(item["price"] for item in body["prices"] if item["symbol"] == "MAT")

        assert price == pytest.approx(1.25), "必须是频道价（1.25），不是全局价（8.00）"
        assert market.get_current_price("MAT") == Decimal("8.00"), "全局价不该被动过"

    async def test_is_read_only(self, client, channel_env):
        """★★ 接口**只读** —— 连续调用不得改变任何价格。

        为什么专门测这条：它有 `ensure_engine` 调用（会创建/同步引擎），
        实现上很容易顺手 `publish_prices` 一下「让它更完整」，
        而 publish_prices 会写频道价格镜像 —— 那就把「读」变成了「写」。
        """
        env = await channel_env()
        cid = env["channel_id"]

        await client.post(
            "/api/director/price",
            json={"channel_id": cid, "symbol": "MAT", "value": 2.5},
            headers=env["director_headers"],
        )
        before = market.get_current_price("MAT", cid)

        for _ in range(3):
            await client.get(f"/api/director/prices?channel_id={cid}", headers=env["director_headers"])

        assert market.get_current_price("MAT", cid) == before, "只读接口不得改动价格"

    async def test_status_and_running_reflect_state(self, client, channel_env):
        """status / running 反映频道状态（running ↔ paused）。"""
        env = await channel_env()  # 夹具默认已 start
        cid = env["channel_id"]

        running = (
            await client.get(f"/api/director/prices?channel_id={cid}", headers=env["director_headers"])
        ).json()
        assert running["status"] == "running"
        assert running["running"] is True

        await client.post(
            "/api/director/pause", json={"channel_id": cid}, headers=env["director_headers"]
        )

        paused = (
            await client.get(f"/api/director/prices?channel_id={cid}", headers=env["director_headers"])
        ).json()
        assert paused["status"] == "paused"
        assert paused["running"] is False, "暂停后引擎不应再推进 tick"

    async def test_player_forbidden(self, client, channel_env):
        """★ 玩家（即使是本频道成员）→ 403。"""
        env = await channel_env()
        resp = await client.get(
            f"/api/director/prices?channel_id={env['channel_id']}",
            headers=env["player_headers"],
        )
        assert resp.status_code == 403

    async def test_other_director_forbidden(self, client, channel_env, make_director):
        """★★ 别的频道的导演 → 403（导演是互相隔离的租户）。"""
        env = await channel_env()
        _other_id, other_headers = await make_director("other_dir")

        resp = await client.get(
            f"/api/director/prices?channel_id={env['channel_id']}", headers=other_headers
        )
        assert resp.status_code == 403

    async def test_super_director_allowed(self, client, channel_env, make_super_director):
        """super_director 可管理所有频道 → 200。"""
        env = await channel_env()
        _super_id, super_headers = await make_super_director("super_prices")

        resp = await client.get(
            f"/api/director/prices?channel_id={env['channel_id']}", headers=super_headers
        )
        assert resp.status_code == 200, resp.text

    async def test_requires_auth(self, client, channel_env):
        """未登录 → 401。"""
        env = await channel_env()
        resp = await client.get(f"/api/director/prices?channel_id={env['channel_id']}")
        assert resp.status_code == 401

    async def test_unknown_channel_404(self, client, channel_env):
        """不存在的频道 → 404（而不是空价格表）。"""
        env = await channel_env()
        resp = await client.get("/api/director/prices?channel_id=999999", headers=env["director_headers"])
        assert resp.status_code == 404

    async def test_fields_and_json_numbers(self, client, channel_env):
        """字段齐全，且价格是 **JSON 数字**（不是字符串）。

        前端要用它做算术（滑块幅度 → 目标价），字符串会变成拼接。
        """
        env = await channel_env()
        body = (
            await client.get(
                f"/api/director/prices?channel_id={env['channel_id']}",
                headers=env["director_headers"],
            )
        ).json()

        expected = {
            "ok",
            "channel_id",
            "mode",
            "status",
            "running",
            "prices",
            "tick_count",
            "broadcast_count",
            "online_count",
        }
        assert set(body.keys()) == expected, set(body.keys()) ^ expected

        assert set(body["prices"][0].keys()) == {"symbol", "price"}
        assert isinstance(body["prices"][0]["price"], (int, float))
        assert isinstance(body["prices"][0]["symbol"], str)

    async def test_mode_reported(self, client, channel_env):
        """mode 字段如实反映频道模式（B / C）。"""
        env_c = await channel_env(mode="C", director_name="mode_c_dir", player_name="mode_c_player")
        body_c = (
            await client.get(
                f"/api/director/prices?channel_id={env_c['channel_id']}",
                headers=env_c["director_headers"],
            )
        ).json()
        assert body_c["mode"] == "C"

        env_b = await channel_env(mode="B", director_name="mode_b_dir", player_name="mode_b_player")
        body_b = (
            await client.get(
                f"/api/director/prices?channel_id={env_b['channel_id']}",
                headers=env_b["director_headers"],
            )
        ).json()
        assert body_b["mode"] == "B"

    async def test_route_not_confused_with_price(self, client, channel_env):
        """★ 路由回归：`/prices` 不能被 `/price` 吃掉（反之亦然）。

        两条路径只差一个字母，且 /price 是 POST、/prices 是 GET ——
        若哪天有人把 /prices 误写成 POST /price 的别名，
        导演控制台会拿到改价响应而不是价格表，且**不会报错**。
        """
        env = await channel_env()
        resp = await client.get(
            f"/api/director/prices?channel_id={env['channel_id']}",
            headers=env["director_headers"],
        )
        body = resp.json()
        # 必须是价格表结构，不是改价结果结构
        assert "prices" in body
        assert "old_price" not in body

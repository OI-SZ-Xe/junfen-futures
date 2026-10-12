# 文件路径: backend/tests/test_api_channel.py
# 用途: 频道路由（api/channel.py）的接口测试 —— 创建 / 加入 / 详情 / 玩家列表 / 离开。
#
# 测试策略
# ------------------------------------------------------------------
#   全部通过 **REST 接口**（httpx.AsyncClient + ASGITransport）打真实路由，
#   跑在内存 SQLite 上，不需要 PostgreSQL / Redis / 真实服务器。
#   数据库只建相关表（见 conftest.SQLITE_TABLES）。
#
# 【导演账号怎么来】
#   系统没有「注册成导演」的公开接口（设计文档：导演是独立注册、需管理员审批）。
#   因此测试里直接写库建导演账号，再用 /api/auth/login 换令牌 ——
#   这样既走了真实的鉴权链路，又不需要新增测试专用接口。
#
# 【进程级隔离】
#   频道引擎注册表与频道价格镜像都是进程级状态，conftest 里有 autouse 夹具统一清理；
#   否则「上一个用例创建的频道 1」会带着旧价格进入下一个用例。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  创建频道（权限、邀请码、模式校验、初始资金）
#   组 2  加入频道（大小写不敏感、重复加入、已结束、导演自己）
#   组 3  频道详情与权限
#   组 4  玩家列表（余额/权益/持仓数/在线状态）
#   组 5  离开频道（平仓、成员记录清理、导演不能离开）
#   组 6  路由顺序（/mine 不被 /{channel_id} 吃掉）
#   组 7  频道新闻（本步新增的读取出口：权限、排序、分页、频道隔离）

from __future__ import annotations

from decimal import Decimal

import pytest_asyncio
from sqlalchemy import func, select

from app.core.security import hash_password
from app.models.base import (
    ChannelStatus,
    PositionSide,
    PositionStatus,
    UserRole,
)
from app.models.channel import Channel, ChannelMember
from app.models.position import Position
from app.models.user import User
from app.services import channel_engine, market
from app.services.position import set_current_price
# ★ 频道钱包抽象层：频道内的余额读写必须走它（不能碰 users.balance）
from app.services.wallet import set_balance

PASSWORD = "pass123456"


# ===========================================================================
# 夹具与工具
# ===========================================================================
async def _login(client, username: str, password: str = PASSWORD) -> dict:  # noqa: ANN001
    """登录并返回带令牌的请求头。"""
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def make_director(session, client):  # noqa: ANN001
    """创建一个导演账号并返回 (user_id, headers)。

    直接写库建账号（无法通过 API 注册导演），但**令牌走真实登录接口**。
    """

    async def _make(username: str = "chan_dir") -> tuple[int, dict]:
        director = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(director)
        await session.flush()
        await session.commit()
        headers = await _login(client, username)
        return director.id, headers

    return _make


@pytest_asyncio.fixture
async def make_super_director(session, client):  # noqa: ANN001
    """创建一个超级导演账号并返回 (user_id, headers)。"""

    async def _make(username: str = "super_dir") -> tuple[int, dict]:
        user = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.SUPER_DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        headers = await _login(client, username)
        return user.id, headers

    return _make


@pytest_asyncio.fixture
async def create_channel(client, make_director):  # noqa: ANN001
    """建一个频道并返回 (payload, headers, channel_id)。"""

    async def _create(
        *,
        name: str = "一班",
        mode: str = "C",
        initial_fund: float | None = None,
        director_name: str = "chan_dir",
    ) -> tuple[dict, dict, int]:
        _director_id, headers = await make_director(director_name)
        body: dict = {"name": name, "mode": mode}
        if initial_fund is not None:
            body["initial_fund"] = initial_fund
        resp = await client.post("/api/channel/create", json=body, headers=headers)
        assert resp.status_code == 201, f"创建频道失败: {resp.status_code} {resp.text}"
        return resp.json(), headers, resp.json()["id"]

    return _create


@pytest_asyncio.fixture
async def make_player(client, make_user):  # noqa: ANN001
    """注册一个普通玩家并返回 (user_id, headers)。"""

    async def _make(username: str = "player1") -> tuple[int, dict]:
        user, headers = await make_user(username, PASSWORD)
        return int(user["id"]), headers

    return _make


# ===========================================================================
# 组 1：创建频道
# ===========================================================================
class TestCreateChannel:
    """验证目标：只有导演能建频道；邀请码 6 位且唯一；Mode A 被拒。"""

    async def test_director_can_create(self, client, make_director):
        """导演创建频道：201 + waiting 状态 + 6 位邀请码。"""
        _director_id, headers = await make_director("dir_a")

        resp = await client.post(
            "/api/channel/create",
            json={"name": "三班模拟盘", "mode": "C"},
            headers=headers,
        )

        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["name"] == "三班模拟盘"
        assert data["mode"] == "C"
        assert data["status"] == "waiting"  # 新建默认等待中
        assert len(data["invite_code"]) == 6
        assert data["invite_code"].isupper(), "邀请码统一存大写（大小写不敏感匹配）"
        assert Decimal(str(data["initial_fund"])) == Decimal("100000")
        assert data["player_count"] == 0

    async def test_invite_code_charset_excludes_ambiguous(self, client, create_channel):
        """邀请码不含易混淆字符（0 O 1 I L）—— 这是要手抄/口述的码。"""
        payload, _headers, _cid = await create_channel()
        assert not (set(payload["invite_code"]) & set("01OIL"))

    async def test_custom_initial_fund(self, client, make_director):
        """可指定初始资金。"""
        _director_id, headers = await make_director("dir_fund")
        resp = await client.post(
            "/api/channel/create",
            json={"name": "土豪班", "mode": "B", "initial_fund": 500000},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        assert Decimal(str(resp.json()["initial_fund"])) == Decimal("500000")

    async def test_player_cannot_create(self, client, make_player):
        """★ 玩家不能创建频道（403）。"""
        _uid, headers = await make_player("nosy_player")

        resp = await client.post(
            "/api/channel/create",
            json={"name": "私自开班", "mode": "C"},
            headers=headers,
        )

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "FORBIDDEN"

    async def test_anonymous_cannot_create(self, client):
        """未登录不能创建（401）。"""
        resp = await client.post("/api/channel/create", json={"name": "x", "mode": "C"})
        assert resp.status_code == 401, resp.text

    async def test_mode_a_rejected(self, client, make_director):
        """★ Mode A 不能建频道（它是全局沙盒，没有频道概念）。"""
        _director_id, headers = await make_director("dir_modea")

        resp = await client.post(
            "/api/channel/create",
            json={"name": "沙盒", "mode": "A"},
            headers=headers,
        )

        assert resp.status_code == 422, resp.text
        assert "Mode A" in resp.text

    async def test_invalid_mode_rejected(self, client, make_director):
        """非法模式值 → 422。"""
        _director_id, headers = await make_director("dir_badmode")
        resp = await client.post(
            "/api/channel/create", json={"name": "x", "mode": "Z"}, headers=headers
        )
        assert resp.status_code == 422

    async def test_empty_name_rejected(self, client, make_director):
        """空名称（纯空格）→ 422。"""
        _director_id, headers = await make_director("dir_emptyname")
        resp = await client.post(
            "/api/channel/create", json={"name": "   ", "mode": "C"}, headers=headers
        )
        assert resp.status_code == 422, resp.text

    async def test_super_director_can_create(self, client, make_super_director):
        """超级导演也能创建频道（设计文档 4.3）。"""
        _uid, headers = await make_super_director("super_creator")
        resp = await client.post(
            "/api/channel/create", json={"name": "超导管", "mode": "C"}, headers=headers
        )
        assert resp.status_code == 201, resp.text

    async def test_create_creates_price_engine(self, client, create_channel):
        """★ 创建频道时会建引擎并发布初始价（Mode C 的初始状态）。"""
        payload, _headers, cid = await create_channel(mode="C")

        engine = channel_engine.get_engine(cid)
        assert engine is not None, "创建频道后应有引擎"
        assert channel_engine.get_entry(cid).mode == "C"

        # 频道价格已发布：能读到频道口径的 MAT 价（= 初始价 8.10）
        price = market.get_channel_price(cid, "MAT")
        assert price is not None
        assert price == Decimal("8.10")

    async def test_two_channels_have_different_codes(self, client, make_director):
        """同一导演的两个频道邀请码不同。"""
        _director_id, headers = await make_director("dir_multi")

        codes = set()
        for index in range(3):
            resp = await client.post(
                "/api/channel/create",
                json={"name": f"班{index}", "mode": "C"},
                headers=headers,
            )
            assert resp.status_code == 201, resp.text
            codes.add(resp.json()["invite_code"])

        assert len(codes) == 3, "邀请码必须互不相同"


# ===========================================================================
# 组 2：加入频道
# ===========================================================================
class TestJoinChannel:
    """验证目标：邀请码大小写不敏感、重复/结束/导演自身的拒绝。"""

    async def test_player_can_join(self, client, create_channel, make_player):
        """玩家凭邀请码加入，默认角色 trader。"""
        payload, _headers, cid = await create_channel()
        _uid, player_headers = await make_player("joiner")

        resp = await client.post(
            "/api/channel/join",
            json={"invite_code": payload["invite_code"]},
            headers=player_headers,
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["id"] == cid
        assert data["member_role"] == "trader"
        assert data["player_count"] == 1
        assert data["can_trade"] is False, "waiting 状态不可交易"
        assert "invite_code" not in data, "★ 玩家视角不下发邀请码"

    async def test_invite_code_case_insensitive(self, client, create_channel, make_player):
        """★ 邀请码大小写不敏感（用户确认规则），且容忍空格/连字符。"""
        payload, _headers, _cid = await create_channel()
        code = payload["invite_code"]

        # 每个变体用一个独立玩家（同一个人加两次会被「已在该频道内」挡住）
        variants = [code.lower(), code.upper(), f" {code} ", code[:3] + "-" + code[3:]]
        for index, variant in enumerate(variants):
            _uid, headers = await make_player(f"case_{index}")
            resp = await client.post(
                "/api/channel/join", json={"invite_code": variant}, headers=headers
            )
            assert resp.status_code == 200, f"变体 {variant!r} 应能加入：{resp.text}"

    async def test_wrong_code_404(self, client, make_player):
        """邀请码不存在 → 404。"""
        _uid, headers = await make_player("wrong_code")
        resp = await client.post(
            "/api/channel/join", json={"invite_code": "ZZZZZZ"}, headers=headers
        )
        assert resp.status_code == 404, resp.text
        # ChannelNotFoundError 继承 ResourceNotFoundError，但 code 是专用的
        # CHANNEL_NOT_FOUND（前端据此区分「频道不存在」与其它 404）
        assert resp.json()["code"] == "CHANNEL_NOT_FOUND"

    async def test_join_twice_rejected(self, client, create_channel, make_player):
        """★ 重复加入 → 400（校验用户不在频道内）。"""
        payload, _headers, _cid = await create_channel()
        _uid, headers = await make_player("twice")

        first = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        assert first.status_code == 200, first.text

        second = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        assert second.status_code == 400, second.text
        assert second.json()["code"] == "CHANNEL_JOIN_FAILED"
        assert "已在该频道" in second.json()["message"]

    async def test_join_ended_channel_rejected(self, client, create_channel, make_player, session):
        """★ 频道已结束 → 400。"""
        payload, _headers, cid = await create_channel()

        channel = await session.get(Channel, cid)
        channel.status = ChannelStatus.ENDED
        await session.commit()

        _uid, headers = await make_player("late_comer")
        resp = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        assert resp.status_code == 400, resp.text
        assert "已结束" in resp.json()["message"]

    async def test_director_cannot_join_own_channel(self, client, create_channel, make_director, session):
        """★ 导演不能加入自己的频道（否则身份混乱）。"""
        payload, headers, _cid = await create_channel(director_name="self_join_dir")

        resp = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        assert resp.status_code == 400, resp.text
        assert "你是该频道的导演" in resp.json()["message"]

    async def test_join_as_spectator(self, client, create_channel, make_player):
        """可显式以观察者身份加入（设计文档 11.7）。"""
        payload, _headers, _cid = await create_channel()
        _uid, headers = await make_player("watcher")

        resp = await client.post(
            "/api/channel/join",
            json={"invite_code": payload["invite_code"], "role": "spectator"},
            headers=headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["member_role"] == "spectator"

    async def test_anonymous_cannot_join(self, client, create_channel):
        """未登录不能加入。"""
        payload, _headers, _cid = await create_channel()
        resp = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}
        )
        assert resp.status_code == 401, resp.text

    async def test_member_record_written(self, client, create_channel, make_player, session):
        """加入会写 channel_members（复合主键，一条记录）。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("rec_check")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(ChannelMember)
                    .where(ChannelMember.channel_id == cid, ChannelMember.user_id == uid)
                )
            ).scalar_one()
        )
        assert count == 1


# ===========================================================================
# 组 3：详情与权限
# ===========================================================================
class TestChannelDetail:
    """验证目标：成员/导演可看，外人 403。"""

    async def test_member_can_view(self, client, create_channel, make_player):
        """成员可看详情，且能看到自己的 member_role。"""
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("viewer")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        resp = await client.get(f"/api/channel/{cid}", headers=headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["member_role"] == "trader"
        assert "invite_code" not in resp.json()

    async def test_director_can_view(self, client, create_channel):
        """导演可看自己频道的详情。"""
        _payload, headers, cid = await create_channel(director_name="detail_dir")
        resp = await client.get(f"/api/channel/{cid}", headers=headers)
        assert resp.status_code == 200, resp.text

    async def test_outsider_403(self, client, create_channel, make_player):
        """★ 非成员不能看频道详情（403）。"""
        _payload, _headers, cid = await create_channel()
        _uid, outsider_headers = await make_player("outsider")

        resp = await client.get(f"/api/channel/{cid}", headers=outsider_headers)
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "FORBIDDEN"

    async def test_other_director_403(self, client, create_channel, make_director):
        """★ 别的频道的导演也不能看（导演之间互相隔离）。"""
        _payload, _headers, cid = await create_channel(director_name="owner_dir")
        _other_id, other_headers = await make_director("intruder_dir")

        resp = await client.get(f"/api/channel/{cid}", headers=other_headers)
        assert resp.status_code == 403, resp.text

    async def test_missing_channel_404(self, client, make_player):
        """频道不存在 → 404。"""
        _uid, headers = await make_player("no_channel")
        resp = await client.get("/api/channel/999999", headers=headers)
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "CHANNEL_NOT_FOUND"

    async def test_super_director_can_view_any(self, client, create_channel, make_super_director):
        """超级导演可看任意频道（管理所有频道）。"""
        _payload, _headers, cid = await create_channel()
        _uid, super_headers = await make_super_director("super_viewer")

        resp = await client.get(f"/api/channel/{cid}", headers=super_headers)
        assert resp.status_code == 200, resp.text


# ===========================================================================
# 组 4：玩家列表
# ===========================================================================
class TestPlayerList:
    """验证目标：余额/权益/持仓数/在线状态计算正确。"""

    async def test_players_list_basic(self, client, create_channel, make_player):
        """列表含玩家与计算字段。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("listed")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        resp = await client.get(f"/api/channel/{cid}/players", headers=headers)

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["channel_id"] == cid
        assert data["total"] == 1
        assert data["players"][0]["user_id"] == uid
        assert Decimal(str(data["players"][0]["balance"])) == Decimal("100000")
        assert data["players"][0]["role"] == "trader"
        assert data["players"][0]["position_count"] == 0
        assert data["players"][0]["is_online"] is False, "没连 WebSocket"

    async def test_equity_includes_positions_in_this_channel(
        self, client, create_channel, make_player, session
    ):
        """★ 权益 = 可用余额 + **占用保证金** + 该频道持仓的浮动盈亏（只算本频道的仓）。

        ⚠️ 本用例在本轮修保证金率 P0 时**失败过一次**（期望 100005、实际 100013，差 8.00）。
           原因是它的 setup 与现实不一致：手工插入了一笔持仓，
           但**没有从余额里扣掉占用的保证金** ——
           而真实系统里 `place_order` 是 `balance -= margin + fee` 的。
           两种做法得到的是两个不同的“权益”：
             · 不扣保证金 → 权益 = 余额 + 保证金 + 浮盈（多算一个保证金）
             · 扣了保证金 → 权益 = 余额 + 保证金 + 浮盈（**同一个公式**，但余额已变小）
           修复方式选了「让 setup 变得与现实一致」而不是「改大期望值」——
           因为后者会把一个**现实中不可能出现的账户状态**固定在测试里。

        本用例的【真实】数值：
          余额 = 100000 − 8（占用保证金）= 99992
             （为简化忽略 0.008 的开仓手续费，它不影响本用例要验证的目标）
          权益 = 99992 + 8（保证金）+ 5（浮盈）= **100005**
          其中浮盈 = (8.50 − 8.00) × 10 = 5
        """
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("equity_player")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        # 造一个本频道的多头持仓：10 手 MAT，开仓价 8.00，现价 8.50 → 浮盈 5.00
        # 保证金 = 8.00 × 10 ÷ 10 倍 = 8.00
        set_current_price("MAT", "8.00")
        market.set_channel_prices_local(cid, {"MAT": "8.50"})

        # ★ 同步把保证金从**频道钱包**里扣掉（与 place_order 的行为保持一致）。
        #
        # ⚠️ 本轮修正：旧写法改的是 `holder.balance`（= users.balance，**大厅**的钱），
        #   而 `/channel/{id}/players` 自「频道资金独立」改造起读的是
        #   `channel_accounts.balance`（见 api/channel.py list_players）——
        #   两边口径不同，于是断言会看到“没扣过保证金”的 100000。
        #   频道仓的保证金本来就该从频道钱包出，所以这里改成走 wallet 抽象层。
        #   预期值不变（100000 − 8 = 99992），因为加入频道时发放的初始资金
        #   正好也是 100000（settings.INITIAL_BALANCE）。
        holder = (await session.execute(select(User).where(User.id == uid))).scalars().one()
        await set_balance(
            session, holder, Decimal("100000") - Decimal("8.00"), channel_id=cid
        )

        session.add(
            Position(
                user_id=uid,
                channel_id=cid,
                symbol="MAT",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("8.00"),
                leverage=10,
                margin=Decimal("8.00"),
                status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        resp = await client.get(f"/api/channel/{cid}/players", headers=headers)
        assert resp.status_code == 200, resp.text
        item = resp.json()["players"][0]

        assert item["position_count"] == 1
        # 频道钱包可用资金（已扣保证金 8.00）
        assert Decimal(str(item["balance"])) == Decimal("99992.00"), "余额（可用资金）已扣保证金"
        assert Decimal(str(item["unrealized_pnl"])) == Decimal("5.00")
        assert Decimal(str(item["margin_used"])) == Decimal("8.00")
        # 净值 = 99992 + 8 + 5 = 100005（比余额大一个“占用保证金”）
        assert Decimal(str(item["equity"])) == Decimal("100005.00")
        assert Decimal(str(item["equity"])) > Decimal(str(item["balance"])), (
            "权益必须大于可用余额 —— 它含已冻结的保证金（若相等或更小，说明保证金没被计入）"
        )

    async def test_other_channel_positions_excluded(
        self, client, create_channel, make_player, session
    ):
        """★ 别的频道的持仓不计入本频道玩家列表（频道账户相互独立）。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("cross_channel")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        # 造一个**别的频道**（987654）的持仓
        session.add(
            Position(
                user_id=uid,
                channel_id=987654,
                symbol="MAT",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("8.00"),
                leverage=10,
                margin=Decimal("8.00"),
                status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        resp = await client.get(f"/api/channel/{cid}/players", headers=headers)
        item = resp.json()["players"][0]
        assert item["position_count"] == 0, "不该看到别的频道的持仓"
        assert Decimal(str(item["unrealized_pnl"])) == Decimal("0.0000")

    async def test_outsider_cannot_list(self, client, create_channel, make_player):
        """非成员不能看玩家列表（403）。"""
        _payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("peeker")

        resp = await client.get(f"/api/channel/{cid}/players", headers=headers)
        assert resp.status_code == 403, resp.text

    async def test_sorted_online_first(self, client, create_channel, make_player, session):
        """排序：在线优先，然后权益从高到低。"""
        payload, _headers, cid = await create_channel()

        _u1, h1 = await make_player("rich_offline")
        _u2, h2 = await make_player("poor_online")

        for headers in (h1, h2):
            await client.post(
                "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
            )

        # 把 rich_offline 的余额拉高，poor_online 保持默认；两者都离线（按权益排）
        rich = (
            await session.execute(select(User).where(User.username == "rich_offline"))
        ).scalars().first()
        rich.balance = Decimal("150000")
        await session.commit()

        resp = await client.get(f"/api/channel/{cid}/players", headers=h1)
        players = resp.json()["players"]
        assert len(players) == 2
        assert players[0]["user_id"] == rich.id, "权益高的排前面"


# ===========================================================================
# 组 5：离开频道
# ===========================================================================
class TestLeaveChannel:
    """验证目标：离开会平掉本频道持仓并清理成员记录。"""

    async def test_leave_without_positions(self, client, create_channel, make_player, session):
        """无持仓时离开：成员记录被删，平仓数为 0。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("silent_leave")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        resp = await client.post(f"/api/channel/{cid}/leave", headers=headers)

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["closed_count"] == 0
        assert "无持仓" in data["message"]

        remaining = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(ChannelMember)
                    .where(ChannelMember.channel_id == cid, ChannelMember.user_id == uid)
                )
            ).scalar_one()
        )
        assert remaining == 0, "成员记录应被删除"

    async def test_leave_closes_positions(self, client, create_channel, make_player, session):
        """★ 离开会把本频道持仓全部平掉，并把盈亏结算到余额。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("leaving_trader")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        set_current_price("MAT", "8.00")
        market.set_channel_prices_local(cid, {"MAT": "8.50"})
        session.add(
            Position(
                user_id=uid,
                channel_id=cid,
                symbol="MAT",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("8.00"),
                leverage=10,
                margin=Decimal("8.00"),
                status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        resp = await client.post(f"/api/channel/{cid}/leave", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["closed_count"] == 1
        # 平仓价 8.50（**频道价**，不是全局价）：pnl = (8.50−8.00)×10 = 5.00
        assert Decimal(str(data["total_pnl"])) == Decimal("5.00"), "应按频道价结算"
        # 手续费 = 8.50 × 10 × 0.0001 = 0.0085
        assert Decimal(str(data["total_fee"])) == Decimal("0.0085")
        # 余额 = 100000 + 5.00 − 0.0085 + 释放保证金 8.00
        assert Decimal(str(data["balance_after"])) == Decimal("100012.9915")

    async def test_leave_keeps_other_channel_positions(
        self, client, create_channel, make_player, session
    ):
        """★ 离开只平本频道的仓，不动其它频道与 Mode A 的仓。"""
        payload, _headers, cid = await create_channel()
        uid, headers = await make_player("multi_channel")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        session.add_all(
            [
                Position(
                    user_id=uid,
                    channel_id=cid,
                    symbol="MAT",
                    side=PositionSide.LONG,
                    quantity=Decimal("1"),
                    entry_price=Decimal("8.00"),
                    leverage=1,
                    margin=Decimal("8.00"),
                    status=PositionStatus.OPEN,
                ),
                Position(
                    user_id=uid,
                    channel_id=None,  # Mode A 的仓
                    symbol="MAT",
                    side=PositionSide.LONG,
                    quantity=Decimal("1"),
                    entry_price=Decimal("8.00"),
                    leverage=1,
                    margin=Decimal("8.00"),
                    status=PositionStatus.OPEN,
                ),
            ]
        )
        await session.commit()

        resp = await client.post(f"/api/channel/{cid}/leave", headers=headers)
        assert resp.json()["closed_count"] == 1, "只该平本频道那一笔"

        # Mode A 的仓仍是 open
        still_open = (
            await session.execute(
                select(Position).where(
                    Position.user_id == uid, Position.channel_id.is_(None)
                )
            )
        ).scalars().all()
        assert len(still_open) == 1
        assert still_open[0].is_open

    async def test_director_cannot_leave(self, client, create_channel):
        """★ 导演不能「离开」自己的频道（应使用结束频道）。"""
        _payload, headers, cid = await create_channel(director_name="sticky_dir")

        resp = await client.post(f"/api/channel/{cid}/leave", headers=headers)
        assert resp.status_code == 400, resp.text
        assert "结束频道" in resp.json()["message"]

    async def test_non_member_cannot_leave(self, client, create_channel, make_player):
        """非成员不能离开（403）。"""
        _payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("not_in")

        resp = await client.post(f"/api/channel/{cid}/leave", headers=headers)
        assert resp.status_code == 403, resp.text

    async def test_rejoin_after_leave(self, client, create_channel, make_player, session):
        """离开后可以用邀请码重新加入。"""
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("comeback")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        await client.post(f"/api/channel/{cid}/leave", headers=headers)
        resp = await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["player_count"] == 1


# ===========================================================================
# 组 6：路由顺序与我的频道
# ===========================================================================
class TestRouting:
    """验证目标：/mine 不会被 /{channel_id} 吃掉（这是很容易踩的坑）。"""

    async def test_mine_route_not_shadowed_by_id_route(self, client, create_channel):
        """★ `/api/channel/mine` 必须命中列表接口，而不是被当成 channel_id="mine"。"""
        _payload, headers, cid = await create_channel(director_name="mine_dir")

        resp = await client.get("/api/channel/mine", headers=headers)

        assert resp.status_code == 200, f"路由被 /{{channel_id}} 吃掉了：{resp.status_code} {resp.text}"
        data = resp.json()
        assert data["total"] == 1
        assert data["channels"][0]["id"] == cid
        assert data["channels"][0]["invite_code"], "导演视角应能看到邀请码"

    async def test_player_mine_lists_joined_channels(self, client, create_channel, make_player):
        """玩家视角的「我的频道」返回自己加入的频道。"""
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("mine_player")

        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )
        resp = await client.get("/api/channel/mine", headers=headers)

        assert resp.status_code == 200, resp.text
        assert [item["id"] for item in resp.json()["channels"]] == [cid]

    async def test_mine_empty_for_new_director(self, client, make_director):
        """新导演没有频道 → 空列表。"""
        _uid, headers = await make_director("fresh_dir")
        resp = await client.get("/api/channel/mine", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["total"] == 0


# ===========================================================================
# 组 7：频道新闻
# ===========================================================================
class TestChannelNews:
    """验证目标：GET /api/channel/{id}/news（本步新增的读取出口）。

    为什么这个接口是被「补」出来的：
      新闻一直只有**写入方**（导演公告 / 插针 / 事件任务写 News 表）
      与**推送方**（WS 的 news 消息），**没有 HTTP 读取出口** ——
      前端只能显示连上之后新推的新闻，一进页面（或刷新）就是空白，
      而库里躺着完整历史。这与之前几处缺口（K 线接口、交易规则接口、
      reset_account）是同一类型：数据在写、只缺出口。
    """

    async def _add_news(
        self,
        session,  # noqa: ANN001
        *,
        channel_id,  # noqa: ANN001
        content: str,
        ts: int,
        symbol=None,  # noqa: ANN001
        source: str = "director",
    ):
        """直接写一条新闻（接口是只读的，测试数据必须自己种）。"""
        from app.models.news import News

        row = News(
            channel_id=channel_id,
            content=content,
            symbol=symbol,
            source=source,
            ts=ts,
        )
        session.add(row)
        await session.flush()
        await session.commit()
        return row

    async def test_member_can_read(self, client, session, create_channel, make_player):
        """频道成员能读到本频道新闻（最新在前）。"""
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("news_reader")
        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        base = 1_700_000_000_000
        await self._add_news(session, channel_id=cid, content="第一条", ts=base)
        await self._add_news(session, channel_id=cid, content="第二条", ts=base + 1000)

        resp = await client.get("/api/channel/" + str(cid) + "/news", headers=headers)
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["channel_id"] == cid
        assert body["count"] == 2
        assert body["total"] == 2
        # ★ 最新在前（倒序）
        assert [item["content"] for item in body["items"]] == ["第二条", "第一条"]

    async def test_director_can_read(self, client, session, create_channel):
        """该频道的导演也能读（导演不在 channel_members 里，权限走导演分支）。"""
        _payload, headers, cid = await create_channel()
        await self._add_news(session, channel_id=cid, content="导演公告", ts=1_700_000_000_000)

        resp = await client.get("/api/channel/" + str(cid) + "/news", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["items"][0]["content"] == "导演公告"

    async def test_non_member_forbidden(self, client, session, create_channel, make_player):
        """★ 非成员**不能**读 —— 频道 ID 是自增整数，猜得出来。

        新闻里可能含只给本班看的导演公告，不能凭猜到的 ID 就拉走。
        """
        _payload, _headers, cid = await create_channel()
        _uid, outsider = await make_player("outsider")
        await self._add_news(session, channel_id=cid, content="内部公告", ts=1)

        resp = await client.get("/api/channel/" + str(cid) + "/news", headers=outsider)
        assert resp.status_code == 403, resp.text

    async def test_requires_auth(self, client, create_channel):
        """未登录 → 401。"""
        _payload, _headers, cid = await create_channel()
        resp = await client.get("/api/channel/" + str(cid) + "/news")
        assert resp.status_code == 401

    async def test_channel_isolated(self, client, session, create_channel, make_player):
        """★ 只返回本频道的新闻，**不含 Mode A 全局新闻**。

        全局新闻（channel_id 为 NULL）描述的是 Mode A 的行情，
        而 Mode B/C 每个频道一套价 —— 混进来会出现
        「新闻说数学崩了，但本频道数学还在涨」这种矛盾。
        """
        payload_a, _headers, cid_a = await create_channel(name="一班")
        _payload_b, _headers_b, cid_b = await create_channel(
            name="二班", director_name="chan_dir2"
        )

        _uid, headers = await make_player("iso_reader")
        await client.post(
            "/api/channel/join", json={"invite_code": payload_a["invite_code"]}, headers=headers
        )

        await self._add_news(session, channel_id=cid_a, content="一班的事", ts=1000)
        await self._add_news(session, channel_id=cid_b, content="二班的事", ts=1000)
        # Mode A 全局新闻（channel_id = None）
        await self._add_news(session, channel_id=None, content="全局事件", ts=1000)

        body = (await client.get("/api/channel/" + str(cid_a) + "/news", headers=headers)).json()
        contents = [item["content"] for item in body["items"]]

        assert contents == ["一班的事"], contents

    async def test_pagination(self, client, session, create_channel, make_player):
        """limit / offset 生效，且 total 是**总数**（不受 limit 影响）。"""
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("page_reader")
        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        for index in range(5):
            await self._add_news(session, channel_id=cid, content=f"n{index}", ts=1000 + index)

        base = "/api/channel/" + str(cid) + "/news"
        page = (await client.get(base + "?limit=2&offset=0", headers=headers)).json()
        assert page["count"] == 2
        assert page["total"] == 5, "total 必须是全量条数，否则无法显示「仅显示最近 N 条」"

        page2 = (await client.get(base + "?limit=2&offset=2", headers=headers)).json()
        assert page2["count"] == 2
        # 两页不重叠
        first_ids = {item["id"] for item in page["items"]}
        second_ids = {item["id"] for item in page2["items"]}
        assert first_ids.isdisjoint(second_ids)

    async def test_same_ts_stable_order(self, client, session, create_channel, make_player):
        """★ 同一毫秒的多条新闻顺序稳定（次键 id 倒序）。

        一次事件会生成多条共用同一 ts 的新闻；
        若不设次键，顺序会随数据库实现而变 ——
        表现为「刷新一下新闻顺序就换了」。
        """
        payload, _headers, cid = await create_channel()
        _uid, headers = await make_player("stable_reader")
        await client.post(
            "/api/channel/join", json={"invite_code": payload["invite_code"]}, headers=headers
        )

        same_ts = 1_700_000_000_000
        for index in range(3):
            await self._add_news(session, channel_id=cid, content=f"同刻{index}", ts=same_ts)

        base = "/api/channel/" + str(cid) + "/news"
        first = (await client.get(base, headers=headers)).json()
        second = (await client.get(base, headers=headers)).json()

        assert [i["id"] for i in first["items"]] == [i["id"] for i in second["items"]]
        # 同一 ts 内按 id 倒序（后写的在前）
        ids = [i["id"] for i in first["items"]]
        assert ids == sorted(ids, reverse=True)

    async def test_empty_channel_returns_empty(self, client, create_channel):
        """没有新闻时返回空列表 + total=0（而不是 404）。"""
        _payload, headers, cid = await create_channel()

        body = (await client.get("/api/channel/" + str(cid) + "/news", headers=headers)).json()
        assert body["items"] == []
        assert body["count"] == 0
        assert body["total"] == 0

    async def test_unknown_channel_404(self, client, create_channel):
        """不存在的频道 → 404（而不是空列表）。"""
        _payload, headers, _cid = await create_channel()
        resp = await client.get("/api/channel/999999/news", headers=headers)
        assert resp.status_code == 404

    async def test_fields_complete_and_ms(self, client, session, create_channel):
        """字段齐全，且 ts 是**毫秒**（与全系统 tick / WS 信封一致）。"""
        _payload, headers, cid = await create_channel()
        ts = 1_700_000_000_123
        await self._add_news(
            session, channel_id=cid, content="字段检查", ts=ts, symbol="MAT", source="event"
        )

        item = (
            await client.get("/api/channel/" + str(cid) + "/news", headers=headers)
        ).json()["items"][0]

        assert set(item.keys()) == {
            "id",
            "channel_id",
            "content",
            "symbol",
            "source",
            # ★ 本轮新增：信号分级（signal / flavor）。
            # 这条严格“字段集相等”的断言因此失效一次 —— 这正是它存在的意义：
            # 合同变更必须显式更新，而不是默默通过。
            "kind",
            "ts",
        }
        assert item["symbol"] == "MAT"
        assert item["source"] == "event"
        assert item["ts"] == ts, "ts 必须是毫秒原值（本项目唯一的秒边界在 K 线）"
        assert isinstance(item["ts"], int)
        # 手写插入（未指定 kind）→ 默认 signal（安全侧，见 models/news.py 说明）
        assert item["kind"] == "signal"

    async def test_limit_over_max_422(self, client, create_channel):
        """limit 超上限 → 422（与其它列表接口一致的 Query 校验）。"""
        _payload, headers, cid = await create_channel()
        resp = await client.get("/api/channel/" + str(cid) + "/news?limit=9999", headers=headers)
        assert resp.status_code == 422

    async def test_route_not_eaten_by_channel_id(self, client, create_channel):
        """★ 路由顺序回归：子路径不会被单段路径 /{channel_id} 吃掉。

        本文件其它用例踩过「/mine 被 /{channel_id} 吃掉」的坑，
        因此给每条子路径都补一条回归。
        """
        _payload, headers, cid = await create_channel()
        resp = await client.get("/api/channel/" + str(cid) + "/news", headers=headers)

        assert resp.status_code == 200, f"路由被吃掉了：{resp.status_code} {resp.text}"
        # 返回的必须是新闻列表结构，而不是频道详情
        assert "items" in resp.json()

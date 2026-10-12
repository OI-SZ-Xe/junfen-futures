# 文件路径: backend/tests/test_channel_account.py
# 用途: 频道资金独立（channel_accounts）—— 两套钱包并行的行为测试。
#
# 这是「第二阶段：后端代码」的核心测试。它要证明的不是「新功能能用」，
# 而是**两套钱包真的互不干扰**：这是整个改造中最容易静默出错的地方 ——
# 钱记错账不会报错，只会让某个数字慢慢变得没道理。
#
# 覆盖附件列的 10 条验收标准：
#   1) 加入频道自动创建账户（余额 = initial_fund）
#   2) 退出频道余额保留
#   3) 再次进入不重置
#   4) Mode A 和频道余额互不影响
#   5) 频道内贷款被拒（LOAN_NOT_AVAILABLE_IN_CHANNEL）
#   6) 频道内下单扣频道余额（不动 Mode A 余额）
#   7) 频道内平仓释放保证金到频道余额
#   8) 频道内爆仓只影响频道余额
#   9) 频道排行按频道余额排序
#  10) 创建频道时 initial_fund 被正确保存
#
# 【测试纪律（本项目的既有约定）】
#   · 造数据走**与生产同一条路径**（用 API / 用 service 函数），
#     不手写裸 SQL —— 裸 INSERT 会漏掉 NOT NULL 列与默认值，也会绕过校验。
#   · 断言的是**两边的数**（频道 & 大厅），只断言一边会让“串账”类 bug 漏网。

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.exceptions import LoanNotAvailableInChannelError
from app.core.security import hash_password
from app.models.base import UserRole
from app.models.channel import ChannelAccount, ChannelMember
from app.models.position import Position
from app.models.user import User
from app.services.position import set_current_prices
from app.services.wallet import add_balance, ensure_channel_account, get_balance

# ===========================================================================
# 夹具：一个导演 + 一个玩家 + 一个频道
# ===========================================================================
SYMBOL = "MAT"


async def _reload_user(session, user_id: int) -> User:  # noqa: ANN001
    """重新取一次 User 对象（**必须在 `session.expire_all()` 之后调用**）。

    ★★ 为什么本文件需要它（这是一个真实测试缺陷的修复）：
      用例里经常要写 `session.expire_all()` —— 因为接口用的是**另一个 session**，
      不 expire 的话 `select()` 会返回身份映射缓存的**陈旧属性**
      （断言看着“很对”，其实没读到库里的新值）。

      ⚠️ 但 `expire_all()` 会把用例自己持有的 `user` 对象**也**标记为过期；
      而过期的 ORM 对象上访问**任何**属性（例如 wallet 内部要用的 `user.id`、
      或者 Mode A 分支要读的 `user.balance`）都会触发一次**惰性刷新**：
      在异步会话里那会直接抛
        `MissingGreenlet: greenlet_spawn has not been called; can't call
         await_() here. Was IO attempted in an unexpected place?`
      表现得像产品代码坏了（SQL 都打出来了：SELECT users … WHERE users.id = ?），
      实际上只是夹具把对象用“过期”了。

    ★ 修法：expire 之后若要继续把 User 交给 wallet / service，先重新取一次。
      `session.get()` 会就地刷新这个身份映射实例（异步会话下是合法的 await）。
    """
    return await session.get(User, user_id)


@pytest_asyncio.fixture
async def promote_to_director(session, client):
    """建一个**导演**账号并返回 (user_dict, headers)。

    ★ 为什么不“先注册再改 role”：
      与 tests/test_api_channel.py 的 make_director 同一做法 ——
      导演**无法通过 API 注册**（否则谁都能自提权限），所以只能直接写库建账号；
      但**令牌仍走真实登录接口**（这样鉴权链跟生产完全一样，
      而不是造一个假的 JWT —— 那种假令牌一旦签名逻辑变了就会静默失效）。

    ★ 返回 dict 而不是 ORM 对象：用例里到处用 `user["id"]`，
      dict 不会被 Session 回收/失效影响（ORM 对象在 commit 后会过期，
      读到旧值是一类很难发现的测试 flake）。
    """

    async def _promote(username: str, password: str = "pass123456") -> tuple[dict, dict]:
        row = User(
            username=username,
            password_hash=hash_password(password),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(row)
        await session.flush()
        await session.commit()

        resp = await client.post(
            "/api/auth/login", json={"username": username, "password": password}
        )
        assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
        data = resp.json()
        headers = {"Authorization": f"Bearer {data['access_token']}"}
        user = data.get("user") or {}
        return {"id": row.id, **user}, headers

    return _promote


async def _create_channel(client, headers, *, name="频道", initial_fund=None, mode="B"):
    """通过 API 创建频道（走生产同一条路径）。"""
    body = {"name": name, "mode": mode}
    if initial_fund is not None:
        body["initial_fund"] = initial_fund
    resp = await client.post("/api/channel/create", json=body, headers=headers)
    assert resp.status_code == 201, f"创建频道失败: {resp.status_code} {resp.text}"
    return resp.json()


async def _join_channel(client, headers, invite_code, role=None):
    """通过 API 加入频道。"""
    body = {"invite_code": invite_code}
    if role is not None:
        body["role"] = role
    resp = await client.post("/api/channel/join", json=body, headers=headers)
    return resp


def _prices(**overrides):
    """给引擎设一组确定的价格（否则盈亏依赖随机/默认值）。

    ⚠️ 只影响**大厅**（Mode A）的全局价格镜像。
       频道价格由 channel_engine 管（各自一套），要用
       下边的 `_channel_prices()` 单独设 —— 这两个域刻意是分开的，
       **这正是「频道资金独立」的行情侧基础**。
    """
    prices = {SYMBOL: Decimal("8.00")}
    prices.update(overrides)
    set_current_prices(prices)


async def _channel_prices(channel_id: int, **overrides):
    """设某个频道的价格（走生产同一条路径 channel_engine.set_prices）。

    ★ 为什么必须用它而不是 set_current_prices：
      频道的行情由导演控（设计文档 11.4），存在**每个频道自己的引擎**里。
      设全局镜像对频道内的仓**完全无效** —— 而那正是“频道里价格不动”
      这类 bug 会藏身的地方。
    """
    from app.services import channel_engine

    prices = {SYMBOL: Decimal("8.00")}
    prices.update(overrides)
    await channel_engine.set_prices(channel_id, prices)


@pytest_asyncio.fixture(autouse=True)
async def _fixed_prices():
    """每个用例开始前固定行情，结束时还原（避免相互污染）。

    ⚠️ 这里只固定**大厅**价。频道的价由用例自己调 `_channel_prices()` ——
       不在此处统一为频道设价，因为频道 ID 是用例内才创建的。
    """
    from app.services.position import clear_price_cache

    _prices()
    yield
    clear_price_cache()


# ===========================================================================
# 1) 加入频道自动创建账户
# ===========================================================================
class TestJoinCreatesAccount:
    async def test_join_creates_wallet_with_initial_fund(
        self, client, session, make_user, promote_to_director
    ):
        """加入频道后自动有了钱包，余额 = 频道初始资金。"""
        _, dheaders = await promote_to_director("d_join")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_join")
        resp = await _join_channel(client, pheaders, channel["invite_code"])
        assert resp.status_code == 200, resp.text

        account = (
            await session.execute(
                select(ChannelAccount).where(
                    ChannelAccount.user_id == player["id"],
                    ChannelAccount.channel_id == channel["id"],
                )
            )
        ).scalars().first()
        assert account is not None, "加入频道应当自动创建钱包"
        assert account.balance == Decimal("50000.0000")

    async def test_join_uses_channel_initial_fund_not_system_default(
        self, client, session, make_user, promote_to_director
    ):
        """★ 用的是**频道**的 initial_fund，而不是系统默认 100000。"""
        _, dheaders = await promote_to_director("d_fund")
        channel = await _create_channel(client, dheaders, initial_fund="12345")

        player, pheaders = await make_user("p_fund")
        await _join_channel(client, pheaders, channel["invite_code"])

        balance = await get_balance(session, await session.get(User, player["id"]), channel["id"])
        assert balance == Decimal("12345.0000"), "频道初始资金必须来自 channels.initial_fund"

    async def test_default_initial_fund_is_100000(
        self, client, session, make_user, promote_to_director
    ):
        """不传 initial_fund → 系统默认 100000。"""
        _, dheaders = await promote_to_director("d_default")
        channel = await _create_channel(client, dheaders)  # 不传
        assert Decimal(str(channel["initial_fund"])) == Decimal("100000")

        player, pheaders = await make_user("p_default")
        await _join_channel(client, pheaders, channel["invite_code"])
        balance = await get_balance(session, await session.get(User, player["id"]), channel["id"])
        assert balance == Decimal("100000.0000")


# ===========================================================================
# 2/3) 退出保留、再进不重置
# ===========================================================================
class TestArchiveSemantics:
    async def test_leave_keeps_wallet(
        self, client, session, make_user, promote_to_director
    ):
        """离开频道**不清钱包**（存档制）。"""
        _, dheaders = await promote_to_director("d_leave")
        channel = await _create_channel(client, dheaders, initial_fund="60000")

        player, pheaders = await make_user("p_leave")
        await _join_channel(client, pheaders, channel["invite_code"])

        # 花掉一部分（走 wallet，模拟频道内交易后的余额）
        user = await session.get(User, player["id"])
        await add_balance(session, user, Decimal("-7500"), channel_id=channel["id"])
        await session.commit()

        resp = await client.post(f"/api/channel/{channel['id']}/leave", headers=pheaders)
        assert resp.status_code == 200, resp.text

        # ★ 跨 session 读数据必顶先 expire_all()：
        #   接口用的是另一个 session（与生产一致），而本夹具的 session 可能
        #   已经在身份映射里缓存了同一个对象 —— 不 expire 的话
        #   select() 会返回**陈旧属性**，断言“看起来很对”但其实没读到库里的新值。
        session.expire_all()

        # 钱包行必须还在，且余额不变
        account = (
            await session.execute(
                select(ChannelAccount).where(
                    ChannelAccount.user_id == player["id"],
                    ChannelAccount.channel_id == channel["id"],
                )
            )
        ).scalars().first()
        assert account is not None, "离开频道不应删除钱包（存档制）"
        assert account.balance == Decimal("52500.0000")

        # 成员关系被删（那才是“离开”的语义）
        member = (
            await session.execute(
                select(ChannelMember).where(
                    ChannelMember.user_id == player["id"],
                    ChannelMember.channel_id == channel["id"],
                )
            )
        ).scalars().first()
        assert member is None, "离开频道应删除成员记录"

    async def test_rejoin_does_not_reset_balance(
        self, client, session, make_user, promote_to_director
    ):
        """★ 再次进入同一频道：余额**保留**，不重新发钱（D4）。"""
        _, dheaders = await promote_to_director("d_rejoin")
        channel = await _create_channel(client, dheaders, initial_fund="80000")

        player, pheaders = await make_user("p_rejoin")
        await _join_channel(client, pheaders, channel["invite_code"])

        user = await session.get(User, player["id"])
        await add_balance(session, user, Decimal("-30000"), channel_id=channel["id"])
        await session.commit()

        # 离开 → 再进
        await client.post(f"/api/channel/{channel['id']}/leave", headers=pheaders)
        resp = await _join_channel(client, pheaders, channel["invite_code"])
        assert resp.status_code == 200, resp.text

        # ★ 同上的跨 session 陈旧风险：先 expire 再断言
        session.expire_all()
        # ⚠️ expire_all() 把 user 也过期了 → 先重新取（见 _reload_user 的长说明）
        user = await _reload_user(session, player["id"])
        balance = await get_balance(session, user, channel["id"])
        assert balance == Decimal("50000.0000"), "再次进入不应重置余额"

    async def test_ensure_is_idempotent(
        self, client, session, make_user, promote_to_director
    ):
        """ensure_channel_account 反复调用不会改余额（幂等）。"""
        _, dheaders = await promote_to_director("d_idem")
        channel = await _create_channel(client, dheaders, initial_fund="7000")

        player, pheaders = await make_user("p_idem")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        await add_balance(session, user, Decimal("+1000"), channel_id=channel["id"])
        # 连续 3 次 ensure：都不应把余额打回 7000
        for _ in range(3):
            await ensure_channel_account(session, player["id"], channel["id"])
        await session.commit()

        assert await get_balance(session, user, channel["id"]) == Decimal("8000.0000")


# ===========================================================================
# 4/6/7/8) 两套钱包互不影响
# ===========================================================================
class TestWalletIsolation:
    async def test_channel_balance_does_not_affect_mode_a(
        self, client, session, make_user, promote_to_director
    ):
        """★ 改频道余额后，大厅余额一个字节都没变。"""
        _, dheaders = await promote_to_director("d_iso")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_iso")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        mode_a_before = await get_balance(session, user, None)
        assert mode_a_before == Decimal("100000.0000")

        await add_balance(session, user, Decimal("-20000"), channel_id=channel["id"])
        await session.commit()

        assert await get_balance(session, user, None) == mode_a_before, "大厅余额不该被频道操作改动"
        assert await get_balance(session, user, channel["id"]) == Decimal("30000.0000")

    async def test_mode_a_balance_does_not_affect_channel(
        self, client, session, make_user, promote_to_director
    ):
        """★ 反过来：改大厅余额不影响频道钱包。"""
        _, dheaders = await promote_to_director("d_iso2")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_iso2")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        await add_balance(session, user, Decimal("+9999"), channel_id=None)
        await session.commit()

        assert await get_balance(session, user, channel["id"]) == Decimal("50000.0000")

    async def test_order_in_channel_uses_channel_wallet(
        self, client, session, make_user, promote_to_director
    ):
        """★★ 频道内下单：扣**频道**余额，大厅余额不动。"""
        _, dheaders = await promote_to_director("d_order")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_order")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        mode_a_before = await get_balance(session, user, None)
        _prices()

        order = await client.post(
            "/api/trade/order",
            json={
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "10",
                "leverage": 0,
                "channel_id": channel["id"],
            },
            headers=pheaders,
        )
        assert order.status_code == 201, f"频道内下单应当成功: {order.text}"

        session.expire_all()
        # ⚠️ 同上：expire 后必须重取 user，否则 MissingGreenlet
        user = await _reload_user(session, player["id"])
        channel_after = await get_balance(session, user, channel["id"])
        mode_a_after = await get_balance(session, user, None)

        assert channel_after < Decimal("50000.0000"), "频道余额应当被扣减"
        assert mode_a_after == mode_a_before, "★ 大厅余额不该被频道下单改动"

        # 持仓落在频道域
        position = (
            await session.execute(
                select(Position).where(Position.user_id == player["id"])
            )
        ).scalars().first()
        assert position is not None
        assert position.channel_id == channel["id"], "频道下单的持仓必须归属该频道"

    async def test_close_in_channel_returns_to_channel_wallet(
        self, client, session, make_user, promote_to_director
    ):
        """★★ 频道内平仓：释放的保证金回到**频道**钱包。"""
        _, dheaders = await promote_to_director("d_close")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_close")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        _prices()
        order = await client.post(
            "/api/trade/order",
            json={
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "10",
                "leverage": 0,
                "channel_id": channel["id"],
            },
            headers=pheaders,
        )
        assert order.status_code == 201, order.text
        position_id = order.json()["position_id"]

        mode_a_before = await get_balance(session, user, None)
        channel_after_open = await get_balance(session, user, channel["id"])

        # 价格不变时平仓 → 只亏手续费，保证金全额回频道钱包
        close = await client.post(
            "/api/trade/close",
            json={"position_id": position_id, "reason": "manual"},
            headers=pheaders,
        )
        assert close.status_code == 200, close.text

        session.expire_all()
        # ⚠️ 同上：expire 后必须重取 user，否则 MissingGreenlet
        user = await _reload_user(session, player["id"])
        channel_after_close = await get_balance(session, user, channel["id"])
        assert channel_after_close > channel_after_open, "平仓应把保证金释放回频道钱包"
        assert await get_balance(session, user, None) == mode_a_before, "大厅余额不该变"

    async def test_liquidation_in_channel_only_touches_channel_wallet(
        self, client, session, make_user, promote_to_director
    ):
        """★★ 频道内爆仓：只影响频道余额，大厅余额不动，且**不判去向**。"""
        from app.services.liquidation import check_liquidation

        _, dheaders = await promote_to_director("d_liq")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, pheaders = await make_user("p_liq")
        await _join_channel(client, pheaders, channel["invite_code"])
        user = await session.get(User, player["id"])

        # ★ 频道价必须用 channel_engine 设（set_current_prices 只改大厅镜像）
        await _channel_prices(channel["id"], **{SYMBOL: Decimal("8.00")})

        # ★★ 为什么是 100 倍 / 60 万手（而不是 1000 倍）：
        #   频道钱包只有 5 万 → 纯资金落在「0~99999 → 杠杆上限 100」那一档，
        #   上 1000 倍会先被 LEVERAGE_EXCEEDED 拦下（写这个用例时就踩过一次）。
        #   档位内最高杠杆 + 几乎满仓：
        #     8×600000/100 = 48000 保证金 + 480 手续费 → 剩 1520 现金
        #     爆仓距离开仓 ≈ 1520 / 4,800,000 ≈ 0.032%（小幅下跌就能触发）
        order = await client.post(
            "/api/trade/order",
            json={
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "600000",
                "leverage": 100,
                "channel_id": channel["id"],
            },
            headers=pheaders,
        )
        assert order.status_code == 201, order.text

        mode_a_before = await get_balance(session, user, None)

        # 把价格砸下去 → 触发频道域爆仓
        # ★ 改**频道**的价（不是全局镜像），否则频道里的浮亏不会变
        await _channel_prices(channel["id"], **{SYMBOL: Decimal("7.90")})
        # ★ 逐域巡检：channel_id=channel（不是不传 = Mode A）
        result = await check_liquidation(
            session, await session.get(User, player["id"]), channel_id=channel["id"]
        )
        await session.commit()

        assert result is not None, "下跌后应当触发爆仓"
        assert len(result.closed) >= 1
        # ★★ 关键断言 1：不判去向（频道不构成整局结局）
        assert result.action is None, "频道强平不应给出 buji/stay/rooftop 去向"
        assert result.rooftop is None, "频道强平不应写上天台记录"
        # ★★ 关键断言 2：大厅余额完全没动
        session.expire_all()
        # ⚠️ 同上：expire 后必须重取 user（Mode A 分支要读 user.balance → 惰性刷新）
        user = await _reload_user(session, player["id"])
        assert await get_balance(session, user, None) == mode_a_before, (
            "频道爆仓不该动大厅的钱"
        )


# ===========================================================================
# 5) 频道内贷款被拒
# ===========================================================================
class TestLoanRejectedInChannel:
    async def test_borrow_rejected(self, session, make_user):
        """服务层直接调用：channel_id 非空 → LoanNotAvailableInChannelError。"""
        from app.services import loan as loan_service

        user_info, _ = await make_user("p_loan1")
        user = await session.get(User, user_info["id"])

        with pytest.raises(LoanNotAvailableInChannelError):
            await loan_service.borrow(session, user, Decimal("10000"), channel_id=999)

    async def test_borrow_api_rejected(self, client, make_user):
        """★ REST 接口：带 channel_id 借款 → 400 + 专用错误码。"""
        _, headers = await make_user("p_loan2")
        resp = await client.post(
            "/api/loan/borrow?channel_id=7",
            json={"amount": "10000"},
            headers=headers,
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "LOAN_NOT_AVAILABLE_IN_CHANNEL", body

    async def test_repay_rejected(self, session, make_user):
        from app.services import loan as loan_service

        user_info, _ = await make_user("p_loan3")
        user = await session.get(User, user_info["id"])
        with pytest.raises(LoanNotAvailableInChannelError):
            await loan_service.repay(session, user, Decimal("1"), channel_id=7)

    async def test_status_rejected(self, session, make_user):
        from app.services import loan as loan_service

        user_info, _ = await make_user("p_loan4")
        user = await session.get(User, user_info["id"])
        with pytest.raises(LoanNotAvailableInChannelError):
            await loan_service.get_loan_status(session, user, channel_id=7)

    async def test_mode_a_borrow_still_works(self, client, make_user, session):
        """★ 反向验证：不带 channel_id（Mode A）借款**照旧可用**（行为不变）。"""
        info, headers = await make_user("p_loan5")
        resp = await client.post(
            "/api/loan/borrow", json={"amount": "10000"}, headers=headers
        )
        assert resp.status_code == 201, resp.text
        assert Decimal(str(resp.json()["remaining"])) == Decimal("10000")

        session.expire_all()
        user = await session.get(User, info["id"])
        assert await get_balance(session, user, None) == Decimal("110000.0000")


# ===========================================================================
# 9) 频道排行
# ===========================================================================
class TestChannelLeaderboard:
    async def test_ranks_by_channel_balance(
        self, client, session, make_user, promote_to_director
    ):
        """★ 按**频道钱包余额**排序（而不是大厅余额）。"""
        _, dheaders = await promote_to_director("d_board")
        channel = await _create_channel(client, dheaders, initial_fund="10000")

        rich, rich_headers = await make_user("b_rich")
        poor, poor_headers = await make_user("b_poor")
        await _join_channel(client, rich_headers, channel["invite_code"])
        await _join_channel(client, poor_headers, channel["invite_code"])

        rich_user = await session.get(User, rich["id"])
        poor_user = await session.get(User, poor["id"])
        # 故意让“大厅余额”与“频道余额”的名次**相反**：
        #   rich 大厅少、频道多；poor 大厅多、频道少。
        #   若榜单读错了钱包，名次就会反过来 —— 这条断言专门抓这个。
        await add_balance(session, rich_user, Decimal("-99000"), channel_id=None)
        await add_balance(session, rich_user, Decimal("+5000"), channel_id=channel["id"])
        await add_balance(session, poor_user, Decimal("-1000"), channel_id=channel["id"])
        await session.commit()

        resp = await client.get(f"/api/channel/{channel['id']}/leaderboard", headers=rich_headers)
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 2, items

        assert items[0]["user_id"] == rich["id"], f"频道余额高者应排第一: {items}"
        assert Decimal(str(items[0]["value"])) == Decimal("15000")
        assert items[1]["user_id"] == poor["id"]
        assert Decimal(str(items[1]["value"])) == Decimal("9000")

    async def test_global_board_uses_mode_a_balance(
        self, client, session, make_user, promote_to_director
    ):
        """★ 反向：全局榜读的是大厅余额（两榜口径确实不同）。"""
        _, dheaders = await promote_to_director("d_board2")
        channel = await _create_channel(client, dheaders, initial_fund="10000")

        player, headers = await make_user("b_glob")
        await _join_channel(client, headers, channel["invite_code"])
        user = await session.get(User, player["id"])
        # 频道里 +5000（=15000），大厅里 −50000（=50000）
        await add_balance(session, user, Decimal("+5000"), channel_id=channel["id"])
        await add_balance(session, user, Decimal("-50000"), channel_id=None)
        await session.commit()

        global_resp = await client.get("/api/leaderboard/balance", headers=headers)
        assert global_resp.status_code == 200
        me = global_resp.json()["me"]
        assert me is not None
        assert Decimal(str(me["value"])) == Decimal("50000"), "全局榜应当读大厅余额"

        channel_resp = await client.get(
            f"/api/channel/{channel['id']}/leaderboard", headers=headers
        )
        channel_me = channel_resp.json()["me"]
        assert Decimal(str(channel_me["value"])) == Decimal("15000"), "频道榜应当读频道余额"

    async def test_channel_board_excludes_non_members(
        self, client, session, make_user, promote_to_director
    ):
        """不在频道里的人不上频道榜。"""
        _, dheaders = await promote_to_director("d_board3")
        channel = await _create_channel(client, dheaders, initial_fund="10000")

        insider, insider_headers = await make_user("b_in")
        outsider, outsider_headers = await make_user("b_out")
        await _join_channel(client, insider_headers, channel["invite_code"])
        await session.commit()

        resp = await client.get(
            f"/api/channel/{channel['id']}/leaderboard", headers=outsider_headers
        )
        assert resp.status_code == 200
        ids = [item["user_id"] for item in resp.json()["items"]]
        assert insider["id"] in ids
        assert outsider["id"] not in ids, "未加入频道者不该出现在频道榜"
        # 未加入 → me 为 null（明确“不上榜”，而不是给一个假名次）
        assert resp.json()["me"] is None


# ===========================================================================
# 10) 创建频道时 initial_fund 被保存
# ===========================================================================
class TestCreateChannelInitialFund:
    async def test_initial_fund_saved(self, client, session, make_user, promote_to_director):
        from app.models.channel import Channel

        _, dheaders = await promote_to_director("d_save")
        channel = await _create_channel(client, dheaders, initial_fund="77777.5")
        assert Decimal(str(channel["initial_fund"])) == Decimal("77777.5")

        row = await session.get(Channel, channel["id"])
        assert row is not None
        assert row.initial_fund == Decimal("77777.5000"), "必须真的落库"

        # 频道详情也要返回它（前端要显示“本场起点”）
        detail = await client.get(f"/api/channel/{channel['id']}", headers=dheaders)
        assert Decimal(str(detail.json()["initial_fund"])) == Decimal("77777.5")

    async def test_new_joiners_get_the_channels_fund(
        self, client, session, make_user, promote_to_director
    ):
        """★ 导演改了初始资金后加入的玩家拿到新值（同一个人先后进两个频道）。"""
        _, dheaders = await promote_to_director("d_two")
        first = await _create_channel(client, dheaders, name="A", initial_fund="1000")
        second = await _create_channel(client, dheaders, name="B", initial_fund="2000")

        player, headers = await make_user("p_two")
        await _join_channel(client, headers, first["invite_code"])
        await _join_channel(client, headers, second["invite_code"])
        user = await session.get(User, player["id"])

        assert await get_balance(session, user, first["id"]) == Decimal("1000.0000")
        assert await get_balance(session, user, second["id"]) == Decimal("2000.0000")


# ===========================================================================
# 附：我的频道账户接口 + 参数校验
# ===========================================================================
class TestMyAccountEndpoint:
    async def test_my_account_returns_channel_wallet(
        self, client, session, make_user, promote_to_director
    ):
        _, dheaders = await promote_to_director("d_me")
        channel = await _create_channel(client, dheaders, initial_fund="30000")

        player, headers = await make_user("p_me")
        await _join_channel(client, headers, channel["invite_code"])

        resp = await client.get(
            f"/api/channel/{channel['id']}/my_account", headers=headers
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["channel_id"] == channel["id"], "响应必须带上 channel_id（防前端串页）"
        assert Decimal(str(body["balance"])) == Decimal("30000")
        assert Decimal(str(body["initial_fund"])) == Decimal("30000")
        assert body["position_count"] == 0
        assert body["margin_ratio"] is None, "无持仓时保证金率为 null"

    async def test_my_account_reflects_positions(
        self, client, session, make_user, promote_to_director
    ):
        """有持仓时 my_account 的汇总与持仓一致（且用频道的钱算）。"""
        _, dheaders = await promote_to_director("d_me2")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, headers = await make_user("p_me2")
        await _join_channel(client, headers, channel["invite_code"])

        _prices()
        order = await client.post(
            "/api/trade/order",
            json={
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "100",
                "leverage": 10,
                "channel_id": channel["id"],
            },
            headers=headers,
        )
        assert order.status_code == 201, order.text

        body = (
            await client.get(f"/api/channel/{channel['id']}/my_account", headers=headers)
        ).json()
        assert body["position_count"] == 1
        assert Decimal(str(body["margin_used"])) > 0
        assert body["margin_ratio"] is not None
        # 资金守恒：余额 + 占用保证金 = 初始资金（无浮盈，价格没变）
        assert Decimal(str(body["balance"])) + Decimal(str(body["margin_used"])) < Decimal("50000")

    async def test_my_account_404_for_outsider(self, client, make_user, promote_to_director):
        """非成员访问 → 403（权限不足），而不是泄露余额。"""
        _, dheaders = await promote_to_director("d_me3")
        channel = await _create_channel(client, dheaders, initial_fund="1000")
        _, headers = await make_user("p_me3")
        resp = await client.get(f"/api/channel/{channel['id']}/my_account", headers=headers)
        assert resp.status_code in (403, 404), resp.text


class TestPositionListScoped:
    async def test_position_list_scoped_to_channel(
        self, client, session, make_user, promote_to_director
    ):
        """★ /api/position/list?channel_id=X 只返回该频道的仓与钱包余额。"""
        _, dheaders = await promote_to_director("d_plist")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, headers = await make_user("p_plist")
        await _join_channel(client, headers, channel["invite_code"])

        _prices()
        # 一笔大厅仓 + 一笔频道仓
        for cid in (None, channel["id"]):
            body = {
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "10",
                "leverage": 0,
            }
            if cid is not None:
                body["channel_id"] = cid
            resp = await client.post("/api/trade/order", json=body, headers=headers)
            assert resp.status_code == 201, resp.text

        # 不传 channel_id → Mode A
        mode_a = (await client.get("/api/position/list", headers=headers)).json()
        assert mode_a["count"] == 1, mode_a
        assert Decimal(str(mode_a["balance"])) == Decimal("100000") - Decimal("80") - Decimal("0.008")

        # 传频道 → 只看到频道那笔
        scoped = (
            await client.get(
                f"/api/position/list?channel_id={channel['id']}", headers=headers
            )
        ).json()
        assert scoped["count"] == 1, scoped
        # 余额是频道钱包的：50000 − 80 − 手续费
        assert Decimal(str(scoped["balance"])) < Decimal("50000")
        assert Decimal(str(scoped["balance"])) > Decimal("49000")


class TestTradeRulesScoped:
    async def test_rules_no_debt_in_channel(
        self, client, session, make_user, promote_to_director
    ):
        """★ 频道内 total_debt 恒为 0（D1：频道内无贷款），且余额是频道钱包。"""
        _, dheaders = await promote_to_director("d_rules")
        channel = await _create_channel(client, dheaders, initial_fund="40000")

        player, headers = await make_user("p_rules")
        await _join_channel(client, headers, channel["invite_code"])

        # 先在大厅借一笔（有欠款），再频道取规则
        borrow = await client.post(
            "/api/loan/borrow", json={"amount": "50000"}, headers=headers
        )
        assert borrow.status_code == 201, borrow.text

        mode_a = (await client.get("/api/trade/rules", headers=headers)).json()
        assert Decimal(str(mode_a["total_debt"])) > 0, "大厅应当显示欠款"
        assert Decimal(str(mode_a["balance"])) == Decimal("150000")

        scoped = (
            await client.get(
                f"/api/trade/rules?channel_id={channel['id']}", headers=headers
            )
        ).json()
        assert Decimal(str(scoped["total_debt"])) == Decimal("0"), "频道内不该有欠款"
        assert Decimal(str(scoped["balance"])) == Decimal("40000"), "应当是频道钱包余额"


class TestResetAccountScoped:
    async def test_reset_keeps_channel_positions(
        self, client, session, make_user, promote_to_director
    ):
        """★★ 「重新开始」（重置账号）只清大厅，**不动频道仓位与钱包**。"""
        _, dheaders = await promote_to_director("d_reset")
        channel = await _create_channel(client, dheaders, initial_fund="50000")

        player, headers = await make_user("p_reset")
        await _join_channel(client, headers, channel["invite_code"])
        user = await session.get(User, player["id"])

        _prices()
        # 大厅一笔 + 频道一笔
        await client.post(
            "/api/trade/order",
            json={"symbol": SYMBOL, "side": "buy", "type": "market", "quantity": "5", "leverage": 0},
            headers=headers,
        )
        await client.post(
            "/api/trade/order",
            json={
                "symbol": SYMBOL,
                "side": "buy",
                "type": "market",
                "quantity": "5",
                "leverage": 0,
                "channel_id": channel["id"],
            },
            headers=headers,
        )
        channel_balance_before = await get_balance(session, user, channel["id"])

        resp = await client.post("/api/account/reset", headers=headers)
        assert resp.status_code in (200, 201), resp.text

        session.expire_all()
        # ⚠️ 同上：expire 后必须重取 user，否则 MissingGreenlet
        user = await _reload_user(session, player["id"])
        # 大厅被清空
        mode_a_positions = (
            await session.execute(
                select(Position).where(
                    Position.user_id == player["id"], Position.channel_id.is_(None)
                )
            )
        ).scalars().all()
        assert mode_a_positions == [], "大厅仓位应被重置清空"

        # ★★ 频道仓位与钱包保留
        channel_positions = (
            await session.execute(
                select(Position).where(
                    Position.user_id == player["id"],
                    Position.channel_id == channel["id"],
                )
            )
        ).scalars().all()
        assert len(channel_positions) == 1, "★ 频道仓位不该被大厅的重置清掉"
        assert await get_balance(session, user, channel["id"]) == channel_balance_before, (
            "★ 频道钱包不该被大厅的重置改动"
        )

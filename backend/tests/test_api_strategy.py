# 文件路径: backend/tests/test_api_strategy.py
# 用途: AI 量化策略的 HTTP 接口测试（api/strategy.py）。
#
# 本文件守的是什么
# ------------------------------------------------------------------
#   · **权限**：只能操作自己的策略，“不是你的”必须是 404（不暴露存在性）；
#   · **二次密码**：入金/出金/解锁/创建都必须验密码；
#   · **状态机**：start/pause/resume/stop 的合法迁移，以及非法迁移必须报错；
#   · **资金隔离**：入金从主账户扣、出金回主账户，池子与余额是两笔钱；
#   · **唯一性**：每人同时最多 1 个活跃策略。
#
# 为什么这里用 client 而不是直接调服务层
# ------------------------------------------------------------------
#   这一层的价值恰恰在“装饰器 + 依赖 + 状态码 + 错误码”。直接调服务层
#   测不到“忘了加 CurrentUser”“错误码写错”“密码没校验”这些真实缺陷 ——
#   而它们都不会让代码跑不起来。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.base import StrategyStatus
from app.models.position import Position
from app.models.strategy import Strategy

pytestmark = pytest.mark.asyncio

PASSWORD = "pass123456"


# ===========================================================================
# 工具
# ===========================================================================
async def unlock(client, headers, code: str, password: str = PASSWORD):  # noqa: ANN001
    return await client.post(
        "/api/strategy/unlock",
        json={"strategy_code": code, "password": password},
        headers=headers,
    )


async def create(client, headers, code: str = "dual_ma", params=None, password: str = PASSWORD):  # noqa: ANN001
    return await client.post(
        "/api/strategy/create",
        json={"strategy_code": code, "params": params or {}, "password": password},
        headers=headers,
    )


async def deposit(client, headers, strategy_id: int, amount: str, password: str = PASSWORD):  # noqa: ANN001
    return await client.post(
        f"/api/strategy/{strategy_id}/deposit",
        json={"amount": amount, "password": password},
        headers=headers,
    )


async def withdraw(client, headers, strategy_id: int, amount: str, password: str = PASSWORD):  # noqa: ANN001
    return await client.post(
        f"/api/strategy/{strategy_id}/withdraw",
        json={"amount": amount, "password": password},
        headers=headers,
    )


# ===========================================================================
# 市场
# ===========================================================================
class TestMarket:
    async def test_returns_three_strategies(self, client, make_user):
        _user, headers = await make_user("market_user")
        resp = await client.get("/api/strategy/market", headers=headers)
        assert resp.status_code == 200
        data = resp.json()

        assert len(data["strategies"]) == 3
        codes = [item["code"] for item in data["strategies"]]
        assert codes == ["dual_ma", "bollinger", "multi_factor"]
        # 默认全部未解锁
        assert all(item["unlocked"] is False for item in data["strategies"])
        # 定价与需求一致
        by_code = {item["code"]: item for item in data["strategies"]}
        assert by_code["dual_ma"]["unlock_cost"] == 0
        assert by_code["bollinger"]["unlock_cost"] == 1000
        assert by_code["multi_factor"]["unlock_cost"] == 5000
        # 参数元信息齐全（前端据它渲染表单）
        assert len(by_code["dual_ma"]["params_meta"]) == 3
        assert len(by_code["multi_factor"]["params_meta"]) == 4

    async def test_requires_auth(self, client):
        resp = await client.get("/api/strategy/market")
        assert resp.status_code == 401


# ===========================================================================
# 解锁
# ===========================================================================
class TestUnlock:
    async def test_unlock_free_strategy(self, client, make_user):
        _user, headers = await make_user("unlock_free")
        resp = await unlock(client, headers, "dual_ma")
        assert resp.status_code == 201
        data = resp.json()
        by_code = {item["code"]: item for item in data["strategies"]}
        assert by_code["dual_ma"]["unlocked"] is True

    async def test_unlock_paid_deducts_balance(self, client, make_user):
        user, headers = await make_user("unlock_paid")
        resp = await unlock(client, headers, "bollinger")
        assert resp.status_code == 201

        me = await client.get("/api/auth/me", headers=headers)
        assert Decimal(str(me.json()["balance"])) == Decimal("99000")  # 100000 - 1000

    async def test_unlock_twice_conflict(self, client, make_user):
        """重复解锁 → 409，且**不重复扣钱**。"""
        _user, headers = await make_user("unlock_twice")
        assert (await unlock(client, headers, "bollinger")).status_code == 201
        resp = await unlock(client, headers, "bollinger")
        assert resp.status_code == 409
        assert resp.json()["code"] == "STRATEGY_ALREADY_UNLOCKED"

        me = await client.get("/api/auth/me", headers=headers)
        assert Decimal(str(me.json()["balance"])) == Decimal("99000")  # 只扣了一次

    async def test_unlock_wrong_password(self, client, make_user):
        _user, headers = await make_user("unlock_badpw")
        resp = await unlock(client, headers, "dual_ma", password="wrong-password")
        assert resp.status_code == 403
        assert resp.json()["code"] == "INVALID_PASSWORD"

    async def test_unlock_unknown_code(self, client, make_user):
        _user, headers = await make_user("unlock_unknown")
        resp = await unlock(client, headers, "not_a_strategy")
        assert resp.status_code == 404

    async def test_unlock_insufficient_balance(self, client, make_user, session):
        """余额不足 → INSUFFICIENT_BALANCE（**不是** STRATEGY_NOT_UNLOCKED）。"""
        user, headers = await make_user("unlock_poor")

        # 直接把余额清到 0（绕过下单校验，只为构造场景）
        from app.models.user import User

        db_user = await session.get(User, user["id"])
        db_user.balance = Decimal("10")
        await session.commit()

        resp = await unlock(client, headers, "multi_factor")  # 5000 币
        assert resp.status_code == 400
        assert resp.json()["code"] == "INSUFFICIENT_BALANCE"


# ===========================================================================
# 创建
# ===========================================================================
class TestCreate:
    async def test_create_requires_unlock(self, client, make_user):
        _user, headers = await make_user("create_locked")
        resp = await create(client, headers, "bollinger")
        assert resp.status_code == 403
        assert resp.json()["code"] == "STRATEGY_NOT_UNLOCKED"

    async def test_create_ok(self, client, make_user):
        _user, headers = await make_user("create_ok")
        await unlock(client, headers, "dual_ma")
        resp = await create(client, headers)
        assert resp.status_code == 201
        body = resp.json()
        assert body["strategy"]["status"] == "idle"
        assert body["strategy"]["margin_pool"] == 0
        # 参数默认值已补齐并落库
        assert body["strategy"]["params"]["short_sensitivity"] == 5

    async def test_create_invalid_params(self, client, make_user):
        _user, headers = await make_user("create_badparams")
        await unlock(client, headers, "dual_ma")
        resp = await create(client, headers, params={"short_sensitivity": 999})
        assert resp.status_code == 400
        assert resp.json()["code"] == "PARAMS_INVALID"

    async def test_create_second_active_conflict(self, client, make_user):
        """已有活跃策略 → 409 ACTIVE_STRATEGY_EXISTS。"""
        _user, headers = await make_user("create_twice")
        await unlock(client, headers, "dual_ma")
        first = (await create(client, headers)).json()["strategy"]

        # 入金并启动 → 变成 running（活跃）
        await deposit(client, headers, first["id"], "100")
        assert (
            await client.post(f"/api/strategy/{first['id']}/start", headers=headers)
        ).status_code == 200

        resp = await create(client, headers)
        assert resp.status_code == 409
        assert resp.json()["code"] == "ACTIVE_STRATEGY_EXISTS"

    async def test_create_wrong_password(self, client, make_user):
        _user, headers = await make_user("create_badpw")
        await unlock(client, headers, "dual_ma")
        resp = await create(client, headers, password="bad")
        assert resp.status_code == 403
        assert resp.json()["code"] == "INVALID_PASSWORD"


# ===========================================================================
# 入金 / 出金
# ===========================================================================
class TestDepositWithdraw:
    async def test_deposit_moves_money_between_wallets(self, client, make_user):
        """入金：主账户 −100，池子 +100。"""
        _user, headers = await make_user("deposit_ok")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]

        resp = await deposit(client, headers, sid, "100")
        assert resp.status_code == 200
        assert resp.json()["strategy"]["margin_pool"] == 100

        me = await client.get("/api/auth/me", headers=headers)
        assert Decimal(str(me.json()["balance"])) == Decimal("99900")

    async def test_withdraw_moves_money_back(self, client, make_user):
        _user, headers = await make_user("withdraw_ok")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        await deposit(client, headers, sid, "100")

        resp = await withdraw(client, headers, sid, "40")
        assert resp.status_code == 200
        assert resp.json()["strategy"]["margin_pool"] == 60

        me = await client.get("/api/auth/me", headers=headers)
        assert Decimal(str(me.json()["balance"])) == Decimal("99940")

    async def test_deposit_insufficient_balance(self, client, make_user):
        _user, headers = await make_user("deposit_poor")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        resp = await deposit(client, headers, sid, "999999999")
        assert resp.status_code == 400

    async def test_withdraw_blocked_when_has_position(
        self, client, make_user, session
    ):
        """★ 有持仓时出金 → STRATEGY_HAS_POSITION。

        不拦的话：出金后池子可能变负，而那笔仓已经没人管。
        """
        user, headers = await make_user("withdraw_pos")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        await deposit(client, headers, sid, "1000")

        # 直接造一笔该策略的持仓（走 API 下单太重，这里只测拦截）
        position = Position(
            user_id=user["id"],
            channel_id=None,
            symbol="MAT",
            side="long",
            quantity=Decimal("10"),
            entry_price=Decimal("8.1"),
            leverage=1,
            margin=Decimal("81"),
            maintenance_margin_rate=Decimal("0.001"),
            status="open",
            opened_at=datetime(2026, 1, 1),
            strategy_id=sid,
        )
        session.add(position)
        await session.commit()

        resp = await withdraw(client, headers, sid, "10")
        assert resp.status_code == 400
        assert resp.json()["code"] == "STRATEGY_HAS_POSITION"

    async def test_deposit_wrong_password(self, client, make_user):
        _user, headers = await make_user("deposit_badpw")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        resp = await deposit(client, headers, sid, "100", password="bad")
        assert resp.status_code == 403


# ===========================================================================
# 状态机
# ===========================================================================
class TestStateMachine:
    async def test_start_requires_pool_big_enough(self, client, make_user):
        """池子 < 单次算力 × 2 → POOL_TOO_SMALL（不是策略坏了）。"""
        _user, headers = await make_user("start_poor")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]

        resp = await client.post(f"/api/strategy/{sid}/start", headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "POOL_TOO_SMALL"

    async def test_full_lifecycle(self, client, make_user):
        """idle → running → paused → running → stopped。"""
        _user, headers = await make_user("lifecycle")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        await deposit(client, headers, sid, "100")

        assert (
            await client.post(f"/api/strategy/{sid}/start", headers=headers)
        ).json()["strategy"]["status"] == "running"
        assert (
            await client.post(f"/api/strategy/{sid}/pause", headers=headers)
        ).json()["strategy"]["status"] == "paused"
        assert (
            await client.post(f"/api/strategy/{sid}/resume", headers=headers)
        ).json()["strategy"]["status"] == "running"
        assert (
            await client.post(f"/api/strategy/{sid}/stop", headers=headers)
        ).json()["strategy"]["status"] == "stopped"

    async def test_pause_requires_running(self, client, make_user):
        _user, headers = await make_user("pause_idle")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        resp = await client.post(f"/api/strategy/{sid}/pause", headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "STRATEGY_CANNOT_START"

    async def test_stopped_is_terminal(self, client, make_user):
        """已停止的策略不能再启动（终态）。"""
        _user, headers = await make_user("stop_terminal")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        await deposit(client, headers, sid, "100")
        await client.post(f"/api/strategy/{sid}/start", headers=headers)
        await client.post(f"/api/strategy/{sid}/stop", headers=headers)

        resp = await client.post(f"/api/strategy/{sid}/start", headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "STRATEGY_CANNOT_START"


# ===========================================================================
# 详情 / 日志
# ===========================================================================
class TestDetail:
    async def test_detail_has_income_breakdown(self, client, make_user):
        """详情里的「盈亏构成」四项都要在（面板据此做合计校验）。"""
        _user, headers = await make_user("detail_ok")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        await deposit(client, headers, sid, "100")

        resp = await client.get(f"/api/strategy/{sid}", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["income"]) == {
            "deposited_total",
            "ai_cost",
            "trading_pnl",
            "occupied_margin",
            "pool_balance",
        }
        assert body["income"]["deposited_total"] == 100
        assert body["income"]["pool_balance"] == 100

    async def test_logs_endpoint(self, client, make_user):
        _user, headers = await make_user("logs_ok")
        await unlock(client, headers, "dual_ma")
        sid = (await create(client, headers)).json()["strategy"]["id"]
        resp = await client.get(f"/api/strategy/{sid}/logs?limit=10", headers=headers)
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)


# ===========================================================================
# 权限：不能操作别人的策略
# ===========================================================================
class TestOwnership:
    async def test_other_users_strategy_is_404(self, client, make_user):
        """★ 别人的策略一律 404（**不是** 403 —— 403 会暴露“这个 ID 存在”）。"""
        _alice, alice_headers = await make_user("alice_strategy")
        _bob, bob_headers = await make_user("bob_strategy")

        await unlock(client, alice_headers, "dual_ma")
        sid = (await create(client, alice_headers)).json()["strategy"]["id"]
        await deposit(client, alice_headers, sid, "100")

        # Bob 尝试各种操作
        for method, path, body in [
            ("get", f"/api/strategy/{sid}", None),
            ("get", f"/api/strategy/{sid}/logs", None),
            ("post", f"/api/strategy/{sid}/start", None),
            ("post", f"/api/strategy/{sid}/pause", None),
            ("post", f"/api/strategy/{sid}/deposit", {"amount": "10", "password": PASSWORD}),
            ("post", f"/api/strategy/{sid}/withdraw", {"amount": "10", "password": PASSWORD}),
            ("post", f"/api/strategy/{sid}/stop", None),
        ]:
            if body is None:
                resp = await getattr(client, method)(path, headers=bob_headers)
            else:
                resp = await getattr(client, method)(path, json=body, headers=bob_headers)
            assert resp.status_code == 404, f"{method} {path} 期望 404，实际 {resp.status_code}"
            assert resp.json()["code"] == "STRATEGY_NOT_FOUND"

    async def test_unknown_strategy_id_is_404(self, client, make_user):
        _user, headers = await make_user("unknown_sid")
        resp = await client.get("/api/strategy/999999", headers=headers)
        assert resp.status_code == 404

# 文件路径: backend/tests/test_api_account.py
# 用途: 账号重置（重新开始）的测试 —— POST /api/account/reset。
#
# 为什么单独一个文件
# ------------------------------------------------------------------
#   本接口是**破坏性**的（清持仓、免债务、改余额），且是设计文档 9.3 里
#   **被引用却从未实现**的功能（`users.reset_count` 列早就存在，
#   成就系统也有 reset 类判定，但没有任何代码会去改它）。
#   它值得一组边界清晰的测试：
#     1) 前置条件（必须资不抵债）
#     2) 重置到底改了什么、**没改什么**（尤其 banned 绝不能被动）
#     3) 归属安全（只能重置自己）
#     4) 成就联动（reset_count 自增并被成就系统读到）
#
# ★ 本文件最重要的一条：`test_does_not_unban`
#   如果重置顺手把 banned 清掉，被超级导演封禁的玩家只要点一下「重新开始」
#   就自己解封了 —— 封禁形同虚设。必须有用例钉住。

from __future__ import annotations

from decimal import Decimal

import pytest

ENDPOINT = "/api/account/reset"

INITIAL_BALANCE = Decimal("100000")


async def make_insolvent(session, username: str, *, to: str = "-5000"):
    """把账号做成「资不抵债」（余额为负）。

    直接用 DB 改余额是最短路径：真实里走到负余额要经历爆仓，
    那属于 liquidation 的测试范围（tests/test_liquidation*.py），
    这里只关心「余额为负时重置接口的行为」。

    :param session: 与 client 共用的同一个内存 SQLite 会话
    :param username: 目标账号名
    :param to: 要把余额改成多少（字符串，转成 Decimal 避免浮点误差）
    :return: 改完的 User 对象
    """
    from sqlalchemy import select

    from app.models.user import User

    user = (
        await session.execute(select(User).where(User.username == username))
    ).scalars().first()
    assert user is not None, f"账号 {username} 不存在"
    user.balance = Decimal(to)
    await session.commit()
    return user


# ===========================================================================
# 组 1：前置条件（必须资不抵债）
# ===========================================================================
class TestPrecondition:
    """验证目标：余额非负时**拒绝**重置。"""

    async def test_requires_auth(self, client):
        """未登录 → 401。"""
        resp = await client.post(ENDPOINT)
        assert resp.status_code == 401

    async def test_rejected_when_solvent(self, client, make_user):
        """★ 新账号余额 100000（为正）→ 拒绝，返回 RESET_NOT_ALLOWED。

        理由：重置会把余额恢复成 10 万并免掉欠款。若任何时候都能重置，
        玩家一亏损就点「重新开始」把亏损抹掉 —— 等于一个无成本的撤销键，
        模拟盘的风险教育意义会归零。
        """
        _, headers = await make_user("reset_solvent")

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "RESET_NOT_ALLOWED"

    async def test_rejection_carries_balance(self, client, make_user):
        """拒绝时把当前余额带回来（前端可据此显示「你还有 X，不能重开」）。"""
        _, headers = await make_user("reset_solvent2")
        body = (await client.post(ENDPOINT, headers=headers)).json()
        assert body["detail"]["balance"] == pytest.approx(float(INITIAL_BALANCE))

    async def test_zero_balance_rejected(self, client, session, make_user):
        """余额恰好为 0 也算「未资不抵债」（要求严格小于 0）。"""
        await make_user("reset_zero")
        await make_insolvent(session, "reset_zero", to="0")

        # 此处直接用 session 改，headers 无所谓
        from sqlalchemy import select

        from app.models.user import User

        user = (
            await session.execute(select(User).where(User.username == "reset_zero"))
        ).scalars().first()
        assert user.balance == Decimal("0")

        # 余额为 0 → 仍不允许（判据是 < 0）
        from app.services.account import can_reset

        assert can_reset(user) is False

    async def test_success_when_insolvent(self, client, session, make_user):
        """余额为负 → 允许重置，返回 200。"""
        _, headers = await make_user("reset_ok")
        await make_insolvent(session, "reset_ok")

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 200, resp.text


# ===========================================================================
# 组 2：重置内容
# ===========================================================================
class TestResetEffects:
    """验证目标：该清的清了、该留的留了。"""

    async def test_balance_restored(self, client, session, make_user):
        """余额恢复到初始资金。"""
        _, headers = await make_user("reset_bal")
        await make_insolvent(session, "reset_bal", to="-12345.678")

        body = (await client.post(ENDPOINT, headers=headers)).json()
        assert body["balance_after"] == pytest.approx(float(INITIAL_BALANCE))
        assert body["balance_before"] == pytest.approx(-12345.678)

    async def test_reset_count_increments(self, client, session, make_user):
        """reset_count 自增（成就系统靠它判定「卸载又装」）。"""
        _, headers = await make_user("reset_count")

        # 第一次
        await make_insolvent(session, "reset_count")
        first = (await client.post(ENDPOINT, headers=headers)).json()
        assert first["reset_count"] == 1

        # 再做成资不抵债，第二次
        await make_insolvent(session, "reset_count")
        second = (await client.post(ENDPOINT, headers=headers)).json()
        assert second["reset_count"] == 2

    async def test_reset_count_persisted(self, client, session, make_user):
        """DB 里的 reset_count 真的被写入了（不只是响应里算了个数）。"""
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("reset_persist")
        await make_insolvent(session, "reset_persist")
        await client.post(ENDPOINT, headers=headers)

        user = (
            await session.execute(select(User).where(User.username == "reset_persist"))
        ).scalars().first()
        assert user.reset_count == 1

    async def test_positions_cleared(self, client, session, make_user):
        """未平仓持仓被清除。"""
        from sqlalchemy import func, select

        from app.models.base import PositionStatus
        from app.models.position import Position

        _, headers = await make_user("reset_pos")

        # 开一笔市价单产生持仓
        order = await client.post(
            "/api/trade/order",
            headers=headers,
            json={"symbol": "MAT", "side": "buy", "type": "market", "quantity": 10},
        )
        assert order.status_code == 201, order.text

        await make_insolvent(session, "reset_pos")
        body = (await client.post(ENDPOINT, headers=headers)).json()
        assert body["closed_positions"] >= 1

        count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Position)
                    .where(Position.status == PositionStatus.OPEN)
                )
            ).scalar()
            or 0
        )
        assert count == 0

    async def test_pending_orders_cancelled(self, client, session, make_user):
        """挂单中的限价单被取消（状态变 cancelled），行仍保留。"""
        from sqlalchemy import select

        from app.models.base import OrderStatus
        from app.models.order import Order

        _, headers = await make_user("reset_orders")

        # 挂一张远离现价的限价单（不会成交）
        resp = await client.post(
            "/api/trade/order",
            headers=headers,
            json={
                "symbol": "MAT",
                "side": "buy",
                "type": "limit",
                "quantity": 1,
                "price": 1.0,  # 远低于现价，不会成交
            },
        )
        assert resp.status_code == 201, resp.text

        await make_insolvent(session, "reset_orders")
        body = (await client.post(ENDPOINT, headers=headers)).json()
        assert body["cancelled_orders"] >= 1

        order = (
            await session.execute(select(Order).where(Order.user_id == body["user_id"]))
        ).scalars().first()
        # 行保留（否则「我的订单」会莫名少几条），状态改为 cancelled
        assert order is not None
        assert order.status == OrderStatus.CANCELLED
        assert order.cancelled_at is not None

    async def test_loans_cleared_and_debt_waived(self, client, session, make_user):
        """未还贷款被结清，并报告免掉的欠款额。"""
        from sqlalchemy import select

        from app.models.base import LoanStatus
        from app.models.loan import Loan

        _, headers = await make_user("reset_loan")

        borrowed = await client.post(
            "/api/loan/borrow", headers=headers, json={"amount": 50000}
        )
        assert borrowed.status_code == 201, borrowed.text

        await make_insolvent(session, "reset_loan")
        body = (await client.post(ENDPOINT, headers=headers)).json()

        assert body["cleared_loans"] >= 1
        assert body["waived_debt"] > 0

        loan = (
            await session.execute(select(Loan).where(Loan.user_id == body["user_id"]))
        ).scalars().first()
        assert loan is not None
        assert loan.status == LoanStatus.REPAID
        assert loan.remaining == Decimal("0")
        assert loan.interest == Decimal("0")

    async def test_after_reset_no_debt(self, client, session, make_user):
        """★ 重置后必须真的「无债一身轻」：/api/loan/status 显示无贷款。

        这条比「贷款行被标记 repaid」更接近玩家感受 ——
        如果只改了 status 但 amount 还在，玩家一进游戏就看到欠款，等于没重置。
        """
        _, headers = await make_user("reset_nodebt")
        await client.post("/api/loan/borrow", headers=headers, json={"amount": 80000})
        await make_insolvent(session, "reset_nodebt")
        await client.post(ENDPOINT, headers=headers)

        status = (await client.get("/api/loan/status", headers=headers)).json()
        assert status["has_loan"] is False
        assert status["total_debt"] == pytest.approx(0.0)


# ===========================================================================
# 组 3：★ 不该动的绝不能动
# ===========================================================================
class TestMustNotTouch:
    """验证目标：重置的范围是**有限的**。"""

    async def test_does_not_unban(self, client, session, make_user):
        """★★ 重置**不解封** banned。

        如果这条挂了，被超级导演封禁的玩家只要点一下「重新开始」就能自己解封，
        封禁形同虚设。与 models/user.py 把 frozen / banned 拆开是同一个道理。
        """
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("reset_banned")

        # 模拟超级导演封禁
        user = (
            await session.execute(select(User).where(User.username == "reset_banned"))
        ).scalars().first()
        user.banned = True
        user.balance = Decimal("-1000")
        await session.commit()

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 200, resp.text

        await session.refresh(user)
        assert user.banned is True, "重置绝不能解除运营封禁"
        # 但余额恢复了（重置本身是生效的）
        assert user.balance == INITIAL_BALANCE

    async def test_unfreezes_session_freeze(self, client, session, make_user):
        """断线冻结（frozen）应被解除 —— 它是会话状态，不是处罚。"""
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("reset_frozen")

        user = (
            await session.execute(select(User).where(User.username == "reset_frozen"))
        ).scalars().first()
        user.frozen = True
        user.balance = Decimal("-1")
        await session.commit()

        await client.post(ENDPOINT, headers=headers)

        await session.refresh(user)
        assert user.frozen is False

    async def test_keeps_settlements(self, client, session, make_user):
        """结算单保留（历史战绩与成就统计仍需要）。"""
        # 先开一笔再平掉，产生结算单
        _, headers = await make_user("reset_settle")
        order = await client.post(
            "/api/trade/order",
            headers=headers,
            json={"symbol": "MAT", "side": "buy", "type": "market", "quantity": 5},
        )
        position_id = order.json()["position_id"]
        closed = await client.post(
            "/api/trade/close", headers=headers, json={"position_id": position_id}
        )
        assert closed.status_code == 200, closed.text

        before = (await client.get("/api/position/settlements", headers=headers)).json()
        assert before["count"] >= 1

        await make_insolvent(session, "reset_settle")
        await client.post(ENDPOINT, headers=headers)

        after = (await client.get("/api/position/settlements", headers=headers)).json()
        assert after["count"] == before["count"]

    async def test_does_not_touch_other_users(self, client, session, make_user):
        """★ 只重置自己（归属安全）。

        两个用户都做成资不抵债，只重置 A，B 必须完全不受影响。
        """
        from sqlalchemy import select

        from app.models.user import User

        _, headers_a = await make_user("reset_a")
        _, headers_b = await make_user("reset_b")

        await make_insolvent(session, "reset_a")
        await make_insolvent(session, "reset_b")

        await client.post(ENDPOINT, headers=headers_a)

        user_b = (
            await session.execute(select(User).where(User.username == "reset_b"))
        ).scalars().first()
        assert user_b.balance == Decimal("-5000"), "B 的余额不该被改动"
        assert user_b.reset_count == 0, "B 的重置次数不该被改动"


# ===========================================================================
# 组 4：响应形状与并发安全
# ===========================================================================
class TestResponseShape:
    """验证目标：响应字段齐全且是数字。"""

    async def test_all_fields(self, client, session, make_user):
        _, headers = await make_user("reset_shape")
        await make_insolvent(session, "reset_shape")
        body = (await client.post(ENDPOINT, headers=headers)).json()

        expected = {
            "user_id",
            "balance_before",
            "balance_after",
            "reset_count",
            "closed_positions",
            "cancelled_orders",
            "cleared_loans",
            "waived_debt",
            "unlocked",
            "message",
        }
        assert set(body.keys()) == expected, set(body.keys()) ^ expected

    async def test_numbers_are_json_numbers(self, client, session, make_user):
        _, headers = await make_user("reset_num")
        await make_insolvent(session, "reset_num")
        body = (await client.post(ENDPOINT, headers=headers)).json()

        for key in ("balance_before", "balance_after", "waived_debt"):
            assert isinstance(body[key], (int, float)), f"{key}={body[key]!r}"
        for key in ("reset_count", "closed_positions", "cancelled_orders", "cleared_loans"):
            assert isinstance(body[key], int)

    async def test_unlocked_is_list(self, client, session, make_user):
        _, headers = await make_user("reset_unlocked")
        await make_insolvent(session, "reset_unlocked")
        body = (await client.post(ENDPOINT, headers=headers)).json()
        assert isinstance(body["unlocked"], list)

    async def test_route_registered(self):
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert ENDPOINT in paths, sorted(paths.keys())
        assert "post" in paths[ENDPOINT]

    async def test_schema_exposed(self):
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "AccountResetResponse" in schemas

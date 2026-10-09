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
# ===========================================================================
# 组 1：前置条件（随时可重置，仅 banned 例外）
# ===========================================================================
class TestPrecondition:
    """验证目标：**正常账号随时可重置**，只有被封禁才是例外。

    ⚠️ 本组规则已于本步**变更**（用户确认）：
       旧规则「必须资不抵债才能重置」已废弃 —— 它会**诱导玩家为了重开而故意爆仓**，
       而本项目的教育目的正是「看清杠杆的后果」，规则反过来鼓励爆仓是方向性错误。
       且用户最初的需求写的就是「随时可重置」。
       变更详情见 core/exceptions.AccountResetNotAllowedError 的「裁定变更」段。
    """

    async def test_requires_auth(self, client):
        """未登录 → 401。"""
        resp = await client.post(ENDPOINT)
        assert resp.status_code == 401

    async def test_solvent_can_reset(self, client, make_user):
        """★ 新账号余额 100000（远未资不抵债）也可重置 —— 新规则的核心。

        与旧规则相反：旧规则下这里会返回 400 RESET_NOT_ALLOWED。
        """
        _, headers = await make_user("reset_solvent")

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["balance_after"] == pytest.approx(float(INITIAL_BALANCE))

    async def test_insolvent_can_reset(self, client, session, make_user):
        """资不抵债（余额为负）账号同样可重置。"""
        _, headers = await make_user("reset_insolvent")
        await make_insolvent(session, "reset_insolvent", to="-5000")

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["balance_before"] == pytest.approx(-5000.0)

    async def test_zero_balance_can_reset(self, client, session, make_user):
        """余额恰好为 0 也可重置（已无任何余额门槛）。"""
        _, headers = await make_user("reset_zero")
        await make_insolvent(session, "reset_zero", to="0")

        assert (await client.post(ENDPOINT, headers=headers)).status_code == 200

    async def test_can_reset_predicate(self, session, make_user):
        """can_reset() 直接断言：未封禁 → True；已封禁 → False。"""
        from sqlalchemy import select

        from app.models.user import User
        from app.services.account import can_reset

        await make_user("reset_pred")
        user = (
            await session.execute(select(User).where(User.username == "reset_pred"))
        ).scalars().first()

        assert can_reset(user) is True
        user.banned = True
        await session.commit()
        assert can_reset(user) is False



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

    async def test_banned_cannot_reset(self, client, session, make_user):
        """★★ 被封禁账号**不能重置**（400 RESET_NOT_ALLOWED，reason=banned）。

        这是「随时可重置」的唯一例外。理由：banned 是**运营处罚**，不是游戏状态。
        若被封禁的玩家点一下「重新开始」就能继续玩，封禁就形同虚设。
        """
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("reset_banned")

        user = (
            await session.execute(select(User).where(User.username == "reset_banned"))
        ).scalars().first()
        user.banned = True
        await session.commit()

        resp = await client.post(ENDPOINT, headers=headers)
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "RESET_NOT_ALLOWED"
        assert body["detail"]["reason"] == "banned"
        assert body["detail"]["banned"] is True

        # 被拒后状态完全不变（余额、重置次数都没动）
        await session.refresh(user)
        assert user.banned is True
        assert user.balance == INITIAL_BALANCE
        assert user.reset_count == 0

    async def test_reset_never_clears_banned(self, session, make_user):
        """★★ 即使绕过接口直调 service（banned 状态），banned 也**绝不被清掉**。

        这条是**双保险**：接口层已经拦住了封禁账号（上一条用例），
        但万一将来有人在别处直接调用 services.account.reset_account
        （比如管理后台的「强制重置」功能），这里保证它仍然不会静默解封。

        与 models/user.py 把 frozen / banned 拆开是同一个道理。
        """
        from sqlalchemy import select

        from app.models.user import User
        from app.services.account import reset_account

        await make_user("reset_banned2")
        user = (
            await session.execute(select(User).where(User.username == "reset_banned2"))
        ).scalars().first()
        user.banned = True
        user.balance = Decimal("-1000")
        await session.commit()

        # 直调 service：同样必须被挡下（不能只靠 API 层把关）
        with pytest.raises(Exception) as excinfo:
            await reset_account(session, user)
        assert "RESET_NOT_ALLOWED" in str(getattr(excinfo.value, "code", ""))

        await session.refresh(user)
        assert user.banned is True, "服务层也绝不能解除运营封禁"
        assert user.balance == Decimal("-1000"), "被拒时余额不得变动"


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

    async def test_liquidated_count_survives_reset(self, client, session, make_user):
        """★ 重置后 `liquidated_count`（生涯爆仓次数）**不归零**。

        ⚠️ 这一条是给个人中心的「爆仓次数」用的。
           玩家看到「重新开始」后会很自然地期待「战绩也清零了」，
           但结算单是**刻意保留**的（成就与战绩统计需要），
           因此这个数字是**生涯累计**。

           —— 测试钉住的是「事实」，而界面负责把这件事说清楚
              （个人中心里标注「生涯累计，重置不清零」）。
           若哪天有人把重置改成删结算单，这条用例会立刻变红。
        """
        _, headers = await make_user("reset_liqcount")

        # 造一笔结算单，并把它的 reason 改成 liquidated（模拟一次爆仓）
        order = await client.post(
            "/api/trade/order",
            headers=headers,
            json={"symbol": "MAT", "side": "buy", "type": "market", "quantity": 5},
        )
        position_id = order.json()["position_id"]
        await client.post(
            "/api/trade/close", headers=headers, json={"position_id": position_id}
        )

        from sqlalchemy import select

        from app.models.base import SettlementReason
        from app.models.settlement import Settlement

        settlement = (
            await session.execute(select(Settlement).limit(1))
        ).scalars().first()
        assert settlement is not None
        settlement.reason = SettlementReason.LIQUIDATED
        await session.commit()

        before = (await client.get("/api/position/settlements", headers=headers)).json()
        assert before["liquidated_count"] == 1

        await make_insolvent(session, "reset_liqcount")
        await client.post(ENDPOINT, headers=headers)

        after = (await client.get("/api/position/settlements", headers=headers)).json()
        assert after["liquidated_count"] == 1, "爆仓次数是生涯累计，重置不清零"

    async def test_settlement_summary_fields(self, client, make_user):
        """★ 结算单汇总字段都在，且类型正确（个人中心直接消费它们）。"""
        _, headers = await make_user("settle_shape")

        body = (await client.get("/api/position/settlements", headers=headers)).json()
        # 新账号：全部为 0，但字段必须在
        assert set(body.keys()) >= {
            "items",
            "count",
            "total_pnl",
            "total_fee",
            "win_count",
            "loss_count",
            "win_rate",
            "liquidated_count",
        }
        assert body["liquidated_count"] == 0
        assert isinstance(body["liquidated_count"], int)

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
            # 本轮结局（★ 重置**前**的判定，见 services/account.py 第 0 步）。
            # 这一组字段是后加的，本用例的「字段集严格相等」因此失效一次 ——
            # 这正是它存在的意义：合同变化必须显式更新，而不是默默通过。
            "outcome_code",
            "outcome_label",
            "outcome_assets",
            "outcome_debt",
            "outcome_insolvent",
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

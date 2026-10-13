# 文件路径: backend/tests/test_api_admin_user_ops.py
# 用途: pytest 用例 —— 超管后台「删除用户 / 修改余额 / 批量清理」（P25）。
#
# ⚠️ 本轮**没有跑** pytest（用户要求）。本文件的断言与
#    `scripts/verify_admin_user_ops.py` 是同一批事实的两个入口：
#      · 脚本是真跑过的（112/112）；
#      · 本文件按项目既有夹具风格写成，供日后 `pytest -q` 全量回归。
#    两边**故意共用同一组断言口径**，任一处改了行为，另一处应该同时红。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么每个用例都要自己造“超级导演”】
#   超管是全系统唯一的角色，生产环境由 `scripts/seed_data` 创建。
#   测试里必须自己造（手写 ORM 而不是走接口 —— 没有任何接口能创建超管，
#   这正是刻意的：见 docs/08 A49 与 api/admin.py 文件头）。
#
# 【为什么大量断言直接查库（而不是只看响应）】
#   删除类操作的响应可以“说谎”（比如返回 deleted=1 但库里还在）。
#   本轮的需求是**硬删 + 级联清理**，因此每个用例都回读数据库确认行数。
#
# 【★ 一个必须知道的环境事实：SQLite 不启用外键约束】
#   开发/测试环境是 SQLite，而 SQLite 默认 `PRAGMA foreign_keys = OFF`
#   （本仓库没有任何地方打开它）。也就是说 **ON DELETE CASCADE 不会自动发生**。
#   因此实现里是**显式删除关联数据**（services/user_admin.purge_user），
#   本文件的级联断言也因此能在 SQLite 上真正验证（而不是“在 Postgres 上才对”）。

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.base import UserRole
from app.models.channel import Channel, ChannelAccount, ChannelMember
from app.models.loan import Loan
from app.models.order import Order
from app.models.position import Position, PositionStatus
from app.models.settlement import Settlement
from app.models.trade import Trade
from app.models.user import User

SUPER_NAME = "superdirector_test"
SUPER_PASSWORD = "test_super_pass"
PLAYER_PASSWORD = "test_player_pass"


# ===========================================================================
# 造数据（⚠️ 与生产同一条路径：走 ORM 模型，不手写 INSERT）
# ===========================================================================
async def _make_user(
    session: AsyncSession,
    username: str,
    *,
    role: UserRole = UserRole.PLAYER,
    password: str = PLAYER_PASSWORD,
    balance: str = "100000",
) -> User:
    """建一个用户（密码用真实的 hash_password，方便走登录接口拿令牌）。"""
    user = User(
        username=username,
        password_hash=hash_password(password),
        role=role,
        balance=Decimal(balance),
    )
    session.add(user)
    await session.flush()
    return user


async def _make_related(session: AsyncSession, user: User) -> Dict[str, int]:
    """给用户造 6 类关联数据（数量各不相同，少删一张表就能看出来）。"""
    position = Position(
        user_id=user.id,
        symbol="MAT",
        side="long",
        quantity=Decimal("3"),
        entry_price=Decimal("8.1"),
        leverage=10,
        margin=Decimal("1000"),
        status=PositionStatus.OPEN,
    )
    session.add(position)
    await session.flush()

    order = Order(
        user_id=user.id,
        symbol="MAT",
        side="buy",
        type="market",
        quantity=Decimal("3"),
        leverage=10,
        price=Decimal("8.1"),
        status="filled",
    )
    session.add(order)
    await session.flush()

    for _ in range(2):
        session.add(
            Trade(
                user_id=user.id,
                order_id=order.id,
                symbol="MAT",
                side="buy",
                quantity=Decimal("1"),
                price=Decimal("8.1"),
                fee=Decimal("0.01"),
            )
        )

    for i in range(3):
        session.add(
            Settlement(
                user_id=user.id,
                position_id=position.id if i == 0 else None,
                symbol="MAT",
                side="long",
                quantity=Decimal("1"),
                open_price=Decimal("8.1"),
                close_price=Decimal("8.2"),
                pnl=Decimal("0.1"),
                fee=Decimal("0.01"),
                reason="manual",
            )
        )

    session.add(
        Loan(
            user_id=user.id,
            principal=Decimal("5000"),
            remaining=Decimal("5000"),
            interest=Decimal("0"),
            status="active",
        )
    )

    channel = Channel(
        name="P25测试频道",
        mode="C",
        status="waiting",
        invite_code=f"P25{user.id}",
        director_id=user.id,
        initial_fund=Decimal("100000"),
    )
    session.add(channel)
    await session.flush()

    session.add(ChannelMember(channel_id=channel.id, user_id=user.id))
    session.add(ChannelAccount(channel_id=channel.id, user_id=user.id, balance=Decimal("777")))
    await session.flush()

    return {"position_id": position.id, "order_id": order.id, "channel_id": channel.id}


async def _login(client: AsyncClient, username: str, password: str) -> str:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _count(session: AsyncSession, model: Any, **filters: Any) -> int:
    stmt = select(func.count()).select_from(model)
    for key, value in filters.items():
        stmt = stmt.where(getattr(model, key) == value)
    return int((await session.execute(stmt)).scalar_one())


# ===========================================================================
# 夹具：一个超管 + 登录令牌
# ===========================================================================
@pytest_asyncio.fixture
async def super_token(session: AsyncSession, client: AsyncClient) -> str:
    """造一个超级导演（直接写库，系统没有“注册成超管”的接口）并登录换令牌。

    ⚠️ 必须用 `@pytest_asyncio.fixture`：本项目 asyncio_mode="auto"，
       但异步 fixture 仍需显式声明（用 `@pytest.fixture` 会直接报错）。
    """
    await _make_user(session, SUPER_NAME, role=UserRole.SUPER_DIRECTOR, password=SUPER_PASSWORD)
    await session.commit()
    return await _login(client, SUPER_NAME, SUPER_PASSWORD)


# ===========================================================================
# 一、删除单个用户
# ===========================================================================
class TestDeleteUser:
    """DELETE /api/admin/users/{user_id}"""

    async def test_delete_user_success_and_cascade(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """成功删除：用户与 6 类关联数据全清，频道保留但 director_id 置空。"""
        victim = await _make_user(session, "e2e_victim")
        related = await _make_related(session, victim)
        await session.commit()
        victim_id = victim.id
        channel_id = related["channel_id"]

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim_id}",
            params={"force": "true"},
            json={"confirm_username": "e2e_victim"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # ---- 用户与关联数据 ----
        assert await _count(session, User, id=victim_id) == 0
        assert await _count(session, Position, user_id=victim_id) == 0
        assert await _count(session, Order, user_id=victim_id) == 0
        assert await _count(session, Trade, user_id=victim_id) == 0
        assert await _count(session, Settlement, user_id=victim_id) == 0
        assert await _count(session, Loan, user_id=victim_id) == 0
        assert await _count(session, ChannelAccount, user_id=victim_id) == 0
        assert await _count(session, ChannelMember, user_id=victim_id) == 0

        # ---- 频道必须保留（SET NULL 而不是 CASCADE）----
        channel = await session.get(Channel, channel_id)
        assert channel is not None, "删用户不该把频道也删掉"
        assert channel.director_id is None

        # ---- 响应 ----
        assert body["deleted"]["username"] == "e2e_victim"
        assert body["open_positions"] == 1
        assert body["orphaned_channels"] == 1
        assert body["purged"]["positions"] == 1
        assert body["purged"]["channels(director_id->NULL)"] == 1

    async def test_audit_written_and_survives_deletion(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """审计必须写，且因为 audit_logs 无外键，用户删掉后审计仍在。"""
        victim = await _make_user(session, "e2e_audit_victim")
        await session.commit()
        victim_id = victim.id

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim_id}",
            json={"confirm_username": "e2e_audit_victim"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 200, resp.text

        logs = list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == "admin_delete_user")
                )
            )
            .scalars()
            .all()
        )
        assert len(logs) == 1
        detail = logs[0].detail or {}
        assert logs[0].user_id == victim_id
        assert detail["target_username"] == "e2e_audit_victim"
        assert detail["via"] == "single"
        assert detail["operator_id"] != victim_id
        assert "purged" in detail

    async def test_cannot_delete_self(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """不能删自己（400 SELF_OPERATION_FORBIDDEN）。"""
        me = (
            await session.execute(select(User).where(User.username == SUPER_NAME))
        ).scalars().first()
        assert me is not None

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{me.id}",
            json={"confirm_username": SUPER_NAME},
            headers=_auth(super_token),
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "SELF_OPERATION_FORBIDDEN"
        assert await _count(session, User, id=me.id) == 1

    async def test_cannot_delete_other_super_director(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """不能删其他超管（403 SUPER_DIRECTOR_PROTECTED）。"""
        other = await _make_user(session, "super_other", role=UserRole.SUPER_DIRECTOR)
        await session.commit()

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{other.id}",
            json={"confirm_username": "super_other"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "SUPER_DIRECTOR_PROTECTED"
        assert await _count(session, User, id=other.id) == 1

    async def test_confirm_username_mismatch_rejected(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """二次确认名不符 → 400，且大小写也必须一致。"""
        victim = await _make_user(session, "e2e_confirm")
        await session.commit()

        # 完全不同
        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim.id}",
            json={"confirm_username": "wrong"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "USER_CONFIRMATION_MISMATCH"

        # 只差大小写 —— 也必须拒绝（逐字一致才有防错意义）
        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim.id}",
            json={"confirm_username": "E2E_CONFIRM"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 400
        assert await _count(session, User, id=victim.id) == 1

    async def test_active_positions_require_force(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """有未平仓持仓 → 409；带 ?force=true 才允许。"""
        victim = await _make_user(session, "e2e_force")
        session.add(
            Position(
                user_id=victim.id,
                symbol="MAT",
                side="long",
                quantity=Decimal("1"),
                entry_price=Decimal("8.1"),
                leverage=10,
                margin=Decimal("100"),
                status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim.id}",
            json={"confirm_username": "e2e_force"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["code"] == "USER_HAS_ACTIVE_POSITIONS"
        assert body["detail"]["open_positions"] == 1
        assert body["detail"]["force_required"] is True
        assert await _count(session, User, id=victim.id) == 1

        resp = await client.request(
            "DELETE",
            f"/api/admin/users/{victim.id}",
            params={"force": "true"},
            json={"confirm_username": "e2e_force"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 200
        assert await _count(session, User, id=victim.id) == 0

    async def test_not_found(self, client: AsyncClient, super_token: str) -> None:
        """不存在的用户 → 404。"""
        resp = await client.request(
            "DELETE",
            "/api/admin/users/999999",
            json={"confirm_username": "nobody"},
            headers=_auth(super_token),
        )
        assert resp.status_code == 404

    async def test_requires_super_director(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        """普通玩家不能调（403）—— 权限门在依赖层，早于任何业务校验。"""
        await _make_user(session, "e2e_normal")
        await session.commit()
        token = await _login(client, "e2e_normal", PLAYER_PASSWORD)

        resp = await client.request(
            "DELETE",
            "/api/admin/users/1",
            json={"confirm_username": "x"},
            headers=_auth(token),
        )
        assert resp.status_code == 403


# ===========================================================================
# 二、修改余额
# ===========================================================================
class TestAdjustBalance:
    """POST /api/admin/users/{user_id}/balance"""

    async def _call(
        self,
        client: AsyncClient,
        token: str,
        user_id: int,
        *,
        mode: str,
        amount: str,
        reason: str = "彩排后清理",
        password: str = SUPER_PASSWORD,
    ) -> Any:
        return await client.post(
            f"/api/admin/users/{user_id}/balance",
            json={
                "mode": mode,
                "amount": amount,
                "reason": reason,
                "confirm_password": password,
            },
            headers=_auth(token),
        )

    async def test_set_mode(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        target = await _make_user(session, "e2e_set", balance="100000")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="set", amount="5000")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["balance_before"] == 100000.0
        assert body["balance_after"] == 5000.0

        await session.refresh(target)
        assert float(target.balance) == 5000.0

    async def test_add_mode(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        target = await _make_user(session, "e2e_add", balance="100000")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="add", amount="2500")
        body = resp.json()
        assert body["balance_before"] == 100000.0
        assert body["balance_after"] == 102500.0

    async def test_subtract_mode_can_go_negative(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """subtract 可以扣成负数（资不抵债是合法状态）。"""
        target = await _make_user(session, "e2e_sub", balance="1000")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="subtract", amount="4000")
        body = resp.json()
        assert body["balance_before"] == 1000.0
        assert body["balance_after"] == -3000.0

    async def test_audit_detail_complete(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """审计要能回答：谁、对谁、什么模式、多少钱、从多少到多少、为什么。"""
        target = await _make_user(session, "e2e_audit_bal", balance="100000")
        await session.commit()
        me = (
            await session.execute(select(User).where(User.username == SUPER_NAME))
        ).scalars().first()

        resp = await self._call(
            client, super_token, target.id, mode="add", amount="10000", reason="彩排后清理"
        )
        assert resp.status_code == 200

        log = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "admin_adjust_balance")
            )
        ).scalars().first()
        assert log is not None
        assert log.user_id == target.id
        assert log.detail == {
            "operator_id": me.id,
            "operator_username": SUPER_NAME,
            "target_username": "e2e_audit_bal",
            "mode": "add",
            "amount": 10000.0,
            "balance_before": 100000.0,
            "balance_after": 110000.0,
            "reason": "彩排后清理",
        }

    async def test_does_not_touch_channel_wallet(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """只改大厅余额；频道钱包原样保留，并在响应里列出来。"""
        target = await _make_user(session, "e2e_channel_wallet")
        related = await _make_related(session, target)
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="set", amount="0")
        body = resp.json()
        assert body["balance_after"] == 0.0
        assert body["channel_balances"] == {str(related["channel_id"]): 777.0}

        account = (
            await session.execute(
                select(ChannelAccount).where(ChannelAccount.user_id == target.id)
            )
        ).scalars().first()
        assert account is not None
        assert float(account.balance) == 777.0

    async def test_wrong_password_403(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """二次密码错 → 403 INVALID_PASSWORD（不是 FORBIDDEN，前端要区分）。"""
        target = await _make_user(session, "e2e_pwd")
        await session.commit()

        resp = await self._call(
            client, super_token, target.id, mode="set", amount="1", password="WRONG"
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "INVALID_PASSWORD"

    async def test_reason_required(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """原因必填（空白 → 422）。"""
        target = await _make_user(session, "e2e_reason")
        await session.commit()

        resp = await self._call(
            client, super_token, target.id, mode="set", amount="1", reason="   "
        )
        assert resp.status_code == 422

    async def test_zero_amount_rules(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """add/subtract 的 0 被拒（无意义），set 的 0 允许（= 清零）。"""
        target = await _make_user(session, "e2e_zero")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="add", amount="0")
        assert resp.status_code == 422

        resp = await self._call(client, super_token, target.id, mode="subtract", amount="0")
        assert resp.status_code == 422

        resp = await self._call(client, super_token, target.id, mode="set", amount="0")
        assert resp.status_code == 200

    async def test_negative_amount_rejected(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """负数金额一律拒（否则 add(-100) 与 subtract(100) 会变成两套写法）。"""
        target = await _make_user(session, "e2e_negative")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="add", amount="-100")
        assert resp.status_code == 422

    async def test_invalid_mode_rejected(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        target = await _make_user(session, "e2e_mode")
        await session.commit()

        resp = await self._call(client, super_token, target.id, mode="multiply", amount="2")
        assert resp.status_code == 422


# ===========================================================================
# 三、批量清理
# ===========================================================================
class TestBulkDelete:
    """POST /api/admin/users/bulk-delete"""

    async def _seed_batch(self, session: AsyncSession) -> List[int]:
        ids: List[int] = []
        for i in range(3):
            user = await _make_user(session, f"e2e_bulk_{i}")
            ids.append(user.id)
        # 干扰项：e2eX（验证 LIKE 的 `_` 被转义）
        decoy = await _make_user(session, "e2eXbulk")
        ids.append(decoy.id)
        keeper = await _make_user(session, "keep_me")
        ids.append(keeper.id)
        await session.commit()
        return ids

    async def test_preview_does_not_delete(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        ids = await self._seed_batch(session)

        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={"username_prefix": "e2e_", "preview": True},
            headers=_auth(super_token),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["preview"] is True
        assert body["matched"] == 3
        assert body["deleted"] == 0
        assert len(body["usernames"]) == 3
        # 干扰项不该出现在名单里（`_` 被转义）
        assert "e2eXbulk" not in body["usernames"]
        # 一个都不能少
        for uid in ids:
            assert await _count(session, User, id=uid) == 1

    async def test_empty_prefix_rejected(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """空前缀会匹配全体用户 —— 必须拒（422）。"""
        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={"username_prefix": "   ", "preview": False, "confirm_password": SUPER_PASSWORD},
            headers=_auth(super_token),
        )
        assert resp.status_code == 422

    async def test_super_director_blocks_whole_batch(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """前缀命中超管 → 整批拒绝，一个都不删。"""
        await _make_user(session, "e2e_block_a")
        await _make_user(session, "super_second", role=UserRole.SUPER_DIRECTOR)
        await session.commit()

        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={
                "username_prefix": "super",
                "preview": False,
                "confirm_password": SUPER_PASSWORD,
            },
            headers=_auth(super_token),
        )
        assert resp.status_code == 403
        body = resp.json()
        assert body["code"] == "SUPER_DIRECTOR_PROTECTED"
        assert "superdirector_test" in body["detail"]["blocked"]
        # 超管与非超管都还在
        assert await _count(session, User, username="super_second") == 1
        assert await _count(session, User, username=SUPER_NAME) == 1

    async def test_delete_with_cascade(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        victim = await _make_user(session, "e2e_bulk_cascade")
        related = await _make_related(session, victim)
        await session.commit()
        victim_id = victim.id

        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={
                "username_prefix": "e2e_bulk_cascade",
                "preview": False,
                "confirm_password": SUPER_PASSWORD,
            },
            headers=_auth(super_token),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted"] == 1

        assert await _count(session, User, id=victim_id) == 0
        assert await _count(session, Position, user_id=victim_id) == 0
        assert await _count(session, Settlement, user_id=victim_id) == 0
        assert await _count(session, ChannelAccount, user_id=victim_id) == 0
        channel = await session.get(Channel, related["channel_id"])
        assert channel is not None
        assert channel.director_id is None

    async def test_missing_password_rejected(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """真删缺密码 → 400（preview 是只读，不要求密码）。"""
        await _make_user(session, "e2e_nopass")
        await session.commit()

        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={"username_prefix": "e2e_nopass", "preview": False},
            headers=_auth(super_token),
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "VALIDATION_ERROR"

    async def test_audit_per_user_and_summary(
        self, session: AsyncSession, client: AsyncClient, super_token: str
    ) -> None:
        """每个被删用户一条审计 + 一条汇总（两种问法都要能查到）。"""
        await self._seed_batch(session)

        resp = await client.post(
            "/api/admin/users/bulk-delete",
            json={
                "username_prefix": "e2e_bulk_",
                "preview": False,
                "confirm_password": SUPER_PASSWORD,
            },
            headers=_auth(super_token),
        )
        assert resp.status_code == 200

        per_user = list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == "admin_delete_user")
                )
            )
            .scalars()
            .all()
        )
        assert len(per_user) == 3
        assert all((row.detail or {}).get("via") == "bulk" for row in per_user)

        summary = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "admin_bulk_delete_users")
            )
        ).scalars().first()
        assert summary is not None
        assert summary.detail["username_prefix"] == "e2e_bulk_"
        assert summary.detail["deleted"] == 3

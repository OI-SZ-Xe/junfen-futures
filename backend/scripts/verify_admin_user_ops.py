# 文件路径: backend/scripts/verify_admin_user_ops.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验 P25：超管后台的「删用户 / 改余额 / 批量清理」。
#
# 为什么是独立脚本
# ------------------------------------------------------------------
#   本项目约定：本轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 真实应用 + 真实数据库 + 源码接线」。
#   本脚本同时承担 pytest 用例（tests/test_api_admin_user_ops.py）的**行为验证**：
#   两边断言同一批事实，但这里可以真跑。
#
# 验什么（五段）
# ------------------------------------------------------------------
#   A 外键发现：从 metadata 推导出的引用清单 === 独立推导的清单，
#     且 CASCADE / SET NULL 分类正确（尤其 channels.director_id 必须是 SET NULL）
#   B 删除单个用户：真删（含 6 类关联数据）、频道保留且 director_id 置空、
#     审计留存、四道保护（删自己 / 删超管 / 确认名不符 / 有持仓需 force）
#   C 改余额：set / add / subtract 三种 mode 数值正确、审计 detail 完整、
#     密码错 403、原因必填、只改大厅不碰频道
#   D 批量清理：预览不删、空前缀拒绝、命中超管整批拒绝、正常删除且级联生效
#   E 源码接线：三条路由真的挂上、LIKE 元字符被转义、审计码与错误码对得上
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_admin_user_ops.py

from __future__ import annotations

import ast
import asyncio
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from decimal import Decimal  # noqa: E402

from sqlalchemy import func, select  # noqa: E402

from app.core.database import Base  # noqa: E402
from app.models.audit import AuditLog  # noqa: E402
from app.models.base import UserRole  # noqa: E402
from app.models.channel import Channel, ChannelAccount, ChannelMember  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.models.position import Position, PositionStatus  # noqa: E402
from app.models.settlement import Settlement  # noqa: E402
from app.models.trade import Trade  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.user_admin import (  # noqa: E402
    CASCADE,
    SET_NULL,
    discover_user_references,
)

PROJECT_ROOT = BACKEND_ROOT.parent

SUPER_NAME = "superdirector"
SUPER_PASSWORD = "e2e_super_pass"
TEST_PASSWORD = "e2e_pass_114514"


# ===========================================================================
# 迷你测试运行器（与其它 verify_*.py 同一风格）
# ===========================================================================
class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[Tuple[str, str]] = []

    def check(self, label: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"  ✅ {label}")
        else:
            self.failed.append((label, detail))
            print(f"  ❌ {label}" + (f"  ← {detail}" if detail else ""))
        return bool(condition)

    def eq(self, label: str, actual: Any, expected: Any) -> bool:
        return self.check(label, actual == expected, f"实际 {actual!r} ≠ 期望 {expected!r}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print(f"\n{'=' * 78}")
        if self.failed:
            print(f"❌ 结论：{self.passed}/{total} 项通过，{len(self.failed)} 项失败")
            for label, detail in self.failed:
                print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
            return 1
        print(f"✅ 结论：{self.passed}/{total} 项全部通过")
        return 0


R = Runner()


# ===========================================================================
# 测试环境
# ===========================================================================
async def _make_env():
    """真实应用 + 内存 SQLite + 假 Redis。"""
    import fakeredis.aioredis as fake_aioredis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.api.deps import get_db
    from app.core import redis as redis_mod
    from app.core.sqlite_compat import register_sqlite_type_hooks
    from app.main import app
    from app.services import market

    register_sqlite_type_hooks()

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    fake = fake_aioredis.FakeRedis(decode_responses=True)
    original_redis_client = redis_mod._redis_client
    original_market_get = market.get_redis_client
    redis_mod._redis_client = fake
    market.get_redis_client = lambda: fake  # type: ignore[assignment]

    return {
        "engine": engine,
        "maker": maker,
        "app": app,
        "fake": fake,
        "restore": lambda: (
            setattr(redis_mod, "_redis_client", original_redis_client),
            setattr(market, "get_redis_client", original_market_get),
            app.dependency_overrides.pop(get_db, None),
        ),
    }


async def _seed_super(maker) -> int:
    """造一个超级导演（**走 ORM**，与其他测试同一条路径）。

    ⚠️ `is_director` 是只读属性（由 role 派生），必须传 role=UserRole.SUPER_DIRECTOR。
    """
    from app.core.security import hash_password

    async with maker() as session:
        user = User(
            username=SUPER_NAME,
            password_hash=hash_password(SUPER_PASSWORD),
            role=UserRole.SUPER_DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        return int(user.id)


async def _seed_test_user(
    maker,
    username: str,
    *,
    role: UserRole = UserRole.PLAYER,
    balance: str = "100000",
    precomputed_hash: Optional[str] = None,
) -> int:
    """造一个普通测试用户。

    :param precomputed_hash: 传入则**不再调 bcrypt**。
        ★ 为什么需要它（F 段要造 201 个用户）：
          `hash_password` 是 bcrypt cost=12，**每次约 250ms** ——
          201 次就是 ~50 秒，把整个脚本拖成一分钟级，注入验证直接跑不完。
          而密码与“批量删除上限”这个被测行为**毫无关系**。
        ⚠️ 仍然走**同一张表、同一个 ORM 模型、同一组字段**（只是密码值复用），
          不手写 INSERT —— “造数据必须走与生产同一条路径”这条纪律指的是
          **字段与默认值与生产一致**，而不是“每个用户必须花 250ms 算一个哈希”。
    """
    from app.core.security import hash_password

    password_hash = precomputed_hash or hash_password(TEST_PASSWORD)

    async with maker() as session:
        user = User(
            username=username,
            password_hash=password_hash,
            role=role,
            balance=Decimal(balance),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        return int(user.id)


async def _seed_related_data(maker, user_id: int) -> Dict[str, int]:
    """给用户造 6 类关联数据（持仓 / 订单 / 成交 / 结算单 / 贷款 / 频道钱包 + 成员）。

    ★ 数量刻意各不相同，这样“删错了表”能立刻从计数上看出来
      （全填 1 的话，实现里少删一张表都看不出来）。
    """
    async with maker() as session:
        position = Position(
            user_id=user_id,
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
        position_id = int(position.id)

        order = Order(
            user_id=user_id,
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
        order_id = int(order.id)

        # 成交 2 笔
        for i in range(2):
            session.add(
                Trade(
                    user_id=user_id,
                    order_id=order_id,
                    symbol="MAT",
                    side="buy",
                    quantity=Decimal("1"),
                    price=Decimal("8.1"),
                    fee=Decimal("0.01"),
                )
            )

        # 结算单 3 张（一张挂在那笔持仓上）
        for i in range(3):
            session.add(
                Settlement(
                    user_id=user_id,
                    position_id=position_id if i == 0 else None,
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

        # 贷款 1 笔
        session.add(
            Loan(
                user_id=user_id,
                principal=Decimal("5000"),
                remaining=Decimal("5000"),
                interest=Decimal("0"),
                status="active",
            )
        )

        # 频道 + 成员 + 钱包（该用户是频道导演，用于验证 SET NULL）
        channel = Channel(
            name="P25验证频道",
            mode="C",
            status="waiting",
            invite_code="P25VERIFY",
            director_id=user_id,
            initial_fund=Decimal("100000"),
        )
        session.add(channel)
        await session.flush()
        channel_id = int(channel.id)

        session.add(ChannelMember(channel_id=channel_id, user_id=user_id))
        session.add(
            ChannelAccount(channel_id=channel_id, user_id=user_id, balance=Decimal("777"))
        )

        await session.commit()
        return {"position_id": position_id, "order_id": order_id, "channel_id": channel_id}


async def _login(client, username: str, password: str) -> str:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _count(session, model, **filters) -> int:
    stmt = select(func.count()).select_from(model)
    for key, value in filters.items():
        stmt = stmt.where(getattr(model, key) == value)
    return int((await session.execute(stmt)).scalar_one())


# ===========================================================================
# A 段：外键发现
# ===========================================================================
def section_a() -> None:
    R.section("A · 外键发现：从 metadata 推导，而不是硬编码表清单")

    refs = discover_user_references()
    by_table = {ref.table.name: ref for ref in refs}

    # ---- 独立推导一遍（不调用被测函数），两边必须一致 ----
    expected: Dict[str, str] = {}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table.name == "users":
                expected[table.name] = (fk.ondelete or "").upper().replace("_", " ")

    R.eq("A1 发现的引用 users 的表数量与独立推导一致", len(by_table), len(expected))
    R.check(
        "A2 表名集合完全一致（新增表不会被漏掉）",
        set(by_table) == set(expected),
        f"差异：{set(by_table) ^ set(expected)}",
    )

    # ---- 规则分类 ----
    cascade_tables = sorted(name for name, ref in by_table.items() if ref.ondelete == CASCADE)
    setnull_tables = sorted(name for name, ref in by_table.items() if ref.ondelete == SET_NULL)

    R.check(
        "A3 CASCADE 类别包含核心交易数据（positions/orders/trades/settlements/loans）",
        {"positions", "orders", "trades", "settlements", "loans"}.issubset(set(cascade_tables)),
        f"实际：{cascade_tables}",
    )
    R.check(
        "A4 ★ channels 必须归入 SET NULL（删用户不能删频道）",
        by_table.get("channels") is not None and by_table["channels"].ondelete == SET_NULL,
        f"实际：{by_table.get('channels')}",
    )
    R.check(
        "A5 ★ audit_logs / director_logs 类历史表不在发现结果里（审计无外键，刻意不可级联）",
        "audit_logs" not in by_table,
    )
    R.check(
        "A6 未发现 RESTRICT / NO ACTION 规则（有的话 purge_user 会直接失败，需显式处理）",
        all(ref.ondelete in (CASCADE, SET_NULL) for ref in refs),
        f"异常项：{[str(r) for r in refs if r.ondelete not in (CASCADE, SET_NULL)]}",
    )
    print(f"   [list] CASCADE({len(cascade_tables)})：{', '.join(cascade_tables)}")
    print(f"   [list] SET NULL({len(setnull_tables)})：{', '.join(setnull_tables)}")


# ===========================================================================
# B 段：删除单个用户
# ===========================================================================
async def section_b() -> None:
    R.section("B · 删除单个用户（含保护与二次确认）")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        super_id = await _seed_super(env["maker"])
        victim_id = await _seed_test_user(env["maker"], "e2e_victim_b")
        seeded = await _seed_related_data(env["maker"], victim_id)

        transport = ASGITransport(app=env["app"])
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            token = await _login(client, SUPER_NAME, SUPER_PASSWORD)
            headers = _auth(token)
            base = f"/api/admin/users/{victim_id}"

            # ---- B1 确认名不符 ----
            resp = await client.request(
                "DELETE", base, json={"confirm_username": "WRONG_NAME"}, headers=headers
            )
            R.eq("B1 确认用户名不符 → 400", resp.status_code, 400)
            R.eq(
                "B2 错误码是 USER_CONFIRMATION_MISMATCH（前端据此聚焦输入框）",
                resp.json().get("code"),
                "USER_CONFIRMATION_MISMATCH",
            )

            # ---- B3 大小写敏感 ----
            resp = await client.request(
                "DELETE", base, json={"confirm_username": "E2E_VICTIM_B"}, headers=headers
            )
            R.eq("B3 ★ 确认大小写不匹配也拒绝（逐字一致才通过）", resp.status_code, 400)

            # ---- B4 有持仓且未传 force ----
            resp = await client.request(
                "DELETE", base, json={"confirm_username": "e2e_victim_b"}, headers=headers
            )
            R.eq("B4 有未平仓持仓且未传 force → 409", resp.status_code, 409)
            R.eq(
                "B5 错误码是 USER_HAS_ACTIVE_POSITIONS",
                resp.json().get("code"),
                "USER_HAS_ACTIVE_POSITIONS",
            )
            detail = resp.json().get("detail") or {}
            R.eq("B6 提示里带上了持仓数（前端要显示）", detail.get("open_positions"), 1)
            R.eq("B7 提示里要求 force", detail.get("force_required"), True)

            # ---- B8 确认此时什么都没删 ----
            async with env["maker"]() as session:
                R.eq(
                    "B8 被拒的请求没有删任何东西（用户还在）",
                    await _count(session, User, id=victim_id),
                    1,
                )

            # ---- B9 带 force=true 真删 ----
            resp = await client.request(
                "DELETE",
                base,
                params={"force": "true"},
                json={"confirm_username": "e2e_victim_b"},
                headers=headers,
            )
            R.eq("B9 带 force=true → 200", resp.status_code, 200, )
            body = resp.json()

            purged = body.get("purged") or {}

            # ---- B10~ 关联数据真的清了（这是本段最重要的一组）----
            async with env["maker"]() as session:
                R.eq("B10 用户行已删（硬删）", await _count(session, User, id=victim_id), 0)
                R.eq("B11 持仓已删", await _count(session, Position, user_id=victim_id), 0)
                R.eq("B12 订单已删", await _count(session, Order, user_id=victim_id), 0)
                R.eq("B13 成交已删（2 笔）", await _count(session, Trade, user_id=victim_id), 0)
                R.eq("B14 结算单已删（3 张）", await _count(session, Settlement, user_id=victim_id), 0)
                R.eq("B15 贷款已删", await _count(session, Loan, user_id=victim_id), 0)
                R.eq(
                    "B16 频道钱包已删",
                    await _count(session, ChannelAccount, user_id=victim_id),
                    0,
                )
                R.eq(
                    "B17 频道成员已删",
                    await _count(session, ChannelMember, user_id=victim_id),
                    0,
                )

                # ---- 频道保留，director_id 置空（SET NULL 语义）----
                channel = await session.get(Channel, seeded["channel_id"])
                R.check("B18 ★★ 频道**没有被删**（SET NULL 而不是 CASCADE）", channel is not None)
                if channel is not None:
                    R.eq(
                        "B19 ★★ 频道 director_id 被置空",
                        channel.director_id,
                        None,
                    )

            # ---- B20 审计真的写了且内容完整 ----
            async with env["maker"]() as session:
                logs = list(
                    (
                        await session.execute(
                            select(AuditLog).where(AuditLog.action == "admin_delete_user")
                        )
                    )
                    .scalars()
                    .all()
                )
            R.check("B20 ★ 写了 admin_delete_user 审计", len(logs) >= 1, f"条数={len(logs)}")
            if logs:
                d = logs[-1].detail or {}
                R.eq("B21 审计的 user_id 指向被删用户", logs[-1].user_id, victim_id)
                R.eq("B22 审计 detail 含 target_username", d.get("target_username"), "e2e_victim_b")
                R.eq("B23 审计 detail 含 operator_id（操作人）", d.get("operator_id"), super_id)
                R.eq("B24 审计 detail 含 via=single", d.get("via"), "single")
                R.eq(
                    "B25 ★★ 审计里带上了逐表影响行数（事后可复盘删了什么）",
                    (d.get("purged") or {}).get("positions"),
                    1,
                )
                R.check(
                    "B26 ★ 审计在用户被删后仍然存在（无外键，不被级联）",
                    logs[-1].user_id == victim_id,
                )

            # ---- B27 返回值 ----
            R.eq("B27 响应 open_positions", body.get("open_positions"), 1)
            R.eq("B28 响应 orphaned_channels（他导演的 1 个频道）", body.get("orphaned_channels"), 1)
            R.eq("B29 响应 deleted.username", (body.get("deleted") or {}).get("username"), "e2e_victim_b")
            R.eq("B30 purge 结果里 SET NULL 的表用 ->NULL 标记", purged.get("channels(director_id->NULL)"), 1)

            # ---- B31 不能删自己 ----
            resp = await client.request(
                "DELETE",
                f"/api/admin/users/{super_id}",
                json={"confirm_username": SUPER_NAME},
                headers=headers,
            )
            R.eq("B31 删自己 → 400", resp.status_code, 400)
            R.eq(
                "B32 错误码 SELF_OPERATION_FORBIDDEN",
                resp.json().get("code"),
                "SELF_OPERATION_FORBIDDEN",
            )

            # ---- B33 不能删其他超管 ----
            other_super_id = await _seed_test_user(
                env["maker"], "super_other", role=UserRole.SUPER_DIRECTOR
            )
            resp = await client.request(
                "DELETE",
                f"/api/admin/users/{other_super_id}",
                json={"confirm_username": "super_other"},
                headers=headers,
            )
            R.eq("B33 删其他超管 → 403", resp.status_code, 403)
            R.eq(
                "B34 错误码 SUPER_DIRECTOR_PROTECTED",
                resp.json().get("code"),
                "SUPER_DIRECTOR_PROTECTED",
            )
            async with env["maker"]() as session:
                R.eq(
                    "B35 被拒后超管账号还在",
                    await _count(session, User, id=other_super_id),
                    1,
                )

            # ---- B36 目标不存在 ----
            resp = await client.request(
                "DELETE",
                "/api/admin/users/999999",
                json={"confirm_username": "nobody"},
                headers=headers,
            )
            R.eq("B36 删不存在的用户 → 404", resp.status_code, 404)

            # ---- B37 普通玩家不可调用 ----
            player_id = await _seed_test_user(env["maker"], "e2e_player_b37")
            player_token = await _login(client, "e2e_player_b37", TEST_PASSWORD)
            resp = await client.request(
                "DELETE",
                f"/api/admin/users/{player_id}",
                json={"confirm_username": "e2e_player_b37"},
                headers=_auth(player_token),
            )
            R.eq("B37 ★ 普通玩家调用 → 403（权限门在依赖层，先于业务）", resp.status_code, 403)
    finally:
        env["restore"]()
        await env["engine"].dispose()


# ===========================================================================
# C 段：改余额
# ===========================================================================
async def section_c() -> None:
    R.section("C · 修改用户余额（三种 mode + 审计）")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        super_id = await _seed_super(env["maker"])
        target_id = await _seed_test_user(env["maker"], "e2e_balance_c", balance="100000")
        seeded = await _seed_related_data(env["maker"], target_id)
        # 清掉上面那批数据里会影响余额断言的部分（只留频道钱包，验证“不碰频道”）
        async with env["maker"]() as session:
            for model in (Position, Order, Trade, Settlement, Loan):
                rows = list(
                    (await session.execute(select(model).where(model.user_id == target_id)))
                    .scalars()
                    .all()
                )
                for row in rows:
                    await session.delete(row)
            await session.commit()

        transport = ASGITransport(app=env["app"])
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            token = await _login(client, SUPER_NAME, SUPER_PASSWORD)
            headers = _auth(token)
            url = f"/api/admin/users/{target_id}/balance"

            # ---- C1 密码错 ----
            resp = await client.post(
                url,
                json={"mode": "set", "amount": "1", "reason": "r", "confirm_password": "WRONG"},
                headers=headers,
            )
            R.eq("C1 二次密码错 → 403", resp.status_code, 403)
            R.eq(
                "C2 错误码 INVALID_PASSWORD（前端聚焦密码框，不当成无权限）",
                resp.json().get("code"),
                "INVALID_PASSWORD",
            )

            # ---- C3 原因必填 ----
            resp = await client.post(
                url,
                json={"mode": "set", "amount": "1", "reason": "   ", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("C3 原因空白 → 422（schema 层拦）", resp.status_code, 422)

            # ---- C4 set ----
            resp = await client.post(
                url,
                json={"mode": "set", "amount": "5000", "reason": "彩排后清理", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("C4 mode=set → 200", resp.status_code, 200, )
            body = resp.json()
            R.eq("C5 set：before=100000", body.get("balance_before"), 100000.0)
            R.eq("C6 set：after=5000（覆盖，不是相加）", body.get("balance_after"), 5000.0)

            # ---- C7 add ----
            resp = await client.post(
                url,
                json={"mode": "add", "amount": "2500", "reason": "补发奖励", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            body = resp.json()
            R.eq("C7 add：before=5000", body.get("balance_before"), 5000.0)
            R.eq("C8 add：after=7500", body.get("balance_after"), 7500.0)

            # ---- C9 subtract ----
            resp = await client.post(
                url,
                json={"mode": "subtract", "amount": "10000", "reason": "追回错误发放", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            body = resp.json()
            R.eq("C9 subtract：before=7500", body.get("balance_before"), 7500.0)
            R.eq(
                "C10 ★ subtract 可以扣成负数（= 资不抵债，合法状态）",
                body.get("balance_after"),
                -2500.0,
            )

            # ---- C11 只改大厅，不碰频道钱包 ----
            R.eq(
                "C11 ★★ 响应里列出了频道钱包余额（本接口不改它们）",
                body.get("channel_balances"),
                {str(seeded["channel_id"]): 777.0},
            )
            async with env["maker"]() as session:
                account = (
                    await session.execute(
                        select(ChannelAccount).where(ChannelAccount.user_id == target_id)
                    )
                ).scalars().first()
                R.eq("C12 ★★ 频道钱包余额仍是 777（未被本次改动影响）", float(account.balance), 777.0)
                user = await session.get(User, target_id)
                R.eq("C13 大厅余额 = -2500", float(user.balance), -2500.0)

            # ---- C14 add/subtract 的 0 金额被拒 ----
            resp = await client.post(
                url,
                json={"mode": "add", "amount": "0", "reason": "x", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("C14 mode=add 且金额为 0 → 422（无意义）", resp.status_code, 422)
            resp = await client.post(
                url,
                json={"mode": "set", "amount": "0", "reason": "清零", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("C15 但 mode=set 允许 0（= 清零）", resp.status_code, 200)

            # ---- C16 非法 mode ----
            resp = await client.post(
                url,
                json={"mode": "multiply", "amount": "2", "reason": "x", "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("C16 非法 mode → 422（Literal 枚举拦）", resp.status_code, 422)

            # ---- C17 审计完整 ----
            async with env["maker"]() as session:
                logs = list(
                    (
                        await session.execute(
                            select(AuditLog)
                            .where(AuditLog.action == "admin_adjust_balance")
                            .order_by(AuditLog.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
            R.eq("C17 写了 4 条 admin_adjust_balance（3 次成功 + 1 次 set 0）", len(logs), 4)
            if len(logs) >= 3:
                d = logs[0].detail or {}
                for key, expected_value in (
                    ("mode", "set"),
                    ("amount", 5000.0),
                    ("balance_before", 100000.0),
                    ("balance_after", 5000.0),
                    ("reason", "彩排后清理"),
                    ("operator_id", super_id),
                    ("target_username", "e2e_balance_c"),
                ):
                    R.eq(f"C18 审计 detail.{key} 正确", d.get(key), expected_value)
                R.eq("C19 审计 user_id 指向被改的用户", logs[0].user_id, target_id)
    finally:
        env["restore"]()
        await env["engine"].dispose()


# ===========================================================================
# D 段：批量清理
# ===========================================================================
async def section_d() -> None:
    R.section("D · 批量清理（预览 / 空前缀 / 命中超管 / 真删）")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        super_id = await _seed_super(env["maker"])
        ids = []
        for i in range(4):
            ids.append(await _seed_test_user(env["maker"], f"e2e_bulk_{i}"))
        # 一个“名字开头的干扰项”：e2eX（用来证明 e2e_ 里的下划线被转义）
        decoy_id = await _seed_test_user(env["maker"], "e2eXbulk")
        keep_id = await _seed_test_user(env["maker"], "keep_me")
        # 给其中一个造关联数据，验证批量也级联
        await _seed_related_data(env["maker"], ids[0])

        url = "/api/admin/users/bulk-delete"
        transport = ASGITransport(app=env["app"])
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            token = await _login(client, SUPER_NAME, SUPER_PASSWORD)
            headers = _auth(token)

            # ---- D1 预览：不删 ----
            resp = await client.post(
                url, json={"username_prefix": "e2e_", "preview": True}, headers=headers
            )
            R.eq("D1 预览 → 200", resp.status_code, 200, )
            body = resp.json()
            R.eq("D2 预览 matched=4", body.get("matched"), 4)
            R.eq("D3 预览 deleted=0（真的没删）", body.get("deleted"), 0)
            R.eq("D4 预览返回前 10 个用户名", len(body.get("usernames") or []), 4)
            R.check(
                "D5 ★★ 预览无需密码（只读操作，减少密码被留在输入框的机会）",
                body.get("preview") is True,
            )
            async with env["maker"]() as session:
                R.eq(
                    "D6 预览后用户一个都没少",
                    await _count(session, User, id=ids[0]),
                    1,
                )

            # ---- D7 ★ e2e_ 的下划线被转义（不能匹配 e2eXbulk）----
            R.check(
                "D7 ★★ 前缀 e2e_ 不匹配 e2eXbulk（LIKE 的 _ 已被转义）",
                "e2eXbulk" not in (body.get("usernames") or []),
                f"实际名单：{body.get('usernames')}",
            )
            async with env["maker"]() as session:
                R.eq("D8 干扰项 e2eXbulk 仍存在", await _count(session, User, id=decoy_id), 1)

            # ---- D9 空前缀 ----
            resp = await client.post(
                url, json={"username_prefix": "   ", "preview": True}, headers=headers
            )
            R.eq("D9 空白前缀 → 422（schema 层）", resp.status_code, 422)

            # ---- D10 缺密码真删 ----
            resp = await client.post(
                url, json={"username_prefix": "e2e_", "preview": False}, headers=headers
            )
            R.eq("D10 真删但缺 confirm_password → 400", resp.status_code, 400)
            R.eq(
                "D11 错误码 VALIDATION_ERROR 且指明字段",
                resp.json().get("code"),
                "VALIDATION_ERROR",
            )

            # ---- D12 密码错 ----
            resp = await client.post(
                url,
                json={"username_prefix": "e2e_", "preview": False, "confirm_password": "WRONG"},
                headers=headers,
            )
            R.eq("D12 密码错 → 403", resp.status_code, 403)

            # ---- D13 ★ 命中超管 → 整批拒绝 ----
            # 用前缀 "s" 会命中 superdirector（也有 super_other 之类，造一个）
            await _seed_test_user(env["maker"], "super_second", role=UserRole.SUPER_DIRECTOR)
            resp = await client.post(
                url,
                json={"username_prefix": "super", "preview": False, "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("D13 ★★ 前缀命中超管 → 403", resp.status_code, 403)
            R.eq(
                "D14 错误码 SUPER_DIRECTOR_PROTECTED",
                resp.json().get("code"),
                "SUPER_DIRECTOR_PROTECTED",
            )
            detail = resp.json().get("detail") or {}
            R.check(
                "D15 提示里列出了被保护的账号名",
                "superdirector" in (detail.get("blocked") or []),
                f"blocked={detail.get('blocked')}",
            )
            async with env["maker"]() as session:
                R.eq(
                    "D16 ★★ 被拒时不删一个（连非超管的匹配项也没删）",
                    await _count(session, User, id=super_id),
                    1,
                )
                R.eq(
                    "D17 匹配到的另一个超管也还在",
                    await _count(session, User, username="super_second"),
                    1,
                )

            # 预览也会把超管列出来（让操作者先看到）
            resp = await client.post(
                url, json={"username_prefix": "super", "preview": True}, headers=headers
            )
            R.check(
                "D18 ★ 预览会列出 blocked（让你在确认前就看见）",
                "superdirector" in ((resp.json().get("blocked")) or []),
                f"blocked={resp.json().get('blocked')}",
            )

            # ---- D19 真删 ----
            resp = await client.post(
                url,
                json={"username_prefix": "e2e_bulk_", "preview": False, "confirm_password": SUPER_PASSWORD},
                headers=headers,
            )
            R.eq("D19 真删 → 200", resp.status_code, 200, )
            body = resp.json()
            R.eq("D20 deleted=4", body.get("deleted"), 4)
            R.eq("D21 preview=False 标记", body.get("preview"), False)

            async with env["maker"]() as session:
                total_left = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(User)
                            .where(func.lower(User.username).like("e2e_bulk_%"))
                        )
                    ).scalar_one()
                )
                R.eq("D22 库里的 e2e_bulk_* 全部消失", total_left, 0)
                R.eq(
                    "D23 ★★ 批量删除也级联清了关联数据（持仓）",
                    await _count(session, Position, user_id=ids[0]),
                    0,
                )
                R.eq(
                    "D24 ★ 未被匹配的账号完好（keep_me）",
                    await _count(session, User, id=keep_id),
                    1,
                )
                R.eq(
                    "D25 ★ 干扰项 e2eXbulk 也没被误删",
                    await _count(session, User, id=decoy_id),
                    1,
                )

            # ---- D26 审计：逐条 + 汇总 ----
            async with env["maker"]() as session:
                per_user = list(
                    (
                        await session.execute(
                            select(AuditLog).where(AuditLog.action == "admin_delete_user")
                        )
                    )
                    .scalars()
                    .all()
                )
                summary = list(
                    (
                        await session.execute(
                            select(AuditLog).where(AuditLog.action == "admin_bulk_delete_users")
                        )
                    )
                    .scalars()
                    .all()
                )
            R.eq("D26 ★ 每个被删用户都有一条 admin_delete_user（4 条）", len(per_user), 4)
            R.check(
                "D27 其中带 via=bulk 标记",
                any((row.detail or {}).get("via") == "bulk" for row in per_user),
            )
            R.eq("D28 另写一条汇总审计", len(summary), 1)
            if summary:
                d = summary[0].detail or {}
                R.eq("D29 汇总含 username_prefix", d.get("username_prefix"), "e2e_bulk_")
                R.eq("D30 汇总含 deleted 数", d.get("deleted"), 4)
    finally:
        env["restore"]()
        await env["engine"].dispose()


# ===========================================================================
# F 段：单次上限（P25 补：settings.BULK_DELETE_MAX）
# ===========================================================================
async def section_f() -> None:
    R.section("F · 单次上限（命中超过 BULK_DELETE_MAX 时拒绝真删）")

    from httpx import ASGITransport, AsyncClient

    from app.core.config import get_settings

    max_batch = int(get_settings().BULK_DELETE_MAX)
    R.eq("F1 上限来自 settings（不写死）", max_batch, 200)

    env = await _make_env()
    try:
        await _seed_super(env["maker"])
        # 造 max_batch + 1 个账号 —— 刚好越界一个，最能暴露“用 > 还是 >=”的错
        # ★ 密码哈希**只算一次复用**（见 _seed_test_user 的说明：
        #   否则 201 次 bcrypt × 250ms ≈ 50 秒，会把整个脚本拖爆）。
        from app.core.security import hash_password

        shared_hash = hash_password(TEST_PASSWORD)
        over_prefix = "e2eff"
        ids = []
        for i in range(max_batch + 1):
            ids.append(
                await _seed_test_user(
                    env["maker"],
                    f"{over_prefix}_{i:04d}",
                    precomputed_hash=shared_hash,
                )
            )
        # 再一个“刚好等于上限”的对照组（少一个）
        ok_prefix = "e2fok"
        ok_ids = []
        for i in range(3):
            ok_ids.append(
                await _seed_test_user(
                    env["maker"], f"{ok_prefix}_{i}", precomputed_hash=shared_hash
                )
            )

        url = "/api/admin/users/bulk-delete"
        transport = ASGITransport(app=env["app"])
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            token = await _login(client, SUPER_NAME, SUPER_PASSWORD)
            headers = _auth(token)

            # ---- F2~F5 预览：不受限，但会告知“超了” ----
            resp = await client.post(
                url, json={"username_prefix": over_prefix, "preview": True}, headers=headers
            )
            R.eq("F2 预览（超限）仍返回 200（只读不受限）", resp.status_code, 200)
            body = resp.json()
            R.eq("F3 预览 matched 是真实命中数", body.get("matched"), max_batch + 1)
            R.eq("F4 预览回下发 limit（前端不写死）", body.get("limit"), max_batch)
            R.eq("F5 ★★ 预览就标出 exceeds_limit（界面据此提前禁用删除）", body.get("exceeds_limit"), True)
            R.check(
                "F6 预览的 message 里也写了“请缩小前缀范围”",
                "请缩小前缀范围" in (body.get("message") or ""),
                body.get("message"),
            )
            R.eq("F7 预览没有删任何东西（deleted=0）", body.get("deleted"), 0)

            # ---- F8~F10 真删：被上限拦住 ----
            resp = await client.post(
                url,
                json={
                    "username_prefix": over_prefix,
                    "preview": False,
                    "confirm_password": SUPER_PASSWORD,
                },
                headers=headers,
            )
            R.eq("F8 ★★ 真删超限 → 400", resp.status_code, 400)
            R.eq(
                "F9 错误码 BULK_DELETE_LIMIT_EXCEEDED",
                resp.json().get("code"),
                "BULK_DELETE_LIMIT_EXCEEDED",
            )
            detail = resp.json().get("detail") or {}
            R.eq("F10 detail 带 matched", detail.get("matched"), max_batch + 1)
            R.eq("F11 detail 带 limit", detail.get("limit"), max_batch)
            async with env["maker"]() as session:
                R.eq(
                    "F12 ★★ 被上限拒时**一个都没删**（fail-closed）",
                    await _count(session, User, id=ids[0]),
                    1,
                )

            # ---- F13 边界：命中数 == 上限 → 允许（用 > 而不是 >=）----
            #   造一个“刚好 200”的场景代价太大，这里用**直接改小上限**的方式验证边界：
            #   把 settings 临时改小到命中数，再验证“等于上限”能过。
            settings_obj = get_settings()
            original_max = settings_obj.BULK_DELETE_MAX
            settings_obj.BULK_DELETE_MAX = len(ok_ids)
            try:
                resp = await client.post(
                    url,
                    json={
                        "username_prefix": ok_prefix,
                        "preview": False,
                        "confirm_password": SUPER_PASSWORD,
                    },
                    headers=headers,
                )
                R.eq(
                    "F13 ★ 命中数 == 上限 → 允许删除（边界用 > 而不是 >=）",
                    resp.status_code,
                    200,
                )
                R.eq("F14 确实删了", resp.json().get("deleted"), len(ok_ids))
            finally:
                settings_obj.BULK_DELETE_MAX = original_max

            async with env["maker"]() as session:
                R.eq(
                    "F15 等于上限那批已删",
                    await _count(session, User, id=ok_ids[0]),
                    0,
                )
    finally:
        env["restore"]()
        await env["engine"].dispose()


# ===========================================================================
# E 段：源码接线
# ===========================================================================
def _read(rel: str) -> str:
    return (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def _strip_comments(source: str) -> str:
    """剥掉注释（**必须先剥**：解释代码的注释里必然引用被禁的写法）。"""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    source = re.sub(r"<!--.*?-->", "", source, flags=re.S)
    out: List[str] = []
    for line in source.splitlines():
        stripped = re.sub(r"#.*$", "", line) if not line.strip().startswith("#") else ""
        out.append(stripped)
    return "\n".join(out)


def _route_paths() -> List[str]:
    """从 OpenAPI 取真实注册的路径。

    ⚠️ **不要**再自己拼 settings.API_PREFIX：`app.openapi()['paths']` 里的 key
       已经是带前缀的完整路径（`/api/admin/...`）。
       本脚本第一版拼了一次，于是查的是 `/api/api/...` → 三条都报“未注册”——
       而其实全都挂上了。（误导性很强：看起来像“路由忘了注册”。）
    ★ 也不要用 `app.routes` 递归：FastAPI ≥0.130 的 `_IncludedRouter` 是惰性包含，
      递归展开会**丢掉** `/api` 前缀（docs/03 记录过这个坑）。
    """
    from app.main import app

    return list(app.openapi()["paths"].keys())


def section_e() -> None:
    R.section("E · 源码接线（路由 / 转义 / 错误码）")

    paths = _route_paths()
    R.check(
        "E1 路由已注册：DELETE /api/admin/users/{user_id}",
        "/api/admin/users/{user_id}" in paths,
        f"是否存在：{'/api/admin/users/{user_id}' in paths}",
    )
    R.check(
        "E2 路由已注册：POST /api/admin/users/{user_id}/balance",
        "/api/admin/users/{user_id}/balance" in paths,
    )
    R.check(
        "E3 路由已注册：POST /api/admin/users/bulk-delete",
        "/api/admin/users/bulk-delete" in paths,
    )

    admin_src = _strip_comments(_read("backend/app/api/admin.py"))
    R.check(
        "E4 删用户接口用了 SuperDirectorUser 依赖（仅超管）",
        re.search(r"async def delete_user\([\s\S]{0,600}?admin: SuperDirectorUser", admin_src)
        is not None,
    )
    R.check(
        "E5 三处敏感操作都调用了 _verify_admin_password",
        admin_src.count("_verify_admin_password(") >= 3,
        f"调用次数={admin_src.count('_verify_admin_password(')}",
    )
    R.check(
        "E6 ★ 批量删除把 LIKE 元字符转义了（否则 e2e_ 会误删 e2eXbar）",
        "_escape_like_prefix" in admin_src and "escape=" in admin_src,
    )
    R.check(
        "E7 ★ 删除路径走服务层 purge_user（两条路径共用一套删除逻辑，不留两套口径）",
        admin_src.count("await purge_user(") == 1
        and "_purge_and_audit" in admin_src,
    )
    R.check(
        "E8 ★ 删除后踢线（否则被删账号的浏览器会继续收到行情）",
        "kick_user_everywhere" in admin_src,
    )
    R.check(
        "E9 审计动作名与约定一致",
        '"admin_delete_user"' in admin_src
        and '"admin_adjust_balance"' in admin_src
        and '"admin_bulk_delete_users"' in admin_src,
    )

    svc_src = _strip_comments(_read("backend/app/services/user_admin.py"))
    R.check(
        "E10 ★★ 删除逻辑从 metadata 推导外键（不硬编码表清单）",
        "Base.metadata.tables" in svc_src and "foreign_keys" in svc_src,
    )
    R.check(
        "E11 服务层不使用硬编码表名字符串做删除目标",
        "delete(ref.table)" in svc_src,
    )
    R.check(
        "E12 服务层**不 commit**（事务归一调用方，保证“删除 + 审计”原子）",
        "session.commit" not in svc_src,
    )
    R.check(
        "E12b 调用方（api 层）在删完之后显式 commit",
        admin_src.count("await session.commit()") >= 3,
        f"次数={admin_src.count('await session.commit()')}",
    )
    R.check(
        "E13 未支持的 ON DELETE 规则会显式报错（不静默绕过 DDL 意图）",
        "不支持的外键规则" in svc_src,
    )

    # ---- 单次上限（P25 补）----
    R.check(
        "E19 ★ 上限从 settings 读（不写死 200）",
        "settings.BULK_DELETE_MAX" in admin_src,
    )
    R.check(
        "E20 ★ 上限检查在**密码校验之后**（否则无密码者可探测命中数）",
        admin_src.index("_verify_admin_password(admin, payload.confirm_password, action=\"admin_bulk_delete\")")
        < admin_src.index("if exceeds_limit:"),
    )
    R.check(
        "E21 ★ 上限检查在**超管保护之后**（先报真因：碰到超管比“范围大”更具体）",
        admin_src.index("if blocked:\n        raise SuperDirectorProtectedError(")
        < admin_src.index("if exceeds_limit:"),
    )
    R.check(
        "E22 预览分支会回 limit 与 exceeds_limit（让界面提前提醒）",
        "exceeds_limit=exceeds_limit," in admin_src and "limit=max_batch," in admin_src,
    )
    cfg_src = _strip_comments(_read("backend/app/core/config.py"))
    R.check(
        "E23 settings 里有 BULK_DELETE_MAX（默认 200）",
        "BULK_DELETE_MAX: int = Field(default=200" in cfg_src,
    )

    # ---- pytest 用例文件的**静态**可行性（不跑 pytest，但把它会踩的坑查一遍）----
    test_path = PROJECT_ROOT / "backend/tests/test_api_admin_user_ops.py"
    R.check("E14 pytest 用例文件存在", test_path.is_file())
    if test_path.is_file():
        raw = test_path.read_text(encoding="utf-8")
        tree = ast.parse(raw)

        async_fixtures: List[str] = []
        bad_async_fixtures: List[str] = []
        async_tests: List[str] = []

        def _decorator_names(node: ast.AST) -> List[str]:
            """装饰器名（**带完整路径**）。

            ⚠️ 本函数第一版只取了 `attr`（也就是 `fixture`），
               于是 `pytest_asyncio.fixture` 与 `pytest.fixture` 长得一模一样，
               把**写对的那个**（pytest_asyncio）误报成错的 ——
               典型“检查器自己错了”（docs/09 附录 B 坑 3/4 同一类）。
               这里同时给出完整路径（`pytest_asyncio.fixture`）与短名（`fixture`）。
            """
            names: List[str] = []
            for decorator in node.decorator_list:  # type: ignore[attr-defined]
                if isinstance(decorator, ast.Attribute):
                    base = decorator.value
                    prefix = base.id if isinstance(base, ast.Name) else ""
                    names.append(f"{prefix}.{decorator.attr}" if prefix else decorator.attr)
                elif isinstance(decorator, ast.Name):
                    names.append(decorator.id)
                elif isinstance(decorator, ast.Call):
                    inner = decorator.func
                    if isinstance(inner, ast.Attribute):
                        base = inner.value
                        prefix = base.id if isinstance(base, ast.Name) else ""
                        names.append(f"{prefix}.{inner.attr}" if prefix else inner.attr)
                    elif isinstance(inner, ast.Name):
                        names.append(inner.id)
            return names

        for node in ast.walk(tree):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                decorators = _decorator_names(node)
                if any(name.endswith("fixture") for name in decorators):
                    async_fixtures.append(node.name)
                    # ⚠️ 本项目 asyncio_mode="auto"，但**异步 fixture 仍需显式
                    #     @pytest_asyncio.fixture**（用 @pytest.fixture 会直接报错）。
                    if isinstance(node, ast.AsyncFunctionDef) and not any(
                        name == "pytest_asyncio.fixture" for name in decorators
                    ):
                        bad_async_fixtures.append(f"{node.name}{decorators}")
                if node.name.startswith("test_"):
                    async_tests.append(node.name)

        R.check(
            "E15 每个异步 fixture 都用了 pytest_asyncio.fixture（否则直接报错）",
            not bad_async_fixtures,
            f"有问题：{bad_async_fixtures}",
        )
        R.check("E16 用例数 ≥ 20（本次覆盖 3 个接口的全部关键分支）", len(async_tests) >= 20, f"实际 {len(async_tests)}")
        R.check(
            "E17 用例文件覆盖了三类端点",
            all(
                key in raw
                for key in ('/api/admin/users/{user_id}"', "/balance", "/api/admin/users/bulk-delete")
            ),
        )
        R.check(
            "E18 ★ 用例里显式写了“未被匹配的账号不能被误删”这一断言",
            "keep_me" in raw and "e2eXbulk" in raw,
        )
        print(f"   [info] 异步用例 {len(async_tests)} 个；异步 fixture {len(async_fixtures)} 个")


# ===========================================================================
def main() -> int:
    print("P25 · 超管后台「删用户 / 改余额 / 批量清理」独立验证")
    print(f"项目根：{PROJECT_ROOT}")
    section_a()
    asyncio.run(section_b())
    asyncio.run(section_c())
    asyncio.run(section_d())
    asyncio.run(section_f())
    section_e()
    return R.summary()


if __name__ == "__main__":
    raise SystemExit(main())

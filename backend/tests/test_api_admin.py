# 文件路径: backend/tests/test_api_admin.py
# 用途: 超级导演后台接口测试 —— 导演申请 / 审批 / 用户封禁 / 审计日志 / 频道总览（P24）。
#
# 测试策略
# ------------------------------------------------------------------
#   全部走 **REST 接口**（httpx.AsyncClient + ASGITransport），内存 SQLite，无需真实服务器。
#   超级导演账号直接写库创建 + 真实登录换令牌（系统没有「注册成超级导演」的接口，
#   这一点本身也是设计的一部分：超级导演由种子脚本创建，不能自助申请）。
#
# 【本文件的第一重点：权限矩阵】
#   后台接口是全系统权限最高的入口 —— 批一个导演 = 造一个能改所有人资产的账号。
#   因此每个接口都测三种身份：
#     · 未登录            → 401
#     · 玩家              → 403
#     · 导演（非超管）    → 403   ← 这一条最容易漏！
#   普通导演必须**不能**审批导演、不能封禁用户。若只测「玩家被拒」，
#   把依赖写成 require_director 也能通过，而那是致命的越权
#   （任意玩家说服任一导演互批即可获得导演权限）。
#
# 【本文件的第二重点：审批状态机不可跳步】
#   批准会真正创建导演账号。因此「已审批的申请不能再审」必须钉死：
#   重复批准 → 409；先拒后批 → 409；先批后拒 → 409。
#   只断言 409 不够 —— 还要断言**状态没有变**（万一实现是「先建号再校验」呢）。
#
# 【本文件的第三重点：封禁与断线冻结必须互不干扰】
#   这是本模块最隐蔽的风险点。ws/manager.enforce_offline_policy 会「认领」
#   已冻结的账号（frozen_by_us=True）以便玩家重连时解冻。
#   若封禁复用了 users.frozen，封禁会在玩家断线重连后被静默解除。
#   组 9 用真实 ConnectionManager 复现整条链路来做回归。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  申请（公开接口 / 去重 / 校验 / 密码不外泄）
#   组 2  申请列表（权限 + 状态筛选 + 分页）
#   组 3  批准（建号 / 可登录 / 状态机 / 用户名抢占 / 审计）
#   组 4  拒绝（状态 / 理由必填 / 状态机）
#   组 5  用户列表（权限 + 角色筛选 + 分页）
#   组 6  封禁 / 解封（幂等 / 禁止封自己 / 实际禁止交易）
#   组 7  审计日志查询（按动作 / 用户 / 时间范围筛选）
#   组 8  频道总览
#   组 9  封禁 vs 断线冻结的隔离（回归）

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.base import DirectorApplicationStatus, UserRole
from app.models.director_application import DirectorApplication
from app.models.user import User
from app.services import market

PASSWORD = "pass123456"
ADMIN_PASSWORD = "super123456"

#: 数学的初始价（设计文档 5.1）
MAT_PRICE = "8.10"

#: 所有后台接口（申请除外）—— 用于批量跑权限矩阵
ADMIN_ONLY_GET_ENDPOINTS = (
    "/api/admin/director/applications",
    "/api/admin/users",
    "/api/admin/logs",
    "/api/admin/channels",
)


# ===========================================================================
# 夹具与工具
# ===========================================================================
async def _login(client, username: str, password: str = PASSWORD) -> dict:  # noqa: ANN001
    """登录并返回带令牌的请求头。"""
    resp = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def make_super_director(session, client):  # noqa: ANN001
    """创建超级导演并返回 (user_id, headers)。"""

    async def _make(username: str = "root_director") -> tuple[int, dict]:
        user = User(
            username=username,
            password_hash=hash_password(ADMIN_PASSWORD),
            role=UserRole.SUPER_DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        return user.id, await _login(client, username, ADMIN_PASSWORD)

    return _make


@pytest_asyncio.fixture
async def make_director(session, client):  # noqa: ANN001
    """创建普通导演并返回 (user_id, headers)。"""

    async def _make(username: str = "plain_director") -> tuple[int, dict]:
        user = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(user)
        await session.flush()
        await session.commit()
        return user.id, await _login(client, username)

    return _make


async def _apply(
    client,  # noqa: ANN001
    username: str,
    password: str = PASSWORD,
    reason: Optional[str] = "想带大家盘活班级均分",
) -> Dict[str, Any]:
    """提交一条导演申请（成功时返回响应体）。"""
    resp = await client.post(
        "/api/admin/director/apply",
        json={"username": username, "password": password, "reason": reason},
    )
    assert resp.status_code == 201, f"申请失败: {resp.status_code} {resp.text}"
    return resp.json()


class _FakeWS:
    """最小可用的假 WebSocket（供 ConnectionManager 的回归用例使用）。

    只需要 accept / send_json / close 三个方法 —— 与 ws/manager.py 里
    实际调用到的接口一致（详见 tests/test_ws.py 的同名类，这里刻意不复用，
    避免两个测试模块互相 import 造成耦合）。
    """

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.closed = False
        self.close_code: Optional[int] = None

    async def accept(self) -> None:
        return None

    async def send_json(self, message: Dict[str, Any]) -> None:
        self.sent.append(json.loads(json.dumps(message)))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code


# ===========================================================================
# 组 1：导演申请（公开接口）
# ===========================================================================
class TestDirectorApply:
    """验证目标：任何人可申请，且重复申请被正确拦截。"""

    async def test_apply_without_token_succeeds(self, client):
        """未登录也能申请（申请人此刻还没有账号，必然不能要求令牌）。"""
        body = await _apply(client, "newcomer")
        assert body["status"] == "pending"
        assert body["username"] == "newcomer"
        assert body["reviewed_by"] is None
        assert body["reviewed_at"] is None
        assert body["created_user_id"] is None

    async def test_apply_does_not_create_user_row(self, client, session):
        """申请阶段**不**创建 users 行 —— 账号要等批准才存在。

        若提前建号，就会出现「库里有账号但登不进去」的半成品状态，
        也给了申请人一个可被抢注的用户名。
        """
        body = await _apply(client, "pending_guy")

        user = (
            await session.execute(select(User).where(User.username == "pending_guy"))
        ).scalars().first()
        assert user is None, "申请阶段不该创建 users 行"

        application = await session.get(DirectorApplication, body["id"])
        assert application is not None
        assert application.status == DirectorApplicationStatus.PENDING

    async def test_apply_response_never_leaks_password_hash(self, client):
        """响应体里绝不能出现 password_hash。"""
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "hash_check", "password": PASSWORD, "reason": "x"},
        )
        assert resp.status_code == 201
        raw = resp.text
        assert "password_hash" not in raw
        # 明文密码也不该出现
        assert PASSWORD not in raw

    async def test_apply_stores_hashed_password(self, client, session):
        """存库的是 bcrypt 哈希，不是明文。"""
        body = await _apply(client, "hash_store")
        application = await session.get(DirectorApplication, body["id"])
        assert application.password_hash != PASSWORD
        assert application.password_hash.startswith("$2")  # bcrypt 前缀

    async def test_apply_reason_is_optional(self, client):
        """理由不填也能申请（存 null）。"""
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "no_reason_new", "password": PASSWORD},
        )
        assert resp.status_code == 201
        assert resp.json()["reason"] is None

    async def test_apply_blank_reason_becomes_null(self, client):
        """纯空白理由按未填写处理（不存空串）。"""
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "blank_reason", "password": PASSWORD, "reason": "   "},
        )
        assert resp.status_code == 201
        assert resp.json()["reason"] is None

    async def test_apply_duplicate_pending_conflicts(self, client):
        """同一用户名重复申请 → 409。"""
        await _apply(client, "dup_guy")
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "dup_guy", "password": PASSWORD},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "CONFLICT"

    async def test_apply_duplicate_is_case_insensitive(self, client):
        """大小写不同也算同一个用户名（与登录的大小写不敏感口径一致）。"""
        await _apply(client, "CaseGuy")
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "caseguy", "password": PASSWORD},
        )
        assert resp.status_code == 409, "大小写差异不应绕过重复校验"

    async def test_apply_username_taken_by_registered_user(self, client, make_user):
        """用户名已被注册用户占用 → 409 USERNAME_TAKEN。"""
        await make_user("occupied_name")
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "occupied_name", "password": PASSWORD},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "USERNAME_TAKEN"

    @pytest.mark.parametrize("username", ["ab", "  ", "a" * 33, "has space"])
    async def test_apply_invalid_username(self, client, username):
        """用户名非法 → 422。"""
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": username, "password": PASSWORD},
        )
        assert resp.status_code == 422

    async def test_apply_password_too_short(self, client):
        """密码少于 6 位 → 422。"""
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "short_pwd", "password": "12345"},
        )
        assert resp.status_code == 422

    async def test_apply_password_too_long_in_bytes(self, client):
        """密码 UTF-8 超过 72 字节 → 422（而不是哈希阶段 500）。"""
        # 25 个中文字符 = 75 字节 > 72
        resp = await client.post(
            "/api/admin/director/apply",
            json={"username": "long_pwd", "password": "密" * 25},
        )
        assert resp.status_code == 422

    async def test_apply_writes_audit_log(self, client, session, make_super_director):
        """申请会写一条 director_apply 审计日志。"""
        await _apply(client, "audit_guy")
        _uid, headers = await make_super_director()

        resp = await client.get(
            "/api/admin/logs", params={"action": "director_apply"}, headers=headers
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 1
        assert any(
            log["detail"]["username"] == "audit_guy" for log in body["logs"]
        ), body["logs"]

    async def test_can_reapply_after_rejection(self, client, make_super_director):
        """被拒后允许用同一用户名重新申请（规则明确允许）。"""
        body = await _apply(client, "retry_guy")
        _uid, headers = await make_super_director()

        reject = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "理由不充分"},
            headers=headers,
        )
        assert reject.status_code == 200

        again = await client.post(
            "/api/admin/director/apply",
            json={"username": "retry_guy", "password": PASSWORD, "reason": "这次认真写了"},
        )
        assert again.status_code == 201, again.text
        assert again.json()["id"] != body["id"], "应当是一条新申请"


# ===========================================================================
# 组 2：申请列表（权限 + 筛选）
# ===========================================================================
class TestDirectorApplicationList:
    """验证目标：只有超级导演能看申请列表，且筛选正确。"""

    @pytest.mark.parametrize("endpoint", ADMIN_ONLY_GET_ENDPOINTS)
    async def test_requires_auth(self, client, endpoint):
        """未登录 → 401。"""
        resp = await client.get(endpoint)
        assert resp.status_code == 401

    @pytest.mark.parametrize("endpoint", ADMIN_ONLY_GET_ENDPOINTS)
    async def test_player_forbidden(self, client, make_user, endpoint):
        """玩家 → 403。"""
        _user, headers = await make_user("plain_player_a")
        resp = await client.get(endpoint, headers=headers)
        assert resp.status_code == 403
        assert resp.json()["code"] == "FORBIDDEN"

    @pytest.mark.parametrize("endpoint", ADMIN_ONLY_GET_ENDPOINTS)
    async def test_plain_director_forbidden(self, client, make_director, endpoint):
        """**普通导演也必须被拒（403）** —— 最容易被漏掉的越权点。

        导演之间是互相隔离的租户。若审批接口只要求 require_director，
        任意玩家只要说服（或自己注册）一个导演，就能互批成导演，
        「需要管理员审批」这条规则会直接失效。
        """
        _uid, headers = await make_director("not_super")
        resp = await client.get(endpoint, headers=headers)
        assert resp.status_code == 403, f"{endpoint} 不该对普通导演放行"
        assert resp.json()["code"] == "FORBIDDEN"

    async def test_list_returns_all_and_filters_by_status(
        self, client, make_super_director
    ):
        """列表返回全部；按状态筛选生效。"""
        first = await _apply(client, "list_pending")
        second = await _apply(client, "list_rejected")
        _uid, headers = await make_super_director()

        await client.post(
            "/api/admin/director/reject",
            json={"application_id": second["id"], "reason": "不要"},
            headers=headers,
        )

        all_resp = await client.get("/api/admin/director/applications", headers=headers)
        assert all_resp.status_code == 200
        all_body = all_resp.json()
        assert all_body["total"] == 2
        assert all_body["has_more"] is False

        pending = await client.get(
            "/api/admin/director/applications",
            params={"status": "pending"},
            headers=headers,
        )
        assert pending.json()["total"] == 1
        assert pending.json()["applications"][0]["id"] == first["id"]

        rejected = await client.get(
            "/api/admin/director/applications",
            params={"status": "rejected"},
            headers=headers,
        )
        assert rejected.json()["total"] == 1
        assert rejected.json()["applications"][0]["id"] == second["id"]

        approved = await client.get(
            "/api/admin/director/applications",
            params={"status": "approved"},
            headers=headers,
        )
        assert approved.json()["total"] == 0

    async def test_list_invalid_status_rejected(self, client, make_super_director):
        """非法状态值 → 422（枚举校验）。"""
        _uid, headers = await make_super_director()
        resp = await client.get(
            "/api/admin/director/applications",
            params={"status": "nonsense"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_list_pagination(self, client, make_super_director):
        """分页：limit / offset / has_more 正确。"""
        for index in range(3):
            await _apply(client, f"page_guy_{index}")
        _uid, headers = await make_super_director()

        page1 = await client.get(
            "/api/admin/director/applications",
            params={"limit": 2, "offset": 0},
            headers=headers,
        )
        body1 = page1.json()
        assert len(body1["applications"]) == 2
        assert body1["total"] == 3
        assert body1["has_more"] is True

        page2 = await client.get(
            "/api/admin/director/applications",
            params={"limit": 2, "offset": 2},
            headers=headers,
        )
        body2 = page2.json()
        assert len(body2["applications"]) == 1
        assert body2["has_more"] is False

        # 两页不重叠（同一秒写入的申请很多，排序不稳定就会重/漏）
        ids1 = {item["id"] for item in body1["applications"]}
        ids2 = {item["id"] for item in body2["applications"]}
        assert ids1.isdisjoint(ids2), "分页出现重复记录"
        assert len(ids1 | ids2) == 3, "分页漏掉了申请"

    async def test_list_limit_upper_bound(self, client, make_super_director):
        """limit 超过上限 → 422（防止一次拉爆）。"""
        _uid, headers = await make_super_director()
        resp = await client.get(
            "/api/admin/director/applications",
            params={"limit": 10_000},
            headers=headers,
        )
        assert resp.status_code == 422


# ===========================================================================
# 组 3：批准申请
# ===========================================================================
class TestApproveDirector:
    """验证目标：批准会真正造出可登录的导演账号，且状态机不可跳步。"""

    async def test_approve_creates_loginable_director(self, client, make_super_director):
        """批准后：能用工单里填的密码登录，且角色是 director。"""
        body = await _apply(client, "future_director", password=ADMIN_PASSWORD)
        _uid, headers = await make_super_director()

        resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["created_user_id"] is not None
        assert payload["application"]["status"] == "approved"

        # 真的能登录（走真实鉴权链路）
        login = await client.post(
            "/api/auth/login",
            json={"username": "future_director", "password": ADMIN_PASSWORD},
        )
        assert login.status_code == 200, login.text
        assert login.json()["user"]["role"] == "director"
        assert login.json()["user"]["id"] == payload["created_user_id"]

    async def test_approve_fills_review_fields(self, client, session, make_super_director):
        """批准会回填 reviewed_by / reviewed_at / created_user_id。"""
        body = await _apply(client, "reviewed_guy")
        admin_id, headers = await make_super_director()

        await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )

        application = await session.get(DirectorApplication, body["id"])
        assert application.status == DirectorApplicationStatus.APPROVED
        assert application.reviewed_by == admin_id
        assert application.reviewed_at is not None
        assert application.created_user_id is not None
        # 通过的记录不该带拒绝理由
        assert application.reject_reason is None

    async def test_approve_gives_initial_balance(self, client, session, make_super_director):
        """新导演账号的初始资金是 100000（与其他新账号一致）。"""
        body = await _apply(client, "rich_director")
        _uid, headers = await make_super_director()
        resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        director = await session.get(User, resp.json()["created_user_id"])
        assert director.balance == Decimal("100000")

    async def test_approve_does_not_grant_super_director(self, client, make_super_director):
        """批准只会产生 director，绝不会产生 super_director。"""
        body = await _apply(client, "wannabe_root")
        _uid, headers = await make_super_director()
        await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        login = await client.post(
            "/api/auth/login",
            json={"username": "wannabe_root", "password": PASSWORD},
        )
        assert login.json()["user"]["role"] == "director"
        assert login.json()["user"]["is_super_director"] is False

    async def test_approve_twice_conflicts_and_state_unchanged(
        self, client, session, make_super_director
    ):
        """重复批准 → 409，且**不**创建第二个账号。"""
        body = await _apply(client, "double_approve")
        _uid, headers = await make_super_director()

        first = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert first.status_code == 200
        created_id = first.json()["created_user_id"]

        second = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert second.status_code == 409
        assert second.json()["code"] == "DIRECTOR_APPLICATION_NOT_PENDING"

        application = await session.get(DirectorApplication, body["id"])
        assert application.created_user_id == created_id, "重复批准不该改动画号结果"
        assert application.status == DirectorApplicationStatus.APPROVED

    async def test_approve_after_reject_conflicts(self, client, make_super_director):
        """先拒后批 → 409（状态机不可回退）。"""
        body = await _apply(client, "reject_then_approve")
        _uid, headers = await make_super_director()

        await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "不合适"},
            headers=headers,
        )
        resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert resp.status_code == 409

    async def test_approve_nonexistent_application(self, client, make_super_director):
        """申请不存在 → 404。"""
        _uid, headers = await make_super_director()
        resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": 999_999},
            headers=headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "DIRECTOR_APPLICATION_NOT_FOUND"

    async def test_approve_conflicts_when_username_snatched(
        self, client, session, make_super_director
    ):
        """申请到审批之间用户名被抢注 → 409 USERNAME_TAKEN（而不是 500）。

        这是「申请时校验」无法覆盖的窗口：申请校验只能保证**提交那一刻**用户名空闲。
        """
        body = await _apply(client, "snatched_name")
        _uid, headers = await make_super_director()

        # 另一个玩家在此期间注册了同名账号
        await client.post(
            "/api/auth/register",
            json={"username": "snatched_name", "password": PASSWORD},
        )

        resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "USERNAME_TAKEN"

        # 状态必须保持 pending（不能因为一次失败的批准就被消耗掉）
        application = await session.get(DirectorApplication, body["id"])
        assert application.status == DirectorApplicationStatus.PENDING

    async def test_approve_requires_super_director(self, client, make_director, make_user):
        """普通导演与玩家都不能批准。"""
        body = await _apply(client, "cannot_approve_me")

        _pid, player_headers = await make_user("approve_player")
        player_resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=player_headers,
        )
        assert player_resp.status_code == 403

        _did, director_headers = await make_director("approve_director")
        director_resp = await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=director_headers,
        )
        assert director_resp.status_code == 403, "普通导演不得批准导演"

    async def test_approve_writes_two_audit_logs(self, client, make_super_director):
        """批准写两条审计：申请被批准 + 高权限账号被创建。"""
        body = await _apply(client, "audited_director")
        _uid, headers = await make_super_director()
        await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )

        approve_logs = (
            await client.get(
                "/api/admin/logs", params={"action": "director_approve"}, headers=headers
            )
        ).json()
        assert approve_logs["total"] >= 1

        created_logs = (
            await client.get(
                "/api/admin/logs",
                params={"action": "director_account_created"},
                headers=headers,
            )
        ).json()
        assert created_logs["total"] >= 1


# ===========================================================================
# 组 4：拒绝申请
# ===========================================================================
class TestRejectDirector:
    """验证目标：拒绝必须留理由，且状态机与批准对称。"""

    async def test_reject_sets_status_and_reason(self, client, session, make_super_director):
        """拒绝写入状态、理由、审批人与时间。"""
        body = await _apply(client, "reject_me")
        admin_id, headers = await make_super_director()

        resp = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "先学好数学"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created_user_id"] is None

        application = await session.get(DirectorApplication, body["id"])
        assert application.status == DirectorApplicationStatus.REJECTED
        assert application.reject_reason == "先学好数学"
        assert application.reviewed_by == admin_id
        assert application.reviewed_at is not None
        assert application.created_user_id is None

    async def test_reject_creates_no_user(self, client, session, make_super_director):
        """拒绝不创建任何账号。"""
        body = await _apply(client, "rejected_no_account")
        _uid, headers = await make_super_director()
        await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "不批"},
            headers=headers,
        )
        user = (
            await session.execute(select(User).where(User.username == "rejected_no_account"))
        ).scalars().first()
        assert user is None

    async def test_reject_requires_reason(self, client, make_super_director):
        """拒绝理由必填 → 422。"""
        body = await _apply(client, "need_reason")
        _uid, headers = await make_super_director()

        missing = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"]},
            headers=headers,
        )
        assert missing.status_code == 422

        blank = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "   "},
            headers=headers,
        )
        assert blank.status_code == 422

    async def test_reject_twice_conflicts(self, client, make_super_director):
        """重复拒绝 → 409。"""
        body = await _apply(client, "double_reject")
        _uid, headers = await make_super_director()

        first = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "第一次"},
            headers=headers,
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "第二次"},
            headers=headers,
        )
        assert second.status_code == 409
        assert second.json()["code"] == "DIRECTOR_APPLICATION_NOT_PENDING"

    async def test_reject_after_approve_conflicts(self, client, make_super_director):
        """先批后拒 → 409（不能把已建号的申请改成拒绝）。"""
        body = await _apply(client, "approve_then_reject")
        _uid, headers = await make_super_director()

        await client.post(
            "/api/admin/director/approve",
            json={"application_id": body["id"]},
            headers=headers,
        )
        resp = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "反悔了"},
            headers=headers,
        )
        assert resp.status_code == 409

    async def test_reject_nonexistent_application(self, client, make_super_director):
        """申请不存在 → 404。"""
        _uid, headers = await make_super_director()
        resp = await client.post(
            "/api/admin/director/reject",
            json={"application_id": 999_999, "reason": "x"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_reject_requires_super_director(self, client, make_director):
        """普通导演不能拒绝申请。"""
        body = await _apply(client, "reject_perm_check")
        _uid, headers = await make_director("reject_director")
        resp = await client.post(
            "/api/admin/director/reject",
            json={"application_id": body["id"], "reason": "我说了算"},
            headers=headers,
        )
        assert resp.status_code == 403


# ===========================================================================
# 组 5：用户列表
# ===========================================================================
class TestAdminUserList:
    """验证目标：分页与角色筛选正确。"""

    async def test_role_filter(self, client, make_super_director, make_director, make_user):
        """按角色筛选：player / director / super_director 各自数量正确。"""
        await make_user("ul_player_1")
        await make_user("ul_player_2")
        await make_director("ul_director_1")
        _uid, headers = await make_super_director("ul_super_1")

        players = await client.get(
            "/api/admin/users", params={"role": "player"}, headers=headers
        )
        assert players.status_code == 200
        assert players.json()["total"] == 2
        assert {u["role"] for u in players.json()["users"]} == {"player"}

        directors = await client.get(
            "/api/admin/users", params={"role": "director"}, headers=headers
        )
        assert directors.json()["total"] == 1

        supers = await client.get(
            "/api/admin/users", params={"role": "super_director"}, headers=headers
        )
        assert supers.json()["total"] == 1

    async def test_no_filter_returns_everyone(self, client, make_super_director, make_user):
        """不传 role 返回全部用户。"""
        await make_user("ul_all_1")
        _uid, headers = await make_super_director("ul_super_2")
        resp = await client.get("/api/admin/users", headers=headers)
        assert resp.json()["total"] == 2

    async def test_invalid_role_rejected(self, client, make_super_director):
        """非法角色 → 422。"""
        _uid, headers = await make_super_director("ul_super_3")
        resp = await client.get(
            "/api/admin/users", params={"role": "hacker"}, headers=headers
        )
        assert resp.status_code == 422

    async def test_pagination_is_stable(self, client, make_super_director, make_user):
        """分页不重不漏（同一秒注册的多个用户也不能乱序）。"""
        for index in range(5):
            await make_user(f"ul_page_{index}")
        _uid, headers = await make_super_director("ul_super_4")

        page1 = (
            await client.get(
                "/api/admin/users",
                params={"role": "player", "limit": 3, "offset": 0},
                headers=headers,
            )
        ).json()
        page2 = (
            await client.get(
                "/api/admin/users",
                params={"role": "player", "limit": 3, "offset": 3},
                headers=headers,
            )
        ).json()

        assert page1["total"] == 5
        assert len(page1["users"]) == 3
        assert page1["has_more"] is True
        assert len(page2["users"]) == 2
        assert page2["has_more"] is False

        ids1 = {u["id"] for u in page1["users"]}
        ids2 = {u["id"] for u in page2["users"]}
        assert ids1.isdisjoint(ids2), "分页出现重复用户"
        assert len(ids1 | ids2) == 5, "分页漏掉了用户"

    async def test_response_exposes_both_freeze_flags(self, client, make_super_director):
        """后台用户视图必须同时暴露 frozen 与 banned（否则管理员分不清两种状态）。"""
        _uid, headers = await make_super_director("ul_super_5")
        body = (await client.get("/api/admin/users", headers=headers)).json()
        row = body["users"][0]
        assert "frozen" in row
        assert "banned" in row
        assert row["frozen"] is False
        assert row["banned"] is False

    async def test_response_never_leaks_password_hash(self, client, make_super_director):
        """用户列表绝不能带出 password_hash。"""
        _uid, headers = await make_super_director("ul_super_6")
        resp = await client.get("/api/admin/users", headers=headers)
        assert "password_hash" not in resp.text


# ===========================================================================
# 组 6：封禁 / 解封
# ===========================================================================
class TestFreezeUser:
    """验证目标：封禁幂等、不能封自己、且真的禁止交易。"""

    async def test_freeze_sets_banned_flag(self, client, session, make_super_director, make_user):
        """封禁写入 banned=True。"""
        user_info, _uh = await make_user("freeze_target_1")
        _uid, headers = await make_super_director("freeze_admin_1")

        resp = await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True, "reason": "刷屏"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["user"]["banned"] is True

        target = await session.get(User, user_info["id"])
        assert target.banned is True

    async def test_unfreeze_clears_banned_flag(self, client, session, make_super_director, make_user):
        """解封写回 banned=False。"""
        user_info, _uh = await make_user("freeze_target_2")
        _uid, headers = await make_super_director("freeze_admin_2")

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=headers,
        )
        resp = await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": False},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["user"]["banned"] is False

        target = await session.get(User, user_info["id"])
        assert target.banned is False

    async def test_freeze_is_idempotent(self, client, make_super_director, make_user):
        """重复封禁结果一致（不是「翻转」语义）。

        为什么必须幂等：若实现成「每调一次翻转一次」，
        前端超时重发一次请求就会把封禁变成解封，而调用方毫不知情。
        """
        user_info, _uh = await make_user("freeze_target_3")
        _uid, headers = await make_super_director("freeze_admin_3")

        first = await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=headers,
        )
        second = await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=headers,
        )
        assert first.json()["user"]["banned"] is True
        assert second.json()["user"]["banned"] is True, "重复封禁不应变成解封"

    async def test_freeze_does_not_touch_frozen_flag(
        self, client, session, make_super_director, make_user
    ):
        """封禁只动 banned，绝不碰 frozen。

        这是 banned / frozen 拆开的核心约束：ws 的断线巡检查的是 frozen，
        若后台也去写 frozen，巡检会把它认领成「自己冻的」并在重连时解冻。
        """
        user_info, _uh = await make_user("freeze_target_4")
        _uid, headers = await make_super_director("freeze_admin_4")

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=headers,
        )
        target = await session.get(User, user_info["id"])
        assert target.banned is True
        assert target.frozen is False, "运营封禁不应写 frozen（会被断线巡检误解除）"

    async def test_cannot_freeze_self(self, client, session, make_super_director):
        """不能封禁自己（否则后台永久锁死，只能改库）。"""
        admin_id, headers = await make_super_director("freeze_self_admin")
        resp = await client.post(
            f"/api/admin/users/{admin_id}/freeze",
            json={"frozen": True},
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "SELF_OPERATION_FORBIDDEN"

        admin = await session.get(User, admin_id)
        assert admin.banned is False, "拒绝的操作不能有副作用"

    async def test_freeze_nonexistent_user(self, client, make_super_director):
        """用户不存在 → 404。"""
        _uid, headers = await make_super_director("freeze_admin_5")
        resp = await client.post(
            "/api/admin/users/999999/freeze", json={"frozen": True}, headers=headers
        )
        assert resp.status_code == 404

    async def test_freeze_requires_super_director(self, client, make_director, make_user):
        """玩家与普通导演都不能封禁别人。"""
        victim, _victim_headers = await make_user("freeze_victim")

        _pid, player_headers = await make_user("freeze_attack_player_2")
        player_resp = await client.post(
            f"/api/admin/users/{victim['id']}/freeze",
            json={"frozen": True},
            headers=player_headers,
        )
        assert player_resp.status_code == 403

        _did, director_headers = await make_director("freeze_attack_director")
        director_resp = await client.post(
            f"/api/admin/users/{victim['id']}/freeze",
            json={"frozen": True},
            headers=director_headers,
        )
        assert director_resp.status_code == 403, "普通导演不得封禁用户"

    async def test_banned_user_cannot_trade(self, client, session, make_super_director, make_user):
        """被封禁的账号下单 → 403 USER_BANNED（错误码与断线冻结区分开）。"""
        user_info, user_headers = await make_user("banned_trader")
        _uid, admin_headers = await make_super_director("freeze_admin_6")

        market.set_price_local("MAT", MAT_PRICE)
        # 封禁前可以正常下单
        ok = await client.post(
            "/api/trade/order",
            json={"symbol": "MAT", "side": "buy", "quantity": 1, "leverage": 1},
            headers=user_headers,
        )
        assert ok.status_code == 201, ok.text

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=admin_headers,
        )

        blocked = await client.post(
            "/api/trade/order",
            json={"symbol": "MAT", "side": "buy", "quantity": 1, "leverage": 1},
            headers=user_headers,
        )
        assert blocked.status_code == 403, blocked.text
        assert blocked.json()["code"] == "USER_BANNED"

    async def test_unbanned_user_can_trade_again(self, client, make_super_director, make_user):
        """解封后可以恢复交易。"""
        user_info, user_headers = await make_user("unban_trader")
        _uid, admin_headers = await make_super_director("freeze_admin_7")

        market.set_price_local("MAT", MAT_PRICE)
        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=admin_headers,
        )
        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": False},
            headers=admin_headers,
        )

        resp = await client.post(
            "/api/trade/order",
            json={"symbol": "MAT", "side": "buy", "quantity": 1, "leverage": 1},
            headers=user_headers,
        )
        assert resp.status_code == 201, resp.text

    async def test_freeze_writes_audit_log(self, client, make_super_director, make_user):
        """封禁写 admin_freeze，解封写 admin_unfreeze。"""
        user_info, _uh = await make_user("freeze_audit_user")
        _uid, headers = await make_super_director("freeze_admin_8")

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True, "reason": "测试"},
            headers=headers,
        )
        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": False},
            headers=headers,
        )

        freeze_logs = (
            await client.get(
                "/api/admin/logs", params={"action": "admin_freeze"}, headers=headers
            )
        ).json()
        assert freeze_logs["total"] >= 1

        unfreeze_logs = (
            await client.get(
                "/api/admin/logs", params={"action": "admin_unfreeze"}, headers=headers
            )
        ).json()
        assert unfreeze_logs["total"] >= 1

    async def test_freeze_details_record_operator(self, client, session, make_super_director, make_user):
        """审计详情里记下操作人与被操作人（事后追责的唯一依据）。"""
        user_info, _uh = await make_user("freeze_detail_user")
        admin_id, headers = await make_super_director("freeze_admin_9")

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True, "reason": "恶意刷单"},
            headers=headers,
        )

        logs = (
            await session.execute(
                select(AuditLog)
                .where(AuditLog.action == "admin_freeze")
                .order_by(AuditLog.id.desc())
            )
        ).scalars().all()
        latest = logs[0]
        assert latest.detail["operator_id"] == admin_id
        assert latest.detail["operator_username"] == "freeze_admin_9"
        assert latest.detail["target_username"] == "freeze_detail_user"
        assert latest.detail["reason"] == "恶意刷单"
        assert latest.user_id == user_info["id"]


# ===========================================================================
# 组 7：审计日志查询
# ===========================================================================
class TestAuditLogs:
    """验证目标：action / user_id / 时间范围三种筛选都能用。"""

    async def test_filter_by_action(self, client, make_super_director):
        """按 action 精确筛选。"""
        await _apply(client, "log_action_guy")
        _uid, headers = await make_super_director("log_admin_1")

        resp = await client.get(
            "/api/admin/logs", params={"action": "director_apply"}, headers=headers
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 1
        assert {log["action"] for log in body["logs"]} == {"director_apply"}

    async def test_filter_by_user_id(self, client, make_super_director, make_user):
        """按 user_id 筛选。"""
        user_info, _uh = await make_user("log_user_filter")
        _uid, headers = await make_super_director("log_admin_2")

        await client.post(
            f"/api/admin/users/{user_info['id']}/freeze",
            json={"frozen": True},
            headers=headers,
        )

        resp = await client.get(
            "/api/admin/logs",
            params={"user_id": user_info["id"], "action": "admin_freeze"},
            headers=headers,
        )
        body = resp.json()
        assert body["total"] >= 1
        assert all(log["user_id"] == user_info["id"] for log in body["logs"])

    async def test_time_range_future_start_returns_nothing(self, client, make_super_director):
        """起始时间在未来 → 查不到任何记录。"""
        await _apply(client, "log_time_guy")
        _uid, headers = await make_super_director("log_admin_3")

        resp = await client.get(
            "/api/admin/logs",
            params={"start": "2999-01-01T00:00:00"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["total"] == 0

    async def test_time_range_past_end_returns_nothing(self, client, make_super_director):
        """结束时间在很久以前 → 查不到任何记录。"""
        await _apply(client, "log_time_guy_2")
        _uid, headers = await make_super_director("log_admin_4")

        resp = await client.get(
            "/api/admin/logs",
            params={"end": "2000-01-01T00:00:00"},
            headers=headers,
        )
        assert resp.json()["total"] == 0

    async def test_time_range_covers_now(self, client, make_super_director):
        """起止时间包住当下 → 能查到记录。"""
        await _apply(client, "log_time_guy_3")
        _uid, headers = await make_super_director("log_admin_5")

        resp = await client.get(
            "/api/admin/logs",
            params={"start": "2000-01-01T00:00:00", "end": "2999-01-01T00:00:00"},
            headers=headers,
        )
        assert resp.json()["total"] >= 1

    async def test_timezone_aware_param_does_not_break(self, client, make_super_director):
        """带时区的 ISO 时间也能处理（转换为 naive UTC 后比较）。"""
        await _apply(client, "log_tz_guy")
        _uid, headers = await make_super_director("log_admin_6")

        resp = await client.get(
            "/api/admin/logs",
            params={"start": "2000-01-01T00:00:00+08:00"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["total"] >= 1

    async def test_invalid_datetime_rejected(self, client, make_super_director):
        """时间格式非法 → 422。"""
        _uid, headers = await make_super_director("log_admin_7")
        resp = await client.get(
            "/api/admin/logs", params={"start": "not-a-date"}, headers=headers
        )
        assert resp.status_code == 422

    async def test_logs_ordered_newest_first(self, client, make_super_director, make_user):
        """日志按时间倒序（最新在前），便于排查。"""
        _uid, headers = await make_super_director("log_admin_8")
        first, _h1 = await make_user("log_order_1")
        second, _h2 = await make_user("log_order_2")

        await client.post(
            f"/api/admin/users/{first['id']}/freeze", json={"frozen": True}, headers=headers
        )
        await client.post(
            f"/api/admin/users/{second['id']}/freeze", json={"frozen": True}, headers=headers
        )

        body = (
            await client.get(
                "/api/admin/logs", params={"action": "admin_freeze"}, headers=headers
            )
        ).json()
        ids = [log["id"] for log in body["logs"]]
        assert ids == sorted(ids, reverse=True), f"日志未按倒序返回: {ids}"

    async def test_logs_pagination(self, client, make_super_director):
        """日志分页。"""
        for index in range(3):
            await _apply(client, f"log_page_guy_{index}")
        _uid, headers = await make_super_director("log_admin_9")

        page = (
            await client.get(
                "/api/admin/logs",
                params={"action": "director_apply", "limit": 2, "offset": 0},
                headers=headers,
            )
        ).json()
        assert page["total"] == 3
        assert len(page["logs"]) == 2
        assert page["has_more"] is True


# ===========================================================================
# 组 8：频道总览
# ===========================================================================
class TestAdminChannels:
    """验证目标：总览能看到全部频道（含他人频道）、人数与导演名。"""

    async def test_empty_when_no_channel(self, client, make_super_director):
        """没有频道时返回空列表而不是报错。"""
        _uid, headers = await make_super_director("chan_admin_1")
        resp = await client.get("/api/admin/channels", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["channels"] == []
        assert body["total"] == 0

    async def test_shows_all_directors_channels(self, client, make_director, make_user, make_super_director):
        """超级导演能看到**别人**创建的频道（含导演名与玩家数）。"""
        director_id, director_headers = await make_director("chan_owner")

        created = await client.post(
            "/api/channel/create",
            json={"name": "三年二班", "mode": "C"},
            headers=director_headers,
        )
        assert created.status_code == 201, created.text
        channel_id = created.json()["id"]

        _player, player_headers = await make_user("chan_player")
        joined = await client.post(
            "/api/channel/join",
            json={"invite_code": created.json()["invite_code"]},
            headers=player_headers,
        )
        assert joined.status_code == 200, joined.text

        _uid, admin_headers = await make_super_director("chan_admin_2")
        body = (await client.get("/api/admin/channels", headers=admin_headers)).json()

        assert body["total"] == 1
        row = body["channels"][0]
        assert row["id"] == channel_id
        assert row["name"] == "三年二班"
        assert row["mode"] == "C"
        assert row["status"] == "waiting"
        assert row["director_id"] == director_id
        assert row["director_username"] == "chan_owner"
        assert row["player_count"] == 1
        assert row["online_count"] == 0

    async def test_running_count(self, client, make_director, make_super_director):
        """running_count 只统计进行中的频道。"""
        _did, director_headers = await make_director("chan_owner_2")

        first = (
            await client.post(
                "/api/channel/create",
                json={"name": "一班", "mode": "C"},
                headers=director_headers,
            )
        ).json()
        await client.post(
            "/api/channel/create",
            json={"name": "二班", "mode": "C"},
            headers=director_headers,
        )

        # 把第一个频道切到 running（导演控制台是 start / pause / resume / end 四个接口，
        # 没有统一的 /status —— 见 api/director.py 的说明）
        started = await client.post(
            "/api/director/start",
            json={"channel_id": first["id"]},
            headers=director_headers,
        )
        assert started.status_code == 200, started.text

        _uid, admin_headers = await make_super_director("chan_admin_3")
        body = (await client.get("/api/admin/channels", headers=admin_headers)).json()

        assert body["total"] == 2
        assert body["running_count"] == 1

    async def test_player_count_aggregation(self, client, make_director, make_user, make_super_director):
        """多个频道的玩家数各自独立统计（验证聚合查询没有串味）。"""
        _did, director_headers = await make_director("chan_owner_3")

        channel_a = (
            await client.post(
                "/api/channel/create",
                json={"name": "A 班", "mode": "C"},
                headers=director_headers,
            )
        ).json()
        channel_b = (
            await client.post(
                "/api/channel/create",
                json={"name": "B 班", "mode": "C"},
                headers=director_headers,
            )
        ).json()

        for index in range(2):
            _p, ph = await make_user(f"aggregation_player_{index}")
            await client.post(
                "/api/channel/join",
                json={"invite_code": channel_a["invite_code"]},
                headers=ph,
            )

        _p3, ph3 = await make_user("aggregation_player_3")
        await client.post(
            "/api/channel/join",
            json={"invite_code": channel_b["invite_code"]},
            headers=ph3,
        )

        _uid, admin_headers = await make_super_director("chan_admin_4")
        body = (await client.get("/api/admin/channels", headers=admin_headers)).json()
        by_id = {row["id"]: row for row in body["channels"]}

        assert by_id[channel_a["id"]]["player_count"] == 2
        assert by_id[channel_b["id"]]["player_count"] == 1

    async def test_plain_director_forbidden(self, client, make_director):
        """普通导演看不到全局总览（只能看自己的频道，走 /api/channel/mine）。"""
        _uid, headers = await make_director("chan_plain")
        resp = await client.get("/api/admin/channels", headers=headers)
        assert resp.status_code == 403


# ===========================================================================
# 组 9：封禁 vs 断线冻结的隔离（回归）
# ===========================================================================
class TestBanSurvivesOfflineSweep:
    """验证目标：运营封禁不会被「断线巡检 + 重连解冻」静默解除。

    这是 banned / frozen 必须拆成两个字段的原因。若复用 users.frozen，
    下面这条链路会把封禁悄悄抹掉：

        后台封禁（frozen=True）
          → 玩家离线超 30 秒
          → ws 巡检看到 user.frozen 为真，把账号**认领**为「自己冻的」
            （frozen_by_us=True，以便玩家重连时解冻）
          → 玩家重连 → 巡检解冻（frozen=False）→ 封禁失效

    玩家不需要做任何事，只要断线重连一次就能绕开封禁。
    """

    async def test_banned_flag_survives_freeze_and_thaw_cycle(self, session):
        """完整走一遍「离线冻结 → 重连解冻」，banned 始终为真。"""
        import time

        from app.ws.manager import ConnectionManager

        user = User(
            username="ban_cycle_user",
            password_hash="x",
            banned=True,  # 模拟后台封禁
        )
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        try:
            # ---- 1) 玩家本来在线，然后掉线 ----
            await mgr.connect(1, user.id, _FakeWS())
            await mgr.disconnect(1, user.id)

            # 把「离线起点」拨到 31 秒前（比 sleep 30 快且确定）
            mgr._presence[user.id].last_offline_at = time.monotonic() - 31

            # ---- 2) 巡检：断线超阈 → 冻结 frozen ----
            frozen_result = await mgr.enforce_offline_policy(session)
            assert user.id in frozen_result.frozen
            assert user.frozen is True, "断线巡检应当冻结 frozen"
            assert user.banned is True, "断线巡检绝不能改动 banned"
            assert user.can_trade is False

            # ---- 3) 玩家重连 → 巡检解冻 frozen ----
            await mgr.connect(1, user.id, _FakeWS())
            thaw_result = await mgr.enforce_offline_policy(session)

            assert user.id in thaw_result.thawed
            assert user.frozen is False, "重连应当解除断线冻结"
            # ★ 最关键的一条：封禁必须仍在
            assert user.banned is True, "重连把运营封禁解除了 —— 封禁字段被复用导致的漏洞"
            assert user.can_trade is False, "被封禁的账号即使重连也不能交易"
        finally:
            await mgr.close_all()

    async def test_unbanned_user_is_only_frozen_by_disconnect(self, session):
        """对照组：没有封禁的玩家，断线巡检行为与从前完全一致。"""
        import time

        from app.ws.manager import ConnectionManager

        user = User(username="no_ban_user", password_hash="x")
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        try:
            await mgr.connect(1, user.id, _FakeWS())
            await mgr.disconnect(1, user.id)
            mgr._presence[user.id].last_offline_at = time.monotonic() - 31

            result = await mgr.enforce_offline_policy(session)
            assert user.id in result.frozen
            assert user.frozen is True
            assert user.banned is False
        finally:
            await mgr.close_all()

    async def test_can_trade_only_reflects_banned(self):
        """User.can_trade **只看 banned**（【A122】：frozen 不再阻止交易）。

        ⚠️ 本用例以前断言「frozen 也会让 can_trade 为 False」，随 A122 改掉。
           理由：断线冻结是会话状态（切标签页都会触发），而解冻以前只发生在
           15 秒一轮的巡检里 —— 让玩家因此无法下单是在让他白担损失机会。
           `banned`（运营封禁）才是真正的门，且必须永远为真。
        """
        assert User(username="x", password_hash="h").can_trade is True
        # ★ frozen 不影响交易资格
        assert User(username="x", password_hash="h", frozen=True).can_trade is True
        # ★ banned 仍然拦（这条绝不能被放松）
        assert User(username="x", password_hash="h", banned=True).can_trade is False
        assert (
            User(username="x", password_hash="h", frozen=True, banned=True).can_trade is False
        )


# ===========================================================================
# 组 10：路由与数据库完整性
# ===========================================================================
class TestAdminRouting:
    """验证目标：后台路由已正确挂载，且新表已进入模型元数据。"""

    def test_admin_routes_registered(self):
        """8 个后台接口全部出现在路由表里。

        ⚠️ 为什么用 app.openapi() 而不是遍历 app.routes：
          FastAPI >= 0.130 用 `_IncludedRouter` 惰性包含子路由，
          递归展开时**拿不到各层 include 的前缀**（/api 会被丢掉），
          于是只能看到 `/director/apply` 这种不完整的路径，误判为「路由没挂上」。
          OpenAPI paths 是框架已解析完毕的完整路径，最适合做这类断言。
          （后台接口全是 REST，不存在 WebSocket 不入 OpenAPI 的问题。）
        """
        from app.main import app

        paths = set(app.openapi().get("paths", {}).keys())

        expected = {
            "/api/admin/director/apply",
            "/api/admin/director/applications",
            "/api/admin/director/approve",
            "/api/admin/director/reject",
            "/api/admin/users",
            "/api/admin/users/{user_id}/freeze",
            "/api/admin/logs",
            "/api/admin/channels",
        }
        assert expected <= paths, f"缺失路由: {expected - paths}"

    def test_director_application_table_registered(self):
        """director_applications 必须注册进 Base.metadata（否则 autogenerate 会漏表）。"""
        from app.core.database import Base

        assert "director_applications" in Base.metadata.tables

    def test_director_applications_has_two_foreign_keys(self):
        """申请表有两条外键（审批人 / 被创建的账号），且都是 SET NULL。

        用 SET NULL 而不是 CASCADE：删掉用户不能连带删掉审批历史，
        否则「这个导演是谁批的」就永远查不到了。
        """
        from app.core.database import Base

        table = Base.metadata.tables["director_applications"]
        fks = list(table.foreign_keys)
        assert len(fks) == 2
        for fk in fks:
            assert fk.ondelete == "SET NULL", f"{fk} 的动态行为应为 SET NULL"

    def test_application_model_not_in_responses(self):
        """申请模型的响应 schema 不含 password_hash（结构性保证）。"""
        from app.schemas.admin import DirectorApplicationOut

        assert "password_hash" not in DirectorApplicationOut.model_fields

# 文件路径: backend/tests/test_api_auth.py
# 用途: 认证接口测试（httpx.AsyncClient + 内存 SQLite + fakeredis）。
#
# 测试策略
# ------------------------------------------------------------------
# · 用 httpx.ASGITransport 直接调用 ASGI 应用，**不启动真实服务器**（无需端口）。
# · ASGITransport 不触发 lifespan，因此 main.py 的调度器不会启动
#   —— 单测里不会有后台任务偷偷改数据库。
# · 数据库用内存 SQLite，Redis 用 fakeredis，全部离线运行。
#
# 覆盖目标：
#   1) 注册：成功 / 重名 / 参数非法（用户名、密码、字节长度）
#   2) 登录：成功 / 密码错 / 用户不存在 / 锁定（5 次）
#   3) 令牌：/me 鉴权、无效令牌、过期/类型错误
#   4) 刷新：成功轮换、旧 refresh 复用被拒、access 冒充 refresh 被拒
#   5) 登出：黑名单立即生效
#   6) 安全：响应里绝不出现 password_hash；错误响应体格式统一
#   7) 健康检查：始终 200（不因依赖抖动导致平台重启实例）

from __future__ import annotations

import pytest

# 注册接口要求密码至少 6 位
VALID_PASSWORD = "pass123456"


# ===========================================================================
# 组 1：注册
# ===========================================================================
class TestRegister:
    """验证目标：注册即发放令牌、初始资金 100000、角色固定为 player。"""

    async def test_register_success(self, client):
        """注册成功：201 + 令牌对 + 用户信息。"""
        resp = await client.post(
            "/api/auth/register",
            json={"username": "alice", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 201, resp.text

        data = resp.json()
        assert data["access_token"]
        assert data["refresh_token"]
        assert data["token_type"] == "bearer"
        assert data["expires_in"] > 0
        assert data["refresh_expires_in"] > 0

        user = data["user"]
        assert user["username"] == "alice"
        assert user["role"] == "player"          # 注册不能自封导演
        assert user["balance"] == 100000.0       # 初始资金
        assert user["frozen"] is False
        assert user["is_director"] is False

    async def test_password_hash_never_returned(self, client):
        """安全断言：任何响应里都不允许出现 password_hash。"""
        resp = await client.post(
            "/api/auth/register",
            json={"username": "nohash", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 201
        assert "password_hash" not in resp.text
        assert "password" not in resp.json()["user"]

    async def test_duplicate_username_conflict(self, client):
        """重名注册 → 409 + code=USERNAME_TAKEN。"""
        await client.post(
            "/api/auth/register",
            json={"username": "bob", "password": VALID_PASSWORD},
        )
        resp = await client.post(
            "/api/auth/register",
            json={"username": "bob", "password": VALID_PASSWORD},
        )

        assert resp.status_code == 409
        assert resp.json()["code"] == "USERNAME_TAKEN"

    async def test_duplicate_username_is_case_insensitive(self, client):
        """用户名大小写不敏感：Bob 与 bob 视为同一个账号。"""
        await client.post(
            "/api/auth/register",
            json={"username": "bob", "password": VALID_PASSWORD},
        )
        resp = await client.post(
            "/api/auth/register",
            json={"username": "BOB", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 409

    @pytest.mark.parametrize(
        "username,reason",
        [
            ("ab", "过短"),          # 少于 3 字符
            ("a" * 33, "过长"),      # 超过 32 字符
            ("has space", "含空格"),
            ("   ", "全空格"),
        ],
    )
    async def test_invalid_username_rejected(self, client, username, reason):
        """非法用户名 → 422（4 项：过短/过长/含空格/全空格）。"""
        resp = await client.post(
            "/api/auth/register",
            json={"username": username, "password": VALID_PASSWORD},
        )
        assert resp.status_code == 422, f"{reason} 应被拒绝: {resp.text}"
        assert resp.json()["code"] == "VALIDATION_ERROR"

    async def test_short_password_rejected(self, client):
        """密码少于 6 位 → 422。"""
        resp = await client.post(
            "/api/auth/register",
            json={"username": "shortpw", "password": "12345"},
        )
        assert resp.status_code == 422

    async def test_password_over_bcrypt_limit_rejected(self, client):
        """密码 UTF-8 字节数超过 72 → 422（而不是哈希阶段的 500）。

        25 个中文字符 = 75 字节 > 72，但字符数 25 < 64（schemas 的 max_length），
        因此这里必须靠「字节数」校验拦下，否则会 500。
        """
        resp = await client.post(
            "/api/auth/register",
            json={"username": "longpw", "password": "测" * 25},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "VALIDATION_ERROR"

    async def test_validation_error_body_shape(self, client):
        """参数校验失败的响应体结构统一：code / message / detail.errors。"""
        resp = await client.post("/api/auth/register", json={"username": "ab"})
        assert resp.status_code == 422

        body = resp.json()
        assert body["code"] == "VALIDATION_ERROR"
        assert "message" in body
        assert isinstance(body["detail"]["errors"], list)
        assert body["detail"]["errors"], "应至少给出一条字段级错误"


# ===========================================================================
# 组 2：登录
# ===========================================================================
class TestLogin:
    """验证目标：凭证校验正确，失败信息不泄露账号是否存在。"""

    async def test_login_success(self, client):
        """注册后登录成功：返回新令牌对与用户信息。"""
        await client.post(
            "/api/auth/register",
            json={"username": "carol", "password": VALID_PASSWORD},
        )
        resp = await client.post(
            "/api/auth/login",
            json={"username": "carol", "password": VALID_PASSWORD},
        )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["access_token"]
        assert data["user"]["username"] == "carol"
        assert data["user"]["last_login"] is not None  # 登录成功会写登录时间

    async def test_login_username_case_insensitive(self, client):
        """登录时用户名大小写不敏感。"""
        await client.post(
            "/api/auth/register",
            json={"username": "dave", "password": VALID_PASSWORD},
        )
        resp = await client.post(
            "/api/auth/login",
            json={"username": "DAVE", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 200

    async def test_wrong_password_returns_401(self, client):
        """密码错误 → 401 + AUTH_FAILED。"""
        await client.post(
            "/api/auth/register",
            json={"username": "erin", "password": VALID_PASSWORD},
        )
        resp = await client.post(
            "/api/auth/login",
            json={"username": "erin", "password": "wrong-password"},
        )

        assert resp.status_code == 401
        assert resp.json()["code"] == "AUTH_FAILED"

    async def test_unknown_user_returns_same_error(self, client):
        """用户不存在与密码错误返回**同一个** code（防用户名枚举）。"""
        resp = await client.post(
            "/api/auth/login",
            json={"username": "ghost-nonexistent", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "AUTH_FAILED"

    async def test_lockout_after_five_failures(self, client):
        """连续失败 5 次 → 第 5 次起返回 429（RATE_LIMITED），锁定 15 分钟。"""
        await client.post(
            "/api/auth/register",
            json={"username": "frank", "password": VALID_PASSWORD},
        )

        # 第 1~4 次：普通认证失败
        for index in range(4):
            resp = await client.post(
                "/api/auth/login",
                json={"username": "frank", "password": "bad-password"},
            )
            assert resp.status_code == 401, f"第 {index + 1} 次应返回 401"

        # 第 5 次：触发锁定
        resp = await client.post(
            "/api/auth/login",
            json={"username": "frank", "password": "bad-password"},
        )
        assert resp.status_code == 429
        assert resp.json()["code"] == "RATE_LIMITED"

        # 第 6 次：即使密码正确也被锁定拦下
        resp = await client.post(
            "/api/auth/login",
            json={"username": "frank", "password": VALID_PASSWORD},
        )
        assert resp.status_code == 429, "锁定期间正确密码也应被拒绝"

    async def test_success_clears_failure_counter(self, client):
        """登录成功会清空失败计数，不会累积到锁定。"""
        await client.post(
            "/api/auth/register",
            json={"username": "grace", "password": VALID_PASSWORD},
        )
        for _ in range(3):
            await client.post(
                "/api/auth/login",
                json={"username": "grace", "password": "bad-password"},
            )
        # 成功一次
        ok = await client.post(
            "/api/auth/login",
            json={"username": "grace", "password": VALID_PASSWORD},
        )
        assert ok.status_code == 200

        # 再失败 4 次也不应锁定（因为计数已清零）
        for index in range(4):
            resp = await client.post(
                "/api/auth/login",
                json={"username": "grace", "password": "bad-password"},
            )
            assert resp.status_code == 401, f"清零后第 {index + 1} 次失败应为 401"


# ===========================================================================
# 组 3：当前用户与鉴权
# ===========================================================================
class TestCurrentUser:
    """验证目标：无令牌 / 坏令牌 / 好令牌三种情况的行为正确。"""

    async def test_me_requires_token(self, client):
        """不带令牌 → 401 + TOKEN_INVALID。"""
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401
        assert resp.json()["code"] == "TOKEN_INVALID"

    async def test_me_with_valid_token(self, client, make_user):
        """带有效令牌 → 200 + 用户信息。"""
        _user, headers = await make_user("henry")
        resp = await client.get("/api/auth/me", headers=headers)

        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "henry"
        assert data["balance"] == 100000.0
        assert data["reset_count"] == 0
        assert data["is_super_director"] is False

    async def test_me_with_garbage_token(self, client):
        """乱写的令牌 → 401。"""
        resp = await client.get(
            "/api/auth/me", headers={"Authorization": "Bearer not-a-real-jwt"}
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "TOKEN_INVALID"

    async def test_me_rejects_refresh_token(self, client, make_user):
        """拿 refresh token 访问业务接口 → 401（令牌类型必须校验）。

        若不校验类型，7 天的 access 有效期会被悄悄放大到 30 天。
        """
        _user, _headers = await make_user("ivan")
        login = await client.post(
            "/api/auth/login",
            json={"username": "ivan", "password": VALID_PASSWORD},
        )
        refresh_token = login.json()["refresh_token"]

        resp = await client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {refresh_token}"}
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "TOKEN_INVALID"

    async def test_error_response_carries_request_id(self, client):
        """错误响应带 X-Request-ID，便于线上排查。"""
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401
        assert resp.headers.get("X-Request-ID")


# ===========================================================================
# 组 4：刷新令牌
# ===========================================================================
class TestRefresh:
    """验证目标：刷新轮换正确，旧 refresh 一次性失效。"""

    async def test_refresh_success(self, client, make_user):
        """用 refresh token 换新令牌对。"""
        _user, _headers = await make_user("judy")
        login = await client.post(
            "/api/auth/login",
            json={"username": "judy", "password": VALID_PASSWORD},
        )
        old_refresh = login.json()["refresh_token"]

        resp = await client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert resp.status_code == 200, resp.text

        data = resp.json()
        assert data["access_token"]
        assert data["refresh_token"]
        # 新 refresh 必须与旧的不同（轮换，而不是原样返回）
        assert data["refresh_token"] != old_refresh

    async def test_new_access_token_works(self, client, make_user):
        """刷新得到的 access token 可以正常访问 /me。"""
        _user, _headers = await make_user("kate")
        login = await client.post(
            "/api/auth/login",
            json={"username": "kate", "password": VALID_PASSWORD},
        )
        refreshed = await client.post(
            "/api/auth/refresh",
            json={"refresh_token": login.json()["refresh_token"]},
        )
        new_access = refreshed.json()["access_token"]

        resp = await client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {new_access}"}
        )
        assert resp.status_code == 200
        assert resp.json()["username"] == "kate"

    async def test_old_refresh_token_cannot_be_reused(self, client, make_user):
        """旧 refresh token 用过一次后立即失效（防重放）。"""
        _user, _headers = await make_user("leo")
        login = await client.post(
            "/api/auth/login",
            json={"username": "leo", "password": VALID_PASSWORD},
        )
        old_refresh = login.json()["refresh_token"]

        first = await client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert first.status_code == 200

        second = await client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert second.status_code == 401
        assert second.json()["code"] == "TOKEN_INVALID"

    async def test_access_token_rejected_as_refresh(self, client, make_user):
        """拿 access token 去刷新 → 401（类型不符）。"""
        _user, headers = await make_user("mona")
        access = headers["Authorization"].split(" ", 1)[1]

        resp = await client.post("/api/auth/refresh", json={"refresh_token": access})
        assert resp.status_code == 401

    async def test_refresh_with_garbage(self, client):
        """乱写的 refresh token → 401。"""
        resp = await client.post("/api/auth/refresh", json={"refresh_token": "garbage"})
        assert resp.status_code == 401


# ===========================================================================
# 组 5：登出
# ===========================================================================
class TestLogout:
    """验证目标：登出后令牌立即失效（Redis 黑名单）。"""

    async def test_logout_revokes_access_token(self, client, make_user):
        """登出后原 access token 不可再用。"""
        _user, headers = await make_user("nina")

        # 登出前可用
        assert (await client.get("/api/auth/me", headers=headers)).status_code == 200

        logout = await client.post("/api/auth/logout", json={}, headers=headers)
        assert logout.status_code == 200, logout.text

        # 登出后立即失效
        after = await client.get("/api/auth/me", headers=headers)
        assert after.status_code == 401
        assert after.json()["code"] == "TOKEN_INVALID"

    async def test_logout_with_refresh_token(self, client, make_user):
        """登出时一并传入 refresh token，则该 refresh 也无法再刷新。"""
        _user, headers = await make_user("oscar")
        login = await client.post(
            "/api/auth/login",
            json={"username": "oscar", "password": VALID_PASSWORD},
        )
        refresh_token = login.json()["refresh_token"]

        logout = await client.post(
            "/api/auth/logout",
            json={"refresh_token": refresh_token},
            headers=headers,
        )
        assert logout.status_code == 200

        resp = await client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
        assert resp.status_code == 401

    async def test_logout_requires_auth(self, client):
        """未登录调用登出 → 401。"""
        resp = await client.post("/api/auth/logout", json={})
        assert resp.status_code == 401


# ===========================================================================
# 组 6：健康检查
# ===========================================================================
class TestHealth:
    """验证目标：健康检查始终 200，依赖状态放在 body 里。"""

    async def test_health_always_200(self, client):
        """测试环境下真实 PostgreSQL 不可用，但 /health 仍须返回 200。

        这是刻意的设计：平台（Railway/Vercel）的健康检查一旦看到 5xx
        就会重启或摘除实例，而「Redis 抖动」不该引发雪崩式重启循环。
        """
        resp = await client.get("/health")
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["status"] in {"ok", "degraded"}
        assert set(body["dependencies"]) == {"database", "redis"}
        assert "scheduler" in body
        assert "market" in body

    async def test_root_endpoint(self, client):
        """根路径给出文档与健康检查入口。"""
        resp = await client.get("/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["docs"] == "/docs"
        assert body["api_prefix"] == "/api"

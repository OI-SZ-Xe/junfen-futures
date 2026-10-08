# 文件路径: backend/tests/test_api_change_password.py
# 用途: 修改密码接口测试（POST /api/auth/change-password）。
#
# 测试策略
# ------------------------------------------------------------------
#   全部走 REST 接口（httpx.AsyncClient + ASGITransport + 内存 SQLite + fakeredis）。
#
# 【本文件的重点：改密码不只是「改一行哈希」】
#   1) ★★ 改密码后，**其它设备的旧令牌必须失效**。
#      本项目 access token 有效期 7 天、refresh 30 天 ——
#      若只改哈希，被窃取的会话还能继续用一个月，而用户以为「改了就安全了」。
#      用例覆盖：旧 access → 401；旧 refresh → 401（否则能刷出一对新令牌）；
#      新令牌 → 正常。
#   2) ★★ 用户**自己不能掉线**：接口必须返回新令牌对。
#      否则改完密码下一个请求就 401，用户会以为「改密码把账号弄坏了」。
#   3) 旧密码校验、新密码规则、旧密码错误用 403（不是 401）。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  权限与参数校验
#   组 2  旧密码校验（403 INVALID_PASSWORD）
#   组 3  新密码规则（长度 / 字节 / 与旧密码相同）
#   组 4  改密成功后的令牌行为（本项目最要紧的一组）
#   组 5  登录行为随之改变
#   组 6  安全：不泄露密码哈希 / Redis 不可用时的诚实降级

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from typing import Iterator

import app.core.security as security_module
from app.services.auth import (
    is_token_before_password_change,
    password_changed_key,
)

PASSWORD = "pass123456"
NEW_PASSWORD = "newpass654321"


@contextlib.contextmanager
def _clock_offset(seconds: int) -> Iterator[None]:
    """临时把**令牌签发时间**偏移若干秒（负数 = 过去）。

    ★★ 为什么必须这么做（这是我的测试第一版真实踩到的坑）
      JWT 的 `iat` 只有**秒级精度**，而失效判定是 `iat < 改密时刻`。
      若测试在同一秒里「注册 → 改密码」，旧令牌的 `iat` 恰好等于改密时刻，
      严格小于就不成立 → 旧令牌**不会被拒**，断言 401 的用例会假失败。

      而真实场景不是这样的：玩家的另一台设备是**几分钟前**登录的，
      改密码在之后。因此正确做法是把「登录」放在过去，而不是放宽判定 ——
      放宽到 `<=` 会把**刚签发的那个新令牌**（同一秒）也判为失效，
      用户改完密码立刻被踢下线。

    ⚠️ 只改 `_now`（签发时间），不动 `mark_password_changed` 里用的
       `datetime.now(...)` —— 那一边必须是真实的当前时间。
    """
    original = security_module._now

    def _shifted() -> datetime:
        return datetime.now(tz=timezone.utc) + timedelta(seconds=seconds)

    security_module._now = _shifted  # type: ignore[assignment]
    try:
        yield
    finally:
        security_module._now = original  # type: ignore[assignment]


async def _register(client, username: str, password: str = PASSWORD) -> dict:
    """注册并返回完整响应体（含令牌对）。"""
    resp = await client.post(
        "/api/auth/register", json={"username": username, "password": password}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _register_earlier(
    client, username: str, *, seconds_ago: int, password: str = PASSWORD
) -> dict:
    """注册一个「在 seconds_ago 秒之前就登录了」的会话（用于验证旧令牌失效）。

    这样拿到的一对令牌，其 `iat` 真的早于之后的改密时刻。
    """
    with _clock_offset(-abs(seconds_ago)):
        return await _register(client, username, password)


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _change(client, token: str, old: str, new: str):
    """调改密码接口。"""
    return await client.post(
        "/api/auth/change-password",
        json={"old_password": old, "new_password": new},
        headers=_headers(token),
    )


# ===========================================================================
# 组 1：权限与参数校验
# ===========================================================================
class TestAccessAndValidation:
    """验证目标：必须登录；参数非法是 422（带字段定位）。"""

    async def test_requires_auth(self, client):
        """★ 未登录 → 401（改密码必须知道改谁的）。"""
        resp = await client.post(
            "/api/auth/change-password",
            json={"old_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        assert resp.status_code == 401

    async def test_missing_fields_422(self, client):
        """缺字段 → 422。"""
        data = await _register(client, "cp_missing")
        resp = await client.post(
            "/api/auth/change-password",
            json={"new_password": NEW_PASSWORD},
            headers=_headers(data["access_token"]),
        )
        assert resp.status_code == 422

    async def test_short_new_password_422(self, client):
        """★ 新密码太短 → **422**（不是 400）。

        校验写在 pydantic 的 Field 上，而不是只在服务层 ——
        这样错误体里会带字段定位，前端能把提示精确显示在「新密码」输入框旁边。
        """
        data = await _register(client, "cp_short")
        resp = await _change(client, data["access_token"], PASSWORD, "123")
        assert resp.status_code == 422

    async def test_new_password_byte_limit_422(self, client):
        """★★ 超长**中文**新密码 → 422（按 UTF-8 字节判定，不是字符数）。

        bcrypt 只处理明文前 72 字节。若不按字节校验，
        24 个中文字符（72 字节）以内没问题，但 30 个中文字符（90 字节）
        会因为 max_length=64（字符）而通过，然后在 hash_password 里
        被静默截断 —— 「两次输入后段不同的密码都能登录」。
        """
        data = await _register(client, "cp_bytes")
        # 30 个中文字符 = 90 字节 > 72
        resp = await _change(client, data["access_token"], PASSWORD, "密" * 30)
        assert resp.status_code == 422

    async def test_missing_old_password_422(self, client):
        """旧密码为空 → 422（min_length=1）。"""
        data = await _register(client, "cp_empty_old")
        resp = await _change(client, data["access_token"], "", NEW_PASSWORD)
        assert resp.status_code == 422


# ===========================================================================
# 组 2：旧密码校验
# ===========================================================================
class TestOldPassword:
    """验证目标：旧密码错误 → 403 INVALID_PASSWORD，且**什么都没变**。"""

    async def test_wrong_old_password_403(self, client):
        """★★ 旧密码错误 → 403，错误码是 INVALID_PASSWORD。

        为什么不是 401：调用方是**已登录**状态（令牌有效），
        这次失败的只是「二次确认」。用 401 会让前端误以为令牌过期，
        触发刷新流程甚至把人踢到登录页 —— 而他只是打错了一个字符。
        """
        data = await _register(client, "cp_wrong_old")
        resp = await _change(client, data["access_token"], "definitely-wrong", NEW_PASSWORD)

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "INVALID_PASSWORD"

    async def test_wrong_old_password_changes_nothing(self, client):
        """★★ 旧密码错了 → 密码**完全没变**（旧密码仍能登录，新密码不能）。

        只断言 403 是不够的：万一实现是「先写新哈希再校验旧密码」呢？
        那种实现下用户会被锁在账号外面（新密码生效但他不知道）。
        """
        data = await _register(client, "cp_unchanged")

        await _change(client, data["access_token"], "definitely-wrong", NEW_PASSWORD)

        # 旧密码仍可登录
        old_login = await client.post(
            "/api/auth/login", json={"username": "cp_unchanged", "password": PASSWORD}
        )
        assert old_login.status_code == 200, "旧密码必须仍然有效"

        # 新密码不能登录
        new_login = await client.post(
            "/api/auth/login", json={"username": "cp_unchanged", "password": NEW_PASSWORD}
        )
        assert new_login.status_code == 401, "失败时新密码不该生效"

    async def test_old_password_is_case_sensitive(self, client):
        """★ 密码大小写敏感（不能因为用户名不区分大小写就顺手把密码也放宽）。"""
        data = await _register(client, "cp_case")
        resp = await _change(client, data["access_token"], PASSWORD.upper(), NEW_PASSWORD)
        assert resp.status_code == 403


# ===========================================================================
# 组 3：新密码规则
# ===========================================================================
class TestNewPasswordRules:
    """验证目标：新密码的边界行为明确。"""

    async def test_same_as_old_400(self, client):
        """★ 新密码与旧密码相同 → 400（VALIDATION_ERROR）。

        这不是「安全策略」而是**防误操作**：
        用户以为自己改了密码（实际输入的是旧密码）时，
        他会以为「已经防住了知道我旧密码的人」—— 而实际上什么都没变。
        """
        data = await _register(client, "cp_same")
        resp = await _change(client, data["access_token"], PASSWORD, PASSWORD)

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "VALIDATION_ERROR"

    async def test_min_length_ok(self, client):
        """★ 恰好 6 位（下限）可以设置。"""
        data = await _register(client, "cp_minlen")
        resp = await _change(client, data["access_token"], PASSWORD, "abc123")
        assert resp.status_code == 200, resp.text

    async def test_chinese_password_ok(self, client):
        """★ 中文新密码可以设置（只要字节数不超限）。"""
        data = await _register(client, "cp_chinese")
        resp = await _change(client, data["access_token"], PASSWORD, "我的新密码123")
        assert resp.status_code == 200, resp.text

        login = await client.post(
            "/api/auth/login", json={"username": "cp_chinese", "password": "我的新密码123"}
        )
        assert login.status_code == 200


# ===========================================================================
# 组 4：改密成功后的令牌行为（本项目最要紧的一组）
# ===========================================================================
class TestTokenBehavior:
    """验证目标：其它设备失效、当前设备不掉线。"""

    async def test_returns_new_tokens(self, client):
        """★★ 返回**新的令牌对**（否则当前设备下一个请求就 401）。

        这条是「用户会不会以为改密码把账号弄坏了」的关键。
        """
        data = await _register(client, "cp_newtokens")
        resp = await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert body["access_token"] and body["refresh_token"]
        assert body["access_token"] != data["access_token"], "必须换发新令牌"
        assert body["token_type"] == "bearer"
        assert isinstance(body["expires_in"], int)
        assert body["revoked_others"] is True

    async def test_new_token_works(self, client):
        """★★ 拿返回的新令牌可以继续正常请求（用户无感）。"""
        data = await _register(client, "cp_newtoken_use")
        body = (
            await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        ).json()

        resp = await client.get("/api/auth/me", headers=_headers(body["access_token"]))
        assert resp.status_code == 200, resp.text
        assert resp.json()["username"] == "cp_newtoken_use"

    async def test_old_access_token_rejected(self, client):
        """★★ 旧 access token 立即失效（这是改密码的核心价值）。

        access token 有效期是 **7 天** —— 不做失效处理的话，
        「我改密码了」对一台已经被登录的机器毫无作用。

        ★ 这里用「1 小时前登录」的会话来模拟真实场景（见 _register_earlier 说明）。
        """
        data = await _register_earlier(client, "cp_oldaccess", seconds_ago=3600)
        await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        resp = await client.get("/api/auth/me", headers=_headers(data["access_token"]))
        assert resp.status_code == 401, "旧 access token 必须失效"

    async def test_old_refresh_token_rejected(self, client):
        """★★ 旧 refresh token 也必须失效。

        ★ 这是最容易漏的一条：只失效 access 是**不够的**。
          攻击者（或公用电脑上的下一个人）手里的 refresh token 有效期 30 天，
          他一刷就能拿到一对全新的合法令牌 —— 改密码形同虚设。
          所以 api/auth.py 的 refresh 里也加了同一个检查。
        """
        data = await _register_earlier(client, "cp_oldrefresh", seconds_ago=3600)
        await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        resp = await client.post(
            "/api/auth/refresh", json={"refresh_token": data["refresh_token"]}
        )
        assert resp.status_code == 401, "旧 refresh token 不能刷出新令牌"

    async def test_same_second_token_survives(self, client):
        """★ 记录一个**已知的 1 秒窗口**（诚实的边界说明，不是 bug）。

        ⚠️⚠️ 这条用例**故意留着但不作为断言依据**：
          我第一版写的是「同一秒内签发的令牌必然存活」并断言 200，
          结果它是 **flaky 的** —— 因为「注册」与「改密码」两次请求
          是否落在同一秒取决于机器速度，有时会跨秒。
          一个时间敏感的断言就是在往 CI 里埋一颗雷。

        真实的边界语义已在 TestStalenessBoundary 里用**合成载荷**确定性地钉住了
        （iat == 改密时刻 → 不失效；iat < → 失效），不依赖真实时钟。

        这里的 1 秒窗口由 JWT 的秒级精度决定：
          · 不能改成 `<=`，那会把**刚签发给当前设备**的新令牌也判失效
            （用户改完密码立刻被踢下线）
          · 真实场景下「旧会话的 iat」与「改密时刻」几乎不可能同秒
            （人要手打两次密码）
          彻底消除需要一个「令牌版本号」机制，收益不匹配，已记入 docs/08。
        """
        data = await _register(client, "cp_samesec")
        resp = await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        assert resp.status_code == 200
        # 只断言「改密码本身成功」，不断言旧令牌是否存活（那是时间敏感的）

    async def test_new_refresh_token_works(self, client):
        """★ 新 refresh token 可以正常刷新（当前设备不受影响）。"""
        data = await _register(client, "cp_newrefresh")
        body = (
            await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        ).json()

        resp = await client.post(
            "/api/auth/refresh", json={"refresh_token": body["refresh_token"]}
        )
        assert resp.status_code == 200, resp.text

    async def test_marker_written_to_redis(self, client, fake_redis):
        """★★ 确实写了「改密码时刻」的标记（而不是只换发令牌）。

        若只换发令牌、没写标记，旧令牌**不会**失效 ——
        也就是说前面几条用例会红。这条用例单独把机制钉住，
        让「忘了写标记」这种改动立刻被发现。
        """
        data = await _register(client, "cp_marker")
        me = (await client.get("/api/auth/me", headers=_headers(data["access_token"]))).json()

        assert await fake_redis.get(password_changed_key(me["id"])) is None

        await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        raw = await fake_redis.get(password_changed_key(me["id"]))
        assert raw is not None, "必须写入改密码标记"

        # TTL 应当接近「最长令牌寿命」（refresh 30 天）
        ttl = await fake_redis.ttl(password_changed_key(me["id"]))
        assert ttl > 0, "标记必须有 TTL（否则 Redis 里会堆永不过期的键）"
        assert ttl >= 7 * 24 * 3600, f"TTL 至少覆盖 access 令牌寿命，实际 {ttl}"

    async def test_two_users_independent(self, client):
        """★★ 改 A 的密码不影响 B 的令牌。

        若标记键写错（比如漏了 user_id、用同一个键），
        改密码会把**所有人**踢下线 —— 线上表现为「一个人改密码，全班掉线」。
        """
        alice = await _register_earlier(client, "cp_alice", seconds_ago=3600)
        bob = await _register_earlier(client, "cp_bob", seconds_ago=3600)

        await _change(client, alice["access_token"], PASSWORD, NEW_PASSWORD)

        # Alice 的旧令牌失效
        alice_me = await client.get("/api/auth/me", headers=_headers(alice["access_token"]))
        assert alice_me.status_code == 401

        # Bob 完全不受影响
        resp = await client.get("/api/auth/me", headers=_headers(bob["access_token"]))
        assert resp.status_code == 200, "B 的令牌不该受影响"
        assert resp.json()["username"] == "cp_bob"


# ===========================================================================
# 组 5：登录行为随之改变
# ===========================================================================
class TestLoginAfterChange:
    """验证目标：新密码能登录、旧密码不能。"""

    async def test_new_password_logs_in(self, client):
        """★ 新密码可以登录。"""
        data = await _register(client, "cp_login_new")
        await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        resp = await client.post(
            "/api/auth/login", json={"username": "cp_login_new", "password": NEW_PASSWORD}
        )
        assert resp.status_code == 200, resp.text

    async def test_old_password_rejected(self, client):
        """★ 旧密码不能再登录。"""
        data = await _register(client, "cp_login_old")
        await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        resp = await client.post(
            "/api/auth/login", json={"username": "cp_login_old", "password": PASSWORD}
        )
        assert resp.status_code == 401

    async def test_change_twice(self, client):
        """★ 连续改两次：第二次必须用**新**密码作为旧密码。"""
        data = await _register(client, "cp_twice")

        first = await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        assert first.status_code == 200

        token = first.json()["access_token"]

        # 用最初的旧密码 → 失败
        bad = await _change(client, token, PASSWORD, "thirdpass111")
        assert bad.status_code == 403

        # 用第一次改后的密码 → 成功
        good = await _change(client, token, NEW_PASSWORD, "thirdpass111")
        assert good.status_code == 200


# ===========================================================================
# 组 6：安全与降级
# ===========================================================================
class TestStalenessBoundary:
    """验证目标：**失效判定的边界语义**（用合成载荷，不依赖真实时钟）。

    ★★ 为什么不走 HTTP 而直接调函数：
      判定依赖「令牌 iat」与「改密时刻」的先后关系，两者都是秒级时间戳。
      走真实接口就意味着用真实时钟 —— 而一个时间敏感的断言必然是 flaky 的
      （机器快一点就跨秒，CI 上时红时绿）。
      直接构造载荷则可以**确定性地**把边界两侧各摆一个样本。
    """

    async def test_strict_less_than(self, fake_redis):
        """★★ 边界：iat **严格小于**改密时刻 → 失效；等于或大于 → 有效。

        「等于不失效」是故意的：改密成功后会给**当前设备**签发新令牌，
        它与改密时刻极可能在同一秒 —— 若用 `<=`，用户刚改完密码就被踢下线。
        """
        await fake_redis.set(password_changed_key(42), "1000")

        # 早一秒 → 失效
        assert await is_token_before_password_change(fake_redis, {"sub": "42", "iat": 999}) is True
        # 同一秒 → **不失效**（保证新令牌存活）
        assert (
            await is_token_before_password_change(fake_redis, {"sub": "42", "iat": 1000}) is False
        )
        # 晚一秒 → 不失效（新设备的新令牌）
        assert (
            await is_token_before_password_change(fake_redis, {"sub": "42", "iat": 1001}) is False
        )

    async def test_only_target_user(self, fake_redis):
        """★★ 标记是**按用户**的：别人的标记不影响我的令牌。"""
        await fake_redis.set(password_changed_key(42), "1000")

        # 用户 43 没有标记 → 不失效（哪怕 iat 很旧）
        assert (
            await is_token_before_password_change(fake_redis, {"sub": "43", "iat": 1}) is False
        ), "不能把别人的改密算到我头上（否则一人改密全班掉线）"

    async def test_no_marker_means_valid(self, fake_redis):
        """从未改过密码 → 任何令牌都有効。"""
        assert (
            await is_token_before_password_change(fake_redis, {"sub": "42", "iat": 1}) is False
        )

    async def test_redis_down_fails_open(self):
        """★ Redis 不可用 → **放行**。

        与 is_token_revoked 保持同一取舍（见 services/auth.py 文件头）：
        不能因为缓存故障把全部已登录用户踢下线。
        """
        assert await is_token_before_password_change(None, {"sub": "42", "iat": 1}) is False

    async def test_missing_iat_fails_open(self, fake_redis):
        """★ 令牌里没有 iat → 放行（不误杀）。

        若改成「没有 iat 就失效」，那么任何人发一个格式稍异的令牌
        就能把全部用户踢下线（拒绝服务）—— 代价远大于
        「可能漏掉一个拿不到 iat 的旧令牌」。
        """
        await fake_redis.set(password_changed_key(42), "1000")
        assert await is_token_before_password_change(fake_redis, {"sub": "42"}) is False

    async def test_corrupt_marker_fails_open(self, fake_redis):
        """★ 标记值被写坏（不是数字）→ 放行，而不是把所有令牌杀掉。"""
        await fake_redis.set(password_changed_key(42), "not-a-number")
        assert await is_token_before_password_change(fake_redis, {"sub": "42", "iat": 1}) is False


class TestSecurity:
    """验证目标：不泄露哈希；Redis 不可用时诚实降级。"""

    async def test_no_password_hash_in_response(self, client):
        """★★ 响应里绝不出现 password_hash。

        （/auth/me 已有同类用例；这里针对改密码接口再确认一次 ——
          它是一个「刚处理完密码」的接口，最容易顺手把用户对象整个序列化出去。）
        """
        data = await _register(client, "cp_nohash")
        resp = await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)

        text = resp.text
        assert "password_hash" not in text
        assert "$2b$" not in text, "bcrypt 哈希前缀不能出现"

    async def test_redis_unavailable_is_honest(self, client, monkeypatch):
        """★★ Redis 不可用 → 改密码**仍然成功**，但如实告知 revoked_others=false。

        为什么不直接失败：用户的目的是「改掉密码」，那件事已经做成了
        （users 表的哈希已经变了）。缺的只是一个增强的失效。
        因此正确做法是：**让它成功，但别撒谎** ——
        前端据此提示「其它设备的登录状态可能仍然有效」。

        ⚠️ 这条用例同时钉住「不能因为 Redis 挂了就拒绝改密码」：
           校园场景里 Redis 抖动是常事，那时用户最需要的就是改密码。
        """
        data = await _register(client, "cp_noredis")

        # 让「写标记」失败：把 key 函数指向一个会抛异常的假 redis 不现实，
        # 改为直接 monkeypatch mark_password_changed 返回 False
        # （模拟 Redis 不可用这一分支的行为，而不是模拟 redis 对象本身）。
        import app.api.auth as auth_api

        async def _fail(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            return False

        monkeypatch.setattr(auth_api, "mark_password_changed", _fail)

        resp = await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["revoked_others"] is False
        assert "可能仍然有效" in body["message"], "必须如实告知，不能笼统说已安全登出"

        # 密码本身确实改了
        login = await client.post(
            "/api/auth/login", json={"username": "cp_noredis", "password": NEW_PASSWORD}
        )
        assert login.status_code == 200

    async def test_me_still_complete_after_change(self, client):
        """★ 改密码后 /auth/me 仍返回完整资料（拿**新**令牌请求）。

        确认改密码没有副作用到用户对象的其它字段
        （例如不小心把 password_hash 的赋值写成了整个 user 对象替换）。
        """
        data = await _register(client, "cp_me")
        body = (
            await _change(client, data["access_token"], PASSWORD, NEW_PASSWORD)
        ).json()

        me = await client.get("/api/auth/me", headers=_headers(body["access_token"]))
        assert me.status_code == 200, me.text

        profile = me.json()
        assert profile["username"] == "cp_me"
        assert profile["role"] == "player"
        assert profile["balance"] == 100000
        assert "password_hash" not in profile

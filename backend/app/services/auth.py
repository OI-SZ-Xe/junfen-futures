# 文件路径: backend/app/services/auth.py
# 用途: 认证服务 —— 注册、登录（含失败锁定）、令牌黑名单（登出失效）。
#
# 设计说明（设计文档 11.1 登录注册 / 文字版 6.4）
# ------------------------------------------------------------------
# 【为什么登录失败锁定放在服务层而不是路由层】
#   锁定需要读写 Redis（跨请求状态），且登录有三个入口（普通登录、导演登录、
#   未来可能的匿名恢复），逻辑必须只有一份，否则某个入口漏加锁定 = 形同虚设。
#
# 【锁定规则】（设计文档原文：登录失败五次锁定十五分钟）
#   连续失败 5 次 → 锁定 900 秒；登录成功即清零计数。
#   计数与锁都以**用户名**为键（不是 IP）：校园场景共用出口 IP，
#   按 IP 锁定会误伤整间教室；按用户名锁定才是设计文档的原意。
#
# 【令牌黑名单（登出）】
#   JWT 是无状态的，签发后无法撤回。为了支持「登出后令牌立即失效」，
#   把该令牌的 jti 写入 Redis 黑名单，TTL 设为令牌剩余有效期 ——
#   TTL 到期后 Redis 自动清理，不会无限增长。
#
#   ⚠️ 已确认的取舍：Redis 不可用时**放行**（fail-open）。
#      理由：行情系统的主流程不该因为缓存故障而拒绝所有已登录用户；
#      代价是 Redis 挂掉的窗口期内，已登出的令牌可能又能用。
#      若你认为「宁可全站不可用也不能放行」，把 _is_token_revoked 的
#      except 分支改成 raise 即可。

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AuthenticationError,
    RateLimitedError,
    UsernameAlreadyExistsError,
)
from app.core.security import (
    create_token_pair,
    get_token_subject,
    hash_password,
    needs_rehash,
    verify_password,
)
from app.models.base import UserRole
from app.models.user import User
from app.services.position import now_utc

logger = logging.getLogger(__name__)

__all__ = [
    "LOGIN_MAX_FAILURES",
    "LOGIN_LOCK_SECONDS",
    "TokenPairData",
    "normalize_username",
    "get_user_by_username",
    "register_user",
    "authenticate_user",
    "issue_tokens",
    "revoke_token",
    "is_token_revoked",
    "token_subject_id",
    "failure_key",
    "lock_key",
    "revoked_key",
]

# ===========================================================================
# 规则常量
# ===========================================================================
# 连续登录失败次数上限（设计文档：登录失败五次锁定十五分钟）
LOGIN_MAX_FAILURES: int = 5
# 锁定时长（秒）
LOGIN_LOCK_SECONDS: int = 900


# ===========================================================================
# Redis 键
# ===========================================================================
def failure_key(username: str) -> str:
    """登录失败计数键。"""
    return f"jf:auth:fail:{username.lower()}"


def lock_key(username: str) -> str:
    """登录锁定标记键。"""
    return f"jf:auth:lock:{username.lower()}"


def revoked_key(jti: str) -> str:
    """已失效令牌（黑名单）键。"""
    return f"jf:auth:revoked:{jti}"


# ===========================================================================
# 工具
# ===========================================================================
def normalize_username(username: str) -> str:
    """用户名规范化：去首尾空格。大小写**保留**（用户名大小写不敏感登录见下）。"""
    return (username or "").strip()


async def get_user_by_username(session: AsyncSession, username: str) -> Optional[User]:
    """按用户名查用户。

    大小写不敏感：用 SQL 的 lower() 比较。这样「小明」与「小明 」不会变成两个账号，
    也让玩家不必记住注册时的大小写。匿名玩家 username 为 NULL，不会被查到。
    """
    clean = normalize_username(username)
    if not clean:
        return None
    stmt = select(User).where(User.username.is_not(None)).where(
        # func.lower 在 PostgreSQL 与 SQLite 上都可用
        func.lower(User.username) == clean.lower()
    )
    return (await session.execute(stmt)).scalars().first()


async def _count_failure(redis: Optional[Redis], username: str) -> int:
    """记一次失败并返回当前失败次数（Redis 不可用时返回 0，即不计数）。"""
    if redis is None:
        return 0
    try:
        key = failure_key(username)
        count = await redis.incr(key)
        # 计数窗口与锁定时长一致：15 分钟内累计 5 次即锁定
        await redis.expire(key, LOGIN_LOCK_SECONDS)
        return int(count)
    except Exception as exc:  # noqa: BLE001 - 计数失败不应阻断登录流程
        logger.warning("记录登录失败次数失败（忽略）: %s", exc)
        return 0


async def _clear_failures(redis: Optional[Redis], username: str) -> None:
    """登录成功后清空失败计数与锁定标记。"""
    if redis is None:
        return
    try:
        await redis.delete(failure_key(username), lock_key(username))
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理登录失败计数失败（忽略）: %s", exc)


async def _is_locked(redis: Optional[Redis], username: str) -> bool:
    """该用户名当前是否被锁定。"""
    if redis is None:
        return False
    try:
        return bool(await redis.exists(lock_key(username)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询登录锁定状态失败（按未锁定处理）: %s", exc)
        return False


async def _lock(redis: Optional[Redis], username: str) -> None:
    """锁定该用户名 LOGIN_LOCK_SECONDS 秒。"""
    if redis is None:
        return
    try:
        await redis.set(lock_key(username), "1", ex=LOGIN_LOCK_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("设置登录锁定失败（忽略）: %s", exc)


# ===========================================================================
# 注册
# ===========================================================================
async def register_user(
    session: AsyncSession,
    username: str,
    password: str,
    email: Optional[str] = None,
) -> User:
    """注册新用户（设计文档 11.1）。

    :param session: 异步会话；只 flush，不 commit（事务由 API 层掌控）
    :param username: 登录名
    :param password: 明文密码（本函数负责哈希，调用方不要预先哈希）
    :param email: 可选邮箱
    :return: 新建的 User（已 flush，可拿到 id）
    :raises UsernameAlreadyExistsError: 用户名已被占用

    角色固定为 player：导演由超级导演在控制台指派，注册接口不能自封导演，
    否则任何玩家都能注册成 director 直接控制行情。
    """
    clean = normalize_username(username)

    # 先查重，给出明确的 409 而不是等数据库唯一约束报错（后者错误信息不友好）
    existing = await get_user_by_username(session, clean)
    if existing is not None:
        raise UsernameAlreadyExistsError(f"用户名 {clean!r} 已被占用")

    user = User(
        username=clean,
        password_hash=hash_password(password),
        role=UserRole.PLAYER,
        email=email,
        # 余额用模型默认值（INITIAL_BALANCE = 100000）
    )
    session.add(user)
    # flush 而非 commit：让 user.id 立即可用，事务提交交给调用方
    await session.flush()
    logger.info("新用户注册成功: id=%s username=%s", user.id, clean)
    return user


# ===========================================================================
# 登录
# ===========================================================================
async def authenticate_user(
    session: AsyncSession,
    username: str,
    password: str,
    redis: Optional[Redis] = None,
    ip: Optional[str] = None,
) -> User:
    """校验用户名密码并返回用户（设计文档 11.1 + 失败锁定）。

    :param session: 异步会话；只 flush，不 commit
    :param username: 登录名
    :param password: 明文密码
    :param redis:   Redis 客户端；None 表示不做锁定与计数（降级模式）
    :param ip:      来源 IP，登录成功后写入 last_ip
    :return: 校验通过的用户
    :raises RateLimitedError:  该用户名已被锁定
    :raises AuthenticationError: 用户名或密码错误

    ⚠️ 安全细节：用户名不存在与密码错误**返回同一个异常**（AuthenticationError），
       错误响应里也不区分二者，避免被用来枚举有效用户名。
    """
    clean = normalize_username(username)

    # ---- 1. 锁定检查（在任何密码计算之前，避免被用来做 CPU 消耗攻击）----
    if await _is_locked(redis, clean):
        raise RateLimitedError(f"登录失败次数过多，账号已锁定 {LOGIN_LOCK_SECONDS // 60} 分钟")

    user = await get_user_by_username(session, clean)

    # ---- 2. 校验密码 ----
    # user 为 None 时也要走一次哈希校验吗？不必：本次不做时序攻击防护的过度设计，
    # 但**日志与响应**必须完全一致，避免泄露用户名是否存在。
    verified = False
    if user is not None and user.password_hash:
        verified = verify_password(password, user.password_hash)

    if not verified or user is None:
        failures = await _count_failure(redis, clean)
        if failures >= LOGIN_MAX_FAILURES:
            await _lock(redis, clean)
            logger.warning("用户 %s 连续登录失败 %d 次，已锁定", clean, failures)
            raise RateLimitedError(
                f"登录失败次数过多，账号已锁定 {LOGIN_LOCK_SECONDS // 60} 分钟"
            )
        raise AuthenticationError(f"用户名或密码错误（还可尝试 {max(LOGIN_MAX_FAILURES - failures, 0)} 次）")

    # ---- 3. 登录成功：清计数、升级哈希成本、更新登录痕迹 ----
    await _clear_failures(redis, clean)

    # bcrypt 成本因子静默升级：旧哈希成本低于当前配置时重算一次
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        logger.info("用户 %s 的密码哈希成本因子已升级", clean)

    user.last_login = now_utc()
    if ip:
        user.last_ip = ip
    await session.flush()

    logger.info("用户登录成功: id=%s username=%s ip=%s", user.id, clean, ip)
    return user


# ===========================================================================
# 令牌
# ===========================================================================
class TokenPairData(Dict[str, Any]):
    """（已弃用）令牌对结果占位。

    issue_tokens() 现在直接返回 dict，不需要额外类型；
    保留本类仅为兼容可能的旧引用，新代码请直接用 dict 或 schemas.auth.TokenPair。
    """


def issue_tokens(user: User) -> Dict[str, Any]:
    """为该用户签发 access + refresh（设计文档 11.1）。

    载荷里带 role 与 username，好处是前端能直接从令牌解析角色决定菜单，
    不必额外请求 /me；坏处是角色变更后旧令牌里仍是旧角色 ——
    因此**权限判定永远以后端数据库为准**（见 api/deps.get_current_user），
    令牌里的 role 仅供前端展示。
    """
    extra = {"role": user.role.value if isinstance(user.role, UserRole) else str(user.role)}
    if user.username:
        extra["username"] = user.username
    return create_token_pair(user.id, extra)


# ===========================================================================
# 令牌黑名单（登出）
# ===========================================================================
async def revoke_token(redis: Optional[Redis], payload: Dict[str, Any]) -> bool:
    """把令牌加入黑名单（登出）。

    :param payload: 已解码的 JWT 载荷（需要 jti 与 exp）
    :return: 是否成功写入黑名单（Redis 不可用返回 False）

    TTL 取令牌剩余有效期：令牌本身过期后黑名单项就没有意义了，
    让它自动过期，避免 Redis 里堆满永不过期的键。
    """
    if redis is None:
        return False

    jti = payload.get("jti")
    if not jti:
        # 没有 jti 的老令牌无法精确吊销，只能靠过期时间自然失效
        logger.warning("令牌缺少 jti，无法加入黑名单")
        return False

    exp = int(payload.get("exp", 0))
    # 用带时区的 UTC 时间戳比较（exp 是 epoch 秒，与本地时区无关）
    remaining = exp - int(datetime.now(tz=timezone.utc).timestamp())
    if remaining <= 0:
        # 已过期的令牌无需黑名单
        return True

    try:
        await redis.set(revoked_key(str(jti)), "1", ex=remaining)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入令牌黑名单失败（登出可能不生效）: %s", exc)
        return False


async def is_token_revoked(redis: Optional[Redis], payload: Dict[str, Any]) -> bool:
    """该令牌是否已在黑名单中。

    Redis 不可用时返回 False（放行，见文件头说明的取舍）。
    """
    if redis is None:
        return False
    jti = payload.get("jti")
    if not jti:
        return False
    try:
        return bool(await redis.exists(revoked_key(str(jti))))
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询令牌黑名单失败（按未吊销处理）: %s", exc)
        return False


def token_subject_id(payload: Dict[str, Any]) -> int:
    """从载荷里取用户 ID（sub 是字符串，这里转回 int）。

    :raises ValueError: sub 不是合法整数
    """
    subject = get_token_subject(payload)
    try:
        return int(subject)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"令牌 sub 不是合法的用户 ID: {subject!r}") from exc

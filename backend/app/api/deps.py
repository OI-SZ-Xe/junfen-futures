# 文件路径: backend/app/api/deps.py
# 用途: FastAPI 依赖注入 —— 数据库会话、Redis、当前用户、角色校验。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么 get_db 不重新实现】
#   core/database.py 里的 get_session() 已经满足全部要求：
#   请求级会话、异常时 rollback、结束时 close、**不隐式 commit**（与决策 T5 一致：
#   服务层只 flush，事务由调用方掌控）。这里直接别名复用，
#   避免两处各写一份 session 生命周期管理 —— 那种重复最容易出「一处改了另一处没改」
#   的隐蔽 bug（例如一边 commit 一边不 commit）。
#
# 【权限校验为什么读数据库而不是信令牌里的 role】
#   签发令牌时会把 role 写进载荷（前端据此显示菜单）。但导演被降级、
#   或用户被冻结时，旧令牌里的 role 仍然是旧的。因此**所有权限判定都从数据库读**，
#   令牌里的 role 只用于前端展示。这样「撤销权限」能立即生效，无需等令牌过期。
#
# 【令牌类型校验】
#   必须校验 type == "access"：refresh token 有效期 30 天且权限等同，
#   若不校验类型，攻击者可以拿 refresh token 直接访问业务接口，
#   等于把 7 天的凭证有效期悄悄延长到 30 天。

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Optional

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

# 复用已有的会话工厂（会话生命周期只写一份，见下方 get_db 的说明）
from app.core.database import get_session
from app.core.db_guard import db_available_now
from app.core.exceptions import (
    DatabaseUnavailableError,
    InvalidTokenError,
    PermissionDeniedError,
    UserNotFoundError,
)
from app.core.redis import get_redis
from app.core.security import verify_access_token
from app.models.base import UserRole
from app.models.user import User
from app.services.auth import (
    is_token_before_password_change,
    is_token_revoked,
    token_subject_id,
)

__all__ = [
    "get_db",
    "get_redis_dep",
    "bearer_scheme",
    "get_client_ip",
    "get_current_user",
    "get_current_user_optional",
    "require_director",
    "require_super_director",
    "DbSession",
    "RedisDep",
    "CurrentUser",
    "OptionalUser",
    "DirectorUser",
    "SuperDirectorUser",
    "ClientIp",
]

# ===========================================================================
# 基础依赖
# ===========================================================================
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """请求级数据库会话依赖（含**快速失败**）。

    ★ 为什么不能直接用 core.database.get_session：
      DB 不可达时，建立连接要等 ~2s（已加 connect timeout；未加时是 21s），
      而每个请求都要新建会话 —— 于是每个 API 请求都会挂 2s 再报 500，
      并发下很快耗尽 worker 与连接池，把小故障放大成站点不可用。
      （真实复现：/api/leaderboard/balance 返回 500 + TimeoutError。）
      因此这里在入口先看熔断状态：已熔断 → **零开销**直接 503。

    会话生命周期仍复用 core/database.get_session（只写一份，避免两处 config 不一致）。
    这里用 async for 委托：外层生成器被关闭时，内层会在 finally 里 close 会话，
    而 SQLAlchemy 的 close() 会隐式回滚未提交事务，不会泄连。
    """
    if not db_available_now():
        raise DatabaseUnavailableError(
            "数据库当前不可用（已熔断），该请求无法处理，请稍后重试",
            detail={"retry_after_s": 30},
        )

    async for session in get_session():
        yield session


# Redis：等价于 core.redis.get_redis（共享进程级连接池，请求内不关闭）
get_redis_dep = get_redis

# HTTP Bearer：auto_error=False 让我们自己决定「没带令牌」时的错误码与文案，
# 否则 FastAPI 会直接返回一个不符合本项目错误体格式的 403。
bearer_scheme = HTTPBearer(
    auto_error=False,
    description="在请求头携带 Authorization: Bearer <access_token>",
)


def get_client_ip(request: Request) -> Optional[str]:
    """取客户端真实 IP（供登录审计与 last_ip 使用）。

    部署在 Vercel / Railway / Nginx 后面时，request.client.host 拿到的是反代地址，
    真实 IP 在 X-Forwarded-For 里（形如 "客户端IP, 代理1, 代理2"），取第一段。
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client is not None else None


# ===========================================================================
# 当前用户
# ===========================================================================
async def _load_user_from_token(
    session: AsyncSession,
    redis: Optional[Redis],
    token: str,
) -> User:
    """令牌 → 用户对象（get_current_user 与 optional 版本共用）。

    :raises InvalidTokenError:    令牌缺失 / 非法 / 类型不对 / 已登出
    :raises UserNotFoundError:    令牌有效但用户已不存在
    """
    # 校验签名、有效期、必需声明，并确认是 access 类型（见文件头说明 2）
    payload = verify_access_token(token)

    # 黑名单检查：登出后的令牌立即失效（Redis 不可用时放行，见 services/auth 说明）
    if await is_token_revoked(redis, payload):
        raise InvalidTokenError("登录凭证已失效，请重新登录")

    # 改密码之后的旧令牌立即失效（按用户的失效标记，见 services/auth 的长说明）：
    # 逐令牌黑名单治不了这个场景 —— 改密时只拿着一个 jti，
    # 另外几台设备的令牌 jti **根本不知道**，必须按用户比对签发时间。
    if await is_token_before_password_change(redis, payload):
        raise InvalidTokenError("密码已修改，请重新登录")

    try:
        user_id = token_subject_id(payload)
    except ValueError as exc:
        raise InvalidTokenError(str(exc)) from exc

    user = await session.get(User, user_id)
    if user is None:
        # 令牌里的用户已不存在（账号被删）→ 要求重新登录
        raise UserNotFoundError("账号不存在或已被删除")

    return user


async def get_current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
) -> User:
    """解析当前登录用户（认证依赖，所有需要登录的接口都用它）。

    :raises InvalidTokenError: 未提供令牌或令牌无效
    """
    if credentials is None or not credentials.credentials:
        raise InvalidTokenError("未提供登录凭证，请先登录")

    return await _load_user_from_token(session, redis, credentials.credentials)


async def get_current_user_optional(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis_dep)],
) -> Optional[User]:
    """解析当前用户，但**未登录时返回 None 而不是报错**。

    用于「登录可选」的接口，例如排行榜（未登录也能看，登录了额外标注自己的名次）。
    """
    if credentials is None or not credentials.credentials:
        return None
    try:
        return await _load_user_from_token(session, redis, credentials.credentials)
    except (InvalidTokenError, UserNotFoundError):
        # 令牌无效也不报错：排行榜这类公开接口不应因为过期令牌而整体失败，
        # 前端刷新令牌后重新请求即可
        return None


# ===========================================================================
# 角色校验
# ===========================================================================
async def require_director(
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    """要求当前用户是导演或超级导演。

    :raises PermissionDeniedError: 普通玩家访问导演接口
    """
    if user.role not in (UserRole.DIRECTOR, UserRole.SUPER_DIRECTOR):
        raise PermissionDeniedError("该操作需要导演权限")
    return user


async def require_super_director(
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    """要求当前用户是超级导演（全系统唯一）。

    :raises PermissionDeniedError: 非超级导演
    """
    if user.role != UserRole.SUPER_DIRECTOR:
        raise PermissionDeniedError("该操作需要超级导演权限")
    return user


# ===========================================================================
# 类型别名（让路由签名更短：user: CurrentUser）
# ===========================================================================
DbSession = Annotated[AsyncSession, Depends(get_db)]
RedisDep = Annotated[Redis, Depends(get_redis_dep)]
CurrentUser = Annotated[User, Depends(get_current_user)]
OptionalUser = Annotated[Optional[User], Depends(get_current_user_optional)]
DirectorUser = Annotated[User, Depends(require_director)]
SuperDirectorUser = Annotated[User, Depends(require_super_director)]
ClientIp = Annotated[Optional[str], Depends(get_client_ip)]

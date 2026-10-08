# 文件路径: backend/app/api/auth.py
# 用途: 认证相关路由 —— 注册、登录、刷新令牌、登出、当前用户信息。
#
# 设计说明
# ------------------------------------------------------------------
# 【注册也直接发令牌】
#   文字版 11.1：注册玩家需要用户名和密码。注册后，系统发一个访问令牌和一个刷新令牌。
#   因此注册接口与登录接口返回同一个结构（LoginResponse：令牌对 + 用户信息），
#   前端注册成功后可直接进入游戏，不必再跳登录页多走一次请求。
#
# 【事务边界（决策 T5）】
#   服务层只 flush，因此**写操作的路由必须显式 await session.commit()**。
#   读接口无需 commit（会话关闭时自然回滚，无副作用）。
#
# 【刷新令牌的轮换策略】
#   校验 refresh token 后签发**全新的令牌对**（而不是复用旧的 refresh）。
#   同时把旧的 refresh token 加入黑名单，做到「一个 refresh 只能用一次」，
#   降低刷新令牌被窃取后的可用窗口。

from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, status
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import ClientIp, CurrentUser, DbSession, RedisDep, bearer_scheme
from app.core.exceptions import InvalidTokenError, UserNotFoundError
from app.core.security import verify_access_token, verify_refresh_token
from app.schemas.auth import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenPair,
)
from app.schemas.common import MessageResponse
from app.schemas.user import UserProfile
from app.services.auth import (
    authenticate_user,
    change_password,
    is_token_before_password_change,
    is_token_revoked,
    issue_tokens,
    mark_password_changed,
    register_user,
    revoke_token,
    token_subject_id,
)
from app.models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["认证"])


# ===========================================================================
# 注册
# ===========================================================================
@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    summary="注册新账号",
    description="创建注册玩家账号，成功即发放 access + refresh 令牌（初始资金 100000）。",
)
async def register(
    payload: RegisterRequest,
    session: DbSession,
    redis: RedisDep,
) -> LoginResponse:
    """注册并直接登录。

    注册的用户角色固定为 player：导演由超级导演指派，不允许自助注册，
    否则任何人都能开户当导演直接操控行情。
    """
    # 服务层负责查重 + 哈希密码 + 建用户（只 flush）
    user = await register_user(session, payload.username, payload.password, payload.email)

    tokens = issue_tokens(user)
    # 写操作：显式提交（决策 T5）
    await session.commit()

    return LoginResponse(**tokens, user=UserProfile.from_user(user))


# ===========================================================================
# 登录
# ===========================================================================
@router.post(
    "/login",
    response_model=LoginResponse,
    summary="登录",
    description="用户名 + 密码登录，返回 access + refresh 令牌。连续失败 5 次锁定 15 分钟。",
)
async def login(
    payload: LoginRequest,
    session: DbSession,
    redis: RedisDep,
    ip: ClientIp,
) -> LoginResponse:
    """登录。

    - 用户名大小写不敏感
    - 连续失败 5 次锁定 15 分钟（计数存 Redis，按用户名粒度）
    - 登录成功会更新 last_login / last_ip，并顺带升级过期的哈希成本因子
    """
    user = await authenticate_user(
        session,
        payload.username,
        payload.password,
        redis=redis,
        ip=ip,
    )

    tokens = issue_tokens(user)
    # authenticate_user 里更新了 last_login / last_ip，需要提交
    await session.commit()

    return LoginResponse(**tokens, user=UserProfile.from_user(user))


# ===========================================================================
# 刷新令牌
# ===========================================================================
@router.post(
    "/refresh",
    response_model=TokenPair,
    summary="刷新令牌",
    description="用 refresh token 换取新的令牌对；旧 refresh token 立即失效（一次性使用）。",
)
async def refresh(
    payload: RefreshRequest,
    session: DbSession,
    redis: RedisDep,
) -> TokenPair:
    """刷新令牌对（轮换式：旧 refresh 用后即废）。"""
    # 校验签名/有效期，并确认类型是 refresh（verify_refresh_token 内部已判类型）
    claims = verify_refresh_token(payload.refresh_token)

    # 已被登出/已用过的 refresh token 不再接受
    if await is_token_revoked(redis, claims):
        raise InvalidTokenError("刷新令牌已失效，请重新登录")

    # ★ 改密码后，**改密之前签发的 refresh token 也必须失效**
    #   否则会出现一个很实际的漏洞：
    #     「我改密码了，但另一台设备上用旧的 refresh token 一刷，
    #       又拿到一对全新的合法令牌」—— 改密码形同虚设。
    #   而 access token 只有 7 天、refresh 有 30 天，后者才是主要风险。
    if await is_token_before_password_change(redis, claims):
        raise InvalidTokenError("密码已修改，请重新登录")

    try:
        user_id = token_subject_id(claims)
    except ValueError as exc:
        raise InvalidTokenError(str(exc)) from exc

    user = await session.get(User, user_id)
    if user is None:
        raise UserNotFoundError("账号不存在或已被删除")

    tokens = issue_tokens(user)

    # 旧 refresh token 立即作废，防止同一枚刷新令牌被反复使用
    await revoke_token(redis, claims)

    return TokenPair(**tokens)


# ===========================================================================
# 登出
# ===========================================================================
@router.post(
    "/logout",
    response_model=MessageResponse,
    summary="登出",
    description="把当前 access token 加入黑名单；若同时传入 refresh_token 则一并作废。",
)
async def logout(
    payload: LogoutRequest,
    user: CurrentUser,
    redis: RedisDep,
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer_scheme)],
) -> MessageResponse:
    """登出：把当前令牌写入 Redis 黑名单。

    JWT 无状态，签出去就收不回，只有靠黑名单实现「立即失效」。
    黑名单项的 TTL = 令牌剩余有效期，因此不会无限增长。
    """
    revoked_access = False
    if credentials is not None and credentials.credentials:
        # 此时令牌已通过 CurrentUser 的校验，可安全解码取 jti
        claims = verify_access_token(credentials.credentials)
        revoked_access = await revoke_token(redis, claims)

    revoked_refresh = False
    if payload.refresh_token:
        try:
            refresh_claims = verify_refresh_token(payload.refresh_token)
            revoked_refresh = await revoke_token(redis, refresh_claims)
        except Exception:  # noqa: BLE001 - refresh 无效不应导致登出失败
            logger.info("登出时传入的 refresh_token 无效，已忽略")

    if not revoked_access and not revoked_refresh:
        # Redis 不可用：令牌会在自然过期后失效，但要明确告知前端
        logger.warning("登出时未能写入黑名单（Redis 不可用），令牌将自然过期")
        return MessageResponse(code="LOGOUT_PARTIAL", message="已登出，但令牌吊销服务暂不可用")

    return MessageResponse(code="OK", message="已登出")


# ===========================================================================
# 当前用户
# ===========================================================================
@router.get(
    "/me",
    response_model=UserProfile,
    summary="获取当前用户信息",
    description="返回登录用户的完整信息（不包含密码哈希）。",
)
async def me(user: CurrentUser) -> UserProfile:
    """当前登录用户信息。"""
    return UserProfile.from_user(user)


# ===========================================================================
# 修改密码
# ===========================================================================
@router.post(
    "/change-password",
    response_model=ChangePasswordResponse,
    summary="修改密码",
    description=(
        "校验旧密码后设置新密码（设计文档未明确要求，但注册/登录/登出都有，"
        "没有改密码则意味着「设错了就永久错了」）。\n\n"
        "**成功后**：\n"
        "· 其它设备的登录状态立即失效（按签发时间判定，不再依赖逐个 jti 拉黑）\n"
        "· 本设备无感换用新令牌对（不会把人踢下线）\n\n"
        "旧密码错误返回 **403 INVALID_PASSWORD**（不是 401）—— 调用方是已登录状态，"
        "用 401 会让前端误以为令牌过期而触发刷新甚至踢下线。"
    ),
)
async def change_my_password(
    payload: ChangePasswordRequest,
    user: CurrentUser,
    session: DbSession,
    redis: RedisDep,
) -> ChangePasswordResponse:
    """修改当前用户密码。

    :raises InvalidPasswordError: 旧密码不正确（403）
    :raises AppException:        新密码非法（400 VALIDATION_ERROR）

    ★ 事务顺序（每一步都不能颠倒）：
      1) 校验并写入新哈希（服务层，只改内存对象）
      2) **先把旧时间戳写进 Redis**，再签发新令牌
         —— 若颠倒，新令牌的 iat 可能等于改密时刻（同一秒），
            而在严格小于的比较下它是「不小于」所以安全；
            但反过来（先签发、后写标记且标记早于 iat）也没问题。
            真正要避免的是「签发完令牌才写标记、且写标记失败」，
            这会让新令牌也被判为失效 —— 所以先写标记再签发，
            并且标记失败也不阻断（见下）。
      3) commit（服务层只 flush，路由层负责提交）
    """
    # ---- 1. 校验 + 写入新哈希（失败会抛异常，不会走到 commit）----
    change_password(user, payload.old_password, payload.new_password)
    await session.flush()

    # ---- 2. 标记「此刻改了密码」→ 使其它设备的旧令牌失效 ----
    # ⚠️ 这一句失败（Redis 不可用）**不能**让改密码失败：
    #    用户的目的是改掉密码，那件事已经做成了。
    #    缺失的只是一个增强的失效；用 revoked_others=False 如实告知前端。
    revoked_others = await mark_password_changed(redis, user.id)

    await session.commit()

    # ---- 3. 给**当前设备**签发新令牌（否则自己也被踢下线）----
    # 刷新一次拿最新状态（改密码不改其它字段，但保持与登录接口一致的写法）
    await session.refresh(user)
    tokens = issue_tokens(user)

    logger.info(
        "用户 %s 修改了密码（其它设备失效=%s）",
        user.id,
        revoked_others,
    )

    return ChangePasswordResponse(
        **tokens,
        revoked_others=revoked_others,
        message=(
            "密码修改成功"
            if revoked_others
            else "密码已修改，但令牌吊销服务暂不可用 —— 其它设备的登录状态可能仍然有效"
        ),
    )

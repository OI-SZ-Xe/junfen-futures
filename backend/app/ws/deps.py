# 文件路径: backend/app/ws/deps.py
# 用途: WebSocket 的依赖与鉴权工具 —— 会话工厂、令牌解析、频道访问校验、全局频道常量。
#
# 为什么要单独一个文件（它不在最初的脚手架清单里）
# ------------------------------------------------------------------
# game / channel / director 三个端点都要做同样三件事：
#   ① 从查询参数取并校验 JWT      ② 打开一个 DB 会话查用户/频道/成员
#   ③ 校验通过后 accept，否则按具体原因 close 一个明确的码
# 若把这段复制三遍，迟早出现「某个端点忘了校验成员身份」的越权漏洞。
#
# 【为什么用查询参数传令牌】（设计文档 15.1）
#   文档规定的连接地址就是 ws://host/ws/game?token={jwt}。
#   浏览器端的 WebSocket 构造函数**无法设置请求头**，所以浏览器场景下
#   查询参数是唯一可行的方式。为了兼容非浏览器客户端（以及测试），
#   这里同时接受 Authorization: Bearer 头 —— 两者取其一即可。
#
# 【为什么不用 Depends(get_db)】
#   api/deps.get_db 在熔断时会抛 DatabaseUnavailableError(503)。但在 WebSocket 里，
#   握手前抛出的异常会变成 500 握手失败，客户端拿不到有用的原因。
#   因此这里统一「先 accept，再用明确的关闭码 reject」，
#   并且用一个可被测试替换的会话工厂（get_session_factory）而不是全局单例引擎 ——
#   这样测试可以把整个 WS 栈指向内存 SQLite。

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Annotated, Any, AsyncIterator, Dict, Optional, Tuple

from fastapi import Depends, WebSocket
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import AsyncSessionLocal
from app.core.db_guard import db_available_now
from app.core.exceptions import InvalidTokenError, TokenExpiredError
from app.core.security import verify_access_token
from app.models.base import ChannelMemberRole, ChannelStatus, UserRole
from app.models.channel import Channel, ChannelMember
from app.models.user import User
from app.schemas.ws import (
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_NOT_FOUND,
    WS_CLOSE_UNAVAILABLE,
)

logger = logging.getLogger(__name__)

__all__ = [
    "GLOBAL_CHANNEL_ID",
    "is_global_channel",
    "get_session_factory",
    "ws_db",
    "WsDb",
    "extract_token",
    "authenticate_ws",
    "optional_ws_auth",
    "WsIdentity",
    "require_db_available",
    "resolve_channel",
    "require_channel_access",
    "require_director_access",
    "channel_summary",
    "member_role_value",
    "channel_is_trading",
    "ChannelAccess",
    "WsSession",
]

# ===========================================================================
# 全局频道
# ===========================================================================
# Mode A（开放式沙盒）不属于任何频道：数据库里 orders/positions/trades 的
# channel_id 都是 NULL（见 models/order.py 的注释）。
# 但 WebSocket 需要一个「频道键」来分组广播，因此用 0 作为哨兵值：
#   · 负数会与自增主键（从 1 开始）冲突吗？不会，但 0 更直观
#   · 前端收到 channel_id=0 就知道这是全局行情
GLOBAL_CHANNEL_ID: int = 0


def is_global_channel(channel_id: int) -> bool:
    """是否为 Mode A 全局频道。"""
    return int(channel_id) == GLOBAL_CHANNEL_ID


# ===========================================================================
# 会话工厂（可被测试替换）
# ===========================================================================
def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """返回会话工厂。

    ★ 抽成函数而不是直接用 AsyncSessionLocal，是为了让测试能整体替换：
      测试里 monkeypatch 这个函数指向内存 SQLite，就能在不碰生产代码的前提下
      跑完「握手 → 鉴权 → 查库」全链路。
    """
    return AsyncSessionLocal


async def ws_db() -> AsyncIterator[AsyncSession]:
    """WebSocket 路由的会话依赖（每个连接一个会话）。"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


# 依赖注入用的类型别名
WsSession = AsyncSession


# ===========================================================================
# 令牌解析
# ===========================================================================
_DEFAULT_PATHS_ALLOWING_HEADER = True


def extract_token(
    websocket: WebSocket,
    token: Optional[str],
) -> Optional[str]:
    """从查询参数或 Authorization 头取令牌（优先查询参数）。

    浏览器 WebSocket 不能设请求头，所以查询参数是主路径（设计文档 15.1）；
    头部只是给非浏览器客户端与测试用的便利通道。
    """
    if token:
        return token.strip()

    if _DEFAULT_PATHS_ALLOWING_HEADER:
        header = websocket.headers.get("authorization") or ""
        if header.lower().startswith("bearer "):
            return header[7:].strip()
    return None


# ===========================================================================
# 鉴权
# ===========================================================================
async def require_db_available(websocket: WebSocket) -> bool:
    """数据库不可用时拒绝连接（返回 False，调用方直接 return）。

    为什么不像 HTTP 那样「降级放行」：
      WebSocket 连接的**全部意义**就是鉴权后推送私有数据（持仓、强平、余额）。
      没有数据库就既不能确认身份、也不能确认频道成员资格 ——
      放行等于把一个未鉴权的通道打开，风险远大于收益。
      因此这里明确用 1013（服务暂不可用）告诉客户端「稍后重试」，
      与决策 P16（熔断期写操作直接 503）保持同一策略。
    """
    if db_available_now():
        return True

    await websocket.accept()
    await websocket.close(code=WS_CLOSE_UNAVAILABLE, reason="数据库暂时不可用，请稍后重试")
    logger.warning("WebSocket 连接被拒绝：数据库不可用（已熔断）")
    return False


async def authenticate_ws(
    websocket: WebSocket,
    token: Optional[str],
    session: AsyncSession,
) -> Optional[User]:
    """校验令牌并返回用户；失败时**已关闭连接**，返回 None。

    :return: 成功 → User；失败 → None（调用方直接 return 即可）

    注意：本函数**不负责 accept**。调用路径是
      require_db_available() → authenticate_ws() → （成功后）accept()
    这样「未认证」的连接从一开始就不会被建立。（WebSocket 协议允许
    在 accept 之前直接 close，客户端会收到 4001。）
    """
    raw = extract_token(websocket, token)
    if not raw:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="缺少令牌")
        logger.info("WebSocket 认证失败：缺少令牌 path=%s", websocket.url.path)
        return None

    try:
        payload = verify_access_token(raw)
    except TokenExpiredError:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="登录已过期，请重新登录")
        logger.info("WebSocket 认证失败：令牌过期 path=%s", websocket.url.path)
        return None
    except InvalidTokenError as exc:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="令牌无效")
        logger.info("WebSocket 认证失败：%s path=%s", exc, websocket.url.path)
        return None

    # sub 是字符串形式的用户 ID
    subject = payload.get("sub")
    try:
        user_id = int(str(subject))
    except (TypeError, ValueError):
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="令牌载荷异常")
        return None

    user = await session.get(User, user_id)
    if user is None:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="账号不存在")
        return None

    return user


# ===========================================================================
# 可选鉴权（匿名访客）
# =========================================================================
@dataclass(frozen=True)
class WsIdentity:
    """可选鉴权的解析结果。

    `user is None` 表示**匿名访客**（客户端压根没带令牌）—— 这是合法的，
    不是错误。注意与「鉴权失败返回 None」区分：后者返回的是 `WsIdentity` 的
    `None`（整个对象），连接已被关闭。
    """

    user: Optional[User]

    @property
    def is_anonymous(self) -> bool:
        return self.user is None


async def optional_ws_auth(
    websocket: WebSocket,
    token: Optional[str],
    session: AsyncSession,
) -> Optional[WsIdentity]:
    """可选鉴权：**无令牌→当作匿名访客放行；有令牌但无效→仍然拒绝**。

    为什么必须把「没带令牌」与「令牌坏了」分开处理：
      · 没带令牌 = 游客，这是我们要支持的场景（匿名也能看行情）；
      · 令牌坏了（过期/伪造/账号不存在）= 客户端**以为自己是登录状态**。
        若也当匿名放行，用户会看到界面正常、却收不到持仓与强平通知，
        而且永远不会触发重新登录 —— 这正是 `docs/09` 里那类静默失效。
        因此依旧用 4001（前端的终止性关闭码，会引导用户重新登录）。

    :return: 成功（含匿名）→ WsIdentity；鉴权失败 → None（**连接已被关闭**）
    """
    raw = extract_token(websocket, token)

    # ---- ① 没带令牌：匿名访客，不 accept 也不 close，交给调用方继续----
    if not raw:
        logger.debug("WebSocket 以匿名身份连接 path=%s", websocket.url.path)
        return WsIdentity(user=None)

    # ---- ② 带了令牌：必须有效（与 authenticate_ws 同样的拒绝方式）----
    try:
        payload = verify_access_token(raw)
    except TokenExpiredError:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="登录已过期，请重新登录")
        logger.info("WebSocket 认证失败：令牌过期 path=%s", websocket.url.path)
        return None
    except InvalidTokenError as exc:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="令牌无效")
        logger.info("WebSocket 认证失败：%s path=%s", exc, websocket.url.path)
        return None

    subject = payload.get("sub")
    try:
        user_id = int(str(subject))
    except (TypeError, ValueError):
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="令牌载荷异常")
        return None

    user = await session.get(User, user_id)
    if user is None:
        # 账号被删除（或库被重置）→ 不能当匿名，否则客户端会以为仍登录着
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="账号不存在")
        return None

    return WsIdentity(user=user)


# ===========================================================================
# 频道访问校验
# ===========================================================================
async def resolve_channel(
    websocket: WebSocket,
    session: AsyncSession,
    channel_id: int,
) -> Optional[Channel]:
    """取出频道；不存在则关闭连接并返回 None。"""
    channel = await session.get(Channel, channel_id)
    if channel is None:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_NOT_FOUND, reason="频道不存在")
        logger.info("WebSocket 连接被拒绝：频道 %s 不存在", channel_id)
        return None
    return channel


async def require_channel_access(
    websocket: WebSocket,
    session: AsyncSession,
    user: User,
    channel_id: int,
) -> Optional[Channel]:
    """校验「该用户可以进入这个频道的推送通道」。

    允许的三种身份（其余一律 4003）：
      1) **导演**：该频道的 director_id 就是本人（设计文档 4.3：导演管理自己的频道）
      2) **超级导演**：管理所有频道
      3) **已加入的成员**：channel_members 里有记录（交易者或观察者都可看行情）
    已结束（ended）的频道：成员仍可连接，用于查看最终结果与结算。

    :return: 通过 → Channel；拒绝 → None（已关闭连接）
    """
    channel = await resolve_channel(websocket, session, channel_id)
    if channel is None:
        return None

    # ---- 导演 / 超级导演 ----
    if user.role == UserRole.SUPER_DIRECTOR:
        return channel
    if user.role == UserRole.DIRECTOR and channel.director_id == user.id:
        return channel

    # ---- 普通成员（含观察者）----
    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel_id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()

    if member is None:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_FORBIDDEN, reason="你不在该频道内")
        logger.info(
            "WebSocket 连接被拒绝：用户 %s 不是频道 %s 的成员", user.id, channel_id
        )
        return None

    return channel


async def require_director_access(
    websocket: WebSocket,
    session: AsyncSession,
    user: User,
    channel_id: int,
) -> Optional[Channel]:
    """校验「该用户是此频道的导演（或超级导演）」。

    :return: 通过 → Channel；拒绝 → None（已关闭连接）
    """
    channel = await resolve_channel(websocket, session, channel_id)
    if channel is None:
        return None

    if user.role == UserRole.SUPER_DIRECTOR:
        return channel
    if user.role == UserRole.DIRECTOR and channel.director_id == user.id:
        return channel

    await websocket.accept()
    await websocket.close(code=WS_CLOSE_FORBIDDEN, reason="需要该频道的导演权限")
    logger.info(
        "导演通道连接被拒绝：用户 %s（role=%s）不是频道 %s 的导演",
        user.id,
        getattr(user.role, "value", user.role),
        channel_id,
    )
    return None


# 依赖注入别名（供路由签名直接使用）
WsDb = Annotated[AsyncSession, Depends(ws_db)]


def channel_summary(channel: Channel) -> Dict[str, Any]:
    """频道信息的精简字典（放进 connected 消息的 data 里）。"""
    status = channel.status.value if isinstance(channel.status, ChannelStatus) else str(channel.status)
    mode = channel.mode.value if hasattr(channel.mode, "value") else str(channel.mode)
    return {
        "id": channel.id,
        "name": channel.name,
        "mode": mode,
        "status": status,
        "director_id": channel.director_id,
    }


def member_role_value(member: Optional[ChannelMember]) -> Optional[str]:
    """成员角色（字符串）；导演/超导传 None 时返回 None。"""
    if member is None:
        return None
    role = member.role
    if isinstance(role, ChannelMemberRole):
        return role.value
    return str(role)


def channel_is_trading(channel: Channel) -> bool:
    """频道当前是否允许交易（running 状态）。

    waiting / paused / ended 都不可交易（设计文档 11.4 状态流转）。
    """
    status = channel.status
    if isinstance(status, ChannelStatus):
        return status == ChannelStatus.RUNNING
    return str(status) == ChannelStatus.RUNNING.value


ChannelAccess = Tuple[Channel, Optional[ChannelMember]]

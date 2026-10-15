# 文件路径: backend/app/api/director.py
# 用途: 导演控制台路由 —— 改价 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态切换 / 踢人 / 日志。
#
# 设计说明（设计文档 13 导演控制台 / 16.6 导演接口 / 11.4 频道状态）
# ------------------------------------------------------------------
# 【权限：导演只能管自己的频道】
#   每个接口都经过 `_require_channel_director()`：
#     · director 角色 + channel.director_id == 自己 → 放行
#     · super_director → 放行（管理所有频道）
#     · 其它（含「别的频道的导演」）→ 403
#   这一层不能省：导演是**互相隔离**的租户，A 导演能改 B 导演频道的价
#   就等于整场游戏失控（而且完全查不出是谁干的）。
#
# 【为什么这些操作走 REST 而不是 WebSocket】
#   ws/director.py 里只保留了 ping / announce / 拉列表这类**无副作用**的指令，
#   并把其余指令明确引导到 REST。原因：
#     · 改价/强平会改动玩家资产，需要严格参数校验、统一错误码、可 curl 复现、可重放排查；
#     · WS 消息没有 pydantic 校验，字段写错会变成「静默按默认值执行」；
#     · WS 断线重连时消息可能丢，而「强平」这种操作丢没丢无从判断。
#
# 【敏感操作二次验证】
#   强平（liquidate）与改资金（balance）会直接改变玩家的钱。
#   一次误点、或一个被窃取的令牌，就能毁掉整场游戏。
#   因此这两个接口要求在 body 里再传一次登录密码（confirm_password）。
#   ⚠️ 密码**绝不写进 director_logs** —— 日志会被导出、会被排查，写密码等于泄露。
#
# 【每个操作都写 director_logs（含 IP）】
#   设计文档 15.2 要求记录导演的每一次干预。
#   日志的 detail 里**带上 user_id**（强平/改资金场景）：
#   services/achievement 的「被导演强平 N 次」类成就正是按
#   director_logs.detail.user_id 统计的，少写这个字段成就会永远解不开。
#
# 【插针会触发「插针受害者」成就】
#   插针后立即对该频道的玩家做一次爆仓巡检：
#   如果这一针把谁打爆了，就给那个玩家打上 insert_caused_liquidation 标记并判定成就。
#   这是 P19 里「等着有人喂数据」的那部分 —— 插针就是它唯一的数据来源。

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from fastapi import APIRouter, Request, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, get_client_ip
from app.core.exceptions import (
    AppException,
    ChannelNotFoundError,
    ErrorCode,
    PermissionDeniedError,
    SymbolNotFoundError,
    UserNotFoundError,
)
from app.core.security import verify_password
from app.models.audit import AuditLog
from app.models.base import (
    ChannelStatus,
    PositionStatus,
    UserRole,
)
from app.models.channel import Channel, ChannelMember
from app.models.director_log import DirectorLog
from app.models.news import NEWS_KIND_SIGNAL, News
from app.models.position import Position
from app.models.user import User
from app.schemas.director import (
    DIRECTOR_ACTION_LABELS,
    DirectorActionResponse,
    DirectorAnnounceRequest,
    DirectorBalanceRequest,
    DirectorBalanceResponse,
    DirectorChannelRequest,
    DirectorChannelStateResponse,
    DirectorEventRequest,
    DirectorEventResponse,
    DirectorKickRequest,
    DirectorKickResponse,
    DirectorLiquidateRequest,
    DirectorLiquidateResponse,
    DirectorLogOut,
    DirectorLogsResponse,
    DirectorPinRequest,
    DirectorPriceRequest,
    DirectorPriceResponse,
    DirectorPricesResponse,
    DirectorSymbolPrice,
    DirectorUnlockRequest,
    DirectorUnlockResponse,
    DirectorScriptDeleteRequest,
    DirectorScriptDeleteResponse,
    DirectorScriptListResponse,
    DirectorScriptOut,
    DirectorScriptRunRequest,
    DirectorScriptRunResponse,
    DirectorScriptSaveRequest,
    DirectorScriptSaveResponse,
    DirectorScriptStatusResponse,
)
from app.services import channel_engine, circuit_notify, director_script, market_circuit
from app.services.achievement import (
    EVENT_BALANCE,
    EVENT_DIRECTOR_LIQUIDATE,
    EVENT_INSERT,
    safe_check_achievements,
)
from app.services.announcement import publish_announcement
from app.core.database import session_scope
# ★ 品种表：解锁端点要校验品种代码是否存在（`*` 除外）。
#   直接从引擎包取，保证与引擎认识的品种集合**同源**（自己再写一份列表必然会漂）。
from app.services.engine.symbols import SYMBOLS
from app.services.broadcast import (
    broadcast_channel_status,
    broadcast_event,
    broadcast_liquidation,
    broadcast_news,
    notify_player_update,
)
from app.services.engine import (
    EVENT_LABELS,
    generate_news,
    generate_pin_news,
    now_ms,
    random_magnitude,
)
from app.services.liquidation import liquidate, sort_by_loss_desc
from app.services.position import close_position, money, unrealized_pnl
from app.services.wallet import (
    add_balance as add_wallet_balance,
    ensure_channel_account,
    get_balance as get_wallet_balance,
    get_channel_account,
)
from app.ws.manager import manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/director", tags=["导演控制台"])


# ===========================================================================
# 权限与通用工具
# ===========================================================================
async def _require_channel_director(session: DbSession, user: User, channel_id: int) -> Channel:
    """校验「该用户是此频道的导演（或超级导演）」，并返回频道。

    :raises ChannelNotFoundError:  频道不存在
    :raises PermissionDeniedError: 不是该频道的导演
    """
    channel = await session.get(Channel, int(channel_id))
    if channel is None:
        raise ChannelNotFoundError(f"频道 {channel_id} 不存在", detail={"channel_id": channel_id})

    if user.role == UserRole.SUPER_DIRECTOR:
        return channel
    if user.role == UserRole.DIRECTOR and channel.director_id == user.id:
        return channel

    raise PermissionDeniedError(
        "你不是该频道的导演",
        detail={
            "channel_id": channel_id,
            "role": getattr(user.role, "value", str(user.role)),
        },
    )


async def _verify_sensitive_password(user: User, password: str, *, action: str) -> None:
    """敏感操作的二次验证。

    :raises PermissionDeniedError: 密码错误（403，而不是 401 —— 用户已登录，
        只是这次操作的授权不足；用 401 会让前端误以为令牌过期而触发刷新流程）
    """
    if not verify_password(password, user.password_hash or ""):
        logger.warning(
            "敏感操作二次验证失败：user=%s action=%s", user.id, action
        )
        raise PermissionDeniedError(
            "密码验证失败，操作已取消",
            detail={"action": action},
        )


async def _write_director_log(
    session: DbSession,
    *,
    director_id: int,
    channel_id: Optional[int],
    action: str,
    detail: Optional[Dict[str, Any]] = None,
    ip: Optional[str] = None,
) -> DirectorLog:
    """写导演操作日志（设计文档 15.2）。

    ⚠️ 调用方**必须 flush**（本函数内部直接 flush）：
      本项目会话是 autoflush=False，只 add 不 flush 的话，紧随其后的
      `select(DirectorLog)` 查不到刚写的日志 —— 而成就模块
      「被导演强平 N 次」正是查这张表，会导致「强平了但成就不解锁」。
    """
    log = DirectorLog(
        director_id=director_id,
        channel_id=channel_id,
        action=action,
        detail=dict(detail) if detail else None,
        ip=ip,
    )
    session.add(log)
    await session.flush()
    return log


async def _require_channel_member(session: DbSession, channel_id: int, user_id: int) -> ChannelMember:
    """校验目标玩家确实在该频道内。

    :raises AppException: 不是该频道成员（400）
    """
    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel_id,
                ChannelMember.user_id == user_id,
            )
        )
    ).scalars().first()
    if member is None:
        raise AppException(
            f"用户 {user_id} 不在频道 {channel_id} 内",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"channel_id": channel_id, "user_id": user_id},
        )
    return member


async def _get_user_or_404(session: DbSession, user_id: int) -> User:
    """取用户，不存在则 404。"""
    user = await session.get(User, int(user_id))
    if user is None:
        raise UserNotFoundError(f"用户 {user_id} 不存在", detail={"user_id": user_id})
    return user


async def _channel_positions(session: DbSession, channel_id: int, user_id: int) -> List[Position]:
    """某玩家在**本频道**的未平仓持仓。

    只取本频道：玩家在 Mode A 或别的频道的仓位不该被这个频道的导演动。
    """
    rows = (
        await session.execute(
            select(Position).where(
                Position.user_id == user_id,
                Position.channel_id == channel_id,
                Position.status == PositionStatus.OPEN,
            )
        )
    ).scalars().all()
    return list(rows)


def _entry_or_none(channel_id: int):
    """取频道引擎注册表条目（可能是 None）。"""
    return channel_engine.get_entry(channel_id)


async def _channel_wallet_balance(session: DbSession, user: User, channel_id: int) -> Decimal:
    """取玩家在**该频道**钱包的余额（供日志 / 成就 / 响应体使用）。

    ★★ 为什么不直接用 `user.balance`：
      那是 `users.balance` —— **大厅**的钱。频道内的任何“余额”语义
      都应该是 `channel_accounts.balance`（频道资金独立）。
      写错不会报错，只会得到一个与当前频道无关的合法数字。

    ⚠️ 钱包缺失时**不让它把整个请求打挂**：本函数只用于展示/成就入参，
      拿不到就退化成一个明确的异常（调用处都在 try 之外，
      但正常流程（加入频道已建钱包）不会走到）—— 这里选择向上抛，
      因为“数据不一致”比一个瞎猜的 0 更安全（与 wallet.get_balance 同口径）。
    """
    return await get_wallet_balance(session, user, channel_id)


async def _ensure_channel_wallet(session: DbSession, user_id: int, channel: Channel) -> None:
    """确保该玩家在**本频道**有钱包行（幂等，**绝不覆盖已有余额**）。

    ★★ 为什么导演端也需要它（不是多余的保险）：
      `channel_accounts` 是「频道资金独立」改造新加的表，**改造之前**
      就已加入频道的成员在库里**没有钱包行**（清库脚本刻意不删 channel_members，
      因为成员关系不是交易数据）。对这些成员直接 `get_balance / add_balance`
      会抛 `CHANNEL_ACCOUNT_NOT_FOUND`（409）—— 导演想给一个老玩家加点钱
      却收到 409，界面上无法解释。

    ★ 用的是 `ensure_channel_account` —— 即 `join_channel` 接口与
      频道 WS 连接处调的**同一个函数**（幂等：已存在则原样返回）。
      不要另写一份“不存在则插入”的逻辑，那会出现两套口径。
    """
    if await get_channel_account(session, user_id, channel.id) is None:
        await ensure_channel_account(
            session,
            user_id,
            channel.id,
            # 用频道自己的初始资金（导演可改），而不是系统默认 10 万
            initial_fund=channel.initial_fund,
        )
        logger.info(
            "为旧成员补建频道钱包 user=%s channel=%s initial_fund=%s",
            user_id,
            channel.id,
            channel.initial_fund,
        )


# ===========================================================================
# 0. 频道当前价（只读，导演控制台的基准价）
# ===========================================================================
@router.get(
    "/prices",
    response_model=DirectorPricesResponse,
    summary="频道当前价",
    description=(
        "返回该频道各品种的当前价，以及引擎模式/状态/累计 tick 数。\n\n"
        "**为什么要这个接口**：导演改价与插针都需要基准价 ——\n"
        "不知道当前价就得盲填一个数，而 `pct` 是相对幅度、没基准价就算不出打到多少。\n"
        "此前**没有任何 REST 接口**能读到频道行情（`sorted_row_prices` 一直存在但只被内部调用，\n"
        "唯一出口是导演端 WS 的 snapshot，而 WS 本轮不接）。\n\n"
        "⚠️ 返回的是**内存当前值**，会随 tick 变化 —— 前端应轮询，不要当一次性快照。\n"
        "本接口**只读**、没有副作用，因此不需要二次密码验证。"
    ),
)
async def list_prices(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> DirectorPricesResponse:
    """频道当前价（导演视角）。

    :raises ChannelNotFoundError:  频道不存在
    :raises PermissionDeniedError: 不是该频道的导演

    ★ 为什么要 ensure_engine 而不是只读：
      频道刚创建、或服务重启后还没有人连进来时，注册表里可能没有该频道的条目，
      此时直接读会得到空价格表 —— 导演会看到「全是 —」，以为坏了。
      ensure_engine 是幂等的（已存在时不重建引擎），
      因此这里「确保有引擎再读」比「读到空就报错」更符合导演的预期。
    """
    channel = await _require_channel_director(session, user, channel_id)
    await channel_engine.ensure_engine(session, channel)

    entry = _entry_or_none(channel.id)
    table = channel_engine.sorted_row_prices(channel.id)

    return DirectorPricesResponse(
        ok=True,
        channel_id=channel.id,
        mode=entry.mode if entry is not None else None,
        status=channel.status,
        running=bool(entry.running) if entry is not None else False,
        prices=[
            DirectorSymbolPrice(symbol=symbol, price=money(price))
            for symbol, price in table.items()
        ],
        tick_count=entry.tick_count if entry is not None else 0,
        broadcast_count=entry.broadcast_count if entry is not None else 0,
        online_count=len(manager.connections_in_channel(channel.id)),
    )


# ===========================================================================
# 1. 改价
# ===========================================================================
@router.post(
    "/price",
    response_model=DirectorPriceResponse,
    summary="手动改价",
    description=(
        "把某品种设成指定价格，并广播 tick 给该频道。"
        "Mode C（全手动）的主要操作；Mode B 下等价于「立即定到该价并同步路径」。"
    ),
)
async def set_price(
    payload: DirectorPriceRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorPriceResponse:
    """导演改价（设计文档 13.1 / 13.2）。

    :raises PermissionDeniedError: 不是该频道导演
    :raises SymbolNotFoundError:   品种不存在
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    await channel_engine.ensure_engine(session, channel)

    engine = channel_engine.get_engine(channel.id)
    if engine is None:  # 理论上 ensure_engine 之后不会发生
        raise AppException(
            "该频道没有价格引擎",
            code=ErrorCode.INTERNAL_ERROR,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"channel_id": channel.id},
        )

    # 先取原价（未知品种就直接拒掉，不要等到引擎里再抛 KeyError）
    if payload.symbol not in engine.prices:
        raise AppException(
            f"未知品种 {payload.symbol!r}",
            code=ErrorCode.SYMBOL_NOT_FOUND,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"symbol": payload.symbol},
        )
    old_price = engine.prices[payload.symbol]

    try:
        await channel_engine.set_price(channel.id, payload.symbol, payload.value)
    except KeyError as exc:
        raise AppException(
            f"未知品种 {payload.symbol!r}",
            code=ErrorCode.SYMBOL_NOT_FOUND,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"symbol": payload.symbol},
        ) from exc
    except ValueError as exc:
        raise AppException(
            f"价格非法：{exc}",
            code=ErrorCode.INVALID_PRICE,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"symbol": payload.symbol, "value": float(payload.value)},
        ) from exc

    new_price = engine.prices[payload.symbol]

    # 广播 tick（只发本频道）+ 广播 price_set（前端可据此高亮「导演刚改了这行」）
    delivered = await channel_engine.broadcast_prices(channel.id, {payload.symbol: new_price})
    await broadcast_price_set_safe(channel.id, payload.symbol, new_price)

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="set_price",
        detail={"symbol": payload.symbol, "old": float(old_price), "new": float(new_price)},
        ip=get_client_ip(request),
    )
    await session.commit()

    return DirectorPriceResponse(
        ok=True,
        channel_id=channel.id,
        symbol=payload.symbol,
        old_price=money(old_price),
        new_price=money(new_price),
        delivered=delivered,
    )


async def broadcast_price_set_safe(channel_id: int, symbol: str, price: Any) -> int:
    """广播 price_set（失败不影响主流程）。"""
    from app.services.broadcast import broadcast_price_set

    try:
        return await broadcast_price_set(channel_id, symbol, price)
    except Exception as exc:  # noqa: BLE001
        logger.debug("price_set 广播失败（忽略）：%s", exc)
        return 0


# ===========================================================================
# 2. 触发事件
# ===========================================================================
@router.post(
    "/event",
    response_model=DirectorEventResponse,
    summary="触发事件",
    description=(
        "触发小测 / 月考 / 期末 / 适应性考试 / 黑天鹅；也可自定义（指定 symbols + magnitude）。"
        "会推送 event 消息，并生成 1~3 条新闻推送与落库。"
    ),
)
async def trigger_event(
    payload: DirectorEventRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorEventResponse:
    """导演触发事件（设计文档 13.3）。

    与 tasks/event_task 的自动事件**共用同一套引擎与新闻生成**：
    区别只在于「谁决定触发」（定时轮询 vs 导演点击）与「幅度从哪来」
    （概率分布抽样 vs 导演指定）。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    await channel_engine.ensure_engine(session, channel)

    engine = channel_engine.get_engine(channel.id)
    if engine is None:  # 理论上 ensure_engine 之后不会发生
        raise AppException(
            "该频道没有价格引擎",
            code=ErrorCode.INTERNAL_ERROR,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"channel_id": channel.id},
        )

    symbols = payload.symbols or list(engine.prices.keys())
    amount = float(payload.magnitude) if payload.magnitude is not None else None

    try:
        await channel_engine.trigger_event(channel.id, payload.event_type, symbols, amount)
    except ValueError as exc:
        raise AppException(
            f"事件参数非法：{exc}",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"event_type": payload.event_type},
        ) from exc

    # ---- 实际幅度：导演给了就用它；没给则读引擎记录的方向与随机幅度结果 ----
    # 说明：引擎内部对 magnitude=None 会按概率分布抽样，抽样结果不单独暴露，
    #      因此这里用「随机抽一次」的方式得到一个一致的展示值（同一个函数、同一分布）。
    actual_magnitude: Optional[Decimal]
    if payload.magnitude is not None:
        actual_magnitude = payload.magnitude
    else:
        sampled = random_magnitude(payload.event_type)
        direction = 1
        last_dirs = getattr(engine, "last_event_directions", None) or {}
        for symbol in symbols:
            if symbol in last_dirs:
                direction = last_dirs[symbol]
                break
        actual_magnitude = Decimal(str(sampled * direction)).quantize(Decimal("0.000001"))

    label = EVENT_LABELS.get(payload.event_type, payload.event_type)
    description = f"{label}：影响 {len(symbols)} 个品种"

    ts = now_ms()

    # ---- 广播事件 + 新闻（只发本频道）----
    delivered_events = await broadcast_event(
        event_type=payload.event_type,
        symbols=symbols,
        magnitude=actual_magnitude,
        description=description,
        ts=ts,
        channel_id=channel.id,
    )

    directions = {symbol: 1 for symbol in symbols}
    last_dirs = getattr(engine, "last_event_directions", None) or {}
    if last_dirs:
        directions = {symbol: last_dirs.get(symbol, 1) for symbol in symbols}

    news_items = generate_news(symbols=symbols, event_type=payload.event_type, directions=directions, ts=ts)
    delivered_news = await broadcast_news(news_items, ts=ts, channel_id=channel.id)

    # ---- 新闻落库（设计文档 5.2.10）----
    # ⚠️ 必须把 kind 一并落库：否则“广播等级”与“库里记录”会不一致，
    #    事后查库看不出哪条当时弹了窗（读接口也是按 kind 分流的）。
    for item in news_items:
        session.add(
            News(
                channel_id=channel.id,
                content=str(item.get("content", "")),
                symbol=item.get("symbol"),
                source=item.get("source"),
                kind=str(item.get("kind") or NEWS_KIND_SIGNAL),
                ts=ts,
            )
        )
    await session.flush()

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="trigger_event",
        detail={
            "event_type": payload.event_type,
            "label": label,
            "symbols": symbols,
            "magnitude": float(actual_magnitude),
            "news_count": len(news_items),
        },
        ip=get_client_ip(request),
    )
    await session.commit()

    return DirectorEventResponse(
        ok=True,
        channel_id=channel.id,
        event_type=payload.event_type,
        symbols=symbols,
        magnitude=actual_magnitude,
        description=description,
        delivered_events=delivered_events,
        delivered_news=delivered_news,
    )


# ===========================================================================
# 3. 插针
# ===========================================================================
@router.post(
    "/pin",
    response_model=DirectorActionResponse,
    summary="手动插针",
    description=(
        "突然的价格变化（文字版 5.5）。幅度正负即方向：-0.08 = 瞬间砸低 8%。"
        "symbol 不传或传 * 表示对全部品种插针。"
        "默认 shift_path=True（同步平移 Mode B 的目标路径，否则插针会被均值回归抹掉）。"
    ),
)
async def manual_pin(
    payload: DirectorPinRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorActionResponse:
    """导演插针。

    插针会**立即**对频道内玩家做一次爆仓巡检：
    被这一针打爆的玩家会解锁「插针受害者」（insert_liquidation）。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    await channel_engine.ensure_engine(session, channel)

    try:
        await channel_engine.manual_pin(
            channel.id, payload.symbol, payload.pct, shift_path=payload.shift_path
        )
    except KeyError as exc:
        raise AppException(
            f"未知品种 {payload.symbol!r}",
            code=ErrorCode.SYMBOL_NOT_FOUND,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"symbol": payload.symbol},
        ) from exc
    except ValueError as exc:
        raise AppException(
            f"插针幅度非法：{exc}",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"pct": float(payload.pct)},
        ) from exc

    affected = [payload.symbol] if payload.symbol else list(channel_engine.get_engine(channel.id).prices.keys())  # type: ignore[union-attr]
    prices = channel_engine.publish_prices(channel.id)
    delivered = await channel_engine.broadcast_prices(channel.id, prices, event_tag="pin")

    # ---- 插针新闻（文字版 5.5：插针后系统会广播一条新闻；此处跟随一起发）----
    ts = now_ms()
    news_delivered = 0
    if payload.symbol:
        direction = 1 if payload.pct > 0 else -1
        pin_news = generate_pin_news(payload.symbol, direction, ts=ts)
        news_delivered = await broadcast_news([pin_news], ts=ts, channel_id=channel.id)
        session.add(
            News(
                channel_id=channel.id,
                content=str(pin_news.get("content", "")),
                symbol=payload.symbol,
                source=pin_news.get("source"),
                # 插针是导演干预，玩家必须知道 → signal
                kind=str(pin_news.get("kind") or NEWS_KIND_SIGNAL),
                ts=ts,
            )
        )
        await session.flush()

    # ---- 插针导致的爆仓巡检 + 「插针受害者」成就 ----
    victims = await _check_pin_liquidations(session, channel.id, affected)

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="pin",
        detail={
            "symbol": payload.symbol or "*",
            "pct": float(payload.pct),
            "shift_path": payload.shift_path,
            "affected": len(affected),
            "liquidated": victims,
        },
        ip=get_client_ip(request),
    )
    await session.commit()

    return DirectorActionResponse(
        ok=True,
        action="pin",
        channel_id=channel.id,
        detail={
            "symbol": payload.symbol or "*",
            "pct": float(payload.pct),
            "shift_path": payload.shift_path,
            "delivered": delivered,
            "news_delivered": news_delivered,
            "liquidated_user_ids": victims,
        },
        message=f"已插针 {float(payload.pct) * 100:+.2f}%"
        + (f"，{len(victims)} 名玩家被击穿" if victims else ""),
    )


async def _check_pin_liquidations(session: DbSession, channel_id: int, symbols: Sequence[str]) -> List[int]:
    """插针后巡检该频道玩家的爆仓情况，并给「被插针打死」的人解锁成就。

    :return: 被强平的玩家 ID 列表

    ★ 这是 P19 里「等着有人喂数据」的那个标记的唯一来源：
      insert_caused_liquidation 只可能来自「插针导致爆仓」，
      因此在插针接口里立即巡检是最准确的采集点
      （交给周期性 tick 巡检也能发现爆仓，但那时已经分不清是不是插针造成的）。
    """
    from app.services.liquidation import check_liquidation

    member_ids = [
        int(row)
        for row in (
            await session.execute(
                select(ChannelMember.user_id).where(ChannelMember.channel_id == channel_id)
            )
        ).scalars().all()
    ]

    victims: List[int] = []
    for user_id in member_ids:
        player = await session.get(User, user_id)
        if player is None:
            continue
        positions = await _channel_positions(session, channel_id, user_id)
        if not positions:
            continue

        try:
            # ★★ 必须传 channel_id（与导演强平端点同一类缺陷）：
            #   巡检要判的是**本频道**持仓的保证金率，而余额必须取**频道钱包**。
            #   不传 → channel_id=None（Mode A）→ 用大厅的钱去判频道的仓：
            #   要么什么都发现不了（插针“打不死人”），要么用错的资金量误判。
            result = await check_liquidation(session, player, positions, channel_id=channel_id)
        except Exception as exc:  # noqa: BLE001 - 单个玩家失败不影响其他人
            logger.error("插针巡检爆仓失败 user=%s channel=%s: %s", user_id, channel_id, exc)
            continue

        if result is None:
            continue

        victims.append(user_id)

        # ★ 平仓后的**频道钱包**余额（响应/推送/成就都用它，不要用 player.balance）
        wallet_balance = await _channel_wallet_balance(session, player, channel_id)

        # 广播强平通知（只发给当事玩家）+ 通知前端刷新余额
        try:
            await broadcast_liquidation(
                user_id,
                # ★ 净额（含开仓 + 平仓两份手续费，A140）：
                #   与巡检路径、导演强平路径**三处口径必须完全一致**，
                #   否则同一个弹窗在三条路径上会显示不同的金额。
                total_loss=money(
                    result.total_pnl - result.total_fee - result.total_open_fee
                ),
                reason="insert_pin",
                # ★★ 钱包域写进信封（与巡检路径同一约定，见 broadcast.py 的说明）：
                #   不写的话信封是 GLOBAL，而频道页按信封过滤 →
                #   **频道里被插针打爆的玩家根本看不到弹窗**（大厅页反而会弹）。
                channel_id=channel_id,
                detail={
                    "closed_count": len(result.closed),
                    # ★ 载荷里也带一份（前端可能只读 payload 不读信封）
                    "channel_id": channel_id,
                    # ★ 强平后的余额（结算后的值）。
                    #   ⚠️ 本条以前漏了这个字段 —— 而前端弹窗用 `balance_after`
                    #   显示「强平后余额」。只走导演强平时，那一格永远是空，
                    #   玩家看不到结算后的余额（只能看到余额被扣了）。
                    "balance_after": float(result.balance_after),
                    # ---- 盈亏拆分（与巡检路径同形状）----
                    "pnl": float(money(result.total_pnl)),
                    "fee": float(money(result.total_fee)),
                    "open_fee": float(money(result.total_open_fee)),
                    "net_pnl": float(
                        money(
                            result.total_pnl
                            - result.total_fee
                            - result.total_open_fee
                        )
                    ),
                    "action": result.action.as_dict() if result.action else None,
                    # ★ 同时给扁平字段：WS 载荷里 `action` 是嵌套对象（含 total_assets
                    #   / total_debt 等详情），而前端的通知类型读的是顶层
                    #   `action_code` / `action_label`。只在嵌套里给，
                    #   前端就拿到 undefined，无法判断是否该显示上天台。
                    #   两处都补上（嵌套保留兼容，扁平供前端直接用）。
                    "action_code": result.action.code if result.action else None,
                    "action_label": result.action.label if result.action else None,
                    "is_insolvent": bool(result.is_insolvent),
                },
            )
            # ★ 推的是**频道钱包**余额；`extra` 带 channel_id ——
            #   `notify_player_update` 本身**没有** channel_id 参数（不要臆造），
            #   而前端读的是载荷里的 `data.channel_id`（见 stores/game.ts）。
            await notify_player_update(
                user_id,
                balance=wallet_balance,
                extra={"channel_id": channel_id},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("插针强平广播失败（忽略）: %s", exc)

        # ★ 「插针受害者」成就
        await safe_check_achievements(
            session,
            player,
            EVENT_INSERT,
            {
                "insert_caused_liquidation": True,
                "symbols": list(symbols),
                # ★ 同样用频道钱包余额（成就条件讨论的是玩家在本频道的处境）
                "balance": wallet_balance,
                "pnl": result.total_pnl,
                "channel_id": channel_id,
            },
        )

    return victims


# ===========================================================================
# 4. 强平指定账户
# ===========================================================================
# ===========================================================================
# 强平核心（**导演端点与「一键剧本」共用同一份实现**）
# ===========================================================================
@dataclass
class ForceLiquidationOutcome:
    """一次强平的结果（HTTP 无关，便于被端点与剧本复用）。"""

    channel_id: int
    user_id: int
    closed_count: int
    total_pnl: Decimal
    balance_after: Decimal
    action_code: Optional[str] = None
    action_label: Optional[str] = None


async def apply_force_liquidation(
    session: DbSession,
    *,
    channel: Channel,
    target: User,
    positions: Sequence[Position],
    operator_id: int,
    reason: str,
    ip: Optional[str] = None,
) -> ForceLiquidationOutcome:
    """把「强平某个玩家在本频道的持仓」这件事完整做完。

    包含：强平 → 写导演日志 → 成就判定 → **commit** → 广播强平与余额。

    ★★ 为什么抽成函数（而不是让「一键剧本」再实现一遍）
      「一键剧本」的 force_liquidate 步骤与导演点按钮要做的事**完全一样**。
      若在剧本里再写一遍，就会出现两套实现 —— docs/09 S8 那类问题：
      以后改了强平口径（手续费口径、去向、广播字段），
      只有一条路径跟上，而另一条**不报错、只是行为不同**。
      抽取后：端点与剧本**逐字调同一个函数**，口径不可能漂。

    ★ 顺序不能变（先强平 → 再写日志 → 最后判成就）：
      成就「被导演强平 N 次」是按 director_logs 里的 closed_count 统计的，
      不先平仓就拿不到 closed_count，空强平会被误计。

    ★ force=True 与 channel_id 都必传 —— 两个都是真实缺陷的修复：
      · 漏 channel_id → 用大厅余额算频道持仓的保证金率，钱还会进大厅钱包；
      · 漏 force     → 人工强平被“逐笔门槛”门控，健康的账号会“平 0 笔”却返回 200。
    """
    # ---- 1. 先跑强平（若有持仓）----
    if positions:
        result = await liquidate(
            session,
            target,
            positions,
            channel_id=channel.id,
            force=True,
        )
        closed_count = len(result.closed)
        total_pnl = money(result.total_pnl)
        action_code = result.action.code if result.action else None
        action_label = result.action.label if result.action else None
    else:
        result = None
        closed_count = 0
        total_pnl = money(0)
        action_code = None
        action_label = None

    # ---- 2. 写导演日志（含 user_id 与 closed_count，供成就计数）----
    await _write_director_log(
        session,
        director_id=operator_id,
        channel_id=channel.id,
        action="liquidate",
        detail={
            "user_id": target.id,
            "username": target.username,
            "reason": reason,
            "position_count": len(positions),
            "closed_count": closed_count,
            "total_pnl": float(total_pnl),
        },
        ip=ip,
    )

    # ---- 3. 成就判定（被导演强平 3 次 / 10 次）----
    #    计数器由 achievement.build_context 从 director_logs 自动统计 —— 上面已写日志。
    #    只在实际平了仓时才判：空操作不该让人拿到「导演亲儿子」。
    if closed_count > 0:
        # ★ 余额用**频道钱包**（不是 target.balance = users.balance）：
        #   本路径平的是频道持仓，成就条件里的“资产”应当是玩家在本频道的处境。
        await safe_check_achievements(
            session,
            target,
            EVENT_DIRECTOR_LIQUIDATE,
            {
                "balance": await _channel_wallet_balance(session, target, channel.id),
                "pnl": total_pnl,
                "channel_id": channel.id,
            },
        )

    await session.commit()

    # -------------------------------------------------------------------
    # 广播（commit 之后读最终余额）
    # -------------------------------------------------------------------
    # ★★ 强平后的余额 = **频道钱包**的余额（不是 target.balance = 大厅的钱）。
    #   本路径平的是本频道的仓、钱也从频道钱包出，因此
    #   响应体 / 导演日志 / 给玩家的 player_update 三处的“余额”都必须是它。
    wallet_balance = await _channel_wallet_balance(session, target, channel.id)

    if result is not None:
        try:
            await broadcast_liquidation(
                target.id,
                # ★ 净额（含开仓 + 平仓两份手续费，A140）：三条强平路径口径一致。
                total_loss=money(result.total_pnl - result.total_fee - result.total_open_fee),
                reason=reason,
                # ★ 钱包域写进信封：强平弹窗只出现在对应页面上。
                channel_id=channel.id,
                detail={
                    "closed_count": closed_count,
                    "channel_id": channel.id,
                    "balance_after": float(result.balance_after),
                    "pnl": float(money(result.total_pnl)),
                    "fee": float(money(result.total_fee)),
                    "open_fee": float(money(result.total_open_fee)),
                    "net_pnl": float(
                        money(result.total_pnl - result.total_fee - result.total_open_fee)
                    ),
                    "action": result.action.as_dict() if result.action else None,
                    "by_director": True,
                    "action_code": result.action.code if result.action else None,
                    "action_label": result.action.label if result.action else None,
                    "is_insolvent": bool(result.is_insolvent),
                },
            )
            # ★ 推送的是**频道钱包**的余额；域由载荷里的 channel_id 表达。
            await notify_player_update(
                target.id,
                balance=wallet_balance,
                extra={"channel_id": channel.id},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("强平广播失败（忽略）: %s", exc)

    logger.warning(
        "强平执行 operator=%s target=%s（频道 %s）：平仓 %d 笔，盈亏 %s，余额 %s，去向 %s",
        operator_id,
        target.id,
        channel.id,
        closed_count,
        total_pnl,
        wallet_balance,
        action_code,
    )

    return ForceLiquidationOutcome(
        channel_id=channel.id,
        user_id=target.id,
        closed_count=closed_count,
        total_pnl=total_pnl,
        balance_after=money(wallet_balance),
        action_code=action_code,
        action_label=action_label,
    )


@router.post(
    "/liquidate",
    response_model=DirectorLiquidateResponse,
    summary="强平指定账户（敏感：需二次验证）",
    description=(
        "强制平掉指定玩家在**本频道**的持仓（亏损最大优先）。"
        "需要在 body 里再传一次登录密码（confirm_password）。"
    ),
)
async def force_liquidate(
    payload: DirectorLiquidateRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorLiquidateResponse:
    """导演强平（设计文档 13.1 force_liquidate）。

    ★ 二次验证：强平直接改变玩家的钱，必须再输一次密码。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    await _verify_sensitive_password(user, payload.confirm_password, action="liquidate")
    await _require_channel_member(session, channel.id, payload.user_id)

    target = await _get_user_or_404(session, payload.user_id)
    positions = await _channel_positions(session, channel.id, payload.user_id)

    # ★ 强平的全部编排（强平 → 日志 → 成就 → commit → 广播）都在
    #   apply_force_liquidation 里 —— 与「一键剧本」的 force_liquidate 步骤
    #   **逐字调同一个函数**，因此两条路径的口径不可能漂（见该函数 docstring）。
    outcome = await apply_force_liquidation(
        session,
        channel=channel,
        target=target,
        positions=positions,
        operator_id=user.id,
        reason=payload.reason,
        ip=get_client_ip(request),
    )

    return DirectorLiquidateResponse(
        ok=True,
        channel_id=outcome.channel_id,
        user_id=outcome.user_id,
        closed_count=outcome.closed_count,
        total_pnl=outcome.total_pnl,
        balance_after=outcome.balance_after,
        action_code=outcome.action_code,
        action_label=outcome.action_label,
        unlocked=[],
    )


# ===========================================================================
# 5. 修改玩家资金
# ===========================================================================
@router.post(
    "/balance",
    response_model=DirectorBalanceResponse,
    summary="修改玩家资金（敏感：需二次验证）",
    description=(
        "给指定玩家在本**频道钱包**加钱 / 扣钱（amount 正为加、负为减）。"
        "需要在 body 里再传一次登录密码（confirm_password）。"
        "★ 改的是 `channel_accounts.balance`（本频道钱包），不是大厅余额（A209）。"
    ),
)
async def adjust_balance(
    payload: DirectorBalanceRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorBalanceResponse:
    """导演改资金（设计文档 13.1）。

    ★ 二次验证：这是最直接的「改钱」操作。

    ★★ 改的是**本频道钱包**（`channel_accounts`），不是大厅余额（A209 拍板）：
      导演端的每一个动作都是频道域的 —— 事件、插针、强平、踢人都在某个频道里，
      “改资金”自然也不例外。旧实现改大厅余额，导致导演在频道里加钱时
      **频道页看不到任何变化**（钱进了大厅），而响应与日志又都报大厅的数。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    await _verify_sensitive_password(user, payload.confirm_password, action="balance")
    await _require_channel_member(session, channel.id, payload.user_id)

    target = await _get_user_or_404(session, payload.user_id)

    if payload.amount == 0:
        raise AppException(
            "变动金额不能为 0",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # ★★ 先 ensure 再读/写：老成员可能没有钱包行（见 _ensure_channel_wallet 的说明）。
    #    ⚠️ 顺序很重要 —— 写在读余额之后就晚了（读会先报 409）。
    await _ensure_channel_wallet(session, target.id, channel)

    balance_before = await get_wallet_balance(session, target, channel.id)
    # ★★ 改的是**频道钱包**，不是大厅（A209 拍板：导演端所有动作都是频道域）
    #
    #   旧实现 `target.balance = money(balance_before + payload.amount)`：
    #     · 直接改 `users.balance`（**大厅**）→ 导演在频道里给玩家加钱，
    #       频道页**看不到任何变化**（钱进了大厅）；
    #     · 而响应、两条日志、成就入参、WS 推送又都报大厅的数 —— 
    #       界面上处处都是“合法但与本次操作无关”的数字。
    #   与强平 / 插针那批（A204 / A206）是同一类「余额不属本域」。
    #
    #   ⚠️ 下面所有需要余额的地方都用 add_balance 的**返回值**，
    #      不再读 target.balance —— 频道域下那是 Mode A 的钱。
    balance_after = await add_wallet_balance(
        session, target, payload.amount, channel_id=channel.id
    )

    # 审计日志（audit_logs）+ 导演日志（director_logs）都写：
    #   前者是「玩家资产变动流水」，后者是「哪个导演干的」。
    #   两条日志职责不同，排查时往往需要对照着看。
    session.add(
        AuditLog(
            user_id=target.id,
            action="director_balance",
            detail={
                "channel_id": channel.id,
                "director_id": user.id,
                "amount": float(payload.amount),
                "balance_before": float(balance_before),
                "balance_after": float(balance_after),
                "reason": payload.reason,
            },
        )
    )
    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="balance",
        detail={
            "user_id": target.id,
            "username": target.username,
            "amount": float(payload.amount),
            "balance_before": float(balance_before),
            "balance_after": float(balance_after),
            "reason": payload.reason,
        },
        ip=get_client_ip(request),
    )

    # ★ 资金变动可能解锁余额类成就（负翁 / 双倍快乐 / 从零开始的异世界生活）
    #   ★ 余额用**频道钱包**：成就条件讨论的是玩家在本频道的处境
    #     （与强平 / 插针两条路径同一口径）。
    await safe_check_achievements(
        session,
        target,
        EVENT_BALANCE,
        {
            "balance": balance_after,
            "delta": payload.amount,
            "channel_id": channel.id,
        },
    )

    await session.flush()
    await session.commit()

    try:
        # ★ 推的是**频道钱包**余额 + 域标记
        #   （`notify_player_update` 没有 channel_id 参数，域走 extra 载荷）
        await notify_player_update(
            target.id,
            balance=balance_after,
            extra={"channel_id": channel.id},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("资金变动通知失败（忽略）: %s", exc)

    logger.info(
        "导演 %s 调整玩家 %s 资金（频道 %s）：%s → %s（%+.4f，%s）",
        user.id,
        target.id,
        channel.id,
        balance_before,
        balance_after,
        payload.amount,
        payload.reason,
    )

    return DirectorBalanceResponse(
        ok=True,
        channel_id=channel.id,
        user_id=target.id,
        amount=money(payload.amount),
        balance_before=balance_before,
        balance_after=money(balance_after),
        message=f"资金已调整 {float(payload.amount):+.4f}",
    )


# ===========================================================================
# 6. 广播公告
# ===========================================================================
@router.post(
    "/announce",
    response_model=DirectorActionResponse,
    summary="广播公告",
    description=(
        "向频道内所有连接推送一条公告（type=announcement），"
        "**并写入新闻表** —— 玩家端刷新/重进频道后仍能从 "
        "`GET /api/channel/{id}/news` 拉到（P1-5）。"
    ),
)
async def announce(
    payload: DirectorAnnounceRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorActionResponse:
    """导演广播公告。

    ★★ 【P1-5 修复】本端点以前**只广播不落库**（docstring 甚至写着「无副作用」）。
      后果：接口返回 `delivered=1`，但 `/api/channel/{id}/news` 里没有这条，
      玩家端一旦重拉新闻列表（刷新/重进频道）公告就**消失**。
      现在广播与落库收敛到 `services.publish_announcement()`：
        · REST（本端点）与 WS（ws/director.py）两条路径行为一致；
        · 写库用 `kind='signal'`（公告必须被看到，见 models/news.py）；
        · `source='director'` 与前端 `pushNews({source:'director'})` 对齐。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)

    delivered, ts = await publish_announcement(
        session, channel_id=channel.id, content=payload.content
    )

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="announce",
        detail={"content": payload.content, "delivered": delivered, "news_ts": ts},
        ip=get_client_ip(request),
    )
    await session.commit()

    return DirectorActionResponse(
        ok=True,
        action="announce",
        channel_id=channel.id,
        detail={"content": payload.content, "delivered": delivered},
        message="公告已下发",
    )


# ===========================================================================
# 7~10. 频道状态切换
# ===========================================================================
async def _switch_status(
    *,
    session: DbSession,
    user: User,
    channel_id: int,
    target: ChannelStatus,
    action: str,
    request: Request,
    allowed_from: Sequence[ChannelStatus],
) -> DirectorChannelStateResponse:
    """状态切换的公共实现（start / pause / resume / end 共用）。

    :param allowed_from: 允许从哪些状态切过来（非法流转返回 400）

    状态流转（设计文档 11.4）：waiting → running → paused ⇄ running → ended
    """
    channel = await _require_channel_director(session, user, channel_id)

    current = channel.status
    if current not in allowed_from:
        raise AppException(
            f"当前状态是 {current.value}，不能执行「{DIRECTOR_ACTION_LABELS.get(action, action)}」",
            code=ErrorCode.CONFLICT,
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "current": current.value,
                "allowed_from": [item.value for item in allowed_from],
                "target": target.value,
            },
        )

    channel.status = target
    if target == ChannelStatus.ENDED:
        from app.services.position import now_utc

        channel.ended_at = now_utc()

    # 同步引擎注册表状态（tick 是否推进取决于它）
    if target == ChannelStatus.ENDED:
        channel_engine.set_channel_status(channel.id, target, drop_on_end=True)
    else:
        await channel_engine.ensure_engine(session, channel)
        channel_engine.set_channel_status(channel.id, target, drop_on_end=False)

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action=action,
        detail={
            "from": current.value,
            "to": target.value,
            "mode": channel.mode.value
            if hasattr(channel.mode, "value")
            else str(channel.mode),
        },
        ip=get_client_ip(request),
    )
    await session.commit()

    # 广播频道状态（前端据此启用/禁用下单按钮）
    delivered = await broadcast_channel_status(
        channel.id,
        target.value,
        detail={"can_trade": target == ChannelStatus.RUNNING},
    )

    logger.info(
        "导演 %s 将频道 %s 状态切换为 %s（%s）",
        user.id,
        channel.id,
        target.value,
        action,
    )

    entry = _entry_or_none(channel.id)
    return DirectorChannelStateResponse(
        ok=True,
        channel_id=channel.id,
        status=target,
        can_trade=target == ChannelStatus.RUNNING,
        engine_mode=entry.mode if entry is not None else None,
        online_count=len(manager.connections_in_channel(channel.id)),
        delivered=delivered,
        message=f"频道状态已切换为 {target.value}",
    )


@router.post(
    "/start",
    response_model=DirectorChannelStateResponse,
    summary="开始频道",
    description="waiting → running，开始后玩家才能交易（并开始推进行情）。",
)
async def start_channel(
    payload: DirectorChannelRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorChannelStateResponse:
    """开始频道（设计文档 11.4）。"""
    return await _switch_status(
        session=session,
        user=user,
        channel_id=payload.channel_id,
        target=ChannelStatus.RUNNING,
        action="start",
        request=request,
        allowed_from=(ChannelStatus.WAITING,),
    )


@router.post(
    "/pause",
    response_model=DirectorChannelStateResponse,
    summary="暂停频道",
    description="running → paused，暂停后玩家不能交易但持仓与行情保留。",
)
async def pause_channel(
    payload: DirectorChannelRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorChannelStateResponse:
    """暂停频道（设计文档 11.4）。"""
    return await _switch_status(
        session=session,
        user=user,
        channel_id=payload.channel_id,
        target=ChannelStatus.PAUSED,
        action="pause",
        request=request,
        allowed_from=(ChannelStatus.RUNNING,),
    )


@router.post(
    "/resume",
    response_model=DirectorChannelStateResponse,
    summary="恢复频道",
    description="paused → running，恢复交易与行情推进。",
)
async def resume_channel(
    payload: DirectorChannelRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorChannelStateResponse:
    """恢复频道（设计文档 11.4）。"""
    return await _switch_status(
        session=session,
        user=user,
        channel_id=payload.channel_id,
        target=ChannelStatus.RUNNING,
        action="resume",
        request=request,
        allowed_from=(ChannelStatus.PAUSED,),
    )


@router.post(
    "/end",
    response_model=DirectorChannelStateResponse,
    summary="结束频道",
    description="running / paused → ended。结束后玩家不能加入，行情引擎被回收。",
)
async def end_channel(
    payload: DirectorChannelRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorChannelStateResponse:
    """结束频道（设计文档 11.4）。"""
    return await _switch_status(
        session=session,
        user=user,
        channel_id=payload.channel_id,
        target=ChannelStatus.ENDED,
        action="end",
        request=request,
        allowed_from=(ChannelStatus.WAITING, ChannelStatus.RUNNING, ChannelStatus.PAUSED),
    )


# ===========================================================================
# 11. 踢出玩家
# ===========================================================================
@router.post(
    "/kick",
    response_model=DirectorKickResponse,
    summary="踢出玩家",
    description=(
        "断开该玩家的 WebSocket 连接并删除其频道成员记录。"
        "默认同时平掉他在本频道的持仓（否则会留下无人管理的「幽灵仓位」）。"
    ),
)
async def kick_player(
    payload: DirectorKickRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorKickResponse:
    """踢人（设计文档 12.1 / 13）。

    顺序很重要：**先平仓 → 再删成员记录 → 最后断开连接**。
    若先断开连接，玩家的客户端已经收不到后续通知；
    若先删成员记录，平仓后的余额变动就没有地方解释了。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)
    member = await _require_channel_member(session, channel.id, payload.user_id)
    target = await _get_user_or_404(session, payload.user_id)

    # ---- 平仓（可选）----
    closed_count = 0
    balance_after: Optional[Decimal] = None
    if payload.close_positions:
        positions = await _channel_positions(session, channel.id, payload.user_id)
        # ★★ 平仓前先确保有钱包行（否则平仓会直接报 409）：
        #   `close_position` 会把「盈亏 − 手续费 + 释放保证金」写回
        #   `add_balance(channel_id=position.channel_id)`，
        #   而钱包不存在时 wallet 会抛 CHANNEL_ACCOUNT_NOT_FOUND —— 
        #   于是“踢人并平仓”对一个**老持仓**（频道钱包表建表前就有的仓）
        #   会直接失败，导演会看到 409 而不知道为何。
        #   ⚠️ 只在**真的要平仓**（即钱会流动）时才补建 ——
        #      否则“踢出一个从未在本频道交易过的老成员”会凭空给他一个钱包，
        #      而那是谁都没要求的副作用。
        if positions:
            await _ensure_channel_wallet(session, target.id, channel)
        for position in sort_by_loss_desc(positions):
            if not position.is_open:
                continue
            # 用 manual 而不是 liquidated：
            # 「爆仓/导演强平」在结算单里是 liquidated；被踢出时的平仓属于
            # 「正常平仓」，写 liquidated 会把玩家的爆仓次数统计弄脏，
            # 连带把「第一滴血」这类爆仓成就刷出来。
            await close_position(session, target, position, reason="manual")
            closed_count += 1
        # ★ 平仓后的余额 = **频道钱包**（不是 target.balance = 大厅的钱）
        #   钱确实回到了频道钱包（close_position 按 position.channel_id 写入），
        #   旧实现却上报大厅的数 —— 导演看到的“平仓后余额”与真实去向对不上。
        balance_after = await _channel_wallet_balance(session, target, channel.id)

    # ---- 2. 删除成员记录 ----
    await session.delete(member)

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="kick",
        detail={
            "user_id": target.id,
            "username": target.username,
            "reason": payload.reason,
            "close_positions": payload.close_positions,
            "closed_count": closed_count,
        },
        ip=get_client_ip(request),
    )
    await session.flush()
    await session.commit()

    # ---- 3. 断开 WebSocket ----
    disconnected = 0
    try:
        disconnected = await manager.kick_user(channel.id, target.id, reason=payload.reason)
    except Exception as exc:  # noqa: BLE001 - 连接层的失败不该让踢人回滚
        logger.warning("踢人时断开连接失败 user=%s channel=%s: %s", target.id, channel.id, exc)

    # 通知该玩家（若还有其它频道的连接）与导演
    try:
        # ★ 余额用**频道钱包**，并带上域标记：
        #   · 旧实现报 `target.balance`（大厅）—— 玩家被踢出频道时看到的是
        #     大厅的钱，而他在本频道的钱（存档保留，D4）根本没显示；
        #   · “没有钱包行”= 他在本频道没有资金（老成员从未走过钱包路径），
        #     此时报 0 比拿大厅的数充数更真实。
        #     ⚠️ 不要回退成 `target.balance` —— 那正是 A209 要修的那个 bug。
        wallet = await get_channel_account(session, target.id, channel.id)
        wallet_balance = (
            money(wallet.balance) if wallet is not None else Decimal("0")
        )
        await notify_player_update(
            target.id,
            balance=wallet_balance,
            extra={
                "channel_id": channel.id,
                "kicked_from_channel": channel.id,
                "reason": payload.reason,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("踢人通知失败（忽略）: %s", exc)

    logger.warning(
        "导演 %s 将玩家 %s 踢出频道 %s（平仓 %d 笔，平仓后频道余额 %s，断开 %d 条连接，原因：%s）",
        user.id,
        target.id,
        channel.id,
        closed_count,
        balance_after,
        disconnected,
        payload.reason,
    )

    return DirectorKickResponse(
        ok=True,
        channel_id=channel.id,
        user_id=target.id,
        disconnected=disconnected,
        closed_count=closed_count,
        balance_after=balance_after,
        message=f"已踢出玩家（平仓 {closed_count} 笔，断开 {disconnected} 条连接）",
    )


# ===========================================================================
# 12. 导演操作日志（排查用）
# ===========================================================================
@router.post(
    "/unlock/{symbol}",
    response_model=DirectorUnlockResponse,
    summary="手动解除熔断（本频道）",
    description=(
        "解除本频道内某品种的行情熔断（该品种因涨跌幅过大被自动暂停新开仓）。"
        "symbol 传 `*` 表示解除本频道全部锁定品种。"
        "⚠️ 只影响**本频道**；频道之间、频道与 Mode A 互不影响。"
    ),
)
async def unlock_symbol(
    symbol: str,
    payload: DirectorUnlockRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> DirectorUnlockResponse:
    """导演手动解除熔断（Q3 拍板：频道模式下导演可手动解除）。

    :raises PermissionDeniedError: 不是该频道导演
    :raises SymbolNotFoundError:   品种不存在（`*` 除外）

    ★ 为什么只能解自己频道的：
      `_require_channel_director` 已保证“你是这个频道的导演（或超管）”。
      频道行情是**独立的** —— 若允许带上任意 scope，导演 A 就能解掉
      导演 B 的熔断（甚至 Mode A 的），这是权限越界。

    ★ 为什么解除后不需要再广播 tick：
      tick 的 `locked` 字段每 500ms 就重新下发一次，前端最晚 500ms 后
      自然恢复；但**仍然要发一条 circuit_breaker 事件**，
      因为前端此时倒计时还在走，靠事件才能立刻解禁按钮（见 circuit_notify）。
    """
    channel = await _require_channel_director(session, user, payload.channel_id)

    # ---- 品种校验（`*` = 全部）----
    target = (symbol or "").strip().upper()
    if not target:
        raise AppException(
            "必须指定品种（用 * 表示全部）",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if target != "*" and target not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")

    scope = market_circuit.scope_of(channel.id)
    # ★ 解锁前先记录“解了哪些”，回给前端（本来没锁的不计入）
    locked_before = market_circuit.locked_map(scope)
    released = market_circuit.unlock(
        scope, None if target == "*" else [target]
    )

    # 立刻把变更写回 Redis（不等下一个 tick 的限频窗口）：
    # 否则刚解锁就重启，锁会因为 Redis 里还是旧值而“复活”。
    try:
        await market_circuit.persist_scopes([scope])
    except Exception as exc:  # noqa: BLE001 - 持久化失败不影响解锁本身
        logger.warning("解锁后持久化失败（内存已解锁）: %s", exc)

    if released:
        await circuit_notify.publish_release(
            released,
            scope=scope,
            channel_id=channel.id,
            reason="manual_director",
        )

    await _write_director_log(
        session,
        director_id=user.id,
        channel_id=channel.id,
        action="unlock_symbol",
        detail={
            "symbol": target,
            "released": released,
            # 解锁时还剩多少秒 —— 事后能看出“确实是提前解开的”，而不是自然到期
            "remaining_before": {s: locked_before[s] for s in released},
        },
        ip=get_client_ip(request),
    )
    await session.commit()

    return DirectorUnlockResponse(
        ok=True,
        channel_id=channel.id,
        symbol=target,
        released=released,
        remaining=market_circuit.locked_map(scope),
    )


@router.get(
    "/logs",
    response_model=DirectorLogsResponse,
    summary="导演操作日志",
    description="返回该频道最近的导演操作（按时间倒序），用于事后复盘「这一针是谁插的」。",
)
async def list_logs(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
    limit: int = 50,
) -> DirectorLogsResponse:
    """导演操作日志。"""
    channel = await _require_channel_director(session, user, channel_id)
    capped = max(1, min(int(limit), 200))

    rows = (
        await session.execute(
            select(DirectorLog)
            .where(DirectorLog.channel_id == channel.id)
            .order_by(DirectorLog.id.desc())
            .limit(capped)
        )
    ).scalars().all()

    return DirectorLogsResponse(
        channel_id=channel.id,
        logs=[
            DirectorLogOut(
                id=row.id,
                action=row.action,
                detail=row.detail,
                ip=row.ip,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=len(rows),
    )


# ===========================================================================
# 剧本库（一键加载剧情，2026-10-15）
# ===========================================================================
# 设计要点（为什么要做成「后台任务 + 轮询进度」）
# ------------------------------------------------------------------
#   · 剧本里有 delay_s（几十秒量级）。**同步等在请求里**会把 HTTP 挂死
#     （网关超时 + 界面卡住），而且没有任何办法中止 —— 拍摄时最怕这个。
#   · 因此 run 只负责启动，进度与中止各有一个接口：
#       GET  /script/status  → 进度（前端轮询画进度条）
#       POST /script/abort   → 中止（每一步之间检查标记）
#   · 动作实现**不在服务层**：`services/director_script.py` 只做存储/校验/时序，
#     动作由这里注入（见 _build_script_handlers）——
#     这样「导演点按钮」与「剧本自动跑」逐字调同一批服务函数，
#     不会出现两套口径（强平那一处已抽成 apply_force_liquidation 共享）。
def _script_out(entry: Dict[str, Any]) -> DirectorScriptOut:
    """把库里的剧本条目转成响应模型（步数与总时长在**这里**算，只算一次）。"""
    steps = entry.get("steps") or []
    return DirectorScriptOut(
        name=str(entry.get("name") or ""),
        description=str(entry.get("description") or ""),
        steps=steps,
        step_count=len(steps),
        total_delay_s=float(sum(float(s.get("delay_s") or 0) for s in steps)),
        created_at=entry.get("created_at"),
        updated_at=entry.get("updated_at"),
    )


async def _resolve_script_target(session: DbSession, channel: Channel, username: str) -> User:
    """按剧本里的 username 找到被强平的玩家。

    :param username: 精确用户名；`"auto"` = **自动选本频道浮亏最大的玩家**
    :raises AppException: 找不到人 / 频道里没有可强平的人

    ★ 为什么要有 auto：
      预置剧本不能写死某个玩家的账号（那是**环境相关**的：本地叫 friend，
      Railway 上叫别的）。auto 让剧本“指向那个亏得最惨的人”，
      在任何环境都能复现「朋友爆仓」的剧情。

    ★ auto 的判据是**浮亏最大**（不是余额最少）：
      余额最少的人可能没有持仓（拿什么爆仓？）；浮亏最大的人才是
      “剧情上正在被套住”的那个人。
    """
    if username != "auto":
        target = (
            await session.execute(select(User).where(User.username == username))
        ).scalars().first()
        if target is None:
            raise AppException(
                f"找不到玩家 {username!r}（剧本里的用户名写错了？）",
                code=ErrorCode.USER_NOT_FOUND,
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"username": username},
            )
        return target

    # ---- auto：统计本频道每个玩家的浮亏，取最亏的那个 ----
    #   用 JOIN 限定“本频道的成员”，避免把频道外的人算进来。
    rows = (
        await session.execute(
            select(Position)
            .join(
                ChannelMember,
                (ChannelMember.user_id == Position.user_id)
                & (ChannelMember.channel_id == channel.id),
            )
            .where(
                Position.channel_id == channel.id,
                Position.status == PositionStatus.OPEN,
            )
        )
    ).scalars().all()

    if not rows:
        raise AppException(
            "频道内没有可强平的持仓（auto 需要一个有持仓的玩家）",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"channel_id": channel.id},
        )

    loss_by_user: Dict[int, Decimal] = {}
    for position in rows:
        # ★ 用持仓所属域的价格算浮亏（position.channel_id）——
        #   频道仓必须用频道价，拿大厅价会算出一个与本次剧情无关的数。
        loss_by_user[position.user_id] = loss_by_user.get(position.user_id, Decimal("0")) + money(
            unrealized_pnl(position)
        )

    # 最亏 = 浮亏最小（负数最小）。若所有人都在赚，则取“赚得最少”的那个 ——
    # 仍然确定性、可复现（剧本要求的是可复现，而不是“必须亏”）。
    target_id = min(loss_by_user, key=lambda uid: loss_by_user[uid])
    target = await session.get(User, target_id)
    if target is None:  # pragma: no cover - 外键保证用户存在
        raise AppException(
            "自动选中的玩家已不存在",
            code=ErrorCode.USER_NOT_FOUND,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"user_id": target_id},
        )
    return target


def _build_script_handlers(
    *, channel_id: int, operator_id: int
) -> Dict[str, "director_script.ActionHandler"]:
    """构造「动作 → 实现」表（这里注入，服务层不 import api —— 见其文件头）。

    ⚠️ 每个 handler 都自己重新取一次 channel 与会话内对象：
       剧本可能跑几十秒，期间频道状态可能变了（被结束、引擎被重置）。
       用启动那一刻的快照会让后面的步骤作用在“已经不存在的东西”上。
    """

    async def _h_set_price(session: DbSession, index: int, step: Dict[str, Any]) -> Dict[str, Any]:
        channel = await _require_channel_by_id(session, channel_id)
        await channel_engine.ensure_engine(session, channel)
        symbol = str(step["symbol"])
        value = step["value"]
        await channel_engine.set_price(channel.id, symbol, value)
        engine = channel_engine.get_engine(channel.id)
        new_price = engine.prices[symbol] if engine else money(value)
        delivered = await channel_engine.broadcast_prices(channel.id, {symbol: new_price})
        await broadcast_price_set_safe(channel.id, symbol, new_price)
        await _write_director_log(
            session,
            director_id=operator_id,
            channel_id=channel.id,
            action="set_price",
            detail={
                "symbol": symbol,
                "new": float(new_price),
                # ★ 标明来源：复盘时能分清“这一针是导演手点的还是剧本跑的”
                "via_script": step.get("_script_name"),
                "step": index,
            },
            ip=None,
        )
        return {"symbol": symbol, "price": float(new_price), "delivered": delivered}

    async def _h_trigger_event(
        session: DbSession, index: int, step: Dict[str, Any]
    ) -> Dict[str, Any]:
        channel = await _require_channel_by_id(session, channel_id)
        await channel_engine.ensure_engine(session, channel)
        engine = channel_engine.get_engine(channel.id)
        symbols = step.get("symbols") or (list(engine.prices.keys()) if engine else [])
        magnitude = step.get("magnitude")
        event_type = str(step["event_type"])

        await channel_engine.trigger_event(channel.id, event_type, symbols, magnitude)

        ts = now_ms()
        actual = Decimal(str(magnitude)) if magnitude is not None else None
        label = EVENT_LABELS.get(event_type, event_type)
        description = f"{label}：影响 {len(symbols)} 个品种"

        delivered_events = await broadcast_event(
            event_type=event_type,
            symbols=list(symbols),
            magnitude=actual,
            description=description,
            ts=ts,
            channel_id=channel.id,
        )

        directions = {symbol: 1 for symbol in symbols}
        last_dirs = getattr(engine, "last_event_directions", None) or {}
        if last_dirs:
            directions = {symbol: last_dirs.get(symbol, 1) for symbol in symbols}
        news_items = generate_news(
            symbols=list(symbols), event_type=event_type, directions=directions, ts=ts
        )
        delivered_news = await broadcast_news(news_items, ts=ts, channel_id=channel.id)
        for item in news_items:
            session.add(
                News(
                    channel_id=channel.id,
                    content=str(item.get("content", "")),
                    symbol=item.get("symbol"),
                    source=item.get("source"),
                    kind=str(item.get("kind") or NEWS_KIND_SIGNAL),
                    ts=ts,
                )
            )
        await session.flush()
        await _write_director_log(
            session,
            director_id=operator_id,
            channel_id=channel.id,
            action="trigger_event",
            detail={
                "event_type": event_type,
                "label": label,
                "symbols": list(symbols),
                "magnitude": float(magnitude) if magnitude is not None else None,
                "news_count": len(news_items),
                "via_script": step.get("_script_name"),
                "step": index,
            },
            ip=None,
        )
        return {
            "event_type": event_type,
            "symbols": list(symbols),
            "delivered_events": delivered_events,
            "delivered_news": delivered_news,
        }

    async def _h_broadcast_news(
        session: DbSession, index: int, step: Dict[str, Any]
    ) -> Dict[str, Any]:
        channel = await _require_channel_by_id(session, channel_id)
        # ★ 复用公告服务：它同时做「广播 + 落库」，且只 flush 不 commit
        #   （提交由本 handler 结束时的 session_scope 负责）。
        delivered, ts = await publish_announcement(
            session, channel_id=channel.id, content=str(step["content"])
        )
        await _write_director_log(
            session,
            director_id=operator_id,
            channel_id=channel.id,
            action="announce",
            detail={"content": str(step["content"]), "via_script": step.get("_script_name")},
            ip=None,
        )
        return {"content": str(step["content"]), "delivered": delivered, "ts": ts}

    async def _h_force_liquidate(
        session: DbSession, index: int, step: Dict[str, Any]
    ) -> Dict[str, Any]:
        channel = await _require_channel_by_id(session, channel_id)
        target = await _resolve_script_target(session, channel, str(step["username"]))
        positions = await _channel_positions(session, channel.id, target.id)
        # ★★ 与导演强平端点**逐字同一个函数**（见 apply_force_liquidation 的说明）：
        #    强平口径（force=True、channel_id、手续费净额、广播字段）只有一处实现。
        outcome = await apply_force_liquidation(
            session,
            channel=channel,
            target=target,
            positions=positions,
            operator_id=operator_id,
            reason="script",
            ip=None,
        )
        return {
            "user_id": outcome.user_id,
            "username": target.username,
            "closed_count": outcome.closed_count,
            "total_pnl": float(outcome.total_pnl),
            "balance_after": float(outcome.balance_after),
        }

    return {
        "set_price": _h_set_price,
        "trigger_event": _h_trigger_event,
        "broadcast_news": _h_broadcast_news,
        "force_liquidate": _h_force_liquidate,
    }


async def _require_channel_by_id(session: DbSession, channel_id: int) -> Channel:
    """按 id 取频道（不存在就 404）。

    ⚠️ 与 `_require_channel_director` 的区别：本函数**不校验导演身份** ——
      剧本 handler 是在后台任务里跑的，那里没有 HTTP 用户上下文。
      权限在**启动剧本时**已经校验过一次（run 端点的 `_require_channel_director`）；
      这里再校验会拿不到东西（无人可校验），而且频道租约可能早就结束了。
      ⇒ 因此这里只保证“频道的存在性”。
    """
    channel = await session.get(Channel, int(channel_id))
    if channel is None:
        raise ChannelNotFoundError(f"频道 {channel_id} 不存在", detail={"channel_id": channel_id})
    return channel


@router.post(
    "/script/save",
    response_model=DirectorScriptSaveResponse,
    summary="保存剧本（新增或覆盖同名）",
    description=(
        "把一个「剧情步骤序列」存进频道，之后可一键运行。同名剧本**覆盖**。\n\n"
        "动作白名单：`set_price` / `trigger_event` / `broadcast_news` / `force_liquidate`。\n"
        "每步都带 `delay_s`（本步执行前等待多少秒）。\n\n"
        "★ 校验在服务层统一做（品种/事件类型/幅度上限/总时长上限），"
        "保存时就校验 —— 否则脏剧本会在**拍摄现场**才炸。"
    ),
)
async def save_script(
    payload: DirectorScriptSaveRequest,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptSaveResponse:
    """保存剧本。"""
    channel = await _require_channel_director(session, user, payload.channel_id)
    entry = director_script.save_script(
        channel,
        name=payload.name,
        description=payload.description,
        steps=payload.steps,
    )
    await session.commit()
    return DirectorScriptSaveResponse(
        ok=True,
        channel_id=channel.id,
        script=_script_out(entry),
        message="已保存（同名剧本已覆盖）",
    )


@router.get(
    "/script/list",
    response_model=DirectorScriptListResponse,
    summary="剧本列表",
    description="返回该频道已保存的全部剧本（按名字升序）。不带步骤的执行状态。",
)
async def list_scripts(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptListResponse:
    """列出剧本。"""
    channel = await _require_channel_director(session, user, channel_id)
    items = director_script.list_scripts(channel)
    return DirectorScriptListResponse(
        ok=True,
        channel_id=channel.id,
        scripts=[_script_out(item) for item in items],
        count=len(items),
    )


@router.post(
    "/script/run",
    response_model=DirectorScriptRunResponse,
    summary="运行剧本（后台执行）",
    description=(
        "按步骤顺序执行剧本，**立即返回**（不阻塞请求）。\n\n"
        "· 进度用 `GET /api/director/script/status?channel_id=X` 轮询；\n"
        "· 中止用 `POST /api/director/script/abort`；\n"
        "· 同一步失败**不会**中断整段剧情（失败记进结果，照常跑后面的）；\n"
        "· 同一频道同时只允许一个剧本在跑。"
    ),
)
async def run_script(
    payload: DirectorScriptRunRequest,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptRunResponse:
    """启动剧本（后台任务）。"""
    channel = await _require_channel_director(session, user, payload.channel_id)
    entry = director_script.get_script(channel, payload.script_name)
    if entry is None:
        raise AppException(
            f"剧本 {payload.script_name!r} 不存在",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"channel_id": channel.id, "script_name": payload.script_name},
        )

    # ★ 把剧本名写进每一步的副本（不改库里的值）：写导演日志时能标明来源。
    #   `dict(step)` 浅拷贝即可 —— 下面只加一个字符串键，不改嵌套结构。
    steps = [dict(step, _script_name=entry.get("name")) for step in (entry.get("steps") or [])]
    script_copy = {**entry, "steps": steps}

    handlers = _build_script_handlers(channel_id=channel.id, operator_id=user.id)
    state = director_script.start_script_run(
        channel.id,
        script_copy,
        handlers=handlers,
        session_factory=session_scope,
    )
    return DirectorScriptRunResponse(
        ok=True,
        channel_id=channel.id,
        script_name=state.script_name,
        status=state.status,
        total_steps=state.total_steps,
        message=f"已启动，共 {state.total_steps} 步（用 /script/status 查看进度）",
    )


@router.get(
    "/script/status",
    response_model=DirectorScriptStatusResponse,
    summary="剧本运行进度",
    description="返回当前剧本的执行进度（未跑过时 `running=false` 且 `state=null`）。",
)
async def script_status(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptStatusResponse:
    """查询进度。"""
    channel = await _require_channel_director(session, user, channel_id)
    state = director_script.get_run_state(channel.id)
    return DirectorScriptStatusResponse(
        ok=True,
        channel_id=channel.id,
        running=bool(state is not None and state.is_running),
        state=state.as_payload() if state is not None else None,
    )


@router.post(
    "/script/abort",
    response_model=DirectorScriptStatusResponse,
    summary="中止正在运行的剧本",
    description=(
        "请求中止当前剧本。\n\n"
        "★ 中止是**协作式**的：执行器在每一步之间检查标记，"
        "因此最迟在当前步的等待结束（≤0.5 秒）时生效；"
        "**已经执行过的步骤不会回滚**（剧本是逐步施加，不是事务）。"
    ),
)
async def abort_script(
    payload: DirectorScriptDeleteRequest,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptStatusResponse:
    """中止剧本。"""
    channel = await _require_channel_director(session, user, payload.channel_id)
    state = director_script.get_run_state(channel.id)
    if state is not None and state.is_running:
        state.abort_requested = True
        logger.info("导演 %s 请求中止剧本 channel=%s script=%s", user.id, channel.id, state.script_name)
    return DirectorScriptStatusResponse(
        ok=True,
        channel_id=channel.id,
        running=bool(state is not None and state.is_running),
        state=state.as_payload() if state is not None else None,
    )


@router.delete(
    "/script/{name}",
    response_model=DirectorScriptDeleteResponse,
    summary="删除剧本",
    description=(
        "删除指定名字的剧本。\n\n"
        "★ 名字不存在时返回 `deleted: false` 而**不是错误**："
        "删除是幂等的（两个标签页同时删同一个剧本是正常操作）。\n"
        "★ `channel_id` 在**请求体**里（与本项目其它导演接口同一约定）。"
    ),
)
async def delete_script(
    name: str,
    payload: DirectorScriptDeleteRequest,
    user: CurrentUser,
    session: DbSession,
) -> DirectorScriptDeleteResponse:
    """删除剧本。"""
    channel = await _require_channel_director(session, user, payload.channel_id)
    deleted = director_script.delete_script(channel, name)
    await session.commit()
    remaining = len(director_script.list_scripts(channel))
    return DirectorScriptDeleteResponse(
        ok=True,
        channel_id=channel.id,
        name=name,
        deleted=deleted,
        remaining=remaining,
    )



__all__ = ["router"]

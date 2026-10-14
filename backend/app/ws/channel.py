# 文件路径: backend/app/ws/channel.py
# 用途: 广播频道（Mode B / C）玩家端 WebSocket —— /ws/channel/{channel_id}
#
# 连接方式（设计文档 15.1）
# ------------------------------------------------------------------
#   ws://host/ws/channel/{channel_id}?token={jwt}
#
# 与 /ws/game 的差别
# ------------------------------------------------------------------
#   /ws/game          Mode A 全局：所有人共享一个行情，无需成员校验
#   /ws/channel/{id}  Mode B/C  ：**必须校验频道成员身份**（越权就会看到别人的频道）
#                     广播范围也只限该频道内的连接
#
# 断线处理（设计文档 11.6，★ 语义已按 A122 修订）
# ------------------------------------------------------------------
#   文档原文：「断线小于三十秒时自动重连恢复状态；断线大于三十秒时冻结资金、
#              禁止交易；重连成功后解冻资金，同步最新行情。」
#   ★★【A122】其中「**禁止交易**」这一条**已被取消**：
#     断线是会话状态（切标签页/合盖/WiFi 抖动都会触发），不该让玩家损失交易机会；
#     现在 frozen 只影响推送与界面提示，真正的交易门槛是 banned（运营封禁）。
#   实现方式：
#     · 断线本身不动数据库（避免每次手机切后台都写库）
#     · 由 ws/manager.sweep_offline_presence() 定期巡检（默认 15s）置位：
#         离线 > WS_OFFLINE_FREEZE_S(30) 秒 → users.frozen = True
#     · **连接一建立**就清除（manager.thaw_on_connect，不等巡检）——
#       这是修「重连后还要等最长 15 秒」的关键；巡检查只是兼底。
#     · 重连时本端点会重发一份「状态快照」（行情 + 余额 + 持仓），对应文档的
#       「恢复状态、同步最新行情」

from __future__ import annotations

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.base import ChannelMemberRole, ChannelStatus, PositionStatus
from app.models.channel import ChannelMember
from app.models.position import Position
from app.schemas.ws import WsMessageType, build_message, now_ms
from app.services import channel_engine, market, market_circuit
from app.services.broadcast import to_jsonable
# ★ 频道钱包：频道 WS 首帧的 player_update 必须发**频道**余额（见下方说明）
from app.services.wallet import ensure_channel_account, get_balance, get_channel_account
from app.ws.deps import (
    WsDb,
    authenticate_ws,
    channel_is_trading,
    channel_summary,
    member_role_value,
    require_channel_access,
    require_db_available,
)
from app.ws.game import _receive_loop
from app.ws.manager import manager

logger = logging.getLogger(__name__)

settings = get_settings()

router = APIRouter(tags=["WebSocket"])


def channel_path(prefix: str = "/ws") -> str:
    """完整路径模板（供 main.py 与测试引用）。"""
    return f"{prefix}/channel/{{channel_id}}"


@router.websocket("/ws/channel/{channel_id}")
async def channel_ws(
    websocket: WebSocket,
    session: WsDb,
    channel_id: int,
    token: str | None = Query(default=None, description="JWT 访问令牌"),
) -> None:
    """频道玩家端：行情、事件、公告、自己的强平通知，以及自己的持仓快照。"""
    # ---- 1. 依赖与鉴权 ----
    if not await require_db_available(websocket):
        return

    user = await authenticate_ws(websocket, token, session)
    if user is None:
        return

    # ---- 1.5 立刻清除断线标记（【A122】不等 15 秒巡检）----
    #   ★ 这一步是修「重连后前端一直显示断线冻结」的关键之一：
    #     旧实现在巡检里才解冻，最长要等一个巡检周期（15s）。
    await manager.thaw_on_connect(session, user)

    # ---- 2. 成员身份校验（导演本人 / 超级导演 / 已加入的成员）----
    channel = await require_channel_access(websocket, session, user, channel_id)
    if channel is None:
        return

    # 取成员记录（导演不在 channel_members 里，此时为 None）
    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel_id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()

    # ---- 3. 建连 ----
    conn = await manager.connect(channel_id, user.id, websocket)
    logger.info(
        "用户 %s 进入频道 %s（role=%s，交易权限=%s，在线 %s 人）",
        user.id,
        channel_id,
        member_role_value(member),
        channel_is_trading(channel),
        manager.stats()["connections"],
    )

    # 有新人进来 → 只通知**该频道导演**（玩家之间不需要互相看到在线人数变动）。
    # 为什么不是广播给所有人：每来一个人就给所有人推一条 player_update，
    # 会把玩家的消息流弄得很脏，而且玩家端并不需要这个信息；
    # 导演控制台的「在线玩家」列表才是真正的消费方。
    await _notify_director(channel, channel_id, user.id)

    try:
        # ---- 4. 就绪 + 频道状态 + 行情快照 + 自己的持仓 ----
        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.CONNECTED,
                {
                    "user_id": user.id,
                    "username": user.username,
                    "role": getattr(user.role, "value", str(user.role)),
                    "channel": channel_summary(channel),
                    "member_role": member_role_value(member),
                    "can_trade": channel_is_trading(channel)
                    and (member is None or member.role == ChannelMemberRole.TRADER),
                    "server_time_ms": now_ms(),
                    "heartbeat_interval_s": int(settings.WS_HEARTBEAT_INTERVAL_S),
                },
                channel_id=channel_id,
            ),
        )

        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.CHANNEL_STATUS,
                {
                    "status": channel.status.value
                    if isinstance(channel.status, ChannelStatus)
                    else str(channel.status),
                    "can_trade": channel_is_trading(channel),
                },
                channel_id=channel_id,
            ),
        )

        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.SNAPSHOT,
                {
                    # ★ 用**本频道口径**的行情（Mode B/C 每个频道一套价），
                    #   不能读全局 get_all_prices() —— 那会把 Mode A 的行情推给频道玩家。
                    "prices": to_jsonable(market.get_all_prices(channel_id)),
                    "event_tag": None,
                    # ★ 分数系统改造：首屏也要带分数，否则刚连上的一瞬
                    #   前端会把「均分」显示成开局值（要等下一帧才纠正）。
                    #   同样必须取**本频道引擎**的分数（频道各自考试）。
                    "averages": _channel_averages_as_json(channel_id),
                    # ★ 行情熔断：首屏带**本频道自己**的锁定状态（频道各自熔断）。
                    #   不给的话，已熔断时刷新页面会先看到 500ms 的可点按钮。
                    "locked": market_circuit.locked_map(
                        market_circuit.scope_of(channel_id)
                    ),
                },
                channel_id=channel_id,
            ),
        )

        positions = await _open_positions_snapshot(session, user.id, channel_id)

        # ★★ 确保频道钱包存在（幂等）—— 这是本轮修「WS 卡死」的根位置。
        #
        #   问题描述：
        #     旧实现直接调 `get_balance(...)`，而它在钱包缺失时会抛
        #     `CHANNEL_ACCOUNT_NOT_FOUND`（409）。
        #     本函数外层的 `except Exception` 会把这个异常**吞掉并断开连接** ——
        #     于是客户端在收到 connected / channel_status / snapshot 之后，
        #     **永远等不到 player_update**（表现为测试卡在 `receive_json()`），
        #     而玩家侧看到的是“进了频道但余额是空的、随后连接就掉了”。
        #
        #   ★ 谁会没有钱包？（不是假设，是部署后的真实情况）
        #     `channel_accounts` 是「频道资金独立」改造新加的表。
        #     改造**之前**就已在频道里的成员，库里**没有**他们的钱包行。
        #     清库脚本刻意不删 channel_members（成员关系不是交易数据），
        #     所以这些人一直存在 —— 而他们一连频道就会踩到上面那条。
        #
        #   ★ 为什么在这里“补建”而不是让 get_balance 自动建：
        #      `get_balance` 是**纯读**函数，在里面凭空造钱是危险的（见 wallet.py 的说明）。
        #      而“连接频道”本身就是一个**确立会话状态**的动作 ——
        #      与 `api/channel.join_channel` 完全一致（那个接口也是调 ensure_channel_account）。
        #      因此这里调同一个函数：拿到本频道自己的 `initial_fund`，且**绝不覆盖已存在的余额**（D4）。
        #      ⚠️ 只在缺失时才写，正常路径（已有钱包）零额外写入。
        if await get_channel_account(session, user.id, channel_id) is None:
            await ensure_channel_account(
                session,
                user.id,
                channel_id,
                # 用频道自己的初始资金（导演可改），而不是系统默认 10 万
                initial_fund=channel.initial_fund,
            )
            # ★ ws 的 session 不自动提交（ws_db() 只提供会话）；
            #   这里必须显式提交，否则连接一断开这次补建就回滚了。
            await session.commit()
            logger.info(
                "为旧成员补建频道钱包 user=%s channel=%s initial_fund=%s",
                user.id,
                channel_id,
                channel.initial_fund,
            )

        # ★★ 余额用**频道钱包**（频道资金独立）：
        #   这是 CONNECT 时发给前端的**首帧 player_update**，
        #   前端用它初始化顶栏/侧边栏的余额显示。
        #   旧实现揠的是 `users.balance`（大厅的钱）——
        #   于是玩家一进频道就看到大厅的余额，而在频道里下完单后余额又突然变成
        #   频道钱包的数（下一个 player_update 来自交易路径）——
        #   “数字自己跳了一下”这类现象最难排查，根因就在这里。
        channel_balance = await get_balance(session, user, channel_id)
        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.PLAYER_UPDATE,
                {
                    "user_id": user.id,
                    "balance": to_jsonable(channel_balance),
                    # ★ 告诉前端这个余额属于哪个钱包（前端据此决定往哪个 store 写）
                    "channel_id": channel_id,
                    "positions": positions,
                },
                channel_id=channel_id,
            ),
        )

        # ---- 5. 接收循环（与 Mode A 共用，避免两套逻辑不一致）----
        await _receive_loop(websocket, user.id, channel_id)

    except WebSocketDisconnect:
        logger.debug("用户 %s 断开频道 %s", user.id, channel_id)
    except Exception as exc:  # noqa: BLE001 - 单连接异常不影响其它连接
        logger.exception("频道连接异常 user=%s channel=%s: %s", user.id, channel_id, exc)
    finally:
        await manager.disconnect_connection(conn, reason="玩家断开")
        # 有人离开 → 同样只通知导演（此时已从连接表移除，人数是准的）
        await _notify_director(channel, channel_id, user.id)


async def _notify_director(channel: object, channel_id: int, actor_user_id: int) -> None:
    """把最新的在线玩家列表推给该频道的导演（若导演在线）。

    :param channel: 频道对象（读 director_id）
    :param actor_user_id: 触发本次变化的用户

    ⚠️ 两个必须排除的情况（都是实现时踩到的）：
      1) 变化者**就是导演本人** → 跳过。否则导演自己连进来（或退出）时，
         通知会先于 connected 消息到达，客户端第一帧就拿到 player_update，
         前端状态机会乱掉（真实触发过：测试报 assert 'player_update' == 'connected'）。
      2) 无 director_id → 跳过。
    """
    director_id = getattr(channel, "director_id", None)
    if director_id is None:
        return
    if int(director_id) == int(actor_user_id):
        return  # 导演自己的进出无需再通知他自己
    try:
        from app.ws.director import notify_director_players

        await notify_director_players(channel_id, int(director_id))
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响玩家本人的连接
        logger.debug("通知导演在线名单失败（忽略）uid=%s ch=%s: %s", actor_user_id, channel_id, exc)


def _channel_averages_as_json(channel_id: int) -> Dict[str, float]:
    """本频道引擎的当前分数（均分/总分）—— JSON 版，供快照/广播使用。

    引擎不存在（频道未开始 / 已结束）时返回空字典：
    **不编造**、不擦用全局值 —— 前端拿到空字典会保留上一次已知的分数，
    这比“把 Mode A 的均分安到频道头上”诚实得多。
    """
    engine = channel_engine.get_engine(channel_id)
    if engine is None:
        return {}
    return engine.snapshot_quantities_as_float()


async def _open_positions_snapshot(session: AsyncSession, user_id: int, channel_id: int) -> List[Dict[str, Any]]:
    """该用户在**本频道**的未平仓持仓（重连后恢复界面用）。

    只取自己 + 只取本频道：
      · 自己的：不泄露他人持仓（设计文档 11.7：不能看他人持仓）
      · 本频道的：频道的账户是独立的（文字版 4.4）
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

    # ★ 频道口径行情：与页面上的报价、与盈亏计算保持同一个价格源
    prices = market.get_all_prices(channel_id)
    snapshot: List[Dict[str, Any]] = []
    for position in rows:
        current = prices.get(position.symbol, position.entry_price)
        snapshot.append(
            {
                "id": position.id,
                "symbol": position.symbol,
                "side": getattr(position.side, "value", str(position.side)),
                "quantity": to_jsonable(position.quantity),
                "entry_price": to_jsonable(position.entry_price),
                "leverage": position.leverage,
                "margin": to_jsonable(position.margin),
                "current_price": to_jsonable(current),
                "unrealized_pnl": to_jsonable(position.unrealized_pnl(current)),
            }
        )
    return snapshot


__all__ = [
    "router",
    "channel_ws",
    "channel_path",
    "_open_positions_snapshot",
    "_channel_averages_as_json",
    "_notify_director",
]

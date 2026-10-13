# 文件路径: backend/app/ws/director.py
# 用途: 导演控制台 WebSocket —— /ws/director/{channel_id}
#
# 连接方式（设计文档 15.1）
# ------------------------------------------------------------------
#   ws://host/ws/director/{channel_id}?token={jwt}
#
# 与 /api/director/* 的关系
# ------------------------------------------------------------------
#   导演的**控制指令**（改价、触发事件、强平、公告、暂停/开始/结束、踢人）
#   与交易一样，走 REST：需要严格参数校验、权限校验与统一错误码，且要能被重放排查。
#   WebSocket 这一侧负责三件事：
#     1) 实时回传**玩家状态变化**（谁连上了、谁断线了、谁在线）—— 控制台左侧玩家列表
#     2) 回传在线人数与频道状态变化 —— 控制台顶部的实时指标
#     3) 接收并执行**轻量**指令：ping、announce（公告）、players（拉列表）
#        ⚠️ announce 自 P1-5 起**会写 news 表**（不再是无副作用的）——
#           它与 REST `POST /api/director/announce` 走**同一个函数**
#           （services.publish_announcement），保证两条路径行为一致。
#   这样既满足「实时监控」的核心诉求，又不把有副作用的控制逻辑搬进 WS。
#
# 【为什么公告可以走 WS】
#   公告只是往频道里推一条文本，没有资金/状态副作用，参数校验只有一个「非空」。
#   而改价/强平会改动玩家资产，必须走 REST（可审计、可幂等、能被 curl 复现）。
#
# 【推给控制台什么】
#   player_update（有玩家上线/下线时的在线名单与人数）
#   channel_status（乐观地在 pause/start 等 REST 调用后被服务端广播，WS 侧也会同步一次）
#   error（对无效指令的明确回应，不关连接）

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.schemas.ws import WsMessageType, build_message, now_ms
from app.services.announcement import publish_announcement
from app.services.broadcast import to_jsonable
from app.ws.deps import (
    WsDb,
    authenticate_ws,
    channel_is_trading,
    channel_summary,
    require_db_available,
    require_director_access,
)
from app.ws.manager import manager

logger = logging.getLogger(__name__)

settings = get_settings()

router = APIRouter(tags=["WebSocket"])


def director_path(prefix: str = "/ws") -> str:
    """完整路径模板（供 main.py 与测试引用）。"""
    return f"{prefix}/director/{{channel_id}}"


def _players_payload(channel_id: int) -> Dict[str, Any]:
    """当前频道内的在线玩家（给导演控制台的玩家列表）。"""
    conns = manager.connections_in_channel(channel_id)
    return {
        "channel_id": channel_id,
        "count": len(conns),
        "players": [
            {
                "user_id": conn.user_id,
                "connected_at_ms": conn.connected_at_ms,
                "sent": conn.sent_count,
                "dropped": conn.dropped_count,
                "queue_size": conn.queue_size,
            }
            for conn in conns
        ],
        "total_connections": manager.stats()["connections"],
    }


@router.websocket("/ws/director/{channel_id}")
async def director_ws(
    websocket: WebSocket,
    session: WsDb,
    channel_id: int,
    token: str | None = Query(default=None, description="JWT 访问令牌"),
) -> None:
    """导演控制台通道：实时玩家状态 + 无副作用的轻量指令。"""
    # ---- 1. 依赖与鉴权 ----
    if not await require_db_available(websocket):
        return

    user = await authenticate_ws(websocket, token, session)
    if user is None:
        return

    # ---- 1.5 立刻清除断线标记（【A122】不等 15 秒巡检）----
    #   放在这里而不是建连之后：解冻需要写库，早一点提交早一点一致；
    #   而 /auth/me 与后台用户列表都读这个列，晚一拍就会显示“还在离线”。
    await manager.thaw_on_connect(session, user)

    # ---- 2. 导演权限校验（频道导演本人或超级导演）----
    channel = await require_director_access(websocket, session, user, channel_id)
    if channel is None:
        return

    # ---- 3. 建连（导演也占用一个连接槽，因此会自动出现在玩家列表里；
    #         前端据此把 director 单独标出来）----
    conn = await manager.connect(channel_id, user.id, websocket)
    logger.info("导演 %s 接入频道 %s 控制台", user.id, channel_id)

    try:
        # ---- 4. 就绪信息 ----
        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.CONNECTED,
                {
                    "user_id": user.id,
                    "username": user.username,
                    "role": getattr(user.role, "value", str(user.role)),
                    "is_director": True,
                    "channel": channel_summary(channel),
                    "can_trade": channel_is_trading(channel),
                    "server_time_ms": now_ms(),
                    "heartbeat_interval_s": int(settings.WS_HEARTBEAT_INTERVAL_S),
                },
                channel_id=channel_id,
            ),
        )

        # 首帧就把在线玩家列表给控制台（否则要等有人上下线才有数据）
        await manager.send_to(
            channel_id,
            user.id,
            build_message(
                WsMessageType.PLAYER_UPDATE,
                to_jsonable(_players_payload(channel_id)),
                channel_id=channel_id,
            ),
        )

        # ---- 5. 导演专属接收循环 ----
        # ★ 必须把 session 传进去：announce 要写 news 表（P1-5），
        #   而 `ws_db()` 的会话**从不自动提交**（见 ws/deps.py 与
        #   manager.thaw_on_connect 的说明）—— 不提交就会“日志说发了、库里没有”。
        await _director_receive_loop(websocket, user.id, channel_id, session)

    except WebSocketDisconnect:
        logger.debug("导演 %s 断开频道 %s 控制台", user.id, channel_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("导演连接异常 user=%s channel=%s: %s", user.id, channel_id, exc)
    finally:
        await manager.disconnect_connection(conn, reason="导演断开")


async def _director_receive_loop(
    websocket: WebSocket,
    user_id: int,
    channel_id: int,
    session: AsyncSession,
) -> None:
    """导演端的轻量指令循环。

    支持：
      · {"type":"ping"}                             → pong
      · {"type":"announce","data":{"content":"..."}} → 广播公告 + **落库**（P1-5）
      · {"type":"players"}                           → 主动拉取在线玩家列表
      · 其它类型                                      → error，并明确指向 REST 接口
        （把「有副作用的控制」挡在 WS 之外，见文件头说明）

    :param session: WS 会话（announce 落库用；本函数内部**显式 commit**）
    """
    while True:
        try:
            raw: Dict[str, Any] = await websocket.receive_json()
        except WebSocketDisconnect:
            raise
        except Exception as exc:  # noqa: BLE001
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.ERROR,
                    {"code": "BAD_MESSAGE", "message": f"消息必须是合法 JSON：{exc}"},
                    channel_id=channel_id,
                ),
            )
            continue

        msg_type = str((raw or {}).get("type") or "")
        data = (raw or {}).get("data") or {}

        if msg_type == "ping":
            await manager.send_to(
                channel_id,
                user_id,
                build_message(WsMessageType.PONG, {"server_time_ms": now_ms()}, channel_id=channel_id),
            )
            continue

        if msg_type == "players":
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.PLAYER_UPDATE,
                    to_jsonable(_players_payload(channel_id)),
                    channel_id=channel_id,
                ),
            )
            continue

        if msg_type == WsMessageType.ANNOUNCEMENT.value:
            content = str(data.get("content") or "").strip()
            if not content:
                await manager.send_to(
                    channel_id,
                    user_id,
                    build_message(
                        WsMessageType.ERROR,
                        {"code": "EMPTY_CONTENT", "message": "公告内容不能为空"},
                        channel_id=channel_id,
                    ),
                )
                continue
            # 广播 + 落库（与 REST 端点共用同一个函数，见 services/announcement.py）
            sent, _ts = await publish_announcement(
                session, channel_id=channel_id, content=content
            )
            # ★ 必须显式 commit：`ws_db()` 只在异常时回滚、**从不提交**
            #   （先例：manager.thaw_on_connect 的 docstring 记录了同一个坑）。
            #   不提交 → 广播照旧成功，但重启后公告从新闻列表里消失。
            await session.commit()
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.ANNOUNCEMENT,
                    {"content": content, "delivered": sent, "echo": True},
                    channel_id=channel_id,
                ),
            )
            continue

        # 有副作用的控制指令 → 明确指路 REST
        await manager.send_to(
            channel_id,
            user_id,
            build_message(
                WsMessageType.ERROR,
                {
                    "code": "USE_REST",
                    "message": (
                        f"控制指令 {msg_type!r} 请使用 REST 接口 "
                        "POST /api/director/*（改价 / 事件 / 强平 / 暂停 / 开始 / 结束 / 踢人）"
                    ),
                },
                channel_id=channel_id,
            ),
        )


async def notify_director_players(channel_id: int, director_id: int) -> int:
    """把最新在线玩家列表**单播给导演**（玩家上下线时由 channel 端点调用）。

    :return: 是否成功入队（导演未在线时为 0）

    为什么只给导演（而不是 broadcast 给全频道）：
      玩家端不需要「谁上线了」这个信息，每来一个人就给所有人推一条
      会把消息流弄脏；控制台的在线列表才是真正的消费方。
      精确单播也让测试可以确定性地断言消息顺序。
    """
    payload = to_jsonable(_players_payload(channel_id))
    message = build_message(WsMessageType.PLAYER_UPDATE, payload, channel_id=channel_id)
    return 1 if await manager.send_to(channel_id, director_id, message) else 0


async def notify_players_changed(channel_id: int) -> int:
    """把最新在线列表广播给该频道所有人（保留给「导演主动刷新」场景）。

    注意：**不**在玩家上下线时调用（原因见 notify_director_players）。
    """
    payload = to_jsonable(_players_payload(channel_id))
    message = build_message(WsMessageType.PLAYER_UPDATE, payload, channel_id=channel_id)
    return await manager.broadcast(channel_id, message)


__all__ = [
    "router",
    "director_ws",
    "director_path",
    "notify_director_players",
    "notify_players_changed",
]

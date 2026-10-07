# 文件路径: backend/app/ws/game.py
# 用途: Mode A（开放式沙盒）WebSocket 端点 —— /ws/game
#
# 连接方式（设计文档 15.1）
# ------------------------------------------------------------------
#   ws://host/ws/game?token={jwt}
#   浏览器 WebSocket 无法设置请求头，因此令牌走查询参数（也兼容 Authorization 头）。
#
# 玩家连接后自动加入「Mode A 全局频道」（channel_id = 0）：
#   · 收到 tick（每 500ms）→ 前端更新 K 线与持仓
#   · 收到 event / news  → 事件与新闻滚动条
#   · 收到 player_update → 自己的余额与持仓变化
#   · 收到 liquidation   → 只发给当事玩家的强平通知
#   · 收到 achievement   → 成就解锁 toast
#
# 本端点的原则
# ------------------------------------------------------------------
#   1) **只推不收交易指令**：下单仍然走 REST /api/trade/order。
#      原因：交易需要严格的参数校验、幂等与错误码（P4 规则等），
#      走 REST 时有 pydantic schema 与统一的 503/400 语义；
#      若在 WS 里再实现一遍，规则必然出现两份（本项目一直避免的事）。
#      客户端在 WS 里发 trade 会收到一条明确的 error 提示，指向 REST。
#   2) 收消息循环只处理轻量指令：ping / subscribe / unsubscribe。
#   3) 任何异常都只关闭当前连接，不影响别人。

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.config import get_settings
from app.schemas.ws import (
    DROPPABLE_TYPES,
    WS_CLOSE_NORMAL,
    WsMessageType,
    build_message,
    now_ms,
)
from app.services import market
from app.services.broadcast import to_jsonable
from app.ws.deps import (
    GLOBAL_CHANNEL_ID,
    WsDb,
    authenticate_ws,
    require_db_available,
)
from app.ws.manager import manager

logger = logging.getLogger(__name__)
settings = get_settings()

# 本模块的 router **不带** prefix：完整路径在这里写死为 /ws/game，
# 这样 main.py 只需 include_router(router)，路径与设计文档 15.1 完全一致。
# （若用 prefix 拼接，trailing slash 很容易变成 /ws/game/ 与文档不符。）
router = APIRouter(tags=["WebSocket"])


def game_path(prefix: str = "/ws") -> str:
    """返回本端点的完整路径（供 main.py 组装与测试引用）。"""
    return f"{prefix}/game"


# ===========================================================================
# 端点
# ===========================================================================
@router.websocket("/ws/game")
async def game_ws(
    websocket: WebSocket,
    session: WsDb,
    token: str | None = Query(default=None, description="JWT 访问令牌"),
) -> None:
    """Mode A 全局行情与个人通知通道。"""
    # ---- 1. 数据库不可用 → 1013（WebSocket 的意义就是推送私有数据，必须能鉴权）----
    if not await require_db_available(websocket):
        return

    # ---- 2. 鉴权（失败时本函数内部已 close，返回 None）----
    user = await authenticate_ws(websocket, token, session)
    if user is None:
        return

    # ---- 3. 建连并加入全局频道 ----
    conn = await manager.connect(GLOBAL_CHANNEL_ID, user.id, websocket)
    logger.info("玩家 %s 进入 Mode A 全局频道（连接数 %s）", user.id, manager.stats()["connections"])

    try:
        # ---- 4. 先发 connected，再发首屏快照 ----
        await manager.send_to(
            GLOBAL_CHANNEL_ID,
            user.id,
            build_message(
                WsMessageType.CONNECTED,
                {
                    "user_id": user.id,
                    "username": user.username,
                    "role": getattr(user.role, "value", str(user.role)),
                    "channel_id": GLOBAL_CHANNEL_ID,
                    "is_global": True,
                    # 客户端用它做倒计时/心跳对齐，避免依赖本地时钟
                    "server_time_ms": now_ms(),
                    "heartbeat_interval_s": int(settings.WS_HEARTBEAT_INTERVAL_S),
                },
                channel_id=GLOBAL_CHANNEL_ID,
            ),
        )

        # 首屏行情快照：不必等下一帧 tick（最多等 500ms，但弱网下体验差）
        # get_all_prices() 返回 {symbol: Decimal}，必须经 to_jsonable 才能塞进 JSON
        snapshot = to_jsonable(market.get_all_prices())
        await manager.send_to(
            GLOBAL_CHANNEL_ID,
            user.id,
            build_message(
                WsMessageType.SNAPSHOT,
                {"prices": snapshot, "event_tag": None},
                channel_id=GLOBAL_CHANNEL_ID,
            ),
        )

        # ---- 5. 接收循环（只处理轻量指令）----
        await _receive_loop(websocket, user.id, GLOBAL_CHANNEL_ID)

    except WebSocketDisconnect:
        # 客户端主动断开或网络中断：正常路径，不记为错误
        logger.debug("玩家 %s 断开 Mode A 连接", user.id)
    except Exception as exc:  # noqa: BLE001 - 单连接异常不影响其它连接
        logger.exception("Mode A 连接异常 user=%s: %s", user.id, exc)
    finally:
        # 必须用 disconnect_connection（而不是 disconnect(channel, user)）：
        # 若期间该用户已被「新连接顶替」，按 key 删除会误删新连接。
        await manager.disconnect_connection(conn, reason="玩家断开")


# ===========================================================================
# 接收循环（game / channel 共用，避免两处逻辑不一致）
# ===========================================================================
async def _receive_loop(websocket: WebSocket, user_id: int, channel_id: int) -> None:
    """处理客户端发来的轻量指令。

    支持：
      · {"type": "ping"}                     → 回 pong（前端心跳、保活）
      · {"type": "subscribe", "data": {...}} → 订阅确认（本端点默认已订阅全部）
      · {"type": "trade"}                    → 明确拒绝并指向 REST（见文件头说明）
      · 其它未知类型                          → 回一条 error，但**不**关闭连接
        （关连接会让客户端因为一个拼错的 type 反复重连，体验更糟）
    """
    while True:
        try:
            raw: Dict[str, Any] = await websocket.receive_json()
        except WebSocketDisconnect:
            raise
        except Exception as exc:  # noqa: BLE001 - 收到非 JSON 文本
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

        if msg_type == "ping":
            await manager.send_to(
                channel_id,
                user_id,
                build_message(WsMessageType.PONG, {"server_time_ms": now_ms()}, channel_id=channel_id),
            )
            continue

        if msg_type == "subscribe":
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.SUBSCRIBED,
                    {"channel_id": channel_id, "topics": ["tick", "event", "news", "liquidation", "player_update"]},
                    channel_id=channel_id,
                ),
            )
            continue

        if msg_type == WsMessageType.TRADE.value:
            # 明确指路：交易要走 REST（原因见文件头说明 1）
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.TRADE_RESULT,
                    {
                        "success": False,
                        "order_id": None,
                        "message": "交易请使用 REST 接口 POST /api/trade/order（WS 仅用于推送）",
                    },
                    channel_id=channel_id,
                ),
            )
            continue

        await manager.send_to(
            channel_id,
            user_id,
            build_message(
                WsMessageType.ERROR,
                {"code": "UNKNOWN_TYPE", "message": f"不支持的消息类型：{msg_type!r}"},
                channel_id=channel_id,
            ),
        )


__all__ = ["router", "game_ws", "game_path", "WS_CLOSE_NORMAL", "DROPPABLE_TYPES"]

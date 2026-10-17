# 文件路径: backend/app/ws/game.py
# 用途: Mode A（开放式沙盒）WebSocket 端点 —— /ws/game
#
# 连接方式（设计文档 15.1）
# ------------------------------------------------------------------
#   ws://host/ws/game?token={jwt}      ← 已登录玩家
#   ws://host/ws/game                  ← 匿名访客（**可选鉴权**）
#   浏览器 WebSocket 无法设置请求头，因此令牌走查询参数（也兼容 Authorization 头）。
#
# 【鉴权是可选的 — 匿名玩家也能玩 Mode A】
#   · 带令牌 → 公共消息（tick/snapshot/event/news）+ 自己的私有消息
#   · 不带令牌 → **只收公共消息**
#   私有消息的安全性不靠「拒绝匿名连接」，而靠**推送目标**：
#   强平/持仓/成就全走 `send_to_user(真实 user_id)` 单播，
#   而匿名连接用负数合成 ID（manager.connect），永远不可能被匹配。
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
from app.services import market, market_circuit
from app.services.broadcast import to_jsonable
from app.ws.deps import (
    GLOBAL_CHANNEL_ID,
    WsDb,
    optional_ws_auth,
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
    token: str | None = Query(default=None, description="JWT 访问令牌（可选：不带则匿名）"),
) -> None:
    """Mode A 全局行情与个人通知通道。

    鉴权是**可选**的（匿名访客也能看行情）：
      · 带令牌 → 已登录玩家：公共消息 + 自己的私有消息（持仓/强平/成就）
      · 不带令牌 → 匿名访客：**只收公共消息**（tick / snapshot / event / news）

    为什么允许匿名（而不是一律要求登录）：
      需求里匿名玩家要能玩 Mode A（看行情、玩沙盒），只是不上排行榜。
      若强制登录，游客连行情都看不到，页面就是个空壳。
      私有消息的安全性不靠「拒绝匿名连接」保证，而是靠**推送目标**：
      强平/持仓/成就都是用 `send_to_user(真实 user_id)` 单播的，
      而匿名连接用的是负数合成 ID（见 manager.connect），永远不会被匹配到。
    """
    # ---- 1. 数据库不可用 → 1013（即使匿名也需要 DB：初始化与鉴权都要）----
    if not await require_db_available(websocket):
        return

    # ---- 2. 可选鉴权（无令牌→匿名；令牌坏了→4001，连接已关闭）----
    identity = await optional_ws_auth(websocket, token, session)
    if identity is None:
        return

    user = identity.user
    is_anonymous = identity.is_anonymous

    # ---- 2.5 立刻清除断线标记（【A122】不等 15 秒巡检）----
    #   ★ 这一步是修「WS 已连上、前端却一直显示断线冻结」的关键之一。
    #     旧实现只在巡检里解冻，重连后最长要等一个巡检周期（15s）。
    #   匿名时 user 为 None → 方法内部直接返回（游客没有 users 记录）。
    await manager.thaw_on_connect(session, user)

    # ---- 3. 建连并加入全局频道 ----
    #   匿名时传 user_id=None：由 manager 分配唯一的负数合成 ID
    #   （多个游客共用同一个键会互相顶替，见 manager.connect 的说明）。
    conn = await manager.connect(
        GLOBAL_CHANNEL_ID,
        None if is_anonymous else user.id,  # type: ignore[union-attr]
        websocket,
        anonymous=is_anonymous,
    )
    if is_anonymous:
        logger.info(
            "匿名访客进入 Mode A 全局频道（合成 ID %s，连接数 %s）",
            conn.user_id,
            manager.stats()["connections"],
        )
    else:
        logger.info("玩家 %s 进入 Mode A 全局频道（连接数 %s）", user.id, manager.stats()["connections"])

    try:
        # ---- 4. 先发 connected，再发首屏快照 ----
        await manager.send_to(
            GLOBAL_CHANNEL_ID,
            conn.user_id,
            build_message(
                WsMessageType.CONNECTED,
                {
                    # 匿名时为 None（前端的 user_id 类型因此需要允许 null）
                    "user_id": None if is_anonymous else user.id,
                    "username": None if is_anonymous else user.username,
                    "role": "guest" if is_anonymous else getattr(user.role, "value", str(user.role)),
                    "channel_id": GLOBAL_CHANNEL_ID,
                    "is_global": True,
                    # 新增字段：前端据此显示「游客模式」提醒（不必自己解析 role）
                    "is_anonymous": is_anonymous,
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
        # ★ 分数系统改造：首屏同时给一份**当前分数**（均分/总分）。
        #   不给的话，刚连上的一瞬间界面会把「均分」显示成开局值，
        #   最长 500ms 后才被第一帧 tick 纠正 —— 玩家看到的是“分数闪一下又变了”。
        averages = to_jsonable(market.get_all_quantities())
        # ★ 行情熔断：首屏也带一份**当前锁定状态**。
        #   不给的话，在一个已熔断的品种上刷新页面，会看到按钮先是可点的，
        #   500ms 后才变灰 —— 而中间这 500ms 里玩家真能下单（下单接口会拒，
        #   但界面上看就是“我点了没反应”）。
        locked = market_circuit.locked_map(market_circuit.GLOBAL_SCOPE)
        # ★ 事件倒计时：首屏也带一份**下一次事件时刻**。
        #   与上面两个字段同一理由 —— 不给就要等下一帧 tick，而 tick 载荷
        #   不带 schedule（它是一个“事件级”变化量，不是 500ms 变化量），
        #   于是前端会在 **下一轮事件触发前** 一直没有数据（可能好几十分钟）。
        #   → 所以首屏必须给，且 REST 接口（GET /api/market/schedule）做兼底。
        # ⚠️ 延迟导入：event_task 会反向 import scheduler（见 api/market.py 的说明）
        from app.tasks import event_task as event_task_module

        await manager.send_to(
            GLOBAL_CHANNEL_ID,
            conn.user_id,
            build_message(
                WsMessageType.SNAPSHOT,
                {
                    "prices": snapshot,
                    "event_tag": None,
                    "averages": averages,
                    "locked": locked,
                    "schedule": event_task_module.get_schedule(),
                },
                channel_id=GLOBAL_CHANNEL_ID,
            ),
        )

        # ---- 5. 接收循环（只处理轻量指令）----
        await _receive_loop(websocket, conn.user_id, GLOBAL_CHANNEL_ID, anonymous=is_anonymous)

    except WebSocketDisconnect:
        # 客户端主动断开或网络中断：正常路径，不记为错误
        logger.debug("连接断开 user=%s（匿名=%s）", conn.user_id, is_anonymous)
    except Exception as exc:  # noqa: BLE001 - 单连接异常不影响其它连接
        logger.exception("Mode A 连接异常 user=%s: %s", conn.user_id, exc)
    finally:
        # 必须用 disconnect_connection（而不是 disconnect(channel, user)）：
        # 若期间该用户已被「新连接顶替」，按 key 删除会误删新连接。
        await manager.disconnect_connection(conn, reason="玩家断开")


# ===========================================================================
# 接收循环（game / channel 共用，避免两处逻辑不一致）
# ===========================================================================
async def _receive_loop(
    websocket: WebSocket,
    user_id: int,
    channel_id: int,
    *,
    anonymous: bool = False,
) -> None:
    """处理客户端发来的轻量指令。

    支持：
      · {"type": "ping"}                     → 回 pong（前端心跳、保活）
      · {"type": "subscribe", "data": {...}} → 订阅确认
      · {"type": "trade"}                    → 明确拒绝并指向 REST（见文件头说明）
      · 其它未知类型                          → 回一条 error，但**不**关闭连接
        （关连接会让客户端因为一个拼错的 type 反复重连，体验更糟）

    :param anonymous: 匿名连接只订阅**公共**主题（它不是玩家，不会收到
        player_update / liquidation / achievement，因此不应声称已订阅）。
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
            # 匿名访客只订阅公共行情 —— 不应声称订阅了它永远收不到的私有主题
            topics = (
                ["tick", "event", "news"]
                if anonymous
                else ["tick", "event", "news", "liquidation", "player_update"]
            )
            await manager.send_to(
                channel_id,
                user_id,
                build_message(
                    WsMessageType.SUBSCRIBED,
                    {"channel_id": channel_id, "topics": topics},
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

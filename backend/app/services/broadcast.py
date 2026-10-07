# 文件路径: backend/app/services/broadcast.py
# 用途: 广播服务 —— 把「业务事件」翻译成「WebSocket 消息」并交给连接管理器。
#
# 分层说明（为什么要有这一层）
# ------------------------------------------------------------------
#   tasks/*（定时任务）  →  services/broadcast.py  →  ws/manager.py  →  客户端
#             业务语义              消息格式              连接与发送
#
#   好处：
#     · 定时任务只需说 broadcast_market(prices)，不必知道消息信封长什么样；
#     · 消息格式（设计文档 15.2/15.3）集中在**一处**，改协议不会漏改某个任务；
#     · ws/manager 保持纯粹（只管连接与发送），不掺业务字段拼装；
#     · 所有广播函数都**永不抛异常**：推送失败绝不能影响行情推进或爆仓巡检。
#
# 【广播范围规则】
#   Mode A（全局沙盒）：行情/事件/新闻 → broadcast_all（所有连接都该看到）
#   频道（Mode B/C）  ：行情/事件/公告 → 只发该频道
#   强平通知          ：只发给**当事玩家**（send_to_user），别人的爆仓不该打扰你
#   但注意：Mode A 的玩家没有频道，所以强平/成交回报都用「发给该用户所有连接」。

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.schemas.ws import WsMessageType, build_message, now_ms
from app.ws.manager import manager

logger = logging.getLogger(__name__)

__all__ = [
    "to_jsonable",
    "broadcast_market",
    "broadcast_event",
    "broadcast_news",
    "broadcast_liquidation",
    "broadcast_announcement",
    "broadcast_channel_status",
    "broadcast_price_set",
    "broadcast_achievement",
    "notify_trade_result",
    "notify_player_update",
    "channels_for_user",
]

# 全局频道 ID（Mode A）——与 ws/deps.GLOBAL_CHANNEL_ID 保持一致。
# 这里不 import 它，是为了避免 services → ws.deps 的依赖（deps 依赖 FastAPI/DB）。
GLOBAL_CHANNEL_ID: int = 0


# ===========================================================================
# 序列化
# ===========================================================================
def to_jsonable(value: Any) -> Any:
    """把 Decimal / datetime 等转成 JSON 可序列化的值。

    ⚠️ 为什么必须显式转换：ws.send_json 内部走 json.dumps，
       Decimal 不是 JSON 原生类型 —— 不转会直接抛 TypeError，
       而这个异常发生在**发送任务**里，表现为「客户端莫名其妙收不到行情」。
       金额统一转 float（4 位小数的值在 float 下精度足够，前端也就是显示）。
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # datetime 等：退化为 ISO 字符串，避免整个广播失败
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except Exception:  # noqa: BLE001
            pass
    return str(value)


async def _safe_broadcast(label: str, coro) -> int:
    """执行一次广播并吞掉所有异常。

    广播失败绝不能让行情推进 / 爆仓巡检失败 —— 与 tick_task 的容错原则一致。
    """
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        logger.warning("广播 %s 失败（已忽略，不影响主流程）: %s", label, exc)
        return 0


# ===========================================================================
# 行情
# ===========================================================================
async def broadcast_market(
    prices: Mapping[str, Any],
    *,
    ts: int,
    event_tag: Optional[str] = None,
    channel_id: int = GLOBAL_CHANNEL_ID,
    channel_ids: Optional[Iterable[int]] = None,
) -> int:
    """推送行情（type=tick）。

    载荷按设计文档 15.3：{"prices": {symbol: price}}，附带 event_tag 便于前端标记
    「这一帧受某事件影响」。

    :param channel_ids: 指定多个目标频道；None 且 channel_id 为全局 → 广播给所有连接
    :return: 入队成功的连接数
    """
    message = build_message(
        WsMessageType.TICK,
        {
            "prices": {symbol: to_jsonable(price) for symbol, price in prices.items()},
            "event_tag": event_tag,
        },
        channel_id=channel_id,
        timestamp=ts,
    )

    if channel_ids is not None:
        return await _safe_broadcast("market", manager.broadcast_many(list(channel_ids), message))
    if channel_id == GLOBAL_CHANNEL_ID:
        return await _safe_broadcast("market", manager.broadcast_all(message))
    return await _safe_broadcast("market", manager.broadcast(channel_id, message))


# ===========================================================================
# 事件与新闻
# ===========================================================================
async def broadcast_event(
    *,
    event_type: str,
    symbols: List[str],
    magnitude: Any,
    description: str,
    ts: int,
    channel_id: int = GLOBAL_CHANNEL_ID,
) -> int:
    """推送事件（type=event）。载荷：{event_type, symbols, magnitude, description}。"""
    message = build_message(
        WsMessageType.EVENT,
        {
            "event_type": event_type,
            "symbols": list(symbols),
            "magnitude": to_jsonable(magnitude),
            "description": description,
        },
        channel_id=channel_id,
        timestamp=ts,
    )
    if channel_id == GLOBAL_CHANNEL_ID:
        return await _safe_broadcast("event", manager.broadcast_all(message))
    return await _safe_broadcast("event", manager.broadcast(channel_id, message))


async def broadcast_news(
    news_items: Iterable[Mapping[str, Any]],
    *,
    ts: int,
    channel_id: int = GLOBAL_CHANNEL_ID,
) -> int:
    """逐条推送新闻（type=news）。载荷：{content, symbol, source}。

    逐条推而不是打包成一条：前端新闻滚动条是「一条一条往上滚」，
    打包会逼前端自己拆，且滚动动画不好做。
    """
    total = 0
    for item in news_items:
        message = build_message(
            WsMessageType.NEWS,
            {
                "content": str(item.get("content", "")),
                "symbol": item.get("symbol"),
                "source": item.get("source"),
                "ts": to_jsonable(item.get("ts", ts)),
            },
            channel_id=channel_id,
            timestamp=ts,
        )
        if channel_id == GLOBAL_CHANNEL_ID:
            sent = await _safe_broadcast("news", manager.broadcast_all(message))
        else:
            sent = await _safe_broadcast("news", manager.broadcast(channel_id, message))
        total += sent
    return total


# ===========================================================================
# 强平
# ===========================================================================
async def broadcast_liquidation(
    user_id: int,
    *,
    total_loss: Any,
    reason: str = "liquidation_insufficient",
    detail: Optional[Mapping[str, Any]] = None,
    ts: Optional[int] = None,
) -> int:
    """把强平通知发给**当事玩家**（type=liquidation）。

    载荷按设计文档 15.3：{user_id, total_loss, reason}；
    detail 里额外带上平仓笔数与去向按钮文案（前端强平弹窗需要）。

    只发给本人 —— 别人的爆仓不该出现在你的屏幕上。
    """
    payload: Dict[str, Any] = {
        "user_id": int(user_id),
        "total_loss": to_jsonable(total_loss),
        "reason": reason,
    }
    if detail:
        payload.update(to_jsonable(dict(detail)))

    message = build_message(
        WsMessageType.LIQUIDATION,
        payload,
        channel_id=GLOBAL_CHANNEL_ID,
        timestamp=now_ms() if ts is None else ts,
    )
    return await _safe_broadcast("liquidation", manager.send_to_user(user_id, message))


# ===========================================================================
# 导演相关（公告 / 频道状态 / 改价）
# ===========================================================================
async def broadcast_announcement(channel_id: int, content: str, *, ts: Optional[int] = None) -> int:
    """推送导演公告（type=announcement）。载荷：{content}。"""
    message = build_message(
        WsMessageType.ANNOUNCEMENT,
        {"content": str(content)},
        channel_id=channel_id,
        timestamp=now_ms() if ts is None else ts,
    )
    return await _safe_broadcast("announcement", manager.broadcast(channel_id, message))


async def broadcast_channel_status(
    channel_id: int,
    status_value: str,
    *,
    detail: Optional[Mapping[str, Any]] = None,
) -> int:
    """推送频道状态变化（type=channel_status）。载荷：{status, ...}。"""
    payload: Dict[str, Any] = {"status": str(status_value)}
    if detail:
        payload.update(to_jsonable(dict(detail)))
    message = build_message(WsMessageType.CHANNEL_STATUS, payload, channel_id=channel_id)
    return await _safe_broadcast("channel_status", manager.broadcast(channel_id, message))


async def broadcast_price_set(channel_id: int, symbol: str, price: Any) -> int:
    """推送导演改价（type=price_set）。载荷：{symbol, price}。"""
    message = build_message(
        WsMessageType.PRICE_SET,
        {"symbol": symbol, "price": to_jsonable(price)},
        channel_id=channel_id,
    )
    return await _safe_broadcast("price_set", manager.broadcast(channel_id, message))


async def broadcast_achievement(user_id: int, *, code: str, name: str, description: Optional[str] = None) -> int:
    """推送成就解锁（type=achievement）。载荷：{code, name, description}。"""
    message = build_message(
        WsMessageType.ACHIEVEMENT,
        {"code": code, "name": name, "description": description},
        channel_id=GLOBAL_CHANNEL_ID,
    )
    return await _safe_broadcast("achievement", manager.send_to_user(user_id, message))


# ===========================================================================
# 交易结果 / 玩家状态
# ===========================================================================
async def notify_trade_result(
    user_id: int,
    *,
    success: bool,
    order_id: Optional[int] = None,
    message_text: str = "",
    extra: Optional[Mapping[str, Any]] = None,
) -> int:
    """把交易结果推给下单者（type=trade_result）。

    注意：REST /api/trade/order 已经同步返回了结果，这条推送是**补充**，
    用于「通过 WS 下单」的场景以及多端同步（手机下单，电脑上也能看到）。
    """
    payload: Dict[str, Any] = {
        "success": bool(success),
        "order_id": order_id,
        "message": message_text or ("下单成功" if success else "下单失败"),
    }
    if extra:
        payload.update(to_jsonable(dict(extra)))
    message = build_message(WsMessageType.TRADE_RESULT, payload, channel_id=GLOBAL_CHANNEL_ID)
    return await _safe_broadcast("trade_result", manager.send_to_user(user_id, message))


async def notify_player_update(
    user_id: int,
    *,
    balance: Any,
    positions: Optional[Iterable[Mapping[str, Any]]] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> int:
    """推送玩家状态（type=player_update）。载荷：{user_id, balance, positions}。"""
    payload: Dict[str, Any] = {
        "user_id": int(user_id),
        "balance": to_jsonable(balance),
        "positions": to_jsonable(list(positions)) if positions is not None else [],
    }
    if extra:
        payload.update(to_jsonable(dict(extra)))
    message = build_message(WsMessageType.PLAYER_UPDATE, payload, channel_id=GLOBAL_CHANNEL_ID)
    return await _safe_broadcast("player_update", manager.send_to_user(user_id, message))


# ===========================================================================
# 工具
# ===========================================================================
def channels_for_user(user_id: int) -> List[int]:
    """该用户当前连接的频道列表（广播前可按需过滤）。"""
    return sorted({conn.channel_id for conn in manager.connections_for_user(user_id)})

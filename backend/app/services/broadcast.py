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
#   Mode A（全局沙盒）：行情/事件/新闻 → 大厅连接（room 0）
#   ⚠️ **行情帧（tick）绝不能 broadcast_all** —— 见下面 broadcast_market 的说明。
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
    "broadcast_schedule",
    "broadcast_liquidation",
    "broadcast_announcement",
    "broadcast_channel_status",
    "broadcast_price_set",
    "broadcast_circuit_breaker",
    "broadcast_achievement",
    "notify_trade_result",
    "notify_player_update",
    "notify_dividend",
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
    averages: Optional[Mapping[str, Any]] = None,
    locked: Optional[Mapping[str, Any]] = None,
) -> int:
    """推送行情（type=tick）。

    载荷按设计文档 15.3：{"prices": {symbol: price}}，附带 event_tag 便于前端标记
    「这一帧受某事件影响」。

    :param channel_ids: 指定多个目标频道；None 且 channel_id 为全局 → 广播给所有连接。
        ★ 多目标时会**为每个频道单独构造信封**（信封里的 `channel_id` = 该频道），
          而不是“同一个信封发给多个房间”—— 后者会让频道客户端按域过滤时把帧丢掉
          （见函数内那段注释与 `frontend/src/utils/websocket.isMarketFrameForChannel`）。
          即：调用本参数时，`channel_id` 参数被**忽略**（不再参与信封构造）。
    :param averages:    ★ 分数系统改造新增：当前均分/总分（键集与 prices 对齐）。        前端用它更新「均分」那一列 —— 考试后分数会变，不随帧下发的话
        前端永远停在开局值（本轮要修的正是这个）。
        None 表示不下发该字段（兼容旧调用方与旧测试）。
    :param locked:      ★ 行情熔断新增：已熔断品种的**剩余秒数** {symbol: 秒}。
        为什么每帧都带（而不是只在触发时发一次）：
          · 中途连上/刷新/重连的客户端靠它拿到当前锁定状态；
          · 前端倒计时每 500ms 自我纠正，不依赖客户端本地长计时（不会跑偏）。
        ★ 传 None 时下发**空字典**（与 averages 同一约定）：
          “本帧没带锁定信息”与“当前无锁定”是同一件事 —— 无锁定就是全部为 0。
    :return: 入队成功的连接数
    """
    payload: Dict[str, Any] = {
        "prices": {symbol: to_jsonable(price) for symbol, price in prices.items()},
        "event_tag": event_tag,
    }
    # ★ 始终下发该键（传 None 时给空字典而不是省略）——
    #   省略会让前端要写两套分支（有无该字段）；空字典语义清晰：“本帧没带分数”。
    payload["averages"] = (
        {symbol: to_jsonable(value) for symbol, value in averages.items()}
        if averages is not None
        else {}
    )
    payload["locked"] = (
        {symbol: int(seconds) for symbol, seconds in locked.items()}
        if locked is not None
        else {}
    )

    if channel_ids is not None:
        # ★★ 【多目标广播：每个频道必须拿到**自己的**信封】—— 2026-10-16 修
        #
        # 【旧实现】把**同一个** message 交给 manager.broadcast_many()：
        #   message 的 channel_id 是参数默认值 GLOBAL_CHANNEL_ID（0）——
        #   于是发给频道 3 的帧，信封里写的却是「大厅」。
        #
        # 【为什么这是 bug（不是“只是标签不好看”）】
        #   前端 `utils/websocket.isMarketFrameForChannel` 会按信封的 channel_id
        #   判定“这帧是不是我这个域的”，不是就**丢弃**（fail-closed）；
        #   而频道页自身的 expectedChannelId = 3，信封却是 0 →
        #   **频道客户端会把每一帧都丢掉** ⇒ 多目标行情在界面上“什么都不发生”，
        #   且服务端不报任何错（日志只会显示“入队成功 N 条”）。
        #   这与 A262/A263 修的那个 bug 是**同一类**：受众范围与信封里的域必须一致。
        #
        # 【修法】按频道逐个构造信封（channel_id=目标频道），再定向发到该房间。
        #   · 用 dict.fromkeys 去重且**保序**（避免同一频道被发两遍）；
        #   · 一条连接只属于一个房间（manager.connect 时注册 room），
        #     因此逐房间发送不会让同一连接收到两帧 —— 与原来 broadcast_many
        #     的去重效果等价。
        total = 0
        for target in dict.fromkeys(int(c) for c in channel_ids):
            scoped = build_message(
                WsMessageType.TICK,
                payload,
                channel_id=target,
                timestamp=ts,
            )
            total += await _safe_broadcast("market", manager.broadcast(target, scoped))
        return total

    message = build_message(
        WsMessageType.TICK,
        payload,
        channel_id=channel_id,
        timestamp=ts,
    )

    if channel_id == GLOBAL_CHANNEL_ID:
        # ★★ 【行情帧只发给大厅，绝不能 broadcast_all】2026-10-13 修
        #
        # 【现象】玩家在频道里，导演插针后界面上的价格在**插针价与 Mode A 锚定价之间来回跳**。
        # 【根因】`build_message(..., channel_id=0)` 的行情帧被 broadcast_all 发给了
        #   **所有房间**的连接 —— 包括正在看频道的玩家。而前端两个 store 把 tick
        #   一律写进**同一个** `prices` 表（不按信封的 channel_id 过滤），
        #   于是频道连接每 500ms 交替收到两套价（实测频道 6.48 / 大厅 8.10）。
        # 【为何不是前端的锅】`stores/channel.ts` 的设计写得明明白白：
        #   “同一时刻只能有一个行情源拥有者”（进频道时断掉 /ws/game）。
        #   前端的连接串行化做对了，是**服务端把大厅行情“送”进了频道连接**。
        #
        # ★ 为什么用 manager.broadcast(0) 而不是 broadcast_all：
        #   `/ws/game` 就是用 manager.connect(GLOBAL_CHANNEL_ID, ...)（room 0）注册的，
        #   所以“大厅连接”就是 room 0 的全部连接 —— 语义相同但不会漏到频道。
        #
        # ⚠️ 本函数只管**行情**。news / event 是否也该只发大厅，是另一个设计问题，
        #   不在本次修复范围内（当前仍为 broadcast_all，见它们自己的注释）。
        return await _safe_broadcast("market", manager.broadcast(GLOBAL_CHANNEL_ID, message))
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
    """逐条推送新闻（type=news）。

    载荷：`{content, symbol, source, ts, kind, event_type, direction}`。

    逐条推而不是打包成一条：前端新闻滚动条是「一条一条往上滚」，
    打包会逼前端自己拆，且滚动动画不好做。

    ★ 本轮新增 kind / event_type / direction 三个字段 ——
      在此之前**只转发 content/symbol/source/ts**，于是：
        · `generate_news()` 已经算好的 `kind`、`event_type`、`direction`、`sentiment`
          在广播环节被静默丢掉；
        · 前端拿不到 event_type，就无法分辨「小测」（Toast）与「期末」（弹窗），
          分级推送根本做不出来。
      这类“中间层不转发上游已经算好的字段”很难发现：
      上游有、前端要、但中间那层没写 —— 两端各自的单测都是绿的。

    ⚠️ 缺失 kind 时**补 'signal'**，不补 'flavor'：与 models/news.py 的
       server_default 及 engine.news.news_kind 保持同一个安全取向（见那两处说明）。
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
                # ---- 分级与分类（前端据此决定弹窗 / Toast / 滚动条）----
                "kind": str(item.get("kind") or "signal"),
                "event_type": item.get("event_type"),
                "direction": item.get("direction"),
                "sentiment": item.get("sentiment"),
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
# 事件倒计时（下一次事件时刻）
# ===========================================================================
async def broadcast_schedule(
    schedule: Mapping[str, int],
    *,
    ts: Optional[int] = None,
    channel_id: int = GLOBAL_CHANNEL_ID,
) -> int:
    """推送「下一次事件触发时刻」（type=schedule_update）。

    载荷：`{quiz: ms, monthly: ms, final: ms, adaptive: ms}`（**平铺**）。
    与 REST 接口 `GET /api/market/schedule` 的响应**完全同形** ——
    同一个东西两个出口用两种形状，是一个很容易埋的坑（前端得写两套分支）。

    :param schedule: 事件类型 → 触发时刻（epoch 毫秒）；已由 event_task 排除黑天鹅
    :param ts:       信封时间戳（None = 当前）
    :param channel_id: 目标频道；默认大厅
    :return: 入队成功的连接数

    ★★ 为什么大厅用 `manager.broadcast(0)` 而不是 `broadcast_all` ★★
      `broadcast_all` 会把大厅的帧同时发给**频道连接**（Mode B/C）。
      频道端（`/ws/channel/{id}`）的客户端根本没登记过这个类型，而 Mode B/C 的
      事件是导演手动触发的、**没有“下一次时刻”这回事** ——
      发过去只会让频道前端收到一条无意义的消息（也是 S21“受众域”那一类）。
      大厅连接就是 room 0 的全部连接（`/ws/game` 用 manager.connect(0, ...) 注册），
      所以两者覆盖的连接集合相同，但本写法不会“漏”到频道里去。
    """
    data = {str(key): int(value) for key, value in schedule.items()}
    message = build_message(
        WsMessageType.SCHEDULE_UPDATE,
        data,
        channel_id=channel_id,
        timestamp=ts,
    )
    if channel_id == GLOBAL_CHANNEL_ID:
        return await _safe_broadcast("schedule", manager.broadcast(GLOBAL_CHANNEL_ID, message))
    return await _safe_broadcast("schedule", manager.broadcast(channel_id, message))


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
    channel_id: Optional[int] = None,
) -> int:
    """把强平通知发给**当事玩家**（type=liquidation）。

    载荷按设计文档 15.3：{user_id, total_loss, reason}；
    detail 里额外带上平仓笔数与去向按钮文案（前端强平弹窗需要）。

    只发给本人 —— 别人的爆仓不该出现在你的屏幕上。

    :param channel_id: 钱包域（频道资金独立）。
        · None → 信封 channel_id = GLOBAL_CHANNEL_ID（0），**与改制前逐字节一致**；
        · 数字 → 信封带上该频道 ID。
        ★ 为什么要在信封上写清楚：
          一个人可能同时开着大厅与频道两个页面（两个 WS 连接）。
          不分域的话，两个页面都会因为收到同一个通知而弹窗 ——
          而玩家只是在大厅爆了一笔，频道页不该弹“你爆仓了”。
          前端按信封 channel_id 过滤即可（批次 3 做）。
        ⚠️ **发送机制不变**：仍然是 send_to_user（发给他本人的所有连接）。
           信封只负责告诉每个页面“这属于哪个域”，而不是改变发送范围 ——
           改成只发给某一条连接需要连接级别路由，超出本改动的必要范围。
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
        channel_id=GLOBAL_CHANNEL_ID if channel_id is None else channel_id,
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


async def broadcast_circuit_breaker(
    payload: Mapping[str, Any],
    *,
    channel_id: int = GLOBAL_CHANNEL_ID,
    ts: Optional[int] = None,
) -> int:
    """推送行情熔断**状态变更**（type=circuit_breaker）。

    :param payload: 载荷，至少含 symbol；其余字段由 services/market_circuit 拼装：
        · 触发：{symbol, pct, locked_until, duration_s, direction, scope}
        · 解除：{symbol, released: True, scope}
    :param ts: 指定时间戳（与同一 tick 的其他消息对齐）；None 取当前毫秒
    :return: 入队成功的连接数

    ★ 与 tick 载荷里的 `locked` 的关系（两条通道，分工不同）：
      · 本函数 = **事件通道**，只在触发/解除那一刻发，携带精确 locked_until；
      · tick.locked = **状态通道**，每帧携带剩余秒数，负责重连后的状态对齐。
      只留事件通道的话，刷新页面的玩家就不知道当前锁没锁。

    ★ 【2026-10-13 修正】全局熔断事件**只发给大厅连接**（room 0），不再 broadcast_all。

      旧注释写的是：“Mode A 的行情是全局频道，所有在线连接都订阅了它
      （**包括正在看频道页的人**）” —— **这句话本身就是 bug**：
        · 频道玩家看的是**本频道**的行情（stores/channel.ts 已断开 /ws/game）；
        · 所以把大厅的锁发给他们，会让频道页对着一个**跟本频道无关的品种**
          显示倒计时、把开仓按钮变灰（不同行情域的两个锁混在一个 market store 里）。
      与 `broadcast_market` 同步修正：两条通道的受众必须一致。
    """
    message = build_message(
        WsMessageType.CIRCUIT_BREAKER,
        dict(payload),
        channel_id=channel_id,
        timestamp=ts,
    )
    if channel_id == GLOBAL_CHANNEL_ID:
        return await _safe_broadcast(
            "circuit_breaker", manager.broadcast(GLOBAL_CHANNEL_ID, message)
        )
    return await _safe_broadcast("circuit_breaker", manager.broadcast(channel_id, message))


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


async def notify_dividend(
    user_id: int,
    *,
    content: str,
    amount: Any,
    scope: str,
    deducted: Any = None,
    received: Any = None,
    ts: Optional[int] = None,
    event_type: str = "dividend",
    channel_id: Optional[int] = None,
) -> int:
    """把一条「分红相关的个人通知」推给**单个玩家**（type=news，kind=signal）。

    :param user_id:  接收人
    :param content:  面向玩家的一行文案（**含金额**）
    :param amount:   本条通知对应的**现金流方向**：正数=收到，负数=被扣（见下）
    :param scope:    class / pe（便于前端/日志区分）
    :param deducted: 同一轮里从该玩家扣走的金额（无则 None）
    :param received: 同一轮里该玩家收到的分红（无则 None）
                     ★ 与 `deducted` 一起给出，是为了让「收到 / 被扣 / 净额」
                       三个数都能**结构化**拿到 —— 否则将来做“分红明细”页的人
                       只能去**正则解析中文文案**（一改文案就静默失效）。
    :param ts:       epoch 毫秒
    :param event_type: 分级用的分类。默认 `dividend`（到账）；
                      **分红分摊（被扣款）用 `dividend_deducted`**（见下）
    :param channel_id: ★ 钱包域（频道资金独立）：
        None → 信封 channel_id = GLOBAL_CHANNEL_ID（0），与改制前一致；
        数字 → 信封带上该频道 ID，前端据此把这条通知归到对应页面。
        ⚠️ 载荷里也会带 `channel_id`（供只读 payload 的客户端）。
    :return: 入队成功的连接数

    ★★ 为什么必须**单发**（`send_to_user`）而不能用 `broadcast_news`：
      分红金额按**每个人自己的持仓市值**算，人人不同。
      广播会让所有人看到别人的金额（既泄露隐私，也会让人以为那是自己的）。

    ★ 为什么复用 `news` 类型而不新增一个消息类型：
      前端已经按 `kind` / `event_type` 做了分级（`stores/signal.ts` 的
      `SIGNAL_SPECS.dividend` → Toast 3 秒）。新增类型要同时改协议文档、
      后端、前端、契约测试四处，而收益为零。

    ★★ 两个 `event_type` 的区别（**不能合并成一个**，A118）：
      | event_type | 谁收到 | 标题 | amount |
      |:--|:--|:--|:--|
      | `dividend` | 拿到分红的持仓者 | 分红到账 | **正数** |
      | `dividend_deducted` | **只被扣钱、没拿分红**的浮亏者 | 分红分摊 | **负数** |
      为什么不能合成一个：若被扣款的玩家也收到标题写着「分红到账」的 Toast，
      而 amount 是负的，那是**自相矛盾的提示**（他会以为系统出 bug 了）。

    ★ `amount` 的**符号就是现金流方向**（正=钱进、负=钱出）：
      这样前端不用管 `event_type` 就能直接着色/判断方向。

    ⚠️ `content` 里**可以**出现数字（金额）—— 与 `engine/news.py` 的
      「新闻不得含数字」不矛盾：那条规则是为了不泄露**导演的暗牌幅度**，
      而这里是玩家**自己的钱**，不说清楚反而会让人怀疑“钱怎么变了”。
    """
    payload: Dict[str, Any] = {
        "content": str(content),
        # 分红可能命中多个班级品种，故不填单个 symbol；
        # 前端 Toast 会把 content 整体展示，不会因缺 symbol 而显示空白。
        "symbol": None,
        "source": "system",
        "ts": to_jsonable(ts if ts is not None else now_ms()),
        # ---- 分级与分类（前端据此决定用 Toast 还是弹窗）----
        "kind": "signal",
        "event_type": str(event_type),
        "direction": None,
        "sentiment": None,
        # ---- 结构化字段（便于前端将来做“分红明细”页，不用解析文案）----
        "amount": to_jsonable(amount),
        "scope": str(scope),
        # ★ 钱包域：前端据此判断这条分红属于大厅还是某个频道
        "channel_id": channel_id,
    }
    if deducted is not None:
        payload["deducted"] = to_jsonable(deducted)
    if received is not None:
        payload["received"] = to_jsonable(received)

    message = build_message(
        WsMessageType.NEWS,
        payload,
        channel_id=GLOBAL_CHANNEL_ID if channel_id is None else channel_id,
    )
    return await _safe_broadcast(str(event_type), manager.send_to_user(user_id, message))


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

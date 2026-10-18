# 文件路径: backend/app/schemas/ws.py
# 用途: WebSocket 统一消息协议 —— 消息信封、消息类型、关闭码。
#
# 协议来源（设计文档 15.2 / 15.3，原文照抄）
# ------------------------------------------------------------------
#   15.2 消息格式：
#       {"type": "message_type", "channel_id": 1, "timestamp": 1234567890, "data": {}}
#   15.3 消息类型（完整清单）：
#       tick             S→C  行情推送    {prices: {symbol: price}}
#       event            S→C  事件触发    {event_type, symbols, magnitude, description}
#       news             S→C  新闻推送    {content, symbol, source}
#       player_update    S→C  玩家状态    {user_id, balance, positions}
#       liquidation      S→C  强平通知    {user_id, total_loss, reason}
#                                  ★ A140：total_loss = 账户真实变化额，
#                                    即 −(平仓盈亏 − 平仓费 − 开仓费)，
#                                    detail 里另给 pnl / fee / open_fee 供拆分展示
#       announcement     S→C  导演公告    {content}
#       channel_status   S→C  频道状态    {status}
#       trade            C→S  交易请求    {symbol, side, quantity, leverage, type, price}
#       trade_result     S→C  交易结果    {success, order_id, message}
#       achievement      S→C  成就解锁    {code, name, description}
#       price_set        S→C  导演改价    {symbol, price}
#       ★ circuit_breaker S→C 行情熔断    {symbol, pct, locked_until, duration_s, direction, scope}
#                                  （触发时发；解除时发 {symbol, released: true, ...}）
#                                  ★ tick 载荷同时携带 locked: {symbol: 剩余秒数}，
#                                    两条通道的分工见 WsMessageType.CIRCUIT_BREAKER 的注释。
#
# 【timestamp 的单位：epoch 毫秒】（决策 W1）
#   ⚠️ 此处曾写作「决策 D1」—— 那是**错**的：docs/08 第六章里这条裁定的标签是 **W1**，
#      而「D1」在第十章指的是「导演控制指令走 REST 不走 WS」，两者是**完全不同的裁定**。
#      已于 2026-10-08 统一为 W1（见 docs/08 的变更记录）。
#   文档示例写的是 1234567890，这个量级更像「秒」；但本系统里：
#     · ticks 表的 ts 列是**毫秒**（引擎 now_ms()）
#     · K 线桶、限价单过期、事件调度全部按毫秒对齐
#   若 WebSocket 用秒，前端就要在两套单位间来回换算，是最容易埋 bug 的地方。
#   因此统一采用**毫秒**，并在每个消息里保持一致。
#
# 【本文件额外补充的类型（文档未定义，但真实运行必须有）】
#   connected    S→C  连接就绪（回传 user_id / channel_id / 服务器时间）
#   snapshot     S→C  首屏行情快照（连上就先给一份，不用等下一帧 tick）
#   pong         S→C  心跳回应（客户端发 {"type":"ping"}）
#   subscribed   S→C  订阅确认
#   error        S→C  非致命错误（不关连接，避免客户端一行错误就重连）
#   These are additive：客户端不认识时忽略即可（所有消息都带 type）。

from __future__ import annotations

import time
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "WsMessageType",
    "WsMessage",
    "WsInbound",
    "build_message",
    "now_ms",
    "WS_CLOSE_NORMAL",
    "WS_CLOSE_AUTH_FAILED",
    "WS_CLOSE_FORBIDDEN",
    "WS_CLOSE_NOT_FOUND",
    "WS_CLOSE_KICKED",
    "WS_CLOSE_SLOW_CONSUMER",
    "WS_CLOSE_REPLACED",
    "WS_CLOSE_UNAVAILABLE",
    "DROPPABLE_TYPES",
]

# ===========================================================================
# 服务端 → 客户端 的消息类型
# ===========================================================================
class WsMessageType(str, Enum):
    """全部消息类型（文档 15.3 + 本文件补充的 6 个系统消息）。"""

    # ---- 文档 15.3 定义 ----
    TICK = "tick"
    EVENT = "event"
    NEWS = "news"
    PLAYER_UPDATE = "player_update"
    LIQUIDATION = "liquidation"
    ANNOUNCEMENT = "announcement"
    CHANNEL_STATUS = "channel_status"
    TRADE = "trade"                  # C→S（客户端发起）
    TRADE_RESULT = "trade_result"
    ACHIEVEMENT = "achievement"
    PRICE_SET = "price_set"

    # ---- 补充的系统消息 ----
    CONNECTED = "connected"
    SNAPSHOT = "snapshot"
    PONG = "pong"
    SUBSCRIBED = "subscribed"
    ERROR = "error"

    # ---- 行情熔断（2026-10-13）----
    # ★ 为什么既在 tick 载荷里带 `locked`、又单独发这个类型：
    #   · tick.locked：**每帧**携带当前锁定状态（含剩余秒数）——
    #     它是“状态同步”通道：中途连上/刷新/重连的客户端靠它拿到当前状态，
    #     而且倒计时每 500ms 自我纠正一次（不依赖客户端本地长计时）；
    #   · 本类型：只在**触发/解除**那一刻发一条，携带精确的 locked_until ——
    #     前端用它做“事件级”反应（Toast、新闻横幅、按钮立刻解禁）。
    #   只做后者的话，重连的客户端不知道当前锁没锁；
    #   只做前者的话，触发时就只能靠 500ms 后的下一帧才发现（体验上像卡顿）。
    CIRCUIT_BREAKER = "circuit_breaker"

    # ---- 事件倒计时（2026-10-16）----
    # 载荷：{quiz: ms, monthly: ms, final: ms, adaptive: ms}（**平铺**，与 REST 同形）。
    # ★ 为什么需要它：它只在**事件刚触发的那一刻**发一条，
    #   目的是让前端“归零并重置”而不是提前知道什么 ——
    #   若只靠前端自己数到 0，它会停在 00:00 直到下一帧，看起来像卡死。
    # ★ **不含黑天鹅**（它在事件表里就不是“按间隔”的，给倒计时等于泄题）。
    SCHEDULE_UPDATE = "schedule_update"

    # ---- AI 量化策略（2026-10-16）----
    # 载荷：{strategy_id, status, message}。
    # ★ 为什么需要它：策略暂停/爆仓是**玩家看不见的时候**发生的
    #   （后台每分钟跑一次）。不推的话，玩家会以为 AI 一直在工作。
    # ★ 只推给**策略所有者本人**（manager.send_to_user），
    #   而不是广播——别人的策略停了与他无关。
    STRATEGY_INSUFFICIENT = "strategy_insufficient"
    STRATEGY_LIQUIDATED = "strategy_liquidated"


# 允许「队列满时丢弃」的消息类型。
# 行情是可再生的：丢一帧 tick，500ms 后就又来一帧，不影响正确性；
# 但强平通知、公告、交易结果必须送达 —— 队列满说明该客户端已经彻底跟不上，
# 这时直接断开比悄悄丢掉关键消息更安全（前端会自动重连并补齐状态）。
#
# ⚠️ `circuit_breaker` **不**列入可丢弃：它是状态变更通知，
#    丢掉一帧 tick 只是晚 500ms 知道（下一帧还有 locked），
#    但丢掉解除通知会让前端**多禁用 5 分钟**（或触发时少一个提示）。
#    它频率极低（只在触发/解除时发生），不值得为省流量去丢。
DROPPABLE_TYPES: frozenset[str] = frozenset({WsMessageType.TICK.value})


# ===========================================================================
# 关闭码（WebSocket close code）
# ===========================================================================
# 4000-4999 为应用自定义区间（RFC 6455 约定）
WS_CLOSE_NORMAL: int = 1000          # 正常关闭
WS_CLOSE_UNAVAILABLE: int = 1013     # 服务暂时不可用（标准码）→ 数据库/Redis 不可用
WS_CLOSE_AUTH_FAILED: int = 4001     # 认证失败（文档 12.2 伪代码用的就是 4001）
WS_CLOSE_FORBIDDEN: int = 4003       # 已认证但无权限（非频道成员 / 非导演）
WS_CLOSE_NOT_FOUND: int = 4004       # 频道不存在
# 被踢出（导演控制台强制下线）。
# 选 4005：紧跟在 4001/4003/4004 这组「认证与权限」语义之后，
# 与 4008/4009（慢消费者/被顶替）这两个「连接层原因」区分开。
# 前端据此弹「你已被导演移出频道」而**不**自动重连
# （若归入 4008/4009 会自动重连，然后被反复踢，形成重连风暴）。
WS_CLOSE_KICKED: int = 4005
WS_CLOSE_SLOW_CONSUMER: int = 4008   # 客户端消费过慢，发送队列已满
WS_CLOSE_REPLACED: int = 4009        # 同一账号在同一频道重复连接（新连接顶掉旧连接）


# ===========================================================================
# 消息信封
# ===========================================================================
def now_ms() -> int:
    """当前时间（epoch 毫秒）—— 与引擎 / ticks 表同一口径。"""
    return int(time.time() * 1000)


class WsMessage(BaseModel):
    """统一消息信封（服务端→客户端）。

    channel_id 为 0 表示「Mode A 全局频道」（见 ws/deps.GLOBAL_CHANNEL_ID）。
    """

    model_config = ConfigDict(extra="allow")

    type: str = Field(description="消息类型，见 WsMessageType")
    channel_id: int = Field(default=0, description="频道 ID；0 表示 Mode A 全局")
    timestamp: int = Field(default_factory=now_ms, description="消息时间（epoch 毫秒）")
    data: Dict[str, Any] = Field(default_factory=dict, description="载荷")


class WsInbound(BaseModel):
    """客户端→服务端的消息（宽松解析：未知字段忽略，未知类型由处理器兜底）。"""

    model_config = ConfigDict(extra="allow")

    type: Optional[str] = Field(default=None, description="消息类型，如 ping / trade / subscribe")
    data: Dict[str, Any] = Field(default_factory=dict, description="载荷")


def build_message(
    msg_type: str | WsMessageType,
    data: Optional[Dict[str, Any]] = None,
    *,
    channel_id: int = 0,
    timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """构造统一格式的消息字典。

    统一走这个函数而不是各处手写 dict，好处：
      · 键名不会写错（三个字段少一个前端就得做兼容）
      · timestamp 永远存在且是毫秒，不用每个调用点自己取时间
      · 返回**纯 dict**（不是 pydantic 对象），可以直接交给 ws.send_json

    :param msg_type: 消息类型（字符串或枚举）
    :param data:     载荷，None 视为空 dict
    :param channel_id: 频道 ID；全局消息用 0
    :param timestamp: 指定时间（测试用）；None 取当前毫秒
    """
    type_value = msg_type.value if isinstance(msg_type, WsMessageType) else str(msg_type)
    return {
        "type": type_value,
        "channel_id": int(channel_id),
        "timestamp": now_ms() if timestamp is None else int(timestamp),
        "data": dict(data) if data else {},
    }

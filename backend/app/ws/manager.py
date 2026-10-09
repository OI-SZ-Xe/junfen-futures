# 文件路径: backend/app/ws/manager.py
# 用途: WebSocket 连接管理器 —— 频道分组、广播/单播、慢客户端隔离、断线清理、在线状态。
#
# 数据结构
# ------------------------------------------------------------------
#   _channels: {channel_id: {user_id: _Connection}}
#   同一用户在同一频道只保留**一个**连接（新连接顶掉旧连接，见 WS_CLOSE_REPLACED）：
#   前端切换页面/断线重连时很容易出现同账号两条连接，若不顶掉，
#   同一份行情会推两遍、持仓数字跳两次。
#
# 【为什么每条连接都有一个发送队列 + 独立发送任务（关键设计）】
#   tick 每 500ms 广播一次。若直接 await ws.send_json()：
#     · 一个慢客户端（手机弱网、标签页被挂起）就能把整个 tick 循环卡住
#     · 连带拖慢行情推进与爆仓巡检 —— 和本轮修掉的「DB/Redis 卡住 tick」同一类问题
#   改成「入队即返回 + 每连接一个 writer 任务」后：
#     · 广播耗时与客户端数量、网络速度完全解耦（实测微秒级）
#     · 慢客户端只影响自己：tick 这类可丢的消息(队列满时丢最旧的)，
#       关键消息(强平/公告)队列满则断开该连接（见 DROPPABLE_TYPES 的说明）
#
# 【为什么锁要「按事件循环」取】
#   asyncio.Lock 在创建时会绑定当前事件循环。若在模块级创建一个 Lock，
#   测试里每个用例的新循环再去用就会报 "attached to a different loop"。
#   （这个坑在 services/market.py 的 K 线锁上已经踩过一次。）
#   因此这里按运行中的循环缓存锁对象。

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db_guard import run_db_task
from app.models.user import User
from app.schemas.ws import (
    DROPPABLE_TYPES,
    WS_CLOSE_KICKED,
    WS_CLOSE_NORMAL,
    WS_CLOSE_REPLACED,
    WS_CLOSE_SLOW_CONSUMER,
    now_ms,
)

logger = logging.getLogger(__name__)

settings = get_settings()

__all__ = [
    "ConnectionManager",
    "manager",
    "OfflineSweepResult",
    "reset_manager",
]

# 频道内玩家集合的 Redis 键（与 core/redis.RedisKeys.channel_players 保持一致）
# 这里不直接依赖 RedisKeys，是为了避免 manager 依赖 Redis 客户端（它只做内存管理）；
# 需要跨进程共享时由调用方写 Redis。


# ===========================================================================
# 单条连接
# ===========================================================================
@dataclass
class _Connection:
    """一条 WebSocket 连接的运行时封装。"""

    channel_id: int
    user_id: int
    ws: WebSocket
    queue: "asyncio.Queue[Dict[str, Any]]" = field(init=False)
    writer: Optional[asyncio.Task] = None
    connected_at_ms: int = field(default_factory=now_ms)
    sent_count: int = 0
    dropped_count: int = 0        # 因队列满被丢弃的消息数（行情类）
    closed: bool = False
    # 兜底关闭原因，writer 检测到发送失败时写入，供上层日志使用
    close_reason: str = ""
    # 是否为匿名（游客）连接。
    # ★ 为什么需要这个标记：匿名连接用的是**负数合成 ID**（见 connect()），
    #   而 `send_to_user(user_id)` 是「按 user_id 匹配所有连接」——
    #   没有这个标记就无法在只读的地方（导演控制台在线列表、/health）
    #   把游客与真实玩家区分开。
    anonymous: bool = False

    def __post_init__(self) -> None:
        self.queue = asyncio.Queue(maxsize=int(settings.WS_QUEUE_MAXSIZE))

    @property
    def key(self) -> Tuple[int, int]:
        return (self.channel_id, self.user_id)

    @property
    def queue_size(self) -> int:
        """当前待发送队列长度（观测用；积压变大说明客户端跟不上）。"""
        return self.queue.qsize()

    def describe(self) -> Dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "user_id": self.user_id,
            "anonymous": self.anonymous,
            "connected_at_ms": self.connected_at_ms,
            "sent": self.sent_count,
            "dropped": self.dropped_count,
            "queue_size": self.queue.qsize(),
            "closed": self.closed,
        }


# ===========================================================================
# 在线状态（用于断线冻结资金）
# ===========================================================================
@dataclass
class _Presence:
    """某个用户的在线状态。"""

    connections: int = 0                 # 当前连接数（跨频道累计）
    last_offline_at: Optional[float] = None  # 最近一次「从在线变为离线」的时间（单调时钟）
    frozen_by_us: bool = False           # 是否由本管理器冻结（解冻时只解自己冻的）


# ===========================================================================
# 连接管理器
# ===========================================================================
class ConnectionManager:
    """管理所有 WebSocket 连接。

    线程/协程安全：所有对 _channels / _presence 的修改都在同一个 asyncio.Lock 下完成
    （只保护**结构修改**，不含网络 IO —— 否则慢客户端又会把锁占住）。
    """

    def __init__(self) -> None:
        self._channels: Dict[int, Dict[int, _Connection]] = {}
        self._presence: Dict[int, _Presence] = {}
        self._locks: Dict[int, asyncio.Lock] = {}   # loop id -> Lock
        self._total_sent: int = 0
        self._total_dropped: int = 0
        self._replacements: int = 0
        # 匿名连接的合成 ID 计数器（见 connect 的 anonymous 参数）
        self._anon_seq: int = 0

    # ------------------------------------------------------------------
    # 锁（按事件循环缓存，见文件头说明）
    # ------------------------------------------------------------------
    def _lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        lock = self._locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop_id] = lock
        return lock

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    async def connect(
        self,
        channel_id: int,
        user_id: Optional[int],
        ws: WebSocket,
        *,
        accept: bool = True,
        anonymous: bool = False,
    ) -> _Connection:
        """注册一条连接（并启动它的独立发送任务）。

        :param accept: 是否由本方法执行 ws.accept()。默认 True；
                       端点若已在前面 accept（例如为了先校验再握手）可传 False。
        :param anonymous: 是否为**匿名（游客）连接**。为 True 时 `user_id` 被忽略，
                       由管理器分配一个**唯一的负数合成 ID**。
        :return: 连接对象

        若同一用户在同一频道已有连接，会先把旧连接**安全关闭**（4009），
        再把新连接放入 —— 保证一个用户在一个频道只有一条有效连接。

        ★ 为什么匿名连接必须有**唯一的合成 ID**（而不是都用 None/0）：
          连接是按 `(channel_id, user_id)` 去重的。若所有游客共用同一个键，
          第二个游客连上就会把第一个顶掉（4009）—— 表现为「多人看同一个
          Mode A 行情时，总有人莫名断线重连」。
          用负数还避开了与自增主键（从 1 开始）相撞的可能。

        ★ 为什么匿名连接**不写 `_presence`**：
          presence 是「按真实用户」统计的，并被这些逻辑消费：
            · 断线冻结巡检（会 `select(User).where(id.in_(candidates))`）
            · `online_users` / `is_online` / team 在线状态
          游客没有 users 记录，写进去只会让这些数字失真
          （而且一个负数 ID 永远不可能被冻结/解冻，白白占用条目）。
        """
        if accept:
            await ws.accept()

        replaced: Optional[_Connection] = None
        if anonymous:
            # ★ 匿名连接：分配唯一的负数合成 ID，**不走「顶替旧连接」逻辑**。
            #   因为合成 ID 全局唯一（计数器只在锁内自增），不可能撞上已有连接。
            #   注意这里**不能**提前 return —— 下面创建 writer 任务的公共尾段
            #   对它同样必需（否则消息入了队列却永远不发出去）。
            async with self._lock():
                self._anon_seq += 1
                anon_id = -self._anon_seq
                conn = _Connection(
                    channel_id=int(channel_id),
                    user_id=anon_id,
                    ws=ws,
                    anonymous=True,
                )
                # 不写 _presence：匿名连接没有 users 记录（见 docstring 说明）
                self._channels.setdefault(int(channel_id), {})[anon_id] = conn
        else:
            if user_id is None:
                raise ValueError("非匿名连接必须提供 user_id")
            conn = _Connection(channel_id=int(channel_id), user_id=int(user_id), ws=ws)

            async with self._lock():
                bucket = self._channels.setdefault(int(channel_id), {})
                replaced = bucket.get(int(user_id))
                bucket[int(user_id)] = conn

                presence = self._presence.setdefault(int(user_id), _Presence())
                presence.connections += 1
                presence.last_offline_at = None
                if replaced is not None:
                    self._replacements += 1
                    # 旧连接的计数在这里就扣掉，避免它的 writer 收尾时重复扣
                    self._presence[int(user_id)].connections = max(0, presence.connections - 1)

        # 旧连接在锁外关闭（关闭涉及网络 IO，不能占锁）
        if replaced is not None:
            logger.info(
                "用户 %s 在频道 %s 重复连接，旧连接被顶替", user_id, channel_id
            )
            await self._shutdown(replaced, WS_CLOSE_REPLACED, "已在其它位置登录")

        # 独立发送任务：所有出站消息都经队列，保证单连接只有一个发送者
        conn.writer = asyncio.create_task(self._writer(conn))
        logger.debug(
            "WebSocket 已连接: channel=%s user=%s 匿名=%s 在线连接数=%s",
            channel_id,
            conn.user_id,
            conn.anonymous,
            self._connection_count(channel_id),
        )
        return conn

    async def disconnect(self, channel_id: int, user_id: int) -> bool:
        """注销一条连接（不会关闭 socket —— 通常 socket 已经断了）。

        :return: 是否确实移除了连接
        """
        return await self._remove(int(channel_id), int(user_id), close_ws=False)

    async def disconnect_connection(self, conn: _Connection, *, reason: str = "") -> None:
        """按连接对象注销（端点 finally 里用，避免误删已被顶替的新连接）。"""
        await self._remove(conn.channel_id, conn.user_id, close_ws=False, only_if_same=conn, reason=reason)

    async def kick_user(
        self,
        channel_id: int,
        user_id: int,
        *,
        reason: str = "",
        code: int = WS_CLOSE_KICKED,
    ) -> int:
        """主动把某个用户在某个频道的连接踢下线（导演控制台用）。

        :param reason: 关闭原因（会作为 close reason 发给客户端，前端可直接展示）
        :param code:   关闭码，默认 4005（被踢出）
        :return: 实际踢掉的连接数（该用户未在线时为 0）

        ★ 与 disconnect() 的区别：
          disconnect() 用于「socket 已经断了，把结构清掉」；
          本函数用于「socket 还活着，服务端主动踢掉」——
          因此必须走 _shutdown（它会停 writer 任务、关 socket），
          只清结构的话，客户端的 socket 会一直挂着直到超时，
          表现为「导演踢了人，但那个人还能继续收到消息」。
        """
        conn = self._get(int(channel_id), int(user_id))
        if conn is None:
            return 0

        logger.info(
            "踢出连接: channel=%s user=%s code=%s reason=%s",
            channel_id,
            user_id,
            code,
            reason or "-",
        )
        await self._shutdown(conn, code=code, reason=reason or "已被移出频道")
        return 1

    async def kick_user_everywhere(
        self,
        user_id: int,
        *,
        reason: str = "",
        code: int = WS_CLOSE_KICKED,
    ) -> int:
        """把某个用户在**所有频道**的连接都踢下线。

        用于「封号 / 冻结账号」这类全局处置。导演踢人请用 kick_user（只踢本频道）。
        """
        targets = [conn for conn in self.connections_for_user(int(user_id))]
        for conn in targets:
            await self._shutdown(conn, code=code, reason=reason or "已被移出")
        return len(targets)

    async def _remove(
        self,
        channel_id: int,
        user_id: int,
        *,
        close_ws: bool,
        only_if_same: Optional[_Connection] = None,
        reason: str = "",
    ) -> bool:
        """从结构里移除连接并更新在线状态。"""
        removed: Optional[_Connection] = None

        async with self._lock():
            bucket = self._channels.get(channel_id)
            if bucket is not None:
                current = bucket.get(user_id)
                if current is not None and (only_if_same is None or current is only_if_same):
                    removed = bucket.pop(user_id, None)
                    if not bucket:
                        self._channels.pop(channel_id, None)

            if removed is not None:
                presence = self._presence.get(user_id)
                if presence is not None:
                    presence.connections = max(0, presence.connections - 1)
                    if presence.connections == 0:
                        presence.last_offline_at = time.monotonic()

        if removed is None:
            return False

        if close_ws:
            await self._shutdown(removed, WS_CLOSE_NORMAL, reason or "服务端关闭")
        else:
            # socket 已断：只停掉 writer 任务，不再尝试发送
            removed.closed = True
            await self._cancel_writer(removed)

        logger.debug(
            "WebSocket 已断开: channel=%s user=%s 剩余连接数=%s",
            channel_id,
            user_id,
            self._connection_count(channel_id),
        )
        return True

    async def close_all(self, *, reason: str = "服务关闭") -> int:
        """关闭所有连接（应用 shutdown / 测试清理用）。"""
        snapshot: List[_Connection] = []
        async with self._lock():
            for bucket in self._channels.values():
                snapshot.extend(bucket.values())
            self._channels.clear()
            self._presence.clear()

        for conn in snapshot:
            await self._shutdown(conn, WS_CLOSE_NORMAL, reason)
        return len(snapshot)

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    async def send_to(
        self,
        channel_id: int,
        user_id: int,
        message: Dict[str, Any],
    ) -> bool:
        """单播给频道内的某个用户。

        :return: 是否成功入队（False = 该用户不在线 / 已断开）
        """
        conn = self._get(channel_id, user_id)
        if conn is None:
            return False
        return await self._enqueue(conn, message)

    async def send_to_user(self, user_id: int, message: Dict[str, Any]) -> int:
        """发给某用户在所有频道里的连接（例如「你的持仓被强平了」）。

        :return: 成功入队的连接数
        """
        targets = [conn for conn in self._all_connections() if conn.user_id == int(user_id)]
        sent = 0
        for conn in targets:
            if await self._enqueue(conn, message):
                sent += 1
        return sent

    async def broadcast(
        self,
        channel_id: int,
        message: Dict[str, Any],
    ) -> int:
        """广播给频道内所有连接。

        :return: 成功入队的连接数

        ⚠️ 「成功入队」不等于「已被客户端收到」：真正的发送在各自的 writer 任务里，
           失败会被 writer 捕获并断开该连接。这样广播本身永远不阻塞。
        """
        targets = list((self._channels.get(int(channel_id)) or {}).values())
        sent = 0
        for conn in targets:
            if await self._enqueue(conn, message):
                sent += 1
        return sent

    async def broadcast_many(
        self,
        channel_ids: List[int],
        message: Dict[str, Any],
    ) -> int:
        """广播到多个频道（去重；同一连接不会收到两遍）。"""
        total = 0
        seen: Set[int] = set()
        for channel_id in channel_ids:
            for conn in list((self._channels.get(int(channel_id)) or {}).values()):
                if id(conn) in seen:
                    continue
                seen.add(id(conn))
                if await self._enqueue(conn, message):
                    total += 1
        return total

    async def broadcast_all(self, message: Dict[str, Any]) -> int:
        """广播到**所有**频道（Mode A 全局行情、全局事件与新闻用）。"""
        total = 0
        for conn in self._all_connections():
            if await self._enqueue(conn, message):
                total += 1
        return total

    async def _enqueue(self, conn: _Connection, message: Dict[str, Any]) -> bool:
        """把消息放入连接的发送队列（永不阻塞调用方）。"""
        if conn.closed:
            return False

        msg_type = str(message.get("type", ""))
        droppable = msg_type in DROPPABLE_TYPES

        try:
            conn.queue.put_nowait(message)
        except asyncio.QueueFull:
            if droppable:
                # 行情类：丢最旧的一帧，把位置让给最新价（旧价留着也没用）
                try:
                    conn.queue.get_nowait()
                    conn.dropped_count += 1
                    self._total_dropped += 1
                    conn.queue.put_nowait(message)
                except (asyncio.QueueEmpty, asyncio.QueueFull):  # pragma: no cover - 竞态兜底
                    conn.dropped_count += 1
                    self._total_dropped += 1
                    return False
            else:
                # 关键消息（强平/公告/交易结果）不能悄悄丢：
                # 队列满说明该客户端已经完全跟不上，断开它比丢关键消息安全，
                # 前端重连后会通过 REST 补齐状态（持仓、订单、余额）。
                logger.warning(
                    "发送队列已满且消息不可丢弃（type=%s），断开连接 channel=%s user=%s",
                    msg_type,
                    conn.channel_id,
                    conn.user_id,
                )
                asyncio.create_task(  # noqa: RUF006 - 后台断开，不阻塞广播方
                    self._shutdown(conn, WS_CLOSE_SLOW_CONSUMER, "客户端处理过慢")
                )
                return False

        return True

    async def _writer(self, conn: _Connection) -> None:
        """单连接的发送循环：从队列取消息并发送。

        这是**唯一**对该 socket 执行 send 的地方 —— 避免多任务并发 send
        在某些 ASGI 实现下交错破坏帧。
        """
        try:
            while True:
                message = await conn.queue.get()
                if conn.closed:
                    return
                try:
                    await asyncio.wait_for(
                        conn.ws.send_json(message),
                        timeout=float(settings.WS_SEND_TIMEOUT_S),
                    )
                except asyncio.TimeoutError:
                    conn.close_reason = "发送超时"
                    logger.info(
                        "WebSocket 发送超时（%.1fs），断开 channel=%s user=%s",
                        settings.WS_SEND_TIMEOUT_S,
                        conn.channel_id,
                        conn.user_id,
                    )
                    await self._shutdown(conn, WS_CLOSE_SLOW_CONSUMER, "发送超时")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 连接已断（RuntimeError/ClientDisconnected 等）
                    conn.close_reason = f"{type(exc).__name__}"
                    conn.closed = True
                    logger.debug(
                        "WebSocket 发送失败，清理连接 channel=%s user=%s: %s",
                        conn.channel_id,
                        conn.user_id,
                        exc,
                    )
                    await self._remove(
                        conn.channel_id, conn.user_id, close_ws=False, only_if_same=conn
                    )
                    return
                else:
                    conn.sent_count += 1
                    self._total_sent += 1
        except asyncio.CancelledError:
            # 正常取消（连接被顶替 / 应用关闭），不记录为异常
            raise

    async def _cancel_writer(self, conn: _Connection) -> None:
        """停止连接的 writer 任务。

        ★ 必须排除「当前任务就是 writer 自己」的情况：
          writer 在发送失败/超时时会调用 _shutdown → _remove → 本函数。
          若不加判断，就会 await 自己，Python 会直接报
          RuntimeError: Task cannot await on itself。
          （这是个只在「发送超时」这条路径上才会触发的真 bug。）
        """
        writer = conn.writer
        if writer is None or writer.done():
            return
        if writer is asyncio.current_task():
            return
        writer.cancel()
        try:
            await writer
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 收尾阶段不抛异常
            pass

    async def _shutdown(self, conn: _Connection, code: int, reason: str) -> None:
        """安全关闭一条连接：停 writer、清结构、关 socket。"""
        if conn.closed:
            return
        conn.closed = True

        await self._cancel_writer(conn)

        # 清结构（此时 writer 已停，不会再有新消息）
        await self._remove(
            conn.channel_id, conn.user_id, close_ws=False, only_if_same=conn, reason=reason
        )

        try:
            await conn.ws.close(code=code, reason=reason)
        except Exception as exc:  # noqa: BLE001 - socket 可能已经断了
            logger.debug("关闭 WebSocket 时出错（忽略）: %s", exc)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _get(self, channel_id: int, user_id: int) -> Optional[_Connection]:
        return (self._channels.get(int(channel_id)) or {}).get(int(user_id))

    def _all_connections(self) -> List[_Connection]:
        return [conn for bucket in list(self._channels.values()) for conn in list(bucket.values())]

    def connections_for_user(self, user_id: int) -> List[_Connection]:
        """该用户在各频道里的所有连接（多端场景：手机 + 电脑）。"""
        target = int(user_id)
        return [conn for conn in self._all_connections() if conn.user_id == target]

    def connections_in_channel(self, channel_id: int) -> List[_Connection]:
        """某个频道内的全部连接（导演控制台的「在线玩家」列表用）。

        按接入时间升序，保证列表顺序稳定（不会每次刷新都跳来跳去）。
        """
        bucket = self._channels.get(int(channel_id)) or {}
        return sorted(bucket.values(), key=lambda conn: (conn.connected_at_ms, conn.user_id))

    def _connection_count(self, channel_id: int) -> int:
        return len(self._channels.get(int(channel_id)) or {})

    def online_user_ids(self) -> List[int]:
        """当前在线的**真实用户** ID（去重，不含匿名访客）。

        ★ 这里必须过滤 `anonymous`：本方法是**从连接推导**的
          （`{conn.user_id for conn in ...}`），而匿名连接用的是负数合成 ID ——
          不过滤的话，/health 的 online_users 会把游客当成用户统计进去。
          （`_presence` 字典里本来就没有匿名连接，但本方法不读 presence。）
        """
        return sorted(
            {conn.user_id for conn in self._all_connections() if not conn.anonymous}
        )

    def is_online(self, user_id: int) -> bool:
        """该用户当前是否有任何连接。"""
        presence = self._presence.get(int(user_id))
        return bool(presence and presence.connections > 0)

    def is_offline_longer_than(self, user_id: int, seconds: float) -> bool:
        """该用户是否已离线超过指定秒数。"""
        presence = self._presence.get(int(user_id))
        if presence is None or presence.connections > 0:
            return False
        if presence.last_offline_at is None:
            return False
        return (time.monotonic() - presence.last_offline_at) >= float(seconds)

    # ------------------------------------------------------------------
    # 连接建立时立刻解冻（不等巡检）
    # ------------------------------------------------------------------
    async def thaw_on_connect(
        self,
        session: AsyncSession,
        user: Optional[User],
    ) -> bool:
        """连接建立时**立刻**解除断线冻结 —— 不等 15 秒的巡检。

        :param session: 异步会话（本方法内部会 **commit**，见下）
        :param user:    已鉴权的用户；匿名连接传 None（直接返回 False）
        :return: 本次是否真的解除了冻结（供日志与测试用）

        ★★ 为什么必须在连接时立即解冻，而不是等巡检：
          巡检间隔 `WS_PRESENCE_SWEEP_INTERVAL_S` 默认 **15 秒**，
          而玩家一重连就看到“断线冻结中”，要等最长 15 秒才消失。
          更糟的是**进程重启后**的退化解：`_presence` 是**内存**结构，
          重启后为空 → 那个玩家的 `frozen_by_us` 无从得知 →
          巡检的“解冻”分支永远不会选中他 →
          数据库里的 `frozen` 会**一直为真**（直到他再断线一次）。
          连接时无条件清一次，就同时消掉了这两种情况。

        ★ 为什么可以**无条件**清（不判断 frozen_by_us）：
          写入 `frozen=True` 的地方只有断线巡检（以及测试/重置），
          而“你刚刚建立了连接”本身就意味着“你不再离线” ——
          语义上必然是过期的，不存在“应该保留”的场景。
          （`banned` 走的是另一个列，绝不会被这里误清 ——
           这正是 A18 把两个位拆开的价值。）

        ★ 为什么这里要 `commit`（而 `enforce_offline_policy` 只 flush）：
          `ws_db()` 这个会话依赖**只在异常时回滚、从不提交**；
          不提交的话本次解冻会在连接结束时随会话一起被丢掉 ——
          表现为“日志说解冻了、库里还是冻的”（典型的静默失效）。
          `AsyncSessionLocal` 与测试夹具都是 `expire_on_commit=False`，
          因此 commit 后继续访问 `user.username` 等属性是安全的。
        """
        if user is None:
            return False  # 匿名连接没有 users 记录

        # 无论当前是否冻结，都清掉「是本管理器冻的」标记：
        # 否则巡检下一轮还会把他当成“自己冻的”再走一次解冻分支。
        presence = self._presence.get(user.id)
        if presence is not None:
            presence.frozen_by_us = False

        if not user.frozen:
            return False

        user.frozen = False
        await session.commit()
        logger.info("用户 %s 建立连接，已立即解除断线冻结（未等巡检）", user.id)
        return True

    # ------------------------------------------------------------------
    # 在线状态巡检（断线冻结资金，设计文档 11.6）
    # ------------------------------------------------------------------
    async def enforce_offline_policy(self, session: AsyncSession) -> "OfflineSweepResult":
        """断线超过 WS_OFFLINE_FREEZE_S 的用户 → 标记为离线；重新上线的 → 清除标记。

        :param session: 异步会话（只 flush，不 commit，事务交给调用方）
        :return: OfflineSweepResult

        ★【A122】本巡检现在是**安全网**，不再是唯一的解冻入口：
          主路径是 `thaw_on_connect()`（连接一建立就解冻，不等 15 秒）。
          本巡检负责“冻”与兼底的“解”。

        ⚠️ 为什么“冻”了就必须有对称的“解”：
          标记（曾经是资金冻结）写在 users 上是**持久状态**，只冻不解，
          玩家重连后依然看到“被冻结”，会以为账号坏了。
          另外只解冻「本管理器冻的」（frozen_by_us）—— 避免把
          其它原因置位的标记误解除。

        ⚠️【A122】frozen 现在**不再阻止交易**，只是一个会话/展示状态；
          本巡检的日志文案也随之改掉了“（禁止交易）”，
          否则读日志的人会以为玩家真的下不了单。
        """
        result = OfflineSweepResult()
        freeze_after = float(settings.WS_OFFLINE_FREEZE_S)

        # ---- 1) 标记离线：只处理「已知的用户 ID」，不扫全表 ----
        # 只关心本进程见过连接的用户；从没连过的用户不该被我们冻结
        candidates: List[int] = []
        for user_id, presence in list(self._presence.items()):
            if presence.connections > 0:
                continue
            if presence.frozen_by_us:
                continue  # 已经冻过了
            if presence.last_offline_at is None:
                continue
            if (time.monotonic() - presence.last_offline_at) < freeze_after:
                continue
            candidates.append(user_id)

        if candidates:
            users = list(
                (await session.execute(select(User).where(User.id.in_(candidates)))).scalars().all()
            )
            for user in users:
                if user.frozen:
                    # 已因其它原因冻结：标记为我们管的，便于重连时解冻
                    self._presence.setdefault(user.id, _Presence()).frozen_by_us = True
                    continue
                user.frozen = True
                self._presence.setdefault(user.id, _Presence()).frozen_by_us = True
                result.frozen.append(user.id)
                logger.info(
                    "用户 %s 断线超过 %.0fs，已标记为离线（不影响下单，仅影响提示）",
                    user.id,
                    freeze_after,
                )

        # ---- 2) 清除标记：已重新上线的用户 ----
        online = [user_id for user_id in self._presence if self.is_online(user_id)]
        thaw_targets = [
            user_id for user_id in online if self._presence[user_id].frozen_by_us
        ]
        if thaw_targets:
            users = list(
                (await session.execute(select(User).where(User.id.in_(thaw_targets)))).scalars().all()
            )
            for user in users:
                if user.frozen:
                    user.frozen = False
                    result.thawed.append(user.id)
                    logger.info("用户 %s 已重新上线，清除离线标记", user.id)
                self._presence[user.id].frozen_by_us = False

        if result.frozen or result.thawed:
            await session.flush()

        return result

    # ------------------------------------------------------------------
    # 观测
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        """给 /health 用的连接统计。"""
        connections = self._all_connections()
        return {
            "channels": len(self._channels),
            "connections": len(connections),
            "online_users": len(self.online_user_ids()),
            # 匿名（游客）连接数 —— 不计入 online_users
            "anonymous_connections": sum(1 for conn in connections if conn.anonymous),
            "total_sent": self._total_sent,
            "total_dropped": self._total_dropped,
            "replacements": self._replacements,
            "per_channel": {
                str(channel_id): len(bucket) for channel_id, bucket in self._channels.items()
            },
        }

    def connection_details(self) -> List[Dict[str, Any]]:
        """逐连接明细（导演控制台「在线玩家」用）。"""
        return [conn.describe() for conn in self._all_connections()]


# ===========================================================================
# 巡检结果
# ===========================================================================
@dataclass
class OfflineSweepResult:
    """一次在线状态巡检的结果。"""

    frozen: List[int] = field(default_factory=list)
    thawed: List[int] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.frozen or self.thawed)

    def as_dict(self) -> Dict[str, Any]:
        return {"frozen": list(self.frozen), "thawed": list(self.thawed)}


# ===========================================================================
# 进程级单例
# ===========================================================================
# 连接表必须全局唯一：每个连接只在一个进程里，重连与新连接要能互相顶替。
manager = ConnectionManager()


def reset_manager() -> ConnectionManager:
    """清空连接状态（测试用），**返回同一个对象**（不新建实例）。

    ⚠️ 为什么不重新 new 一个：
       各端点用的是 `from app.ws.manager import manager`，那是在导入时把**对象**
       绑定到自己的命名空间里。如果本函数把模块级名字指向新对象，
       端点的引用依旧指向旧对象 —— 测试里就会出现「断言查 A、端点写 B」的错配，
       而且不报错、只是数字对不上（比直接报错难查得多）。
       因此这里就地清空，保证全进程只有一份连接表。

    注意：本函数不负责关闭 socket。需要时先 await close_all()。
    """
    manager._channels.clear()  # noqa: SLF001 - 同类内部操作
    manager._presence.clear()  # noqa: SLF001
    manager._total_sent = 0
    manager._total_dropped = 0
    manager._replacements = 0
    return manager


# ===========================================================================
# 在线状态巡检任务（由调度器每 WS_PRESENCE_SWEEP_INTERVAL_S 调用）
# ===========================================================================
async def sweep_offline_presence() -> Optional[OfflineSweepResult]:
    """扫描并执行「断线标记 / 重连清除」（供调度器调用，每 15 秒一次）。

    ★【A122】注意：**解冻的主路径已不是本巡检**，而是 `manager.thaw_on_connect()`
      （WS 端点在连接建立时立即调）。本巡检负责“标记离线”与兼底清除。
      因此“重连后要等最长 15 秒才能恢复”这个旧现象已经不存在了。

    经 run_db_task 保护：DB 不可用时 2s 内返回 None 并熔断，
    不会拖住调度器（与本轮其它 DB 任务同一套机制）。
    """
    from app.core.database import session_scope

    async def _job() -> OfflineSweepResult:
        async with session_scope() as session:
            return await manager.enforce_offline_policy(session)

    result = await run_db_task(_job, label="ws.presence_sweep", fallback=None, allow_probe=False)
    return result if isinstance(result, OfflineSweepResult) else None

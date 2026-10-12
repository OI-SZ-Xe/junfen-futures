# 文件路径: backend/tests/test_ws.py
# 用途: WebSocket 协议、连接管理器、三个端点、以及与定时任务的对接测试。
#
# 测试策略（为什么分四层）
# ------------------------------------------------------------------
# 组 1  消息协议       纯函数，最快，验证信封与 timestamp 单位
# 组 2  连接管理器     异步 + 假 WebSocket（同一个事件循环内），验证广播/单播/慢客户端/清理
# 组 3  在线状态巡检   异步 + 内存 SQLite，验证断线冻结与重连解冻
# 组 4  端点端到端     同步 TestClient.websocket_connect，验证鉴权、权限、关闭码、真实广播
# 组 5  任务对接       静态检查 + 行为，确认 tick/event 真的在广播
#
# 【组 4 的两个关键坑（都已在实现中处理）】
#   1) TestClient 必须用 `with` 形式才复用同一个事件循环（client.portal）。
#      否则每次 websocket_connect 都会新建一个 portal（新循环），
#      而内存 SQLite（aiosqlite）的连接绑定在创建它的循环上 →
#      "Future attached to a different loop"。
#      因此组 4 用 `with _build_test_app_client() as client`。
#   2) 不能直接用 app.main.app 跑 lifespan：它会启动调度器（tick 每 500ms 推送），
#      推送会插进测试的接收队列，导致断言拿到不该出现的 tick 消息；
#      而且会真的去探活 DB/Redis（每个用例多花约 4 秒）。
#      因此组 4 单独装配一个**不带 lifespan** 的测试应用，但用的是**真实的**路由与端点。
#      main.app 是否注册了这三个路由，由组 5 的静态检查负责。
#
# 【组 2 为什么用假 WebSocket 而不是真连接】
#   慢客户端、发送失败、队列溢出这些路径用真实连接很难稳定复现
#   （需要精确控制对端不读数据），用假对象可以精确构造。
#   真实端到端的收发由组 4 覆盖，两者互补。

from __future__ import annotations

import asyncio
import inspect
import json
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set

import pytest
from fastapi import FastAPI

from app.core.config import get_settings
from app.core.db_guard import mark_db_unavailable, reset_db_guard
from app.schemas.ws import (
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_NOT_FOUND,
    WS_CLOSE_REPLACED,
    WS_CLOSE_SLOW_CONSUMER,
    WS_CLOSE_UNAVAILABLE,
    WsMessageType,
    build_message,
    now_ms,
)
from app.services.broadcast import to_jsonable
from app.ws import manager as manager_module
from app.ws.manager import ConnectionManager

settings = get_settings()

# 测试用固定时间戳（epoch 毫秒）
FIXED_TS = 1_700_000_000_000


# ===========================================================================
# 假 WebSocket（组 2 用）
# ===========================================================================
class FakeWebSocket:
    """可控的假 WebSocket。

    :param hang_send: True 时 send_json 永不返回（模拟「对端不读数据」的慢客户端）
    :param fail_send: True 时 send_json 抛异常（模拟连接已断）
    """

    def __init__(self, *, hang_send: bool = False, fail_send: bool = False) -> None:
        self.hang_send = hang_send
        self.fail_send = fail_send
        self.sent: List[Dict[str, Any]] = []
        self.accepted = False
        self.closed = False
        self.close_code: Optional[int] = None
        self.close_reason: str = ""
        # 永不 set 的事件：让挂起的 send 一直等下去
        self._never = asyncio.Event()

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, message: Dict[str, Any]) -> None:
        if self.fail_send:
            raise RuntimeError("Connection closed")
        if self.hang_send:
            await self._never.wait()
        self.sent.append(json.loads(json.dumps(message)))  # 模拟真实序列化

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason


async def _drain(conn, expected: int, timeout: float = 2.0) -> None:
    """等待连接的发送队列被 writer 消费到 expected 条（或超时）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if conn.sent_count >= expected:
            return
        await asyncio.sleep(0.01)


def _iter_route_paths(routes: Any, seen: Optional[Set[int]] = None) -> List[str]:
    """递归收集应用里的全部路由路径。

    ⚠️ 为什么要写这个：FastAPI >= 0.130 用 `_IncludedRouter` **惰性**包含子路由，
       app.routes 不再展平（顶层只剩 openapi/docs/health 这些）。
       而且 WebSocket 路由不会出现在 OpenAPI 里，无法用 app.openapi() 校验。
       因此这里兼容四种容器形态（include_context / original_router /
       routes / router.routes），免得住上下文。
    """
    seen = seen if seen is not None else set()
    found: List[str] = []

    for route in routes:
        if id(route) in seen:
            continue
        seen.add(id(route))

        path = getattr(route, "path", None)
        if path:
            found.append(path)

        # 形态 1（FastAPI >= 0.130）
        context = getattr(route, "include_context", None)
        included = getattr(context, "included_router", None) if context is not None else None
        if included is not None and getattr(included, "routes", None):
            found.extend(_iter_route_paths(included.routes, seen))

        # 形态 2
        original = getattr(route, "original_router", None)
        if original is not None and getattr(original, "routes", None):
            found.extend(_iter_route_paths(original.routes, seen))

        # 形态 3（旧版本：展平）
        nested = getattr(route, "routes", None)
        if nested:
            found.extend(_iter_route_paths(nested, seen))

        # 形态 4
        inner = getattr(route, "router", None)
        inner_routes = getattr(inner, "routes", None) if inner is not None else None
        if inner_routes:
            found.extend(_iter_route_paths(inner_routes, seen))

    return found


# ===========================================================================
# 组 1：消息协议
# ===========================================================================
class TestMessageProtocol:
    """验证目标：统一信封的字段、单位与可序列化性。"""

    def test_envelope_has_four_fields(self):
        """信封必须恰好是 type / channel_id / timestamp / data 四个字段。"""
        message = build_message("tick", {"prices": {"MAT": 8.1}}, channel_id=3, timestamp=FIXED_TS)
        assert set(message) == {"type", "channel_id", "timestamp", "data"}
        assert message["type"] == "tick"
        assert message["channel_id"] == 3
        assert message["data"] == {"prices": {"MAT": 8.1}}

    def test_timestamp_is_milliseconds(self):
        """timestamp 是 epoch **毫秒**（与引擎/ticks 表同口径，决策 W1）。

        判据：当前毫秒时间戳约 1.7e12，秒级约 1.7e9。
        """
        message = build_message("tick")
        assert message["timestamp"] > 10**12, "若为秒级会小于 1e10，说明单位搞错了"
        assert abs(message["timestamp"] - now_ms()) < 5000

    def test_build_message_accepts_enum_and_defaults(self):
        """传枚举也接受；不传 data 时为空 dict；不传 channel_id 时为 0（全局）。"""
        message = build_message(WsMessageType.TICK)
        assert message["type"] == "tick"
        assert message["data"] == {}
        assert message["channel_id"] == 0

    def test_to_jsonable_converts_decimal(self):
        """Decimal 必须被转成 float —— 否则 ws.send_json 的 json.dumps 会直接抛错。"""
        payload = to_jsonable({"balance": Decimal("100000.0001"), "nested": {"p": Decimal("8.1000")}})
        assert payload == {"balance": 100000.0001, "nested": {"p": 8.1}}
        assert json.dumps(payload)  # 必须可序列化

    def test_to_jsonable_handles_lists_and_unknown_types(self):
        """列表/元组内的 Decimal 也要转换；未知类型退化为字符串而不是报错。"""
        payload = to_jsonable([Decimal("1.5"), (Decimal("2.5"),), {"a": Decimal("3.5")}])
        assert payload == [1.5, [2.5], {"a": 3.5}]
        assert isinstance(to_jsonable(object()), str)

    def test_message_is_json_serializable_end_to_end(self):
        """带 Decimal 的行情载荷经信封包装后仍可 JSON 序列化。"""
        message = build_message(
            WsMessageType.TICK, {"prices": to_jsonable({"MAT": Decimal("8.1")})}, timestamp=FIXED_TS
        )
        assert json.loads(json.dumps(message))["data"]["prices"]["MAT"] == 8.1


# ===========================================================================
# 组 2：连接管理器
# ===========================================================================
class TestConnectionManager:
    """验证目标：注册/注销、广播范围、单播、慢客户端隔离、断线清理、并发安全。"""

    async def test_connect_registers_and_accepts(self):
        """连接后：accept 被调用、连接可查到、在线人数为 1。"""
        mgr = ConnectionManager()
        ws = FakeWebSocket()
        await mgr.connect(1, 100, ws)

        assert ws.accepted is True
        assert mgr.stats()["connections"] == 1
        assert mgr.online_user_ids() == [100]
        assert mgr.is_online(100) is True

        await mgr.close_all()

    async def test_disconnect_removes_and_marks_offline(self):
        """断开后：连接数归零、该用户变为离线。"""
        mgr = ConnectionManager()
        await mgr.connect(1, 100, FakeWebSocket())

        assert await mgr.disconnect(1, 100) is True
        assert mgr.stats()["connections"] == 0
        assert mgr.is_online(100) is False
        # 再断一次应返回 False（幂等）
        assert await mgr.disconnect(1, 100) is False

    async def test_broadcast_reaches_only_same_channel(self):
        """广播只发给同频道的连接（跨频道不串台）。"""
        mgr = ConnectionManager()
        a = FakeWebSocket()
        b = FakeWebSocket()
        other = FakeWebSocket()
        conn_a = await mgr.connect(1, 100, a)
        conn_b = await mgr.connect(1, 200, b)
        await mgr.connect(2, 300, other)

        sent = await mgr.broadcast(1, build_message("tick", {"prices": {}}, channel_id=1, timestamp=FIXED_TS))
        assert sent == 2
        await _drain(conn_a, 1)
        await _drain(conn_b, 1)
        await asyncio.sleep(0.15)

        assert len(a.sent) == 1
        assert len(b.sent) == 1
        assert other.sent == [], "其他频道的连接不应收到广播"

        await mgr.close_all()

    async def test_broadcast_on_empty_channel_returns_zero(self):
        """广播到没有人的频道 → 返回 0，不报错。"""
        mgr = ConnectionManager()
        assert await mgr.broadcast(99, build_message("tick")) == 0

    async def test_send_to_targets_single_user(self):
        """单播只到指定用户，同频道其他人收不到。"""
        mgr = ConnectionManager()
        a = FakeWebSocket()
        b = FakeWebSocket()
        conn_a = await mgr.connect(1, 100, a)
        await mgr.connect(1, 200, b)

        ok = await mgr.send_to(1, 100, build_message("liquidation", {"user_id": 100}, channel_id=1))
        assert ok is True
        await _drain(conn_a, 1)
        await asyncio.sleep(0.15)

        assert len(a.sent) == 1
        assert a.sent[0]["type"] == "liquidation"
        assert b.sent == []

        await mgr.close_all()

    async def test_send_to_offline_user_returns_false(self):
        """单播给不在线用户 → False（不抛异常）。"""
        mgr = ConnectionManager()
        assert await mgr.send_to(1, 999, build_message("tick")) is False

    async def test_duplicate_connection_replaces_old(self):
        """同一用户在同一频道重复连接 → 旧连接被顶替（4009），连接数不翻倍。"""
        mgr = ConnectionManager()
        first = FakeWebSocket()
        second = FakeWebSocket()
        await mgr.connect(1, 100, first)
        await mgr.connect(1, 100, second)

        await asyncio.sleep(0.1)  # 让旧连接的关闭流程跑完

        assert first.closed is True
        assert first.close_code == WS_CLOSE_REPLACED
        assert mgr.stats()["connections"] == 1, "同一用户在同一频道只应占一个连接槽"
        assert mgr.stats()["replacements"] == 1

        await mgr.close_all()

    async def test_same_user_in_two_channels_counts_two_connections(self):
        """同一用户在两个频道 → 两条连接（多频道是设计支持的）。"""
        mgr = ConnectionManager()
        await mgr.connect(1, 100, FakeWebSocket())
        await mgr.connect(2, 100, FakeWebSocket())

        assert mgr.stats()["connections"] == 2
        assert mgr.online_user_ids() == [100]
        assert len(mgr.connections_for_user(100)) == 2

        await mgr.close_all()

    async def test_slow_client_does_not_block_broadcast(self, monkeypatch):
        """**核心用例**：慢客户端（对端不读数据）不能让广播卡住。

        做法：把队列调到很小，用一个 send_json 永不返回的假连接。
        预期：广播调用迅速返回、丢弃计数上升、连接**不被断开**（行情可丢）。
        """
        monkeypatch.setattr(manager_module.settings, "WS_QUEUE_MAXSIZE", 4)
        mgr = ConnectionManager()
        slow = FakeWebSocket(hang_send=True)
        fast = FakeWebSocket()
        conn_slow = await mgr.connect(1, 100, slow)
        conn_fast = await mgr.connect(1, 200, fast)

        started = time.perf_counter()
        for index in range(20):
            await mgr.broadcast(
                1,
                build_message("tick", {"prices": {"MAT": 8.0 + index / 100}}, channel_id=1),
            )
            # ⚠️ 必须让出一次控制权：否则快客户端的 writer 根本没机会执行，
            #    它自己的小队列（本用例把全局 maxsize 调成了 4）也会溢出，
            #    于是断言「快客户端应收到 20 条」会失败 —— 但那是测试写法的错，不是实现的错。
            await asyncio.sleep(0.01)
        elapsed = time.perf_counter() - started

        # 20 次广播的总耗时应远小于「每次等待慢客户端」（否则说明被阻塞了）
        assert elapsed < 3.0, f"广播被慢客户端阻塞，耗时 {elapsed:.2f}s"
        assert conn_slow.dropped_count > 0, "慢客户端的行情应被丢弃而不是无限积压"
        assert conn_slow.closed is False, "可丢消息不应导致断开"
        # 快客户端正常收到
        await _drain(conn_fast, 20)
        assert conn_fast.sent_count == 20

        await mgr.close_all()

    async def test_critical_message_full_queue_disconnects_client(self, monkeypatch):
        """**关键消息**（强平/公告）队列满时 → 断开该客户端（而不是悄悄丢掉）。

        理由：悄悄丢强平通知比断开更危险（玩家不知道自己的仓位没了）。
        """
        monkeypatch.setattr(manager_module.settings, "WS_QUEUE_MAXSIZE", 2)
        mgr = ConnectionManager()
        slow = FakeWebSocket(hang_send=True)
        conn = await mgr.connect(1, 100, slow)

        # 先灌满队列（行情类，会被丢弃但连接还在）
        for _ in range(5):
            await mgr.broadcast(1, build_message("tick", {}, channel_id=1))

        # 再发关键消息 → 队列依然满（writer 卡住）→ 应触发断开
        for _ in range(5):
            await mgr.broadcast(1, build_message("liquidation", {"user_id": 100}, channel_id=1))
            await asyncio.sleep(0.02)

        await asyncio.sleep(0.2)
        assert conn.closed is True
        assert slow.close_code == WS_CLOSE_SLOW_CONSUMER

        await mgr.close_all()

    async def test_send_failure_cleans_up_connection(self):
        """发送抛异常（连接已断）→ writer 自动清理该连接，不需要端点介入。"""
        mgr = ConnectionManager()
        broken = FakeWebSocket(fail_send=True)
        await mgr.connect(1, 100, broken)

        await mgr.send_to(1, 100, build_message("tick", {}, channel_id=1))
        # 等待 writer 发现发送失败并清理
        for _ in range(50):
            if mgr.stats()["connections"] == 0:
                break
            await asyncio.sleep(0.02)

        assert mgr.stats()["connections"] == 0, "发送失败的连接应被自动清理"
        assert mgr.is_online(100) is False

    async def test_concurrent_operations_are_safe(self):
        """并发 connect / disconnect 不破坏结构（asyncio.Lock 保护）。"""
        mgr = ConnectionManager()

        async def cycle(user_id: int) -> None:
            for _ in range(10):
                await mgr.connect(1, user_id, FakeWebSocket())
                await mgr.disconnect(1, user_id)

        await asyncio.gather(*[cycle(user_id) for user_id in range(50, 60)])

        # 最终必须全部注销（每次 connect 都配了一次 disconnect）
        assert mgr.stats()["connections"] == 0

    async def test_close_all_closes_everything(self):
        """close_all 关闭所有连接并清空结构（应用 shutdown 用）。"""
        mgr = ConnectionManager()
        sockets = [FakeWebSocket() for _ in range(3)]
        for index, ws in enumerate(sockets):
            await mgr.connect(index + 1, 100 + index, ws)

        closed = await mgr.close_all()
        assert closed == 3
        assert mgr.stats()["connections"] == 0
        assert all(ws.closed for ws in sockets)

    async def test_broadcast_all_reaches_every_channel(self):
        """全局广播（Mode A 行情/事件/新闻）发给所有频道的连接。"""
        mgr = ConnectionManager()
        a = FakeWebSocket()
        b = FakeWebSocket()
        await mgr.connect(0, 100, a)
        await mgr.connect(7, 200, b)

        sent = await mgr.broadcast_all(build_message("event", {"event_type": "quiz"}))
        assert sent == 2
        await asyncio.sleep(0.15)
        assert len(a.sent) == 1
        assert len(b.sent) == 1

        await mgr.close_all()

    async def test_send_to_user_reaches_all_their_connections(self):
        """单播给用户 → 他所有频道的连接都收到（多端同步）。"""
        mgr = ConnectionManager()
        a = FakeWebSocket()
        b = FakeWebSocket()
        await mgr.connect(1, 100, a)
        await mgr.connect(2, 100, b)

        sent = await mgr.send_to_user(100, build_message("player_update", {"user_id": 100}))
        assert sent == 2
        await asyncio.sleep(0.15)
        assert len(a.sent) == 1
        assert len(b.sent) == 1

        await mgr.close_all()

    async def test_connection_details_and_queue_size(self):
        """观测字段可用（导演控制台依赖它显示在线玩家）。"""
        mgr = ConnectionManager()
        await mgr.connect(5, 100, FakeWebSocket())

        details = mgr.connection_details()
        assert len(details) == 1
        assert details[0]["channel_id"] == 5
        assert details[0]["user_id"] == 100
        assert "queue_size" in details[0]

        in_channel = mgr.connections_in_channel(5)
        assert len(in_channel) == 1
        assert in_channel[0].queue_size == 0

        await mgr.close_all()


# ===========================================================================
# 组 3：在线状态巡检（断线冻结 / 重连解冻）
# ===========================================================================
class TestPresencePolicy:
    """验证目标：设计文档 11.6 —— 断线超 30 秒冻结资金，重连后解冻。"""

    async def test_not_frozen_before_timeout(self, session, monkeypatch):
        """刚断开（未到 30 秒）→ 不冻结。"""
        from app.models.user import User

        user = User(username="ws_user_1", password_hash="x")
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.connect(1, user.id, FakeWebSocket())
        await mgr.disconnect(1, user.id)

        result = await mgr.enforce_offline_policy(session)
        assert result.frozen == []
        assert user.frozen is False

    async def test_frozen_after_timeout(self, session):
        """离线超过阈值 → 冻结。"""
        from app.models.user import User

        user = User(username="ws_user_2", password_hash="x")
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.connect(1, user.id, FakeWebSocket())
        await mgr.disconnect(1, user.id)

        # 直接把「离线起点」拨到 31 秒前（比 sleep 30 快且确定）
        mgr._presence[user.id].last_offline_at = time.monotonic() - 31

        result = await mgr.enforce_offline_policy(session)
        assert user.id in result.frozen
        assert user.frozen is True
        assert mgr.is_offline_longer_than(user.id, 30) is True

    async def test_thawed_on_reconnect(self, session):
        """重新上线 → 解冻（必须有对称逻辑，否则玩家会以为账号坏了）。"""
        from app.models.user import User

        user = User(username="ws_user_3", password_hash="x")
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.connect(1, user.id, FakeWebSocket())
        await mgr.disconnect(1, user.id)
        mgr._presence[user.id].last_offline_at = time.monotonic() - 31
        await mgr.enforce_offline_policy(session)
        assert user.frozen is True

        # 重连
        await mgr.connect(1, user.id, FakeWebSocket())
        result = await mgr.enforce_offline_policy(session)

        assert user.id in result.thawed
        assert user.frozen is False

        await mgr.close_all()

    async def test_never_seen_users_are_not_touched(self, session):
        """从没见过连接的用户（例如只玩 Mode A 网页版）不该被我们冻结。"""
        from app.models.user import User

        user = User(username="ws_user_4", password_hash="x", frozen=False)
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        result = await mgr.enforce_offline_policy(session)

        assert result.frozen == []
        assert user.frozen is False

    async def test_does_not_thaw_other_freeze_reasons(self, session):
        """别人冻的（运营手动冻结）不该被我们解冻。"""
        from app.models.user import User

        user = User(username="ws_user_5", password_hash="x", frozen=True)
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.connect(1, user.id, FakeWebSocket())
        # frozen_by_us 为 False（我们从没冻过它），因此解冻阶段不该动它
        result = await mgr.enforce_offline_policy(session)

        assert result.thawed == []
        assert user.frozen is True, "不是本管理器冻的，不应解冻"

        await mgr.close_all()

    async def test_sweep_is_idempotent(self, session):
        """重复巡检不会重复冻结（第二次 frozen 为空）。"""
        from app.models.user import User

        user = User(username="ws_user_6", password_hash="x")
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.connect(1, user.id, FakeWebSocket())
        await mgr.disconnect(1, user.id)
        mgr._presence[user.id].last_offline_at = time.monotonic() - 31

        first = await mgr.enforce_offline_policy(session)
        second = await mgr.enforce_offline_policy(session)
        assert user.id in first.frozen
        assert second.frozen == [], "已冻结的用户不应被重复计入"

    # ------------------------------------------------------------------
    # 【A122】连接建立时立即解冻（不必等 15 秒巡检）
    # ------------------------------------------------------------------
    async def test_thaw_on_connect_clears_freeze_immediately(self, session):
        """★★ 建连即解冻 —— 这是「重连后还要等最长 15 秒」的修复点。

        修复前的行为：解冻只发生在 `enforce_offline_policy`（每 15 秒一轮），
        玩家重连后的一段时间里，`/auth/me` 与后台列表都还显示「已冻结」。
        """
        from app.models.user import User

        user = User(username="ws_thaw_1", password_hash="x", frozen=True)
        session.add(user)
        await session.commit()
        assert user.frozen is True

        mgr = ConnectionManager()
        changed = await mgr.thaw_on_connect(session, user)

        assert changed is True, "应当报告“本次确实解除了冻结”"
        assert user.frozen is False

    async def test_thaw_on_connect_actually_commits(self, engine, session):
        """★ 解冻必须**真的落库**（用另一个会话读回，排除“只改了内存对象”）。

        这条防的是一个很容易犯的错：`ws_db()` 这个会话依赖只在异常时回滚、
        **从不提交**；若 `thaw_on_connect` 只改属性不 commit，
        就会表现为「日志说解冻了、库里还是冻的」—— 典型的静默失效。
        """
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        from app.models.user import User

        user = User(username="ws_thaw_2", password_hash="x", frozen=True)
        session.add(user)
        await session.commit()
        user_id = user.id

        mgr = ConnectionManager()
        await mgr.thaw_on_connect(session, user)

        # ★ 换一个全新会话读回（不复用上面那个会话的缓存）
        maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as other:
            reloaded = await other.get(User, user_id)
            assert reloaded is not None
            assert reloaded.frozen is False, "必须提交：否则库里仍是冻结状态"

    async def test_thaw_on_connect_never_touches_banned(self, session):
        """★★ 解冻**绝不能**顺手解封（A18 的核心约束）。

        若哪天有人把两个位合并、或在解冻时清掉 banned，
        被封禁的玩家只要“重连一次”就自动解封了 —— 封禁形同虚设。
        """
        from app.models.user import User

        user = User(username="ws_thaw_3", password_hash="x", frozen=True, banned=True)
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        await mgr.thaw_on_connect(session, user)

        assert user.frozen is False
        assert user.banned is True, "解冻只动 frozen，banned 必须原样保留"

    async def test_thaw_on_connect_is_noop_when_not_frozen(self, session):
        """没被冻过 → 返回 False 且不改任何东西（避免无谓写库）。"""
        from app.models.user import User

        user = User(username="ws_thaw_4", password_hash="x", frozen=False)
        session.add(user)
        await session.commit()

        mgr = ConnectionManager()
        assert await mgr.thaw_on_connect(session, user) is False
        assert user.frozen is False

    async def test_thaw_on_connect_handles_anonymous(self, session):
        """匿名连接（user 为 None）→ 直接返回 False，不能抛异常。

        匿名连接在 manager.connect 里用的是负数合成 ID、没有 users 记录，
        因此这一步必须是安全的空操作（否则游客一连就把端点打挂）。
        """
        mgr = ConnectionManager()
        assert await mgr.thaw_on_connect(session, None) is False


# ===========================================================================
# 组 4：端点端到端
# ===========================================================================
class _LazySqlite:
    """惰性初始化的内存 SQLite（**在应用事件循环内**首次使用时才建引擎与表）。

    为什么必须惰性：aiosqlite 的连接绑定在创建它的循环上。
    若在 pytest 的循环里建好再给 TestClient 的 portal 循环用，就会
    "Future attached to a different loop"。惰性初始化保证「谁先用谁建」。
    """

    def __init__(self) -> None:
        self.maker = None
        self.engine = None

    async def ensure(self):  # noqa: ANN201
        if self.maker is None:
            from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
            from sqlalchemy.pool import StaticPool

            import app.models as _models  # noqa: F401 - 导入即把所有表注册到 Base.metadata
            from app.core.database import Base

            assert _models.User is not None  # 保持引用：让静态检查知道该导入确实被使用

            engine = create_async_engine(
                "sqlite+aiosqlite://",
                poolclass=StaticPool,
                connect_args={"check_same_thread": False},
            )
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            self.engine = engine
            self.maker = async_sessionmaker(
                bind=engine, expire_on_commit=False, autoflush=False
            )
        return self.maker


def _build_test_app() -> FastAPI:
    """装配一个**不带 lifespan** 的测试应用（真实路由 + 真实端点）。

    不带 lifespan 的理由见文件头说明（2）。
    """
    from app.api.router import api_router
    from app.core.exceptions import register_exception_handlers
    from app.ws import get_routers

    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(api_router, prefix=settings.API_PREFIX)
    for router in get_routers():
        application.include_router(router)
    return application


@pytest.fixture
def ws_env(monkeypatch):
    """WS 端到端测试环境：TestClient + 惰性 SQLite + fakeredis + 依赖覆盖。

    :return: 对象，提供 client / store / register / token_for / seed
    """
    import fakeredis.aioredis as fake_aioredis

    # 把 Redis 指向内存实现：否则注册/登录里的登录锁定检查会去连真实 Redis，
    # 在未启动 Redis 的机器上每次操作要等约 2 秒（实测），整套测试会慢得无法接受。
    fake_redis = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.redis._redis_client", fake_redis)
    monkeypatch.setattr("app.core.redis.get_redis_client", lambda: fake_redis)
    monkeypatch.setattr("app.services.market.get_redis_client", lambda: fake_redis)

    class Env:
        def __init__(self) -> None:
            self.client = None
            self.store = _LazySqlite()

        # ---- 建用户（走真实注册接口，因此也在同一事件循环内）----
        def register(self, username: str, password: str = "pass123456") -> Dict[str, Any]:
            resp = self.client.post("/api/auth/register", json={"username": username, "password": password})
            assert resp.status_code == 201, resp.text
            return resp.json()

        def token_for(self, username: str, password: str = "pass123456") -> str:
            resp = self.client.post("/api/auth/login", json={"username": username, "password": password})
            assert resp.status_code == 200, resp.text
            return resp.json()["access_token"]

        # ---- 直接建频道 / 成员 / 导演（这些接口还没实现，只能写库）----
        def seed(self, fn):  # noqa: ANN001, ANN201
            """在应用事件循环内执行种子函数 fn(session)。

            fn 可以是同步（纯 add）或异步（需要 flush 拿自增 id），两种都支持。
            早期版本写死了 `await fn(session)`，遇到同步函数就报
            TypeError: object dict can't be used in 'await' expression。
            """

            async def _run():
                maker = await self.store.ensure()
                async with maker() as session:
                    result = fn(session)
                    if inspect.isawaitable(result):
                        result = await result
                    await session.commit()
                    return result

            return self.client.portal.call(_run)

    env = Env()

    # 覆盖 REST 与 WS 两处会话依赖
    async def _override_db():
        maker = await env.store.ensure()
        async with maker() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    async def _override_ws_db():
        maker = await env.store.ensure()
        async with maker() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    from app.api.deps import get_db
    from app.ws.deps import ws_db

    app = _build_test_app()
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[ws_db] = _override_ws_db

    # 使用 with 形式：复用同一个 portal（事件循环），见文件头说明（1）
    from starlette.testclient import TestClient

    with TestClient(app) as client:
        env.client = client
        try:
            yield env
        finally:
            # 用例结束：关闭本用例建立的所有连接。
            # ⚠️ 这里**不能**调 reset_manager() 去新建单例：端点持的是 manager 对象的
            #    直接引用，重新 new 会让「测试断言的对象」与「端点使用的对象」不是同一个，
            #    数字对不上却不报错。reset_manager() 现已改为就地清空，
            #    但关闭 socket 仍需 close_all。
            client.portal.call(manager_module.manager.close_all)


def _seed_user(session, username: str, **kwargs):  # noqa: ANN001, ANN202
    """直接写库建用户（用于建导演等无法通过 API 注册的账号）。"""
    from app.core.security import hash_password
    from app.models.user import User

    user = User(username=username, password_hash=hash_password("pass123456"), **kwargs)
    session.add(user)
    return user


class TestGameEndpoint:
    """验证目标：Mode A 端点的鉴权（**可选**）、就绪消息、公共/私有消息隔离与轻量指令。"""

    # -----------------------------------------------------------------
    # 匿名访客（方案 A：/ws/game 改为可选鉴权）
    # -----------------------------------------------------------------
    def test_anonymous_can_connect_and_gets_connected_then_snapshot(self, ws_env):
        """未登录（不带令牌）也能连上：先 received connected，再 snapshot。

        这是「匿名玩家能玩 Mode A」的最小前提 —— 之前这里会直接 4001 断掉。
        """
        with ws_env.client.websocket_connect("/ws/game") as ws:
            first = ws.receive_json()
            assert first["type"] == "connected"
            assert first["data"]["user_id"] is None, "匿名连接的 user_id 必须是 None"
            assert first["data"]["is_anonymous"] is True
            assert first["data"]["role"] == "guest"
            assert first["data"]["username"] is None
            assert first["data"]["is_global"] is True
            assert first["channel_id"] == 0

            second = ws.receive_json()
            assert second["type"] == "snapshot"
            assert second["data"]["prices"], "匿名访客也要能拿到首屏行情"

    def test_anonymous_receives_public_tick(self, ws_env):
        """匿名连接能收到公共行情（tick）—— 游客能看到实时行情。"""
        with ws_env.client.websocket_connect("/ws/game") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import broadcast_market

                return await broadcast_market({"MAT": Decimal("8.88")}, ts=FIXED_TS)

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 1, "匿名连接应计入广播目标"

            message = ws.receive_json()
            assert message["type"] == "tick"
            assert message["data"]["prices"]["MAT"] == 8.88

    def test_anonymous_does_not_receive_private_messages(self, ws_env):
        """匿名连接**不会**收到 player_update / liquidation。

        验证方式：推送一条给真实玩家的私有消息后，向匿名连接发 ping；
        若队列里没有被夹带的私有消息，下一条必定是 pong。
        """
        registered = ws_env.register("anon_priv_target")
        target_id = registered["user"]["id"]

        with ws_env.client.websocket_connect("/ws/game") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            async def _push() -> None:
                from app.services.broadcast import broadcast_liquidation, notify_player_update

                await notify_player_update(target_id, balance=Decimal("1234.56"), positions=[])
                await broadcast_liquidation(target_id, total_loss=Decimal("-500"), ts=FIXED_TS)

            ws_env.client.portal.call(_push)

            ws.send_json({"type": "ping"})
            message = ws.receive_json()
            assert message["type"] == "pong", (
                f"匿名连接收到了不该有的私有消息：{message['type']}"
            )

    def test_logged_in_still_receives_player_update(self, ws_env):
        """回归：已登录玩家照旧能收到自己的私有消息。"""
        registered = ws_env.register("priv_user")
        user_id = registered["user"]["id"]
        token = ws_env.token_for("priv_user")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import notify_player_update

                return await notify_player_update(
                    user_id, balance=Decimal("123.45"), positions=[]
                )

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 1, "已登录玩家的连接应匹配到 user_id"

            message = ws.receive_json()
            assert message["type"] == "player_update"
            assert message["data"]["user_id"] == user_id
            assert message["data"]["balance"] == 123.45

    def test_dividend_notice_is_private(self, ws_env):
        """★★ 分红通知必须**只发给本人**（本轮新增缺口修复的回归）。

        为什么这条很重要：分红金额按每个人**自己的持仓市值**算，人人不同。
        若误用广播（broadcast_all / broadcast），
        ①别人的金额会出现在你屏幕上（你是不是把别人的钱当成自己的了？）
        ②每个人的屏幕会刷满全服的分红流水。

        验证方式：A、B 都登着，只向 A 推送；向 B 发 ping
        —— 若下一条是 pong，说明 B 队列里没被夹带。
        """
        a = ws_env.register("div_priv_a")
        b = ws_env.register("div_priv_b")
        token_a = ws_env.token_for("div_priv_a")
        token_b = ws_env.token_for("div_priv_b")

        with ws_env.client.websocket_connect(f"/ws/game?token={token_a}") as ws_a, \
                ws_env.client.websocket_connect(f"/ws/game?token={token_b}") as ws_b:
            for ws in (ws_a, ws_b):
                ws.receive_json()  # connected
                ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import notify_dividend

                return await notify_dividend(
                    a["user"]["id"],
                    content="班级分红到账 +50.00",
                    amount=Decimal("50"),
                    scope="class",
                    ts=FIXED_TS,
                )

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 1, "受益玩家的连接应匹配到 user_id"

            # ---- A 收到 ----
            message = ws_a.receive_json()
            assert message["type"] == "news", message
            assert message["data"]["amount"] == 50.0

            # ---- B 没收到（用 ping 探测队列）----
            ws_b.send_json({"type": "ping"})
            probe = ws_b.receive_json()
            assert probe["type"] == "pong", (
                f"分红通知泄露给了其他玩家：{probe['type']}（应只发给本人）"
            )
            assert b["user"]["id"] != a["user"]["id"]

    def test_dividend_notice_payload_is_classified_for_frontend(self, ws_env):
        """★ 分流字段必须齐全：前端靠 kind + event_type 决定用 Toast 还是弹窗。

        修这个缺口之前，前端的 `SIGNAL_SPECS.dividend`（Toast 3 秒）**已经配好**，
        但后端从不推送 ——“功能已设计但永远不会触发”，不报错、只是没有。
        现在补上后端，两侧字段名必须对得上（否则前端会落到“未知类型”分支）。

        ⚠️ **本例的 amount 必须是净额**（= received − deducted）：
           契约是“amount 永远等于余额真实变化”。若这里传毛额 12.34
           而 deducted=5，就是在构造一个**不可能出现**的组合，
           会误导后来者（“到底该传毛额还是净额？”）。
        """
        user = ws_env.register("div_payload")
        token = ws_env.token_for("div_payload")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import notify_dividend

                return await notify_dividend(
                    user["user"]["id"],
                    content="班级分红到账 +12.34（同轮分摊亏损 -5.00，净 +7.34）",
                    # ★ 净额（12.34 − 5 = 7.34）—— 与余额真实变化一致
                    amount=Decimal("7.34"),
                    scope="class",
                    received=Decimal("12.34"),
                    deducted=Decimal("5"),
                    ts=FIXED_TS,
                )

            ws_env.client.portal.call(_push)
            data = ws.receive_json()["data"]

        # ---- 前端分级所依赖的字段 ----
        assert data["kind"] == "signal", "未知/缺失 kind 会被前端当成 signal，但这里必须明确给"
        assert data["event_type"] == "dividend", data
        assert data["symbol"] is None, "分红可能命中多个班级品种，不填单个 symbol"
        assert data["ts"] == FIXED_TS, "ts 是毫秒（与全系统一致）"
        # ---- 金额与拆分（前端将来做「分红明细」页可直接用，不用解析文案）----
        assert data["amount"] == 7.34, "amount 必须是净额（= 余额真实变化）"
        assert data["received"] == 12.34
        assert data["deducted"] == 5.0
        assert data["scope"] == "class"

    def test_dividend_deducted_notice_is_private_and_signed_negative(self, ws_env):
        """★★ A118：只被扣钱的玩家会收到 `dividend_deducted`，且**只发给他**。

        这条缺口与 P0（保证金率）同类但更隐蔽：分红资金池会从**浮亏玩家**
        的余额扣款，而这类玩家以前**一条通知都没有** —— 余额静默变少，
        玩家只会发现“对不上帐”然后怀疑自己算错了。

        两个断言缺一不可：
          · 金额为**负**且类型是 `dividend_deducted`（标题不能写“到账”）；
          · **只有本人能收到**（若误用广播，全服都会看到别人的扣款金额）。
        """
        a = ws_env.register("div_ded_a")
        b = ws_env.register("div_ded_b")
        token_a = ws_env.token_for("div_ded_a")
        token_b = ws_env.token_for("div_ded_b")

        with ws_env.client.websocket_connect(f"/ws/game?token={token_a}") as ws_a, \
                ws_env.client.websocket_connect(f"/ws/game?token={token_b}") as ws_b:
            for ws in (ws_a, ws_b):
                ws.receive_json()  # connected
                ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import notify_dividend

                return await notify_dividend(
                    a["user"]["id"],
                    content="班级分红分摊 -25.00（本期持仓浮亏，按规则由亏损者承担）",
                    amount=Decimal("-25"),
                    scope="class",
                    deducted=Decimal("25"),
                    ts=FIXED_TS,
                    event_type="dividend_deducted",
                )

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 1, "被扣款玩家的连接应匹配到 user_id"

            data = ws_a.receive_json()["data"]
            assert data["event_type"] == "dividend_deducted", data
            assert data["amount"] == -25.0, "amount 为负 = 钱出"
            assert data["deducted"] == 25.0

            # ---- B 不应收到（用 ping 探测队列）----
            ws_b.send_json({"type": "ping"})
            probe = ws_b.receive_json()
            assert probe["type"] == "pong", (
                f"分摊通知泄露给了其他玩家：{probe['type']}（金额应只发给本人）"
            )
            assert b["user"]["id"] != a["user"]["id"]

    def test_connect_thaws_disconnect_freeze_end_to_end(self, ws_env):
        """★★【A122】端到端：带着 frozen=true 连上 /ws/game → **立即**解冻。

        这正是用户报告的现象：
          「WS 101 连接成功，但前端一直显示“断线冻结中（重连后自动解除）”」。
        根因有两半：
          ① 后端解冻只发生在 15 秒一轮的巡检里（且进程重启后会永远不解）；
          ② 前端只在 /auth/me 刷新本地状态，而**重连不会重新拉 profile**。
        本用例钉住的是 ① 的端点侧接线（② 由前端 build 与手工验证覆盖）。

        ⚠️ 这里**故意不调用** `enforce_offline_policy`（巡检），
           否则测的就变成“巡检能解冻”，而不是“建连即解冻”。
        """

        def _frozen_now() -> bool:
            """读回库里的 frozen（用独立会话，避免读到缓存）。"""

            async def _read(session):  # noqa: ANN001
                from sqlalchemy import select

                from app.models.user import User

                row = (
                    await session.execute(select(User).where(User.username == "ws_thaw_e2e"))
                ).scalars().one()
                return bool(row.frozen)

            return ws_env.seed(_read)

        registered = ws_env.register("ws_thaw_e2e")
        user_id = registered["user"]["id"]
        token = ws_env.token_for("ws_thaw_e2e")

        # ---- 造出「断线超时已被冻结」的状态 ----
        async def _freeze(session):  # noqa: ANN001
            from sqlalchemy import select

            from app.models.user import User

            row = (await session.execute(select(User).where(User.id == user_id))).scalars().one()
            row.frozen = True

        ws_env.seed(_freeze)
        assert _frozen_now() is True, "前置条件：应当先处于冻结状态"

        # ---- 连接（不跑巡检）→ 应当立刻解冻 ----
        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot
            assert _frozen_now() is False, (
                "建连后应立即解冻（不等 15 秒巡检）—— 否则玩家重连后仍会看到“冻结中”"
            )

    def test_two_anonymous_connections_do_not_kick_each_other(self, ws_env):
        """两个匿名访客可同时在线。

        ★ 这条钉住的是「合成 ID 必须唯一」这个设计：
          连接按 (channel_id, user_id) 去重，若所有游客共用同一个键，
          第二个游客连上会把第一个顶掉（4009）—— 表现为「教室里多人
          看同一个行情，总有人莫名断线重连」。
        """
        with ws_env.client.websocket_connect("/ws/game") as ws1, ws_env.client.websocket_connect(
            "/ws/game"
        ) as ws2:
            for ws in (ws1, ws2):
                ws.receive_json()  # connected
                ws.receive_json()  # snapshot

            async def _push() -> int:
                from app.services.broadcast import broadcast_market

                return await broadcast_market({"MAT": Decimal("7.77")}, ts=FIXED_TS)

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 2, "两条匿名连接都应收到广播"

            for ws in (ws1, ws2):
                message = ws.receive_json()
                assert message["type"] == "tick"

            # 两条连接都活着（没有被对方顶替）
            async def _count() -> int:
                from app.ws.manager import manager

                return manager.stats()["connections"]

            assert ws_env.client.portal.call(_count) == 2

    def test_anonymous_not_counted_as_online_user(self, ws_env):
        """匿名连接不计入 online_users（presence 只统计真实用户）。

        ★ 为什么重要：presence 会被「断线冻结巡检」消费
          （`select(User).where(id.in_(candidates))`）。游客没有 users 记录，
          若写进 presence，冻结巡检会为一个永远不存在（也永不冻结）的 ID 白跑。
        """
        with ws_env.client.websocket_connect("/ws/game") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            async def _stats() -> Dict[str, Any]:
                from app.ws.manager import manager

                return manager.stats()

            stats = ws_env.client.portal.call(_stats)
            assert stats["anonymous_connections"] == 1
            assert stats["online_users"] == 0, "匿名连接不应被当成在线用户"
            assert stats["connections"] == 1

    def test_anonymous_subscribe_lists_public_topics_only(self, ws_env):
        """匿名访客订阅确认里只列公共主题（不声称订阅它收不到的东西）。"""
        with ws_env.client.websocket_connect("/ws/game") as ws:
            ws.receive_json()
            ws.receive_json()

            ws.send_json({"type": "subscribe"})
            message = ws.receive_json()
            assert message["type"] == "subscribed"
            assert message["data"]["topics"] == ["tick", "event", "news"]

    def test_anonymous_ping_works(self, ws_env):
        """匿名连接同样支持心跳（否则会被静默看门狗判为「行情中断」）。"""
        with ws_env.client.websocket_connect("/ws/game") as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    # -----------------------------------------------------------------
    # 鉴权失败仍然拒绝（可选鉴权**不等于**无鉴权）
    # -----------------------------------------------------------------
    def test_invalid_token_closes_4001(self, ws_env):
        """乱写的令牌 → 4001（**不因可选鉴权而静默降级为匿名**）。

        为什么不降级：客户端会以为自己仍是登录状态，界面正常却收不到持仓与
        强平通知，而且永远不会触发重新登录 —— 属于 docs/09 那类静默失效。
        """
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect("/ws/game?token=not-a-jwt") as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_AUTH_FAILED

    def test_token_of_deleted_user_closes_4001(self, ws_env):
        """令牌有效但账号不存在 → 4001（也不能当匿名放行）。"""
        from starlette.websockets import WebSocketDisconnect

        from app.core.security import create_access_token

        token = create_access_token(subject="999999")
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_AUTH_FAILED

    def test_valid_token_receives_connected_then_snapshot(self, ws_env):
        """有效令牌 → 先收到 connected，再收到首屏行情快照。"""
        ws_env.register("ws_player")
        token = ws_env.token_for("ws_player")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            first = ws.receive_json()
            assert first["type"] == "connected"
            assert first["channel_id"] == 0, "Mode A 应属于全局频道 0"
            assert first["data"]["is_global"] is True
            assert first["data"]["username"] == "ws_player"
            assert first["data"]["server_time_ms"] > 0
            assert isinstance(first["timestamp"], int) and first["timestamp"] > 10**12

            second = ws.receive_json()
            assert second["type"] == "snapshot"
            assert "prices" in second["data"]

    def test_token_accepted_via_authorization_header(self, ws_env):
        """非浏览器客户端可用 Authorization 头传令牌（查询参数的补充通道）。"""
        ws_env.register("ws_header")
        token = ws_env.token_for("ws_header")

        with ws_env.client.websocket_connect(
            "/ws/game", headers={"Authorization": f"Bearer {token}"}
        ) as ws:
            assert ws.receive_json()["type"] == "connected"

    def test_ping_returns_pong(self, ws_env):
        """心跳：客户端发 ping → 服务端回 pong。"""
        ws_env.register("ws_ping")
        token = ws_env.token_for("ws_ping")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # snapshot

            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"
            assert pong["data"]["server_time_ms"] > 0

    def test_subscribe_acknowledged(self, ws_env):
        """subscribe → 收到 subscribed 确认（列出订阅主题）。"""
        ws_env.register("ws_sub")
        token = ws_env.token_for("ws_sub")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "subscribe", "data": {}})
            ack = ws.receive_json()
            assert ack["type"] == "subscribed"
            assert "tick" in ack["data"]["topics"]

    def test_unknown_type_returns_error_without_closing(self, ws_env):
        """未知消息类型 → 回 error，但**不关闭**连接（否则拼错一次就反复重连）。"""
        ws_env.register("ws_unknown")
        token = ws_env.token_for("ws_unknown")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()
            ws.receive_json()

            ws.send_json({"type": "something_weird"})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["data"]["code"] == "UNKNOWN_TYPE"

            # 连接仍然可用
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    def test_trade_over_ws_points_to_rest(self, ws_env):
        """WS 里发 trade → 明确指路 REST（交易不走 WS，避免规则出现两份）。"""
        ws_env.register("ws_trade")
        token = ws_env.token_for("ws_trade")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "trade", "data": {"symbol": "MAT", "side": "buy", "quantity": 1}})

            result = ws.receive_json()
            assert result["type"] == "trade_result"
            assert result["data"]["success"] is False
            assert "/api/trade/order" in result["data"]["message"]

    def test_database_unavailable_closes_1013(self, ws_env):
        """数据库不可用 → 关闭码 1013（服务暂不可用），而不是放行一个未鉴权通道。"""
        from starlette.websockets import WebSocketDisconnect

        ws_env.register("ws_dbd")
        token = ws_env.token_for("ws_dbd")

        mark_db_unavailable(ConnectionRefusedError("down"))

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_UNAVAILABLE

        reset_db_guard()

    def test_disconnect_removes_connection(self, ws_env):
        """客户端断开后，管理器里的连接应被清理干净。"""
        ws_env.register("ws_disc")
        token = ws_env.token_for("ws_disc")

        with ws_env.client.websocket_connect(f"/ws/game?token={token}") as ws:
            ws.receive_json()
            ws.receive_json()
            assert manager_module.manager.stats()["connections"] == 1

        # 等待端点 finally 执行完（测试客户端关闭是异步传播的）
        for _ in range(50):
            if manager_module.manager.stats()["connections"] == 0:
                break
            time.sleep(0.02)

        assert manager_module.manager.stats()["connections"] == 0


class TestChannelEndpoint:
    """验证目标：频道端点的成员校验、权限拒绝、以及真实广播。"""

    def _make_channel(self, ws_env, director_username: str = "chan_director") -> Dict[str, int]:
        """建一个频道（返回频道与导演 ID）。

        这里必须是 **async** 种子函数：需要 flush 才能拿到自增 id。
        导演账号无法通过 API 注册（注册固定为 player），因此直接写库。
        """

        async def _seed(session):  # noqa: ANN001
            from app.models.base import ChannelMode, ChannelStatus, UserRole
            from app.models.channel import Channel

            director = _seed_user(session, director_username, role=UserRole.DIRECTOR)
            session.add(director)
            await session.flush()  # 取 director.id

            channel = Channel(
                director_id=director.id,
                name="测试频道",
                mode=ChannelMode.B,
                invite_code="TEST01",
                status=ChannelStatus.RUNNING,
                initial_fund=Decimal("100000"),
            )
            session.add(channel)
            await session.flush()  # 取 channel.id

            return {"channel_id": channel.id, "director_id": director.id}

        return ws_env.seed(_seed)

    def test_non_member_rejected_403(self, ws_env):
        """非成员连接频道 → 4003（越权会看到别人的频道，必须拦住）。"""
        from starlette.websockets import WebSocketDisconnect

        info = self._make_channel(ws_env)
        ws_env.register("chan_outsider")
        token = ws_env.token_for("chan_outsider")

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect(
                f"/ws/channel/{info['channel_id']}?token={token}"
            ) as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_FORBIDDEN

    def test_unknown_channel_rejected_4004(self, ws_env):
        """频道不存在 → 4004。"""
        from starlette.websockets import WebSocketDisconnect

        ws_env.register("chan_nofound")
        token = ws_env.token_for("chan_nofound")

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect(f"/ws/channel/999999?token={token}") as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_NOT_FOUND

    def test_member_receives_channel_state_and_positions(self, ws_env):
        """成员连上 → connected（含频道信息与交易权限）+ channel_status + snapshot + player_update。

        ★★ 本例恰好覆盖一个**真实部署场景**（本轮修 WS 卡死时发现）：
           这里只插 `ChannelMember`、**故意不建 `channel_accounts` 行** ——
           这正是「频道资金独立」改造**之前**就已加入频道的那些成员在库里的状态
           （新表是后加的，老成员没有钱包行）。
           旧实现的频道 WS 首帧直接 `get_balance()` → 抛
           CHANNEL_ACCOUNT_NOT_FOUND → 被外层 `except Exception` 吞掉
           → **player_update 永远不发**，客户端卡在 receive_json()（连接随后被断开）。
           现在连接时会幂等补建钱包（与 join 同一条路径），因此本例不再挂。
           ⚠️ 若将来有人把那个补建去掉，本例会重新挂住（而不是失败）——
              这正是它的价值：它是那条修复的永久防线。
        """
        info = self._make_channel(ws_env)
        user = ws_env.register("chan_member")

        def _join(session):  # noqa: ANN001
            from app.models.base import ChannelMemberRole
            from app.models.channel import ChannelMember

            session.add(
                ChannelMember(
                    channel_id=info["channel_id"],
                    user_id=user["user"]["id"],
                    role=ChannelMemberRole.TRADER,
                )
            )

        ws_env.seed(_join)
        token = ws_env.token_for("chan_member")

        with ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={token}"
        ) as ws:
            connected = ws.receive_json()
            assert connected["type"] == "connected"
            assert connected["channel_id"] == info["channel_id"]
            assert connected["data"]["channel"]["id"] == info["channel_id"]
            assert connected["data"]["member_role"] == "trader"
            assert connected["data"]["can_trade"] is True

            status = ws.receive_json()
            assert status["type"] == "channel_status"
            assert status["data"]["status"] == "running"

            snapshot = ws.receive_json()
            assert snapshot["type"] == "snapshot"

            update = ws.receive_json()
            assert update["type"] == "player_update"
            assert update["data"]["user_id"] == user["user"]["id"]
            assert update["data"]["positions"] == []  # 尚无持仓

    def test_director_can_connect_without_membership(self, ws_env):
        """导演不属于 channel_members，但可以连自己的频道。"""
        info = self._make_channel(ws_env)
        token = ws_env.token_for("chan_director")

        with ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={token}"
        ) as ws:
            connected = ws.receive_json()
            assert connected["type"] == "connected"
            assert connected["data"]["member_role"] is None  # 导演不是「成员」

    def test_broadcast_reaches_all_members_end_to_end(self, ws_env):
        """**真实端到端广播**：两个成员都能收到 tick（通过 portal 在应用循环内广播）。"""
        info = self._make_channel(ws_env, "bd_director")
        u1 = ws_env.register("bd_member_1")
        u2 = ws_env.register("bd_member_2")

        def _join(session):  # noqa: ANN001
            from app.models.base import ChannelMemberRole
            from app.models.channel import ChannelMember

            for user in (u1, u2):
                session.add(
                    ChannelMember(
                        channel_id=info["channel_id"],
                        user_id=user["user"]["id"],
                        role=ChannelMemberRole.TRADER,
                    )
                )

        ws_env.seed(_join)
        t1 = ws_env.token_for("bd_member_1")
        t2 = ws_env.token_for("bd_member_2")

        with ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={t1}"
        ) as ws1, ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={t2}"
        ) as ws2:
            for ws in (ws1, ws2):
                ws.receive_json()  # connected
                ws.receive_json()  # channel_status
                ws.receive_json()  # snapshot
                ws.receive_json()  # player_update

            # 在应用事件循环内触发一次广播（portal.call）
            async def _push() -> int:
                from app.services.broadcast import broadcast_market

                return await broadcast_market(
                    {"MAT": Decimal("8.88")}, ts=FIXED_TS, channel_id=info["channel_id"]
                )

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 2, "两个成员都应收到"

            for ws in (ws1, ws2):
                message = ws.receive_json()
                assert message["type"] == "tick"
                assert message["data"]["prices"]["MAT"] == 8.88
                assert message["channel_id"] == info["channel_id"]

    def test_send_to_reaches_only_target_user(self, ws_env):
        """单播（强平通知）只到目标玩家。"""
        info = self._make_channel(ws_env, "pt_director")
        u1 = ws_env.register("pt_member_1")
        u2 = ws_env.register("pt_member_2")

        def _join(session):  # noqa: ANN001
            from app.models.base import ChannelMemberRole
            from app.models.channel import ChannelMember

            for user in (u1, u2):
                session.add(
                    ChannelMember(
                        channel_id=info["channel_id"],
                        user_id=user["user"]["id"],
                        role=ChannelMemberRole.TRADER,
                    )
                )

        ws_env.seed(_join)
        t1 = ws_env.token_for("pt_member_1")
        t2 = ws_env.token_for("pt_member_2")

        with ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={t1}"
        ) as ws1, ws_env.client.websocket_connect(
            f"/ws/channel/{info['channel_id']}?token={t2}"
        ) as ws2:
            for ws in (ws1, ws2):
                for _ in range(4):
                    ws.receive_json()

            target_user_id = u1["user"]["id"]

            async def _push() -> int:
                from app.services.broadcast import broadcast_liquidation

                return await broadcast_liquidation(
                    target_user_id, total_loss=Decimal("-500"), ts=FIXED_TS
                )

            delivered = ws_env.client.portal.call(_push)
            assert delivered >= 1

            alert = ws1.receive_json()
            assert alert["type"] == "liquidation"
            assert alert["data"]["user_id"] == target_user_id

            # 另一个人不该收到 liquidation：发一条 ping 验证队列里没有夹带
            ws2.send_json({"type": "ping"})
            next_message = ws2.receive_json()
            assert next_message["type"] == "pong", (
                f"非目标玩家收到了不该有的消息：{next_message['type']}"
            )


class TestDirectorEndpoint:
    """验证目标：导演端点的权限、就绪信息与轻量指令（公告）。"""

    def test_non_director_rejected_403(self, ws_env):
        """普通玩家连接导演通道 → 4003。"""
        from starlette.websockets import WebSocketDisconnect

        info = TestChannelEndpoint()._make_channel(ws_env, "dir_owner")
        ws_env.register("dir_plain")
        token = ws_env.token_for("dir_plain")

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with ws_env.client.websocket_connect(
                f"/ws/director/{info['channel_id']}?token={token}"
            ) as ws:
                ws.receive_json()
        assert excinfo.value.code == WS_CLOSE_FORBIDDEN

    def test_director_connects_and_gets_players(self, ws_env):
        """频道导演连上 → connected + 首帧在线玩家列表。"""
        info = TestChannelEndpoint()._make_channel(ws_env, "dir_ok")
        token = ws_env.token_for("dir_ok")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={token}"
        ) as ws:
            connected = ws.receive_json()
            assert connected["type"] == "connected"
            assert connected["data"]["is_director"] is True

            players = ws.receive_json()
            assert players["type"] == "player_update"
            assert players["data"]["channel_id"] == info["channel_id"]
            assert players["data"]["count"] >= 1  # 导演自己也在列表里

    def test_announce_broadcasts_to_channel(self, ws_env):
        """导演发公告 → 公告被推给频道内所有人（含导演自己）。"""
        info = TestChannelEndpoint()._make_channel(ws_env, "ann_director")
        token = ws_env.token_for("ann_director")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={token}"
        ) as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # players

            ws.send_json({"type": "announcement", "data": {"content": "五分钟后开考"}})

            # 先收到的是「广播给全频道」的那一条（导演自己也在频道里）
            broadcast_copy = ws.receive_json()
            assert broadcast_copy["type"] == "announcement"
            assert broadcast_copy["data"]["content"] == "五分钟后开考"

            # 再收到回给发起者的回执（带送达人数），前端用它提示「已发送给 N 人」
            echo = ws.receive_json()
            assert echo["type"] == "announcement"
            assert echo["data"].get("echo") is True
            assert echo["data"]["delivered"] >= 1

    def test_empty_announcement_rejected(self, ws_env):
        """空公告 → error，不广播。"""
        info = TestChannelEndpoint()._make_channel(ws_env, "ann_empty")
        token = ws_env.token_for("ann_empty")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={token}"
        ) as ws:
            ws.receive_json()
            ws.receive_json()

            ws.send_json({"type": "announcement", "data": {"content": "   "}})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["data"]["code"] == "EMPTY_CONTENT"

    def test_control_command_points_to_rest(self, ws_env):
        """有副作用的控制指令（改价/强平）→ 明确指路 REST。"""
        info = TestChannelEndpoint()._make_channel(ws_env, "ctl_director")
        token = ws_env.token_for("ctl_director")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={token}"
        ) as ws:
            ws.receive_json()
            ws.receive_json()

            ws.send_json({"type": "price_set", "data": {"symbol": "MAT", "price": 9.99}})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["data"]["code"] == "USE_REST"
            assert "/api/director" in error["data"]["message"]

    def test_director_notified_when_player_joins(self, ws_env):
        """**回传玩家状态变化**：成员接入时，导演收到最新的在线玩家列表。

        这是 director.py 的核心职责之一（控制台左栏的实时名单）。
        实现上是**精确单播给导演**，因此玩家端不会收到多余消息，
        测试可以确定性地断言顺序。
        """
        info = TestChannelEndpoint()._make_channel(ws_env, "nt_director")
        member = ws_env.register("nt_member")

        def _join(session):  # noqa: ANN001
            from app.models.base import ChannelMemberRole
            from app.models.channel import ChannelMember

            session.add(
                ChannelMember(
                    channel_id=info["channel_id"],
                    user_id=member["user"]["id"],
                    role=ChannelMemberRole.TRADER,
                )
            )

        ws_env.seed(_join)
        director_token = ws_env.token_for("nt_director")
        member_token = ws_env.token_for("nt_member")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={director_token}"
        ) as dws:
            assert dws.receive_json()["type"] == "connected"
            initial = dws.receive_json()
            assert initial["type"] == "player_update"
            assert initial["data"]["count"] == 1  # 目前只有导演自己

            # 成员接入 → 导演应收到一条新的 player_update
            with ws_env.client.websocket_connect(
                f"/ws/channel/{info['channel_id']}?token={member_token}"
            ) as mws:
                for _ in range(4):
                    mws.receive_json()

                update = dws.receive_json()
                assert update["type"] == "player_update"
                assert update["data"]["count"] == 2
                user_ids = [item["user_id"] for item in update["data"]["players"]]
                assert member["user"]["id"] in user_ids

    def test_players_command_returns_list(self, ws_env):
        """导演可主动拉取在线玩家列表。"""
        info = TestChannelEndpoint()._make_channel(ws_env, "pl_director")
        token = ws_env.token_for("pl_director")

        with ws_env.client.websocket_connect(
            f"/ws/director/{info['channel_id']}?token={token}"
        ) as ws:
            ws.receive_json()
            ws.receive_json()

            ws.send_json({"type": "players"})
            players = ws.receive_json()
            assert players["type"] == "player_update"
            assert len(players["data"]["players"]) >= 1


# ===========================================================================
# 组 5：与定时任务的对接
# ===========================================================================
class TestTaskWiring:
    """验证目标：定时任务真的在广播（防止有人把广播改回占位日志）。"""

    def test_tick_calls_real_broadcast(self):
        """tick 任务必须调用 broadcast.broadcast_market，且把送达数计入统计。"""
        from app.tasks import tick_task

        source = inspect.getsource(tick_task.run_tick)
        assert "broadcast_market" in source, "tick 仍在使用占位广播"
        assert "clients_notified" in source
        # 占位实现应已废弃（保留但不再被 run_tick 调用）
        assert "_log_broadcast(engine" not in source

    def test_event_calls_real_broadcast(self):
        """事件任务必须广播 event 与 news。"""
        from app.tasks import event_task

        source = inspect.getsource(event_task._run_event_check)
        assert "broadcast_event" in source
        assert "broadcast_news" in source
        assert "_log_broadcast(" not in source

    async def test_broadcast_failure_does_not_break_tick(self, monkeypatch):
        """**容错**：广播抛异常时 tick 仍应成功（行情推进不能被推送拖死）。"""
        from app.services import broadcast as broadcast_module
        from app.tasks import tick_task

        async def _boom(*args: Any, **kwargs: Any) -> int:
            raise RuntimeError("推送炸了")

        # 直接打在 broadcast 服务的公开入口上
        monkeypatch.setattr(broadcast_module, "broadcast_market", _boom)
        monkeypatch.setattr(tick_task.broadcast, "broadcast_market", _boom)
        monkeypatch.setattr(tick_task, "TICK_DB_SAMPLE_EVERY", 1000)  # 避免碰 DB

        tick_task.reset_mode_a_engine(seed=42)
        stats = await tick_task.run_tick()

        # 广播失败被计入 errors，但价格仍然推进（11 个品种）
        assert stats.prices_written == 11
        assert "broadcast" in stats.errors

    def test_scheduler_registers_presence_job(self):
        """在线状态巡检任务必须注册（否则断线冻结永远不会发生）。"""
        from app.tasks import scheduler as scheduler_module

        source = inspect.getsource(scheduler_module.register_jobs)
        assert "JOB_PRESENCE" in source
        assert "sweep_offline_presence" in inspect.getsource(scheduler_module)

    def test_main_registers_three_ws_routes(self):
        """main.py 必须注册三个 WS 端点，且路径与设计文档 15.1 一致。"""
        from app.main import app
        from app.ws import get_router_paths, get_routers

        # 1) 路径常量本身
        paths = get_router_paths("/ws")
        assert paths == ["/ws/game", "/ws/channel/{channel_id}", "/ws/director/{channel_id}"]

        # 2) 真的注册进了应用。
        #    注意：FastAPI >= 0.130 用 _IncludedRouter 惰性包含，app.routes 不再展平；
        #    而 WebSocket 路由**不会**出现在 OpenAPI 里，所以不能用 app.openapi() 校验。
        found = set(_iter_route_paths(app.routes))

        for expected in ("/ws/game", "/ws/channel/{channel_id}", "/ws/director/{channel_id}"):
            assert expected in found, f"{expected} 未注册；已注册：{sorted(found)}"

        # 3) 三个路由对象都在
        assert len(get_routers()) == 3

    def test_health_reports_websocket_stats(self):
        """健康检查里能看到 WebSocket 连接统计（运维排查用）。"""
        source = inspect.getsource(__import__("app.main", fromlist=["main"])._register_health_routes)
        assert "websocket" in source

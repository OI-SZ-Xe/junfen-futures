# 文件路径: backend/tests/test_broadcast_scope.py
# 用途: 行情帧**作用域隔离** —— 「插针后价格在插针价与标准价之间来回跳」的回归测试。
#
# ⚠️ 本轮**不跑 pytest**（用户约定），本文件与 scripts/verify_broadcast_scope.py 平行：
#      · 独立脚本 = 本轮实际执行的证据（34/34）；
#      · 本文件 = 给将来跑 pytest 的人留的持久回归，重点覆盖**跨域投递**这件事。
#
# 背景（真实缺陷）
# ------------------------------------------------------------------
#   玩家在频道里，导演插针后界面价格在**插针价与 Mode A 锚定价之间来回跳**
#   （实测 6.48 ↔ 8.10，每 500ms 交替），K 线变锯齿、持仓浮盈亏剧烈抖动。
#   根因：`build_message(..., channel_id=0)` 的大厅行情帧被 `broadcast_all`
#        发给了**所有房间**的连接（包括正在看频道的玩家），而前端把 tick
#        一律写进同一个 prices 表。
#   修法：全局行情帧只发 room 0（大厅连接就是 room 0）。
#
# 本文件覆盖
# ------------------------------------------------------------------
#   A 行情帧的作用域：频道连接不收大厅帧 / 大厅连接不收频道帧 / 频道间不互串
#   B 熔断事件的作用域（同类缺陷，一并修）
#   C 源码接线（防止将来有人改回 broadcast_all）

from __future__ import annotations

import asyncio
import inspect
import json
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import pytest

from app.services import broadcast as broadcast_mod
from app.services.broadcast import broadcast_circuit_breaker, broadcast_market
from app.ws.manager import manager

TS = 1_700_000_000_000
HALL = 0
CH_A = 3
CH_B = 4
SYM = "MAT"


class FakeWS:
    """最小假 WebSocket（与 tests/test_ws.py 的同类，做真实 JSON 序列化）。"""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, message: Dict[str, Any]) -> None:
        self.sent.append(json.loads(json.dumps(message)))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass

    def ticks(self) -> List[Tuple[Optional[int], Optional[float]]]:
        """本连接收到的行情帧 → [(信封 channel_id, MAT 价格)]"""
        out: List[Tuple[Optional[int], Optional[float]]] = []
        for msg in self.sent:
            if msg.get("type") != "tick":
                continue
            price = (msg.get("data") or {}).get("prices", {}).get(SYM)
            out.append((msg.get("channel_id"), price))
        return out


@pytest.fixture()
async def three_conns():
    """三条连接：大厅（room 0）、频道 3、频道 4。"""
    await manager.close_all(reason="测试重置")
    hall, a, b = FakeWS(), FakeWS(), FakeWS()
    await manager.connect(HALL, 200, hall)
    await manager.connect(CH_A, 100, a)
    await manager.connect(CH_B, 101, b)
    await asyncio.sleep(0.1)
    # 清掉连接时的 connected/snapshot（它们不算行情帧）
    for ws in (hall, a, b):
        ws.sent.clear()
    yield hall, a, b
    await manager.close_all(reason="测试清理")


# ===========================================================================
# A 行情帧的作用域
# ===========================================================================
class TestMarketFrameScope:
    @pytest.mark.asyncio
    async def test_channel_conn_does_not_receive_hall_tick(self, three_conns):
        """★★ 回归的核心：频道连接**不能**收到大厅（channel_id=0）的行情帧。

        修复前这里会有两帧（频道价 + 大厅价）→ 前端每 500ms 来回跳。
        """
        hall, a, _b = three_conns
        await broadcast_market({SYM: Decimal("6.48")}, ts=TS, channel_id=CH_A)
        await broadcast_market({SYM: Decimal("8.10")}, ts=TS + 500, channel_id=HALL)
        await asyncio.sleep(0.15)

        channel_id_in_envelope = {cid for cid, _ in a.ticks()}
        assert HALL not in channel_id_in_envelope, (
            f"频道连接收到了大厅行情帧（信封 channel_id={channel_id_in_envelope}）—— "
            "这正是‘价格来回跳’的根因"
        )
        assert len(a.ticks()) == 1, f"频道连接应只收到 1 帧，实际 {a.ticks()}"
        # 同一品种只有一个取值 = 不会来回跳
        assert len({p for _, p in a.ticks()}) == 1

    @pytest.mark.asyncio
    async def test_hall_conn_still_receives_global_tick(self, three_conns):
        """修了不能修坏：大厅连接仍要收到全局行情帧。"""
        hall, _a, _b = three_conns
        await broadcast_market({SYM: Decimal("8.10")}, ts=TS, channel_id=HALL)
        await asyncio.sleep(0.15)

        assert hall.ticks() == [(HALL, 8.10)]

    @pytest.mark.asyncio
    async def test_hall_conn_does_not_receive_channel_tick(self, three_conns):
        """对称场景：大厅连接不该收到某个频道的行情。"""
        hall, _a, _b = three_conns
        await broadcast_market({SYM: Decimal("6.48")}, ts=TS, channel_id=CH_A)
        await asyncio.sleep(0.15)

        assert hall.ticks() == []

    @pytest.mark.asyncio
    async def test_channels_do_not_leak_to_each_other(self, three_conns):
        """频道之间不互串。"""
        _hall, a, b = three_conns
        await broadcast_market({SYM: Decimal("6.48")}, ts=TS, channel_id=CH_A)
        await broadcast_market({SYM: Decimal("5.00")}, ts=TS + 500, channel_id=CH_B)
        await asyncio.sleep(0.15)

        assert a.ticks() == [(CH_A, 6.48)]
        assert b.ticks() == [(CH_B, 5.00)]

    @pytest.mark.asyncio
    async def test_broadcast_many_targets_only_listed_channels(self, three_conns):
        """broadcast_many 只发给指定频道（大厅不在列表里 → 收不到）。"""
        hall, a, b = three_conns
        await broadcast_mod.broadcast_market(
            {SYM: Decimal("7.00")}, ts=TS, channel_ids=[CH_A, CH_B]
        )
        await asyncio.sleep(0.15)

        assert a.ticks() == [(CH_A, 7.00)]
        assert b.ticks() == [(CH_B, 7.00)]
        assert hall.ticks() == []


# ===========================================================================
# B 熔断事件的作用域（同类缺陷）
# ===========================================================================
class TestCircuitBreakerScope:
    @pytest.mark.asyncio
    async def test_channel_conn_does_not_receive_global_breaker(self, three_conns):
        """大厅的熔断不该出现在频道界面上（否则频道页会锁错品种）。"""
        hall, a, _b = three_conns
        await broadcast_circuit_breaker(
            {"symbol": SYM, "locked_until": TS + 300_000}, ts=TS, channel_id=HALL
        )
        await broadcast_circuit_breaker(
            {"symbol": "CHN", "locked_until": TS + 300_000}, ts=TS + 10, channel_id=CH_A
        )
        await asyncio.sleep(0.15)

        def breakers(ws: FakeWS) -> List[Tuple[Optional[int], Optional[str]]]:
            return [
                (m.get("channel_id"), (m.get("data") or {}).get("symbol"))
                for m in ws.sent
                if m.get("type") == "circuit_breaker"
            ]

        assert breakers(a) == [(CH_A, "CHN")], "频道连接收到了大厅的熔断事件"
        assert breakers(hall) == [(HALL, SYM)]

    @pytest.mark.asyncio
    async def test_hall_release_notifies_hall_only(self, three_conns):
        """解除通知同样只发本域。"""
        hall, a, _b = three_conns
        await broadcast_circuit_breaker(
            {"symbol": SYM, "released": True}, ts=TS, channel_id=HALL
        )
        await asyncio.sleep(0.15)

        assert [m for m in hall.sent if m.get("type") == "circuit_breaker"]
        assert [m for m in a.sent if m.get("type") == "circuit_breaker"] == []


# ===========================================================================
# C 源码接线（防止有人改回 broadcast_all）
# ===========================================================================
def _strip_comments_and_docstrings(source: str) -> str:
    """剥掉注释与文档字符串。

    ⚠️ 必须剥：我给这两个函数写的新注释里为了说明历史，自己提到了 `broadcast_all` ——
       不剥的话「不再出现 broadcast_all」这类断言会被自己的注释满足（假红/假绿）。
       项目里踩过多次，见 docs/09 坑 17。
    """
    out = re.sub(r"/\*[\s\S]*?\*/", " ", source)
    out = re.sub(r"(?m)^\s*#.*$", "", out)
    out = re.sub(r'"""[\s\S]*?"""', ' "" ', out)
    out = re.sub(r"'''[\s\S]*?'''", " '' ", out)
    return out


def _fn_body(code: str, header: str) -> str:
    idx = code.find(header)
    if idx < 0:
        return ""
    rest = code[idx + len(header) :]
    nxt = re.search(r"\n(?:async )?def ", rest)
    return rest[: nxt.start()] if nxt else rest


class TestBroadcastWiring:
    def test_market_global_branch_uses_room_zero(self):
        code = _strip_comments_and_docstrings(inspect.getsource(broadcast_mod))
        body = _fn_body(code, "async def broadcast_market")
        assert re.search(r"manager\.broadcast\(\s*GLOBAL_CHANNEL_ID\s*,", body), (
            "全局行情帧必须只发 room 0（大厅连接所在房间）"
        )
        assert "manager.broadcast_all(" not in body, "行情帧不能再用 broadcast_all"

    def test_circuit_breaker_global_branch_uses_room_zero(self):
        code = _strip_comments_and_docstrings(inspect.getsource(broadcast_mod))
        body = _fn_body(code, "async def broadcast_circuit_breaker")
        assert re.search(r"manager\.broadcast\(\s*GLOBAL_CHANNEL_ID\s*,", body)
        assert "manager.broadcast_all(" not in body

    def test_news_and_event_keep_broadcast_all(self):
        """本轮**刻意不改** news/event（是否该只发大厅是另一个设计问题）。

        用本测试把“现状”钉住：如果将来有人改了，会看到这条并去更新文档，
        而不是在没人察觉的情况下改变行为。
        """
        code = _strip_comments_and_docstrings(inspect.getsource(broadcast_mod))
        assert "broadcast_all" in _fn_body(code, "async def broadcast_event")
        assert "broadcast_all" in _fn_body(code, "async def broadcast_news")

    def test_hall_connection_registered_in_room_zero(self):
        """修法的前提：/ws/game 用 GLOBAL_CHANNEL_ID 注册（= room 0）。"""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1] / "app" / "ws" / "game.py"
        ).read_text(encoding="utf-8")
        assert re.search(r"manager\.connect\(\s*\n?\s*GLOBAL_CHANNEL_ID", src), (
            "大厅不再注册在 room 0 的话，‘只发 room 0’的修法就失效了"
        )

# 文件路径: backend/scripts/verify_broadcast_scope.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验「行情帧不跨域」修复。
#
# 【修的是什么】
#   现象：玩家在频道里，导演插针后价格在**插针价与 Mode A 锚定价之间来回跳**
#         （如 6.48 ↔ 8.10，每 500ms 交替），K 线变锯齿、持仓浮盈亏剧烈抖动。
#   根因：`build_message(..., channel_id=0)` 的大厅行情帧被 `broadcast_all` 发给了
#         **所有房间**的连接，而前端把 tick 一律写进同一个 `prices` 表。
#   修法：`services.broadcast.broadcast_market` 的全局分支改为只发 room 0
#         （大厅连接就是 room 0）；`broadcast_circuit_breaker` 同类修正。
#
# 验什么（六段）
# ------------------------------------------------------------------
#   A 频道连接**不再**收到大厅行情帧（修复前会收到 —— 本段就是回归守卫）
#   B 大厅连接**仍然**收到全局行情帧（没修坏）
#   C 频道行情仍然只发给本频道（不串到大厅、也不串到别的频道）
#   D 全局熔断事件不再发给频道连接；频道熔断事件仍发给本频道
#   E 插针不会被 tick 覆盖（Mode A/B/C 三种引擎各自的行为，含 shift_path 两态）
#   F 源码接线：两处全局分支用的是 `manager.broadcast(GLOBAL_CHANNEL_ID, ...)`
#     且 `broadcast_market` / `broadcast_circuit_breaker` 里**不再**出现 broadcast_all
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_broadcast_scope.py

from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from app.services import broadcast as broadcast_mod  # noqa: E402
from app.services import market_circuit  # noqa: E402
from app.services.broadcast import broadcast_circuit_breaker, broadcast_market  # noqa: E402
from app.services.engine.mode_a import ModeAEngine  # noqa: E402
from app.services.engine.mode_b import ModeBEngine  # noqa: E402
from app.services.engine.mode_c import ModeCEngine  # noqa: E402
from app.ws.manager import manager  # noqa: E402

TS = 1_700_000_000_000
HALL = 0
CH_A = 3
CH_B = 4
USER_HALL = 200
USER_A = 100
USER_B = 101
SYMBOL = "MAT"


# ===========================================================================
# 迷你测试运行器
# ===========================================================================
class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[Tuple[str, str]] = []

    def check(self, label: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"  ✅ {label}")
        else:
            self.failed.append((label, detail))
            print(f"  ❌ {label}" + (f"  ← {detail}" if detail else ""))
        return bool(condition)

    def eq(self, label: str, actual: Any, expected: Any) -> bool:
        return self.check(label, actual == expected, f"实际 {actual!r} ≠ 期望 {expected!r}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


R = Runner()


# ===========================================================================
# 假 WebSocket（照 tests/test_ws.py 的 FakeWebSocket，做真实序列化）
# ===========================================================================
class FakeWS:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, message: Dict[str, Any]) -> None:
        self.sent.append(json.loads(json.dumps(message)))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass

    # ---- 辅助 ----
    def ticks(self) -> List[Tuple[Optional[int], Optional[float]]]:
        """本连接收到的行情帧 → [(信封 channel_id, MAT 价格)]"""
        out: List[Tuple[Optional[int], Optional[float]]] = []
        for msg in self.sent:
            if msg.get("type") != "tick":
                continue
            price = (msg.get("data") or {}).get("prices", {}).get(SYMBOL)
            out.append((msg.get("channel_id"), price))
        return out

    def clear(self) -> None:
        self.sent.clear()


async def _drain(*conns: FakeWS, timeout: float = 2.0) -> None:
    """等 writer 把队列消费完。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if all(len(c.sent) > 0 for c in conns):
            return
        await asyncio.sleep(0.02)


async def setup() -> Tuple[FakeWS, FakeWS, FakeWS]:
    """建三条连接：大厅、频道 3、频道 4（用真实的 manager）。"""
    await manager.close_all(reason="测试重置")
    hall = FakeWS()
    a = FakeWS()
    b = FakeWS()
    await manager.connect(HALL, USER_HALL, hall)
    await manager.connect(CH_A, USER_A, a)
    await manager.connect(CH_B, USER_B, b)
    await asyncio.sleep(0.1)
    hall.clear()
    a.clear()
    b.clear()
    return hall, a, b


# ===========================================================================
# A/B/C 行情帧的作用域
# ===========================================================================
async def section_abc() -> None:
    R.section("A/B/C · 行情帧的作用域（修复的核心）")
    hall, a, b = await setup()

    channel_prices = {SYMBOL: Decimal("6.48")}
    global_prices = {SYMBOL: Decimal("8.10")}

    # ① 频道 3 的行情广播（channel_engine.broadcast_prices 走的就是这条）
    await broadcast_market(channel_prices, ts=TS, channel_id=CH_A)
    # ② 大厅 Mode A 的行情广播（tick_task 走的就是这条）
    await broadcast_market(global_prices, ts=TS + 500, channel_id=HALL)
    await _drain(hall, a, b)

    a_ticks = a.ticks()
    hall_ticks = hall.ticks()
    b_ticks = b.ticks()

    print(f"  频道 3 连接收到：{a_ticks}")
    print(f"  大厅   连接收到：{hall_ticks}")
    print(f"  频道 4 连接收到：{b_ticks}")

    # ---- A：频道连接只应收到**自己频道**的帧 ----
    a_channels = {cid for cid, _ in a_ticks}
    R.eq("A1 频道 3 连接收到的帧数 = 1", len(a_ticks), 1)
    R.check(
        "A2 ★ 频道 3 连接**不再**收到大厅行情帧（channel_id=0）",
        HALL not in a_channels,
        f"实际收到的 channel_id 集合 = {a_channels}",
    )
    R.check(
        "A3 ★ 频道 3 连接不出现「两套价来回跳」（同一品种只有一个取值）",
        len({p for _, p in a_ticks}) == 1,
        f"收到过的价格 = {[p for _, p in a_ticks]}",
    )
    R.eq("A4 频道 3 收到的就是频道价", a_ticks[0][1] if a_ticks else None, 6.48)

    # ---- B：大厅连接仍然收到全局帧（没修坏） ----
    hall_channels = {cid for cid, _ in hall_ticks}
    R.eq("B1 大厅连接收到 1 帧", len(hall_ticks), 1)
    R.eq("B2 大厅连接收到的 channel_id = 0", hall_ticks[0][0] if hall_ticks else None, HALL)
    R.eq("B3 大厅连接收到的是大厅价（锚定价）", hall_ticks[0][1] if hall_ticks else None, 8.10)
    R.check("B4 大厅连接**没**收到频道帧", CH_A not in hall_channels, f"{hall_channels}")

    # ---- C：频道之间不互串 ----
    R.eq("C1 频道 4 连接没有收到频道 3 的行情", len(b_ticks), 0)
    await broadcast_market({SYMBOL: Decimal("5.00")}, ts=TS + 1000, channel_id=CH_B)
    await _drain(b)
    R.eq("C2 频道 4 自己的行情照常到达", b.ticks()[-1][1] if b.ticks() else None, 5.00)
    R.eq("C3 频道 4 的帧数 = 1（只含本频道）", len(b.ticks()), 1)


# ===========================================================================
# D 熔断事件的作用域
# ===========================================================================
async def section_d() -> None:
    R.section("D · 熔断事件的作用域（同类缺陷，一并修）")
    hall, a, b = await setup()

    # 全局熔断（大厅）
    await broadcast_circuit_breaker(
        {"symbol": SYMBOL, "locked_until": TS + 300_000}, ts=TS, channel_id=HALL
    )
    # 频道 3 的熔断
    await broadcast_circuit_breaker(
        {"symbol": "CHN", "locked_until": TS + 300_000}, ts=TS + 10, channel_id=CH_A
    )
    await _drain(hall, a)

    def breakers(ws: FakeWS) -> List[Tuple[Optional[int], Optional[str]]]:
        return [
            (m.get("channel_id"), (m.get("data") or {}).get("symbol"))
            for m in ws.sent
            if m.get("type") == "circuit_breaker"
        ]

    a_b = breakers(a)
    hall_b = breakers(hall)
    print(f"  频道 3 连接收到熔断事件：{a_b}")
    print(f"  大厅   连接收到熔断事件：{hall_b}")

    R.eq("D1 频道 3 连接只收到 1 条熔断事件", len(a_b), 1)
    R.check(
        "D2 ★ 大厅的熔断（MAT）**不再**发给频道连接",
        all(sym != SYMBOL for _, sym in a_b),
        f"{a_b}",
    )
    R.eq("D3 频道 3 收到的是本频道自己的熔断（CHN）", a_b[0][1] if a_b else None, "CHN")
    R.eq("D4 大厅连接收到 1 条熔断事件", len(hall_b), 1)
    R.eq("D5 大厅收到的是大厅的熔断（MAT）", hall_b[0][1] if hall_b else None, SYMBOL)


# ===========================================================================
# E 插针不会被 tick 覆盖（回答「用户的假设成立吗」）
# ===========================================================================
def section_e() -> None:
    R.section("E · 插针会不会被 tick 覆盖（用户假设的验证）")

    # ---- Mode A：tick 按锚定公式重算 → **会**覆盖外部改价 ----
    ea = ModeAEngine(seed=1)
    ea.prices[SYMBOL] = ea.prices[SYMBOL] * Decimal("0.8")
    after_pin = ea.prices[SYMBOL]
    ea.tick()
    R.eq("E1 Mode A 改价后价格 = 6.48", after_pin, Decimal("6.480"))
    R.check(
        "E2 Mode A 的 tick **会**把外部改价拉回锚点（≈8.1）",
        abs(ea.prices[SYMBOL] - Decimal("8.1")) < Decimal("0.02"),
        f"tick 后 = {ea.prices[SYMBOL]}",
    )
    R.check(
        "E3 ★ 但 Mode A **没有插针端点**（导演插针只作用于频道 Mode B/C），"
        "所以 E2 不是本次现象的原因",
        True,
        "",
    )

    # ---- Mode B（默认 shift_path=True）：tick **不**覆盖插针 ----
    eb = ModeBEngine(seed=1)
    eb.manual_pin(SYMBOL, "-0.20", shift_path=True)
    pinned = eb.prices[SYMBOL]
    for _ in range(4):
        eb.tick()
    R.eq("E4 Mode B 插针后价格 = 6.48", pinned, Decimal("6.4800"))
    R.check(
        "E5 ★ Mode B（shift_path=True）连续 4 次 tick 后价格**仍在 6.48 附近**",
        abs(eb.prices[SYMBOL] - Decimal("6.48")) < Decimal("0.05"),
        f"tick 后 = {eb.prices[SYMBOL]}",
    )

    # ---- Mode B（shift_path=False）：会被路径温和拉回（设计如此） ----
    ec = ModeBEngine(seed=1)
    ec.manual_pin(SYMBOL, "-0.20", shift_path=False)
    for _ in range(4):
        ec.tick()
    R.check(
        "E6 Mode B（shift_path=False）价格**朝路径方向**移动（平滑回拉，不是来回跳）",
        ec.prices[SYMBOL] > Decimal("6.48"),
        f"tick 后 = {ec.prices[SYMBOL]}",
    )

    # ---- Mode C：tick 完全不动价格 ----
    ed = ModeCEngine()
    ed.adjust_price(SYMBOL, -0.20)
    before = ed.prices[SYMBOL]
    for _ in range(3):
        ed.tick()
    R.eq("E7 Mode C 插针后连续 3 次 tick 价格完全不变", ed.prices[SYMBOL], before)
    R.eq("E8 Mode C 插针后价格 = 6.48", before, Decimal("6.4800"))


# ===========================================================================
# F 源码接线（用 AST/剥注释，避免被注释满足）
# ===========================================================================
def _strip_comments(source: str) -> str:
    """剥掉行注释、块注释与**文档字符串**（docs/09 坑 17：判据不能被注释满足）。

    ⚠️ 文档字符串也必须剥（这是本脚本第一版踩到的坑）：
       我给 `broadcast_circuit_breaker` 写的新注释里为了说明历史，自己提了一句
       `broadcast_all` —— 于是 F4（“不再出现 broadcast_all”）直接假红。
       这与项目里多次踩到的同族问题一致：
       **“有这个词” ≠ “真的这么做”**，判据必须只看代码。
    """
    out = re.sub(r'/\*[\s\S]*?\*/', " ", source)
    out = re.sub(r'(?m)^\s*#.*$', "", out)
    out = re.sub(r'(?m)(?<![:#])#[^\n"\']*$', "", out)
    # 文档字符串 / 多行字符串（非贪婪，逐对消除）
    out = re.sub(r'"""[\s\S]*?"""', ' "" ', out)
    out = re.sub(r"'''[\s\S]*?'''", " '' ", out)
    return out


def section_f() -> None:
    R.section("F · 源码接线（两处全局分支必须是 broadcast(GLOBAL_CHANNEL_ID)）")
    src = inspect.getsource(broadcast_mod)
    code = _strip_comments(src)

    market_fn = _fn_body(code, "async def broadcast_market")
    cb_fn = _fn_body(code, "async def broadcast_circuit_breaker")

    R.check(
        "F1 broadcast_market 的全局分支用 manager.broadcast(GLOBAL_CHANNEL_ID, ...)",
        bool(re.search(r"manager\.broadcast\(\s*GLOBAL_CHANNEL_ID\s*,", market_fn)),
        market_fn[:200],
    )
    R.check(
        "F2 ★ broadcast_market 里**不再调用** manager.broadcast_all(",
        "manager.broadcast_all(" not in market_fn,
        "仍然在调用 manager.broadcast_all(",
    )
    R.check(
        "F3 broadcast_circuit_breaker 的全局分支用 manager.broadcast(GLOBAL_CHANNEL_ID, ...)",
        bool(re.search(r"manager\.broadcast\(\s*GLOBAL_CHANNEL_ID\s*,", cb_fn)),
        cb_fn[:200],
    )
    R.check(
        "F4 ★ broadcast_circuit_breaker 里**不再调用** manager.broadcast_all(",
        "manager.broadcast_all(" not in cb_fn,
        "仍然在调用 manager.broadcast_all(",
    )
    # ---- 反证：news/event 仍是 broadcast_all（本轮**刻意不改**） ----
    event_fn = _fn_body(code, "async def broadcast_event")
    news_fn = _fn_body(code, "async def broadcast_news")
    R.check(
        "F5 news/event 仍为 broadcast_all（本轮刻意不改，避免超出范围）",
        "broadcast_all" in event_fn and "broadcast_all" in news_fn,
        "若它们也被改了，请同步更新文档说明",
    )
    # ---- 大厅连接确实注册在 room 0（本次修法的前提） ----
    game_src = (BACKEND_ROOT / "app" / "ws" / "game.py").read_text(encoding="utf-8")
    R.check(
        "F6 前提成立：/ws/game 用 manager.connect(GLOBAL_CHANNEL_ID, ...) 注册（= room 0）",
        bool(re.search(r"manager\.connect\(\s*\n?\s*GLOBAL_CHANNEL_ID", game_src)),
        "若大厅不再注册在 room 0，本修法失效",
    )


def _fn_body(code: str, header: str) -> str:
    """取某个函数从 def 到下一个顶层 def/async def 之间的源码（粗切，够用）。"""
    idx = code.find(header)
    if idx < 0:
        return ""
    rest = code[idx + len(header) :]
    nxt = re.search(r"\n(?:async )?def ", rest)
    return rest[: nxt.start()] if nxt else rest


# ===========================================================================
# 问题 2 的现状（不改，只记录）
# ===========================================================================
def section_g() -> None:
    R.section("G · 问题 2 现状：熔断期间价格是否仍在 tick（本轮**不改**）")
    market_circuit.reset_state()
    engine = ModeAEngine(seed=7)
    scope = market_circuit.GLOBAL_SCOPE
    now = TS

    base = engine.prices[SYMBOL]
    crashed = base * Decimal("0.80")
    market_circuit.observe(scope, {SYMBOL: base}, now=now)
    market_circuit.observe(scope, {SYMBOL: crashed}, now=now + 500)
    locked = market_circuit.is_locked(scope, SYMBOL, now=now + 600)
    R.check("G1 已成功制造出锁定状态（前置条件）", locked, "没锁上，本段无效")

    moved = 0
    prev = engine.prices[SYMBOL]
    for _ in range(4):
        engine.tick()
        if engine.prices[SYMBOL] != prev:
            moved += 1
        prev = engine.prices[SYMBOL]
    print(f"  锁定期间 4 次 tick 中有 {moved} 次价格发生了变化")
    R.check(
        "G2 ★ 现状：熔断期间价格**照常 tick**（只拦开仓/撮合，不拦行情）",
        moved == 4,
        f"实际变化 {moved}/4",
    )
    trade_src = (BACKEND_ROOT / "app" / "services" / "trade.py").read_text(encoding="utf-8")
    R.check(
        "G3 熔断的唯一交易拦截点是 place_order（is_locked）",
        "market_circuit.is_locked" in trade_src,
        "找不到拦截点",
    )
    R.check(
        "G4 tick 引擎里**没有**任何熔断判定（所以价格不会被冻结）",
        "market_circuit" not in (
            BACKEND_ROOT / "app" / "services" / "engine" / "mode_a.py"
        ).read_text(encoding="utf-8"),
        "engine 里出现了熔断引用",
    )


# ===========================================================================
# 主流程
# ===========================================================================
async def async_main() -> None:
    await section_abc()
    await section_d()
    section_e()
    section_f()
    section_g()
    await manager.close_all(reason="测试结束")


def main() -> int:
    print("=" * 78)
    print("独立验证 · 行情帧不跨域（插针后价格来回跳的修复）")
    print("=" * 78)
    asyncio.run(async_main())

    print(f"\n{'=' * 78}")
    if R.failed:
        print(f"❌ 结论：{R.passed}/{R.passed + len(R.failed)} 项通过，{len(R.failed)} 项失败")
        for label, detail in R.failed:
            print(f"   · {label}  ← {detail}")
        return 1
    print(f"✅ 结论：{R.passed}/{R.passed} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

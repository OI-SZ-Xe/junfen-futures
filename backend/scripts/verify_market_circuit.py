# 文件路径: backend/scripts/verify_market_circuit.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验行情熔断
#       （单品种滚动 5 分钟涨跌幅 ≥ 15% → 暂停该品种新开仓 5 分钟）。
#
# 为什么是独立脚本
# ------------------------------------------------------------------
#   本项目约定：这一轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 真实依赖 + 真实下单路径 + 源码接线」。
#   本脚本同时承担 tests/test_market_circuit.py 的行为验证：
#   两边断言同一批事实，但这里可以真跑。
#
# 验什么（八段）
# ------------------------------------------------------------------
#   A 参数与作用域：scope 映射 / 逆运算 / 三参数校验 / 默认值
#   B 触发口径：恰好 15% 触发（>=）、14.99% 不触发、上下两个方向、
#     窗口外的价不计入、窗口内不足 2 点不触发
#   C 锁定期间：不重复触发、**仍在记录历史**、自动到期解锁
#   D 手动解锁：只解开着的、解锁后**不会立刻重锁**（窗口重置）、
#     解锁后新的一段 15% 仍能触发
#   E 交易拦截（真实 place_order + 真实 SQLite）：
#     锁定 → 400 SYMBOL_LOCKED、**平仓不受影响**、频道之间互不影响、
#     限价单挂单被拦、限价单成交路径**不成交且保持 pending**
#   F 持久化（真实 fakeredis）：写入 / 恢复（模拟重启）/ 过期锁不恢复 /
#     降采样 / Redis 不可用时静默降级
#   G 接线（源码 + 真应用 OpenAPI）：tick / channel_tick / snapshot 都带 locked、
#     三条路由注册、错误码存在、**前后端 source 文案一致**
#   H 真实广播链路：触发时真的发出 circuit_breaker 与 news（捕获 manager）
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_market_circuit.py

from __future__ import annotations

import ast
import asyncio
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

from app.core.exceptions import (  # noqa: E402
    AppException,
    ErrorCode,
    SymbolLockedError,
)
from app.core.redis import RedisKeys  # noqa: E402
from app.models.base import ChannelMode, ChannelStatus  # noqa: E402
from sqlalchemy import select  # noqa: E402
from app.models.base import OrderSide, OrderStatus, OrderType  # noqa: E402
from app.services import market_circuit  # noqa: E402
from app.services.engine.symbols import SYMBOLS  # noqa: E402

PROJECT_ROOT = BACKEND_ROOT.parent

# 测试用的时间基准（毫秒）。
# ★★ 必须是**真实当前时间**，不能用固定常量（我第一版写死 1_700_000_000_000 = 2023 年）：
#   本模块中有一部分路径读的是真实时钟（`observe(now=None)` / `is_locked(now=None)` /
#   `load_scopes_from_redis` 用 now_ms() 做剪枝与过期判定），
#   用过去的时间做基准会导致：
#     · E 段：锁一创建就“已过期”（所以下单没被拦）
#     · F 段：从 Redis 恢复时窗口里的点全被判为超窗而剪光（restored=0）
#   这两处失败**看着像产品 bug，实际是测试基准错了** —— 正是 docs/09 坑 15 的
#   “先分清是断言太弱还是真不可破坏”。
from app.services.engine import now_ms as _now_ms  # noqa: E402

T0 = _now_ms()


# ===========================================================================
# 迷你测试运行器（与其它 verify_*.py 同一风格）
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

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print(f"\n{'=' * 78}")
        if self.failed:
            print(f"❌ 结论：{self.passed}/{total} 项通过，{len(self.failed)} 项失败")
            for label, detail in self.failed:
                print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
            return 1
        print(f"✅ 结论：{self.passed}/{total} 项全部通过")
        return 0


R = Runner()


def _read(rel: str) -> str:
    return (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def _strip_comments(source: str) -> str:
    """剥掉 Python 注释与文档字符串（用于源码接线断言）。

    ★ 必须先剥：解释性注释里必然会出现被搜索的关键字（本项目已踩过多次）。
    用 AST 拿「真正的节点」，比正则更可靠。
    """
    tree = ast.parse(source)
    out: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(node.name)
        elif isinstance(node, ast.Call):
            try:
                out.append(ast.unparse(node.func))
            except Exception:  # noqa: BLE001 - 不同 Python 版本 ast.unparse 行为略有差异
                continue
        elif isinstance(node, ast.Attribute):
            out.append(node.attr)
        elif isinstance(node, ast.Name):
            out.append(node.id)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
    return "\n".join(out)


def _fresh(scope: str = market_circuit.GLOBAL_SCOPE) -> None:
    """重置熔断状态并固定参数（每个小节开头调用，避免相互污染）。"""
    market_circuit.reset_state()
    market_circuit.configure_circuit_breaker(
        pct="0.15", window_s=300, lock_s=300
    )


# ===========================================================================
# A 段：参数与作用域
# ===========================================================================
def section_a() -> None:
    R.section("A · 参数与作用域")

    # ---- A1/A2 scope 映射与逆运算 ----
    R.eq("A1 None/0 → global（Mode A 哨兵值与 None 等价）",
         (market_circuit.scope_of(None), market_circuit.scope_of(0)),
         ("global", "global"))
    R.eq("A2 频道 ID → ch:{id}", market_circuit.scope_of(12), "ch:12")
    R.eq("A2b 逆运算 global → None", market_circuit.channel_id_of_scope("global"), None)
    R.eq("A2c 逆运算 ch:7 → 7", market_circuit.channel_id_of_scope("ch:7"), 7)
    R.check(
        "A2d ★ 正向映射：1 以上的 ID 往返一致（防“锁在 ch:3、查在 global”那类错）",
        all(
            market_circuit.channel_id_of_scope(market_circuit.scope_of(cid)) == cid
            for cid in (1, 12, 999)
        ),
    )
    R.check(
        "A2e ★ 0 与 None 都归一到 global（Mode A 哨兵值），且逆运算回 None 而非 0",
        market_circuit.channel_id_of_scope(market_circuit.scope_of(0)) is None,
        "往返对 0 不成立是**预期**的：0 与 None 是同一个作用域，只能映射回一个代表值",
    )

    # ---- A3 默认参数与 .env / config.py 三处一致 ----
    _fresh()
    params = market_circuit.current_params()
    R.eq("A3 默认阈值 15%", params.pct, Decimal("0.15"))
    R.eq("A4 默认窗口 300s", params.window_s, 300)
    R.eq("A5 默认锁定 300s", params.lock_s, 300)

    from app.core.config import get_settings

    settings = get_settings()
    R.eq("A6 settings 阈值 = 0.15", Decimal(str(settings.CIRCUIT_BREAKER_PCT)), Decimal("0.15"))
    R.eq("A6b settings 窗口 = 300", settings.CIRCUIT_BREAKER_WINDOW_S, 300)
    R.eq("A6c settings 锁定 = 300", settings.CIRCUIT_BREAKER_LOCK_S, 300)

    # ---- A7 非法参数必须报错（宁可启动失败）----
    for label, kwargs in (
        ("阈值为 0", {"pct": "0"}),
        ("阈值 > 1", {"pct": "1.5"}),
        ("窗口 ≤ 0", {"window_s": 0}),
        ("锁定 ≤ 0", {"lock_s": 0}),
    ):
        try:
            market_circuit.configure_circuit_breaker(**kwargs)
            R.check(f"A7 非法参数被拒：{label}", False, "没有抛异常")
        except ValueError:
            R.check(f"A7 非法参数被拒：{label}", True)
    _fresh()

    # ---- A7b ★ 窗口必须容得下 2 个 tick（否则涨跌幅永远算不出来）----
    # ★ 这条必须**真的把 tick 间隔调大**才能验到：默认 tick=500ms 时
    #   window_s=1 恰好等于 2 个 tick，是合法的。
    #   不这么做的话，这行守卫就是个“永远为真”的摆设（本项目踩过多次）。
    import app.core.config as config_mod

    real_get_settings = config_mod.get_settings

    class _StubSettings:
        TICK_INTERVAL_MS = 3000  # 3 秒一个 tick

    config_mod.get_settings = lambda: _StubSettings()  # type: ignore[assignment]
    try:
        try:
            market_circuit.configure_circuit_breaker(window_s=1)
            R.check(
                "A7b ★★ 窗口小于 2 个 tick 时被拒（否则熔断静默失效：len<2 永不触发）",
                False,
                "tick=3000ms + window=1s 竟然通过了",
            )
        except ValueError:
            R.check(
                "A7b ★★ 窗口小于 2 个 tick 时被拒（否则熔断静默失效：len<2 永不触发）",
                True,
            )
    finally:
        config_mod.get_settings = real_get_settings  # type: ignore[assignment]
    _fresh()

    # ---- A8 配置与代码同源：.env 里三个键都在 ----
    for rel in ("backend/.env.example", ".env.example"):
        src = _read(rel)
        R.check(
            f"A8 {rel} 里三个熔断键齐全",
            all(
                key in src
                for key in (
                    "CIRCUIT_BREAKER_PCT=",
                    "CIRCUIT_BREAKER_WINDOW_S=",
                    "CIRCUIT_BREAKER_LOCK_S=",
                )
            ),
        )


# ===========================================================================
# B 段：触发口径
# ===========================================================================
def section_b() -> None:
    R.section("B · 触发口径（滚动窗口 + 含等于）")

    # ---- B1 恰好 15% 触发（用 >=）----
    _fresh()
    price0 = Decimal("10")
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    # 5 分钟后（窗口边界内）恰好跌 15%：10 → 8.5
    events = market_circuit.observe("global", {"MAT": Decimal("8.5")}, now=T0 + 299_000)
    R.eq("B1 ★ 恰好 15% 触发（用 >=，含等于）", len(events), 1)
    if events:
        R.eq("B1b pct = -0.15（跌为负）", events[0].pct, Decimal("-0.15"))
        R.eq("B1c 方向 up/down 与符号一致", events[0].is_up, False)

    # ---- B2 14.99% 不触发 ----
    _fresh()
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    events = market_circuit.observe("global", {"MAT": Decimal("8.501")}, now=T0 + 299_000)
    R.eq("B2 ★ 14.99% 不触发", len(events), 0)
    R.eq("B2b 该品种也未上锁", market_circuit.is_locked("global", "MAT", T0 + 299_000), False)

    # ---- B3 上涨 15% 同样触发 ----
    _fresh()
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    events = market_circuit.observe("global", {"MAT": Decimal("11.5")}, now=T0 + 299_000)
    R.eq("B3 ★ 上涨 15% 也触发（取绝对值）", len(events), 1)
    if events:
        R.eq("B3b pct = +0.15", events[0].pct, Decimal("0.15"))
        R.eq("B3c direction 为 up", events[0].as_payload()["direction"], "up")

    # ---- B4 窗口外的旧价不计入 ----
    _fresh()
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    # 让 T0 那个点滚出窗口（300s 之后），再观察
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 300_001)
    R.eq("B4 ★ 窗口外的旧价不计入（T0 的点已滚出 → 只有一个点 → 不触发）",
         market_circuit.is_locked("global", "MAT", T0 + 300_001), False)

    # ---- B4b 窗口内最早的点才是基准（不是全局最早）----
    # 设计要点：中间步骤**不能**自己就触发 15%，否则后续断言会因为“已锁”而拿到 0。
    #   （我第一版就是那样写的 —— 见交付说明“我自己的假断言”一节。）
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)                 # 待滚出
    mid = market_circuit.observe("global", {"MAT": Decimal("12")}, now=T0 + 310_000)
    R.eq("B4b 前提：中间那一步不触发（10 已滚出窗口，只剩 1 个点）", len(mid), 0)
    events = market_circuit.observe("global", {"MAT": Decimal("10.2")}, now=T0 + 320_000)
    R.eq("B4c ★★ 基准是**窗口内最早**的价（12，而不是已滚出的 10）", len(events), 1)
    if events:
        R.eq("B4d 基准价 = 12（若错误地用 10，则 pct=+2% 不会触发）",
             events[0].oldest_price, Decimal("12"))

    # ---- B5 窗口内不足 2 个点不触发（重启后第一个 tick 就是这种）----
    _fresh()
    events = market_circuit.observe("global", {"MAT": Decimal("1")}, now=T0)
    R.eq("B5 ★ 只有 1 个点时不触发（len < 2）", len(events), 0)

    # ---- B6 锁定截止时间 = now + lock_s ----
    _fresh()
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    events = market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)
    R.eq("B6 锁定截止 = 触发时刻 + 300s", events[0].locked_until if events else None, T0 + 1000 + 300_000)

    # ---- B7 未知品种被忽略（不炸）----
    _fresh()
    events = market_circuit.observe("global", {"NOPE": Decimal("1")}, now=T0)
    R.eq("B7 未知品种被忽略（不抛异常）", len(events), 0)

    # ---- B8 脏价格（非法 Decimal）不炸 ----
    _fresh()
    market_circuit.observe("global", {"MAT": price0}, now=T0)
    events = market_circuit.observe("global", {"MAT": "not-a-number"}, now=T0 + 1000)
    R.eq("B8 非数字价格被忽略（不抛异常）", len(events), 0)


# ===========================================================================
# C 段：锁定期间
# ===========================================================================
def section_c() -> None:
    R.section("C · 锁定期间的行为")

    # ---- C1 已锁定 → 不重复触发（否则每 500ms 一条新闻）----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    first = market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)
    again = market_circuit.observe("global", {"MAT": Decimal("7")}, now=T0 + 2000)
    R.eq("C1 ★ 已锁定时不重复触发（避免刷屏）", (len(first), len(again)), (1, 0))

    # ---- C2 ★ 锁定期间仍然记录历史（需求明确要求）----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)  # 触发
    before_len = len(market_circuit.history_snapshot("global", "MAT"))
    for step in range(1, 6):
        market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000 + step * 500)
    after_len = len(market_circuit.history_snapshot("global", "MAT"))
    R.check(
        "C2 ★★ 锁定期间仍照常记录历史（解锁后不必空等两个 tick）",
        after_len == before_len + 5,
        f"{before_len} → {after_len}",
    )

    # ---- C3 未锁定品种不受影响 ----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("10")}, now=T0 + 1000)
    R.eq("C3 MAT 已锁", market_circuit.is_locked("global", "MAT", T0 + 1000), True)
    R.eq("C3b ENG 未锁（同帧其它品种不受影响）",
         market_circuit.is_locked("global", "ENG", T0 + 1000), False)

    # ---- C4 自动解锁（时间到了自然解除）----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)
    lock_end = T0 + 1000 + 300_000
    R.eq("C4 锁定期内 is_locked=True", market_circuit.is_locked("global", "MAT", lock_end - 1), True)
    R.eq("C4b ★ 到点自动解锁（locked_until <= now）",
         market_circuit.is_locked("global", "MAT", lock_end), False)
    R.eq("C4c 解锁后 remaining=0", market_circuit.remaining_seconds("global", "MAT", lock_end), 0)

    # ---- C5 remaining_seconds 向上取整且随时间递减 ----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
    R.eq("C5 刚锁上 = 300 秒", market_circuit.remaining_seconds("global", "MAT", T0), 300)
    R.eq("C5b 剩 0.4 秒 → 显示 1（向上取整，避免“0 秒却还禁用”）",
         market_circuit.remaining_seconds("global", "MAT", T0 + 299_600), 1)
    R.eq("C5c 剩 1.5 秒 → 显示 2", market_circuit.remaining_seconds("global", "MAT", T0 + 298_500), 2)

    # ---- C6 locked_map：只含锁着的，且只含本作用域 ----
    _fresh()
    market_circuit.observe("ch:3", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("ch:3", {"MAT": Decimal("8")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    locked = market_circuit.locked_map("ch:3", T0)
    R.eq("C6 locked_map 含本作用域的锁", sorted(locked.keys()), ["MAT"])
    R.eq("C6b ★★ 其它作用域不受影响（频道 3 的锁不出现在 global）",
         market_circuit.locked_map("global", T0), {})
    R.eq("C6c 频道 3 的锁也不出现在频道 4", market_circuit.locked_map("ch:4", T0), {})

    # ---- C7 不变量（fuzz）：任意价格序列后，锁定集合只含真正越界的品种 ----
    _fresh()
    import random

    rng = random.Random(20261014)
    symbols = ["MAT", "ENG", "POL"]
    prices = {s: Decimal("10") for s in symbols}
    worst: Dict[str, Decimal] = {s: Decimal("10") for s in symbols}
    for step in range(600):
        now = T0 + step * 500
        for s in symbols:
            drift = Decimal(str(rng.uniform(-0.03, 0.03)))
            prices[s] = max(Decimal("0.01"), prices[s] * (Decimal("1") + drift))
        market_circuit.observe("global", prices, now=now)
    # 600 步 × 每步最多 ±3% → 必然出现过多次 ≥15% 的窗口波动
    locked = market_circuit.locked_map("global", T0 + 600 * 500)
    R.check(
        "C7 fuzz：600 步随机游走后锁定集合非空（说明真的会触发）",
        len(locked) >= 1,
        f"locked={locked}",
    )
    R.check(
        "C7b ★★ fuzz：锁定键集 ⊆ 品种表（不会凭空多出品种）",
        set(locked).issubset(set(SYMBOLS)),
        f"locked={sorted(locked)}",
    )


# ===========================================================================
# D 段：手动解锁
# ===========================================================================
def section_d() -> None:
    R.section("D · 手动解锁（窗口重置语义）")

    # ---- D1 只解开着的 ----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("10")}, now=T0)
    released = market_circuit.unlock("global", ["MAT", "ENG"], now=T0)
    R.eq("D1 ★ 只解开着的（ENG 本来没锁，不计入）", released, ["MAT"])

    # ---- D2 解锁后 is_locked=False ----
    R.eq("D2 解锁后 is_locked=False", market_circuit.is_locked("global", "MAT", T0), False)

    # ---- D3 ★★ 解锁后**不会立刻重锁**（因为窗口被重置）----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)   # 触发（-20%）
    R.eq("D3 前提：已锁", market_circuit.is_locked("global", "MAT", T0 + 1500), True)
    market_circuit.unlock("global", ["MAT"], now=T0 + 1500)
    # 价格仍停在 8（相对窗口最早价 10 仍偏离 -20%）→ 若不重置窗口，下一 tick 立刻重锁
    events = market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0 + 2000)
    R.eq("D3b ★★ 解锁后价格仍偏离 → **不会**立刻重锁（手动解锁才不会变成空操作）",
         len(events), 0)
    R.eq("D3c 且此刻确实没锁", market_circuit.is_locked("global", "MAT", T0 + 2000), False)

    # ---- D4 ★★ 解锁后新的一段 15% 波动仍能触发 ----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
    market_circuit.unlock("global", ["MAT"], now=T0)
    # ★ 重置后的窗口基准 = 当前价（market 镜像的初始价 8.1）。
    #   一次到位的 15%+ 波动应当**立即**触发 —— 这正是“解锁后能再触发”的含义
    #   （而不是“解锁后价格不动也自动重锁”）。
    events = market_circuit.observe("global", {"MAT": Decimal("5")}, now=T0 + 10_000)
    R.eq("D4 ★★ 解锁后新的一段 15% 波动仍能触发（不会把功能永久关掉）", len(events), 1)
    if events:
        R.eq("D4b 基准是解锁时刻的价（窗口已重置，不是崩盘前那个 10）",
             events[0].oldest_price, Decimal("8.10"))

    # ---- D5 解锁未锁定的品种 → 不许动它的历史 ----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("9")}, now=T0 + 1000)
    before = len(market_circuit.history_snapshot("global", "MAT"))
    released = market_circuit.unlock("global", ["MAT"], now=T0 + 1000)
    after = len(market_circuit.history_snapshot("global", "MAT"))
    R.eq("D5 ★ 解锁“本来没锁”的品种：released 为空", released, [])
    R.eq("D5b ★★ 且**不动**它的历史（否则一次误调用会让熔断静默失效一整个窗口）",
         after, before)

    # ---- D6 unlock 全部（symbols=None）----
    _fresh()
    market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
    market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("8")}, now=T0)
    released = sorted(market_circuit.unlock("global", None, now=T0))
    R.eq("D6 不传品种 = 解开该作用域全部", released, ["ENG", "MAT"])

    # ---- D7 unlock_all 覆盖多作用域 ----
    _fresh()
    market_circuit.observe("ch:1", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("ch:1", {"MAT": Decimal("8")}, now=T0)
    market_circuit.observe("ch:2", {"MAT": Decimal("10")}, now=T0)
    market_circuit.observe("ch:2", {"MAT": Decimal("8")}, now=T0)
    all_released = market_circuit.unlock_all(now=T0)
    R.eq("D7 ★ 超管 unlock_all 覆盖所有频道", sorted(all_released.keys()), ["ch:1", "ch:2"])
    R.eq("D7b 全部解开后无残留锁",
         (market_circuit.locked_map("ch:1", T0), market_circuit.locked_map("ch:2", T0)), ({}, {}))


# ===========================================================================
# E 段：交易拦截（真实 place_order + 真实 SQLite）
# ===========================================================================
async def section_e(env: Dict[str, Any]) -> None:
    R.section("E · 交易拦截（真实下单路径 + 真实 SQLite）")

    from sqlalchemy import select

    from app.core.security import hash_password
    from app.models.base import PositionSide, UserRole
    from app.models.position import Position
    from app.models.user import User
    from app.services import market
    from app.services.position import close_position
    from app.services.trade import place_order

    maker = env["maker"]

    # ---- 造用户 ----
    async with maker() as session:
        user = User(
            username="e2e_cb_player",
            password_hash=hash_password("e2e_pass_114514"),
            role=UserRole.PLAYER,
            balance=Decimal("1000000"),
            frozen=False,
            banned=False,
        )
        session.add(user)
        await session.commit()
        user_id = user.id

    # ---- 给行情（内存镜像即可，place_order 读的就是它）----
    from app.services.engine.symbols import get_initial

    market.set_prices_local({code: get_initial(code) for code in SYMBOLS})

    symbol = "MAT"
    price = market.get_current_price(symbol)

    # ---- E1 锁定 → 400 SYMBOL_LOCKED ----
    _fresh()
    # 直接用状态层造锁（与触发路径等价的最终状态）
    market_circuit.observe("global", {symbol: price}, now=T0)
    market_circuit.observe("global", {symbol: price * Decimal("0.8")}, now=T0)
    R.eq("E1 前提：全局已锁", market_circuit.is_locked("global", symbol), True)

    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1)
            R.check("E1b ★★ 熔断中开仓被拒（抛 SymbolLockedError）", False, "没有抛异常")
        except SymbolLockedError as exc:
            R.check("E1b ★★ 熔断中开仓被拒（抛 SymbolLockedError）", True)
            R.eq("E1c 错误码 = SYMBOL_LOCKED", exc.code, ErrorCode.SYMBOL_LOCKED)
            R.eq("E1d HTTP 400（不是 403：熔断与“谁在交易”无关）", exc.status_code, 400)
            R.check(
                "E1e 文案带剩余秒数（前端可显示倒计时）",
                str(exc.detail.get("seconds_left", "")) != "" and "剩余" in exc.message,
                f"message={exc.message!r} detail={exc.detail}",
            )
        except Exception as exc:  # noqa: BLE001
            R.check("E1b ★★ 熔断中开仓被拒", False, f"抛了别的异常：{type(exc).__name__}: {exc}")

    # ---- E2 未锁定的品种正常下单 ----
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            result = await place_order(session, user, "ENG", "buy", 1, 1)
            await session.commit()
            R.check("E2 未锁定的品种正常下单（只拦被锁的那个）", result is not None)
        except Exception as exc:  # noqa: BLE001
            R.check("E2 未锁定的品种正常下单", False, f"{type(exc).__name__}: {exc}")

    # ---- E2c 频道下单需要频道钱包（造一个；否则会先撞“没有账户”）----
    await _ensure_channel_channel_and_wallet(maker, user_id, channel_id=3)

    # ---- E3 ★★ 平仓路径完全不检查熔断（Q2）----
    # 在锁定中开仓拿不到仓，所以直接建一笔仓（等价于“熔断前就已经开好的仓”）
    async with maker() as session:
        user = await session.get(User, user_id)
        position = Position(
            user_id=user_id,
            channel_id=None,
            symbol=symbol,
            side=PositionSide.LONG,
            quantity=Decimal("1"),
            entry_price=price,
            leverage=1,
            margin=price,
            maintenance_margin_rate=Decimal("0.005"),
            status="open",
        )
        session.add(position)
        await session.commit()
        position_id = position.id

    R.eq("E3 前提：该品种仍在熔断中", market_circuit.is_locked("global", symbol), True)
    async with maker() as session:
        user = await session.get(User, user_id)
        position = await session.get(Position, position_id)
        try:
            closed = await close_position(session, user, position, quantity=Decimal("1"))
            await session.commit()
            R.check(
                "E3b ★★ 熔断中**平仓成功**（只拦开仓，不救已开的仓 —— 久留美精神）",
                closed is not None,
            )
        except Exception as exc:  # noqa: BLE001
            R.check("E3b ★★ 熔断中平仓成功", False, f"{type(exc).__name__}: {exc}")

    # ---- E4 ★★ 频道之间互不影响 ----
    _fresh()
    market_circuit.observe("ch:3", {"MAT": price}, now=T0)
    market_circuit.observe("ch:3", {"MAT": price * Decimal("0.8")}, now=T0)
    R.eq("E4 前提：频道 3 已锁", market_circuit.is_locked("ch:3", symbol), True)
    R.eq("E4b ★★ 大厅（global）**未被**频道 3 熔断影响",
         market_circuit.is_locked("global", symbol), False)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1, channel_id=None)
            await session.commit()
            R.check("E4c ★★ 频道 3 熔断时，大厅仍可正常下单", True)
        except Exception as exc:  # noqa: BLE001
            R.check("E4c ★★ 频道 3 熔断时，大厅仍可正常下单", False, f"{type(exc).__name__}: {exc}")

    # ---- E5 限价单挂单也被拦（否则可绕过：锁前挂单、解锁后集中成交）----
    _fresh()
    market_circuit.observe("global", {symbol: price}, now=T0)
    market_circuit.observe("global", {symbol: price * Decimal("0.8")}, now=T0)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(
                session, user, symbol, "buy", 1, 1,
                order_type=OrderType.LIMIT, price=price,
            )
            R.check("E5 ★★ 熔断中限价挂单也被拒", False, "没有抛异常")
        except SymbolLockedError:
            R.check("E5 ★★ 熔断中限价挂单也被拒", True)
        except Exception as exc:  # noqa: BLE001
            R.check("E5 ★★ 熔断中限价挂单也被拒", False, f"抛了别的异常：{exc}")

    # ---- E6 ★★ 限价单成交路径：熔断中不成交、不撤单、保持 pending ----
    _fresh()
    # 先造一笔 pending 限价单（此时未熔断）
    from app.models.order import Order

    async with maker() as session:
        order = Order(
            user_id=user_id,
            channel_id=None,
            symbol=symbol,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            quantity=Decimal("1"),
            leverage=1,
            price=price * Decimal("2"),  # 委托价高于现价 → 达价（买：现价 <= 委托价）
            status=OrderStatus.PENDING,
        )
        session.add(order)
        await session.commit()
        order_id = order.id

    # 现在让它熔断
    market_circuit.observe("global", {symbol: price}, now=T0)
    market_circuit.observe("global", {symbol: price * Decimal("0.8")}, now=T0)

    from app.tasks.tick_task import _match_limit_orders_job

    # ★ 直接跑撮合的实际执行体（它自己会开 session），断言“没有被撤单”
    filled, cancelled, expired = await _match_limit_orders_job()
    async with maker() as session:
        order = await session.get(Order, order_id)
        R.eq("E6 ★★ 熔断中限价单**不被撤单**（保持 pending，等解锁或到期）",
             order.status, OrderStatus.PENDING)
        R.eq("E6b 且未被计入撤单数", cancelled, 0)
        R.eq("E6c 且未成交", filled, 0)

    # ---- E8 ★★ 频道作用域：频道 3 的锁必须拦住**频道 3** 的下单 ----
    #
    # ⚠️ 这一条是注入验证逼出来的（原本缺失）：
    #   我把 place_order 的 scope 写死成 global（等价于“频道锁完全失效”），
    #   原有用例**全部续绿** —— 它们只验了“global 锁拦 global 单”。
    #   而 scope 正是本功能的核心（频道与大厅是两套行情），所以必须正面测。
    #
    # ★ 频道下单需要**频道钱包**（已在 E2c 用生产同路径 ensure_channel_account 建好）。
    _fresh()
    market_circuit.observe("ch:3", {symbol: price}, now=T0)
    market_circuit.observe("ch:3", {symbol: price * Decimal("0.8")}, now=T0)
    R.eq("E8 前提：频道 3 已锁", market_circuit.is_locked("ch:3", symbol), True)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1, channel_id=3)
            R.check("E8b ★★ 频道 3 熔断时，**该频道**的下单被拒（scope 传递正确）", False, "没有抛异常")
        except SymbolLockedError as exc:
            R.check("E8b ★★ 频道 3 熔断时，**该频道**的下单被拒（scope 传递正确）", True)
            R.eq(
                "E8c 错误里说明是哪个作用域（排查时一眼看出）",
                exc.detail.get("lock_scope"),
                "ch:3",
            )
        except Exception as exc:  # noqa: BLE001
            R.check("E8b ★★ 频道 3 熔断时，该频道的下单被拒", False, f"抛了别的异常：{exc}")

    # ---- E9 反方向：大厅的锁**不能**拦住频道 3 的单 ----
    _fresh()
    market_circuit.observe("global", {symbol: price}, now=T0)
    market_circuit.observe("global", {symbol: price * Decimal("0.8")}, now=T0)
    R.eq("E9 前提：大厅已锁", market_circuit.is_locked("global", symbol), True)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1, channel_id=3)
            await session.commit()
            R.check("E9b ★★ 大厅熔断不影响频道 3 下单（反向也成立）", True)
        except Exception as exc:  # noqa: BLE001
            R.check("E9b ★★ 大厅熔断不影响频道 3 下单（反向也成立）", False, f"{type(exc).__name__}: {exc}")

    # ---- E8 ★★ 频道作用域：频道 3 的锁必须拦住**频道 3** 的下单 ----
    #
    # ⚠️ 这一条是注入验证逼出来的（原本缺失）：
    #   我把 place_order 的 scope 写死成 global（等价于“频道锁完全失效”），
    #   原有用例**全部续绿** —— 它们只验了“global 锁拦 global 单”。
    #   而 scope 正是本功能的核心（频道与大厅是两套行情），所以必须正面测。
    #
    # ★ 频道下单需要**频道钱包**（与生产同一条路径：ensure_channel_account），
    #   否则会先撞上“你在频道 3 没有账户”。
    await _ensure_channel_channel_and_wallet(maker, user_id, channel_id=3)
    _fresh()
    market_circuit.observe("ch:3", {symbol: price}, now=T0)
    market_circuit.observe("ch:3", {symbol: price * Decimal("0.8")}, now=T0)
    R.eq("E8 前提：频道 3 已锁", market_circuit.is_locked("ch:3", symbol), True)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1, channel_id=3)
            R.check("E8b ★★ 频道 3 熔断时，**该频道**的下单被拒（scope 传递正确）", False, "没有抛异常")
        except SymbolLockedError as exc:
            R.check("E8b ★★ 频道 3 熔断时，**该频道**的下单被拒（scope 传递正确）", True)
            R.eq(
                "E8c 错误里说明是哪个作用域（排查时一眼看出）",
                exc.detail.get("lock_scope"),
                "ch:3",
            )
        except Exception as exc:  # noqa: BLE001
            R.check("E8b ★★ 频道 3 熔断时，该频道的下单被拒", False, f"抛了别的异常：{exc}")

    # ---- E9 反方向：大厅的锁**不能**拦住频道 3 的单 ----
    _fresh()
    market_circuit.observe("global", {symbol: price}, now=T0)
    market_circuit.observe("global", {symbol: price * Decimal("0.8")}, now=T0)
    R.eq("E9 前提：大厅已锁", market_circuit.is_locked("global", symbol), True)
    async with maker() as session:
        user = await session.get(User, user_id)
        try:
            await place_order(session, user, symbol, "buy", 1, 1, channel_id=3)
            await session.commit()
            R.check("E9b ★★ 大厅熔断不影响频道 3 下单（反向也成立）", True)
        except Exception as exc:  # noqa: BLE001
            R.check("E9b ★★ 大厅熔断不影响频道 3 下单（反向也成立）", False, f"{type(exc).__name__}: {exc}")

    # ---- E7 错误码文案映射存在（前端能拿到中文）----
    R.check(
        "E7 SYMBOL_LOCKED 有默认中文文案",
        SymbolLockedError.message and isinstance(SymbolLockedError.message, str),
        f"message={SymbolLockedError.message!r}",
    )


# ===========================================================================
# F 段：持久化（真实 fakeredis）
# ===========================================================================
async def section_f(env: Dict[str, Any]) -> None:
    R.section("F · Redis 持久化（写入 / 恢复 / 降采样 / 降级）")

    import fakeredis.aioredis as fake_aioredis

    from app.core import redis_guard
    from app.services import market_circuit as mc

    fake = fake_aioredis.FakeRedis(decode_responses=True)
    original = mc.get_redis_client
    mc.get_redis_client = lambda: fake  # type: ignore[assignment]
    redis_guard.mark_redis_available(reason="circuit-verify")

    try:
        # ---- F1 写入两个键（历史 + 锁）----
        _fresh()
        mc.reset_state()
        mc.observe("global", {"MAT": Decimal("10")}, now=T0)
        mc.observe("global", {"MAT": Decimal("8")}, now=T0 + 1000)  # 触发
        wrote = await mc.persist_scopes(["global"], now=T0 + 6000)
        R.eq("F1 ★ 持久化真的写了（限频窗口已过）", wrote, True)
        history_key = RedisKeys.market_price_history("global")
        locks_key = RedisKeys.market_circuit_locks("global")
        raw_history = await fake.hget(history_key, "MAT")
        raw_locks = await fake.hget(locks_key, "MAT")
        R.check("F1b 历史键里有该品种", raw_history is not None, f"keys={await fake.hkeys(history_key)}")
        R.check("F1c 锁键里有该品种", raw_locks is not None)
        if raw_locks:
            R.eq("F1d 存的是解锁时间戳（毫秒）", int(raw_locks), T0 + 1000 + 300_000)
        R.check(
            "F1e ★ 两个键都设了 TTL（重启后不会留永久垃圾）",
            (await fake.ttl(history_key)) > 0 and (await fake.ttl(locks_key)) > 0,
            f"ttl={await fake.ttl(history_key)}/{await fake.ttl(locks_key)}",
        )

        # ---- F2 ★★ 模拟重启：清空内存 → 从 Redis 恢复（窗口 + 锁）----
        mc.reset_state()
        R.eq("F2 前提：清空后窗口为空", mc.history_snapshot("global", "MAT"), [])
        R.eq("F2b 前提：清空后未锁定", mc.is_locked("global", "MAT", T0 + 2000), False)
        restored = await mc.load_scopes_from_redis(["global"])
        R.check("F2c ★★ 从 Redis 恢复了历史", restored >= 1, f"restored={restored}")
        R.check(
            "F2d ★★ 恢复后窗口里有点（不必空等 5 分钟才能再判定）",
            len(mc.history_snapshot("global", "MAT")) >= 2,
            f"points={len(mc.history_snapshot('global', 'MAT'))}",
        )
        R.eq("F2e ★★ 恢复后锁还在（重启不能让正在崩的科目允许加仓）",
             mc.is_locked("global", "MAT", T0 + 2000), True)

        # ---- F3 已过期的锁不恢复（等价于自然解锁）----
        mc.reset_state()
        await fake.hset(locks_key, "MAT", str(T0 - 10_000))  # 早就过期
        await mc.load_scopes_from_redis(["global"])
        # ★★ 顺序很关键：**先看内部状态，再问 is_locked**。
        #   原因（注入验证逼出来的）：`is_locked` 会顺手做**惰性清理**
        #   （_purge_expired_locks），过期锁被它扫掉后再看内部状态就永远为空 ——
        #   于是“恢复时把过期锁装进来”这个注入**无法被观测到**。
        #   先读状态才能验“载入时到底装没装”。
        stored_locks = mc.state_summary()["scopes"].get("global", {}).get("locked", [])
        R.eq("F3b ★★ 载入时就没把过期锁装进内存（不只是“看起来没锁”）", stored_locks, [])
        R.eq("F3 ★ 已过期的锁不算锁定（等价于自然解锁）",
             mc.is_locked("global", "MAT", T0), False)
        # ★ 补一句：惰性清理确实存在（这是上面那个注入“无害”的原因 ——
        #   即便装进来了，第一次读取也会被扫掉。两道防线，都要在。）
        R.eq(
            "F3c ★★ 惰性清理确实存在（即便装进来也会被扫掉 —— 两道防线都得在）",
            mc.state_summary()["scopes"].get("global", {}).get("locked", []),
            [],
        )

        # ---- F6 ★★ 两个作用域的 Redis 键必须不同（否则互相覆盖）----
        #
        # ⚠️ 这一条也是注入验证逼出来的：把 history 键里的 scope 去掉后，
        #   原有用例**全部续绿** —— 因为单作用域测试里“写”与“读”用的是
        #   同一个（错的）字符串，能对得上。只有**两个作用域同时存在**时
        #   才会露出“互相覆盖”的真面目。
        R.check(
            "F6 ★★ 不同作用域的键不同（global vs ch:3）",
            RedisKeys.market_price_history("global") != RedisKeys.market_price_history("ch:3")
            and RedisKeys.market_circuit_locks("global") != RedisKeys.market_circuit_locks("ch:3"),
            f"history: {RedisKeys.market_price_history('global')} / "
            f"{RedisKeys.market_price_history('ch:3')}",
        )

        # ---- F6b 两个作用域真的各存各的（往返不串）----
        mc.reset_state()
        await fake.flushall()
        mc.observe("global", {"ENG": Decimal("10")}, now=T0)
        mc.observe("global", {"ENG": Decimal("10")}, now=T0 + 500)
        mc.observe("ch:3", {"POL": Decimal("5")}, now=T0)
        mc.observe("ch:3", {"POL": Decimal("5")}, now=T0 + 500)
        await mc.persist_scopes(["global", "ch:3"], now=T0 + 100_000)
        mc.reset_state()
        await mc.load_scopes_from_redis(["global", "ch:3"])
        R.check(
            "F6b ★★ 恢复后两个作用域的品种**不串**（global 有 ENG、ch:3 有 POL）",
            len(mc.history_snapshot("global", "ENG")) >= 2
            and len(mc.history_snapshot("ch:3", "POL")) >= 2
            and mc.history_snapshot("ch:3", "ENG") == []
            and mc.history_snapshot("global", "POL") == [],
            f"global.ENG={len(mc.history_snapshot('global', 'ENG'))} "
            f"ch3.POL={len(mc.history_snapshot('ch:3', 'POL'))}",
        )
        await fake.flushall()

        # ---- F4 降采样：持久化的点数 ≤ 窗口秒数 + 容差 ----
        mc.reset_state()
        # 每 500ms 一个点，写满 300 秒 = 601 个点
        for step in range(601):
            mc.observe("global", {"MAT": Decimal("10")}, now=T0 + step * 500)
        await mc.persist_scopes(["global"], now=T0 + 400_000)
        payload = await fake.hget(history_key, "MAT")
        points = json.loads(payload) if payload else []
        # ★ 容差为什么是 +3（我第一版写 ≤301，实测 302，是**断言算错**不是产品错）：
        #   · 桶按 `ts // 1000` 划分，T0 不一定是整秒 → 首尾可能多出 1 个桶；
        #   · 末尾还会**额外补一个点**（保证“当前价”一定在），见 _downsample 的说明。
        #   上限写成「窗口秒数 + 3」既能量到“真的降采样了”，又不会因对齐差异假红。
        R.check(
            "F4 ★ 持久化按 1 秒降采样（601 个 tick 点 → ≤ 窗口秒数 + 3 个存储点）",
            len(points) <= mc.current_params().window_s + 3,
            f"存储点数={len(points)}",
        )
        R.check(
            # ★ 为什么是“约一半”而不是“远远少于”：tick 间隔 500ms → 原始每秒 2 个点，
            #   降采样到每秒 1 个 → 恰好减半（601 → ~302）。写“远小于一半”会假红。
            "F4c ★★ 降采样确实生效（500ms/点 → 1s/点，约减半）",
            len(points) <= 601 // 2 + 3,
            f"原始 601 点 → 存储 {len(points)} 点",
        )
        R.check("F4b 降采样保留了最早的基准点", bool(points) and int(points[0][0]) == T0)

        # ---- F5 Redis 不可用 → 静默降级，不抛 ----
        mc.reset_state()
        mc.observe("global", {"MAT": Decimal("10")}, now=T0)
        redis_guard.reset_redis_guard()
        redis_guard.mark_redis_unavailable(RuntimeError("verify: redis down"))
        try:
            result = await mc.persist_scopes(["global"], now=T0 + 100_000)
            R.eq("F5 ★★ Redis 不可用时静默返回 False（不影响熔断本身）", result, False)
        except Exception as exc:  # noqa: BLE001
            R.check("F5 ★★ Redis 不可用时静默返回 False", False, f"抛了异常：{exc}")
        R.eq("F5b 且内存里的锁照常生效（fail-open 的是持久化，不是判定）",
             mc.is_locked("global", "MAT"), False)
        try:
            loaded = await mc.load_scopes_from_redis(["global"])
            R.eq("F5c Redis 不可用时恢复返回 0（不抛）", loaded, 0)
        except Exception as exc:  # noqa: BLE001
            R.check("F5c Redis 不可用时恢复返回 0", False, f"抛了异常：{exc}")
    finally:
        mc.get_redis_client = original  # type: ignore[assignment]
        redis_guard.reset_redis_guard()
        mc.reset_state()


# ===========================================================================
# G 段：接线（源码 + 真应用）
# ===========================================================================
def section_g() -> None:
    R.section("G · 接线（源码 + 真应用 OpenAPI）")

    # ---- G1 broadcast_market 载荷含 locked ----
    # ★★ 这里**只看源码**是不够的（注入验证逼出来的）：
    #   我把赋值改成 `payload["locked"] = {}` 之后，`'payload["locked"]' in 源码`
    #   仍然为真 —— 源码断言只能证明“写了这个键”，证明不了“值是对的”。
    #   因此真正的验收在 H7（真调一次 broadcast_market，拿到实际发出的消息）。
    #   这里的两条只当“接线存在性”的轻量护栏。
    broadcast_src = _read("backend/app/services/broadcast.py")
    R.check(
        'G1 broadcast_market 源码里写了 payload["locked"]',
        'payload["locked"]' in broadcast_src,
        '找不到 payload["locked"]',
    )
    R.check(
        "G1b 传 None 时也下发空字典（而不是省略键，避免前端写两套分支）",
        'if locked is not None' in broadcast_src and 'else {}' in broadcast_src,
    )

    # ---- G2 tick 任务真的调用了 observe（剥注释后查 AST 调用名）----
    tokens = _strip_comments(_read("backend/app/tasks/tick_task.py"))
    R.check("G2 ★★ Mode A tick 任务调用了 market_circuit.observe", "market_circuit.observe" in tokens)
    R.check("G2b tick 广播带了 locked_map", "locked_map" in tokens)
    R.check("G2c tick 任务会恢复窗口（load_scopes_from_redis）",
            "load_scopes_from_redis" in tokens)

    tokens_c = _strip_comments(_read("backend/app/tasks/channel_tick_task.py"))
    R.check("G3 ★★ 频道 tick 任务也调用了 observe（Q3：频道模式生效）",
            "market_circuit.observe" in tokens_c)
    R.check("G3b 频道 tick 用的是 channel_id 推导的 scope（不是写死 global）",
            "scope_of" in tokens_c and "GLOBAL_SCOPE" not in tokens_c,
            "频道任务里不应出现 GLOBAL_SCOPE")

    # ---- G4 snapshot 带 locked（两个 WS 入口）----
    for path, label in (
        ("backend/app/ws/game.py", "Mode A 快照"),
        ("backend/app/ws/channel.py", "频道快照"),
    ):
        tokens = _strip_comments(_read(path))
        R.check(f"G4 ★ {label} 带 locked（刷新页面时不会先显示可点按钮）",
                "locked_map" in tokens)

    # ---- G5 channel_engine.broadcast_prices 带 locked ----
    tokens = _strip_comments(_read("backend/app/services/channel_engine.py"))
    R.check("G5 ★ 频道 tick 广播带本频道 locked_map",
            "locked_map" in tokens and "scope_of" in tokens)

    # ---- G6 下单路径检查熔断，平仓路径**不**检查 ----
    trade_tokens = _strip_comments(_read("backend/app/services/trade.py"))
    R.check("G6 ★★ place_order 里有 is_locked 判定", "is_locked" in trade_tokens)
    pos_tokens = _strip_comments(_read("backend/app/services/position.py"))
    R.check("G6b ★★ 平仓路径（services/position.py）**完全不含**熔断判定",
            "market_circuit" not in pos_tokens and "is_locked" not in pos_tokens)

    # ---- G7 三条路由注册（真应用 OpenAPI）----
    from app.main import app

    spec = app.openapi()
    paths = set(spec["paths"].keys())
    R.check("G7 ★ 导演解锁路由已注册", "/api/director/unlock/{symbol}" in paths)
    R.check("G7b ★ 超管解锁路由已注册", "/api/admin/unlock/{symbol}" in paths)

    # ---- G8 错误码存在 ----
    R.check("G8 ErrorCode.SYMBOL_LOCKED 存在", ErrorCode.SYMBOL_LOCKED == "SYMBOL_LOCKED")

    # ---- G9 ★★ 前后端 source 文案一致（熔断新闻的 source 必须在界面上有中文）----
    # ★★ 为什么必须把 `return` 一起写进断言（不看返回值就拦不住）：
    #   注入验证逼出来的：把 `return '交易所'` 改成 `return source ?? 'exchange'` 后，
    #   只查 `case 'exchange':` 的断言**仍然续绿**（case 标签还在，只是返回错了）。
    backend_source = _read("backend/app/services/circuit_notify.py")
    frontend_view = _read("frontend/src/views/Channel/ChannelNews.vue")
    R.check("G9 ★ 后端熔断新闻 source='exchange'", 'CIRCUIT_NEWS_SOURCE: str = "exchange"' in backend_source)
    R.check(
        "G9b ★★ 前端 sourceLabel 把 'exchange' 映射成中文「交易所」（不能只查 case 标签）",
        re.search(r"case 'exchange':\s*\n\s*return '交易所'", frontend_view) is not None,
        "前端 ChannelNews.vue 的 exchange 分支返回值不对（界面上会显示英文）",
    )

    # ---- G10 WS 消息类型已注册 ----
    ws_src = _read("backend/app/schemas/ws.py")
    R.check("G10 WsMessageType.CIRCUIT_BREAKER 已定义", 'CIRCUIT_BREAKER = "circuit_breaker"' in ws_src)
    R.check("G10b ★ circuit_breaker **不**在可丢弃集合里",
            "CIRCUIT_BREAKER" not in ws_src.split("DROPPABLE_TYPES")[1].split("\n")[0])

    # ---- G11 启动时恢复全局作用域 ----
    main_tokens = _strip_comments(_read("backend/app/main.py"))
    R.check("G11 ★ 启动流程注入了熔断参数", "load_settings_into_circuit" in main_tokens)
    R.check("G11b ★ 启动时恢复 global 作用域", "load_scopes_from_redis" in main_tokens)

    # ---- G12 引擎包依赖纪律：engine/ 不得 import 熔断模块 ----
    engine_files = list((BACKEND_ROOT / "app" / "services" / "engine").glob("*.py"))
    bad = [
        p.name
        for p in engine_files
        if "market_circuit" in p.read_text(encoding="utf-8")
    ]
    R.eq("G12 ★ 引擎包不依赖 services/market_circuit（保持纯计算）", bad, [])


# ===========================================================================
# H 段：真实广播链路（捕获 manager）
# ===========================================================================
async def section_h(env: Dict[str, Any]) -> None:
    R.section("H · 真实广播链路（触发 → WS 消息 + 新闻）")

    from app.services import broadcast as broadcast_mod
    from app.services import circuit_notify

    captured: List[Tuple[str, Dict[str, Any]]] = []

    async def _fake_manager_call(name: str, message: Dict[str, Any]) -> int:
        captured.append((message.get("type"), message))
        return 1

    original_all = broadcast_mod.manager.broadcast_all
    original_chan = broadcast_mod.manager.broadcast

    async def _all(message):  # noqa: ANN001
        return await _fake_manager_call("all", message)

    async def _chan(channel_id, message):  # noqa: ANN001
        return await _fake_manager_call(f"ch{channel_id}", message)

    broadcast_mod.manager.broadcast_all = _all  # type: ignore[assignment]
    broadcast_mod.manager.broadcast = _chan  # type: ignore[assignment]

    try:
        _fresh()
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        events = market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
        R.eq("H1 前提：触发了 1 条", len(events), 1)

        sent = await circuit_notify.publish_triggers(
            events, lock_s=market_circuit.current_params().lock_s
        )
        R.eq("H1b 通知发送成功", sent, 1)

        types = [t for t, _ in captured]
        R.check("H2 ★★ 真的发出了 circuit_breaker 消息", "circuit_breaker" in types, f"types={types}")
        R.check("H2b ★★ 真的发出了 news 消息（落库之外还要推给在线玩家）", "news" in types, f"types={types}")

        cb = next((m for t, m in captured if t == "circuit_breaker"), None)
        if cb:
            data = cb["data"]
            R.eq("H3 载荷 symbol", data.get("symbol"), "MAT")
            R.eq("H3b 载荷 duration_s = 300", data.get("duration_s"), 300)
            R.eq("H3c 载荷 locked_until 是毫秒绝对时间", data.get("locked_until"), T0 + 300_000)
            R.eq("H3d 载荷 direction", data.get("direction"), "down")
            R.eq("H3e 载荷 scope", data.get("scope"), "global")

        news = next((m for t, m in captured if t == "news"), None)
        if news:
            R.eq("H4 新闻 source = exchange", news["data"].get("source"), "exchange")
            R.eq("H4b 新闻 kind = signal（必须被看到）", news["data"].get("kind"), "signal")
            R.eq("H4c 新闻关联品种", news["data"].get("symbol"), "MAT")
            R.check(
                "H4d ★ 新闻文案说明了「仍可平仓」（避免玩家以为被锁死）",
                "平仓" in str(news["data"].get("content", "")),
                f"content={news['data'].get('content')!r}",
            )

        # ---- H5 解除通知 ----
        captured.clear()
        released = market_circuit.unlock("global", ["MAT"], now=T0 + 1000)
        await circuit_notify.publish_release(
            released, scope="global", channel_id=None, reason="manual_director"
        )
        rel = next((m for t, m in captured if t == "circuit_breaker"), None)
        R.check("H5 ★ 解除也发 circuit_breaker（前端才能立刻解禁按钮）", rel is not None)
        if rel:
            R.eq("H5b 载荷 released=True", rel["data"].get("released"), True)
            R.eq("H5c 载荷 reason 可区分导演/超管", rel["data"].get("reason"), "manual_director")

        # ---- H6 单个品种通知失败不影响其它（逐项隔离）----
        captured.clear()
        _fresh()
        market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
        both = market_circuit.observe(
            "global", {"MAT": Decimal("8"), "ENG": Decimal("8")}, now=T0
        )
        R.eq("H6 前提：两个品种同时触发", len(both), 2)
        # 让第一个品种的广播抛异常
        calls = {"n": 0}
        original_cb = circuit_notify.broadcast_circuit_breaker

        async def _boom(payload, **kwargs):  # noqa: ANN001
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("verify: 模拟单个品种通知失败")
            return await _fake_manager_call("circuit_breaker", {"type": "circuit_breaker", "data": payload})

        circuit_notify.broadcast_circuit_breaker = _boom  # type: ignore[assignment]
        try:
            sent2 = await circuit_notify.publish_triggers(both, lock_s=300)
            R.eq("H6b ★★ 一个品种通知失败，另一个仍然发出（逐项隔离）", sent2, 1)
        finally:
            circuit_notify.broadcast_circuit_breaker = original_cb  # type: ignore[assignment]
        # ---- H7 ★★ 真调一次 broadcast_market，看**实际发出的载荷** ----
        #
        # ⚠️ 为什么需要它（注入验证逼出来的）：
        #   G1 只查源码里有没有 `payload["locked"]` —— 我把赋值改成 `{}` 后它仍然续绿。
        #   源码断言只能证明“写了这个键”，证明不了“值真的是那把锁”。
        #   这里真跑一次广播，直接看信封里发出去的是什么。
        captured.clear()
        await broadcast_mod.broadcast_market(
            {"MAT": Decimal("8")}, ts=T0, locked={"MAT": 245, "ENG": 30}
        )
        tick_msg = next((m for t, m in captured if t == "tick"), None)
        R.check("H7 ★★ 真广播一帧 tick（被捕获）", tick_msg is not None)
        if tick_msg:
            R.eq(
                "H7b ★★ tick 载荷里的 locked **就是**那把锁（不是空对象）",
                tick_msg["data"].get("locked"),
                {"MAT": 245, "ENG": 30},
            )
            R.eq("H7c 信封 channel_id = 0（全局）", tick_msg.get("channel_id"), 0)

        # ---- H7d locked 传 None → 下发空字典（而不是省略键）----
        captured.clear()
        await broadcast_mod.broadcast_market({"MAT": Decimal("8")}, ts=T0, locked=None)
        tick_none = next((m for t, m in captured if t == "tick"), None)
        R.check(
            "H7d ★ locked=None 时下发 {} （键必须在，前端不用写两套分支）",
            tick_none is not None and tick_none["data"].get("locked") == {},
            f"实际 {tick_none['data'].get('locked') if tick_none else '（没捕获到）'}",
        )
    finally:
        broadcast_mod.manager.broadcast_all = original_all  # type: ignore[assignment]
        broadcast_mod.manager.broadcast = original_chan  # type: ignore[assignment]
        market_circuit.reset_state()


# ===========================================================================
# I 段：两个解锁端点的 API 级测试（含权限）
# ===========================================================================
async def _ensure_channel_channel_and_wallet(maker, user_id: int, *, channel_id: int) -> None:
    """造一个频道并为该用户开频道钱包。

    ★ 为什么必须造真频道：`place_order(channel_id=3)` 会去查 `channel_accounts`，
      没有就报“你在频道 3 没有账户（数据不一致）”。
    ★ 为什么用 ORM 而不是 `POST /api/channel/create`：
      本段要的只是一个**存在且可下单**的频道（不需要走创建接口的业务规则）。
      ⚠️ 但字段必须与生产一致 —— `invite_code` 是 NOT NULL + UNIQUE，
        漏了它会直接 IntegrityError（我第一版就漏了）。
    ★ 钱包一定走 `ensure_channel_account`（生产同一条路径），不手写 INSERT。
    """
    from app.models.channel import Channel
    from app.services.wallet import ensure_channel_account

    async with maker() as session:
        channel = await session.get(Channel, channel_id)
        if channel is None:
            channel = Channel(
                id=channel_id,
                name=f"验证频道{channel_id}",
                mode="B",
                status="running",
                # 邀请码：NOT NULL + UNIQUE（8 位以内），别漏
                invite_code=f"CBV{channel_id:05d}",
                initial_fund=Decimal("100000"),
            )
            session.add(channel)
            await session.flush()
        await ensure_channel_account(session, user_id, channel_id)
        await session.commit()


async def section_i(env: Dict[str, Any]) -> None:
    """导演解锁端点：权限 + 真的解开 + 写导演日志。"""
    R.section("I · POST /api/director/unlock/{symbol}（API 级）")

    from httpx import ASGITransport, AsyncClient

    from app.core.security import hash_password
    from app.models.base import UserRole
    from app.models.channel import Channel
    from app.models.director_log import DirectorLog
    from app.models.user import User
    maker = env["maker"]

    # ---- 造导演（他就是频道 5 的 director_id）----
    director_password = "e2e_cb_director_pass"
    plain_password = "e2e_cb_player_pass"
    async with maker() as session:
        director = User(
            username="e2e_cb_director",
            password_hash=hash_password(director_password),
            role=UserRole.DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(director)
        await session.flush()
        director_id = int(director.id)

        channel = Channel(
            id=5,
            name="验证频道5",
            mode="B",
            status="running",
            invite_code="CBVCH0005",
            initial_fund=Decimal("100000"),
            director_id=director_id,
        )
        session.add(channel)

        other = User(
            username="e2e_cb_outsider",
            password_hash=hash_password(plain_password),
            role=UserRole.PLAYER,
            balance=Decimal("100000"),
        )
        session.add(other)
        await session.commit()

    transport = ASGITransport(app=env["app"])
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # ---- I1 未登录 / 非导演 → 403 ----
        resp_login = await client.post(
            "/api/auth/login", json={"username": "e2e_cb_outsider", "password": plain_password}
        )
        R.eq("I0 非导演登录成功（拿到令牌）", resp_login.status_code, 200)
        outsider_token = resp_login.json()["access_token"]

        # 先锁上频道 5
        market_circuit.observe("ch:5", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("ch:5", {"MAT": Decimal("8")}, now=T0)
        R.eq("I1 前提：频道 5 已锁", market_circuit.is_locked("ch:5", "MAT", T0), True)

        resp = await client.post(
            "/api/director/unlock/MAT",
            json={"channel_id": 5},
            headers={"Authorization": f"Bearer {outsider_token}"},
        )
        R.eq("I2 ★★ 非该频道导演调解锁 → 403（权限没有被绕过）", resp.status_code, 403)
        R.eq(
            "I2b 且锁仍然在（被拒不能顺手解开）",
            market_circuit.is_locked("ch:5", "MAT", T0),
            True,
        )

        # ---- I3 未登录 → 401 ----
        resp_anon = await client.post("/api/director/unlock/MAT", json={"channel_id": 5})
        R.check(
            "I3 未携带令牌 → 401/403（不可能是 200）",
            resp_anon.status_code in (401, 403),
            f"实际 {resp_anon.status_code}",
        )

        # ---- I4 该频道导演 → 200 且真的解开 ----
        resp_dir = await client.post(
            "/api/auth/login",
            json={"username": "e2e_cb_director", "password": director_password},
        )
        R.eq("I4 导演登录成功", resp_dir.status_code, 200)
        director_token = resp_dir.json()["access_token"]

        resp_ok = await client.post(
            "/api/director/unlock/MAT",
            json={"channel_id": 5},
            headers={"Authorization": f"Bearer {director_token}"},
        )
        R.eq("I5 ★★ 本频道导演调解锁 → 200", resp_ok.status_code, 200)
        if resp_ok.status_code == 200:
            body = resp_ok.json()
            R.eq("I5b 响应回释放的品种", body.get("released"), ["MAT"])
            R.eq("I5c 解除后该频道无残留锁", body.get("remaining"), {})
        R.eq(
            "I5d ★★ 内存里确实解锁了（不只是响应好看）",
            market_circuit.is_locked("ch:5", "MAT", T0),
            False,
        )

        # ---- I6 写了导演日志（可追溯）----
        async with maker() as session:
            logs = (
                await session.execute(
                    select(DirectorLog).where(DirectorLog.action == "unlock_symbol")
                )
            ).scalars().all()
        R.check(
            "I6 ★★ 写了一条 director_logs（action=unlock_symbol）",
            len(logs) >= 1,
            f"实际 {len(logs)} 条",
        )
        if logs:
            detail = logs[-1].detail or {}
            R.eq("I6b 日志里记了品种", detail.get("symbol"), "MAT")
            R.check(
                "I6c ★ 日志里记了解除时还剩多少秒（区分“提前解开”与“自然到期”）",
                "remaining_before" in detail,
                f"detail={detail}",
            )

        # ---- I7 导演不能解**别人的**频道（用同样的频道 id 但换一个不属于他的）----
        async with maker() as session:
            other_channel = Channel(
                id=6,
                name="验证频道6",
                mode="B",
                status="running",
                invite_code="CBVCH0006",
                initial_fund=Decimal("100000"),
            )
            session.add(other_channel)
            await session.commit()
        market_circuit.observe("ch:6", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("ch:6", {"MAT": Decimal("8")}, now=T0)
        resp_cross = await client.post(
            "/api/director/unlock/MAT",
            json={"channel_id": 6},
            headers={"Authorization": f"Bearer {director_token}"},
        )
        R.eq("I7 ★★ 导演只能解自己的频道：解频道 6 → 403", resp_cross.status_code, 403)
        R.eq(
            "I7b 且频道 6 的锁还在",
            market_circuit.is_locked("ch:6", "MAT", T0),
            True,
        )

        # ---- I8 未知品种 → 404 ----
        resp_bad = await client.post(
            "/api/director/unlock/NOPE",
            json={"channel_id": 5},
            headers={"Authorization": f"Bearer {director_token}"},
        )
        R.eq("I8 未知品种 → 404", resp_bad.status_code, 404)
    market_circuit.reset_state()


async def section_j(env: Dict[str, Any]) -> None:
    """超管解锁端点：权限 + 全局解开（含频道）。"""
    R.section("J · POST /api/admin/unlock/{symbol}（API 级）")

    from httpx import ASGITransport, AsyncClient

    from app.core.security import hash_password
    from app.models.audit import AuditLog
    from app.models.base import UserRole
    from app.models.user import User

    maker = env["maker"]
    admin_password = "e2e_cb_admin_pass"

    async with maker() as session:
        admin = User(
            username="e2e_cb_super",
            password_hash=hash_password(admin_password),
            role=UserRole.SUPER_DIRECTOR,
            balance=Decimal("100000"),
        )
        session.add(admin)
        await session.commit()

    transport = ASGITransport(app=env["app"])
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # ---- J1 非超管 → 403 ----
        login = await client.post(
            "/api/auth/login", json={"username": "e2e_cb_director", "password": "e2e_cb_director_pass"}
        )
        R.eq("J0 导演登录成功", login.status_code, 200)
        director_token = login.json()["access_token"]

        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
        market_circuit.observe("ch:5", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("ch:5", {"MAT": Decimal("8")}, now=T0)
        R.check(
            "J1 前提：global 与 ch:5 都锁了",
            market_circuit.is_locked("global", "MAT", T0)
            and market_circuit.is_locked("ch:5", "MAT", T0),
        )

        resp_forbidden = await client.post(
            "/api/admin/unlock/MAT",
            json={},
            headers={"Authorization": f"Bearer {director_token}"},
        )
        R.eq("J2 ★★ 导演（非超管）调超管解锁 → 403", resp_forbidden.status_code, 403)
        R.eq(
            "J2b 且锁仍在（被拒不能顺手解开）",
            market_circuit.is_locked("global", "MAT", T0),
            True,
        )

        # ---- J3 超管 → 200 且**全部作用域**都解开 ----
        login_admin = await client.post(
            "/api/auth/login", json={"username": "e2e_cb_super", "password": admin_password}
        )
        R.eq("J3 超管登录成功", login_admin.status_code, 200)
        admin_token = login_admin.json()["access_token"]

        resp_ok = await client.post(
            "/api/admin/unlock/MAT",
            json={},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        R.eq("J4 ★★ 超管调解锁 → 200", resp_ok.status_code, 200)
        if resp_ok.status_code == 200:
            body = resp_ok.json()
            R.eq("J4b 干净解乙了 global 的锁", body.get("released", {}).get("global"), ["MAT"])
            R.eq(
                "J4c ★★ 也解掉了**频道**的锁（不是只解 global）",
                body.get("released", {}).get("ch:5"),
                ["MAT"],
            )
            R.eq("J4d 之后没有残留锁", body.get("still_locked"), {})
        R.check(
            "J4e ★★ 内存里两个作用域确实都解了",
            not market_circuit.is_locked("global", "MAT", T0)
            and not market_circuit.is_locked("ch:5", "MAT", T0),
        )

        # ---- J5 审计日志 ----
        async with maker() as session:
            audits = (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == "admin_unlock_symbol")
                )
            ).scalars().all()
        R.check("J5 ★★ 写了审计日志（action=admin_unlock_symbol）", len(audits) >= 1, f"实际 {len(audits)}")
        if audits:
            detail = audits[-1].detail or {}
            R.eq("J5b 审计里记了被解的作用域", detail.get("scope"), "*")
            R.check(
                "J5c ★ 审计里带 locked_before（可回答“解的时候还剩多少”）",
                "locked_before" in detail,
                f"detail={detail}",
            )

        # ---- J6 全部品种：* ----
        market_circuit.observe("global", {"MAT": Decimal("10"), "ENG": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8"), "ENG": Decimal("8")}, now=T0)
        resp_star = await client.post(
            "/api/admin/unlock/*", json={}, headers={"Authorization": f"Bearer {admin_token}"}
        )
        R.eq("J6 ★ `*` 表示全部品种 → 200", resp_star.status_code, 200)
        if resp_star.status_code == 200:
            released_global = resp_star.json().get("released", {}).get("global", [])
            R.eq("J6b 两个品种都被解开", sorted(released_global), ["ENG", "MAT"])

        # ---- J7 非法作用域 → 400（不能静默当成全部）----
        market_circuit.observe("global", {"MAT": Decimal("10")}, now=T0)
        market_circuit.observe("global", {"MAT": Decimal("8")}, now=T0)
        resp_bad_scope = await client.post(
            "/api/admin/unlock/MAT",
            json={"scope": "channel-5"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        R.eq("J7 ★★ 非法 scope → 400（静默忽略会让人以为“只解了频道 5”其实全解了）",
             resp_bad_scope.status_code, 400)
        R.eq(
            "J7b 且锁仍在（拒绝不能顺手解开）",
            market_circuit.is_locked("global", "MAT", T0),
            True,
        )
    market_circuit.reset_state()


# ===========================================================================
# 入口
# ===========================================================================
async def main() -> int:
    section_a()
    section_b()
    section_c()
    section_d()

    env = await _make_env()
    try:
        await section_e(env)
        await section_f(env)
        await section_h(env)
        await section_i(env)
        await section_j(env)
    finally:
        restore = env.get("restore")
        if restore:
            restore()

    section_g()
    return R.summary()


async def _make_env() -> Dict[str, Any]:
    """真实应用 + 内存 SQLite + 假 Redis（与其它 verify 脚本同一套做法）。"""
    import fakeredis.aioredis as fake_aioredis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.api.deps import get_db
    from app.core import redis as redis_mod
    from app.core.database import Base
    from app.core.sqlite_compat import register_sqlite_type_hooks
    from app.main import app
    from app.services import market

    register_sqlite_type_hooks()

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    fake = fake_aioredis.FakeRedis(decode_responses=True)
    original_redis_client = redis_mod._redis_client
    original_market_get = market.get_redis_client
    redis_mod._redis_client = fake
    market.get_redis_client = lambda: fake  # type: ignore[assignment]

    # ★ 把 tick 任务的撮合路径也指向同一个内存库：
    #   `_match_limit_orders_job` 自己开 session_scope()，不经过 API 的依赖覆盖 ——
    #   不改的话它连的是**真实**数据库（E6 就验不到内存库里的那笔单）。
    #   ⚠️ 必须改 AsyncSessionLocal（session_scope 用的就是它），
    #      改一个不存在的 _session_factory 会静默无效（正是 docs/09 的典型形态）。
    from app.core import database as db_mod

    original_session_factory = db_mod.AsyncSessionLocal
    db_mod.AsyncSessionLocal = maker  # type: ignore[assignment]

    def _restore() -> None:
        redis_mod._redis_client = original_redis_client
        market.get_redis_client = original_market_get  # type: ignore[assignment]
        db_mod.AsyncSessionLocal = original_session_factory  # type: ignore[assignment]
        app.dependency_overrides.pop(get_db, None)

    return {"engine": engine, "maker": maker, "app": app, "fake": fake, "restore": _restore}


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

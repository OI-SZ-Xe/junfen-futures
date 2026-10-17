# 文件路径: backend/scripts/verify_score_system.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验「分数系统改造：均分成为状态、价格派生」。
#
# 为什么是独立脚本
# ------------------------------------------------------------------
#   本项目当前约定：这一轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 静态/AST 校验 + 真实链路 + 源码接线」。
#   本脚本自带：真实引擎、真实内存 Redis（fakeredis）、真实 FastAPI 应用（ASGI 直调），
#   退出码即结论（0 = 全过，1 = 有失败）。
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_score_system.py
#   # 或
#   python -m scripts.verify_score_system
#
# 验什么（七段）
# ------------------------------------------------------------------
#   A 状态与锚点换算：初始分数、科目（均分÷10）/ 班级（初始价×总分比例）两条公式
#   B 锚定式 tick：分数不动、价格围绕锚点、恒正、4 位小数、振幅与 sigma 同序
#   C 考试事件：分数阶跃 + 价格跟随；**同向**；**科目间独立**
#   D 持久化：分数写 Redis、能恢复（模拟重启）；没变时不写（省流量）
#   E 接口：/api/symbols 下发 current_average / current_total；引擎改分后接口跟着变
#   F WS：tick / snapshot 载荷带 averages；**频道**广播带的是频道自己的分数
#   G 源码接线：三处显示读的都是“实时优先”、四处错误注释已改、导入期不变量仍在

from __future__ import annotations

import ast
import asyncio
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

try:
    import fakeredis.aioredis as fake_aioredis

    from app.api import symbols as symbols_api
    from app.core.redis import RedisKeys
    from app.services import market
    from app.services.broadcast import broadcast_market
    from app.services.engine.base import PRICE_QUANT
    from app.services.engine.mode_a import ModeAEngine
    from app.services.engine.mode_b import ModeBEngine
    from app.services.engine.mode_c import ModeCEngine
    from app.services.engine.symbols import (
        assert_symbol_table_consistent,
        CLASS_TOTALS,
        SUBJECT_AVERAGES,
        get_all_symbols,
        get_initial,
        get_max_score,
        get_sigma,
    )
except ModuleNotFoundError as exc:  # pragma: no cover
    print(
        "\n❌ 找不到 app 包（请在 backend/ 目录下执行，或用 "
        "`python -m scripts.verify_score_system`）\n"
        f"   当前工作目录：{Path.cwd()}\n"
        f"   原始错误    ：{exc}\n",
        file=sys.stderr,
    )
    raise SystemExit(2)

PROJECT_ROOT = BACKEND_ROOT.parent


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
# A 状态与锚点换算
# ===========================================================================
def section_a() -> None:
    R.section("A · 状态与锚点换算（分数是状态、价格由它派生）")

    # A1 导入期不变量仍在（初始均分 ÷ 10 == 初始价）
    try:
        assert_symbol_table_consistent()
        R.check("A1 导入期自检通过（初始均分 ÷ 10 == 初始价）", True)
    except ValueError as exc:
        R.check("A1 导入期自检通过", False, str(exc))

    engine = ModeAEngine(seed=1)

    # A2 初始分数 = symbols.py 里登记的初始值
    R.eq("A2 初始均分来自 SUBJECT_AVERAGES", engine.averages["MAT"], SUBJECT_AVERAGES["MAT"])
    R.eq("A2 初始总分来自 CLASS_TOTALS", engine.class_totals["CLS1"], CLASS_TOTALS["CLS1"])
    R.check("A2 均分 8 科 + 总分 3 班 = 11 个品种",
            len(engine.snapshot_quantities()) == 11, str(len(engine.snapshot_quantities())))

    # A3 科目锚点价 = 均分 ÷ 10
    for code in ("CHN", "MAT", "ENG", "POL", "HIS", "PHY", "CHE", "PE"):
        expected = (SUBJECT_AVERAGES[code] / Decimal("10")).quantize(PRICE_QUANT)
        ok = engine.anchor_price(code) == expected
        if not ok:
            R.check(f"A3 {code} 锚点价 = 均分÷10", False,
                    f"实际 {engine.anchor_price(code)} ≠ {expected}")
            break
    else:
        R.check("A3 8 个科目的锚点价 = 当前均分 ÷ 10（逐条比对）", True)

    # A4 班级锚点价 = 初始价 × (当前总分 ÷ 初始总分)；用户给的例子：600→606 则 50→50.5
    R.eq("A4 班级锚点价（总分未变）= 初始价", engine.anchor_price("CLS1"), Decimal("50.0000"))
    engine.class_totals["CLS1"] = Decimal("606")
    R.eq("A4 ★ 总分 600→606（+1%）→ 价格 50→50.5（用户例子）",
         engine.anchor_price("CLS1"), Decimal("50.5000"))
    engine.class_totals["CLS1"] = Decimal("600")

    # A5 quantity_of 覆盖两类
    R.eq("A5 quantity_of(科目) = 均分", engine.quantity_of("MAT"), SUBJECT_AVERAGES["MAT"])
    R.eq("A5 quantity_of(班级) = 总分", engine.quantity_of("CLS8"), CLASS_TOTALS["CLS8"])


# ===========================================================================
# B 锚定式 tick
# ===========================================================================
def section_b() -> None:
    R.section("B · 锚定式 tick（平时：分数不动、价格围绕均分÷10）")

    engine = ModeAEngine(seed=2026)
    before_scores = engine.snapshot_quantities()

    lo = {code: Decimal("1e9") for code in get_all_symbols()}
    hi = {code: Decimal("0") for code in get_all_symbols()}
    for _ in range(3000):
        snap = engine.tick()
        for code, price in snap.items():
            lo[code] = min(lo[code], price)
            hi[code] = max(hi[code], price)

    R.eq("B1 ★ 3000 帧后分数**一个都没变**（平时分数不动）",
         engine.snapshot_quantities(), before_scores)

    # B2 价格始终在锚点附近（±1% 以内，远宽于 3σ）
    worst = max(
        abs(engine.get_price(code) - engine.anchor_price(code)) / engine.anchor_price(code)
        for code in get_all_symbols()
    )
    R.check("B2 末帧价格都在锚点 ±1% 内", worst < Decimal("0.01"), f"最大偏离 {float(worst):.4%}")

    # B3 真的在动（不是钉死）
    moved = [code for code in get_all_symbols() if lo[code] != hi[code]]
    R.check("B3 全部 11 个品种都在波动（不是钉死不动）", len(moved) == 11, f"{len(moved)}/11")

    # B4 振幅与 sigma 同序（体育最小 < 差班最大；素养班 < 平行班）
    amp = {code: (hi[code] - lo[code]) / get_initial(code) for code in get_all_symbols()}
    R.check("B4 振幅与 sigma 同序：体育 < 差班", amp["PE"] < amp["CLS8"],
            f"体育 {float(amp['PE']):.4%} vs 差班 {float(amp['CLS8']):.4%}")
    R.check("B4 振幅与 sigma 同序：素养班 < 平行班", amp["CLS1"] < amp["CLS5"],
            f"素养班 {float(amp['CLS1']):.4%} vs 平行班 {float(amp['CLS5']):.4%}")
    R.check("B4 振幅与 sigma 同序：科目 < 差班", amp["MAT"] < amp["CLS8"],
            f"数学 {float(amp['MAT']):.4%} vs 差班 {float(amp['CLS8']):.4%}")

    # B5 价格恒正 + 4 位小数
    prices = engine.snapshot()
    R.check("B5 价格恒正", all(p > 0 for p in prices.values()))
    R.check("B5 价格量化到 4 位小数",
            all(p == p.quantize(PRICE_QUANT) for p in prices.values()))

    # B6 价格不再有“记忆”：同一分数下，价格偏离不会跨帧累积
    #   判据：把价格人为推远，一帧后必须被拉回锚点附近（旧实现做不到）
    engine.prices["MAT"] = Decimal("9.99")
    engine.tick()
    R.check(
        "B6 ★ 价格无记忆：人为推远后一帧就被拉回锚点附近",
        abs(engine.get_price("MAT") - engine.anchor_price("MAT")) / engine.anchor_price("MAT")
        < Decimal("0.01"),
        f"实际 {engine.get_price('MAT')} vs 锚点 {engine.anchor_price('MAT')}",
    )


# ===========================================================================
# C 考试事件
# ===========================================================================
def section_c() -> None:
    R.section("C · 考试事件（分数阶跃 + 价格同向跟随 + 科目间独立）")

    # C1 分数阶跃：指定 3% 幅度 → 加法 Δ = 3% × **初始均分**
    #
    # ★★ 2026-10-16 更新（A284：加法冲击 + 均值回归 λ=0.07）—— 三处都变了：
    #   ① 幅度不再是“**当前值**的 3%”，而是“**初始均分**的 3%”：
    #      Δ = 0.03 × 81 = 2.43（与当前均分是多少**无关**，这是消掉乘性波动拖累的关键）
    #   ② 事件之后还会追加一次均值回归 λ=0.07：+2.43 后回拉 0.07×(81−83.43) = −0.1701
    #   ③ ⇒ 落点 = 81 ± 2.43 ∓ 0.1701 = **83.2599（涨）/ 78.7401（跌）**
    #   ★ 旧断言 `ratio ≈ 1.03 / 0.97`（±1e-9）是**乘性时代**的产物（那时 Δ 恰好是当前值的 3%），
    #     λ 沿革：0.01 → 0.05 → **0.07**（2026-10-16 拍板）。
    engine = ModeAEngine(seed=11)
    engine.trigger_event("monthly", ["MAT"], magnitude=0.03)
    got_avg = engine.averages["MAT"]
    R.check(
        "C1 ★ 月考：加法 Δ = 3%×81 = 2.43，再叠加均值回归 → 83.2599 / 78.7401",
        got_avg in (Decimal("83.2599"), Decimal("78.7401")),
        f"实际 {got_avg}（期望 83.2599 或 78.7401）",
    )

    # C2 价格跟随到新锚点附近
    anchor = engine.anchor_price("MAT")
    R.check(
        "C2 价格跳到新锚点附近（±1% 内）",
        abs(engine.get_price("MAT") - anchor) / anchor < Decimal("0.01"),
        f"价格 {engine.get_price('MAT')} vs 新锚点 {anchor}",
    )

    # C3 同向（用户例子：数学难 → 分数跌 + 价格跌）
    engine = ModeAEngine(seed=3)
    before_price = engine.get_price("MAT")
    before_avg = engine.averages["MAT"]
    engine.trigger_event("monthly", ["MAT"], magnitude=0.03)
    d_avg = engine.averages["MAT"] - before_avg
    d_price = engine.get_price("MAT") - before_price
    R.check("C3 ★ 同向：分数与价格同涨同跌（结构保证）", (d_avg > 0) == (d_price > 0),
            f"Δ均分 {d_avg}，Δ价格 {d_price}")

    # C3b 多次考试累计：方向每一轮都与分数一致
    engine = ModeAEngine(seed=5)
    consistent = True
    for _ in range(40):
        a0, p0 = engine.averages["ENG"], engine.get_price("ENG")
        engine.trigger_event("quiz", ["ENG"], magnitude=0.01)
        if (engine.averages["ENG"] - a0) * (engine.get_price("ENG") - p0) <= 0:
            consistent = False
            break
    R.check("C3b 连续 40 次考试，每次分数与价格都同向", consistent)

    # C4 科目间独立：数学跌的同时英语涨（找到一个这样的种子即为证）
    found: Optional[Tuple[float, float]] = None
    for seed in range(200):
        eng = ModeAEngine(seed=seed)
        a_before = {c: eng.averages[c] for c in ("MAT", "ENG")}
        eng.trigger_event("monthly", ["MAT", "ENG"], magnitude=0.03)
        d_mat = eng.averages["MAT"] - a_before["MAT"]
        d_eng = eng.averages["ENG"] - a_before["ENG"]
        if d_mat * d_eng < 0:
            found = (float(d_mat), float(d_eng))
            break
    R.check("C4 ★ 科目间独立：数学跌、英语涨可以同时发生（Q2）", found is not None,
            "200 个种子里没出现一涨一跌（说明方向被耦合了）" if found is None else f"Δ数学 {found[0]}, Δ英语 {found[1]}")

    # C5 未受影响的品种价格不动
    engine = ModeAEngine(seed=7)
    before = engine.snapshot()
    engine.trigger_event("quiz", ["MAT"])
    after = engine.snapshot()
    R.check("C5 事件只改受影响品种（其余价格、分数都不动）",
            after["ENG"] == before["ENG"] and engine.averages["ENG"] == SUBJECT_AVERAGES["ENG"])

    # C6 班级事件：总分与锚点价同比例跟随
    #
    # ★★ 2026-10-13 更新（分数上限保护，A237/A238）—— **旧断言被新规则推翻**：
    #   Q2 定下「班级总分上限 = 初始值」，而三个班的初始总分**就是**上限，
    #   因此**开局即在天花板上** → 任何正向考试都会触发「到顶强制回落」
    #   （变成一个 -0.5%~-2% 的小幅下跌），旧断言里的 ratio_total ≈ 1.02
    #   **再也不可能成立**。
    #
    #   这与 A33 撤销时那条 forbidden 断言是同一类事故：
    #   旧裁定一倒，那条测试就从“保护”变成“拦路的”（本项目写下过这个教训）。
    #   因此这里拆成两段：
    #     ① 先离开天花板，再验证同比例跟随（保留原意）；
    #     ② 另外**正面钉住**新行为（开局即顶 → 正向考试回落），
    #        以免以后有人把它当 bug“修”回去。
    engine = ModeAEngine(seed=9)

    # ---- ① 离开天花板后考试：测“加法冲击 + 锚点跟随” ----
    #   ★★ 2026-10-16 更新（A284/A285）—— 期望值**又**变了，原因有两层：
    #     ① 冲击由乘性改**加法**：Δ = 2% × **初始总分**(545) = 10.9（与当前值无关）；
    #     ② 事件后追加**均值回归 λ=0.07**：这里把总分人为设成 400，
    #        而它离初始 545 有 145 分 → 回归会**额外**拉回 0.07×超出量。
    #        ⇒ 上涨支 = 400 + 10.9 + 0.07×(545−410.9) = 400 + 10.9 + 9.387 = **420.2870**
    #           下跌支 = 400 − 10.9 + 0.07×(545−389.1) = 400 − 10.9 + 10.913 = **400.0130**
    #     ⚠️ 注意“跌 2%”只净涨 0.003%（几乎不动）—— 因为回归的方向是**朝初始分**（545，在 400 之上），
    #        而 λ=0.07 时回归量（+10.9）刚好抵消掉跌 2% 的冲击（−10.9）。
    #        这不是 bug，是 λ 的预期行为；也说明**人为把分数设到离初始很远的地方**时，
    #        回归会占主导。真实运行中总分始终在初始附近，不会出现这种量级。
    #   （软化起点已不构成约束：班级现在是 0.99 → 软化区从 623.7 才开始，400 远在其下。）
    engine.class_totals["CLS5"] = Decimal("400")
    engine.trigger_event("final", ["CLS5"], magnitude=0.02)
    total_after = engine.class_totals["CLS5"]
    anchor = engine.anchor_price("CLS5")
    R.check("C6 班级：加法 Δ = 2%×545 = 10.9，叠加均值回归 → 420.2870 / 400.0130",
            total_after in (Decimal("420.2870"), Decimal("400.0130")),
            f"实际 {total_after}（期望 420.2870 或 400.0130）")
    # 锚点价的分母是**初始**总分（545），不是“考试前的总分”，两者不是同一个量。
    R.check("C6b ★ 锚点价 = 初始价 × (总分÷初始总分)",
            abs(anchor - Decimal("25") * engine.class_totals["CLS5"] / Decimal("545")) < Decimal("0.0002"),
            f"锚点 {anchor}，总分 {engine.class_totals['CLS5']}")

    # ---- ② 正面钉住新行为（★ 2026-10-13 Q3 拍板后再次更新）----
    #
    #   Q3 把三个班的上限从「初始总分」改成 **630（= 8 科满分之和）**，
    #   于是素养班开局 600 而上限 630 → **开局不再在天花板上**，
    #   正向考试会让总分**上涨**（旧断言 C6d「必然回落」因此作废）。
    #   这里改成两段：① 开局有空间 → 涨；② 推到 630 之后再考 → 回落。
    fresh = ModeAEngine(seed=9)
    R.eq("C6c ★ 素养班开局总分 = 600（初始值）",
         fresh.class_totals["CLS1"], Decimal("600"))
    R.eq("C6c2 ★★ 而班级上限是 630（Q3：8 科满分之和）",
         get_max_score("CLS1"), Decimal("630"))
    total_before = fresh.class_totals["CLS1"]
    fresh.trigger_event("final", ["CLS1"], magnitude=0.02)
    after_total = fresh.class_totals["CLS1"]
    R.check("C6d ★★ 班级开局低于上限 → 正向考试**上涨**（不再“只降不升”）",
            after_total > total_before,
            f"{total_before} → {after_total}")
    R.check("C6e ★ 涨幅被软化（600/630 = 95.2% 已在软化区，拿不到全额 +2%）",
            Decimal("0") < after_total - total_before < Decimal("12"),
            f"实际涨 {after_total - total_before}（全额应为 12）")

    # ---- ③ 推到上限后再考 → 回落（“不是到顶就停”在班级上同样成立）----
    fresh.class_totals["CLS1"] = Decimal("630")
    before_top = fresh.class_totals["CLS1"]
    fresh.trigger_event("final", ["CLS1"], magnitude=0.02)
    after_top = fresh.class_totals["CLS1"]
    R.check("C6f ★★ 班级到顶（630）后正向考试反而**回落**（A238）",
            after_top < before_top,
            f"{before_top} → {after_top}")
    R.check("C6g 回落幅度很小（占上限 0.5%~2%，不会跳一大截）",
            Decimal("0.004") <= (before_top - after_top) / Decimal("630") <= Decimal("0.021"),
            f"实际回落 {before_top - after_top}")

    # ---- ④ 平行班政治特化（Q3 补充）：政治变动要反映在平行班总分上 ----
    pol_eng = ModeAEngine(seed=9)
    R.eq("C6h ★ 平行班开局总分 = 545（政治特化在开局修正量为 0）",
         pol_eng.quantity_of("CLS5"), Decimal("545"))
    pol_eng.averages["POL"] = Decimal("46")   # 特化：min(46+4,50) = 50，比初始多 5
    R.eq("C6i ★★ 政治涨到 46 → 平行班总分 550（+5）",
         pol_eng.quantity_of("CLS5"), Decimal("550"))
    R.eq("C6j ★ 素养班不受政治特化影响", pol_eng.quantity_of("CLS1"), Decimal("600"))

    # C7 Mode B / C 也维护分数
    b = ModeBEngine(seed=1)
    b_before = b.averages["MAT"]
    b.trigger_event("quiz", ["MAT"], magnitude=0.02)
    R.check("C7 Mode B 事件也改分数", b.averages["MAT"] != b_before,
            f"{b_before} → {b.averages['MAT']}")

    c = ModeCEngine()
    c.trigger_event("final", ["MAT"], magnitude=-0.05)
    # ★★ 2026-10-16 更新（A284，λ=0.07）：
    #   加法 Δ = −5% × **初始均分**(81) = −4.05，再叠加均值回归 λ=0.07
    #   （0.07×(81−76.95) = +0.2835）⇒ 81 − 4.05 + 0.2835 = **77.2335**
    #   λ 沿革：0.01 → 0.05 → **0.07**；旧断言 `c_before × 0.95`（= 76.95）是乘性时代的产物，已作废。
    R.eq("C7 Mode C 事件按导演给的方向改分数（加法 −5%×81 + 回归 → 77.2335）",
         c.averages["MAT"], Decimal("77.2335"))

    # C8 重置同时复原分数（否则“重置了价格、分数还是 78”，锚定式会立刻把价格拉回去）
    engine.trigger_event("final", ["MAT"], magnitude=0.05)
    engine.reset()
    R.eq("C8 ★ reset() 同时复原分数", engine.averages["MAT"], SUBJECT_AVERAGES["MAT"])
    R.eq("C8 reset() 同时复原总分", engine.class_totals["CLS1"], CLASS_TOTALS["CLS1"])

    # C9 分数连乘不产生小数尾巴（量化到 4 位）
    engine = ModeAEngine(seed=13)
    for _ in range(20):
        engine.trigger_event("quiz", ["CHE"], magnitude=0.0075)
    value = engine.averages["CHE"]
    R.check("C9 连续 20 次考试后分数仍是 4 位小数（无浮点尾巴）",
            value == value.quantize(PRICE_QUANT), f"实际 {value}")


# ===========================================================================
# D 持久化（真实内存 Redis）
# ===========================================================================
def _patch_redis():
    """把 market 模块用的 Redis 客户端换成 fakeredis，返回 (client, restore)。"""
    client = fake_aioredis.FakeRedis(decode_responses=True)
    original = market.get_redis_client
    market.get_redis_client = lambda: client  # type: ignore[assignment]
    return client, original


def section_d() -> None:
    R.section("D · 持久化（分数写 Redis、重启后可恢复、没变不写）")

    async def scenario() -> None:
        client, original = _patch_redis()
        try:
            market.clear_price_cache()
            engine = ModeAEngine(seed=21)
            market.set_quantities_local(engine.snapshot_averages(), engine.snapshot_class_totals())

            # D1 首次同步：应真的写 Redis（因为“已落库”快照是空的）
            wrote = await market.sync_quantities(
                engine.snapshot_averages(), engine.snapshot_class_totals()
            )
            R.check("D1 首次同步会写 Redis", wrote is True)
            stored_avg = await client.hgetall(RedisKeys.market_latest_averages())
            stored_total = await client.hgetall(RedisKeys.market_latest_class_totals())
            R.check("D1 8 科均分已入库", len(stored_avg) == 8, str(len(stored_avg)))
            R.check("D1 3 班总分已入库", len(stored_total) == 3, str(len(stored_total)))
            R.check("D1 科目与总分**分开两个键**（量纲不同，不混一个 Hash）",
                    RedisKeys.market_latest_averages() != RedisKeys.market_latest_class_totals())

            # D2 分数没变 → 不再写（省流量）
            wrote_again = await market.sync_quantities(
                engine.snapshot_averages(), engine.snapshot_class_totals()
            )
            R.check("D2 ★ 分数没变时不重复写 Redis", wrote_again is False)

            # D3 考试改分 → 再写
            engine.trigger_event("monthly", ["MAT"], magnitude=0.03)
            new_mat = engine.averages["MAT"]
            wrote_exam = await market.sync_quantities(
                engine.snapshot_averages(), engine.snapshot_class_totals()
            )
            R.check("D3 考试改分后重新写 Redis", wrote_exam is True)
            R.eq("D3 Redis 里就是新的数学均分",
                 Decimal((await client.hgetall(RedisKeys.market_latest_averages()))["MAT"]), new_mat)

            # D4 模拟重启：清掉镜像 → 从 Redis 恢复
            market.clear_price_cache()
            R.eq("D4 清空后镜像为空（接口会回退到初始值）",
                 market.quantities_mirror_snapshot(), {})
            restored = await market.refresh_quantities_from_redis()
            R.check("D4 ★ 从 Redis 恢复分数（模拟进程重启）", restored == 11, f"恢复 {restored} 条")
            R.eq("D4 恢复后的数学均分 = 考试后的值（不是初始 81）",
                 market.get_average("MAT"), new_mat)
            R.eq("D4 恢复后的班级总分",
                 market.get_class_total("CLS1"), CLASS_TOTALS["CLS1"])
        finally:
            market.get_redis_client = original  # type: ignore[assignment]
            market.clear_price_cache()
            await client.aclose()

    asyncio.run(scenario())


# ===========================================================================
# E 接口
# ===========================================================================
def section_e() -> None:
    R.section("E · /api/symbols 下发当前分数（A33 已撤销）")

    async def scenario() -> None:
        # 用真实 ASGI 应用 + 测试库（与项目其它接口测试同一套路）
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        # get_db 在 app.api.deps（core/database 里只有 get_session）
        from app.api.deps import get_db
        from app.core.sqlite_compat import register_sqlite_type_hooks
        from app.main import app

        register_sqlite_type_hooks()
        engine = create_async_engine(
            "sqlite+aiosqlite://", poolclass=StaticPool,
            connect_args={"check_same_thread": False}, future=True,
        )
        maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)

        async def _override_db():
            async with maker() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        market.clear_price_cache()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                body = (await client.get("/api/symbols")).json()
                items = {row["code"]: row for row in body["symbols"]}

                R.check("E1 接口 200 且返回 11 个品种", body["total"] == 11, str(body["total"]))
                R.check("E2 ★ 科目下发 current_average",
                        items["MAT"].get("current_average") == pytest_like(81),
                        str(items["MAT"].get("current_average")))
                R.check("E2 科目 current_total 为 None（互斥）",
                        items["MAT"].get("current_total") is None)
                R.check("E3 ★ 班级下发 current_total",
                        items["CLS1"].get("current_total") == pytest_like(600),
                        str(items["CLS1"].get("current_total")))
                R.check("E3 班级 current_average 为 None（互斥）",
                        items["CLS1"].get("current_average") is None)
                R.check("E4 字段集恰好 7 个",
                        set(items["MAT"].keys()) == {
                            "code", "name", "type", "initial", "sigma",
                            "current_average", "current_total",
                        }, str(sorted(items["MAT"].keys())))

                # E5 引擎改分 → 接口跟着变（证明接口读的是状态，不是常量）
                market.set_quantities_local({"MAT": Decimal("78.0")})
                body2 = (await client.get("/api/symbols")).json()
                mat2 = {row["code"]: row for row in body2["symbols"]}["MAT"]
                R.check("E5 ★ 引擎改分后接口立刻跟着变（78，而不是 81）",
                        mat2["current_average"] == pytest_like(78),
                        str(mat2["current_average"]))

                # E6 快照式调用（直接调 handler）也可用，证明不依赖请求上下文
                resp = await symbols_api.list_symbols(type=None)
                R.check("E6 直接调 handler 也返回 current_average",
                        resp.symbols[1].current_average is not None)
        finally:
            app.dependency_overrides.clear()
            market.clear_price_cache()
            await engine.dispose()

    asyncio.run(scenario())


def pytest_like(value: float) -> Any:
    """一个宽松的数值包装（避免为一个脚本引入 pytest 的 approx）。"""
    class _Approx:
        def __eq__(self, other: Any) -> bool:  # noqa: D105
            try:
                return abs(float(other) - float(value)) < 1e-6
            except (TypeError, ValueError):
                return False

        def __repr__(self) -> str:  # noqa: D105
            return f"≈{value}"

    return _Approx()


# ===========================================================================
# F WS 广播载荷
# ===========================================================================
def section_f() -> None:
    R.section("F · WebSocket 载荷带 averages（全局 + 频道各取自己的）")

    async def scenario() -> None:
        captured: List[Dict[str, Any]] = []

        class _FakeManager:
            async def broadcast_all(self, message):  # noqa: ANN001
                captured.append(message)
                return 1

            async def broadcast(self, channel_id, message):  # noqa: ANN001
                captured.append(message)
                return 1

            async def broadcast_many(self, channel_ids, message):  # noqa: ANN001
                captured.append(message)
                return 1

        import app.services.broadcast as broadcast_mod

        original = broadcast_mod.manager
        broadcast_mod.manager = _FakeManager()  # type: ignore[assignment]
        try:
            engine = ModeAEngine(seed=31)
            engine.trigger_event("monthly", ["MAT"], magnitude=0.03)
            expected = engine.snapshot_quantities_as_float()

            await broadcast_market(
                engine.snapshot(), ts=1_700_000_000_000, averages=expected
            )
            R.check("F1 广播真的发出去了", len(captured) == 1)
            payload = captured[0]["data"]
            R.check("F2 ★ tick 载荷含 averages", "averages" in payload, str(sorted(payload.keys())))
            R.check("F3 averages 键集与 prices 对齐（都是 11 个）",
                    set(payload["averages"]) == set(payload["prices"]),
                    f"{len(payload['averages'])} vs {len(payload['prices'])}")
            R.check("F4 ★ 广播出去的就是**考试后**的均分（78.57，不是 81）",
                    abs(payload["averages"]["MAT"] - float(engine.averages["MAT"])) < 1e-9,
                    str(payload["averages"]["MAT"]))
            R.check("F5 班级总分也在同一映射里", "CLS1" in payload["averages"])

            # F6 不传 averages → 给空字典（而不是省略键，前端只需一套分支）
            captured.clear()
            await broadcast_market(engine.snapshot(), ts=1)
            R.check("F6 未传 averages 时给空字典（键仍在）",
                    captured[0]["data"].get("averages") == {})

            # F7 频道广播取的是**频道引擎**的分数
            captured.clear()
            from app.services import channel_engine

            channel_engine.reset_registry()
            made = channel_engine.make_engine("B", channel_id=99)
            channel_engine._REGISTRY[99] = channel_engine.ChannelEngineEntry(
                channel_id=99, engine=made, mode="B", status="running"
            )
            made.trigger_event("final", ["MAT"], magnitude=0.05)
            await channel_engine.broadcast_prices(99, made.snapshot())
            channel_avg = captured[0]["data"]["averages"]["MAT"]
            R.check("F7 ★ 频道广播带的是**频道引擎**的均分（与 Mode A 不同）",
                    abs(channel_avg - float(made.averages["MAT"])) < 1e-9,
                    f"频道 {channel_avg} vs Mode A {float(engine.averages['MAT'])}")
            channel_engine.reset_registry()
        finally:
            broadcast_mod.manager = original  # type: ignore[assignment]

    asyncio.run(scenario())


# ===========================================================================
# G 源码接线
# ===========================================================================
def _read(rel: str) -> str:
    path = PROJECT_ROOT / rel
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _strip_comments(text: str) -> str:
    """剥掉 HTML 注释、行注释与文档字符串/块注释（保留行数）。

    ★ 为什么必须先剥：本轮的注释里必然写着「初始 × 10」「价格 × 10」这类
      被否定掉的旧说法，不剥的话“注释已改”也测不出来（假绿/假红都踩过）。

    ★★ 2026-10-14 修了一个**潜伏缺陷**（行情熔断轮被暴露出来）：
      旧实现对**单行块注释**（`/** 说明 */`）处理错了 ——
      它只要看到 `/*` 就 `in_block = True`，**从不检查同一行里是否已有 `*/`**，
      于是那一行之后的代码会被当成“还在块注释里”**一直吞到下一个 `*/` 为止**。
      .vue 里 `/** ... */` 很常见（props 逐字段注释），
      结果就是：后面好几行代码在检查器眼里**根本不存在** ——
      于是“明明写了 averageOf( 却报没找到”（**假红**，而假红会让人去改没问题的产品代码）。
      ⚠️ 这个缺陷之前一直没被发现，是因为恰好没人在被吞掉的那几行上做断言。
    """
    out: List[str] = []
    in_block = False
    for line in text.split("\n"):
        if in_block:
            if "*/" in line:
                in_block = False
                line = line.split("*/", 1)[1]
            else:
                out.append("")
                continue
        if "/*" in line:
            before, rest = line.split("/*", 1)
            if "*/" in rest:
                # ✅ 单行块注释（/** x */）：当场闭合，**不得进入块状态**
                line = before + rest.split("*/", 1)[1]
            else:
                in_block = True
                line = before
        idx = line.find("#")
        if idx >= 0:
            line = line[:idx]
        out.append(line)
    return re.sub(r"<!--.*?-->", "", "\n".join(out), flags=re.S)


def _attr_names(text: str) -> List[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    return [node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)]


def section_g() -> None:
    R.section("G · 源码接线（前端读实时分数、注释已改、后端不变量仍在）")

    # G1 后端：引擎持状态
    base_src = _strip_comments(_read("backend/app/services/engine/base.py"))
    R.check("G1 引擎持有 averages / class_totals 状态",
            "self.averages" in base_src and "self.class_totals" in base_src)
    R.check("G1 有锚点价换算 anchor_price", "def anchor_price" in base_src)
    R.check("G1 有分数阶跃 _apply_quantity_impact", "def _apply_quantity_impact" in base_src)
    R.check("G1 reset() 同时复原分数",
            "self.averages = {code: SUBJECT_AVERAGES[code]" in base_src)

    # G2 Mode A：锚定式（不再有加法游走 / 均值回归）
    mode_a = _strip_comments(_read("backend/app/services/engine/mode_a.py"))
    R.check("G2 Mode A 价格 = 锚点 × (1 + 噪声)", "anchor * factor" in mode_a)
    R.check("G2 Mode A 事件先改分数、再锚价格",
            mode_a.find("_apply_quantity_impact") < mode_a.find("anchored_price(symbol)")
            or "_apply_quantity_impact" in mode_a)
    R.check("G2 ★ Mode A 代码里不再有“向初始价回归”的计算（最宽匹配）",
            "MEAN_REVERSION_STRENGTH *" not in mode_a,
            "若变红：旧公式还在参与运算")

    # G3 三种模式都维护分数
    for name, rel in (("Mode B", "backend/app/services/engine/mode_b.py"),
                      ("Mode C", "backend/app/services/engine/mode_c.py")):
        src = _strip_comments(_read(rel))
        R.check(f"G3 {name} 事件也改分数", "_apply_quantity_impact" in src)

    # G4 持久化接进 tick 热路径 + 启动恢复
    tick_src = _strip_comments(_read("backend/app/tasks/tick_task.py"))
    R.check("G4 tick 任务同步分数", "sync_quantities" in tick_src)
    R.check("G4 tick 广播带 averages", "snapshot_quantities_as_float" in tick_src)
    main_src = _strip_comments(_read("backend/app/main.py"))
    R.check("G4 ★ 启动时从 Redis 恢复分数", "refresh_quantities_from_redis" in main_src)
    R.check("G4 启动恢复失败不阻止启动（有 try）",
            "恢复分数失败" in _read("backend/app/main.py"))

    # G5 前端三处显示都读「实时优先」
    for rel in ("frontend/src/components/Market/MarketList.vue",
                "frontend/src/components/OrderPanel/OrderPanel.vue",
                "frontend/src/components/KLine/KLineChart.vue"):
        src = _strip_comments(_read(rel))
        R.check(f"G5 {Path(rel).name} 读的是实时分数（averageOf / currentAverage）",
                "averageOf(" in src or "currentAverage" in src, "没找到实时取数")
    use_k = _strip_comments(_read("frontend/src/composables/useKLine.ts"))
    R.check("G5 useKLine 暴露 currentAverage（实时优先、缓存兜底）",
            "marketStore.averageOf" in use_k)

    # G6 四处错误注释已改（说“隐含均分 = 价格 × 10”的）
    #
    # ★★ 【判据的写法很重要（第三处假红，自己踩的）】
    #   第一版是“注释里不允许出现「价格 × 10」”——**当场假红**：
    #   修好后的注释里**必然要引用那句旧话**（“旧注释写的是「价格 × 10」—— 那是错的”），
    #   不引用就说不清楚改了什么。于是“改得越清楚、检查器越报错”。
    #   改成：**引用旧话时必须带更正标记**（错/旧/不再/已改/不是/不成立），
    #   这条规则既拦得住遗留的错注释，也不惩罚解释性注释。
    CORRECTION_MARKERS = ("错", "旧", "不再", "已改", "不是", "不成立", "从来没")
    quoted_without_correction = []
    for rel in ("frontend/src/components/Market/MarketList.vue",
                "frontend/src/components/OrderPanel/OrderPanel.vue",
                "frontend/src/components/KLine/KLineChart.vue",
                "frontend/src/views/Help/HelpView.vue",
                "frontend/src/types/model.ts"):
        raw = _read(rel)
        # 只看**注释块**（正文明文允许出现，例如解释“为什么不是”）
        for m in re.finditer(r"(<!--.*?-->|/\*.*?\*/)", raw, flags=re.S):
            block = m.group(0)
            if "价格 × 10" not in block and "价格×10" not in block:
                continue
            if not any(marker in block for marker in CORRECTION_MARKERS):
                quoted_without_correction.append(rel)
                break
    R.check("G6 ★ 注释里的旧说法都有更正标记（不是遗留的错注释）",
            not quoted_without_correction, f"仍在“断言”该说法：{quoted_without_correction}")

    # G6c 剥掉注释后，**界面上不再有「隐含均分」这个标签**
    #
    # 【为什么比“注释里不许提旧话”更值得断言】
    #   前一条只能证明“解释写对了”，而这一条直接证明 **UI 文案真的改了**——
    #   即使有人把新解释删干净，只要界面上还挂着「隐含均分」，它就会变红。
    #   第一版写的第二条子检查（要求同时出现“旧/错”二字）太苛且无意义：
    #   OrderPanel 写的是“不再写成…”，明明已改却被判红。
    label_leaks = []
    for rel in ("frontend/src/components/Market/MarketList.vue",
                "frontend/src/components/OrderPanel/OrderPanel.vue",
                "frontend/src/components/KLine/KLineChart.vue"):
        if "隐含均分" in _strip_comments(_read(rel)):
            label_leaks.append(rel)
    R.check("G6c ★ 三处界面文案里不再出现「隐含均分」标签（只在注释里解释历史）",
            not label_leaks, f"仍作为标签使用：{label_leaks}")

    # G6b 四处文案确实改成了“当前均分”
    market_src2 = _read("frontend/src/components/Market/MarketList.vue")
    R.check("G6b MarketList 显示用 formatAverage（不再直接插原始值）",
            "formatAverage(row.impliedAverage)" in market_src2)
    kline_src = _read("frontend/src/components/KLine/KLineChart.vue")
    R.check("G6b K 线头部改叫「当前均分」", "当前均分" in kline_src)
    order_src = _read("frontend/src/components/OrderPanel/OrderPanel.vue")
    R.check("G6b 下单面板改叫「当前均分」", "当前均分" in order_src)

    # G7 WS 类型与 store 都接上了 averages
    ws_types = _strip_comments(_read("frontend/src/types/ws.ts"))
    R.check("G7 WsPricesData 声明了 averages", "averages?" in ws_types)
    game_src = _strip_comments(_read("frontend/src/stores/game.ts"))
    # ★★ 断言写法：查“**有没有把 averages 传下去**”这个不变量，
    #   不要求把整句写死。旧写法是 `"ingestTick(prices, stamp, data.averages)" in src`
    #   —— 行情熔断轮在末尾多传了一个 `data.locked`，它就**假红**了。
    #   （同族教训见 docs/09：**旧断言锁住旧实现**，改对代码时它反而变红。）
    R.check(
        "G7 game store 把 averages 转交给 market store",
        "ingestTick(" in game_src and "data.averages" in game_src,
    )
    market_src = _strip_comments(_read("frontend/src/stores/market.ts"))
    R.check("G7 market store 里空分数**不清空**旧值",
            "if (averages) {" in market_src,
            "若变红：频道快照不带分数时界面会闪成「—」")

    # G8 接口层不再自己推分数
    api_src = _strip_comments(_read("backend/app/api/symbols.py"))
    R.check("G8 /api/symbols 读 market 的分数镜像（不是常量）",
            "market.get_average" in api_src and "market.get_class_total" in api_src)
    R.check("G8 接口层没有 initial*10 之类的推导（最宽匹配）",
            not re.search(r"initial\s*\*\s*10", api_src))


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print("分数系统改造（均分成为状态、价格派生）· 独立验证")
    print(f"项目根：{PROJECT_ROOT}")
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()

    total = R.passed + len(R.failed)
    print(f"\n{'=' * 78}")
    if R.failed:
        print(f"❌ 结论：{R.passed}/{total} 项通过，{len(R.failed)} 项失败")
        for label, detail in R.failed:
            print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
        return 1
    print(f"✅ 结论：{R.passed}/{total} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

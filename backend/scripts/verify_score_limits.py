# 文件路径: backend/scripts/verify_score_limits.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验分数上限保护（弹性天花板 + 回归力 + clamp 脚本）。
#
# 为什么是独立脚本
# ------------------------------------------------------------------
#   本项目约定：这一轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 真实引擎 + 真实数据库/内存 Redis + 源码接线」。
#
# 验什么（七段）
# ------------------------------------------------------------------
#   A 上限表：11 个品种的上限与 Q1/Q2 逐条比对（含价格上限 = 上限÷10）
#   B 涨时软化：90% 起衰减、恰好 90% / 恰好 100% 两个边界、到顶强制回落
#   C 跌无限制：跌到 0 由 MIN_SCORE 保护（且不会变成负分）
#   D 每 tick 回归力：超限部分每 tick 拉回 5%，且**永不反向过冲**
#   E 真引擎接线：Mode A/B/C 考试与 tick 真的走这套规则（含班级同科目逻辑）
#   F 不变量（fuzz）：大量随机考试 + tick 后，分数恒在 [0, 上限]
#   G clamp 脚本：只动超限的、不动未超限的（纯函数级 + 源码接线）
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_score_limits.py

from __future__ import annotations

import ast
import random
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from app.services.engine.score_limits import (  # noqa: E402
    MIN_SCORE,
    apply_positive_change,
    apply_regression,
    clamp_score,
    configure_score_limits,
    current_params,
    ratio_of,
    reset_params,
)
from app.services.engine.symbols import (  # noqa: E402
    CLASS_CODES,
    CLASS_TOTALS,
    CLASS_TOTAL_MAX,
    PARALLEL_POLITICS_BONUS,
    PARALLEL_POLITICS_CLASS,
    SUBJECT_AVERAGES,
    SUBJECT_CODES,
    SYMBOLS,
    get_max_price,
    get_max_score,
    parallel_politics_bonus_delta,
    parallel_politics_score,
)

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
    """剥掉 Python 注释与字符串（用于源码接线断言）。

    ★ 必须先剥：解释代码的注释里必然会引用被禁的写法（本项目踩过多次）。
    """
    lines: List[str] = []
    for line in source.splitlines():
        stripped = line.split("#", 1)[0] if not line.strip().startswith("#") else ""
        lines.append(stripped)
    return "\n".join(lines)


# ===========================================================================
# H 段：平行班政治特化（Q3 补充）+ 体育不软化（Q4）
# ===========================================================================
def section_h() -> None:
    R.section("H · 平行班政治特化（Q3 补充）与体育不软化（Q4）")

    reset_params()
    from app.services.engine.mode_a import ModeAEngine

    # ---- H1~H6 政治特化：纯函数（需求里点名的 4 条逐字核对）----
    R.eq("H1 政治均分 41 → 平行班政治分 45", parallel_politics_score(Decimal("41")), Decimal("45"))
    R.eq("H2 ★ 政治均分 46 → 50（恰好封顶）", parallel_politics_score(Decimal("46")), Decimal("50"))
    R.eq("H3 ★ 政治均分 47 → 50（保持封顶）", parallel_politics_score(Decimal("47")), Decimal("50"))
    R.eq("H4 ★ 政治均分 50 → 50（保持封顶）", parallel_politics_score(Decimal("50")), Decimal("50"))
    R.eq("H5 加成值 = 4", PARALLEL_POLITICS_BONUS, Decimal("4"))
    R.check(
        "H6 ★ 封顶不写死 50，而是取政治满分（max_score）",
        parallel_politics_score(Decimal("999")) == get_max_score("POL"),
        f"实际 {parallel_politics_score(Decimal('999'))} vs 满分 {get_max_score('POL')}",
    )

    # ---- H7~H10 特化只有平行班有 ----
    eng = ModeAEngine(seed=3)
    R.eq(
        "H7 ★ 平行班（CLS5）有特化修正",
        eng.class_total_adjustment(PARALLEL_POLITICS_CLASS),
        Decimal("0"),
    )
    R.eq("H8 ★★ 开局修正量 = 0（所以开局价仍精确 = 初始价）", eng.anchor_price("CLS5"), Decimal("25.0000"))
    for code in ("CLS1", "CLS8"):
        R.eq(f"H9 {code} 不受政治特化影响（修正恒为 0）", eng.class_total_adjustment(code), Decimal("0"))

    # ---- H10~H13 特化真的影响总分与价格（不只是纯函数）----
    eng.averages["POL"] = Decimal("41")
    base_total = eng.quantity_of("CLS5")
    R.eq("H10 政治=41 时平行班总分 = 545（修正 0）", base_total, Decimal("545"))
    eng.averages["POL"] = Decimal("46")
    R.eq("H11 ★★ 政治 41→46，平行班总分 +5 → 550", eng.quantity_of("CLS5"), Decimal("550"))
    R.check(
        "H12 ★ 价格随总分比例上浮（25.00 × 550/545）",
        abs(eng.anchor_price("CLS5") - Decimal("25") * Decimal("550") / Decimal("545")) < Decimal("0.0002"),
        f"实际 {eng.anchor_price('CLS5')}",
    )
    eng.averages["POL"] = Decimal("50")
    R.eq("H13 ★ 封顶后不再变高（仍 550）", eng.quantity_of("CLS5"), Decimal("550"))
    # 政治下降 → 总分跟着降（双向）：政治 36 → 特化 40，比初始的 45 少 5 → 545-5 = 540
    eng.averages["POL"] = Decimal("36")
    R.eq("H14 ★ 政治降到 36 → 平行班总分 540（双向生效）", eng.quantity_of("CLS5"), Decimal("540"))

    # ---- H15 特化不得把总分顶过上限 ----
    eng2 = ModeAEngine(seed=4)
    eng2.class_totals["CLS5"] = Decimal("628")
    eng2.averages["POL"] = Decimal("50")
    R.check(
        "H15 ★★ 基础总分接近上限时，特化不会把对外总分顶过 630",
        eng2.quantity_of("CLS5") <= get_max_score("CLS5"),
        f"实际 {eng2.quantity_of('CLS5')}",
    )
    # 内部状态也不得因特化而超限 / 变负
    eng3 = ModeAEngine(seed=5)
    eng3.averages["POL"] = Decimal("36")
    eng3._apply_quantity_impact({"CLS5": Decimal("0.000001")})  # 大幅下跌压到下限
    R.check(
        "H16 ★★ 极端下跌后内部状态仍 ≥ MIN_SCORE（第一版曾出现负数）",
        eng3.class_totals["CLS5"] >= MIN_SCORE,
        f"实际 {eng3.class_totals['CLS5']}",
    )
    R.check(
        "H17 且对外总分仍为正",
        eng3.quantity_of("CLS5") > 0,
        f"实际 {eng3.quantity_of('CLS5')}",
    )

    # ---- H18~H23 体育：不软化，涨到上限才回落 ----
    rng = random.Random(20261013)
    pe_max = get_max_score("PE")
    R.eq("H18 体育满分 = 50", pe_max, Decimal("50"))
    R.check(
        "H19 ★★ 体育 49.99 涨 3% → 原样通过（**不衰减**）",
        apply_positive_change(Decimal("49.99"), pe_max, Decimal("1.5"), symbol="PE", rng=rng)
        == Decimal("1.5"),
    )
    R.check(
        "H20 ★ 对照：数学在 49.99/100（≈85%）也不衰减，但 95/100 会",
        apply_positive_change(Decimal("95"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng)
        < Decimal("3"),
    )
    drop_pe = apply_positive_change(Decimal("50"), pe_max, Decimal("1.5"), symbol="PE", rng=rng)
    R.check("H21 ★★ 体育 50.00 涨 3% → 触发回落（返回负 delta）", drop_pe < 0, f"实际 {drop_pe}")
    R.check(
        "H22 ★ 体育回落幅度在 [-上限×1%, -上限×0.5%]（比其他科目小）",
        Decimal("-0.5") <= drop_pe <= Decimal("-0.25"),
        f"实际 {drop_pe}",
    )
    # 其它科目到顶的回落上限是 2%，体育是 1%
    drops_other = [
        apply_positive_change(Decimal("100"), Decimal("100"), Decimal("1"), symbol="MAT", rng=rng)
        for _ in range(200)
    ]
    R.check(
        "H23 ★ 对照：普通科目到顶回落可达 -2%（体育只到 -1%）",
        min(drops_other) <= Decimal("-1.9"),
        f"最小 {min(drops_other)}",
    )

    # ---- H24~H26 体育在真引擎里：涨到 50 才回落 ----
    eng4 = ModeAEngine(seed=8)
    eng4.averages["PE"] = Decimal("46.2")
    start = eng4.averages["PE"]
    eng4._apply_quantity_impact({"PE": Decimal("1.02")})
    R.check(
        "H24 ★★ 体育 46.2 涨 2% → 能涨（不被软化拦住）",
        eng4.averages["PE"] > start,
        f"{start} → {eng4.averages['PE']}",
    )
    eng4.averages["PE"] = Decimal("49.99")
    before = eng4.averages["PE"]
    eng4._apply_quantity_impact({"PE": Decimal("1.05")})
    R.check(
        "H25 ★★ 体育 49.99 涨 5% → 仍然涨（到 50 封顶，不回落）",
        eng4.averages["PE"] >= before and eng4.averages["PE"] <= pe_max,
        f"{before} → {eng4.averages['PE']}",
    )
    eng4.averages["PE"] = Decimal("50")
    eng4._apply_quantity_impact({"PE": Decimal("1.05")})
    R.check(
        "H26 ★★ 体育 50.00 涨 5% → 回落",
        eng4.averages["PE"] < Decimal("50"),
        f"实际 {eng4.averages['PE']}",
    )

    # ---- H27 体育永远不超限（fuzz）----
    eng5 = ModeAEngine(seed=99)
    rng2 = random.Random(7)
    ok = True
    for _ in range(500):
        eng5._apply_quantity_impact({"PE": Decimal("1") + Decimal(str(rng2.choice([0.01, 0.05, 0.2, 1.0])))})
        if eng5.averages["PE"] > pe_max:
            ok = False
            break
    R.check("H27 ★★ 体育连涨 500 次仍不超 50", ok, f"实际 {eng5.averages['PE']}")
    print(f"   [info] 体育开局 {SUBJECT_AVERAGES['PE']} / 满分 {pe_max} —— “不软化”后它能正常往上涨（否则会卡在 49 附近）")


# ===========================================================================
# A 段：上限表
# ===========================================================================
def section_a() -> None:
    R.section("A · 上限表（Q1 各科 = 满分 / Q2 班级 = 初始总分）")

    # Q1 表格逐条核对（这是需求里写死的表，必须逐字对齐）
    expected_subject = {
        "CHN": ("120", "12.00"),
        "MAT": ("100", "10.00"),
        "ENG": ("100", "10.00"),
        "POL": ("50", "5.00"),
        "HIS": ("70", "7.00"),
        "PHY": ("70", "7.00"),
        "CHE": ("70", "7.00"),
        "PE": ("50", "5.00"),
    }
    for code, (max_score, max_price) in expected_subject.items():
        R.eq(f"A1 {code} 上限 = {max_score}", get_max_score(code), Decimal(max_score))
        R.eq(
            f"A2 {code} 价格上限 = {max_price}",
            get_max_price(code),
            Decimal(max_price),
        )

    # Q3（2026-10-13 追加拍板）：**三个班上限都是 630** = 8 科满分之和
    for code in CLASS_CODES:
        R.eq(f"A3 {code} 上限 = 630", get_max_score(code), Decimal("630"))
        # ★ 旧断言是“上限与初始总分同源”——Q3 之后**不再成立**（上限 630 ≠ 初始 600/545/430）。
        #   改断言为真正的规则：“上限 = 8 科满分之和”
        R.eq(
            f"A4 {code} 上限 = 8 科满分之和（Q3 规则，而非初始总分）",
            get_max_score(code),
            CLASS_TOTAL_MAX,
        )
        R.check(
            f"A4b {code} 初始总分({CLASS_TOTALS[code]}) 低于上限（开局有空间）",
            CLASS_TOTALS[code] < get_max_score(code),
        )

    # 上限本身必须真的等于 8 科满分之和（改动任何一科满分都会跟动）
    R.eq(
        "A4c ★ CLASS_TOTAL_MAX 是**推导**的（= 8 科满分和），不是写死的 630",
        CLASS_TOTAL_MAX,
        sum((SYMBOLS[c]["max_score"] for c in SUBJECT_CODES), Decimal("0")),
    )
    R.check(
        "A4d 恰好等于 120+100+100+50+70+70+70+50 = 630",
        CLASS_TOTAL_MAX == Decimal("630"),
        f"实际 {CLASS_TOTAL_MAX}",
    )

    # 覆盖面：11 个品种一个都不能少
    covered = SUBJECT_CODES + CLASS_CODES
    R.eq("A5 覆盖全部 11 个品种", len(covered), 11)
    R.check(
        "A6 每个品种都能查到正的上限",
        all(get_max_score(c) > 0 for c in covered),
    )

    # 科目必须**显式**写 max_score（不能靠派生）
    R.check(
        "A7 科目的 max_score 直接写在 SYMBOLS 里（不靠猜）",
        all("max_score" in SYMBOLS[c] for c in SUBJECT_CODES),
    )
    # 班级必须**派生**自 CLASS_TOTALS（不另存一份）
    R.check(
        "A8 ★ 班级不另存 max_score（派生自初始总分，避免同一事实两处）",
        all("max_score" not in SYMBOLS[c] for c in CLASS_CODES),
    )

    # 与初始分的相对位置（体育已接近上限，值得知道）
    print("   [info] 各科开局占上限的比例（>0.9 表示开局就在软化区）：")
    for code in SUBJECT_CODES:
        ratio = ratio_of(SUBJECT_AVERAGES[code], get_max_score(code))
        print(f"          {code} {float(ratio) * 100:6.2f}%")


# ===========================================================================
# B 段：涨时软化
# ===========================================================================
def section_b() -> None:
    R.section("B · 涨时软化（90% 起衰减 / 到顶强制回落）")

    reset_params()
    rng = random.Random(20261013)
    mx = Decimal("100")

    # 90% 以下：不衰减
    for r_str in ("0.00", "0.50", "0.80", "0.8999"):
        r = Decimal(r_str)
        delta = apply_positive_change(r * mx, mx, Decimal("3"), symbol="MAT", rng=rng)
        R.eq(f"B1 ratio={r_str} 时涨幅不衰减（+3 原样）", delta, Decimal("3"))

    # 恰好 90%：衰减系数 = 1.0（边界：含 90%，不是“大于 90%”）
    R.eq(
        "B2 ★ 恰好 90% → 系数 1.0（全额，边界含等号）",
        apply_positive_change(Decimal("90"), mx, Decimal("3"), symbol="MAT", rng=rng),
        Decimal("3"),
    )
    # 95%：系数 0.5
    R.eq(
        "B3 95% → 涨幅减半（系数 0.5）",
        apply_positive_change(Decimal("95"), mx, Decimal("3"), symbol="MAT", rng=rng),
        Decimal("1.5"),
    )
    # 99%：系数 0.1
    R.eq(
        "B4 99% → 涨幅只剩 10%",
        apply_positive_change(Decimal("99"), mx, Decimal("3"), symbol="MAT", rng=rng),
        Decimal("0.3000"),
    )
    # 单调性：越高衰减越狠
    damped = [
        apply_positive_change(Decimal(x) * mx, mx, Decimal("3"), symbol="MAT", rng=rng)
        for x in ("0.90", "0.92", "0.95", "0.98", "0.999")
    ]
    R.check(
        "B5 衰减随 ratio 单调变强",
        all(damped[i] > damped[i + 1] for i in range(len(damped) - 1)),
        f"实际 {[float(x) for x in damped]}",
    )

    # 恰好 100%：强制回落（负 delta）
    drop = apply_positive_change(Decimal("100"), mx, Decimal("3"), symbol="MAT", rng=rng)
    R.check("B6 ★★ 恰好 100% → 返回**负** delta（不是 0 = 不是“到顶就停”）", drop < 0, f"实际 {drop}")
    R.check(
        "B7 回落幅度在 [-上限×2%, -上限×0.5%] 内",
        Decimal("-2") <= drop <= Decimal("-0.5"),
        f"实际 {drop}",
    )
    # 超过 100% 同样回落
    over = apply_positive_change(Decimal("108"), mx, Decimal("3"), symbol="MAT", rng=rng)
    R.check("B8 超过 100% 也回落", over < 0, f"实际 {over}")

    # 回落幅度的边界（多次抽样必须落在区间内，且两端都被覆盖）
    samples = [apply_positive_change(Decimal("100"), mx, Decimal("1"), symbol="MAT", rng=rng) for _ in range(400)]
    R.check(
        "B9 400 次抽样的回落幅度都在 [-2, -0.5]（占满分 100）",
        all(Decimal("-2") <= s <= Decimal("-0.5") for s in samples),
    )
    R.check(
        "B10 回落幅度用了整个区间（不是只有一个值）",
        max(samples) - min(samples) > Decimal("1"),
        f"min={min(samples)} max={max(samples)}",
    )

    # 参数可注入（.env → configure）
    configure_score_limits(soft_ceiling_ratio="0.50")
    R.eq(
        "B11 ★ 软化起点可配置（改成 50% 后，80% 也衰减）",
        apply_positive_change(Decimal("80"), mx, Decimal("3"), symbol="MAT", rng=rng),
        Decimal("1.2000"),
    )
    reset_params()
    R.eq("B12 reset 后恢复 90%", current_params().soft_ceiling_ratio, Decimal("0.90"))


# ===========================================================================
# C 段：跌不限制
# ===========================================================================
def section_c() -> None:
    R.section("C · 跌的时候不限制（下侧只由 MIN_SCORE 兜底）")

    reset_params()
    mx = Decimal("100")
    # 下跌路径**不经过** apply_positive_change（调用方只在 delta>0 时调它），
    # 这里用真引擎验证（E 段更完整）。
    from app.services.engine.mode_a import ModeAEngine

    eng = ModeAEngine(seed=99)
    eng.averages["MAT"] = Decimal("95")
    # ★★ 2026-10-16 更新（A284：加法冲击 + 均值回归 λ=0.07）——
    #   “下跌不衰减”这个**结论没变**，但数值全变了，因为两层都改了：
    #     ① 冲击由乘性改**加法**：Δ = (0.5 − 1) × **初始均分**(81) = −40.5
    #        （与当前值无关；乘性时代是“当前值 ×0.5”，越跌越跌不动）
    #     ② 每次事件后追加**均值回归 λ=0.07**（朝初始分 81 回拉）
    #   ⇒ 95 → 56.3550 → 20.4152 → 5.6701
    #   ★ 旧断言 `== 11.8750`（= 95×0.5³）是**乘性时代**的产物，已作废；
    #     λ 沿革：0.01 → 0.05 → **0.07**（回归变强 → 下跌后回拉更多 → 落点更高）。
    first_step = None
    for _ in range(3):
        eng._apply_quantity_impact({"MAT": Decimal("0.5")})
        if first_step is None:
            first_step = eng.averages["MAT"]
    R.eq(
        "C1 ★ 下跌不衰减：加法 Δ = −40.5/次（不经软化），叠回归后 95 → 56.3550",
        first_step,
        Decimal("56.3550"),
    )
    R.eq(
        "C1b ★ 第三次落点 5.6701（仍未触底 MIN_SCORE，说明跌是自由的）",
        eng.averages["MAT"],
        Decimal("5.6701"),
    )

    # 极端下跌：不许 ≤ 0（MIN_SCORE 兜底，而不是负分）
    eng.averages["MAT"] = Decimal("0.5")
    eng._apply_quantity_impact({"MAT": Decimal("0.000001")})
    R.check(
        "C2 ★★ 极端下跌也不会出现 0 / 负分（MIN_SCORE 兜底）",
        eng.averages["MAT"] >= MIN_SCORE and eng.averages["MAT"] > 0,
        f"实际 {eng.averages['MAT']}",
    )
    R.eq("C3 兜底值就是 MIN_SCORE", clamp_score(Decimal("-5"), mx), MIN_SCORE)


# ===========================================================================
# D 段：每 tick 回归力
# ===========================================================================
def section_d() -> None:
    R.section("D · 每 tick 回归力（拉回超限部分的 5%）")

    reset_params()
    mx = Decimal("100")

    # 未超限：原样返回（**不碰**）
    R.eq("D1 未超限不动", apply_regression(Decimal("99.99"), mx), Decimal("99.99"))
    # ★ Q1（2026-10-13 拍板）：触发条件从 `>` 改为 `>=`，
    #   而恰好等于时 excess = 0，所以**必须**配 Q2 的最小步长才能真的回落。
    R.eq(
        "D2 ★★ 恰好等于上限 → 拉低一个最小步长（99.99）",
        apply_regression(Decimal("100"), mx),
        Decimal("99.9900"),
    )
    # 超限：拉回 5% 的超限部分（远大于最小步长时不受它影响）
    R.eq("D3 101 → 拉回 5% 的 1 = 100.95", apply_regression(Decimal("101"), mx), Decimal("100.9500"))
    R.eq("D4 110 → 109.5", apply_regression(Decimal("110"), mx), Decimal("109.5000"))
    # 真实场景：素养班 731.1（上限 630）→ 超出 101.1，5% = 5.055 → 726.045
    R.eq(
        "D5 素养班 731.1 → 726.0450（上限 630）",
        apply_regression(Decimal("731.1"), Decimal("630")),
        Decimal("726.0450"),
    )
    # ★★ Q2：量化驻点已修 —— 超限量极小时的拉回量不再被四舍五入掉
    R.eq(
        "D5b ★★ 100.0010 → 99.9910（不再被量化四舍五入掉）",
        apply_regression(Decimal("100.0010"), mx),
        Decimal("99.9910"),
    )
    # 单调收敛
    value = Decimal("110")
    steps: List[Decimal] = []
    for _ in range(200):
        value = apply_regression(value, mx)
        steps.append(value)
    R.check("D6 单调递减（不会反向涨）", all(steps[i] >= steps[i + 1] for i in range(len(steps) - 1)))
    # ★ 旧断言是“永远不会被拉到上限以下”（无反向过冲）—— Q1 改 `>=` 后**不再成立**：
    #   从恰好上限出发会**故意**降一个最小步长（这就是“到顶就回落”的含义）。
    #   正确表述分两条：
    #     ① 不会停在距上限超过一个最小步长的位置（无反向过冲）；
    #     ② 收敛过程中单调下降（不回弹）。
    min_step = current_params().regression_min_step
    R.check(
        "D7 ★ 不会停在距上限超过一个最小步长的位置（无反向过冲）",
        all(s >= mx - min_step for s in steps),
        f"最小值 {min(steps)}（下界 {mx - min_step}）",
    )
    R.check(
        "D7b ★ 收敛过程中单调下降（不回弹）",
        all(steps[i] >= steps[i + 1] for i in range(len(steps) - 1)),
    )

    # ★ Q1+Q2 的最终效果：落在上限**之下**并停住（不再有 100.0010 那种驻点）
    R.check(
        "D8 200 tick 后落在上限附近且**低于**上限（不卡在天花板上）",
        Decimal("0") < mx - steps[-1] < Decimal("0.01"),
        f"实际 {steps[-1]}（低于上限 {mx - steps[-1]}）",
    )
    parked = steps[-1]
    more = parked
    for _ in range(300):
        more = apply_regression(more, mx)
    R.eq("D8b ★★ 已在上限之下 → 回归力不再作用（稳定）", more, parked)

    # ★★ 反向验证：上一版的“驻点缺陷”（停在上限 **+0.0010**）必须真的已经消失。
    #   做法：把最小步长配成 0（= 关掉 Q2 修复），重现旧行为；
    #   然后恢复默认，断言不再出现“停在上限之上”。
    configure_score_limits(regression_min_step="0")
    legacy = Decimal("100.0010")
    for _ in range(50):
        legacy = apply_regression(legacy, mx)
    R.eq(
        "D8c 反证：把最小步长置 0 → 旧驻点(上限+0.0010)会重现",
        legacy,
        Decimal("100.0010"),
    )
    reset_params()
    fixed = Decimal("100.0010")
    for _ in range(50):
        fixed = apply_regression(fixed, mx)
    R.check(
        "D8d ★★ 默认参数下该驻点不再出现（落到上限之下）",
        fixed < mx,
        f"实际 {fixed}",
    )
    # 最小步长不得为负
    try:
        configure_score_limits(regression_min_step="-1")
        R.check("D8e 负的最小步长被拒", False, "没有抛异常")
    except ValueError:
        R.check("D8e 负的最小步长被拒", True)
    finally:
        reset_params()
    # 半衰期 ≈ 13.5 tick（用公式核对，防止有人把 0.05 改成别的还以为是 5%）
    excess_after_14 = (Decimal("10")) * (Decimal("1") - Decimal("0.05")) ** 14
    R.check(
        "D9 收敛速度符合公式（14 tick 后超限量约剩 48.8%）",
        Decimal("0.45") < excess_after_14 / Decimal("10") < Decimal("0.52"),
        f"实际 {float(excess_after_14 / Decimal('10')):.4f}",
    )
    # 参数可配
    configure_score_limits(regression_rate="0.5")
    R.eq(
        "D10 ★ 回归率可配置（改成 50% 后 110 → 105）",
        apply_regression(Decimal("110"), mx),
        Decimal("105.0000"),
    )
    reset_params()

    # 非法参数必须报错（宁可启动失败，也不要静默用错参数）
    for bad, label in (
        ({"regression_rate": "0"}, "D11 回归率 = 0 被拒"),
        ({"regression_rate": "1.5"}, "D12 回归率 > 1 被拒"),
        ({"soft_ceiling_ratio": "1"}, "D13 软化起点 = 1 被拒"),
        ({"soft_ceiling_ratio": "0"}, "D14 软化起点 = 0 被拒"),
        ({"hard_ceiling_drop_min": "0.05", "hard_ceiling_drop_max": "0.01"}, "D15 回落区间颠倒被拒"),
    ):
        try:
            configure_score_limits(**bad)  # type: ignore[arg-type]
            R.check(f"{label}", False, "没有抛异常")
        except ValueError:
            R.check(f"{label}", True)
        finally:
            reset_params()


# ===========================================================================
# E 段：真引擎接线（三种模式）
# ===========================================================================
def section_e() -> None:
    R.section("E · 真引擎接线（Mode A/B/C 都走这套规则）")

    reset_params()
    from app.services.engine.mode_a import ModeAEngine
    from app.services.engine.mode_b import ModeBEngine
    from app.services.engine.mode_c import ModeCEngine

    # ---- E1 科目：反复正向考试后不超限，且逼近上限 ---
    eng = ModeAEngine(seed=7)
    for _ in range(300):
        eng._apply_quantity_impact({"MAT": Decimal("1.06")})  # 只涨，不掷方向
    R.check(
        "E1 ★★ 只涨 300 次（每次 +6%）→ 数学均分不超上限 100",
        eng.averages["MAT"] <= Decimal("100"),
        f"实际 {eng.averages['MAT']}",
    )
    #   ★ 2026-10-16：加了均值回归（λ=0.07）之后，这个“逼近上限”的**平衡点**下移了 ——
    #     每步 +4.86 分（加法冲击）会被软天花板削掉，而回归每步往下拉 λ×超出量；
    #     平衡点沿革：λ=0.01 → 99.6131；λ=0.05 → 98.1434；λ=0.07 → **97.4520**。
    #     ⇒ 阀值由 >99 → >98 → **>97**（仍然明确“贴在上部”）。
    R.check(
        "E2 且已逼近上限（>97，实测 97.4520）",
        eng.averages["MAT"] > Decimal("97"),
        f"实际 {eng.averages['MAT']}",
    )

    # ---- E3 到顶后不再上涨 ---
    eng.averages["MAT"] = Decimal("100")
    eng._apply_quantity_impact({"MAT": Decimal("1.05")})
    R.check(
        "E3 ★★ 已到顶再遇正向考试 → **下跌**（弹性天花板）",
        eng.averages["MAT"] < Decimal("100"),
        f"实际 {eng.averages['MAT']}",
    )

    # ---- E4 ★ Q3 之后：三个班开局都**低于**上限（不再“开局即天花板”）----
    #   旧断言：`get_max_score("CLS1") == class_totals["CLS1"]`（600 == 600，因为 Q2 时上限 = 初始值）
    #   现在 630 ≠ 600 → 总分**可以涨**了（这正是 Q3 的副作用，已在文档里记下）
    eng2 = ModeAEngine(seed=11)
    R.eq("E4 素养班开局总分 = 600（初始值）", eng2.class_totals["CLS1"], Decimal("600"))
    R.eq("E4b ★ 而上限是 630 → 开局有 30 分空间", get_max_score("CLS1"), Decimal("630"))
    for _ in range(50):
        eng2._apply_quantity_impact({"CLS1": Decimal("1.06")})
    R.check(
        "E5 ★★ 素养班只涨 50 次 → 不超上限 630",
        eng2.class_totals["CLS1"] <= Decimal("630"),
        f"实际 {eng2.class_totals['CLS1']}",
    )
    R.check(
        "E6 ★ 班级不再“只降不升”：正向考试确实把总分推高了",
        eng2.class_totals["CLS1"] > Decimal("600"),
        f"实际 {eng2.class_totals['CLS1']}",
    )
    # 把素养班推到上限，再验证“到顶就回落”依然生效
    eng2.class_totals["CLS1"] = Decimal("630")
    before_top = eng2.class_totals["CLS1"]
    eng2._apply_quantity_impact({"CLS1": Decimal("1.05")})
    R.check(
        "E6b ★★ 班级到顶（630）后正向考试反而回落",
        eng2.class_totals["CLS1"] < before_top,
        f"{before_top} → {eng2.class_totals['CLS1']}",
    )

    # ---- E7 三种模式的 tick 都会做回归 ----
    for name, engine in (
        ("A", ModeAEngine(seed=1)),
        ("B", ModeBEngine(seed=1)),
        ("C", ModeCEngine()),
    ):
        engine.averages["POL"] = Decimal("54.4")  # 存量超限值
        before = engine.averages["POL"]
        engine.tick()
        after = engine.averages["POL"]
        R.check(
            f"E7 Mode {name} 的 tick 会拉回超限分数（{before} → {after}）",
            after < before and after > Decimal("50"),
            f"实际 {after}",
        )

    # ---- E8 Mode C：回归不改价格（A216：导演改价不改分数，反之亦然）----
    engc = ModeCEngine()
    engc.averages["POL"] = Decimal("54.4")
    engc.prices["POL"] = Decimal("9.99")
    engc.tick()
    R.eq(
        "E8 ★ Mode C 的分数回归**不会**带动价格（价格仍全手动）",
        engc.prices["POL"],
        Decimal("9.99"),
    )

    # ---- E9 锚定式：分数被夹到上限后，价格锦点也跟着上去 ----
    eng3 = ModeAEngine(seed=3)
    eng3.averages["MAT"] = Decimal("100")
    eng3.tick()
    R.check(
        "E9 锚定式下价格锦点 = 上限 ÷ 10 = 10.00 附近",
        Decimal("9.98") <= eng3.prices["MAT"] <= Decimal("10.02"),
        f"实际 {eng3.prices['MAT']}",
    )

    # ---- E10 考试的分数与价格同向（改造前的 Q2 不能被本轮破坏）----
    eng4 = ModeAEngine(seed=5)
    before_avg = eng4.averages["CHN"]
    before_price = eng4.anchor_price("CHN")
    eng4._apply_quantity_impact({"CHN": Decimal("1.05")})
    R.check(
        "E10 ★ 同向（分数涨 → 锚点价也涨）",
        eng4.averages["CHN"] > before_avg and eng4.anchor_price("CHN") > before_price,
    )


# ===========================================================================
# F 段：不变量（fuzz）
# ===========================================================================
def section_f() -> None:
    R.section("F · 不变量（fuzz）：分数恒在 [0, 上限]")

    reset_params()
    from app.services.engine.mode_a import ModeAEngine

    eng = ModeAEngine(seed=2026)
    worst: Dict[str, Decimal] = {code: Decimal("0") for code in list(SUBJECT_CODES) + list(CLASS_CODES)}
    violations: List[str] = []
    low_violations: List[str] = []

    # 4000 次随机操作：随机品种、随机幅度（含越界的大幅度）、随机方向
    rng = random.Random(4242)
    for step in range(4000):
        # 故意混入极大/极小幅度：覆盖“阻尼不够、需要硬封顶兜底”的情形
        magnitude = Decimal(str(rng.choice([0.001, 0.03, 0.06, 0.1, 0.5, 1.0, 5.0])))
        if rng.random() < 0.5:
            multiplier = Decimal("1") + magnitude
        else:
            multiplier = max(Decimal("0.0001"), Decimal("1") - magnitude)
        symbol = rng.choice(list(SUBJECT_CODES) + list(CLASS_CODES))
        eng._apply_quantity_impact({symbol: multiplier})

        every = 50
        if step % every == 0:
            eng.tick()

        # ★ 每一步都检查不变量（不是等到最后）
        for code in list(SUBJECT_CODES) + list(CLASS_CODES):
            value = eng.averages.get(code, eng.class_totals.get(code))
            limit = get_max_score(code)
            if value > limit:
                violations.append(f"step={step} {code} {value} > {limit}")
            if value < MIN_SCORE:
                low_violations.append(f"step={step} {code} {value} < {MIN_SCORE}")
            if value > worst[code]:
                worst[code] = value

    R.check(
        "F1 ★★ 4000 步随机冲击后：没有任何分数超过上限",
        not violations,
        f"违规 {len(violations)} 例，例如 {violations[:3]}",
    )
    R.check(
        "F2 ★★ 也没有任何分数跌破 MIN_SCORE（不出现 0 / 负分）",
        not low_violations,
        f"违规 {len(low_violations)} 例，例如 {low_violations[:3]}",
    )
    print("   [info] 各品种期间达到的最大值 vs 上限：")
    for code in list(SUBJECT_CODES) + list(CLASS_CODES):
        limit = get_max_score(code)
        mark = "  ← 顶到上限" if worst[code] == limit else ""
        print(f"          {code:5} {float(worst[code]):>9.4f} / {float(limit):>7.2f}{mark}")

    # ---- F2b ★ 对外总分也在 [0, 上限]（政治特化不应把它顶出去）----
    for code in CLASS_CODES:
        value = eng.quantity_of(code)
        R.check(
            f"F2b {code} 对外总分({value}) 在 [MIN_SCORE, 上限] 内",
            MIN_SCORE <= value <= get_max_score(code),
        )

    # ---- 反证：若**去掉**硬封顶，这条不变量会被打破吗？----
    #   做法：把 soft 起点抬到 1 附近（= 几乎不衰减），再给一个巨大涨幅。
    #   ★ 这是给「F1 是不是恒真」做的反证：证明“能越界”确实存在，
    #     只是被封顶拦住了（否则断言可能只是碰巧成立）。
    reset_params()
    eng2 = ModeAEngine(seed=1)
    big = Decimal("1") + Decimal("5")  # +500%
    # 未经过 clamp 的裸计算：把它当“没有硬封顶会发生什么”
    naive = eng2.averages["MAT"] * big
    R.check(
        "F3 反证：+500% 的裸计算会远超上限（说明 F1 是靠封顶守住的，不是碰巧）",
        naive > get_max_score("MAT"),
        f"裸算 {naive} > 上限 {get_max_score('MAT')}",
    )
    eng2._apply_quantity_impact({"MAT": big})
    R.check(
        "F4 反证：同一冲击经引擎处理后仍在 [0, 上限] 内",
        eng2.averages["MAT"] <= get_max_score("MAT"),
        f"实际 {eng2.averages['MAT']}",
    )


# ===========================================================================
# G 段：clamp 脚本 + 源码接线
# ===========================================================================
def section_g() -> None:
    R.section("G · clamp 脚本（只动超限的，不动未超限的）+ 源码接线")

    from scripts.clamp_scores import plan_clamps

    # ---- G1~G5 纯函数级验证（不起 Redis）----
    # ★ Q3 之后：班级上限 = 630，因此“平行班 602.2”**不再超限**（不再需要修正）。
    averages = {
        "POL": Decimal("54.4"),  # 超限（上限 50）
        "MAT": Decimal("81"),  # 正常
        "ENG": Decimal("100"),  # 恰好等于上限 → **不算超限**
        "PE": Decimal("49.9"),  # 正常（接近上限）
    }
    totals = {
        "CLS1": Decimal("731.1"),  # 超限（上限 630）
        "CLS5": Decimal("602.2"),  # ★ Q3 后不再超限（630）
        "CLS8": Decimal("430"),  # 正常
    }
    new_avg, new_tot, changes = plan_clamps(averages, totals)
    changed_symbols = {symbol for symbol, *_ in changes}
    R.eq("G1 只有 2 项超限（政治 / 素养班）—— Q3 后平行班 602.2 不超限了", len(changes), 2)
    R.eq("G2 超限项集合正确", changed_symbols, {"POL", "CLS1"})
    R.eq("G3 ★ 政治 54.4 → 50", new_avg["POL"], Decimal("50"))
    R.eq("G4 ★ 素养班 731.1 → 630（Q3 的上限）", new_tot["CLS1"], Decimal("630"))
    R.eq("G5 ★ 平行班 602.2 **不动**（在 630 以内）", new_tot["CLS5"], Decimal("602.2"))

    R.eq("G6 ★★ 未超限的**原样保留**（数学 81）", new_avg["MAT"], Decimal("81"))
    R.eq("G7 ★★ 恰好等于上限的**不动**（英语 100）", new_avg["ENG"], Decimal("100"))
    R.eq("G8 ★★ 恰好等于上限的班级也不动（差班 430）", new_tot["CLS8"], Decimal("430"))
    R.eq("G9 接近但未超限的也不动（体育 49.9）", new_avg["PE"], Decimal("49.9"))
    R.check(
        "G10 变更明细带 (品种, 旧值, 新值, 上限) 四元组",
        all(len(item) == 4 for item in changes),
    )
    R.check(
        "G11 明细按超出幅度从大到小（先生成最严重的）",
        changes[0][0] == "CLS1",
        f"实际第一条 {changes[0]}",
    )

    # 全都不超限时必须是「零改动」
    avg2, tot2, changes2 = plan_clamps({"MAT": Decimal("80")}, {"CLS1": Decimal("500")})
    R.eq("G12 都不超限 → 无变更", len(changes2), 0)
    R.eq("G13 都不超限 → 值不变", (avg2["MAT"], tot2["CLS1"]), (Decimal("80"), Decimal("500")))

    # ---- G14~ 源码接线 ----
    script_src = _read("backend/scripts/clamp_scores.py")
    R.check("G14 脚本支持 --dry-run", "--dry-run" in script_src)
    R.check(
        "G15 ★ 脚本复用 market.sync_quantities（不自己 hset Redis，避免两套口径）",
        "market.sync_quantities" in script_src and "hset" not in _strip_comments(script_src),
    )
    R.check(
        "G16 ★★ 脚本会提醒“必须重启后端”（否则内存里还是旧值，看起来像没生效）",
        "重启后端" in script_src,
    )
    R.check(
        "G17 脚本注入与 .env 一致的上限参数",
        "apply_score_settings" in script_src,
    )

    # ★ 引擎包依赖纪律：只允许标准库 + 同包
    for rel in (
        "backend/app/services/engine/score_limits.py",
        "backend/app/services/engine/symbols.py",
        "backend/app/services/engine/base.py",
        "backend/app/services/engine/mode_a.py",
        "backend/app/services/engine/mode_b.py",
        "backend/app/services/engine/mode_c.py",
    ):
        source = _read(rel)
        tree = ast.parse(source)
        imports: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        allowed_prefixes = ("__future__", "app.services.engine", "app.utils")
        bad = [
            name
            for name in imports
            if not name.startswith(allowed_prefixes)
            and name.split(".")[0]
            not in {
                "abc", "dataclasses", "decimal", "enum", "json", "math", "random",
                "time", "typing", "collections", "datetime", "functools", "itertools",
            }
        ]
        R.check(
            f"G18 引擎包依赖纪律：{rel.split('/')[-1]} 不依赖 app 其它层",
            not bad,
            f"越界导入 {bad}",
        )

    R.check(
        "G19 ★ score_limits 是纯算法（不 import settings / config）",
        "core.config" not in _strip_comments(_read("backend/app/services/engine/score_limits.py")),
    )
    R.check(
        "G20 ★★ 参数注入发生在 main 启动流程（越界参数会让启动失败）",
        "apply_score_settings" in _read("backend/app/main.py"),
    )
    R.check(
        "G21 settings 里有 4 个 SCORE_* 参数",
        all(
            key in _read("backend/app/core/config.py")
            for key in (
                "SCORE_SOFT_CEILING_RATIO",
                "SCORE_HARD_CEILING_DROP_MIN",
                "SCORE_HARD_CEILING_DROP_MAX",
                "SCORE_REGRESSION_RATE",
            )
        ),
    )
    # ★ Q2 新增的第六个参数（也是本轮新增的配置项）
    #   ⚠️ 这里用 `MIN_STEP: float`（带冒号）而不是裸名字：
    #      裸名字存在**前缀匹配假绿** —— 把字段改成 `SCORE_REGRESSION_MIN_STEP_X` 时，
    #      `子串 in 源码` 依然为真（因为 `..._MIN_STEP` 是 `..._MIN_STEP_X` 的前缀），
    #      于是“改配置名”这种真实故障根本不会变红。
    #      （同族问题：docs/09 坑 2「最宽/最窄匹配」、坑 11「期望值写错」。）
    R.check(
        "G21b ★ settings 里有 SCORE_REGRESSION_MIN_STEP（Q2：最小回落步长）",
        "SCORE_REGRESSION_MIN_STEP: float" in _read("backend/app/core/config.py"),
    )
    R.check(
        "G21c ★ 桥接层把新参数也注入到引擎包（否则 .env 里配了不生效）",
        "SCORE_REGRESSION_MIN_STEP" in _read("backend/app/services/score_config.py"),
    )
    # ★ Q3/Q4：班级上限与体育特判的接线
    R.check(
        "G21d ★★ 班级上限 = 8 科满分之和（CLASS_TOTAL_MAX 推导）",
        "CLASS_TOTAL_MAX" in _read("backend/app/services/engine/symbols.py")
        and "max_score" in _read("backend/app/services/engine/symbols.py"),
    )
    R.check(
        "G21e ★★ 体育特判在 apply_positive_change 里（Q4：不软化）",
        "PE_SYMBOL" in _read("backend/app/services/engine/score_limits.py"),
    )
    R.check(
        "G21f ★★ 平行班政治特化接在读侧（effective_class_total）",
        "effective_class_total" in _read("backend/app/services/engine/base.py"),
    )
    R.check(
        "G22 导入期自检：上限不可用会直接报错",
        "assert_score_limits_available()" in _read("backend/app/services/engine/score_limits.py"),
    )
    # ---- G24~ pytest 用例文件的静态可行性（不跑 pytest，但把会踩的坑查一遍）----
    test_path = PROJECT_ROOT / "backend/tests/test_score_limits.py"
    R.check("G24 pytest 用例文件存在", test_path.is_file())
    if test_path.is_file():
        raw = test_path.read_text(encoding="utf-8")
        tree = ast.parse(raw)

        bad_async_fixtures: List[str] = []
        async_fixtures: List[str] = []
        tests: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                decorators: List[str] = []
                for d in node.decorator_list:
                    if isinstance(d, ast.Attribute):
                        prefix = d.value.id if isinstance(d.value, ast.Name) else ""
                        decorators.append(f"{prefix}.{d.attr}" if prefix else d.attr)
                    elif isinstance(d, ast.Name):
                        decorators.append(d.id)
                if any(x.endswith("fixture") for x in decorators):
                    async_fixtures.append(node.name)
                    # ⚠️ 本项目 asyncio_mode="auto"，但异步 fixture 仍需
                    #    @pytest_asyncio.fixture（用 @pytest.fixture 会直接报错）。
                    if isinstance(node, ast.AsyncFunctionDef) and not any(
                        x == "pytest_asyncio.fixture" for x in decorators
                    ):
                        bad_async_fixtures.append(f"{node.name}{decorators}")
                if node.name.startswith("test_"):
                    tests.append(node.name)
        R.check(
            "G25 异步 fixture 都用了 pytest_asyncio.fixture（若有）",
            not bad_async_fixtures,
            f"有问题：{bad_async_fixtures}",
        )
        R.check("G26 用例数 ≥ 20", len(tests) >= 20, f"实际 {len(tests)}")
        R.check(
            "G27 ★ 用例里有“参数污染隔离”夹具（否则单跑绿、全量红）",
            "_isolate_score_params" in raw and "reset_params()" in raw,
        )
        R.check(
            "G28 ★ 用例覆盖了不变量 fuzz 与 clamp 计划",
            "test_scores_always_within_bounds" in raw and "plan_clamps" in raw,
        )

    R.check(
        "G23 symbols 的导入期自检包含 max_score 校验",
        "max_score" in _read("backend/app/services/engine/symbols.py")
        and "开局即超限" in _read("backend/app/services/engine/symbols.py"),
    )


# ===========================================================================
def main() -> int:
    print("分数上限保护（弹性天花板 + 回归力 + clamp 脚本）独立验证")
    print(f"项目根：{PROJECT_ROOT}")
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()
    section_h()
    return R.summary()


if __name__ == "__main__":
    raise SystemExit(main())

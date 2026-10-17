# 文件路径: backend/tests/test_score_limits.py
# 用途: pytest 用例 —— 分数上限保护（弹性天花板 / 到顶回落 / 每 tick 回归力 / 不变量）。
#
# ⚠️ 本轮**没有跑** pytest（用户要求）。本文件的断言与
#    `scripts/verify_score_limits.py` 是同一批事实的两个入口：
#      · 脚本是真跑过的（104/104）；
#      · 本文件按项目既有夹具风格写成，供日后 `pytest -q` 全量回归。
#    两边**故意共用同一组断言口径**，任一处改了行为，另一处应该同时红。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么这些用例大多不需要网络/数据库】
#   分数上限保护是**纯算法 + 引擎状态**，因此可以直接实例化 ModeAEngine 验证
#   （`ModeAEngine(seed=1)` 不碰 Redis、不碰数据库）—— 这是引擎包的依赖纪律带来的好处。
#
# 【★ 每个用例后都要 reset_params()】
#   `score_limits` 的参数是**模块级可变状态**（由 score_config 注入）。
#   用例里若调用过 configure_score_limits(...)，不恢复就会**污染后续用例**
#   （表现为“单跑绿、全量跑红”这种最难查的失败）。下面的 autouse 夹具统一兜底。

from __future__ import annotations

import random
from decimal import Decimal
from typing import List

import pytest

from app.services.engine.score_limits import (
    MIN_SCORE,
    PE_HARD_CEILING_DROP_MAX,
    apply_positive_change,
    apply_regression,
    clamp_score,
    configure_score_limits,
    current_params,
    reset_params,
)
from app.services.engine.symbols import (
    CLASS_CODES,
    CLASS_TOTALS,
    CLASS_TOTAL_MAX,
    DEFAULT_SOFT_CEILING_RATIO,
    PARALLEL_POLITICS_BONUS,
    SUBJECT_AVERAGES,
    SUBJECT_CODES,
    get_max_price,
    get_max_score,
    get_soft_ceiling_ratio,
    parallel_politics_score,
    soft_ceiling_overrides,
)


@pytest.fixture(autouse=True)
def _isolate_score_params():
    """每个用例前后都恢复默认上限参数（防止用例之间互相污染）。"""
    reset_params()
    yield
    reset_params()


# ===========================================================================
# 一、上限表（Q1 / Q2）
# ===========================================================================
class TestMaxScoreTable:
    def test_subject_limits_match_full_marks(self) -> None:
        """Q1：各科上限 = 满分。"""
        assert get_max_score("CHN") == Decimal("120")
        assert get_max_score("MAT") == Decimal("100")
        assert get_max_score("ENG") == Decimal("100")
        assert get_max_score("POL") == Decimal("50")
        assert get_max_score("HIS") == Decimal("70")
        assert get_max_score("PHY") == Decimal("70")
        assert get_max_score("CHE") == Decimal("70")
        assert get_max_score("PE") == Decimal("50")

    def test_subject_max_prices(self) -> None:
        """价格上限 = 满分 ÷ 10（需求表里逐条给了）。"""
        assert float(get_max_price("CHN")) == 12.00
        assert float(get_max_price("POL")) == 5.00
        assert float(get_max_price("HIS")) == 7.00

    def test_class_limits_are_all_630(self) -> None:
        """Q3：三班上限**都是 630**（= 8 科满分之和）。

        ★ 这条替代了旧的「上限 = 初始总分」——Q3 之后两者不再相等
          （630 ≠ 600/545/430），且班级开局不再是天花板。
        """
        for code in CLASS_CODES:
            assert get_max_score(code) == Decimal("630")
        assert CLASS_TOTAL_MAX == Decimal("630")

    def test_class_max_is_derived_from_subject_full_marks(self) -> None:
        """上限必须是**推导**值（改任何一科满分都会跟动），而不是写死的 630。"""
        from app.services.engine.symbols import SYMBOLS

        assert CLASS_TOTAL_MAX == sum(
            (SYMBOLS[c]["max_score"] for c in SUBJECT_CODES), Decimal("0")
        )
        assert CLASS_TOTAL_MAX == Decimal("120") + Decimal("100") + Decimal("100") + Decimal(
            "50"
        ) + Decimal("70") * 3 + Decimal("50")

    def test_class_initial_below_ceiling(self) -> None:
        """Q3 的副作用：三班初始总分都低于 630 → **总分可以涨了**（不再“只降不升”）。"""
        for code in CLASS_CODES:
            assert CLASS_TOTALS[code] < get_max_score(code)

    def test_every_symbol_has_positive_limit(self) -> None:
        for code in SUBJECT_CODES + CLASS_CODES:
            assert get_max_score(code) > 0

    def test_subject_limits_are_explicit_not_derived(self) -> None:
        """科目的满分必须**显式**写在 SYMBOLS 里（不靠推导）。"""
        from app.services.engine.symbols import SYMBOLS

        for code in SUBJECT_CODES:
            assert "max_score" in SYMBOLS[code]
        # 班级则相反：**不**另存一份（派生自初始总分）
        for code in CLASS_CODES:
            assert "max_score" not in SYMBOLS[code]


# ===========================================================================
# 二、涨时软化
# ===========================================================================
class TestPositiveChange:
    def test_below_soft_ceiling_unchanged(self) -> None:
        rng = random.Random(1)
        for ratio in ("0.10", "0.50", "0.80", "0.8999"):
            value = Decimal(ratio) * Decimal("100")
            assert apply_positive_change(value, Decimal("100"), Decimal("3"), symbol="MAT", rng=rng) == Decimal("3")

    def test_exactly_soft_ceiling_is_full(self) -> None:
        """边界：**恰好** 90% → 系数 1.0（条件含等号）。"""
        rng = random.Random(1)
        assert (
            apply_positive_change(Decimal("90"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng)
            == Decimal("3")
        )

    def test_dampening_is_linear(self) -> None:
        rng = random.Random(1)
        assert apply_positive_change(Decimal("95"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng) == Decimal("1.5")
        assert apply_positive_change(Decimal("99"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng) == Decimal("0.3")

    def test_exactly_ceiling_forces_drop(self) -> None:
        """边界：**恰好** 100% → 强制回落（负 delta，不是 0）。"""
        rng = random.Random(1)
        delta = apply_positive_change(Decimal("100"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng)
        assert delta < 0
        assert Decimal("-2") <= delta <= Decimal("-0.5")

    def test_over_ceiling_forces_drop(self) -> None:
        rng = random.Random(1)
        assert apply_positive_change(Decimal("108"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng) < 0

    def test_drop_range_fully_used(self) -> None:
        rng = random.Random(1)
        samples = [apply_positive_change(Decimal("100"), Decimal("100"), Decimal("1"), symbol="MAT", rng=rng) for _ in range(300)]
        assert all(Decimal("-2") <= s <= Decimal("-0.5") for s in samples)
        assert max(samples) - min(samples) > Decimal("1")

    def test_configurable(self) -> None:
        configure_score_limits(soft_ceiling_ratio="0.5")
        rng = random.Random(1)
        # 80% 在 50% 起点下也会衰减：(1-0.8)/0.5 = 0.4 → 3 × 0.4 = 1.2
        assert (
            apply_positive_change(Decimal("80"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng)
            == Decimal("1.2")
        )


# ===========================================================================
# 三、跌不限制
# ===========================================================================
class TestNegativeChange:
    def test_falling_is_not_damped(self) -> None:
        """下跌不经过 softening（调用方只在 delta>0 时调 apply_positive_change）。

        ★ 2026-10-16（方案 4a）：下跌现在是**加法** Δ = (mult − 1) × **初始分**。
          本用例用 λ=0 关掉均值回归，把“加法冲击本身”单独拎出来看：
              MAT 初始 81、mult 0.5 → Δ = (0.5 − 1) × 81 = −40.5
              95 − 40.5 = 54.5（**未被软化**，也不乘任何东西）
          ⚠️ 旧断言 `== 11.8750`（= 95×0.5³）是乘性时代的产物，已随 4a 一并更新。
        """
        configure_score_limits(mean_reversion_rate="0")  # 隔离：只验加法冲击

        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=3)
        eng.averages["MAT"] = Decimal("95")
        eng._apply_quantity_impact({"MAT": Decimal("0.5")})
        assert eng.averages["MAT"] == Decimal("54.5000")

    def test_never_reaches_zero(self) -> None:
        """跌到 0 由 MIN_SCORE 保护（不出现 0 / 负分，否则价格会非正）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=3)
        eng.averages["MAT"] = Decimal("0.5")
        for _ in range(5):
            eng._apply_quantity_impact({"MAT": Decimal("0.000001")})
        assert eng.averages["MAT"] >= MIN_SCORE
        assert eng.averages["MAT"] > 0
        assert clamp_score(Decimal("-5"), Decimal("100")) == MIN_SCORE


# ===========================================================================
# 三·补、方案 4a + 方案 2：加法冲击与均值回归（2026-10-16）
# ===========================================================================
class TestAdditiveShock:
    """验证「加法冲击」的核心性质：Δ 只由**初始分**决定，与当前值无关。

    这直接保证 E[Δ] = 0（消掉乘性波动拖累）；乘性时代 Δ ∝ 当前值，
    于是 E[log(1±m)] = ½·log(1−m²) < 0 → 长期**必然**下漂（docs/09 S27）。

    ★ 这些用例一律用 λ=0 隔离均值回归，以便验证“冲击本身”的精确值。
    """

    def test_additive_delta_scales_with_initial_not_current(self) -> None:
        """★ 同一个 mult 落在不同当前值上，Δ 的**绝对值相同**（基准是常数）。"""
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        # CHN 初始 80，mult 1.03 → Δ = 0.03 × 80 = +2.4（与当前值无关）
        eng.averages["CHN"] = Decimal("60")  # ratio = 0.5
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("62.4000")

        eng.averages["CHN"] = Decimal("100")  # 当前值不同，Δ 仍是 2.4
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("102.4000")

    def test_additive_delta_is_symmetric(self) -> None:
        """★ +3% 与 −3% 的 Δ 绝对值相等 → E[Δ] = 0（防漂移的根）。"""
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        eng.averages["CHN"] = Decimal("60")
        base = eng.averages["CHN"]
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        delta_up = eng.averages["CHN"] - base

        eng.averages["CHN"] = Decimal("60")
        eng._apply_quantity_impact({"CHN": Decimal("0.97")})
        delta_down = Decimal("60") - eng.averages["CHN"]

        assert delta_up == Decimal("2.4000")
        assert delta_down == Decimal("2.4000")
        assert delta_up == delta_down, "加法冲击必须方向对称，否则长期仍会漂移"

    def test_additive_delta_at_ratio_half(self) -> None:
        """★ ratio=0.5（远离软天花板）时，Δ 绝对值 = mult 偏离 × 初始分，**不衰减**。"""
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        # CHN：初始 80、上限 120；60 → ratio=0.5 < 0.9，不经软化
        eng.averages["CHN"] = Decimal("60")
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        delta = eng.averages["CHN"] - Decimal("60")
        assert delta == Decimal("2.4000"), f"ratio=0.5 时 Δ={delta}（期望 2.4000）"

    def test_additive_delta_dampened_at_soft_ceiling(self) -> None:
        """★ 加法 Δ 仍按 (1−ratio)/(1−0.9) 在软天花板处线性衰减。

        CHN 上限 120：
          · ratio=0.90（108）→ 因子 1.0（恰好不衰减）→ Δ = 2.4
          · ratio=0.95（114）→ 因子 0.5              → Δ = 1.2
        """
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        eng.averages["CHN"] = Decimal("108")  # ratio = 0.90
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("110.4000")  # 108 + 2.4

        eng.averages["CHN"] = Decimal("114")  # ratio = 0.95
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("115.2000")  # 114 + 1.2

    def test_mean_reversion_pulls_toward_initial(self) -> None:
        """方案 2：λ=0.01 时，偏离初始 20 分 → 一次事件回拉 0.2 分。"""
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0.01")
        eng = ModeAEngine(seed=1)

        eng.averages["CHN"] = Decimal("60")  # 偏离初始 80 共 −20
        # mult = 1.0 → 无冲击，只留回归：60 + 0.01×(80−60) = 60.2
        eng._apply_quantity_impact({"CHN": Decimal("1")})
        assert eng.averages["CHN"] == Decimal("60.2000")

    def test_mean_reversion_can_be_disabled(self) -> None:
        """λ=0 关闭回归（测试隔离用）：无冲击时分数一动不动。"""
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        eng.averages["CHN"] = Decimal("60")
        eng._apply_quantity_impact({"CHN": Decimal("1")})
        assert eng.averages["CHN"] == Decimal("60.0000")

    def test_mean_reversion_rate_validated(self) -> None:
        """★ λ 的合法区间是 [0, 1)：≥1 会过冲到负分，必须拒绝。"""
        for bad in ("1", "1.5", "-0.01"):
            with pytest.raises(ValueError):
                configure_score_limits(mean_reversion_rate=bad)
        # 边界值 0 合法（= 关闭）
        assert configure_score_limits(mean_reversion_rate="0").mean_reversion_rate == Decimal("0")


class TestPerSymbolSoftCeiling:
    """★ 2026-10-16 拍板：**软化起点按品种区分**。

      · 各科（CHN/MAT/ENG/POL/HIS/PHY/CHE）：0.90（不变）
      · 三个班级（CLS1/CLS5/CLS8）与体育（PE）：**0.99**

    理由（详见 symbols.py 品种表上方的注释）：班级现货是分红资产、
    且初始占比高达 95.2%，旧的全周 0.90 会从第 0 秒就把它的涨幅打 0.476 折，
    而跌幅不设限 → 结构性下漂（36h 实测 −45.5 分）。

    ⚠️ 注意 PE 虽然也是 subject，但它在 apply_positive_change 里有“**不软化**”特判
       （Q4/A249）—— 因此 PE 的 0.99 目前是**声明性**的（与特判等效），
       它存在的意义是“把意图记在品种表里”，并给将来取消特判留好接口。
    """

    #: 走默认 0.90 的 7 个科目（PE 例外，它在下面单独断言）
    SUBJECTS_WITH_DEFAULT = ["CHN", "MAT", "ENG", "POL", "HIS", "PHY", "CHE"]

    def test_subject_soft_ceiling_is_090(self) -> None:
        """语文/数学等 7 科的软化起点仍是 0.90（且 == 模块默认值）。"""
        assert DEFAULT_SOFT_CEILING_RATIO == Decimal("0.90")
        for code in self.SUBJECTS_WITH_DEFAULT:
            assert get_soft_ceiling_ratio(code) == Decimal("0.90"), (
                f"{code} 的软化起点应为 0.90，实际 {get_soft_ceiling_ratio(code)}"
            )

    def test_class_soft_ceiling_is_099(self) -> None:
        """三个班级（素养/平行/差班）的软化起点都是 0.99。"""
        for code in CLASS_CODES:
            assert get_soft_ceiling_ratio(code) == Decimal("0.99"), (
                f"{code} 的软化起点应为 0.99，实际 {get_soft_ceiling_ratio(code)}"
            )
        # 三个班一个都不能漏（CLASS_CODES 目前是 CLS1/CLS5/CLS8）
        assert set(CLASS_CODES) == {"CLS1", "CLS5", "CLS8"}

    def test_pe_soft_ceiling_is_099(self) -> None:
        """体育（PE）的软化起点是 0.99（稳定股，几乎不软化）。"""
        assert get_soft_ceiling_ratio("PE") == Decimal("0.99")

    def test_overrides_expose_exactly_four_symbols(self) -> None:
        """**只有**班级 + 体育被覆盖（防止后来顺手多改了几个品种而没人发现）。"""
        overrides = soft_ceiling_overrides()
        assert set(overrides) == {"CLS1", "CLS5", "CLS8", "PE"}, sorted(overrides)
        assert all(value == Decimal("0.99") for value in overrides.values())

    def test_params_use_per_symbol_value(self) -> None:
        """运行参数对象按品种取值：班级 0.99，科目 0.90。"""
        params = current_params()
        assert params.soft_ceiling_for("CLS1") == Decimal("0.99")
        assert params.soft_ceiling_for("MAT") == Decimal("0.90")
        # 全局默认位仍是 0.90（它只用于“未被覆盖”的品种）
        assert params.soft_ceiling_ratio == Decimal("0.90")

    def test_cls1_is_no_longer_dampened_at_its_initial_ratio(self) -> None:
        """★★ 决策 2 的**行为核心**：素养班 600/630（占 95.2%）不再被衰减。

        改动前：0.9524 ≥ 0.90 → 衰减系数 (1−0.9524)/(1−0.90) = 0.476
                    Δ=18 会被剖到 8.57（即 600 → 608.57）
        改动后：0.9524 < 0.99 → 全额 → 600 + 0.03×600 = 618.00

        ★ 用 λ=0 隔离均值回归，只看“软化”这一步。
        """
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)
        assert eng.class_totals["CLS1"] == Decimal("600")
        eng._apply_quantity_impact({"CLS1": Decimal("1.03")})
        assert eng.class_totals["CLS1"] == Decimal("618.0000"), (
            f"素养班应全额上涨到 618.00，实际 {eng.class_totals['CLS1']}"
        )

    def test_china_still_dampened_in_its_soft_zone(self) -> None:
        """对照：科目**不**受影响 —— 语文在 90%~100% 区间仍按线性衰减。

        语文上限 120：108（恰好 90%）→ 系数 1.0；114（95%）→ 系数 0.5。
        """
        from app.services.engine.mode_a import ModeAEngine

        configure_score_limits(mean_reversion_rate="0")
        eng = ModeAEngine(seed=1)

        eng.averages["CHN"] = Decimal("108")
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("110.4000")  # 108 + 2.4×1.0

        eng.averages["CHN"] = Decimal("114")
        eng._apply_quantity_impact({"CHN": Decimal("1.03")})
        assert eng.averages["CHN"] == Decimal("115.2000")  # 114 + 2.4×0.5

    def test_configure_rejects_unknown_symbol(self) -> None:
        """未知品种必须报错，而不是静默不生效（否则调用方以为已生效）。"""
        with pytest.raises(ValueError):
            configure_score_limits(soft_ceiling_overrides={"NOPE": "0.99"})

    def test_configure_rejects_out_of_range(self) -> None:
        """比例必须在 (0, 1) 开区间（0 = 一分开涨就衰减；1 = 永不衰减）。"""
        for bad in ("0", "1", "1.2"):
            with pytest.raises(ValueError):
                configure_score_limits(soft_ceiling_overrides={"CLS1": bad})

    def test_empty_overrides_clears_all(self) -> None:
        """传 {} = 清空覆盖（全部品种用全局默认）—— 供对比实验用。"""
        configure_score_limits(soft_ceiling_overrides={})
        assert current_params().soft_ceiling_for("CLS1") == Decimal("0.90")
        # 夹具会在用例结束后 reset，回到品种表里的 0.99


# ===========================================================================
# 四、每 tick 回归力
# ===========================================================================
class TestRegression:
    def test_noop_when_below(self) -> None:
        assert apply_regression(Decimal("99.99"), Decimal("100")) == Decimal("99.99")

    def test_exactly_at_limit_pulls_down_by_min_step(self) -> None:
        """★ Q1 + Q2：恰好在上限时也会回落（靠最小步长）。

        旧行为是“严格 > 才触发”→ 恰好 100.00 不动；拍板改成 `>=` 并配最小步长，
        于是 100.00 → 99.99（这正是验收里的“涨到 100% → 下次 tick 开始回落”）。
        """
        assert apply_regression(Decimal("100"), Decimal("100")) == Decimal("99.99")

    def test_pulls_five_percent_of_excess(self) -> None:
        assert apply_regression(Decimal("101"), Decimal("100")) == Decimal("100.95")
        assert apply_regression(Decimal("110"), Decimal("100")) == Decimal("109.5")
        assert apply_regression(Decimal("731.1"), Decimal("630")) == Decimal("726.045")

    def test_min_step_removes_quantization_parking(self) -> None:
        """★ Q2 修掉的缺陷：超限量极小时的拉回量不再被 4 位小数量化四舍五入掉。

        改之前：100.0010 → 应拉回 0.00005 → 舍回原位 → **永不动**（驻点）。
        改之后：至少降 0.01 → 99.9910（落到上限之下，回归停止）。
        """
        assert apply_regression(Decimal("100.0010"), Decimal("100")) == Decimal("99.9910")

    def test_min_step_zero_restores_parking(self) -> None:
        """反证：把最小步长置 0，旧驻点(上限+0.0010)会重现 —— 证明上面的修复真的在起作用。"""
        configure_score_limits(regression_min_step="0")
        value = Decimal("100.0010")
        for _ in range(50):
            value = apply_regression(value, Decimal("100"))
        assert value == Decimal("100.0010")

    def test_monotonic_and_bounded(self) -> None:
        value = Decimal("110")
        min_step = current_params().regression_min_step
        for _ in range(200):
            new_value = apply_regression(value, Decimal("100"))
            assert new_value <= value  # 单调递减
            assert new_value >= Decimal("100") - min_step  # 不会反向过冲超过一个最小步长
            value = new_value
        # 最终落在上限**之下**（不再卡在天花板之上）
        assert Decimal("100") - min_step <= value < Decimal("100")

    def test_configurable(self) -> None:
        configure_score_limits(regression_rate="0.5")
        assert apply_regression(Decimal("110"), Decimal("100")) == Decimal("105")

    @pytest.mark.parametrize(
        "bad",
        [
            {"regression_rate": "0"},
            {"regression_rate": "1.5"},
            {"soft_ceiling_ratio": "0"},
            {"soft_ceiling_ratio": "1"},
            {"hard_ceiling_drop_min": "0.05", "hard_ceiling_drop_max": "0.01"},
            {"regression_min_step": "-1"},  # Q2：最小步长不得为负
        ],
    )
    def test_invalid_params_rejected(self, bad) -> None:
        """非法参数必须报错 —— 宁可启动失败，也不要静默用错参数。"""
        with pytest.raises(ValueError):
            configure_score_limits(**bad)


# ===========================================================================
# 四·b、平行班政治特化（Q3 补充）
# ===========================================================================
class TestParallelPolitics:
    def test_special_case_examples(self) -> None:
        """需求里点名的四条：41→45 / 46→50 / 47→50 / 50→50。"""
        assert parallel_politics_score(Decimal("41")) == Decimal("45")
        assert parallel_politics_score(Decimal("46")) == Decimal("50")
        assert parallel_politics_score(Decimal("47")) == Decimal("50")
        assert parallel_politics_score(Decimal("50")) == Decimal("50")

    def test_bonus_value(self) -> None:
        assert PARALLEL_POLITICS_BONUS == Decimal("4")

    def test_cap_uses_subject_max_not_hardcoded(self) -> None:
        """封顶取政治满分（max_score），不写死 50。"""
        assert parallel_politics_score(Decimal("999")) == get_max_score("POL")

    def test_only_parallel_class_has_adjustment(self) -> None:
        """素养班/差班不受影响；平行班开局修正量为 0（因此开局价不变）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=3)
        assert eng.class_total_adjustment("CLS5") == Decimal("0")
        assert eng.class_total_adjustment("CLS1") == Decimal("0")
        assert eng.class_total_adjustment("CLS8") == Decimal("0")
        assert eng.anchor_price("CLS5") == Decimal("25.0000")

    def test_politics_moves_parallel_total(self) -> None:
        """政治变动要真的反映在平行班总分/价格上（不只是纯函数）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=3)
        assert eng.quantity_of("CLS5") == Decimal("545")
        eng.averages["POL"] = Decimal("46")
        assert eng.quantity_of("CLS5") == Decimal("550")
        assert eng.quantity_of("CLS1") == Decimal("600")  # 素养班不受影响
        eng.averages["POL"] = Decimal("50")
        assert eng.quantity_of("CLS5") == Decimal("550")  # 封顶后不再变高
        eng.averages["POL"] = Decimal("36")
        assert eng.quantity_of("CLS5") == Decimal("540")  # 双向生效

    def test_adjustment_never_exceeds_ceiling(self) -> None:
        """基础总分接近上限时，特化不得把对外总分顶过 630。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=4)
        eng.class_totals["CLS5"] = Decimal("628")
        eng.averages["POL"] = Decimal("50")
        assert eng.quantity_of("CLS5") <= get_max_score("CLS5")

    def test_internal_state_never_negative_after_crash(self) -> None:
        """★ 回归防护：第一版把修正量掺进事件运算，极端下跌后内部状态变成负数（F2 抓到）。

        现在修正量只放在读侧，内部状态永远 ≥ MIN_SCORE。
        """
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=5)
        eng.averages["POL"] = Decimal("36")
        eng._apply_quantity_impact({"CLS5": Decimal("0.000001")})
        assert eng.class_totals["CLS5"] >= MIN_SCORE
        assert eng.quantity_of("CLS5") > 0


# ===========================================================================
# 四·c、体育不软化（Q4）
# ===========================================================================
class TestPhysicalEducation:
    def test_pe_does_not_soften(self) -> None:
        """★ 体育 49.99（99.98%）涨幅仍然**全额**通过（不衰减）。"""
        rng = random.Random(1)
        assert apply_positive_change(
            Decimal("49.99"), Decimal("50"), Decimal("1.5"), symbol="PE", rng=rng
        ) == Decimal("1.5")

    def test_softening_still_applies_to_other_subjects(self) -> None:
        """对照：其它科目在 95% 处仍会衰减（体育是特例，不是把软化功能去掉）。"""
        rng = random.Random(1)
        assert apply_positive_change(
            Decimal("95"), Decimal("100"), Decimal("3"), symbol="MAT", rng=rng
        ) == Decimal("1.5")

    def test_pe_at_ceiling_drops(self) -> None:
        """体育 50.00 → 回落，且幅度在 [-上限×1%, -上限×0.5%]（比其他科目小）。"""
        rng = random.Random(1)
        delta = apply_positive_change(
            Decimal("50"), Decimal("50"), Decimal("1.5"), symbol="PE", rng=rng
        )
        assert delta < 0
        assert Decimal("-0.5") <= delta <= Decimal("-0.25")

    def test_pe_drop_range_smaller_than_others(self) -> None:
        rng = random.Random(1)
        samples = [
            apply_positive_change(
                Decimal("50"), Decimal("50"), Decimal("1"), symbol="PE", rng=rng
            )
            for _ in range(200)
        ]
        assert max(samples) - min(samples) > 0
        assert all(
            Decimal("-0.5") <= s <= Decimal("-0.25") for s in samples
        )
        # 与普通科目的区间对照
        assert PE_HARD_CEILING_DROP_MAX == Decimal("0.01")

    def test_pe_rises_from_46_2(self) -> None:
        """真引擎：体育 46.2 涨 2% 能涨（不被软化拦住）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=8)
        eng.averages["PE"] = Decimal("46.2")
        before = eng.averages["PE"]
        eng._apply_quantity_impact({"PE": Decimal("1.02")})
        assert eng.averages["PE"] > before

    def test_pe_rises_just_below_ceiling(self) -> None:
        """★ PE 在 49.99 处仍按**加法全额**上冲（不软化），到顶后被回归拉回。

        机制（λ=0.07 下逐步）：
          ① 加法冲击：Δ = (1.05 − 1) × **初始分 49** = +2.45 → 49.99 + 2.45 = 52.44
          ② 硬封顶：52.44 → **50**（只有 0.01 是“可用空间”，其余被截掉）
          ③ 均值回归：PE 朝初始 49 回拉 0.07 × (49 − 50) = **−0.07** → **49.93**

        ⚠️ 2026-10-16 更新（λ：0.01 → 0.05 → **0.07**）：回归量从 −0.005 → −0.05 → **−0.07**，
          落点从 49.99~50 区间 → 49.95 → **49.93**。
          这不是“软化”（那会把 +2.45 直接削成 0）；
          “PE 不软化”这个性质由 `test_pe_does_not_soften` 在纯函数层钉住。
        """
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=8)
        eng.averages["PE"] = Decimal("49.99")
        eng._apply_quantity_impact({"PE": Decimal("1.05")})
        # 上界 50（封顶生效）；下界 49.93 = 封顶后被回归拉走 0.07
        assert Decimal("49.9") <= eng.averages["PE"] <= Decimal("50")
        assert eng.averages["PE"] == Decimal("49.9300"), str(eng.averages["PE"])

    def test_pe_at_50_drops(self) -> None:
        """★ 50.00 再涨 → 回落。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=8)
        eng.averages["PE"] = Decimal("50")
        eng._apply_quantity_impact({"PE": Decimal("1.05")})
        assert eng.averages["PE"] < Decimal("50")

    def test_pe_never_exceeds_max(self) -> None:
        """连涨 500 次也不超 50（不变量）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=99)
        for _ in range(500):
            eng._apply_quantity_impact({"PE": Decimal("1.2")})
        assert eng.averages["PE"] <= Decimal("50")


# ===========================================================================
# 五、真引擎接线
# ===========================================================================
class TestEngineIntegration:
    def test_repeated_positive_exams_never_exceed(self) -> None:
        """反复正向考试：永不超上限，且**逼近**上限（平衡点）。

        ★ 2026-10-16：λ 提到 0.05 / 0.07 后，这个**平衡点持续下移**了 ——
          每步 +4.86 分（加法冲击）被软天花板削掉，而回归每步往下拉 λ×超出量。
          实测（seed=7，确定性）：λ=0.01 → 99.6131；λ=0.05 → 98.1434；λ=0.07 → **97.4520**。
          ⇒ 阀值由 `>99` → `>98` → **`>97`**（仍然明确“贴在上部”）。
        """
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=7)
        for _ in range(300):
            eng._apply_quantity_impact({"MAT": Decimal("1.06")})
        assert eng.averages["MAT"] <= Decimal("100")
        assert eng.averages["MAT"] > Decimal("97"), str(eng.averages["MAT"])  # 逼近上限（实测 97.4520）

    def test_at_ceiling_positive_exam_pushes_down(self) -> None:
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=7)
        eng.averages["MAT"] = Decimal("100")
        eng._apply_quantity_impact({"MAT": Decimal("1.05")})
        assert eng.averages["MAT"] < Decimal("100")

    def test_class_uses_same_logic(self) -> None:
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=11)
        # ★ Q3 之后：开局 600 而上限 630 → **开局有空间**，总分可以涨
        assert eng.class_totals["CLS1"] == Decimal("600")
        assert get_max_score("CLS1") == Decimal("630")
        for _ in range(50):
            eng._apply_quantity_impact({"CLS1": Decimal("1.06")})
        assert eng.class_totals["CLS1"] <= Decimal("630")
        assert eng.class_totals["CLS1"] > Decimal("600")  # 确实涨了

    def test_class_at_ceiling_still_drops(self) -> None:
        """班级到顶（630）后正向考试仍然回落（“不是到顶就停”不因改上限而失效）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=11)
        eng.class_totals["CLS1"] = Decimal("630")
        eng._apply_quantity_impact({"CLS1": Decimal("1.05")})
        assert eng.class_totals["CLS1"] < Decimal("630")

    @pytest.mark.parametrize("mode", ["A", "B", "C"])
    def test_all_modes_regress_each_tick(self, mode: str) -> None:
        """三种模式的 tick 都会拉回超限分数。"""
        from app.services.engine.mode_a import ModeAEngine
        from app.services.engine.mode_b import ModeBEngine
        from app.services.engine.mode_c import ModeCEngine

        engines = {"A": ModeAEngine, "B": ModeBEngine, "C": ModeCEngine}
        eng = engines[mode](seed=1) if mode != "C" else engines[mode]()
        eng.averages["POL"] = Decimal("54.4")  # 真实存量超限值
        before = eng.averages["POL"]
        eng.tick()
        assert eng.averages["POL"] < before
        assert eng.averages["POL"] > Decimal("50")

    def test_mode_c_regression_does_not_move_price(self) -> None:
        """A216：Mode C 价格全手动，分数回归不该顺手改价。"""
        from app.services.engine.mode_c import ModeCEngine

        eng = ModeCEngine()
        eng.averages["POL"] = Decimal("54.4")
        eng.prices["POL"] = Decimal("9.99")
        eng.tick()
        assert eng.prices["POL"] == Decimal("9.99")

    def test_anchored_price_follows_clamped_score(self) -> None:
        """分数被夹到上限后，锚点价 = 上限 ÷ 10。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=3)
        eng.averages["MAT"] = Decimal("100")
        eng.tick()
        assert Decimal("9.98") <= eng.prices["MAT"] <= Decimal("10.02")

    def test_score_and_price_still_same_direction(self) -> None:
        """分数与价格同向（Q2 的旧裁定不能被本轮破坏）。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=5)
        before_avg = eng.averages["CHN"]
        before_price = eng.anchor_price("CHN")
        eng._apply_quantity_impact({"CHN": Decimal("1.05")})
        assert eng.averages["CHN"] > before_avg
        assert eng.anchor_price("CHN") > before_price


# ===========================================================================
# 六、不变量（fuzz）
# ===========================================================================
class TestInvariant:
    def test_scores_always_within_bounds(self) -> None:
        """★★ 不变量：任意随机冲击后，分数恒在 [MIN_SCORE, 上限]。

        故意混入极大/极小幅度（包含 +500%），用来证明硬封顶真的在起作用。
        """
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=2026)
        rng = random.Random(4242)
        all_codes: List[str] = list(SUBJECT_CODES) + list(CLASS_CODES)

        for step in range(4000):
            magnitude = Decimal(str(rng.choice([0.001, 0.03, 0.06, 0.1, 0.5, 1.0, 5.0])))
            multiplier = (
                Decimal("1") + magnitude
                if rng.random() < 0.5
                else max(Decimal("0.0001"), Decimal("1") - magnitude)
            )
            eng._apply_quantity_impact({rng.choice(all_codes): multiplier})
            if step % 50 == 0:
                eng.tick()

            for code in all_codes:
                value = eng.averages.get(code, eng.class_totals.get(code))
                assert value <= get_max_score(code), f"step={step} {code} 超限 {value}"
                assert value >= MIN_SCORE, f"step={step} {code} 低于下限 {value}"

    def test_counter_example_without_clamp(self) -> None:
        """反证：+500% 的裸计算会远超上限 —— 所以上面的不变量不是碰巧成立。"""
        from app.services.engine.mode_a import ModeAEngine

        eng = ModeAEngine(seed=1)
        naive = eng.averages["MAT"] * Decimal("6")
        assert naive > get_max_score("MAT")

        eng._apply_quantity_impact({"MAT": Decimal("6")})
        assert eng.averages["MAT"] <= get_max_score("MAT")


# ===========================================================================
# 七、clamp 脚本
# ===========================================================================
class TestClampPlan:
    def test_only_over_limit_is_changed(self) -> None:
        """★ 只动超限的；未超限的（含恰好等于上限）一个都不动。"""
        from scripts.clamp_scores import plan_clamps

        averages = {
            "POL": Decimal("54.4"),  # 超限（上限 50）
            "MAT": Decimal("81"),  # 正常
            "ENG": Decimal("100"),  # 恰好等于上限
            "PE": Decimal("49.9"),  # 接近但未超限
        }
        totals = {
            "CLS1": Decimal("731.1"),  # 超限（上限 630）
            "CLS5": Decimal("602.2"),  # ★ Q3 后在 630 以内 → 不动
            "CLS8": Decimal("430"),  # 正常
        }
        new_avg, new_tot, changes = plan_clamps(averages, totals)

        assert len(changes) == 2
        assert {symbol for symbol, *_ in changes} == {"POL", "CLS1"}
        assert new_avg["POL"] == Decimal("50")
        assert new_tot["CLS1"] == Decimal("630")
        assert new_tot["CLS5"] == Decimal("602.2")
        assert new_avg["MAT"] == Decimal("81")
        assert new_avg["ENG"] == Decimal("100")
        assert new_tot["CLS8"] == Decimal("430")
        assert new_avg["PE"] == Decimal("49.9")

    def test_no_change_when_all_within_limits(self) -> None:
        from scripts.clamp_scores import plan_clamps

        new_avg, new_tot, changes = plan_clamps(
            {"MAT": Decimal("80")}, {"CLS1": Decimal("500")}
        )
        assert changes == []
        assert new_avg["MAT"] == Decimal("80")
        assert new_tot["CLS1"] == Decimal("500")


# ===========================================================================
# 八、引擎包依赖纪律
# ===========================================================================
class TestEnginePurity:
    def test_score_limits_does_not_import_app_config(self) -> None:
        """★ 引擎包只依赖标准库：score_limits 不得 import app.core.config。

        参数由包外的 `app/services/score_config.py` 注入。

        ★★ 【2026-10-16 修正：从「子串匹配」改为「AST 查真实 import」】

        旧实现是 `assert "core.config" not in source` —— 而本模块的**注释里**
        为了提醒后人，恰好写着：
            ⚠️ 绝不要在这里 `from app.core.config import get_settings`
        于是断言被**自己的文档**满足 → 一直是假红（docs/09 那类“源码存在性断言
        必须先剥注释”的同族问题，但这里剥注释仍然不够好）。

        ⇒ 改用 AST 直接看**真导入**：
          · 不受注释/字符串/文档串干扰；
          · 比子串匹配更强 —— `import app.core.config`、`from app.core import config`、
            `from app.core.config import get_settings` 三种写法全部能抳到；
          · 子串匹配也抳不到 `importlib.import_module("app.core.config")`，AST 至少能把
            字面量参数的情况记录下来（见下面的附加检查）。
        """
        import ast
        import inspect

        from app.services.engine import score_limits

        source = inspect.getsource(score_limits)
        tree = ast.parse(source)

        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                for alias in node.names:
                    # `from app.core import config` → "app.core.config"
                    imported.add(f"{base}.{alias.name}" if base else alias.name)

        offenders = sorted(
            name for name in imported if name == "app.core" or name.startswith("app.core.")
        )
        assert offenders == [], f"引擎包不得依赖 app.core（实际导入了 {offenders}）"

        # 引擎包只能依赖**标准库** + 同包内模块：非 `app.` 且非 `services.engine` 的
        # 导入全部列出来，由人工判断（防止只盯 app.core 而漏掉别的第三方依赖）。
        third_party = sorted(
            name
            for name in imported
            if not name.startswith(("app.services.engine", "app."))
            and name.split(".")[0]
            not in {
                # 标准库白名单（本模块实际用到的）
                "__future__", "dataclasses", "decimal", "logging", "random", "typing",
                "collections", "math", "enum", "functools", "itertools", "copy",
            }
        )
        assert third_party == [], f"引擎包出现了预期外的外部依赖：{third_party}"

        # 附加：即便有人在运行时用 import_module 绕过 import 语句，也先把字面量抳掉。
        assert "import_module" not in source, "不要用 import_module 绕过依赖纪律"

    def test_defaults_match_documented_values(self) -> None:
        """默认参数必须与 .env 里的默认值一致（否则“不配就不同行为”）。"""
        params = current_params()
        assert params.soft_ceiling_ratio == Decimal("0.90")
        assert params.hard_ceiling_drop_min == Decimal("0.005")
        assert params.hard_ceiling_drop_max == Decimal("0.02")
        assert params.regression_rate == Decimal("0.05")
        assert params.regression_min_step == Decimal("0.01")
        # ★ 2026-10-16 拍板：方案 2 的均值回归强度 λ = **0.07**（沿革：0.01 → 0.05 → 0.07）。
        #   为什么提到 0.07：λ=0.05 下**素养班仍有 −7.09 的残留下漂**（超过 5 分阀值）；
        #   λ=0.07 让 36h 偏移全部达标（素养班 −4.49 / 平行班 +1.01 / 体育 −0.59），
        #   而 0.10（素养班 −2.58）被认为“太拴死”。
        assert params.mean_reversion_rate == Decimal("0.07")
        # ★ 2026-10-16：按品种的软化起点（班级 + 体育 0.99，由品种表提供）
        assert params.soft_ceiling_for("CLS1") == Decimal("0.99")
        assert params.soft_ceiling_for("CHN") == Decimal("0.90")

    def test_initial_average_within_limit(self) -> None:
        """防呆：初始均分不得已经超限（否则开服第一帧就要回落）。"""
        for code in SUBJECT_CODES:
            assert SUBJECT_AVERAGES[code] < get_max_score(code)

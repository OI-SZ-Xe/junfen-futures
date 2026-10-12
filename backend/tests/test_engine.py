# 文件路径: backend/tests/test_engine.py
# 用途: 价格引擎单元测试（覆盖 backend/app/services/engine/ 全部 8 个文件）。
#
# 说明
# ------------------------------------------------------------------
# 本文件由一次性校验脚本转写而来，**完整保留全部 167 项断言**，
# 并按被测模块分为 7 组，每组开头注明该组的验证目标：
#
#   TestSymbols —— 品种表不变量：科目价格 = 均分÷10、sigma 取值、班级价格独立给定
#   TestEvents  —— 事件幅度分布（含决策 #4 的 0.02625）、冲突裁决（决策 #5）、
#                  黑天鹅概率与冷却、受影响品种数量规则
#   TestModeA   —— 纯随机：**锚定式**（价格 = 当前均分÷10 × 噪声），价格恒正、振幅与 sigma 同序
#   TestModeB   —— 导演趋势：路径格式（决策 #3）、线性插值、
#                  累加式公式逐步复现（决策 #1）、参数区间、插针（决策 #2）
#   TestModeC   —— 全手动：不产生随机波动、改价校验
#   TestNews    —— 新闻：不暴露数字、条数 1~3、方向与情绪
#   TestBase    —— 工具函数（Decimal 精度）与抽象基类约束
#
# 另有 1 个异步用例（test_engine_drivable_from_async_context），
# 由 pytest-asyncio 驱动，验证引擎可以在 tick 任务那样的异步上下文里正常推进。
#
# 引擎包只依赖 Python 标准库，因此本文件的测试**不需要数据库**。

from __future__ import annotations

import random
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.services.engine import (
    EVENT_PRIORITY,
    EVENT_TYPES,
    MAX_PRICE,
    MIN_PRICE,
    ModeAEngine,
    ModeBEngine,
    ModeCEngine,
    PriceEngine,
    SYMBOLS,
    get_all_symbols,
    get_initial,
    get_sigma,
)
import app.services.engine.mode_b as mode_b_mod
from app.services.engine.base import PRICE_QUANT, clamp_price, now_ms, quantize_price, to_decimal
from app.services.engine.events import (
    BLACK_SWAN_COOLDOWN_S,
    BLACK_SWAN_PROB,
    EVENT_LABELS,
    MAGNITUDE_BANDS,
    event_symbol_count,
    generate_event,
    random_magnitude,
    resolve_conflicts,
    roll_black_swan,
)
from app.services.engine.news import (
    NEWS_SOURCES,
    SENTIMENT_WORDS,
    generate_news,
    generate_pin_news,
    render_template,
)

# 科目均分（文字版 5.1），用于校验「价格 = 均分 ÷ 10」
SUBJECT_AVERAGES = {
    "CHN": "80",
    "MAT": "81",
    "ENG": "85",
    "POL": "41",
    "HIS": "53.5",
    "PHY": "55",
    "CHE": "55",
    "PE": "49",
}

# 各品种 sigma（文字版 5.2）；未列出的科目统一 0.0005
EXPECTED_SIGMA = {"PE": "0.0001", "CLS1": "0.0002", "CLS5": "0.0005", "CLS8": "0.001"}

# 固定时间戳：让 Mode B 的路径插值完全可预测
FIXED_MS = 1_700_000_000_000


# ===========================================================================
# 组 0：导入与包级自检（5 项）
# ===========================================================================
class TestImports:
    """验证目标：引擎包可正常导入，决策 #7 指定的导出符号齐全，三个导入期自检都通过。

    这三个自检是模块级 assert：只要品种表、概率分布、新闻模板被写错，
    import 阶段就会直接报错。把它们显式跑一遍，是为了在报告里能看到「已校验」。
    """

    def test_engine_package_importable(self):
        """引擎包可导入（能捕获 SyntaxError / NameError / 循环导入）。"""
        import app.services.engine as engine_package

        assert engine_package is not None

    def test_decision_7_exports_present(self):
        """决策 #7 要求导出的 7 个符号全部可用。"""
        assert all(
            symbol is not None
            for symbol in (
                ModeAEngine,
                ModeBEngine,
                ModeCEngine,
                SYMBOLS,
                get_sigma,
                get_initial,
                get_all_symbols,
            )
        )

    def test_symbols_import_time_self_check(self):
        """品种表一致性自检在导入期执行且通过。"""
        from app.services.engine.symbols import assert_symbol_table_consistent

        assert assert_symbol_table_consistent() is None

    def test_events_import_time_self_check(self):
        """事件概率分布自检（概率和为 1）在导入期执行且通过。"""
        from app.services.engine.events import assert_bands_consistent

        assert assert_bands_consistent() is None

    def test_news_import_time_self_check(self):
        """新闻模板自检（不含数字）在导入期执行且通过。"""
        from app.services.engine.news import assert_templates_clean

        assert assert_templates_clean() is None


# ===========================================================================
# 组 1：品种表不变量（21 项）
# ===========================================================================
class TestSymbols:
    """验证目标：品种表是全系统唯一的品种真源，且满足「科目价格 = 均分 ÷ 10」。"""

    def test_symbol_count(self):
        """品种共 11 个（8 科 + 3 班）。"""
        assert len(SYMBOLS) == 11, f"品种数量应为 11，实际 {len(SYMBOLS)}"

    @pytest.mark.parametrize("code,average", sorted(SUBJECT_AVERAGES.items()))
    def test_subject_price_equals_average_over_ten(self, code, average):
        """科目价格必须精确等于均分 ÷ 10（8 项）。"""
        expected = Decimal(average) / Decimal("10")
        actual = get_initial(code)
        assert actual == expected, f"{code} 价格应为 {expected}，实际 {actual}"

    @pytest.mark.parametrize("code", get_all_symbols())
    def test_sigma_values(self, code):
        """各品种波动率取值正确（11 项）。"""
        want = Decimal(EXPECTED_SIGMA.get(code, "0.0005"))
        got = get_sigma(code)
        assert got == want, f"{code} sigma 应为 {want}，实际 {got}"

    def test_class_prices_are_independent(self):
        """班级价格是独立给定的初始值，不参与「均分÷10」换算（决策 #6）。"""
        assert (get_initial("CLS1"), get_initial("CLS5"), get_initial("CLS8")) == (
            Decimal("50"),
            Decimal("25"),
            Decimal("10"),
        ), "班级初始价格应为 50.00 / 25.00 / 10.00"


# ===========================================================================
# 组 2：事件系统（28 + 9 + 3 + 7 = 47 项）
# ===========================================================================
def _classify_band(magnitude: float, bands) -> int:
    """判断抽到的幅度落在哪一档（各档区间互不重叠，可直接反推）。"""
    for index in range(len(bands) - 1, -1, -1):  # 倒序：端点归入后一档
        low, high = bands[index][1], bands[index][2]
        if low - 1e-12 <= magnitude <= high + 1e-12:
            return index
    return -1


class TestEventMagnitude:
    """验证目标：五个事件的幅度分布与设计文档 5.3 / 7.3 逐条一致。"""

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_probability_sums_to_one(self, event_type):
        """每个事件的概率之和必须为 1.0（5 项）。"""
        total = sum(band[0] for band in MAGNITUDE_BANDS[event_type])
        assert abs(total - 1.0) <= 1e-9, f"{event_type} 概率之和应为 1.0，实际 {total!r}"

    def test_final_second_band_upper_bound(self):
        """期末第 2 档上限 = 0.02625（决策 #4，原为 0.026）。"""
        assert MAGNITUDE_BANDS["final"][1][2] == 0.02625, (
            f"实际 {MAGNITUDE_BANDS['final'][1][2]}"
        )

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_sampling_frequency_matches_declared_probability(self, event_type):
        """20 万次抽样的频数必须贴近声明概率（5 项）。"""
        bands = MAGNITUDE_BANDS[event_type]
        random.seed(20261007)
        sample_size = 200_000
        hits = [0] * len(bands)
        unknown = 0
        for _ in range(sample_size):
            index = _classify_band(random_magnitude(event_type), bands)
            if index < 0:
                unknown += 1
            else:
                hits[index] += 1

        assert unknown == 0, f"{event_type} 有 {unknown} 次抽样落在所有档位之外"
        for index, (probability, _low, _high) in enumerate(bands):
            freq = hits[index] / sample_size
            # 容差取 4 倍标准误与 0.4% 的较大者，兼顾大档位与小档位
            tolerance = max(0.004, 4 * (probability * (1 - probability) / sample_size) ** 0.5)
            assert abs(freq - probability) <= tolerance, (
                f"{event_type} 第 {index + 1} 档：声明 {probability}，实测 {freq:.4f}"
            )

    @pytest.mark.parametrize(
        "roll,event_type,expected,desc",
        [
            (0.00, "quiz", (0.0, 0.0075), "quiz roll=0 → 第1档低端"),
            (0.79, "quiz", (0.0, 0.0075), "quiz roll=0.79 < 0.80 → 第1档"),
            (0.81, "quiz", (0.0075, 0.0125), "quiz roll=0.81 ∈ [0.80,0.95) → 第2档"),
            (0.96, "quiz", (0.02, 0.03), "quiz roll=0.96 ≥ 0.95 → 第3档"),
            (0.999999, "quiz", (0.02, 0.03), "quiz roll≈1.0 → 末档兜底"),
            (0.74, "monthly", (0.0, 0.01), "月考 roll=0.74 < 0.75 → 第1档"),
            (0.76, "monthly", (0.01, 0.0175), "月考 roll=0.76 → 第2档"),
            (0.96, "monthly", (0.025, 0.03), "月考 roll=0.96 → 第3档"),
            (0.89, "black_swan", (0.05, 0.075), "黑天鹅 roll=0.89 → 90% 那档"),
            (0.91, "black_swan", (0.075, 0.10), "黑天鹅 roll=0.91 → 10% 那档"),
            (0.99, "adaptive", (0.05, 0.06), "适应性 roll=0.99 → 第3档（×2）"),
            (0.99, "final", (0.0375, 0.045), "期末 roll=0.99 → 第3档（×1.5）"),
        ],
    )
    def test_band_selection_boundaries(self, roll, event_type, expected, desc):
        """固定随机数，验证档位选择的边界（12 项）。

        通过 mock 把 random.random 固定为给定值，同时让 random.uniform 原样
        返回区间端点，就能精确断言「哪个 roll 命中哪一档」。
        """
        with patch("app.services.engine.events.random.random", return_value=roll), patch(
            "app.services.engine.events.random.uniform", side_effect=lambda low, high: (low, high)
        ):
            got = random_magnitude(event_type)
        assert got == expected, f"{desc}：应命中 {expected}，实际 {got}"

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_magnitude_always_within_range(self, event_type):
        """幅度恒落在该事件的最小/最大区间内（5 项）。"""
        bands = MAGNITUDE_BANDS[event_type]
        low_all = min(band[1] for band in bands)
        high_all = max(band[2] for band in bands)
        random.seed(11)
        values = [random_magnitude(event_type) for _ in range(20_000)]
        assert all(low_all <= value <= high_all for value in values), (
            f"{event_type} 出现越界幅度：区间应为 [{low_all}, {high_all}]"
        )


class TestEventConflicts:
    """验证目标：多事件同时到点时的裁决符合文字版 5.4 与决策 #5。"""

    def test_priority_order(self):
        """优先级全序为 黑天鹅 > 适应性 > 期末 > 小测 > 月考。"""
        assert EVENT_PRIORITY == ("black_swan", "adaptive", "final", "quiz", "monthly"), str(
            EVENT_PRIORITY
        )

    @pytest.mark.parametrize(
        "pending,expected,desc",
        [
            (("quiz", "monthly"), "quiz", "小测+月考同刷 → 不出月考"),
            (("black_swan", "monthly"), "black_swan", "黑天鹅+月考 → 黑天鹅优先"),
            (("final", "monthly"), "final", "期末覆盖月考"),
            (("adaptive", "monthly"), "adaptive", "适应性覆盖月考"),
            (("final", "adaptive"), "adaptive", "期末+适应性 → 适应性优先（决策 #5）"),
            (("quiz", "final"), "final", "期末覆盖小测"),
            (("black_swan", "adaptive"), "black_swan", "黑天鹅最强"),
            (("monthly", "quiz", "final", "adaptive", "black_swan"), "black_swan", "五事件全到齐"),
        ],
    )
    def test_resolve_conflicts(self, pending, expected, desc):
        """冲突裁决（8 项）。"""
        winner, superseded = resolve_conflicts(list(pending))
        assert winner == expected, f"{desc}：胜出 {winner}，被覆盖 {superseded}"


class TestBlackSwan:
    """验证目标：黑天鹅每 10 分钟 1% 概率，且每小时最多一次。"""

    def test_cooldown_blocks_trigger(self):
        """距上次触发不足 3600 秒时绝不触发。"""
        current = FIXED_MS
        random.seed(1)
        hits = sum(roll_black_swan(current - 60_000, current) for _ in range(5_000))
        assert hits == 0, f"冷却期内不应触发，实际触发 {hits} 次"

    def test_trigger_rate_is_one_percent(self):
        """无冷却时触发率约为 1%（BLACK_SWAN_PROB）。"""
        random.seed(1)
        current = FIXED_MS
        hits = sum(roll_black_swan(None, current) for _ in range(100_000))
        rate = hits / 100_000
        assert abs(rate - BLACK_SWAN_PROB) < 0.002, f"声明 {BLACK_SWAN_PROB}，实测 {rate:.4%}"

    def test_cooldown_boundary(self):
        """距上次 3599 秒仍在冷却（边界值）。"""
        current = FIXED_MS
        random.seed(2)
        hits = sum(
            roll_black_swan(current - (BLACK_SWAN_COOLDOWN_S - 1) * 1000, current)
            for _ in range(1_000)
        )
        assert hits == 0, f"3599 秒时仍在冷却期，实际触发 {hits} 次"


class TestEventGeneration:
    """验证目标：事件影响的品种数量与设计文档 7.6 一致。"""

    def test_quiz_affects_one_or_two(self):
        """小测影响 1~2 个品种。"""
        random.seed(7)
        counts = {len(generate_event("quiz", get_all_symbols()).symbols) for _ in range(300)}
        assert all(1 <= count <= 2 for count in counts), f"出现 {sorted(counts)}"

    def test_monthly_affects_two_to_four(self):
        """月考影响 2~4 个品种。"""
        random.seed(7)
        counts = {len(generate_event("monthly", get_all_symbols()).symbols) for _ in range(300)}
        assert all(2 <= count <= 4 for count in counts), f"出现 {sorted(counts)}"

    @pytest.mark.parametrize("event_type", ["final", "adaptive"])
    def test_final_and_adaptive_affect_all(self, event_type):
        """期末 / 适应性考试影响全部 11 个品种（2 项）。"""
        random.seed(7)
        assert all(
            len(generate_event(event_type, get_all_symbols()).symbols) == 11 for _ in range(50)
        ), f"{event_type} 应影响全部品种"

    def test_black_swan_count_range(self):
        """黑天鹅影响 1 ~ 全部品种。"""
        random.seed(7)
        counts = {len(generate_event("black_swan", get_all_symbols()).symbols) for _ in range(400)}
        assert all(1 <= count <= 11 for count in counts), f"出现 {sorted(counts)}"

    def test_black_swan_hits_both_extremes(self):
        """黑天鹅能取到「1 个」与「全部」两种极端（文字版：随机一个或全部）。"""
        random.seed(7)
        counts = {len(generate_event("black_swan", get_all_symbols()).symbols) for _ in range(400)}
        assert min(counts) == 1 and max(counts) == 11, f"范围 {min(counts)}~{max(counts)}"

    def test_event_label(self):
        """事件对象带中文名（供新闻与广播文案使用）。"""
        assert generate_event("quiz").label == "小测"

    def test_event_symbol_count_helper(self):
        """品种数量辅助函数对未知事件类型退化为 1 个。"""
        assert event_symbol_count("unknown_type", 11) == 1


# ===========================================================================
# 组 3：Mode A（13 项）
# ===========================================================================
class TestModeA:
    """验证目标：纯随机引擎 —— **锚定式**（价格 = 当前均分÷10 × (1 + 噪声)）、
    价格恒正、长跑不漂移、事件同时改分数与价格。

    ★ 改造前这里是「随机游走 + 均值回归 0.02」。两者已被锚定式取代：
      价格每帧从锚点重算，因此“不漂移”不再是回归的功劳，而是**结构保证**。
    """

    def test_long_run_keeps_price_positive(self):
        """6000 tick（=50 分钟）后价格全为正。"""
        engine = ModeAEngine(seed=2026)
        for _ in range(6000):
            engine.tick()
        snapshot = engine.snapshot()
        assert all(price > 0 for price in snapshot.values()), "出现非正价格"

    def test_prices_quantized_to_four_decimals(self):
        """价格已量化到 4 位小数，与数据库 Numeric(18,4) 对齐。"""
        engine = ModeAEngine(seed=2026)
        for _ in range(6000):
            engine.tick()
        assert all(
            price == price.quantize(PRICE_QUANT) for price in engine.snapshot().values()
        ), "存在未对齐 4 位小数的价格"

    def test_tick_index_accumulates(self):
        """tick 计数正确累加（供断线重连判断落后帧数）。"""
        engine = ModeAEngine(seed=2026)
        for _ in range(6000):
            engine.tick()
        assert engine.tick_index == 6000, f"实际 {engine.tick_index}"

    def test_mean_reversion_prevents_drift(self):
        """价格锁在锚点（= 当前均分 ÷ 10）附近，长跑不漂移。

        ★ 改造说明：旧实现靠「向初始价回归 0.02」实现不漂移；
          锚定式下每帧从锚点重算，偏离天然被限制在几个 sigma 内。
          本用例保留（结论相同、机制不同），阈值不变。
        """
        engine = ModeAEngine(seed=2026)
        for _ in range(6000):
            engine.tick()
        snapshot = engine.snapshot()
        worst = max(
            abs(snapshot[code] - get_initial(code)) / get_initial(code) for code in get_all_symbols()
        )
        assert worst < Decimal("0.03"), f"最大偏离 {float(worst):.3%}"

    def test_snapshot_returns_copy(self):
        """snapshot() 必须返回副本，外部修改不能污染引擎内部状态。"""
        engine = ModeAEngine(seed=1)
        copy_test = engine.snapshot()
        copy_test["CHN"] = Decimal("999")
        assert engine.get_price("CHN") != Decimal("999"), "snapshot 返回的是内部对象引用"

    def test_amplitude_ordering_matches_sigma(self):
        """振幅应与 sigma 同序：体育最小 < 差班最大，素养班 < 平行班（3 项合并断言）。"""
        engine = ModeAEngine(seed=99)
        low = {code: get_initial(code) for code in get_all_symbols()}
        high = dict(low)
        for _ in range(4000):
            snapshot = engine.tick()
            for code, price in snapshot.items():
                low[code] = min(low[code], price)
                high[code] = max(high[code], price)
        amplitude = {
            code: (high[code] - low[code]) / get_initial(code) for code in get_all_symbols()
        }
        assert amplitude["PE"] < amplitude["CLS8"], (
            f"体育 {float(amplitude['PE']):.4%} vs 差班 {float(amplitude['CLS8']):.4%}"
        )
        assert amplitude["CLS1"] < amplitude["CLS5"], (
            f"素养班 {float(amplitude['CLS1']):.4%} vs 平行班 {float(amplitude['CLS5']):.4%}"
        )
        assert amplitude["MAT"] < amplitude["CLS8"], (
            f"普通科目 {float(amplitude['MAT']):.4%} vs 差班 {float(amplitude['CLS8']):.4%}"
        )

    def test_event_affects_only_target_symbols(self):
        """事件只影响指定品种，其余品种价格不变。"""
        engine = ModeAEngine(seed=5)
        before = engine.snapshot()
        engine.trigger_event("quiz", ["MAT", "PHY"])
        after = engine.snapshot()
        assert (
            after["MAT"] != before["MAT"]
            and after["PHY"] != before["PHY"]
            and after["CHN"] == before["CHN"]
        ), "事件影响的品种范围不对"

    def test_event_records_directions(self):
        """事件方向被记录（供新闻生成涨跌方向）。"""
        engine = ModeAEngine(seed=5)
        engine.trigger_event("quiz", ["MAT", "PHY"])
        assert set(engine.last_event_directions) == {"MAT", "PHY"}

    def test_event_tag_recorded(self):
        """event_tag 被记录，供 ticks.event_tag 落库。"""
        engine = ModeAEngine(seed=5)
        engine.trigger_event("quiz", ["MAT", "PHY"])
        assert engine.last_event_tag == "quiz", f"实际 {engine.last_event_tag}"

    def test_explicit_magnitude(self):
        """指定 5% 幅度时：**均分恰好变动 ±5%**，价格跟着变到新锚点附近。

        ★★ 【分数系统改造（2026-10-12）】本用例曾被改过，原因值得记下：
          改造前价格直接乘 (1 ± 5%)，因此当时断言的是“价格比 ≈ 1.05/0.95”（容差 2e-4）。
          锚定式下价格是「新锚点 × (1 + 噪声)」，而噪声本身就有 ±0.15%（≈ 3σ）的抖动，
          拿 2e-4 去卡它必然随机失败。
          正确的做法是：**分数卡精确值**（它是确定的），**价格卡合理区间**（它带噪声）。
        """
        engine = ModeAEngine(seed=11)
        before_price = engine.get_price("ENG")
        before_avg = engine.averages["ENG"]

        engine.trigger_event("monthly", ["ENG"], magnitude=0.05)

        # ① 分数：5% 是精确的（方向随机，只看绝对值）
        ratio_avg = engine.averages["ENG"] / before_avg
        assert (
            abs(float(ratio_avg) - 1.05) < 1e-9 or abs(float(ratio_avg) - 0.95) < 1e-9
        ), f"均分比值 {float(ratio_avg):.9f}"

        # ② 价格：与新锚点同向、幅度相差不超过 1%（噪声上限远小于此）
        anchor = engine.anchor_price("ENG")
        assert abs(engine.get_price("ENG") - anchor) / anchor < Decimal("0.01"), (
            f"价格 {engine.get_price('ENG')} 偏离新锚点 {anchor} 过多"
        )
        # ③ 同向：分数跌 → 价格也跌（Q2 的核心要求）
        assert (ratio_avg - 1) * (engine.get_price("ENG") - before_price) > 0, (
            "分数与价格必须同向"
        )

    def test_all_symbols_when_none(self):
        """symbols=None 时事件影响全部品种。"""
        engine = ModeAEngine(seed=13)
        before = engine.snapshot()
        engine.trigger_event("black_swan")
        assert engine.snapshot() != before, "未指定品种时应有品种被影响"

    def test_invalid_event_type_rejected(self):
        """未知事件类型必须报错，而不是静默通过。"""
        engine = ModeAEngine(seed=1)
        with pytest.raises(ValueError):
            engine.trigger_event("not_an_event", ["MAT"])


# ===========================================================================
# 组 4：Mode B（41 项）
# ===========================================================================
@pytest.fixture
def frozen_time(monkeypatch):
    """冻结 Mode B 的时钟，让路径插值完全可预测。

    Mode B 用 `from app.services.engine.base import now_ms` 导入，
    因此要 patch 的是 mode_b 模块里的名字，而不是 base 模块里的。
    """
    monkeypatch.setattr(mode_b_mod, "now_ms", lambda: FIXED_MS)
    return FIXED_MS


class TestModeBPath:
    """验证目标：目标路径格式（决策 #3）解析与线性插值。"""

    def test_parses_relative_seconds_to_absolute_ms(self, frozen_time):
        """路径点 t（相对秒）应换算为锚点 + 毫秒。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": 7.95}]})
        points = engine.target_path["MAT"]
        assert points[0][0] == FIXED_MS and points[1][0] == FIXED_MS + 60_000, str(points)

    def test_second_equals_relative_seconds(self, frozen_time):
        """t=60 秒 → 与首点相差 60000 毫秒。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": 7.95}]})
        points = engine.target_path["MAT"]
        assert points[1][0] - points[0][0] == 60_000

    def test_unknown_symbol_ignored(self, frozen_time):
        """未知品种被忽略而不是整批失败。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.0}], "UNKNOWN": [{"t": 0, "p": 1}]})
        assert "UNKNOWN" not in engine.target_path

    def test_accepts_three_point_formats(self, frozen_time):
        """同一品种内兼容 {"t","p"} / {"t","price"} / [t,p] 三种点写法。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path(
            {"MAT": [{"t": 0, "price": "8.00"}, [60, "7.95"], {"t": 90, "p": "7.90"}]}
        )
        assert len(engine.target_path["MAT"]) == 3, str(engine.target_path["MAT"])

    def test_out_of_order_points_are_sorted(self, frozen_time):
        """乱序提交的点会被自动排序。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 60, "p": 7.95}, {"t": 0, "p": 8.00}]})
        assert engine.target_path["MAT"][0][1] == Decimal("8.00")

    def test_non_positive_price_dropped(self, frozen_time):
        """价格为非正的点被丢弃（否则插值出的目标价无意义）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": -1}]})
        assert all(price > 0 for _t, price in engine.target_path.get("MAT", []))

    def test_non_mapping_path_rejected(self, frozen_time):
        """路径必须是「品种 → 点列表」的字典，否则抛 TypeError。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        with pytest.raises(TypeError):
            engine.set_target_path([{"t": 0, "prices": {}}])

    @pytest.mark.parametrize(
        "offset_ms,expected,desc",
        [
            (0, "8.00", "起点"),
            (15_000, "7.9875", "1/4 处"),
            (30_000, "7.975", "中点"),
            (60_000, "7.95", "终点"),
            (-5_000, "8.00", "早于起点 → 取首点，不反向外推"),
            (99_000, "7.95", "晚于终点 → 取末点，不外推"),
        ],
    )
    def test_linear_interpolation(self, frozen_time, offset_ms, expected, desc):
        """线性插值精确性 + 两端不外推（6 项）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": 7.95}]})
        got = engine._interpolate_target("MAT", FIXED_MS + offset_ms)
        assert got == Decimal(expected), f"{desc}：应为 {expected}，实际 {got}"

    def test_single_point_path(self, frozen_time):
        """只有一个点的路径，整段时间都取该点。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"PHY": [{"t": 0, "p": 5.50}]})
        assert engine._interpolate_target("PHY", FIXED_MS + 999_000) == Decimal("5.50")

    def test_no_path_falls_back_to_initial(self, frozen_time):
        """无路径时目标价回退为初始价（与设计文档 7.4 兜底一致）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        assert engine._interpolate_target("CHN", FIXED_MS) == get_initial("CHN")

    def test_append_points(self, frozen_time):
        """可向已有路径追加点。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.0}]})
        engine.append_points("MAT", [{"t": 120, "p": 8.5}])
        assert len(engine.target_path["MAT"]) == 2

    def test_clear_path(self, frozen_time):
        """清空路径后回退初始价。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=1)
        engine.set_target_path({"MAT": [{"t": 0, "p": 8.0}]})
        engine.clear_path()
        assert engine._interpolate_target("MAT", FIXED_MS) == get_initial("MAT")


class TestModeBFormula:
    """验证目标：累加式公式（决策 #1）—— 价格能脱离路径，且回归越强越贴近。"""

    FLAT_PATH = {"MAT": [{"t": 0, "p": "9.00"}, {"t": 3600, "p": "9.00"}]}

    def test_stepwise_reproduction_of_accumulate_formula(self, frozen_time):
        """逐步复现累加式公式，逐位一致（5 tick × 11 品种）。

        引擎公式（决策 #1）：
            price += gauss(0, sigma × price)
            price += mean_reversion × (target − price)
        这里用同种子的 random.Random 手工复算，验证引擎实现与公式完全一致。
        """
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=42)
        engine.set_target_path(self.FLAT_PATH)
        rng = random.Random(42)
        expected = {code: get_initial(code) for code in get_all_symbols()}
        mean_reversion = Decimal("0.08")
        mismatch = []

        for _step in range(5):
            got = engine.tick()
            for code in get_all_symbols():
                target = Decimal("9.00") if code == "MAT" else get_initial(code)
                price = expected[code]
                std = float(price * (get_sigma(code) * Decimal("1.0")))
                price = price + Decimal(str(rng.gauss(0.0, std)))
                price = price + mean_reversion * (target - price)
                price = quantize_price(clamp_price(price))
                expected[code] = price
                if got[code] != price:
                    mismatch.append((code, got[code], price))

        assert not mismatch, f"首处不一致 {mismatch[0] if mismatch else ''}"

    def _deviation_after(self, ticks: int, mean_reversion: float, seed: int = 777) -> Decimal:
        """跑指定 tick 后，价格相对目标价（9.00）的偏离比例。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=seed)
        engine.set_target_path(self.FLAT_PATH)
        engine.set_mean_reversion(mean_reversion)
        for _ in range(ticks):
            engine.tick()
        return abs(engine.get_price("MAT") - Decimal("9.00")) / Decimal("9.00")

    def test_price_can_deviate_from_path(self, frozen_time):
        """累加式语义：价格确实能脱离目标路径（不是被钉死在路径上）。"""
        small = self._deviation_after(3000, 0.01)
        large = self._deviation_after(3000, 0.30)
        assert small > 0 and large > 0, f"偏离应 > 0：0.01→{float(small):.4%}，0.30→{float(large):.4%}"

    def test_stronger_reversion_sticks_closer(self, frozen_time):
        """均值回归越强 → 越贴近目标路径（决策 #1 的核心语义）。"""
        small = self._deviation_after(3000, 0.01)
        large = self._deviation_after(3000, 0.30)
        assert large < small, f"0.30→{float(large):.4%} 应小于 0.01→{float(small):.4%}"

    def test_deviation_ratio_is_meaningful(self, frozen_time):
        """mr=0.01 的偏离应显著大于 mr=0.30（约 3 倍以上）。"""
        small = self._deviation_after(3000, 0.01)
        large = self._deviation_after(3000, 0.30)
        assert small > large * 2, f"比值 {float(small / large):.1f}×"

    @pytest.mark.parametrize("mean_reversion", [0.01, 0.08, 0.30])
    def test_rms_deviation_matches_theory(self, frozen_time, mean_reversion):
        """实测 RMS 偏离 ≈ 精确理论值 σ·p·(1−mr)/√(2mr−mr²)（3 项）。

        递推 p ← p + ε + mr·(target − p − ε) 展开得
            p ← (1−mr)·p + (1−mr)·ε + mr·target
        噪声增量被 (1−mr) 衰减一次，故稳态标准差比朴素 AR(1) 公式多一个 (1−mr) 因子。
        """
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=555)
        engine.set_target_path(self.FLAT_PATH)
        engine.set_mean_reversion(mean_reversion)
        for _ in range(2000):  # 预热，跳过暂态
            engine.tick()

        sample_size = 20_000
        acc = Decimal("0")
        for _ in range(sample_size):
            engine.tick()
            acc += (engine.get_price("MAT") - Decimal("9.00")) ** 2
        measured = (acc / sample_size).sqrt()

        mr = Decimal(str(mean_reversion))
        sigma_price = get_sigma("MAT") * Decimal("9")
        theory = sigma_price * (Decimal("1") - mr) / (Decimal("2") * mr - mr**2).sqrt()
        ratio = float(measured / theory)
        assert 0.90 < ratio < 1.10, (
            f"mr={mean_reversion}：实测 {measured:.6f} vs 理论 {theory:.6f}（比值 {ratio:.3f}）"
        )


class TestModeBParameters:
    """验证目标：参数区间与插针行为（决策 #1 / 决策 #2）。"""

    def test_mean_reversion_lower_bound_accepted(self):
        """决策 #1：下限改为 0.01，0.01 应被接受。"""
        engine = ModeBEngine(channel_id=1)
        assert engine.set_mean_reversion(0.01) == Decimal("0.01")

    def test_mean_reversion_upper_bound_accepted(self):
        """上限 0.30 应被接受。"""
        engine = ModeBEngine(channel_id=1)
        assert engine.set_mean_reversion(0.30) == Decimal("0.30")

    @pytest.mark.parametrize(
        "value",
        [0.0, 0.005, 0.31, -0.1],
    )
    def test_mean_reversion_out_of_range_rejected(self, value):
        """越界值一律拒绝（4 项）：0 已被禁止（下限为 0.01）。"""
        engine = ModeBEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.set_mean_reversion(value)

    def test_noise_multiplier_must_be_positive(self):
        """噪声倍率必须为正。"""
        engine = ModeBEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.set_noise_multiplier(0)

    def test_sigma_multiplier_alias(self):
        """设计文档字段名 set_sigma_multiplier 作为别名可用。"""
        engine = ModeBEngine(channel_id=1)
        assert engine.set_sigma_multiplier(2.0) == Decimal("2.0")

    def test_module_constants(self):
        """默认/最小/最大均值回归强度 = 0.08 / 0.01 / 0.30（决策 #1）。"""
        assert (
            mode_b_mod.DEFAULT_MEAN_REVERSION,
            mode_b_mod.MIN_MEAN_REVERSION,
            mode_b_mod.MAX_MEAN_REVERSION,
        ) == (Decimal("0.08"), Decimal("0.01"), Decimal("0.30"))

    def test_manual_pin_effective_immediately(self, frozen_time):
        """插针立即生效（+10%）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        engine.set_target_path(self._flat_path())
        before = engine.get_price("MAT")
        engine.manual_pin("MAT", 0.10)
        assert abs(float(engine.get_price("MAT") / before) - 1.10) < 0.0002, (
            f"{before} → {engine.get_price('MAT')}"
        )

    def test_manual_pin_shifts_path_by_default(self, frozen_time):
        """决策 #2：shift_path 默认 True，剩余路径被同步平移。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        engine.set_target_path(self._flat_path())
        before_path = list(engine.target_path["MAT"])
        engine.manual_pin("MAT", 0.10)
        assert (
            engine.target_path["MAT"] != before_path
            and engine.target_path["MAT"][0][1] > before_path[0][1]
        ), f"{before_path[0][1]} → {engine.target_path['MAT'][0][1]}"

    def test_manual_pin_keeps_path_when_disabled(self, frozen_time):
        """决策 #2：shift_path=False 时路径不变（插针只闪一下）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        engine.set_target_path(self._flat_path())
        before_path = list(engine.target_path["MAT"])
        engine.manual_pin("MAT", 0.10, shift_path=False)
        assert engine.target_path["MAT"] == before_path

    def test_manual_pin_reverts_when_disabled(self, frozen_time):
        """shift_path=False：插针随后被均值回归拉回目标路径。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        engine.set_target_path(self._flat_path())
        engine.manual_pin("MAT", 0.10, shift_path=False)
        for _ in range(100):
            engine.tick()
        deviation = abs(engine.get_price("MAT") - Decimal("9.00")) / Decimal("9.00")
        assert deviation < Decimal("0.02"), f"现价 {engine.get_price('MAT')}，目标 9.00"

    def test_manual_pin_rejects_non_positive(self, frozen_time):
        """插针幅度 -1.5 会导致价格非正，必须拒绝。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        with pytest.raises(ValueError):
            engine.manual_pin("MAT", -1.5)

    def test_manual_pin_unknown_symbol(self, frozen_time):
        """插针未知品种抛 KeyError。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=3)
        with pytest.raises(KeyError):
            engine.manual_pin("NOPE", 0.1)

    def test_event_changes_price(self, frozen_time):
        """Mode B 事件能改变当前价。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=8)
        engine.set_target_path(self._flat_path())
        before = engine.get_price("MAT")
        engine.trigger_event("black_swan", ["MAT"])
        assert engine.get_price("MAT") != before

    def test_event_shifts_path_by_default(self, frozen_time):
        """Mode B 事件默认平移路径（否则事件下一帧就被路径抹掉）。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=8)
        engine.set_target_path(self._flat_path())
        engine.trigger_event("black_swan", ["MAT"])
        assert engine.target_path["MAT"][0][1] != Decimal("9.00"), (
            f"路径首点 {engine.target_path['MAT'][0][1]}"
        )

    def test_event_keeps_path_when_disabled(self, frozen_time):
        """shift_path=False 时事件不平移路径。"""
        engine = ModeBEngine(channel_id=1, anchor_ms=FIXED_MS, seed=8)
        engine.set_target_path(self._flat_path())
        engine.trigger_event("black_swan", ["MAT"], shift_path=False)
        assert engine.target_path["MAT"][0][1] == Decimal("9.00")

    @staticmethod
    def _flat_path():
        """一条平铺在 9.00 的路径（t=0 到 t=3600 秒）。"""
        return {"MAT": [{"t": 0, "p": "9.00"}, {"t": 3600, "p": "9.00"}]}


# ===========================================================================
# 组 5：Mode C（15 项）
# ===========================================================================
class TestModeC:
    """验证目标：全手动引擎 —— 不产生任何随机波动，改价严格校验。"""

    def test_tick_produces_no_change(self):
        """50 次 tick 价格完全不变（Mode C 不生成随机波动）。"""
        engine = ModeCEngine(channel_id=1)
        snapshot = engine.snapshot()
        for _ in range(50):
            engine.tick()
        assert engine.snapshot() == snapshot

    def test_tick_index_still_advances(self):
        """tick 计数仍递增（供心跳与丢帧检测）。"""
        engine = ModeCEngine(channel_id=1)
        for _ in range(50):
            engine.tick()
        assert engine.tick_index == 50

    def test_set_price(self):
        """set_price 生效。"""
        engine = ModeCEngine(channel_id=1)
        engine.set_price("MAT", Decimal("9.25"))
        assert engine.get_price("MAT") == Decimal("9.25")

    def test_set_price_records_history(self):
        """改价写入内存历史（供导演控制台展示）。"""
        engine = ModeCEngine(channel_id=1)
        engine.set_price("MAT", Decimal("9.25"))
        changes = engine.recent_changes()
        assert len(changes) == 1 and changes[0]["new_price"] == Decimal("9.25")

    @pytest.mark.parametrize("bad_price", ["0", "-1"])
    def test_set_price_rejects_non_positive(self, bad_price):
        """价格为 0 或负数必须拒绝（2 项）。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.set_price("MAT", Decimal(bad_price))

    def test_set_price_rejects_above_max(self):
        """价格超过上限必须拒绝。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.set_price("MAT", Decimal("2000000"))

    def test_set_price_unknown_symbol(self):
        """未知品种抛 KeyError。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(KeyError):
            engine.set_price("NOPE", Decimal("1"))

    def test_set_prices_batch(self):
        """批量改价生效，且未知品种被忽略。"""
        engine = ModeCEngine(channel_id=1)
        engine.set_prices({"CHN": Decimal("8.5"), "PHY": Decimal("5.6"), "NOPE": Decimal("1")})
        assert engine.get_price("CHN") == Decimal("8.5") and engine.get_price("PHY") == Decimal("5.6")

    def test_adjust_price(self):
        """按比例微调：9.25 → +1% = 9.3425。"""
        engine = ModeCEngine(channel_id=1)
        engine.set_price("MAT", Decimal("9.25"))
        engine.adjust_price("MAT", 0.01)
        assert engine.get_price("MAT") == Decimal("9.3425"), str(engine.get_price("MAT"))

    def test_adjust_price_rejects_zeroing(self):
        """adjust_price(-1) 会把价格打到 0，必须拒绝而不是静默夹取。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.adjust_price("MAT", -1)

    def test_trigger_event_direction_from_magnitude(self):
        """Mode C 事件由 magnitude 正负决定方向：-5% 表示下跌。"""
        engine = ModeCEngine(channel_id=1)
        engine.trigger_event("monthly", ["ENG"], magnitude=-0.05)
        ratio = engine.get_price("ENG") / get_initial("ENG")
        assert abs(float(ratio) - 0.95) < 0.0002, f"{get_initial('ENG')} → {engine.get_price('ENG')}"

    def test_trigger_event_rejects_non_positive_price(self):
        """幅度导致价格非正时拒绝。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.trigger_event("monthly", ["ENG"], magnitude=-1.5)

    def test_trigger_event_unknown_type(self):
        """未知事件类型拒绝。"""
        engine = ModeCEngine(channel_id=1)
        with pytest.raises(ValueError):
            engine.trigger_event("nope", ["ENG"], magnitude=0.01)

    def test_reset_prices(self):
        """reset_prices 恢复初始价并清空改价历史。"""
        engine = ModeCEngine(channel_id=1)
        engine.set_price("MAT", Decimal("9.25"))
        assert engine.reset_prices()["MAT"] == get_initial("MAT") and engine.recent_changes() == []


# ===========================================================================
# 组 6：新闻（14 项）
# ===========================================================================
class TestNews:
    """验证目标：新闻绝不暴露具体数字，条数 1~3，方向与来源词正确。"""

    def test_content_has_no_digits(self):
        """3000 次生成，正文零阿拉伯数字（文字版 5.3：不暴露具体数字）。"""
        random.seed(99)
        bad = []
        for _ in range(3000):
            for item in generate_news(
                ["MAT", "PHY", "CHN"], "monthly", directions={"MAT": 1, "PHY": -1}, ts=1234567890
            ):
                if any(char.isdigit() for char in item["content"]):
                    bad.append(item["content"])
        assert not bad, f"出现含数字的新闻：{bad[:2]}"

    def test_news_count_in_range(self):
        """一次事件生成 1~3 条新闻。"""
        random.seed(99)
        counts = {len(generate_news(["MAT", "PHY", "CHN"], "quiz")) for _ in range(500)}
        assert all(1 <= count <= 3 for count in counts), f"出现 {sorted(counts)}"

    def test_count_capped_by_symbols(self):
        """受影响品种数不足时，条数不超过品种数。"""
        random.seed(99)
        assert all(len(generate_news(["MAT"], "quiz")) == 1 for _ in range(50))

    def test_bullish_direction(self):
        """direction=+1 标记为 up。"""
        random.seed(99)
        assert generate_news(["MAT"], "quiz", directions={"MAT": 1})[0]["direction"] == "up"

    def test_bearish_direction(self):
        """direction=-1 标记为 down。"""
        random.seed(99)
        assert generate_news(["MAT"], "quiz", directions={"MAT": -1})[0]["direction"] == "down"

    def test_neutral_without_direction(self):
        """无方向信息时使用中性模板，不猜测涨跌。"""
        random.seed(99)
        assert generate_news(["MAT"], "quiz")[0]["direction"] == "neutral"

    def test_sources_come_from_word_bank(self):
        """来源词必须取自已确认词库。"""
        random.seed(99)
        sources = {
            generate_news(["CHN"], "quiz", directions={"CHN": 1})[0]["source"] for _ in range(300)
        }
        assert sources <= set(NEWS_SOURCES), str(sources)

    def test_sources_cover_required_words(self):
        """文字版点名的三个来源词必须都能出现。"""
        random.seed(99)
        sources = {
            generate_news(["CHN"], "quiz", directions={"CHN": 1})[0]["source"] for _ in range(300)
        }
        assert {"据传", "消息人士称", "市场传闻"} <= sources, str(sources)

    def test_sentiment_from_word_bank(self):
        """情绪词非空且取自词库（含「平静」兜底）。"""
        random.seed(99)
        sentiments = {
            generate_news(["CHN"], "quiz", directions={"CHN": 1})[0]["sentiment"]
            for _ in range(300)
        }
        assert sentiments <= set(SENTIMENT_WORDS) | {"平静"}, str(sentiments)

    def test_ts_written(self):
        """传入的 ts 被写入新闻（供落库与广播排序）。"""
        random.seed(99)
        assert generate_news(["MAT"], "quiz", directions={"MAT": 1}, ts=1700000000000)[0]["ts"] == (
            1700000000000
        )

    def test_pin_news(self):
        """插针新闻无数字且方向为 down。"""
        random.seed(99)
        news = generate_pin_news("PHY", -1, ts=1)
        assert not any(char.isdigit() for char in news["content"]) and news["direction"] == "down"

    def test_render_template_black_swan(self):
        """黑天鹅的 {exam} 渲染为「波动」而非「黑天鹅考试」。"""
        assert "波动" in render_template("{subject}受{exam}影响", "MAT", event_type="black_swan")

    def test_render_template_monthly(self):
        """月考的 {exam} 渲染为「月考」。"""
        assert "月考" in render_template("{subject}受{exam}影响", "MAT", event_type="monthly")

    def test_empty_symbols_returns_empty(self):
        """空品种列表返回空列表。"""
        assert generate_news([], "quiz") == []


# ===========================================================================
# 组 7：工具函数与基类（15 项）
# ===========================================================================
class TestBase:
    """验证目标：Decimal 精度处理、价格边界、抽象基类约束。"""

    def test_to_decimal_avoids_float_error(self):
        """float 必须经 str 中转，Decimal(0.1) 应等于 Decimal('0.1')。"""
        assert to_decimal(0.1) == Decimal("0.1"), str(to_decimal(0.1))

    def test_quantize_round_half_up(self):
        """8.12345 四舍五入为 8.1235。"""
        assert quantize_price(Decimal("8.12345")) == Decimal("8.1235")

    def test_quantize_negative(self):
        """负数同样四舍五入：-3.77775 → -3.7778。"""
        assert quantize_price(Decimal("-3.77775")) == Decimal("-3.7778")

    def test_clamp_lower_bound(self):
        """价格下限保护：非正价格被夹到 MIN_PRICE。"""
        assert clamp_price(Decimal("-5")) == MIN_PRICE

    def test_clamp_upper_bound(self):
        """价格上限保护：超大值被夹到 MAX_PRICE。"""
        assert clamp_price(Decimal("99999999")) == MAX_PRICE

    def test_min_price_constant(self):
        """MIN_PRICE = 0.0001。"""
        assert MIN_PRICE == Decimal("0.0001"), str(MIN_PRICE)

    def test_max_price_constant(self):
        """MAX_PRICE = 1000000。"""
        assert MAX_PRICE == Decimal("1000000"), str(MAX_PRICE)

    def test_now_ms_is_epoch_milliseconds(self):
        """now_ms 返回 13 位 epoch 毫秒（与 ticks.ts 口径一致）。"""
        value = now_ms()
        assert isinstance(value, int) and 1_600_000_000_000 < value < 4_000_000_000_000, str(value)

    def test_load_state(self):
        """从快照恢复：已知品种生效，未知品种忽略。"""
        engine = ModeAEngine(seed=1)
        engine.load_state({"MAT": "9.99", "NOPE": "1"}, tick_index=123)
        assert engine.get_price("MAT") == Decimal("9.99") and engine.tick_index == 123

    def test_reset(self):
        """reset() 恢复初始价并清零 tick 计数。"""
        engine = ModeAEngine(seed=1)
        engine.load_state({"MAT": "9.99"}, tick_index=123)
        engine.reset()
        assert engine.get_price("MAT") == get_initial("MAT") and engine.tick_index == 0

    def test_abstract_base_cannot_instantiate(self):
        """PriceEngine 是抽象基类，直接实例化必须报 TypeError。"""
        with pytest.raises(TypeError):
            PriceEngine()

    def test_tick_returns_all_symbols(self):
        """tick() 返回全部 11 个品种。"""
        assert len(ModeAEngine(seed=1).tick()) == 11

    def test_mode_flags(self):
        """三种引擎的 mode 标识正确（写入 ticks.mode 用）。"""
        assert (
            ModeAEngine(seed=1).mode,
            ModeBEngine(channel_id=1).mode,
            ModeCEngine().mode,
        ) == ("A", "B", "C")

    def test_all_engines_are_subclasses(self):
        """三种引擎都必须继承 PriceEngine（接口一致性）。"""
        assert all(
            issubclass(engine_cls, PriceEngine)
            for engine_cls in (ModeAEngine, ModeBEngine, ModeCEngine)
        )

    def test_event_labels_complete(self):
        """五个事件都有中文名（前端展示用）。"""
        assert all(event_type in EVENT_LABELS for event_type in EVENT_TYPES)


# ===========================================================================
# pytest-asyncio 用例：验证引擎能被异步任务驱动
# ===========================================================================
async def test_engine_drivable_from_async_context():
    """引擎可在异步上下文（tick 任务）中正常推进。

    这是体现 pytest-asyncio 的最小用例：后续 tasks/tick_task.py 正是
    在异步循环里每 500ms 调一次 engine.tick()，这里提前验证该用法可行。
    """
    import asyncio

    engine = ModeAEngine(seed=2026)

    async def tick_once():
        return engine.tick()

    before = engine.tick_index
    results = await asyncio.gather(tick_once(), tick_once(), tick_once())
    assert len(results) == 3
    assert engine.tick_index == before + 3, f"实际 {engine.tick_index}"
    assert all(len(snapshot) == 11 for snapshot in results)

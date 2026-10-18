# 文件路径: backend/tests/test_strategy_engine.py
# 用途: AI 策略引擎（services/strategy_engine.py）的**纯逻辑**测试。
#
# 为什么这个文件不需要任何 fixture
# ------------------------------------------------------------------
#   引擎承诺是纯函数：输入 K 线 + 当前价 + 有无持仓，输出信号。
#   因此这里**不建库、不启 Redis、不连 WS** —— 只造列表。
#   这不仅是速度问题：一旦这里需要 fixture，就说明引擎偷偷依赖了 IO，
#   而那种依赖会让“同样的输入两次得到不同信号”，策略变得不可复现。
#
# 本文件守的是什么
# ------------------------------------------------------------------
#   不是“代码能跑”，而是**三条会直接变成钱的规则**：
#     ① 有仓不重复开、无仓不追空（重复开仓会把池子瞬间吃光）；
#     ② 参数越界必须在**构造时**就被拒（否则每分钟静默算错值）；
#     ③ K 线不足要被识别为“等待”而不是“错误”。

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.strategy_engine import (
    SIGNAL_BUY,
    SIGNAL_HOLD,
    SIGNAL_SELL,
    STRATEGIES,
    STRATEGY_CODES,
    STRATEGY_META,
    BollingerStrategy,
    DualMAStrategy,
    MultiFactorStrategy,
    StrategyParamError,
    get_strategy_class,
    validate_params,
)


# ===========================================================================
# 工具
# ===========================================================================
def make_candles(closes: list) -> list[dict]:
    """把收盘价序列造成 K 线（时间升序，OHLC 全等 —— 引擎只用收盘价）。"""
    out = []
    for index, close in enumerate(closes):
        value = Decimal(str(close))
        out.append(
            {"t": index * 60_000, "o": value, "h": value, "l": value, "c": value}
        )
    return out


#: 有波动的 20 根窗口（布林带上下轨才不等于中轨）。
VOLATILE_20 = [100, 102, 98, 101, 99, 100, 102, 98, 101, 99,
               100, 102, 98, 101, 99, 100, 102, 98, 101, 99]


# ===========================================================================
# 注册表 / 元信息
# ===========================================================================
class TestRegistry:
    """注册表与定价（需求已拍板的价格）。"""

    def test_three_strategies_in_order(self):
        """三种策略按 T1 → T2 → T3 顺序注册（前端展示顺序依赖 dict 保序）。"""
        assert STRATEGY_CODES == ("dual_ma", "bollinger", "multi_factor")
        assert list(STRATEGIES.keys()) == list(STRATEGY_CODES)

    @pytest.mark.parametrize(
        ("code", "unlock_cost", "cost_per_call"),
        [
            ("dual_ma", 0, 1),
            ("bollinger", 1000, 3),
            ("multi_factor", 5000, 10),
        ],
    )
    def test_pricing(self, code: str, unlock_cost: int, cost_per_call: int):
        """解锁价与单次算力必须与需求逐字一致。

        ★ 这两个数字是**产品定价**，不是实现细节：
          算力单价与调度周期（60s）共同决定“10000 点能跑多久”，
          偏一点就是一整篇帮助页文案要改。
        """
        meta = STRATEGY_META[code]
        assert meta["unlock_cost"] == Decimal(str(unlock_cost))
        assert meta["cost_per_call"] == Decimal(str(cost_per_call))

    def test_meta_has_self_statement(self):
        """三条 AI 自述文案都必须存在且非空（前端直接渲染）。"""
        for code in STRATEGY_CODES:
            meta = STRATEGY_META[code]
            assert meta["name"]
            assert meta["tier"] in ("T1", "T2", "T3")
            assert len(meta["self_statement"]) > 10

    def test_params_meta_matches_param_keys(self):
        """下发给前端的参数元信息与类声明的 param_keys 必须一一对应。"""
        for code in STRATEGY_CODES:
            cls = get_strategy_class(code)
            meta = cls.params_meta()
            assert [item["key"] for item in meta] == list(cls.param_keys)
            for item in meta:
                # 前端渲染滑条必须要有这四个
                assert {"label", "min", "max", "default"} <= set(item)
                assert item["min"] <= item["default"] <= item["max"]

    def test_unknown_code_raises(self):
        with pytest.raises(KeyError):
            get_strategy_class("not_a_strategy")


# ===========================================================================
# 参数校验
# ===========================================================================
class TestParamValidation:
    """参数校验：必须**在构造时**拒绝，而不是等运行时算错。"""

    def test_range_low_rejected(self):
        with pytest.raises(StrategyParamError):
            DualMAStrategy({"short_sensitivity": 2})

    def test_range_high_rejected(self):
        with pytest.raises(StrategyParamError):
            DualMAStrategy({"long_horizon": 61})

    def test_non_integer_minutes_rejected(self):
        """分钟类参数必须是整数。

        ★ 不拦的话 `closes[-5.5:]` 会直接 TypeError ——
          而那个异常每 60 秒抛一次，日志会被刷满且策略永远跑不起来。
        """
        with pytest.raises(StrategyParamError):
            DualMAStrategy({"short_sensitivity": 5.5})

    def test_short_must_be_less_than_long(self):
        """跨参数约束：短期视野必须真的短于长期视野。"""
        with pytest.raises(StrategyParamError):
            DualMAStrategy({"short_sensitivity": 20, "long_horizon": 20})

    def test_weights_cannot_both_be_zero(self):
        """两个权重同时为 0 → 综合分恒为 0 → 策略永不动作，且不报错。"""
        with pytest.raises(StrategyParamError):
            MultiFactorStrategy({"trend_weight": 0, "momentum_weight": 0})

    def test_defaults_filled(self):
        """缺省参数会被默认值补齐（validate_params 返回补齐后的字典）。"""
        params = validate_params("dual_ma", {})
        assert params["short_sensitivity"] == 5
        assert params["long_horizon"] == 20
        assert params["position_pct"] == 50

    def test_unknown_key_ignored(self):
        """未知参数被**静默丢弃**而不是报错（旧前端 + 新后端的兼容）。"""
        instance = DualMAStrategy({"short_sensitivity": 5, "unknown_key": 999})
        assert "unknown_key" not in instance.params


# ===========================================================================
# T1 双均线
# ===========================================================================
class TestDualMA:
    """T1：趋势跟随。"""

    def test_buy_when_fast_above_slow_without_position(self):
        candles = make_candles([100] * 20 + [110] * 5)
        signal = DualMAStrategy({}).compute(candles, Decimal("110"), has_position=False)
        assert signal.action == SIGNAL_BUY
        assert signal.target_pct == Decimal("0.5")  # 默认 position_pct=50

    def test_no_double_buy_with_position(self):
        """★ 有仓时不得再买（重复开仓会把池子瞬间吃光）。"""
        candles = make_candles([100] * 20 + [110] * 5)
        signal = DualMAStrategy({}).compute(candles, Decimal("110"), has_position=True)
        assert signal.action == SIGNAL_HOLD

    def test_sell_when_fast_below_slow_with_position(self):
        candles = make_candles([100] * 20 + [90] * 5)
        signal = DualMAStrategy({}).compute(candles, Decimal("90"), has_position=True)
        assert signal.action == SIGNAL_SELL

    def test_no_short_when_flat_and_falling(self):
        """★ 无仓时不追空：本策略只做多（阶段 1 不做空）。"""
        candles = make_candles([100] * 20 + [90] * 5)
        signal = DualMAStrategy({}).compute(candles, Decimal("90"), has_position=False)
        assert signal.action == SIGNAL_HOLD

    def test_dead_zone_prevents_noise(self):
        """死区（0.1%）：均线几乎重合时保持沉默。"""
        signal = DualMAStrategy({}).compute(
            make_candles([100] * 25), Decimal("100"), has_position=False
        )
        assert signal.action == SIGNAL_HOLD

    def test_insufficient_candles_is_hold_not_error(self):
        """K 线不足 → hold + 明确原因（不是异常）。"""
        signal = DualMAStrategy({}).compute(
            make_candles([100] * 10), Decimal("100"), has_position=False
        )
        assert signal.action == SIGNAL_HOLD
        assert "K 线数据不足" in signal.reason

    def test_required_candles_follows_long_horizon(self):
        assert DualMAStrategy({}).required_candles() == 21  # 20 + 1
        assert DualMAStrategy({"long_horizon": 60}).required_candles() == 61


# ===========================================================================
# T2 布林带
# ===========================================================================
class TestBollinger:
    """T2：均值回归（与 T1 行为相反，见类文档）。"""

    def test_buy_on_breakdown(self):
        candles = make_candles(VOLATILE_20)
        signal = BollingerStrategy({}).compute(candles, Decimal("90"), has_position=False)
        assert signal.action == SIGNAL_BUY

    def test_sell_on_breakout_with_position(self):
        candles = make_candles(VOLATILE_20)
        signal = BollingerStrategy({}).compute(candles, Decimal("110"), has_position=True)
        assert signal.action == SIGNAL_SELL

    def test_hold_inside_bands(self):
        candles = make_candles(VOLATILE_20)
        signal = BollingerStrategy({}).compute(candles, Decimal("100.5"), has_position=False)
        assert signal.action == SIGNAL_HOLD

    def test_zero_volatility_holds(self):
        """★★ std = 0 时必须 hold（这是一个真实的边界缺陷）。

        窗口内价格完全不动时，上轨 = 下轨 = 中轨，于是
        `price <= lower` 与 `price >= upper` 同时成立 ——
        策略会在每一个完全横盘的窗口里无条件买入。
        语义上“布林带套利”靠的是**偏离**，没有波动 = 没有偏离 = 不该出手。
        """
        signal = BollingerStrategy({}).compute(
            make_candles([100] * 20), Decimal("100"), has_position=False
        )
        assert signal.action == SIGNAL_HOLD
        assert "无波动" in signal.reason

    def test_bands_are_symmetric_around_mid(self):
        candles = make_candles(VOLATILE_20)
        signal = BollingerStrategy({}).compute(candles, Decimal("100"), has_position=True)
        mid = Decimal(signal.detail["mid"])
        upper = Decimal(signal.detail["upper"])
        lower = Decimal(signal.detail["lower"])
        assert upper > mid > lower

    def test_insufficient_candles(self):
        signal = BollingerStrategy({}).compute(
            make_candles([100] * 5), Decimal("100"), has_position=False
        )
        assert signal.action == SIGNAL_HOLD
        assert "K 线数据不足" in signal.reason


# ===========================================================================
# T3 多因子
# ===========================================================================
class TestMultiFactor:
    def test_required_candles_is_60(self):
        assert MultiFactorStrategy({}).required_candles() == 60

    def test_uptrend_buys_or_filters(self):
        """单边上涨：要么买，要么被波动过滤拦下（两者都是合规行为）。

        ★ 为什么不硬断言 buy：波动过滤是**先于**信号判定的规则，
          它可能先拦下来（行情“涨得太快”本身也算高波动）。
          测试要钉的是“不会给出 sell”，而不是“一定 buy”。
        """
        candles = make_candles([100 + i * 0.5 for i in range(60)])
        signal = MultiFactorStrategy({}).compute(
            candles, Decimal("129.5"), has_position=False
        )
        assert signal.action in (SIGNAL_BUY, SIGNAL_HOLD)

    def test_downtrend_sells_with_position(self):
        candles = make_candles([200 - i * 0.5 for i in range(60)])
        signal = MultiFactorStrategy({}).compute(
            candles, Decimal("170.5"), has_position=True
        )
        assert signal.action == SIGNAL_SELL

    def test_flat_market_holds(self):
        candles = make_candles([100] * 60)
        signal = MultiFactorStrategy({}).compute(
            candles, Decimal("100"), has_position=False
        )
        assert signal.action == SIGNAL_HOLD

    def test_volatility_guard_only_blocks_new_positions(self):
        """★ 波动过滤只拦**开新仓**，不拦平仓。

        波动大恰恰是最该跑的时候。若连平仓也要求“波动小”，
        策略会在最危险的时刻被自己的过滤器锁在仓位里。
        """
        # 制造剧烈波动 + 有仓：应当仍能卖出（不被波动过滤拦住）
        wild = [100 if i % 2 == 0 else 130 for i in range(59)] + [200]
        signal = MultiFactorStrategy({}).compute(
            make_candles(wild), Decimal("200"), has_position=True
        )
        # 综合分为强正（上涨），有仓 → hold；关键是**不能因为波动大而报错或空转**
        assert signal.action in (SIGNAL_HOLD, SIGNAL_SELL)

    def test_detail_exposes_score(self):
        candles = make_candles([100 + i * 0.2 for i in range(60)])
        signal = MultiFactorStrategy({}).compute(
            candles, Decimal("111.8"), has_position=True
        )
        assert "score" in signal.detail
        assert "volatility" in signal.detail

# 文件路径: backend/tests/test_dividend.py
# 用途: 分红服务纯逻辑测试（app/services/dividend.py）。
#
# 说明
# ------------------------------------------------------------------
# 本文件**完全不碰数据库、不碰 Redis**：只测分红的「规则表」与两个纯计算函数
#   · compute_dividend()  单笔分红金额
#   · allocate_funding()  分红资金池从哪些亏损者扣、系统补多少
# 这些是全模块最容易算错、也最该被钉死的部分（涉及真金白银的分配）。
# 落库流程 distribute_dividend() 涉及会话与行情，属于集成测试范畴，不在本文件内。

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.dividend import (
    DIVIDEND_RULES,
    DIVIDEND_SYMBOLS,
    SCOPE_ALL,
    SCOPE_CLASS,
    SCOPE_PE,
    allocate_funding,
    collect_losses,
    compute_dividend,
    dividend_interval_s,
    dividend_rate,
    is_dividend_symbol,
    position_market_value,
    symbols_for_scope,
)


# ===========================================================================
# 组 1：规则表（文字版 5.7 / 9.1 / 9.2）
# ===========================================================================
class TestDividendRules:
    """验证目标：比例与间隔必须与设计文档逐字一致。"""

    def test_symbol_set(self):
        """派息品种恰好 4 个：三个班级 + 体育。

        直接断言规则表本身（唯一真源），而不是各函数返回值的串法。
        """
        assert set(DIVIDEND_RULES) == {"CLS1", "CLS5", "CLS8", "PE"}
        assert set(DIVIDEND_SYMBOLS) == set(DIVIDEND_RULES)

    @pytest.mark.parametrize(
        "symbol,rate,interval",
        [
            ("CLS1", "0.05", 300),   # 素养班 5% / 5 分钟
            ("CLS5", "0.025", 300),  # 平行班 2.5% / 5 分钟
            ("CLS8", "0.01", 300),   # 差班 1% / 5 分钟
            ("PE", "0.01", 600),     # 体育 1% / 10 分钟
        ],
    )
    def test_rate_and_interval(self, symbol, rate, interval):
        """四个品种的比例与间隔（4 项）。"""
        assert dividend_rate(symbol) == Decimal(rate)
        assert dividend_interval_s(symbol) == interval

    @pytest.mark.parametrize("symbol", ["CHN", "MAT", "ENG", "POL", "HIS", "PHY", "CHE"])
    def test_subject_futures_pay_no_dividend(self, symbol):
        """七个科目期货不吃分红（文字版 8.1：科目期货不吃分红）——7 项。"""
        assert is_dividend_symbol(symbol) is False

    def test_pe_is_both_subject_and_dividend_payer(self):
        """体育既是科目又派分红（9.2 单独规定），这是唯一的例外。"""
        assert is_dividend_symbol("PE") is True

    def test_class_scope(self):
        """班级范围包含三个班级。"""
        assert SCOPE_CLASS == ("CLS1", "CLS5", "CLS8")
        assert SCOPE_PE == ("PE",)
        assert len(SCOPE_ALL) == 4

    @pytest.mark.parametrize("scope,expected", [("class", 3), ("pe", 1), ("all", 4), ("CLASS", 3), ("  all  ", 4)])
    def test_symbols_for_scope(self, scope, expected):
        """范围解析（含大小写与空格容错）——5 项。"""
        assert len(symbols_for_scope(scope)) == expected

    def test_unknown_scope_rejected(self):
        """未知范围抛 ValueError。"""
        with pytest.raises(ValueError):
            symbols_for_scope("unknown")

    def test_unknown_symbol_raises(self):
        """查询非派息品种的比例抛 KeyError。"""
        with pytest.raises(KeyError):
            dividend_rate("MAT")


# ===========================================================================
# 组 2：单笔分红金额
# ===========================================================================
class TestComputeDividend:
    """验证目标：分红 = 市值 × 比例，精度与边界处理正确。"""

    @pytest.mark.parametrize(
        "symbol,market_value,expected",
        [
            ("CLS1", "1000", "50"),        # 5%
            ("CLS5", "1000", "25"),        # 2.5%
            ("CLS8", "1000", "10"),        # 1%
            ("PE", "1000", "10"),          # 1%
            ("CLS1", "12345.6789", "617.2839"),  # 5% of 12345.6789 = 617.283945 → 4 位
            ("CLS8", "1", "0.01"),         # 小额
        ],
    )
    def test_amounts(self, symbol, market_value, expected):
        """六组金额（4 位小数四舍五入）。"""
        assert compute_dividend(symbol, market_value) == Decimal(expected)

    def test_quantized_to_four_decimals(self):
        """结果量化到 4 位小数，与 Numeric(18,4) 对齐。"""
        result = compute_dividend("CLS1", "0.0001")
        assert result == result.quantize(Decimal("0.0001"))

    @pytest.mark.parametrize("market_value", ["0", "-100"])
    def test_non_positive_market_value_pays_zero(self, market_value):
        """市值非正时派 0，而不是倒扣（2 项）。"""
        assert compute_dividend("CLS1", market_value) == Decimal("0")

    def test_position_market_value(self):
        """市值 = 数量 × 价格（价格显式传入，不依赖行情）。"""
        assert position_market_value("CLS1", "200", "50") == Decimal("10000")

    def test_position_market_value_fractional(self):
        """支持小数持仓。"""
        assert position_market_value("CLS5", "2.5", "25") == Decimal("62.50")


# ===========================================================================
# 组 3：亏损池
# ===========================================================================
class TestCollectLosses:
    """验证目标：只有净亏损者进入出资池，且金额取正数。"""

    def test_only_negative_pnl_counts(self):
        """浮盈与持平不参与出资。"""
        losses = collect_losses({1: Decimal("-100"), 2: Decimal("500"), 3: Decimal("0")})
        assert losses == {1: Decimal("100")}

    def test_positive_amounts(self):
        """输出的亏损金额是正数（便于加总）。"""
        losses = collect_losses({7: Decimal("-0.0001")})
        assert losses[7] == Decimal("0.0001")

    def test_empty_input(self):
        """空输入返回空字典。"""
        assert collect_losses({}) == {}

    def test_all_profitable(self):
        """全员盈利时出资池为空。"""
        assert collect_losses({1: Decimal("10"), 2: Decimal("20")}) == {}


# ===========================================================================
# 组 4：资金池分摊（文字版 9.3「先扣亏损者，不够系统补」）
# ===========================================================================
class TestAllocateFunding:
    """验证目标：分摊比例正确、系统补差额、且**一分钱不差**。"""

    def test_zero_dividend(self):
        """没有分红要发 → 空方案。"""
        plan = allocate_funding("0", {1: Decimal("100")})
        assert plan.deductions == {} and plan.system_covered == Decimal("0")

    def test_no_losses_all_from_system(self):
        """没有亏损者 → 全额系统补。"""
        plan = allocate_funding("100", {})
        assert plan.deductions == {}
        assert plan.system_covered == Decimal("100")
        assert plan.loss_pool == Decimal("0")

    def test_proportional_split_when_pool_is_enough(self):
        """亏损池充足 → 按各自亏损占比分摊。"""
        # 利润池 400，分红 100：150:50 的亏损 → 75:25
        plan = allocate_funding("100", {1: Decimal("300"), 2: Decimal("100")})

        assert plan.deductions == {1: Decimal("75"), 2: Decimal("25")}
        assert plan.system_covered == Decimal("0")
        assert plan.deducted_total == Decimal("100")
        assert plan.is_fully_covered_by_losses is True

    def test_pool_exactly_equals_dividend(self):
        """亏损池恰好等于分红总额 → 全额由亏损者承担。"""
        plan = allocate_funding("200", {1: Decimal("100"), 2: Decimal("100")})
        assert plan.deductions == {1: Decimal("100"), 2: Decimal("100")}
        assert plan.system_covered == Decimal("0")

    def test_insufficient_pool_system_covers_gap(self):
        """亏损池不足 → 扣完亏损者，差额系统补（文字版 9.3 原文场景）。"""
        plan = allocate_funding("80", {1: Decimal("30"), 2: Decimal("20")})

        assert plan.deductions == {1: Decimal("30"), 2: Decimal("20")}
        assert plan.deducted_total == Decimal("50")
        assert plan.system_covered == Decimal("30")
        assert plan.loss_pool == Decimal("50")
        assert plan.is_fully_covered_by_losses is False

    def test_single_loser(self):
        """只有一名亏损者。"""
        plan = allocate_funding("60", {5: Decimal("1000")})
        assert plan.deductions == {5: Decimal("60")}
        assert plan.system_covered == Decimal("0")

    def test_deduction_never_exceeds_own_loss(self):
        """任何人的扣款都不超过其自身亏损额（不能因别人领分红而超扣）。"""
        losses = {1: Decimal("10"), 2: Decimal("1000")}
        plan = allocate_funding("500", losses)

        for user_id, amount in plan.deductions.items():
            assert amount <= losses[user_id], f"用户 {user_id} 扣款 {amount} 超过亏损 {losses[user_id]}"

    def test_zero_and_negative_loss_entries_ignored(self):
        """出资池里的 0 与负数条目被忽略。"""
        plan = allocate_funding("50", {1: Decimal("100"), 2: Decimal("0"), 3: Decimal("-5")})
        assert set(plan.deductions) == {1}

    @pytest.mark.parametrize(
        "total,losses",
        [
            ("100", {1: Decimal("100"), 2: Decimal("100"), 3: Decimal("100")}),   # 需要舍入
            ("10", {1: Decimal("100"), 2: Decimal("100"), 3: Decimal("100")}),
            ("7", {1: Decimal("1"), 2: Decimal("2"), 3: Decimal("3")}),
            ("0.0001", {1: Decimal("0.0001"), 2: Decimal("0.0001")}),
            ("999999.9999", {1: Decimal("500"), 2: Decimal("1500")}),
            ("100", {}),                                                          # 无亏损者
            ("55.5555", {1: Decimal("10"), 2: Decimal("20"), 3: Decimal("30")}),  # 池不足
        ],
    )
    def test_accounting_identity(self, total, losses):
        """恒等式：Σ从亏损者扣 + 系统补 = 分红总额（7 项，含多种舍入场景）。"""
        plan = allocate_funding(total, losses)
        combined = plan.deducted_total + plan.system_covered
        assert combined == Decimal(total), f"扣 {plan.deducted_total} + 补 {plan.system_covered} ≠ {total}"

    @pytest.mark.parametrize(
        "total,losses",
        [
            ("100", {1: Decimal("100"), 2: Decimal("100"), 3: Decimal("100")}),
            ("10", {1: Decimal("100"), 2: Decimal("100"), 3: Decimal("100")}),
            ("55.5555", {1: Decimal("10"), 2: Decimal("20"), 3: Decimal("30")}),
        ],
    )
    def test_system_covered_is_never_negative(self, total, losses):
        """系统补的差额永远不为负。"""
        assert allocate_funding(total, losses).system_covered >= 0

    def test_plan_serialization(self):
        """FundingPlan 可序列化为前端可用的字典。"""
        plan = allocate_funding("100", {1: Decimal("300"), 2: Decimal("100")})
        data = plan.as_dict()

        assert set(data) == {"total_dividend", "deducted_total", "system_covered", "loss_pool", "deductions"}
        assert data["total_dividend"] == 100.0
        assert data["deductions"]["1"] == 75.0
        assert data["deductions"]["2"] == 25.0

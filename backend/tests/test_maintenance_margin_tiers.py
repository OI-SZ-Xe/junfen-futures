# 文件路径: backend/tests/test_maintenance_margin_tiers.py
# 用途: 维持保证金率（爆仓线）**按杠杆分档**的测试。
#
# 本轮改了什么
# ------------------------------------------------------------------
# 改制前：全系统一条固定的爆仓线 = 0.5%。
#   问题：0.5% 是**为高杠杆设计的**门槛。1 倍杠杆下玩家花掉 99.5% 的钱、
#   只剩 0.5% 现金，价格微跌 0.5% 就爆仓 —— 而 1 倍本身并不激进。
# 改制后（用户拍板**方案 A：低杠杆更宽松**）：门槛按**开仓时的杠杆**分档，
# 并**锁定在持仓上**：
#   1~10   倍 → 0.10%
#   11~100 倍 → 0.25%
#   101~1000 倍 → 0.50%
#
# ★★ 方向一定要搞清楚（这是最容易做反的地方）
#   强平条件是 `ratio ≤ 门槛`，而 ratio = (可用资金 + 浮盈) ÷ 占用保证金。
#   所以 **门槛越低 → 触发越晚 → 越宽松**。
#     旧：1 倍 0.5%  → 1 倍最多可占用 99.4925% 的资金
#     新：1 倍 0.10% → 1 倍最多可占用 **99.8999%** 的资金（真的放宽了）
#   若把低杠杆档设成 1.00%（方案 B），1 倍最多只能用 99.0001% —— 那是**更严**。
#   本文件同时断言了「低杠杆档 < 高杠杆档」这条方向性约束。
#
# 本文件覆盖七类断言
# ------------------------------------------------------------------
#   组 1  分档函数本身：边界（10 / 11 / 100 / 101）、0 归一、脏数据兜底、单调性
#   组 2  ★ “门槛该拦/该放”的边界用例（每个档位一对：略低于门槛 → 拦；略高于 → 放）
#   组 3  预检拦截（place_order）：门槛用的是**本笔杠杆**的那一条，且文案是“占用资金”口径
#   组 4  ★ 「已有持仓不因新规则变化」：旧持仓（NULL / 已锁定）的门槛不被新规则改写
#   组 5  ★ 强平的逐笔判定：不同门槛混在一起时，只平被击穿的那笔（不连带）
#   组 6  两条建仓路径都必须锁定门槛（漏一个就会“下单时说安全、下个 tick 被爆”）
#   组 7  配置自检
#
# 价格通过 position.set_current_price() 注入，绕开行情模块，断言值可手算。

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.core.exceptions import ErrorCode, LiquidationImminentError
from app.models.base import PositionSide, PositionStatus, UserRole
from app.models.position import Position
from app.models.user import User
from app.services.liquidation import liquidate
from app.services.position import (
    ZERO_LEVERAGE_EFFECTIVE,
    calc_margin_ratio,
    is_liquidation_triggered,
    maintenance_margin,
    maintenance_margin_for_leverage,
    maintenance_margin_tier_table,
    money,
    position_maintenance_margin,
    positions_at_risk,
    set_current_price,
)
from app.services.trade import effective_leverage, place_order

settings = get_settings()

#: 三档门槛（与需求表逐项一致，写在这里用于断言配置没被改坏）
#: 方案 A：门槛越低 = 触发越晚 = 越宽松。
LOW_RATE = Decimal("0.001")    # 1~10 倍
MID_RATE = Decimal("0.0025")   # 11~100 倍
HIGH_RATE = Decimal("0.005")   # 101~1000 倍（与改制前的旧口径一致）


# ===========================================================================
# 夹具与工具
# ===========================================================================
@pytest_asyncio.fixture
async def user(session):
    """初始资金 100000 的普通玩家。"""
    player = User(username="tiertester", role=UserRole.PLAYER, balance=Decimal("100000"))
    session.add(player)
    await session.flush()
    return player


def make_position(
    *,
    leverage: int = 1,
    margin: str = "1000",
    entry_price: str = "8.00",
    quantity: str = "125",
    maintenance_margin_rate: str | None = None,
    user_id: int | None = None,
) -> Position:
    """构造**不落库**的持仓；maintenance_margin_rate=None 表示改制前的旧持仓。"""
    return Position(
        user_id=user_id,
        channel_id=None,
        symbol="MAT",
        side=PositionSide.LONG,
        quantity=Decimal(quantity),
        entry_price=Decimal(entry_price),
        leverage=leverage,
        margin=Decimal(margin),
        maintenance_margin_rate=(
            Decimal(maintenance_margin_rate) if maintenance_margin_rate is not None else None
        ),
        status=PositionStatus.OPEN,
    )


# ===========================================================================
# 组 1：分档函数本身
# ===========================================================================
class TestTierFunction:
    """验证目标：分档表、边界含端点、0 归一、脏数据兜底、方向性。"""

    @pytest.mark.parametrize(
        "leverage,expected",
        [
            # ---- 低杠杆档（1~10，含两端）----
            (0, LOW_RATE),      # 0 = 不加杠杆 → 归一到 1 倍
            (1, LOW_RATE),
            (5, LOW_RATE),
            (10, LOW_RATE),     # ★ 边界：10 用 0.10%（低档）
            # ---- 中杠杆档（11~100，含两端）----
            (11, MID_RATE),     # ★ 边界：11 用 0.25%（中档）
            (50, MID_RATE),
            (100, MID_RATE),    # ★ 边界：100 用 0.25%
            # ---- 高杠杆档（101~1000）----
            (101, HIGH_RATE),   # ★ 边界：101 用 0.50%
            (500, HIGH_RATE),
            (1000, HIGH_RATE),
            # ---- 超出上限：归到最宽松档（仅不得抛错的兜底）----
            (5000, HIGH_RATE),
        ],
    )
    def test_leverage_to_rate(self, leverage: int, expected: Decimal):
        assert maintenance_margin_for_leverage(leverage) == expected

    def test_zero_leverage_uses_effective_one(self):
        """0 归一到 1 倍 —— 必须与保证金计算用的是**同一个** effective_leverage。"""
        assert effective_leverage(0) == ZERO_LEVERAGE_EFFECTIVE == 1
        assert maintenance_margin_for_leverage(0) == maintenance_margin_for_leverage(1)

    def test_dirty_value_does_not_raise(self):
        """脏数据（None / 非数字字符串 / 超大指数）不得把行情巡检拖崩。

        ★ 返回值必须是合法档位之一，而不是抛异常：
          本函数在 tick 巡检的热路径上被调用（每 500ms、每个用户每笔持仓），
          一次异常就会让整个巡检用户被跳过（日志里只留下“巡检失败”）。
        """
        allowed = {LOW_RATE, MID_RATE, HIGH_RATE}
        for dirty in (None, "abc", "1e999"):
            assert maintenance_margin_for_leverage(dirty) in allowed

    def test_tier_table_shape(self):
        """下发给前端的档位表：低 → 高、无空洞、最后一档 max_leverage=None。"""
        table = maintenance_margin_tier_table()
        assert [row["min_leverage"] for row in table] == [1, 11, 101]
        assert [row["max_leverage"] for row in table] == [10, 100, None]
        assert [row["rate"] for row in table] == [0.001, 0.0025, 0.005]

    def test_tiers_are_monotonic_non_decreasing(self):
        """★ 门槛必须随杠杆升高而**单调不降**（方案 A：低杠杆更宽松）。

        ★ 方向不能搞反：判定是 `ratio ≤ 门槛`，所以
          门槛越低 → 触发越晚 → 越宽松。
          低杠杆档的值若**大于**高杠杆档（例如低 1.00% / 高 0.50%），
          得到的是“低杠杆更严”—— 那是被否掉的方案 B；而写反是**静默的**：
          系统不会报错，只是低杠杆玩家被莫名其妙地提前爆掉。
          这里直接断言配置关系，而不只看几个采样点。
        """
        rates = [maintenance_margin_for_leverage(x) for x in (1, 10, 11, 100, 101, 1000)]
        assert all(earlier <= later for earlier, later in zip(rates, rates[1:])), rates
        # 低杠杆档必须**严格更宽松**（否则就失去了本轮改制的意义）
        assert maintenance_margin_for_leverage(1) < maintenance_margin_for_leverage(1000)

    def test_high_tier_equals_legacy_constant(self):
        """高杠杆档 = 旧口径 maintenance_margin()（0.5%）—— 向后兼容的锚点。"""
        assert maintenance_margin_for_leverage(1000) == maintenance_margin()
        assert float(settings.MAINTENANCE_MARGIN) == float(HIGH_RATE)

    def test_low_leverage_allows_nearly_full_allocation(self):
        """★ 本轮改制的**收益**：1 倍杠杆下可用资金几乎可以全花掉。

        推导（单笔、1 倍、费率 r=0.0001、门槛 t）：`ratio = (1 − u(1+r))/u ≤ t`
        ⟺ `u ≥ 1/(1+r+t)`。t=0.001 时 u ≥ 99.8999%（旧 t=0.005 时是 99.4925%）。
        这里断言 99.5% 与 99.8% 都**不再**被判为“开完就在门槛以下”。
        """
        for usage in ("0.995", "0.998"):
            ratio = (Decimal(1) - Decimal(usage) * Decimal("1.0001")) / Decimal(usage)
            assert ratio > LOW_RATE, f"占用 {usage} 时 ratio={ratio}"


# ===========================================================================
# 组 2：★ 门槛“该拦 / 该放”的边界用例
# ===========================================================================
class TestRequiredThresholdCases:
    """验证目标：门槛恰好在档位值上生效（ratio 与门槛同量纲，直接比）。

    ★ 本轮方案 A 把门槛下调了（低档 1.00% → **0.10%**；中档 0.75% → **0.25%**），
      因此下面每对用例的**采样值也跟着下移到新门槛两侧** ——
      断言意图完全没变：**门槛左右各取一个点，结论必须相反**。
      （若继续用旧值 0.9%/1.1%，在新门槛下会“两个都放行”，测试就失去鉴别力了。）
    """

    @staticmethod
    def _at_risk(ratio: str, leverage: int) -> bool:
        """按「该杠杆的门槛」判定 ratio 是否已被击穿。"""
        return Decimal(ratio) <= maintenance_margin_for_leverage(leverage)

    # ---- 1 倍（门槛 0.10%）----
    def test_low_leverage_just_below_threshold_is_blocked(self):
        assert self._at_risk("0.0009", 1) is True    # 0.09% ≤ 0.10% → 拦

    def test_low_leverage_just_above_threshold_passes(self):
        assert self._at_risk("0.0011", 1) is False   # 0.11% > 0.10% → 放行

    # ---- 50 倍（门槛 0.25%）----
    def test_mid_leverage_just_below_threshold_is_blocked(self):
        assert self._at_risk("0.0024", 50) is True   # 0.24% ≤ 0.25% → 拦

    def test_mid_leverage_just_above_threshold_passes(self):
        assert self._at_risk("0.0026", 50) is False  # 0.26% > 0.25% → 放行

    # ---- 500 倍（门槛 0.50%）----
    def test_high_leverage_just_below_threshold_is_blocked(self):
        assert self._at_risk("0.0049", 500) is True   # 0.49% ≤ 0.50% → 拦

    def test_high_leverage_just_above_threshold_passes(self):
        assert self._at_risk("0.0051", 500) is False  # 0.51% > 0.50% → 放行

    def test_same_ratio_different_leverage_different_verdict(self):
        """★ 同一 ratio（0.30%）在三档下结论不同 —— 分档生效的直接证据。

        0.30% 夹在低档 0.10% 与高档 0.50% 之间：
          · 1 倍（门槛 0.10%）→ 0.30% > 0.10% → 安全
          · 50 倍（门槛 0.25%）→ 0.30% > 0.25% → 安全
          · 500 倍（门槛 0.50%）→ 0.30% ≤ 0.50% → **被击穿**
        即：**同样的账户状态，杠杆越高风险越大** —— 这正是分档想表达的语义。
        """
        ratio = Decimal("0.003")
        blocked_low = ratio <= maintenance_margin_for_leverage(1)
        blocked_mid = ratio <= maintenance_margin_for_leverage(50)
        blocked_high = ratio <= maintenance_margin_for_leverage(500)
        assert blocked_low is False
        assert blocked_mid is False
        assert blocked_high is True

    def test_boundary_leverage_10_vs_11(self):
        """边界：10 用 0.10%（低档）；11 用 0.25%（中档）。"""
        assert maintenance_margin_for_leverage(10) == LOW_RATE
        assert maintenance_margin_for_leverage(11) == MID_RATE
        # 0.20% 在 10 倍下放行（>0.10%），在 11 倍下被拦（≤0.25%）
        assert (Decimal("0.002") <= maintenance_margin_for_leverage(10)) is False
        assert (Decimal("0.002") <= maintenance_margin_for_leverage(11)) is True


# ===========================================================================
# 组 3：预检拦截（端到端：真的调 place_order）
# ===========================================================================
class TestPreCheckUsesOwnTier:
    """验证目标：预检用的门槛是**本笔杠杆**的那一条，且文案是“占用资金”口径。

    ★ 关于用例里的“占用比例”是怎么选的（很容易写出一个“先被资金校验拦掉”的假用例）：
      高杠杆下**手续费本身**就吃掉不少缓冲（fee = 保证金 × 杠杆 × 0.0001）：
        1 倍 → fee = 保证金的 0.01%
        50 倍 → fee = 保证金的 0.5%
        500 倍 → fee = 保证金的 5%
      所以要“资金够（required ≤ 余额）但开仓后已低于门槛”，
      保证金占余额的比例必须落在一个**很窄的窗口**里：
        1 倍（门槛 0.10%）：99.89% ~ 99.99%  → 取 99.95%
        50 倍（门槛 0.25%）：99.26% ~ 99.50% → 取 99.35%
        500 倍（门槛 0.50%）：94.79% ~ 95.24% → 取 95.0%
      低于窗口下界 → 会先抛 InsufficientMarginError（测不到预检）；
      高于窗口上界 → 直接下单成功（同样测不到）。
      ⚠️ 方案 A 把门槛下调后，**这个窗口整体上移**（更靠满仓）——
        旧的 99.0% / 99.5% 采样值已不再落在窗口内，因此随本轮同步调整。
    """

    @staticmethod
    def _quantity_for_margin(price: str, leverage: int, margin_target: Decimal) -> Decimal:
        """反推“保证金恰为目标”所需手数（与真实下单同一条公式）。"""
        eff = leverage if leverage > 0 else ZERO_LEVERAGE_EFFECTIVE
        return money(margin_target * eff / Decimal(price))

    @staticmethod
    def _margin_for_usage(balance: Decimal, usage: str) -> Decimal:
        """按“保证金占余额的比例”算保证金目标（量化到 4 位，与入库一致）。"""
        return money(balance * Decimal(usage))

    async def test_low_leverage_near_full_usage_is_blocked_by_own_threshold(
        self, session, user
    ):
        """★ 1 倍杠杆 + 占用 99.95% 资金 → 被拦（门槛 0.10%）。

        边界：单笔 1 倍下 blocked ⟺ u ≥ 1/(1+0.0001+0.001) = 99.8901%。
        """
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.9995")
        quantity = self._quantity_for_margin("8.10", 1, margin)

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 1)

        detail = excinfo.value.detail
        assert detail is not None
        assert excinfo.value.code == ErrorCode.LIQUIDATION_IMMINENT
        # 门槛必须是低杠杆档（0.10%），而不是全局 0.5%
        assert Decimal(str(detail["maintenance_margin"])) == LOW_RATE
        # 新口径数字：占用比例 ≈ 99.95%
        assert detail["used_ratio"] is not None
        assert float(detail["used_ratio"]) == pytest.approx(0.9995, abs=0.0005)
        # 杠杆归一后是 1
        assert detail["leverage"] == 1
        # 文案以“占用资金”为主线
        message = str(excinfo.value)
        assert "占用" in message and "可用资金" in message
        assert "风险极高" in message

    async def test_low_leverage_a_bit_less_usage_passes(self, session, user):
        """★ 1 倍杠杆 + 占用 99.5% 资金 → **放行**（门槛 0.10%）。

        ★ 这条正是本轮改制的目的：旧规则（0.5%）下 99.5% 占用**会被拦**
          （阈值 99.4925%）；新规则下放行 —— 用同一个数字证明“低杠杆真的更宽松”。
        """
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.995")
        quantity = self._quantity_for_margin("8.10", 1, margin)
        result = await place_order(session, user, "MAT", "buy", quantity, 1)
        # ⚠️ `OrderResult` 上**没有** `symbol` 字段（它的字段是 order/trade/position/price/…，
        #    symbol 只在 `as_dict()` 里现拼）。旧写法 `result.symbol` 会抛 AttributeError。
        assert result.order.symbol == "MAT"
        assert result.position is not None
        # 落库的持仓必须带上锁定的低杠杆门槛
        assert result.position.maintenance_margin_rate == LOW_RATE

    async def test_fifty_leverage_threshold_is_mid_tier(self, session, user):
        """★ 50 倍：门槛必须是中档 0.25%（不是 0.5% 也不是 0.10%）。"""
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.9935")
        quantity = self._quantity_for_margin("8.10", 50, margin)

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 50)

        detail = excinfo.value.detail
        assert Decimal(str(detail["maintenance_margin"])) == MID_RATE
        assert detail["leverage"] == 50

    async def test_high_leverage_still_uses_half_percent(self, session, user):
        """★ 500 倍：门槛仍是 0.50%（高杠杆档不因本轮改动而放宽）。"""
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.95")
        quantity = self._quantity_for_margin("8.10", 500, margin)

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 500)

        detail = excinfo.value.detail
        assert Decimal(str(detail["maintenance_margin"])) == HIGH_RATE

    async def test_fifty_leverage_lower_usage_passes(self, session, user):
        """★ 50 倍 + 占用 95% 资金（ratio ≈ 4.76% > 0.25%）→ 放行。"""
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.95")
        quantity = self._quantity_for_margin("8.10", 50, margin)
        result = await place_order(session, user, "MAT", "buy", quantity, 50)
        assert result.position is not None
        assert result.position.maintenance_margin_rate == MID_RATE

    async def test_high_leverage_lower_usage_passes(self, session, user):
        """★ 500 倍 + 占用 90% 资金（ratio ≈ 6.11% > 0.50%）→ 放行。"""
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.90")
        quantity = self._quantity_for_margin("8.10", 500, margin)
        result = await place_order(session, user, "MAT", "buy", quantity, 500)
        assert result.position is not None
        assert result.position.maintenance_margin_rate == HIGH_RATE

    async def test_suggested_quantity_is_verified_against_own_threshold(self, session, user):
        """建议手数必须按**本笔门槛**复核：用它开仓不得再被拦。

        ⚠️ 这里防的是一类真实错误：门槛分档后若仍用全局 0.5% 估算，
           1 倍杠杆算出的“安全手数”会高于/低于真实安全线，建议值本身仍会被拦 ——
           比不给建议更糟。
        """
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.9995")
        quantity = self._quantity_for_margin("8.10", 1, margin)

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 1)

        suggested = excinfo.value.detail["max_quantity"]
        assert suggested is not None and suggested >= 1

        # 用建议手数真下单，必须成功（同一个 user，之前那笔被拦、未扣钱）
        result = await place_order(session, user, "MAT", "buy", Decimal(str(suggested)), 1)
        assert result.position is not None and result.position.id is not None

    async def test_detail_keeps_legacy_keys(self, session, user):
        """向后兼容：旧前端读的 detail 键必须仍在（否则会显示 undefined）。"""
        set_current_price("MAT", "8.10")
        margin = self._margin_for_usage(Decimal("100000"), "0.9995")
        quantity = self._quantity_for_margin("8.10", 1, margin)
        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 1)
        detail = excinfo.value.detail
        assert detail is not None
        for key in ("margin_ratio_after", "maintenance_margin", "max_quantity"):
            assert key in detail
        # 只有 ratio ≤ 门槛 才会被拦（证明拦得对，而不是误拦）
        assert Decimal(str(detail["margin_ratio_after"])) <= Decimal(
            str(detail["maintenance_margin"])
        )


# ===========================================================================
# 组 4：★「已有持仓不因新规则变化」
# ===========================================================================
class TestExistingPositionsKeepTheirThreshold:
    """验证目标：改规则不得回头改写已持仓玩家的爆仓线。"""

    def test_legacy_position_falls_back_to_old_rule(self):
        """改制前的旧持仓（列为 NULL）→ 按旧规则 0.5%，而不是新的 0.10%。"""
        legacy = make_position(leverage=1, maintenance_margin_rate=None)
        assert position_maintenance_margin(legacy) == HIGH_RATE  # 0.005 = 旧规则

    def test_locked_rate_wins_over_leverage(self):
        """已锁定的门槛优先 —— 即便“按杠杆算”会是别的值。

        ★ 这是改制两次的安全阀：本轮把低杠杆从 1.00% 又调到 0.10% 之后，
          上一轮锁定 1.00% 的持仓**不会**因此被改动（它的爆仓线就是 1.00%）。
        """
        locked_low = make_position(leverage=1, maintenance_margin_rate="0.01")
        assert position_maintenance_margin(locked_low) == Decimal("0.01")
        # 构造一个“杠杆与锁定值不匹配”的持仓（例如规则改过之后），仍以锁定值为准
        mismatched = make_position(leverage=500, maintenance_margin_rate="0.02")
        assert position_maintenance_margin(mismatched) == Decimal("0.02")

    def test_legacy_position_not_suddenly_liquidated_by_new_rule(self):
        """★ 核心保护：ratio = 0.3% 的旧持仓（杠杆 1，锁定=NULL）。

        旧规则：0.3% ≤ 0.5% → 击穿；新规则：0.3% ≤ 0.10%？否 → 安全。
        两边结论不同 —— 本断言钉住的是「按**锁定的旧值**判定」。

        ⚠️ 必须显式设价（与 entry_price 相同 → 浮盈为 0）：
          价格镜像是**全局共享**的，不设价就会沿用上一个用例留下的价，
          ratio 被浮盈污染（本项目实测踩过：预期 0.003 实际 0.0155）。
        """
        set_current_price("MAT", "8.00")  # 与 entry_price 相同 → pnl = 0
        # ratio = 0.3%：可用(权益−保证金) = 3，保证金 = 1000
        legacy = make_position(leverage=1, margin="1000", maintenance_margin_rate=None)
        player = User(username=None, balance=Decimal("3"))
        assert calc_margin_ratio(player, [legacy]) == Decimal("0.003")
        # 旧门槛 0.5% → 0.3% 已被击穿（这是**旧规则**的结果，不能因为改制而改变）
        assert position_maintenance_margin(legacy) == Decimal("0.005")
        assert is_liquidation_triggered(player, [legacy]) is True

        # 对照：同样 ratio，但门槛锁定为**新低档 0.10%** 的持仓 → 不该爆
        fresh = make_position(leverage=1, margin="1000", maintenance_margin_rate="0.001")
        assert is_liquidation_triggered(player, [fresh]) is False

    def test_legacy_and_new_thresholds_differ_in_verdict(self):
        """★ 同一 ratio、两种锁定门槛 → 结论必须不同（这正是“锁定”存在的理由）。

        ratio = 0.3%：
          · 旧持仓（0.5%）→ 击穿
          · 新持仓（0.10%）→ 安全
        若哪天有人把 position_maintenance_margin 改成“按当前规则现算”，
        这条会立刻变红（两条都会变成同一个结论）。
        """
        set_current_price("MAT", "8.00")  # 确定性价格（避免沿用上一个用例的价）
        ratio_user = User(username=None, balance=Decimal("3"))
        legacy = make_position(leverage=1, margin="1000", maintenance_margin_rate="0.005")
        fresh = make_position(leverage=1, margin="1000", maintenance_margin_rate="0.001")
        assert is_liquidation_triggered(ratio_user, [legacy]) is True
        assert is_liquidation_triggered(ratio_user, [fresh]) is False


# ===========================================================================
# 组 5：★ 强平的逐笔判定（不同门槛混在一起）
# ===========================================================================
class TestPerPositionLiquidation:
    """验证目标：只平“自身门槛被击穿”的持仓，不连带平掉门槛更宽的持仓。"""

    async def test_only_breached_position_is_liquidated(self, session, user):
        """ratio = 0.6% 时：1 倍仓（0.10%）安全，500 倍仓（0.50%）被平。

        ★ 注意与上一版的方向对照：方案 A 之后**低杠杆门槛更低（更宽松）**，
          所以「被击穿的是高杠杆那笔」—— 这正是分档的预期语义。
        """
        wide = Position(  # 1 倍，门槛 0.10% → 0.6% 未击穿（安全）
            user_id=user.id, channel_id=None, symbol="MAT", side=PositionSide.LONG,
            quantity=Decimal("125"), entry_price=Decimal("8.00"), leverage=1,
            margin=Decimal("1000"), maintenance_margin_rate=LOW_RATE,
            status=PositionStatus.OPEN,
        )
        narrow = Position(  # 500 倍，门槛 0.50% → 0.6% 未击穿（安全）
            user_id=user.id, channel_id=None, symbol="ENG", side=PositionSide.LONG,
            quantity=Decimal("125"), entry_price=Decimal("8.00"), leverage=500,
            margin=Decimal("2"), maintenance_margin_rate=HIGH_RATE,
            status=PositionStatus.OPEN,
        )
        session.add_all([wide, narrow])
        await session.flush()

        # 把 ratio 调到 0.6%：两笔都安全 → 不应有任何人被平
        total_margin = wide.margin + narrow.margin  # 1002
        user.balance = money(total_margin * Decimal("0.006"))
        set_current_price("MAT", "8.00")
        set_current_price("ENG", "8.00")

        positions = [wide, narrow]
        ratio = calc_margin_ratio(user, positions)
        assert ratio == pytest.approx(Decimal("0.006"), abs=Decimal("0.00001")), ratio
        assert positions_at_risk(user, positions) == [], "两笔都安全，不该有待平持仓"

        # 再把 ratio 压到 0.4%：此时 500 倍那笔（0.50%）被击穿，1 倍那笔（0.10%）仍安全
        user.balance = money(total_margin * Decimal("0.004"))
        at_risk = positions_at_risk(user, positions)
        assert [p.symbol for p in at_risk] == ["ENG"], "只该把高杠杆那笔列为待平"

        result = await liquidate(session, user, positions)
        assert sorted(item.symbol for item in result.closed) == ["ENG"]
        assert wide.is_open is True, "低杠杆那笔必须保留（未被连带平掉）"

    async def test_all_legacy_positions_reduce_to_old_behaviour(self, session, user):
        """★ 退化性：全部是旧持仓（门槛 0.5%）时，行为与改制前一致。"""
        first = Position(
            user_id=user.id, channel_id=None, symbol="MAT", side=PositionSide.LONG,
            quantity=Decimal("125"), entry_price=Decimal("8.00"), leverage=100,
            margin=Decimal("1000"), maintenance_margin_rate=None,
            status=PositionStatus.OPEN,
        )
        second = Position(
            user_id=user.id, channel_id=None, symbol="ENG", side=PositionSide.LONG,
            quantity=Decimal("125"), entry_price=Decimal("8.00"), leverage=100,
            margin=Decimal("100"),
            status=PositionStatus.OPEN,
        )
        session.add_all([first, second])
        await session.flush()
        user.balance = money(Decimal("1100"))  # ratio = 1100/1100 = 100% → 安全
        set_current_price("MAT", "8.00")
        set_current_price("ENG", "8.00")

        positions = [first, second]
        assert positions_at_risk(user, positions) == []
        assert is_liquidation_triggered(user, positions) is False

        # ratio = 0.4% < 旧门槛 0.5% → 两笔都在门槛内（因为 ratio 是账户级的）
        user.balance = money(Decimal("1100") * Decimal("0.004"))
        assert len(positions_at_risk(user, positions)) == 2


# ===========================================================================
# 组 6：两条建仓路径都必须锁定门槛
# ===========================================================================
class TestBothOpenPathsLockTheRate:
    """验证目标：place_order 与 fill_limit_order 都要写 maintenance_margin_rate。

    ⚠️ 漏掉任何一条，都会出现「下单时按低门槛放行、持仓记为 NULL（旧 0.5%）」
       → 门槛对不上 → 下一个 tick 被立刻强平。这类缺陷**不报错**，只在玩家掉钱时显现。
    """

    async def test_market_order_locks_tier_rate(self, session, user):
        set_current_price("MAT", "8.10")
        result = await place_order(session, user, "MAT", "buy", Decimal("100"), 5)
        assert result.position.maintenance_margin_rate == LOW_RATE  # 5 倍 → 0.10%

    async def test_limit_order_locks_tier_rate(self, session, user):
        """限价单成交后同样带上锁定的门槛、且与市价单同口径。"""
        from app.services.trade import fill_limit_order

        set_current_price("MAT", "8.10")
        # 先挂单（不成交），再让它达价成交
        order_result = await place_order(
            session, user, "MAT", "buy", Decimal("100"), 50,
            order_type="limit", price="8.00",
        )
        order = order_result.order
        assert order is not None

        set_current_price("MAT", "8.00")
        filled = await fill_limit_order(session, user, order, fill_price=Decimal("8.00"))
        assert filled is not None
        assert filled.position.maintenance_margin_rate == MID_RATE  # 50 倍 → 0.25%


# ===========================================================================
# 组 7：配置自检（把“配置写反”变成启动期错误）
# ===========================================================================
class TestConfigGuard:
    def test_low_mid_high_ordering(self):
        """LOW ≤ MID ≤ 高杠杆值：门槛必须随杠杆升高而**不降**（低杠杆更宽松）。"""
        assert (
            settings.MAINTENANCE_MARGIN_LOW
            <= settings.MAINTENANCE_MARGIN_MID
            <= settings.MAINTENANCE_MARGIN
        )

    def test_boundaries_are_ordered(self):
        assert (
            settings.MAINTENANCE_MARGIN_LOW_MAX_LEVERAGE
            < settings.MAINTENANCE_MARGIN_MID_MAX_LEVERAGE
        )

    def test_tier_validation_rejects_reversed_direction(self):
        """★ 把方向写反（低杠杆门槛 > 高杠杆门槛）必须立刻报错。

        这是本模块最容易出错的配置：判定是 `ratio ≤ 门槛`，
        因此门槛越高越**严**。写反了系统不报错，只是低杠杆玩家被提前爆掉。
        """
        from app.services.position import _validate_tiers

        reversed_tiers = (
            (10, Decimal("0.01")),      # 低杠杆 1.00%（更严）
            (100, Decimal("0.0075")),
            (10**9, Decimal("0.005")),  # 高杠杆 0.50%（更松）
        )
        with pytest.raises(ValueError, match="单调不降"):
            _validate_tiers(reversed_tiers)

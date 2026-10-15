# 文件路径: backend/tests/test_trade.py
# 用途: 交易三件套（trade / position / liquidation）的单元测试。
#
# 测试策略
# ------------------------------------------------------------------
# 分两类：
#   1) 纯函数测试 —— 杠杆分级、数量校验、保证金/手续费/盈亏/保证金率公式。
#      不需要数据库，直接把公式结果钉死，公式改错了立刻红。
#   2) 异步流程测试 —— place_order / close_position / liquidate。
#      跑在内存 SQLite 上（见 conftest.py），完全不需要 PostgreSQL。
#
# 价格通过 position.set_current_price() 注入，绕开尚未实现的 market.py，
# 让每一条断言的预期值都能手算出来。

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.exceptions import (
    AppException,
    ErrorCode,
    InsufficientMarginError,
    InvalidPriceError,
    InvalidQuantityError,
    LeverageExceededError,
    LiquidationImminentError,
    PositionNotFoundError,
    SymbolNotFoundError,
)
from app.models.base import (
    LoanStatus,
    OrderStatus,
    PositionSide,
    PositionStatus,
    RooftopReason,
    UserRole,
)
from app.models.loan import Loan
from app.models.position import Position
from app.models.rooftop import RooftopRecord
from app.models.user import User
from app.services.liquidation import (
    AFTER_LIQUIDATION_LABELS,
    check_liquidation,
    handle_after_liquidation,
    liquidate,
    sort_by_loss_desc,
    trigger_rooftop,
)
from app.services.position import (
    MONEY_QUANT,
    account_equity,
    calc_margin_ratio,
    close_position,
    fee_rate,
    get_current_price,
    is_liquidation_triggered,
    maintenance_margin,
    maintenance_margin_for_leverage,
    margin_ratio,
    money,
    pnl_for_quantity,
    set_current_price,
    total_margin,
    total_unrealized_pnl,
    unrealized_pnl,
)
from app.services.trade import (
    MIN_LEVERAGE,
    compute_fee,
    compute_margin,
    effective_leverage,
    fill_limit_order,
    get_leverage_max,
    get_leverage_range,
    get_pure_capital,
    get_total_debt,
    place_order,
    validate_leverage,
    validate_quantity,
)


# ===========================================================================
# 夹具与工具
# ===========================================================================
@pytest_asyncio.fixture
async def user(session):
    """一个初始资金 100000 的普通玩家。"""
    player = User(
        username="tester",
        role=UserRole.PLAYER,
        balance=Decimal("100000"),
    )
    session.add(player)
    await session.flush()
    return player


def make_position(
    symbol: str = "MAT",
    side: str = "long",
    quantity: str = "100",
    entry_price: str = "8.00",
    leverage: int = 10,
    margin: str = "100",
    user_id: int | None = None,
) -> Position:
    """构造一个**不落库**的持仓对象，用于纯函数测试。"""
    return Position(
        user_id=user_id,
        channel_id=None,
        symbol=symbol,
        side=side,
        quantity=Decimal(quantity),
        entry_price=Decimal(entry_price),
        leverage=leverage,
        margin=Decimal(margin),
        status=PositionStatus.OPEN,
    )


# ===========================================================================
# 组 1：杠杆分级（文字版 6.1）
# ===========================================================================
class TestLeverageTiers:
    """验证目标：纯资金三档分级的边界值必须精确落在 100 / 500 / 1000。"""

    @pytest.mark.parametrize(
        "pure,expected",
        [
            ("0", 100),
            ("1", 100),
            ("99999", 100),
            ("100000", 500),
            ("499999", 500),
            ("500000", 1000),
            ("999999", 1000),
            ("10000000", 1000),
            ("-5000", 100),  # 负纯资金落到最低档，而不是报错
        ],
    )
    def test_leverage_max_boundaries(self, pure, expected):
        """9 组边界值（含门槛前后各一个）。"""
        assert get_leverage_max(Decimal(pure)) == expected, f"纯资金 {pure} 应为 {expected}"

    def test_leverage_range_starts_at_zero(self):
        """区间下限恒为 0（文字版：滑条范围是零到当前上限）。"""
        assert get_leverage_range(Decimal("0")) == (MIN_LEVERAGE, 100)
        assert get_leverage_range(Decimal("500000")) == (MIN_LEVERAGE, 1000)

    @pytest.mark.parametrize(
        "leverage,pure",
        [
            (101, "99999"),     # 超第 1 档（0~99999）上限 100
            (501, "100000"),    # 超第 2 档（100000~499999）上限 500
            (1000, "100000"),   # 超第 2 档上限
            (501, "499999"),    # 第 2 档上边界仍限 500
            (1001, "10000000"),  # 超绝对上限 1000
            (-1, "100000"),     # 低于绝对下限 0
        ],
    )
    def test_leverage_rejected(self, leverage, pure):
        """6 种越界情形必须拒绝。"""
        with pytest.raises(LeverageExceededError):
            validate_leverage(leverage, Decimal(pure))

    @pytest.mark.parametrize(
        "leverage,pure,expected",
        [
            (0, "100000", 0),
            (100, "100000", 100),
            (101, "100000", 101),   # 踏入第 2 档后 101 倍是允许的
            (500, "100000", 500),
            (1000, "500000", 1000),
        ],
    )
    def test_leverage_accepted(self, leverage, pure, expected):
        """5 种合法值必须通过并原样返回。"""
        assert validate_leverage(leverage, Decimal(pure)) == expected

    def test_leverage_non_numeric_rejected(self):
        """非整数杠杆拒绝。"""
        with pytest.raises(LeverageExceededError):
            validate_leverage("abc", Decimal("100000"))

    def test_zero_leverage_maps_to_one(self):
        """0 倍按「不加杠杆」处理（= 1 倍），避免除零（见 trade.ZERO_LEVERAGE_EFFECTIVE）。"""
        assert effective_leverage(0) == 1
        assert effective_leverage(1) == 1
        assert effective_leverage(50) == 50


# ===========================================================================
# 组 2：数量、保证金、手续费（文字版 6.2 / 6.4）
# ===========================================================================
class TestQuantity:
    """验证目标：最小 1 手，大于 1 手允许小数。"""

    @pytest.mark.parametrize("quantity,expected", [("1", "1"), ("2.5", "2.5"), ("3.5", "3.5"), (1, "1")])
    def test_valid_quantities(self, quantity, expected):
        """合法数量原样通过。"""
        assert validate_quantity(quantity) == Decimal(expected)

    def test_quantized_to_four_decimals(self):
        """超过 4 位小数的数量被量化到 4 位（与 Numeric(18,4) 对齐）。"""
        assert validate_quantity("1.00004") == Decimal("1.0000")
        assert validate_quantity("2.99999") == Decimal("3.0000")

    @pytest.mark.parametrize("quantity", ["0.5", "0", "-1", "0.99999"])
    def test_invalid_quantities(self, quantity):
        """4 种非法数量必须拒绝（含 0.99999：量化不能把不足 1 手变成 1 手）。"""
        with pytest.raises(InvalidQuantityError):
            validate_quantity(quantity)


class TestMarginAndFee:
    """验证目标：保证金 = 价格×数量÷杠杆；手续费 = 价格×数量×0.0001。"""

    def test_fee_rate_is_one_basis_point(self):
        """费率 = 万分之一 = 0.0001（不受 float 精度污染）。"""
        assert fee_rate() == Decimal("0.0001")

    def test_margin_formula(self):
        """8.10 × 10 ÷ 10 = 8.10。"""
        assert compute_margin("8.10", "10", 10) == Decimal("8.10")

    def test_margin_full_without_leverage(self):
        """杠杆 0 → 全额保证金：8.10 × 10 = 81.00。"""
        assert compute_margin("8.10", "10", 0) == Decimal("81.00")

    def test_fee_formula(self):
        """8.10 × 10 × 0.0001 = 0.0081。"""
        assert compute_fee("8.10", "10") == Decimal("0.0081")

    def test_fee_on_large_notional(self):
        """8.10 × 1000 × 0.0001 = 0.81。"""
        assert compute_fee("8.10", "1000") == Decimal("0.81")


# ===========================================================================
# 组 3：盈亏、权益与保证金率（设计文档 9.1）
# ===========================================================================
class TestPnl:
    """验证目标：做多/做空盈亏公式与部分数量计算正确。"""

    def test_long_profit(self):
        """做多：(8.50 − 8.00) × 100 = 50。"""
        position = make_position(side="long", entry_price="8.00", quantity="100")
        assert pnl_for_quantity(position, "8.50") == Decimal("50.00")

    def test_long_loss(self):
        """做多亏损：(7.50 − 8.00) × 100 = −50。"""
        position = make_position(side="long", entry_price="8.00", quantity="100")
        assert pnl_for_quantity(position, "7.50") == Decimal("-50.00")

    def test_short_profit(self):
        """做空盈利：(8.00 − 7.50) × 100 = 50。"""
        position = make_position(side="short", entry_price="8.00", quantity="100")
        assert pnl_for_quantity(position, "7.50") == Decimal("50.00")

    def test_short_loss(self):
        """做空亏损：(8.00 − 8.50) × 100 = −50。"""
        position = make_position(side="short", entry_price="8.00", quantity="100")
        assert pnl_for_quantity(position, "8.50") == Decimal("-50.00")

    def test_partial_quantity(self):
        """按指定数量算盈亏：50 手 × 0.5 = 25（部分平仓用）。"""
        position = make_position(side="long", entry_price="8.00", quantity="100")
        assert pnl_for_quantity(position, "8.50", "50") == Decimal("25.00")

    def test_unrealized_pnl_uses_injected_price(self):
        """unrealized_pnl 走价格接口（此处注入 8.50）。"""
        set_current_price("MAT", "8.50")
        position = make_position(side="long", entry_price="8.00", quantity="100")
        assert unrealized_pnl(position) == Decimal("50.00")


class TestEquityAndMarginRatio:
    """验证目标：账户权益与保证金率公式，以及爆仓判断门槛。"""

    def test_total_unrealized_pnl_skips_closed(self):
        """已平仓持仓不参与浮盈合计。"""
        set_current_price("MAT", "8.50")
        open_position = make_position(quantity="100", entry_price="8.00")
        closed_position = make_position(quantity="999", entry_price="8.00")
        closed_position.status = PositionStatus.CLOSED
        assert total_unrealized_pnl([open_position, closed_position]) == Decimal("50.00")

    def test_total_margin_skips_closed(self):
        """已平仓持仓不占用保证金。"""
        open_position = make_position(margin="100")
        closed_position = make_position(margin="999")
        closed_position.status = PositionStatus.CLOSED
        assert total_margin([open_position, closed_position]) == Decimal("100.00")

    def test_account_equity(self):
        """权益（净值）= 可用余额 + 占用保证金 + 浮盈 = 1000 + 100 + 50 = 1150。

        ⚠️ 注意不是「余额 + 浮盈」！开仓时保证金已从余额里扣掉（冻结）：
           place_order → `balance -= margin + fee`、close_position → 再解冻加回。
           所以 balance 是**可用资金**，而净值必须把冻结的保证金加回去。
           少加这一项 → 保证金率多减一次保证金 → 一开仓就爆（历史 P0）。
        """
        set_current_price("MAT", "8.50")
        player = User(username=None, balance=Decimal("1000"))
        position = make_position(quantity="100", entry_price="8.00", margin="100")
        assert account_equity(player, [position]) == Decimal("1150.00")

    def test_margin_ratio_formula(self):
        """(1150 − 100) ÷ 100 = 10.5（纯公式，不接 user/positions）。"""
        assert margin_ratio("1150", "100") == Decimal("10.5")

    def test_margin_ratio_infinite_without_position(self):
        """无持仓时保证金率为无穷大（与设计文档 9.1 返回 inf 一致）。"""
        assert margin_ratio("1000", "0").is_infinite()

    def test_liquidation_thresholds(self):
        """爆仓门槛：**可用资金 + 浮盈 ≤ 保证金 × 0.5%** 时触发。

        ★ 这个等价形式（可用+浮盈）比写「权益 ≤ 保证金 × 1.005」直观得多，
          也直接说明了为什么保证金率在 0.5% 附近才算危险 ——
          那是“几乎没剩下任何缓冲”的量级。
        """
        set_current_price("MAT", "8.00")

        # 恰好落在门槛上：可用 0.5，保证金 100 → (0.5 + 0) ÷ 100 = 0.5% → 触发
        # （判定用的是 <=，所以“等于”也算触发）
        player = User(username=None, balance=Decimal("0.5"))
        on_edge = make_position(quantity="100", entry_price="8.00", margin="100")
        assert is_liquidation_triggered(player, [on_edge]) is True

        # 略高于门槛：可用 1.0 → 1% > 0.5% → 不触发
        safer = User(username=None, balance=Decimal("1.0"))
        assert is_liquidation_triggered(safer, [on_edge]) is False

        # 保证金很小、可用很多 → 绝对安全（ratio = 100 ÷ 10 = 1000%）
        healthy = make_position(quantity="100", entry_price="8.00", margin="10")
        assert is_liquidation_triggered(player, [healthy]) is False

    def test_no_liquidation_without_position(self):
        """无持仓不可能爆仓。"""
        player = User(username=None, balance=Decimal("-50000"))
        assert is_liquidation_triggered(player, []) is False


# ===========================================================================
# 组 3.5：★★ 保证金率 P0 回归（开仓即爆）
# ===========================================================================
class TestMarginRatioRegression:
    """★★ 保证金率曾因「把保证金减了两次」而**开仓即爆**（连 1 倍杆杆也爆）。

    现场证据（用户提供）：
      Request Payload: {"symbol":"MAT","side":"buy","quantity":9704.3,"leverage":0}
      开仓前余额 82945.36；notional = 9704.3 × 8.11 = 78701.87；fee = 7.8702
      开仓后 balance = 82945.36 − 78701.87 − 7.87 = 4235.62

      **正确**：ratio = (balance + 浮盈) ÷ margin = 4235.62 ÷ 78701.87 = **5.38%** → 不该爆
      **错误**：equity 少算一个保证金 → (4235.62 − 78701.87) ÷ 78701.87 = **−94.6%** → 秒爆

    根因：开仓时保证金已从 balance 扣掉，而 `account_equity` 又拿
    `balance + pnl` 当权益，于是 `(equity − margin)/margin` 把保证金减了两次。
    """

    def test_equity_includes_reserved_margin(self):
        """权益必须含已冻结的保证金（公式级回归）。"""
        set_current_price("MAT", "8.50")
        player = User(username=None, balance=Decimal("1000"))  # 可用资金
        position = make_position(quantity="100", entry_price="8.00", margin="100")
        # 净值 = 可用 1000 + 冻结 100 + 浮盈 50
        assert account_equity(player, [position]) == Decimal("1150.00")

    def test_reported_scenario_does_not_blow_up(self):
        """现场场景：1 倍杠杆买 9704.3 手，保证金率 ≈ 5.38%，**不爆仓**。

        ★ 断言值与用户手算一致（5.38%）。若有人把 account_equity 改回
          `balance + pnl`，这里会变成负数、并连带 test_..._is_liquidation 都变红。
        """
        price = Decimal("8.11")
        set_current_price("MAT", price)
        quantity = Decimal("9704.3")
        notional = money(price * quantity)  # 78701.87
        fee = money(notional * fee_rate())  # 7.8702
        player = User(username=None, balance=Decimal("82945.36") - notional - fee)
        position = make_position(
            quantity=str(quantity), entry_price=str(price), margin=str(notional)
        )

        ratio = calc_margin_ratio(player, [position])
        assert abs(ratio - Decimal("0.0538")) < Decimal("0.0001"), f"ratio={ratio}"
        assert is_liquidation_triggered(player, [position]) is False

    def test_one_x_leverage_with_80_percent_position(self):
        """★ 1 倍杠杆开 80% 仓位 → 保证金率约 25%，**不爆仓**（需求指定）。

        算一算：资金 100000，名义 80000（1 倍 → 保证金 = 名义），
        手续费 8 → 可用 19992，ratio = 19992 ÷ 80000 = **24.99%**。
        （不是 20%：分母是**占用保证金**而不是总资金。20% 对应的是
          “可用 ÷ 总资金”，那不是保证金率的定义 —— 设计文档 9.1 用保证金做分母。）
        """
        price = Decimal("8.10")
        set_current_price("MAT", price)
        funds = Decimal("100000")
        notional = money(funds * Decimal("0.8"))  # 80000
        fee = money(notional * fee_rate())  # 8.00
        quantity = notional / price
        player = User(username=None, balance=funds - notional - fee)
        position = make_position(
            quantity=str(quantity), entry_price=str(price), leverage=1, margin=str(notional)
        )

        ratio = calc_margin_ratio(player, [position])
        assert ratio == Decimal("0.2499"), f"ratio={ratio}"
        assert is_liquidation_triggered(player, [position]) is False

    @pytest.mark.parametrize("leverage", [0, 1, 5, 10, 100, 500, 1000])
    def test_not_instantly_liquidated_after_open(self, leverage: int):
        """★ 按前端「最大」按钮的口径开仓（占用 95% 资金）→ 任何杠杆下都不该开仓即爆。

        这是本 P0 最直接的回归：修复前，只要持仓占用大部分资金，
        ratio 就是负数，**下一个 tick 必被强平**。

        ★ 为什么是 95%：前端 `computeMaxQuantity` 预留 5% 缓冲，
          它已经把手续费算进 per_unit（price × (1/eff + 费率)），
          所以这里用同一口径构造，才能保证“前端能下的单手，后端不会秒爆”。
        """
        price = Decimal("8.10")
        set_current_price("MAT", price)
        funds = Decimal("100000")
        eff = leverage if leverage > 0 else 1

        per_unit = price * (Decimal(1) / eff + fee_rate())
        quantity = money(funds * Decimal("0.95") / per_unit)
        notional = money(price * quantity)
        margin = money(notional / eff)
        fee = money(notional * fee_rate())
        player = User(username=None, balance=funds - margin - fee)
        position = make_position(
            quantity=str(quantity),
            entry_price=str(price),
            leverage=leverage,
            margin=str(margin),
        )

        ratio = calc_margin_ratio(player, [position])
        # ★ A145：门槛改成按杠杆分档，这里必须用**该杠杆自己的门槛**断言；
        #   继续用固定的 maintenance_margin()（= 高杠杆档 0.5%）在 1~10 倍下会变成弱断言
        #   （比值 5% 远大于 1%，即使规则写反成门槛 5% 也仍然通过）。
        assert ratio > maintenance_margin_for_leverage(leverage), (
            f"杠杆 {leverage} 开仓即处于爆仓区：ratio={ratio}"
        )
        assert is_liquidation_triggered(player, [position]) is False, f"杠杆 {leverage} 开仓即爆"

    def test_near_full_margin_at_high_leverage_is_immediately_liquidated(self):
        """⚠️ 已知边界（**行为特征测试**，不是“期望行为”）：

        手填接近满仓 + 高杠杆时，**手续费本身就会超过维持保证金门槛**：
        高杠杆下 fee = 名义 × 0.01% = 保证金 × 杠杆 × 0.01%，
        而门槛只有 保证金 × 0.5%。例如 100 倍时 fee ≈ 保证金的 1%，
        已超过 0.5% —— 只要玩家把 99% 的资金都当保证金，开仓即处于爆仓区。

        这不是公式错，而是“把缓冲用到零”的必然结果（前端「最大」预留 5% 就不会碰到）。
        把它写成测试是为了：① 明确这是**已知且可解释**的；
                          ② 将来若要禁止（下单时要求初始 ratio > 门槛），改动会有红测试提醒。
        """
        price = Decimal("8.11")
        set_current_price("MAT", price)
        funds = Decimal("100000")
        leverage = 100
        margin = money(funds * Decimal("0.99"))  # 99000
        notional = money(margin * leverage)
        quantity = money(notional / price)
        margin = money(notional / leverage)
        fee = money(notional * fee_rate())
        player = User(username=None, balance=funds - margin - fee)
        position = make_position(
            quantity=str(quantity),
            entry_price=str(price),
            leverage=leverage,
            margin=str(margin),
        )

        # 缓冲（可用资金）只剩 10，而门槛要求 495 → 确实处于爆仓区
        assert calc_margin_ratio(player, [position]) < maintenance_margin()
        assert is_liquidation_triggered(player, [position]) is True


# ===========================================================================
# 组 3.6：★★ 开仓即爆拦截（本轮新增规则）
# ===========================================================================
class TestLiquidationImminentGuard:
    """验证目标：「开仓后保证金率就已低于强平线」的单必须被拒。

    ★ 它防的是一笔**必然的亏损**（不是“玩家自己选的风险”）：
      高杆杆 + 手填接近满仓时，**开仓手续费本身**就超过维持保证金门槛
      （fee = 保证金 × 杆杆 × 0.01%，而门槛 = 保证金 × 0.5%）。
      修复前：下单成功（201）→ 余额扣对 → 持仓建对 →
      **500ms 后下一个 tick 被强平** → 玩家白交开+平两次手续费，
      全程无报错，只会觉得“这游戏莫名其妙吃我钱”。

    ⚠️ 本拦截**不改任何交易规则**：门槛仍是 `maintenance_margin()`
       （与 is_liquidation_triggered 同一个值），只是不允许“开完就在门槛以下”。
    """

    @staticmethod
    def _quantity_for_margin(price: str, leverage: int, margin_target: Decimal) -> Decimal:
        """反推“保证金恰为目标”所需的手数。"""
        eff = leverage if leverage > 0 else 1
        return money(margin_target * eff / Decimal(price))

    async def test_market_order_that_would_be_instantly_liquidated_is_rejected(
        self, session, user
    ):
        """100 倍 + 保证金占 99% 资金 → 被拒（修复前会下单成功然后马上被强平）。"""
        set_current_price("MAT", "8.10")
        quantity = self._quantity_for_margin("8.10", 100, money(Decimal("100000") * Decimal("0.99")))

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 100)

        detail = excinfo.value.detail
        assert detail is not None
        # 开仓后保证金率应确实 <= 门槛（证明拦得对，而不是误拦）
        assert Decimal(str(detail["margin_ratio_after"])) <= Decimal(str(detail["maintenance_margin"]))
        # 错误码独立（不能复用 INSUFFICIENT_MARGIN，否则前端会提示“再充点钱”）
        assert excinfo.value.code == ErrorCode.LIQUIDATION_IMMINENT
        # 文案给出可操作的建议
        #
        # ★ A145 文案改制：旧文案以“保证金率 0.4x%（强平线 0.5%）”为主线，
        #   现已改为“占用 9x% 的可用资金，风险极高”。
        #   因此这里改断新文案的关键词 —— 断言意图不变（必须给出可操作建议）。
        message = str(excinfo.value)
        assert "风险极高" in message
        assert ("建议手数减至" in message) or ("减少数量" in message) or ("降低杠杆" in message)

    async def test_error_includes_a_verified_safe_quantity(self, session, user):
        """建议手数必须**经过验证**（用它开仓不会被拦）。

        ⚠️ 这里防的是一个真实踩过的坑：估算的“每手成本”若被量化到 4 位小数，
           会把 0.0823165 变成 0.0823（**变小**）→ 手数被高估 →
           建议值本身仍会秒爆（比不给建议更糟）。
           因此生产代码最后会用 projected_margin_ratio 复核。
        """
        set_current_price("MAT", "8.10")
        quantity = self._quantity_for_margin("8.10", 100, money(Decimal("100000") * Decimal("0.99")))

        with pytest.raises(LiquidationImminentError) as excinfo:
            await place_order(session, user, "MAT", "buy", quantity, 100)

        suggested = excinfo.value.detail.get("max_quantity")
        if suggested is None:
            pytest.skip("本次未给出建议（估算失败时宁可不给）")

        # 用建议手数下单必须**放行**（证明确实验过）
        result = await place_order(session, user, "MAT", "buy", str(suggested), 100)
        assert result.is_filled is True

    @pytest.mark.parametrize("leverage", [0, 1, 5, 10, 100, 500])
    async def test_normal_orders_are_not_blocked(self, session, user, leverage: int):
        """★ 按前端「最大」口径（占 95% 资金）下单 → 任何杆杆下都不该被拦。

        这条是防止“为了修 P0 而误伤正常玩家”的回归。
        （杆杆上限 500 是因为纯资金 100000 只能到 500 倍。）
        """
        set_current_price("MAT", "8.10")
        eff = leverage if leverage > 0 else 1
        per_unit = Decimal("8.10") * (Decimal(1) / eff + fee_rate())
        quantity = money(Decimal("100000") * Decimal("0.95") / per_unit)

        result = await place_order(session, user, "MAT", "buy", quantity, leverage)
        assert result.is_filled is True

    async def test_guard_accounts_for_existing_positions(self, session, user):
        """已有持仓必须一起算 —— 否则会把“总仓位已经很大”的账户放行。"""
        set_current_price("MAT", "8.10")
        # 先把资金几乎用完：10 倍 + 保证金 80000
        first = await place_order(session, user, "MAT", "buy", "98765.4321", 10)
        assert first.is_filled is True
        assert first.margin == Decimal("80000.0000"), first.margin

        # 再开一笔同样大的 → 应被拦（余额已不够，或开了就爆）
        with pytest.raises((LiquidationImminentError, InsufficientMarginError)):
            await place_order(session, user, "MAT", "buy", "98765.4321", 10)

    async def test_limit_order_is_not_rejected_at_placement(self, session, user):
        """★ 限价单**挂单时**不拦（因为挂单不扣款，真实资金状态到成交才算）。"""
        set_current_price("MAT", "8.10")
        quantity = self._quantity_for_margin("8.00", 100, money(Decimal("100000") * Decimal("0.99")))

        result = await place_order(
            session, user, "MAT", "buy", quantity, 100,
            order_type="limit", price="8.00",
        )
        assert result.is_filled is False, "限价单应挂单等待"
        assert result.order.status == OrderStatus.PENDING

    async def test_limit_fill_is_cancelled_when_instantly_liquidated(self, session, user):
        """★ 限价单**成交那一刻**才拦，且是**撤单**而不是抛异常。

        ★★ 为什么不抛异常（与市价单的关键差别）：
           本函数由 tick 撮合循环调用；抛异常会**中断整批撮合** ——
           一个玩家的一笔坏单会让其他所有人的限价单这一 tick 全部不成交。
           因此采用与 P4（余额不足）同型的处理：不成交、不扣款、置 cancelled。

        另外顺带验证：余额与持仓**未被改动**（真的什么都没发生）。

        ⚠️ 手数要按**委托价**反推而不是当前价：
           本例委托 8.00、当前 8.10；若按 8.10 反推，成交时按 8.00 算保证金
           反而**变小** → 不会触发（保证金与价格成正比）。这个坑先踩过一次。
        ⚠️ 成交前必须把**市价也降到委托价**：
           否则“委托 8.00 / 市价 8.10”会让新仓一开就成为 +12 万浮盈，
           而浮盈会抬高保证金率 → 守卫就不会触发。
           现实里买限价单也是“价格跌到 8.00 才成交”，所以降到 8.00 才是对的场景。
        """
        set_current_price("MAT", "8.10")
        limit_price = "8.00"
        quantity = self._quantity_for_margin(
            limit_price, 100, money(Decimal("100000") * Decimal("0.99"))
        )
        placed = await place_order(
            session, user, "MAT", "buy", quantity, 100,
            order_type="limit", price=limit_price,
        )
        order = placed.order
        balance_before = user.balance

        # 价格跌到委托价 → 达价
        set_current_price("MAT", limit_price)
        result = await fill_limit_order(session, user, order, fill_price=limit_price)

        assert result is None, "应不成交"
        assert order.status == OrderStatus.CANCELLED
        assert user.balance == balance_before, "撤单不得扣款"
        rows = (await session.execute(select(Position).where(Position.user_id == user.id))).scalars().all()
        assert rows == [], "撤单不得建仓"


# ===========================================================================
# 组 4：下单（设计文档 8.1）
# ===========================================================================
class TestPlaceOrder:
    """验证目标：市价单立即成交、限价单挂单、各类校验按预期拒绝。"""

    async def test_market_buy_fills_immediately(self, session, user):
        """市价买入：订单成交 + 生成成交记录 + 建立多头持仓 + 扣保证金与手续费。"""
        set_current_price("MAT", "8.10")
        result = await place_order(session, user, "MAT", "buy", "100", 10)

        assert result.is_filled is True
        assert result.order.status == OrderStatus.FILLED
        assert result.order.filled_at is not None
        assert result.trade is not None and result.position is not None

        # 保证金 8.10×100÷10 = 81.00；手续费 8.10×100×0.0001 = 0.081
        assert result.margin == Decimal("81.00")
        assert result.fee == Decimal("0.081")
        assert result.required == Decimal("81.081")
        assert user.balance == Decimal("99918.919")

        # 持仓方向 long，开仓价 8.10，状态 open
        assert result.position.side == PositionSide.LONG
        assert result.position.entry_price == Decimal("8.10")
        assert result.position.margin == Decimal("81.00")
        assert result.position.status == PositionStatus.OPEN
        assert result.position.opened_at is not None

    async def test_market_sell_creates_short(self, session, user):
        """市价卖出建立空头持仓。"""
        set_current_price("MAT", "8.10")
        result = await place_order(session, user, "MAT", "sell", "10", 10)
        assert result.position.side == PositionSide.SHORT

    async def test_market_order_leaves_price_null(self, session, user):
        """市价单的 orders.price 留空（成交价记在 trades.price）。"""
        set_current_price("MAT", "8.10")
        result = await place_order(session, user, "MAT", "buy", "10", 10)
        assert result.order.price is None
        assert result.trade.price == Decimal("8.10")

    async def test_limit_order_pends_without_deduction(self, session, user):
        """限价单挂单：状态 pending、有有效期、不扣款、不建仓。"""
        set_current_price("MAT", "8.10")
        balance_before = user.balance
        result = await place_order(
            session, user, "MAT", "buy", "10", 10, order_type="limit", price="8.00"
        )

        assert result.is_filled is False
        assert result.order.status == OrderStatus.PENDING
        assert result.trade is None and result.position is None
        assert result.order.price == Decimal("8.00")
        assert result.order.filled_at is None, "未成交不应有成交时间"
        assert result.order.expires_at is not None
        assert user.balance == balance_before, "挂单阶段不应扣款"

    async def test_limit_order_expiry_is_three_minutes(self, session, user):
        """限价单过期时间为创建时间 + 180 秒。"""
        from app.services.position import now_utc

        set_current_price("MAT", "8.10")
        result = await place_order(
            session, user, "MAT", "buy", "10", 10, order_type="limit", price="8.00"
        )
        seconds = (result.order.expires_at - now_utc()).total_seconds()
        assert 175 < seconds <= 181, f"实际 {seconds:.1f} 秒"

    async def test_limit_order_requires_price(self, session, user):
        """限价单缺委托价 → InvalidPriceError。"""
        with pytest.raises(InvalidPriceError):
            await place_order(session, user, "MAT", "buy", "10", 10, order_type="limit")

    async def test_limit_order_rejects_non_positive_price(self, session, user):
        """委托价非正 → InvalidPriceError。"""
        with pytest.raises(InvalidPriceError):
            await place_order(
                session, user, "MAT", "buy", "10", 10, order_type="limit", price="0"
            )

    async def test_insufficient_margin(self, session, user):
        """余额不足 → InsufficientMarginError，且带结构化的 required/available。"""
        set_current_price("MAT", "8.10")
        user.balance = Decimal("10")
        with pytest.raises(InsufficientMarginError) as excinfo:
            await place_order(session, user, "MAT", "buy", "100", 10)
        assert excinfo.value.detail["available"] == 10.0

    async def test_unknown_symbol(self, session, user):
        """未知品种 → SymbolNotFoundError。"""
        with pytest.raises(SymbolNotFoundError):
            await place_order(session, user, "NOPE", "buy", "10", 10)

    async def test_frozen_account_can_still_trade(self, session, user):
        """★★【A122】断线冻结**不再阻止下单**（以前这里断言被拒）。

        `frozen` 是会话状态（切标签页就会触发），把它当交易门槛会让玩家
        因一次网络抖动就白担损失机会；真正的门是 `banned`。
        对应的接口级用例见 test_api_trade.py::test_frozen_account_can_still_trade。
        """
        user.frozen = True
        result = await place_order(session, user, "MAT", "buy", "10", 10)
        assert result.is_filled is True

    async def test_invalid_side(self, session, user):
        """非法方向 → VALIDATION_ERROR。"""
        with pytest.raises(AppException) as excinfo:
            await place_order(session, user, "MAT", "hold", "10", 10)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    async def test_invalid_order_type(self, session, user):
        """非法订单类型 → VALIDATION_ERROR。"""
        with pytest.raises(AppException) as excinfo:
            await place_order(session, user, "MAT", "buy", "10", 10, order_type="stop")
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    async def test_leverage_limited_by_pure_capital(self, session, user):
        """纯资金 100000 落在第 2 档 → 最高 500 倍，501 倍被拒。"""
        set_current_price("MAT", "8.10")
        with pytest.raises(LeverageExceededError) as excinfo:
            await place_order(session, user, "MAT", "buy", "10", 501)
        assert excinfo.value.detail["allowed_max"] == 500

    async def test_low_pure_capital_caps_at_100(self, session, user):
        """纯资金跌破 100000 后上限立刻降为 100 倍（已有持仓不受影响）。"""
        set_current_price("MAT", "8.10")
        user.balance = Decimal("99999")
        with pytest.raises(LeverageExceededError) as excinfo:
            await place_order(session, user, "MAT", "buy", "10", 101)
        assert excinfo.value.detail["allowed_max"] == 100


# ===========================================================================
# 组 5：纯资金（文字版 6.1）
# ===========================================================================
class TestPureCapital:
    """验证目标：纯资金 = 余额 − 贷款本金 − 未付利息 − 浮盈。"""

    async def test_pure_capital_without_loan(self, session, user):
        """无贷款、无持仓时纯资金 = 余额。"""
        assert await get_pure_capital(session, user) == Decimal("100000.00")

    async def test_pure_capital_subtracts_debt(self, session, user):
        """贷款本金与利息都从纯资金里扣掉。"""
        session.add(
            Loan(
                user_id=user.id,
                principal=Decimal("30000"),
                remaining=Decimal("25000"),
                interest=Decimal("1000"),
                status=LoanStatus.ACTIVE,
            )
        )
        await session.flush()
        assert await get_total_debt(session, user.id) == Decimal("26000.00")
        assert await get_pure_capital(session, user) == Decimal("74000.00")

    async def test_pure_capital_subtracts_floating_profit(self, session, user):
        """浮盈同样要扣掉，且会实际改变杠杆档位。

        余额 600000 → 表面上是 1000 倍档；
        但持仓浮盈 150000 后纯资金降到 437880 → 只能给 500 倍。
        这条断言正好能区分「有没有实现扣浮盈」。
        """
        user.balance = Decimal("600000")
        set_current_price("MAT", "8.00")
        await place_order(session, user, "MAT", "buy", "150000", 100)
        set_current_price("MAT", "9.00")

        pure = await get_pure_capital(session, user)
        assert pure == Decimal("437880.00"), str(pure)
        assert get_leverage_max(pure) == 500
        assert get_leverage_max(user.balance) == 1000, "若不扣浮盈就会误判为 1000 倍档"


# ===========================================================================
# 组 6：平仓（设计文档 8.2）
# ===========================================================================
class TestClosePosition:
    """验证目标：全平/部分平的余额、持仓、结算单三者一致。"""

    async def test_full_close(self, session, user):
        """全平：余额 = 旧余额 + 盈亏 − 手续费 + 释放保证金。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        position = opened.position
        balance_after_open = user.balance  # 99918.919

        set_current_price("MAT", "8.50")
        result = await close_position(session, user, position)

        assert result.is_full_close is True
        assert result.pnl == Decimal("40.00")          # (8.50 − 8.10) × 100
        assert result.fee == Decimal("0.085")          # 8.50 × 100 × 0.0001
        assert result.released_margin == Decimal("81.00")
        assert result.remaining_quantity == Decimal("0")
        assert user.balance == balance_after_open + Decimal("40") - Decimal("0.085") + Decimal("81")
        assert user.balance == Decimal("100039.834")

        # 持仓被平仓
        assert position.status == PositionStatus.CLOSED
        assert position.closed_at is not None

        # 结算单固化了历史快照
        settlement = result.settlement
        assert settlement.open_price == Decimal("8.10")
        assert settlement.close_price == Decimal("8.50")
        assert settlement.quantity == Decimal("100")
        assert settlement.pnl == Decimal("40.00")
        assert settlement.side == PositionSide.LONG

    async def test_partial_close(self, session, user):
        """部分平仓：数量与保证金按比例递减，持仓仍为 open。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        position = opened.position

        set_current_price("MAT", "8.50")
        result = await close_position(session, user, position, quantity="40")

        assert result.is_full_close is False
        assert result.pnl == Decimal("16.00")            # (8.50 − 8.10) × 40
        assert result.fee == Decimal("0.034")            # 8.50 × 40 × 0.0001
        assert result.released_margin == Decimal("32.40")  # 81 × 40/100
        assert position.quantity == Decimal("60.00")
        assert position.margin == Decimal("48.60")
        assert position.status == PositionStatus.OPEN
        assert position.closed_at is None

    async def test_partial_then_full(self, session, user):
        """先部分平再全平，最终必为 closed。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        position = opened.position

        await close_position(session, user, position, quantity="40")
        second = await close_position(session, user, position)

        assert second.is_full_close is True
        assert position.status == PositionStatus.CLOSED
        assert position.quantity == Decimal("60.00")

    async def test_close_short_position(self, session, user):
        """空头平仓盈亏方向相反。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "sell", "100", 10)

        set_current_price("MAT", "7.90")
        result = await close_position(session, user, opened.position)

        assert result.pnl == Decimal("20.00")  # (8.10 − 7.90) × 100
        assert result.side == "short"

    async def test_close_over_quantity_rejected(self, session, user):
        """平仓数量超过持仓 → InvalidQuantityError。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        with pytest.raises(InvalidQuantityError):
            await close_position(session, user, opened.position, quantity="101")

    async def test_close_zero_quantity_rejected(self, session, user):
        """平仓数量为 0 → InvalidQuantityError。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        with pytest.raises(InvalidQuantityError):
            await close_position(session, user, opened.position, quantity="0")

    async def test_double_close_rejected(self, session, user):
        """重复平仓 → PositionNotFoundError。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "100", 10)
        await close_position(session, user, opened.position)
        with pytest.raises(PositionNotFoundError):
            await close_position(session, user, opened.position)

    async def test_close_other_users_position_rejected(self, session, user):
        """平别人的仓 → PositionNotFoundError（防串号）。"""
        set_current_price("MAT", "8.10")
        other = User(username="other", role=UserRole.PLAYER, balance=Decimal("100000"))
        session.add(other)
        await session.flush()

        opened = await place_order(session, other, "MAT", "buy", "100", 10)
        with pytest.raises(PositionNotFoundError):
            await close_position(session, user, opened.position)

    async def test_loss_larger_than_margin_goes_negative(self, session, user):
        """亏损大于保证金时余额被写成负数（这是爆仓与上天台的触发路径）。"""
        set_current_price("MAT", "8.10")
        opened = await place_order(session, user, "MAT", "buy", "600000", 100)
        set_current_price("MAT", "7.90")
        result = await close_position(session, user, opened.position)

        assert result.pnl == Decimal("-120000.00")
        assert user.balance == Decimal("-20960.00"), str(user.balance)


# ===========================================================================
# 组 7：爆仓与爆仓后处理（设计文档 8.3 / 9.2）
# ===========================================================================
async def _build_two_position_risk(session, player) -> None:
    """构造一个「一触即爆」的两持仓账户。

    ★ 本辅助函数的仓位数在保证金率修好后**被改过**：
      旧场景（保证金只占资金一半）在正确公式下永远不可能爆（ratio ≈ 90%），
      因为“爆仓”意味着**可用资金几乎耗尽**，而不是“浮亏很多”。
      所以必须把保证金推到 ≈ 99% 资金的位置。

    MAT：100000 手 × 8.10 ÷ 10 倍 = 保证金 81000，手续费 81 → 余额 18919
    PHY：1000 手   × 5.50 ÷ 10 倍 = 保证金 550，  手续费 0.55 → 余额 18368.45
    总保证金 81550，可用 18368.45
    爆仓门槛（本轮改制后：10 倍属低杠杆档，门槛 **0.10%**）：
      可用 + 浮盈 ≤ 81550 × 0.1% = 81.55，即浮盈 ≤ −18286.9
      MAT 每 0.01 元亏 1000 元 → 8.10 → **7.90** 亏 20000 即触发（超过门槛）
    ★ 门槛下调（方案 A）后，触发所需的跌幅**变大**了：
      旧门槛 0.5% 时 7.92（亏 18000）就够；现在要 7.90（亏 20000）。
      ⚠️ 这是**预期**的 —— 低杠杆更宽松 = 需要亏更多才会爆。
    """
    set_current_price("MAT", "8.10")
    set_current_price("PHY", "5.50")
    await place_order(session, player, "MAT", "buy", "100000", 10)
    await place_order(session, player, "PHY", "buy", "1000", 10)


class TestLiquidation:
    """验证目标：逐笔门槛被击穿时触发；按亏损最大优先；恢复即停；资不抵债记上天台。"""

    async def test_healthy_account_not_liquidated(self, session, user):
        """健康账户（小额持仓）不会爆仓。"""
        set_current_price("MAT", "8.10")
        await place_order(session, user, "MAT", "buy", "100", 10)
        assert await check_liquidation(session, user) is None

    async def test_no_position_not_liquidated(self, session, user):
        """空仓账户不会爆仓。"""
        assert await check_liquidation(session, user) is None

    async def test_small_adverse_move_triggers(self, session, user):
        """重仓账户小幅不利波动即触发强平，且只平亏损最大的一笔。

        ★ “小幅”是相对名义价值而言：-2.47%（8.10 → 7.90）确实很小，
          但因为保证金占了 99% 资金，可用资金已经被亏完 → 触发。
        ⚠️ 门槛随本轮改制下调（10 倍：0.5% → 0.10%）后，需要亏得更多才爆，
          所以这里的触发价从 7.92 改到 **7.90**（浮亏 20000 > 18286.9 的门槛）。
        """
        await _build_two_position_risk(session, user)
        set_current_price("MAT", "7.90")  # MAT 浮亏 (7.90−8.10)×100000 = −20000

        result = await check_liquidation(session, user)

        assert result is not None, "应触发强平"
        assert result.triggered is True
        assert result.closed[0].symbol == "MAT", "必须先平亏损最大的那一笔"
        assert result.closed[0].pnl == Decimal("-20000.00")
        assert result.closed[0].reason == "liquidated"
        assert len(result.closed) == 1, "平掉 MAT 后应已恢复，不再平 PHY"
        assert result.remaining_count == 1
        # 平仓后：18368.45 − 20000 − 79.00（平仓手续费）+ 81000（解冻保证金）= 79289.45
        #
        # ⚠️ 本行修正（两处都是**数值过时**，不是行为变了）：
        #   · 触发价从 7.92 改成 7.90 后，**平仓手续费也跟着变**：
        #     7.90 × 100000 × 0.0001 = **79.00**（旧预期用的是 7.92 的 79.20）。
        #   · 旧预期 79289.25 正是用 79.20 算出来的 → 差 0.20。
        #   余额本身是对的（日志：平仓后余额=79289.4500）。
        assert result.balance_after == Decimal("79289.45")
        # `total_fee` 是**平仓侧**手续费（开仓费单独放在 total_open_fee，见 A140）
        assert result.total_fee == Decimal("79.00"), "强平手续费要带出来（弹窗显示净盈亏用）"

    async def test_stops_when_recovered(self, session, user):
        """恢复即停：强平后保证金率应回到安全区。"""
        await _build_two_position_risk(session, user)
        set_current_price("MAT", "7.90")
        result = await check_liquidation(session, user)

        # 剩余 PHY（门槛 0.10%）的保证金率应远高于门槛
        assert result.margin_ratio_after > maintenance_margin_for_leverage(10), str(
            result.margin_ratio_after
        )

    async def test_liquidate_orders_by_largest_loss(self, session, user):
        """平仓顺序：两者皆亏时，亏得多的先平。

        ★ A145 修正了一下本用例的**前提**（断言意图未变）：
          改制后 `liquidate()` 会**逐笔**判该笔自己的门槛，
          而本用例原来直接把价格挪动 0.01/0.01（浮亏共 −5000，
          相对 30100 的保证金只有 −16%）——那**根本没到爆仓条件**。
          旧实现会无条件先平最亏的一笔（然后才判断是否停），所以能“碰巧”通过；
          新实现不碰运气：账户没被击穿就不平（拿别人的仓位开玩笑更糟）。
          因此这里把价格推到**真的在门槛以内**（ratio 为负），再验证顺序。
        """
        set_current_price("MAT", "8.10")
        set_current_price("PHY", "5.50")
        # PHY 用大仓位制造更大亏损
        await place_order(session, user, "MAT", "buy", "100000", 100)
        await place_order(session, user, "PHY", "buy", "400000", 100)
        # 两道持仓都是 100 倍 → 门槛 0.25%（方案 A 下调后）。要真的触发，
    # 账户可用资金必须几乎被浮亏吃光：
        #   MAT 亏 0.70/手×100000 = −70000；PHY 亏 0.20/手×400000 = −80000
        #   总保证金 30100，可用 69599 → ratio = (69599 − 150000) / 30100 < 0 → 必触发
        set_current_price("MAT", "7.40")
        set_current_price("PHY", "5.30")

        result = await liquidate(session, user)
        assert result.closed, "账户已被击穿，至少要平一笔"
        assert result.closed[0].symbol == "PHY", f"实际先平 {result.closed[0].symbol}"

    async def test_liquidate_on_healthy_account_closes_nothing(self, session, user):
        """★ A145 新增不变量：账户没被击穿时，`liquidate()` **什么都不平**。

        为什么这是对的：`liquidate()` 的正规调用方（check_liquidation）已经先做过
        `is_liquidation_triggered` 检查；这里是**防御性**行为 ——
        万一将来有人直接调它，也不会白发地把健康账户的仓位平掉
        （旧实现会在第一轮无条件平掉最亏的一笔，虽然浮亏 +0.01 也无所谓）。
        """
        set_current_price("MAT", "8.10")
        await place_order(session, user, "MAT", "buy", "1000", 10)
        set_current_price("MAT", "8.09")  # 轻微浮亏，远未触发

        result = await liquidate(session, user)
        assert result.closed == []

    async def test_insolvent_triggers_rooftop(self, session, user):
        """资不抵债：强平后余额为负且有欠款 → 判定上天台并落库。"""
        set_current_price("MAT", "8.10")
        await place_order(session, user, "MAT", "buy", "600000", 100)
        session.add(
            Loan(
                user_id=user.id,
                principal=Decimal("5000"),
                remaining=Decimal("5000"),
                interest=Decimal("0"),
                status=LoanStatus.ACTIVE,
            )
        )
        await session.flush()
        set_current_price("MAT", "7.90")

        result = await check_liquidation(session, user)

        assert result is not None
        assert result.balance_after == Decimal("-20960.00"), str(result.balance_after)
        assert result.is_insolvent is True
        assert result.action is not None and result.action.code == "rooftop"
        assert result.action.label == "上天台"
        assert result.rooftop is not None
        assert result.rooftop.total_assets == Decimal("-20960.00")
        assert result.rooftop.total_debt == Decimal("5000.00")
        assert result.rooftop.reason == RooftopReason.LIQUIDATION_INSUFFICIENT

    async def test_rooftop_record_persisted(self, session, user):
        """上天台记录真的写进了 rooftop_records 表。"""
        user.balance = Decimal("-1000")
        session.add(
            Loan(
                user_id=user.id,
                principal=Decimal("5000"),
                remaining=Decimal("5000"),
                interest=Decimal("0"),
                status=LoanStatus.ACTIVE,
            )
        )
        await session.flush()
        await trigger_rooftop(session, user)

        rows = (await session.execute(select(RooftopRecord))).scalars().all()
        assert len(rows) == 1
        assert rows[0].total_assets == Decimal("-1000.00")
        assert rows[0].total_debt == Decimal("5000.00")


class TestAfterLiquidationDecision:
    """验证目标：三选一判定树逐条正确（**2026-10-15 口径已修正**）。"""

    def test_labels_complete(self):
        """三种去向的按钮文案与需求一致。"""
        assert AFTER_LIQUIDATION_LABELS == {
            "buji": "离开鹏城实验，前往布吉中学",
            "stay": "留在深圳实验",
            "rooftop": "上天台",
        }

    @pytest.mark.parametrize(
        "assets,debt,expected,desc",
        [
            ("0", None, "buji", "归零且无欠款 → 布吉"),
            # ★★ 2026-10-15 修正：穿仓（资产<0）无欠款也是上天台。
            #    旧表这里写的是 buji —— 那正是本次修的 bug。
            ("-5000", None, "rooftop", "★ 负数（穿仓）且无欠款 → 上天台"),
            ("100", None, "stay", "有资产且无欠款 → 留在实验"),
            ("1000", "1000", "buji", "还完正好归零 → 布吉"),
            ("2000", "1000", "stay", "还完还有剩余 → 留在实验"),
            ("500", "1000", "rooftop", "还不上 → 上天台"),
            ("-5000", "1000", "rooftop", "穿仓且有欠款 → 上天台"),
        ],
    )
    async def test_decision_tree(self, session, user, assets, debt, expected, desc):
        """判定树的每个出口（含穿仓优先那一支）。"""
        user.balance = Decimal(assets)
        if debt is not None:
            session.add(
                Loan(
                    user_id=user.id,
                    principal=Decimal(debt),
                    remaining=Decimal(debt),
                    interest=Decimal("0"),
                    status=LoanStatus.ACTIVE,
                )
            )
            await session.flush()

        action = await handle_after_liquidation(session, user)
        assert action.code == expected, f"{desc}：实际 {action.code}"
        assert action.label == AFTER_LIQUIDATION_LABELS[expected]

    async def test_repaid_loan_is_ignored(self, session, user):
        """已还清的贷款不计入欠款。"""
        user.balance = Decimal("100")
        session.add(
            Loan(
                user_id=user.id,
                principal=Decimal("50000"),
                remaining=Decimal("0"),
                interest=Decimal("0"),
                status=LoanStatus.REPAID,
            )
        )
        await session.flush()
        assert await get_total_debt(session, user.id) == Decimal("0")
        assert (await handle_after_liquidation(session, user)).code == "stay"

    async def test_insolvent_flag(self, session, user):
        """资不抵债标记正确。"""
        user.balance = Decimal("500")
        session.add(
            Loan(
                user_id=user.id,
                principal=Decimal("1000"),
                remaining=Decimal("1000"),
                interest=Decimal("0"),
                status=LoanStatus.ACTIVE,
            )
        )
        await session.flush()
        action = await handle_after_liquidation(session, user)
        assert action.is_insolvent is True
        assert action.total_assets == Decimal("500.00") and action.total_debt == Decimal("1000.00")


class TestSortByLossDesc:
    """验证目标：强平排序为「亏损最大优先」，与设计文档 8.3 注释一致。"""

    def test_orders_by_pnl_ascending(self):
        """盈亏升序：最亏的在最前。"""
        set_current_price("MAT", "8.00")
        profit = make_position(entry_price="7.00", quantity="100", margin="10")   # +100
        big_loss = make_position(entry_price="9.00", quantity="100", margin="20")  # −100
        small_loss = make_position(entry_price="8.50", quantity="100", margin="30")  # −50

        ordered = sort_by_loss_desc([profit, big_loss, small_loss])
        assert [item.margin for item in ordered] == [Decimal("20"), Decimal("30"), Decimal("10")]

    def test_skips_closed_positions(self):
        """已平仓持仓不参与排序。"""
        set_current_price("MAT", "8.00")
        closed = make_position(margin="10")
        closed.status = PositionStatus.CLOSED
        assert sort_by_loss_desc([closed]) == []

    def test_ties_break_by_margin(self):
        """亏损相同时，优先平占用保证金更大的。"""
        set_current_price("MAT", "8.00")
        small = make_position(entry_price="9.00", quantity="100", margin="10")
        large = make_position(entry_price="9.00", quantity="100", margin="50")
        ordered = sort_by_loss_desc([small, large])
        assert [item.margin for item in ordered] == [Decimal("50"), Decimal("10")]


# ===========================================================================
# 组 8：价格接口占位与金额工具
# ===========================================================================
class TestPricePlaceholderAndMoney:
    """验证目标：价格占位接口行为可预期，金额量化口径统一（4 位小数）。"""

    def test_falls_back_to_initial_price(self):
        """未注入价格时回退引擎初始价。"""
        assert get_current_price("MAT") == Decimal("8.10")

    def test_injected_price_wins(self):
        """注入后以注入值为准。"""
        set_current_price("MAT", "9.99")
        assert get_current_price("MAT") == Decimal("9.99")

    def test_unknown_symbol_rejected(self):
        """未知品种 → SymbolNotFoundError。"""
        with pytest.raises(SymbolNotFoundError):
            get_current_price("NOPE")

    def test_non_positive_price_rejected(self):
        """注入非正价格 → ValueError。"""
        with pytest.raises(ValueError):
            set_current_price("MAT", "0")

    def test_money_quantizes_to_four_decimals(self):
        """金额统一量化到 4 位小数，与 Numeric(18,4) 对齐。"""
        assert money("8.123456") == Decimal("8.1235")
        assert money(0.1) == Decimal("0.1"), "float 必须经 str 中转，不能带入浮点误差"
        assert MONEY_QUANT == Decimal("0.0001")

    def test_calc_margin_ratio_matches_manual(self):
        """便捷函数的计算结果与手算一致。"""
        set_current_price("MAT", "8.50")
        player = User(username=None, balance=Decimal("1000"))
        position = make_position(quantity="100", entry_price="8.00", margin="100")
        # 净值 = 1000（可用）+ 100（冻结保证金）+ 50（浮盈）= 1150
        # ratio = (1150 − 100) / 100 = 10.5
        assert calc_margin_ratio(player, [position]) == Decimal("10.5")

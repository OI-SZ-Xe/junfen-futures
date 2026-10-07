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
    PermissionDeniedError,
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
        """权益 = 余额 + 浮盈 = 1000 + 50 = 1050。"""
        set_current_price("MAT", "8.50")
        player = User(username=None, balance=Decimal("1000"))
        position = make_position(quantity="100", entry_price="8.00", margin="100")
        assert account_equity(player, [position]) == Decimal("1050.00")

    def test_margin_ratio_formula(self):
        """(1050 − 100) ÷ 100 = 9.5。"""
        assert margin_ratio("1050", "100") == Decimal("9.5")

    def test_margin_ratio_infinite_without_position(self):
        """无持仓时保证金率为无穷大（与设计文档 9.1 返回 inf 一致）。"""
        assert margin_ratio("1000", "0").is_infinite()

    def test_liquidation_thresholds(self):
        """爆仓门槛：权益 ≤ 保证金 × 1.005 时触发。"""
        set_current_price("MAT", "8.00")
        player = User(username=None, balance=Decimal("100"))

        # 权益 100，保证金 100 → ratio = 0.0 ≤ 0.005 → 触发
        triggered = make_position(quantity="100", entry_price="8.00", margin="100")
        assert is_liquidation_triggered(player, [triggered]) is True

        # 权益 100，保证金 10 → ratio = 9 > 0.005 → 不触发
        healthy = make_position(quantity="100", entry_price="8.00", margin="10")
        assert is_liquidation_triggered(player, [healthy]) is False

    def test_no_liquidation_without_position(self):
        """无持仓不可能爆仓。"""
        player = User(username=None, balance=Decimal("-50000"))
        assert is_liquidation_triggered(player, []) is False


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

    async def test_frozen_account_rejected(self, session, user):
        """账户冻结（断线超 30 秒）禁止交易。"""
        user.frozen = True
        with pytest.raises(PermissionDeniedError):
            await place_order(session, user, "MAT", "buy", "10", 10)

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

    MAT：600000 手 × 8.10 ÷ 100 倍 = 保证金 48600，手续费 486 → 余额 50914
    PHY：1000 手   × 5.50 ÷ 10 倍  = 保证金 550，  手续费 0.55 → 余额 50363.45
    """
    set_current_price("MAT", "8.10")
    set_current_price("PHY", "5.50")
    await place_order(session, player, "MAT", "buy", "600000", 100)
    await place_order(session, player, "PHY", "buy", "1000", 10)


class TestLiquidation:
    """验证目标：保证金率 ≤ 0.5% 触发；按亏损最大优先；恢复即停；资不抵债记上天台。"""

    async def test_healthy_account_not_liquidated(self, session, user):
        """健康账户（小额持仓）不会爆仓。"""
        set_current_price("MAT", "8.10")
        await place_order(session, user, "MAT", "buy", "100", 10)
        assert await check_liquidation(session, user) is None

    async def test_no_position_not_liquidated(self, session, user):
        """空仓账户不会爆仓。"""
        assert await check_liquidation(session, user) is None

    async def test_small_adverse_move_triggers(self, session, user):
        """重仓账户小幅不利波动即触发强平，且只平亏损最大的一笔。"""
        await _build_two_position_risk(session, user)
        set_current_price("MAT", "8.09")  # MAT 浮亏 6000

        result = await check_liquidation(session, user)

        assert result is not None, "应触发强平"
        assert result.triggered is True
        assert result.closed[0].symbol == "MAT", "必须先平亏损最大的那一笔"
        assert result.closed[0].pnl == Decimal("-6000.00")
        assert result.closed[0].reason == "liquidated"
        assert len(result.closed) == 1, "平掉 MAT 后应已恢复，不再平 PHY"
        assert result.remaining_count == 1
        assert result.balance_after == Decimal("92478.05")

    async def test_stops_when_recovered(self, session, user):
        """恢复即停：强平后保证金率应回到安全区。"""
        await _build_two_position_risk(session, user)
        set_current_price("MAT", "8.09")
        result = await check_liquidation(session, user)

        assert result.margin_ratio_after > Decimal("0.005"), str(result.margin_ratio_after)

    async def test_liquidate_orders_by_largest_loss(self, session, user):
        """平仓顺序：两者皆亏时，亏得多的先平。"""
        set_current_price("MAT", "8.10")
        set_current_price("PHY", "5.50")
        # PHY 用大仓位制造更大亏损
        await place_order(session, user, "MAT", "buy", "100000", 100)
        await place_order(session, user, "PHY", "buy", "400000", 100)
        set_current_price("MAT", "8.09")  # 亏 1000
        set_current_price("PHY", "5.49")  # 亏 4000

        result = await liquidate(session, user)
        assert result.closed[0].symbol == "PHY", f"实际先平 {result.closed[0].symbol}"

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
    """验证目标：设计文档 9.2 的三选一判定树逐条正确。"""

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
            ("-5000", None, "buji", "负数且无欠款 → 布吉"),
            ("100", None, "stay", "有资产且无欠款 → 留在实验"),
            ("1000", "1000", "buji", "还完正好归零 → 布吉"),
            ("2000", "1000", "stay", "还完还有剩余 → 留在实验"),
            ("500", "1000", "rooftop", "还不上 → 上天台"),
        ],
    )
    async def test_decision_tree(self, session, user, assets, debt, expected, desc):
        """6 条判定分支（对应设计文档 9.2 伪代码的每个出口）。"""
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
        # 权益 1050，保证金 100 → (1050 − 100) / 100 = 9.5
        assert calc_margin_ratio(player, [position]) == Decimal("9.5")
